"""Full lease -> Worker.run_task -> simulated executor -> completion, with disposable SQLite and Git."""
import asyncio
import hashlib
import json
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from common import cloud_git
from test_cont_quota_acceptance import PROJECT, WORKER, lease, rt, submit, task  # noqa: F401
from test_continuation_start import W, git, lab, parent  # noqa: F401
from worker import cloud_space as cloud, main, wb_history

OTHER = "two:w"


def enable(s, c, *, old=False):
    s.cloud_space.set_space(s.db, 1 << 20, "active")
    features = ["slots", "prep", "attachments", "wb_history", cloud.FEATURE]
    if not old:
        features.append(cloud_git.CONTINUATION)
    for host in ("one", "two"):
        c.post("/w/register", headers=WORKER, json=dict(
            host=host, name="w", adapters=["claude_code"], features=features)).raise_for_status()


def end(c, tid, status="succeeded", *, unstarted=False, answer="第一轮答复", native="thread-original"):
    body = {"worker_id": W, "status": status}
    if unstarted:
        c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(
            worker_id=W, events=[dict(kind="prep_timing", payload=dict(launched=False, steps_ms={}))])
        ).raise_for_status()
        body.update(error_code="CLOUD_RESTORE_FAILED", error_msg="GIT_METADATA")
    else:
        body.update(native_session_id=native, result={"final_text": answer})
        if status == "failed":
            body.update(error_code="AGENT_FAILED")
    c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=body).raise_for_status()


@pytest.fixture
def chat(rt, tmp_path, monkeypatch):
    s, c, key = rt
    enable(s, c)
    r = SimpleNamespace(s=s, c=c, key=key, root=tmp_path, calls=[], fetches=[], intercept=None, lost=False)
    monkeypatch.setattr(main, "own_secrets", set)
    monkeypatch.setattr(main.runtime, "task_env", dict)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, prompt, cwd, resume=None, **kw):
            r.calls.append(SimpleNamespace(prompt=prompt, cwd=Path(cwd), resume=resume))

        async def result(self):
            if r.lost and r.calls[-1].resume:
                return dict(ok=False, exit_code=1, error=f"session {r.calls[-1].resume} not found")
            return dict(ok=True, exit_code=0, final_text="本轮答复", native_session_id="thread-next")

    monkeypatch.setitem(main.ADAPTERS, "claude_code", Agent)

    async def post(path, body, **kw):
        if path.endswith("cloud-space/fetch"):
            r.fetches.append(body)
            if r.intercept:
                return await r.intercept(body)
        return c.post(path, headers=WORKER, json=body)

    def run(tid, wid=W):
        got = lease(c, wid)
        assert got and got["id"] == tid
        w = main.Worker.__new__(main.Worker)
        w.__dict__.update(work_root=tmp_path / wid, worker_id=wid, live_adapters={}, stopping=False,
                          busy_dirs=set(), cleaning={}, retrying={}, adapters=["claude_code"],
                          procs=Mock(), post=post)
        r.worker = w
        before = len(r.calls)
        asyncio.run(w.run_task(got))
        result = task(c, key, tid)
        assert result["status"] == "succeeded", result.get("error_msg")
        assert len(r.calls) > before and not w.busy_dirs and not getattr(w, "_cloud_readers", {})
        r.view = result
        return got

    r.run = run
    r.first = submit(c, key, prompt="第一轮原话", adapter="claude_code")
    assert lease(c, W)["id"] == r.first
    return r


@pytest.mark.parametrize("case", ["same", "remote", "offline", "empty", "pending", "corrupt", "old",
                                   "lost", "failed", "cancelled", "unbound", "two_skipped", "one_skipped"])
def test_executor_always_starts(chat, monkeypatch, case):
    r = chat
    db = r.s.db
    wid = OTHER if case in ("offline", "remote", "pending") else W
    if case == "cancelled":
        # Terminal state of a previously launched turn, no surviving binding.
        db.run("UPDATE tasks SET status='cancelled',finished_at=?,lease_expires_at=NULL WHERE id=?",
               r.s.now(), r.first)
    else:
        end(r.c, r.first, "failed" if case in ("failed", "unbound") else "succeeded",
            native=None if case == "unbound" else "thread-original")
    original = r.root / W / "projects" / PROJECT / r.first
    original.mkdir(parents=True)
    (original / "private").write_text("local only")
    before = r.first
    for prompt in ["发布了吗", "什么时候发布"][:{"one_skipped": 1, "two_skipped": 2}.get(case, 0)]:
        before = submit(r.c, r.key, prompt=prompt, continue_from=before)
        assert lease(r.c, W)["id"] == before
        end(r.c, before, "failed", unstarted=True)
    if case == "old":
        enable(r.s, r.c, old=True)
    if case in ("empty", "pending"):
        r.s.cloud_space.expect_snapshot(db, r.s.get_task(r.first), W)
        if case == "empty":
            db.run("UPDATE cloud_snapshots SET objects='[]' WHERE task=?", r.first)
        else:
            assert cloud.CONTINUATION_WAIT_S <= 10
            monkeypatch.setattr(cloud, "CONTINUATION_WAIT_S", .25)
            monkeypatch.setattr(cloud, "REMOTE_RECHECK", (.05,))
    if case == "offline":
        db.run("UPDATE workers SET status='offline' WHERE id=?", W)
    if case == "corrupt":
        async def partial(body):
            return httpx.Response(200, json={"objects": [
                dict(task=r.first, project=PROJECT, id=path, path=path, category="other",
                     status="ready", url="https://example.invalid/" + path, size=2,
                     sha256=hashlib.sha256(b"ok").hexdigest()) for path in ("x", "y")]})
        r.intercept = partial
        writes = []

        def download(url, target, size, digest, **kw):
            writes.append(target)
            cloud._place(target, [b"ok" if len(writes) == 1 else b"no"], size, digest)
        monkeypatch.setattr(cloud, "_download_to", download)
    r.lost = case == "lost"
    tid = submit(r.c, r.key, prompt="这次要求", continue_from=before)
    if case == "unbound":
        db.run("DELETE FROM sessions WHERE session_key=?", r.s.get_task(tid)["session_key"])
    started = time.monotonic()
    got = r.run(tid, wid)
    if case == "pending":
        assert len(r.fetches) >= 2 and time.monotonic() - started < 5
    call = r.calls[-1]
    assert "这次要求" in call.prompt and "未上传文件不可用" in call.prompt
    assert "没有恢复" in r.view["result"]["final_text"] and r.view["result"]["final_text"].endswith("本轮答复")
    assert json.loads(r.s.get_task(tid)["result"])["final_text"] == "本轮答复"
    assert call.cwd != original and not (call.cwd / "private").exists()
    assert (original / "private").read_text() == "local only"
    assert r.s.get_task(tid)["session_key"] == r.s.get_task(r.first)["session_key"]
    if wid == OTHER or case in ("lost", "unbound"):
        assert call.resume is None and call.prompt.index("第一轮原话") < call.prompt.index("第一轮答复")
    elif case != "cancelled":
        assert call.resume == "thread-original"
    if case.endswith("skipped"):
        assert got["continued_from"] == r.first and "发布了吗" in call.prompt
        if case == "two_skipped":
            assert call.prompt.index("发布了吗") < call.prompt.index("什么时候发布") < call.prompt.index("这次要求")
    if case == "corrupt":
        assert len(writes) == 2 and writes[0].read_bytes() == b"ok"
        assert writes[0].parent != call.cwd and not any((call.cwd / f).exists() for f in ("x", "y"))
    if case == "old":
        assert cloud_git.CONTINUATION not in got and "continued_from" not in got
    if case == "lost":
        assert len(r.calls) == 2


def test_original_chain_uses_confirmed_push_after_two_preupgrade_failures(lab):
    r = lab
    root, sha = parent(r)
    enable(r.s, r.c)
    prior = root
    for text in ["发布了吗", "再问一次"]:
        prior = submit(r.c, r.key, continue_from=prior, prompt=text, push=False)
        assert lease(r.c, W)["id"] == prior
        end(r.c, prior, "failed", unstarted=True)
        r.s.db.run("UPDATE tasks SET when_busy=NULL WHERE id=?", prior)
    tid = submit(r.c, r.key, continue_from=prior, prompt="看一下", push=False)
    got = r.run()
    assert got["continued_from"] == root and r.seen[-1].head == sha
    assert r.s.get_task(tid)["session_key"] == r.s.get_task(root)["session_key"]
    assert "发布了吗" in r.seen[-1].prompt and "再问一次" in r.seen[-1].prompt
    for lang, word in zip(("zh", "en", "es", "ko"), ("提交", "commit", "commit", "커밋")):
        view = r.c.get(f"/v1/tasks/{tid}", headers=r.key | {"X-AR-Lang": lang}).json()
        assert word in view["result"]["final_text"] and sha[:10] in view["result"]["final_text"]


def test_history_and_isolation(chat, monkeypatch):
    r = chat
    end(r.c, r.first)
    s = r.s
    owner = s.get_task(r.first)["client_key_id"]
    monkeypatch.setattr(s, "check_object", lambda a: None)
    monkeypatch.setattr(s, "attach_view", lambda a, ttl=None: a | {"url": "https://example.invalid/" + a["id"]})
    monkeypatch.setattr(wb_history, "room", lambda *_: True)
    monkeypatch.setattr(wb_history.httpx, "stream", lambda method, url, **kw:
                        nullcontext(httpx.Response(200, content=url.split("/")[-1].encode())))
    for name, role, user in [("source", "input", "client:" + owner), ("answer", "output", W),
                             ("secret", "input", "client:other")]:
        s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,sha256,key,status,created_by,created_at,
                    ready_at,expires_at) VALUES(?,?,?,?,?,?,?,'ready',?,?,?,?)""",
                 name, r.first, role, name + ".txt", len(name), hashlib.sha256(name.encode()).hexdigest(),
                 name, user, s.now(), s.now(), s.now(3600))
    s.db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", "wb-sel:" + r.first,
             json.dumps(["source", "secret"]))
    tid = submit(r.c, r.key, prompt="继续", continue_from=r.first)
    got = r.run(tid)
    assert {a["id"] for a in got["wb_history"]["files"]} == {"source", "answer"}
    files = {p.read_bytes() for p in r.calls[-1].cwd.rglob("*.txt")}
    assert {b"answer", b"source"} <= files and b"secret" not in files
    assert not r.c.post("/v1/tasks", headers=r.key, json=dict(prompt="继续", project="elsewhere",
                                                               continue_from=tid)).is_success
    s.db.run("UPDATE tasks SET submitter_member_id='different' WHERE id=?", tid)
    assert not r.c.post("/v1/tasks", headers=r.key, json=dict(prompt="继续", continue_from=tid)).is_success or (
        lease(r.c, W) is None)


def test_verified_local_archive_after_skipped_turn(chat):
    r = chat
    end(r.c, r.first, native=None)
    task_row = r.s.get_task(r.first)
    r.s.cloud_space.expect_snapshot(r.s.db, task_row, W)
    w = SimpleNamespace(work_root=r.root / W, worker_id=W, busy_dirs=set(), _cloud_space={"state": "active"})
    source = w.work_root / "projects" / PROJECT / r.first
    source.mkdir(parents=True)
    (source / "verified.txt").write_text("from archive")
    asyncio.run(cloud.after_task(w, source, task_row))
    missed = submit(r.c, r.key, prompt="没有启动", continue_from=r.first)
    assert lease(r.c, W)["id"] == missed
    end(r.c, missed, "failed", unstarted=True)
    tid = submit(r.c, r.key, prompt="继续", continue_from=missed)
    r.run(tid)
    run = r.calls[-1]
    assert "没有启动" in run.prompt and run.cwd != source
    assert (run.cwd / "verified.txt").read_text() == (source / "verified.txt").read_text() == "from archive"
    assert r.view["result"]["final_text"] == "本轮答复"


def test_older_excerpts_precede_recent_turns(chat):
    r = chat
    end(r.c, r.first, native=None, answer="较早答复" + "长" * 15000)
    middle = submit(r.c, r.key, continue_from=r.first, prompt="最近要求")
    assert lease(r.c, W)["id"] == middle
    recent = "完整回答" + "答" * 12000
    end(r.c, middle, native=None, answer=recent)
    tid = submit(r.c, r.key, continue_from=middle, prompt="当前问题")
    r.run(tid, OTHER)
    text = r.calls[-1].prompt
    assert text.index("第一轮原话") < text.index("较早答复") < text.index("最近要求") < text.index(recent) < text.index("当前问题")
    assert text.count("长") < 5000


def test_unconfirmed_commit_is_never_a_start(lab):
    r = lab
    root, sha = parent(r)
    enable(r.s, r.c)
    result = json.loads(r.s.get_task(root)["result"])
    result["push"]["skipped"] = True
    r.s.db.run("UPDATE tasks SET result=? WHERE id=?", json.dumps(result), root)
    tid = submit(r.c, r.key, continue_from=root, prompt="继续", push=False)
    got = r.run()
    assert got["id"] == tid and "start_from" not in got
    assert r.seen[-1].head == r.base != sha and "项目基线" in r.seen[-1].prompt


def test_no_turn_ever_started(chat):
    r = chat
    end(r.c, r.first, "failed", unstarted=True)
    tid = submit(r.c, r.key, prompt="接着做", continue_from=r.first)
    got = r.run(tid)
    assert got[cloud_git.CONTINUATION] == "clean" and not r.fetches
    assert "第一轮原话" in r.calls[-1].prompt and "未启动" in r.calls[-1].prompt
    assert r.view["result"]["final_text"].count("没有恢复") == 1


def test_native_session_on_new_machine_becomes_reusable(chat):
    r = chat
    end(r.c, r.first)
    moved = submit(r.c, r.key, prompt="换机", continue_from=r.first)
    r.run(moved, OTHER)
    assert not r.calls[-1].resume and "第一轮答复" in r.calls[-1].prompt
    again = submit(r.c, r.key, prompt="在新机器继续", continue_from=moved)
    r.run(again, OTHER)
    assert r.calls[-1].resume == "thread-next"


def test_slow_local_preflight_does_not_hold_executor(chat, monkeypatch):
    r = chat
    end(r.c, r.first, native=None)
    prior = r.s.get_task(r.first)
    r.s.cloud_space.expect_snapshot(r.s.db, prior, W)
    w = SimpleNamespace(work_root=r.root / W, worker_id=W, busy_dirs=set(), _cloud_space={"state": "active"})
    source = w.work_root / "projects" / PROJECT / r.first
    source.mkdir(parents=True)
    (source / "slow.txt").write_text("keep local")
    asyncio.run(cloud.after_task(w, source, prior))
    started = []

    async def slow(*args, **kw):
        started.append(True)
        while not r.calls:
            await asyncio.sleep(.01)
        return []

    monkeypatch.setattr(cloud, "_local_snapshot", slow)
    monkeypatch.setattr(cloud, "CONTINUATION_WAIT_S", .3)
    tid = submit(r.c, r.key, prompt="下一轮", continue_from=r.first)
    r.run(tid)
    assert started and not (r.calls[-1].cwd / "slow.txt").exists()
    assert (source / "slow.txt").read_text() == "keep local" and "没有恢复" in r.calls[-1].prompt


def test_project_baseline_on_conflicting_delivery_evidence(lab):
    r = lab
    root, sha = parent(r)
    enable(r.s, r.c)
    git(r.origin, "commit", "--allow-empty", "-qm", "project baseline advanced")
    baseline = git(r.origin, "rev-parse", "main")
    r.s.db.run("UPDATE projects SET default_base_ref='main' WHERE name=?", PROJECT)
    r.s.db.event(root, "push", dict(pushed=True, branch="ar/" + root, commit_sha="f"*40))
    tid = submit(r.c, r.key, continue_from=root, prompt="继续", push=False)
    got = r.run()
    assert got["id"] == tid and "start_from" not in got and got["base_ref"] == "main"
    assert r.seen[-1].head == baseline and baseline not in (r.base, sha)
    assert "项目基线" in r.seen[-1].prompt


def test_stale_slim_receipt_does_not_block_a_confirmed_push(lab):
    r = lab
    root, sha = parent(r)
    r.s.db.run("INSERT INTO meta(key,value) VALUES(?,?)", r.s.session_slim.PREFIX + root,
               json.dumps({"sha": "e"*40, "generation": 0}))
    tid = submit(r.c, r.key, continue_from=root, prompt="继续", push=False)
    got = r.run()
    assert got["id"] == tid and "session_restore" not in got
    assert r.seen[-1].head == sha and "e"*40 not in r.seen[-1].prompt
