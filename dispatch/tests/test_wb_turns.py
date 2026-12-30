"""Isolated browser sessions and real REST lease handlers, using an earlier change's synthetic pool."""
import os
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import httpx
import pytest

from test_backlog15_acceptance import A, ALICE, ALT, B, BOB, CODE, OLD, OTHER, PROJECT, REPO, pool as synthetic_pool


@pytest.fixture
def pool(synthetic_pool, monkeypatch):
    from server import app as s
    for repo in (REPO["repo"], "org/other"):
        s.project_repositories.grant(s.db, PROJECT, repo, repo)
    register = synthetic_pool.register

    def current(wid, *adapters):
        register(wid, *adapters)
        s.db.run("""UPDATE workers SET features=json_insert(features,'$[#]','wb_output_isolation')
                    WHERE id=?""", wid)

    monkeypatch.setattr(synthetic_pool, "register", current)
    return synthetic_pool


def web(actor=ALICE, mode="next"):
    from server import app as s
    return {"Cookie": s.SESSION_COOKIE + "=" + actor, "X-AR-Session": "1", "X-AR-Workbench": mode}


def send(p, prompt="step", actor=ALICE, mode="next", project=PROJECT, **kw):
    return p.request("/v1/tasks", headers=web(actor, mode), project=project, prompt=prompt, **kw)


def start(p, **kw):
    p.register(A)
    first = send(p, "make sky", **kw)
    initial = p.take(A, first["id"])
    p.finish(first["id"], OLD)
    return initial


def test_serial_relogin_and_independent(pool, monkeypatch):
    from server import app as s
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "mirror.invalid")
    p = pool
    p.register(A)
    p.register(B)
    first = send(p, "make sky")
    initial = p.take(A, first["id"])
    assert not initial["repo"]
    p.request(f"/w/tasks/{first['id']}/events", worker_id=A, events=[dict(kind="started", payload={})])
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("relogin"), s.project(), ALICE, s.now(7200))
    second = send(p, "only blue", actor="relogin")
    third = send(p, "address?", priority=0)
    assert second["continued_from"] == first["id"] and third["continued_from"] == second["id"]
    p.advance(901)
    p.queued(third["id"], "session_busy")
    assert p.poll(B) is None and s.get_task(first["id"])["status"] == "running"
    independent = send(p, "fresh", mode="new")
    fresh = p.take(B, independent["id"])
    assert not independent["continued_from"] and fresh["work_subdir"] != initial["work_subdir"]
    p.finish(first["id"], OLD)
    middle = p.take(A, second["id"])
    assert middle["native_session_id"] == OLD
    p.finish(second["id"])
    last = p.take(A, third["id"])
    assert not last["native_session_id"] and "only blue" in last["prompt"] and "make sky" in last["prompt"]
    assert len({initial["work_subdir"], middle["work_subdir"], last["work_subdir"]}) == 3
    assert send(p)["continued_from"] == independent["id"]


@pytest.mark.parametrize("reason", ["quota", "auth", "missing", "offline", "pin", "adapter"])
def test_immediate_and_third(pool, reason):
    p = pool
    first = start(p)
    dest, adapter = B, CODE
    kwargs = {}
    if reason in ("quota", "adapter"):
        p.register(A, CODE, ALT)
        dest, adapter = A, ALT
    else:
        p.register(B)
    if reason == "pin":
        kwargs["pin_worker"] = B
    elif reason == "adapter":
        kwargs["adapter"] = ALT
    else:
        p.block(reason)
    child = send(p, "blue", **kwargs)
    moved = p.take(dest, child["id"], adapter)
    assert moved["handoff"] and first["id"] in moved["prompt"] and OLD not in str(moved)
    assert not moved["native_session_id"] and first["work_subdir"] != moved["work_subdir"]
    p.finish(child["id"], "after-transfer")
    third = send(p, "address?")
    got = p.take(dest, third["id"], adapter)
    assert "blue" in got["prompt"] and "make sky" in got["prompt"]
    assert got["native_session_id"] == "after-transfer" and got["work_subdir"] != moved["work_subdir"]


@pytest.mark.parametrize("case", ["busy", "heavy", "requeue", "polling"])
def test_deadline(pool, case, monkeypatch):
    from server import app as s
    p = pool
    start(p)
    p.register(B)
    if case == "heavy":
        s.op_set_heavy_limit(1)
        p.register(A, CODE, ALT)
        s.db.run("UPDATE workers SET max_concurrency=2 WHERE id=?", A)
        busy = p.request("/v1/tasks", headers=p.identities[BOB][1], project=PROJECT, prompt="busy",
                         pin_worker=A, adapter=ALT, resource_class="heavy")["id"]
        p.take(A, busy, ALT)
    elif case != "requeue":
        busy = p.fill()
    tid = send(p, resource_class="heavy")["id"]
    if case == "requeue":
        p.take(A, tid)
        p.advance(901)
        p.block("offline")
        p.register(A)
        busy = p.fill()
    assert s.get_task(busy)["status"] == "leased"
    if case == "polling":
        # Complete without advancing the fixture one second past the live poll window.
        p.request(f"/w/tasks/{busy}/complete", worker_id=p.active.pop(busy), status="succeeded", result={})
        monkeypatch.setattr(s, "polling", {A: 1})
        assert p.poll(B) is None
        assert p.take(A, tid)["native_session_id"] == OLD
        return
    assert p.queue_view(tid)["handoff_reason"] == "busy"
    assert p.poll(B)["id"] == tid
    s.unlease(tid, B)
    assert p.take(B, tid)["handoff"]
    assert s.get_task(busy)["status"] == "leased"


@pytest.mark.parametrize("hard", ["pin", "private", "local"])
def test_hard(pool, hard):
    p = pool
    p.register(A)
    if hard == "private":
        p.request("/v1/machines/alpha/pool", "PUT", state="private", members=[ALICE])
    first = send(p, **({"repo": REPO["repo"]} if hard == "local" else {"pin_worker": A}))
    p.take(A, first["id"])
    p.request(f"/w/tasks/{first['id']}/complete", worker_id=p.active.pop(first["id"]),
              status="succeeded", native_session_id=OLD, result={"commit_sha": "e"*40} if hard == "local" else {})
    p.register(B)
    child = send(p, **({"pin_worker": A} if hard == "pin" else {}))
    p.block("offline")
    p.advance(901)
    if hard == "local":
        got = p.take(B, child["id"])
        assert "start_from" not in got and "e"*40 not in got["prompt"]
    else:
        assert p.poll(B) is None and p.queue_view(child["id"])["status"] == "queued"


def test_scope_detail_and_grants(pool, monkeypatch):
    from server import app as s
    p = pool
    first = start(p)
    assert not send(p, actor=BOB, submitter=ALICE)["continued_from"]
    assert not send(p, project=OTHER)["continued_from"]
    assert not send(p, mode="", source="admin")["session_key"]
    other = p.submit(source="admin")
    assert not s.get_task(other)["session_key"]
    for kw in ({"session_key": first["session_key"]}, {"continue_from": first["id"]}):
        assert p.client.post("/v1/tasks", headers=web(mode=""), json=dict(prompt="bad", project=PROJECT, **kw)).is_error
    path = f"/v1/tasks/{first['id']}/messages"
    assert p.client.post(path, headers=web(BOB), json={"prompt": "bad"}).is_error
    step = p.request(path, headers=web(), prompt="detail")
    assert p.client.post("/v1/tasks", headers=web(), json=dict(project=PROJECT, prompt=" ")).is_error
    assert send(p)["continued_from"] == step["id"]
    with monkeypatch.context() as patch:
        patch.setattr(s, "project", lambda: "second-site")
        assert s.continuation.project(s, s.get_task(step["id"]))["_blocked"] == "session_scope"
    changed = send(p, repo="org/other")
    assert not changed["continued_from"]
    s.db.run("DELETE FROM member_projects WHERE email=?", ALICE)
    assert s.continuation.project(s, s.get_task(changed["id"]))["_blocked"] == "session_scope"


def test_concurrent_and_replay(pool):
    from server import app as s
    def post(i):
        return send(pool, str(i), idempotency_key=str(i))
    with ThreadPoolExecutor(4) as executor:
        replies = list(executor.map(post, [1, 2, 1, 3, 4, 3]))
    assert sum(r["created"] for r in replies) == 4
    rows = s.db.all("SELECT t.* FROM tasks t JOIN wb_turns w ON t.id=w.tid ORDER BY w.seq")
    assert [r["continued_from"] for r in rows] == [None] + [r["id"] for r in rows[:-1]]
    assert not post(1)["created"]
    assert post(5)["continued_from"] == rows[-1]["id"]


def test_four_leases_original_files_and_commit(pool, tmp_path, monkeypatch):
    from server import app as s
    from worker import attachments
    p = pool
    p.register(A)
    p.register(B)
    s.db.run("""UPDATE workers SET features='["slots","prep","attachments"]'""")
    objects = {}

    class Synthetic:
        def presign(self, method, key, ttl, *args):
            return "https://storage.invalid/" + key

        def head_size(self, key):
            return len(objects["https://storage.invalid/" + key])

    monkeypatch.setattr(s, "storage", lambda: Synthetic())

    def upload(path, name, data, **auth):
        f = p.request(path, name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest(), **auth)
        if data:
            objects[f["upload"]["url"]] = data
            p.request(path + "/" + f["id"] + "/complete", **auth)
        return f

    original = upload("/v1/attachments", "theme.txt", b"blue", headers=web())
    root, aid = original["task_id"], original["id"]
    assert send(p, "make sky\npassword=hidden", attachments=[aid], **REPO)["id"] == root
    assert p.take(A, root)["attachments"][0]["id"] == aid
    path = f"/w/tasks/{root}/attachments"
    upload(path, "sky.html", b"<html>Sky</html>", worker_id=A)
    upload(path, "not-returned.html", b"", worker_id=A)
    foreign = upload(path, "out-of-scope.html", b"x", worker_id=A)
    del objects[foreign["upload"]["url"]]
    s.db.run("UPDATE attachments SET key='outside' WHERE id=?", foreign["id"])
    branch = f"ar/{PROJECT}-{root}"
    p.request(f"/w/tasks/{root}/complete", worker_id=p.active.pop(root),
              status="succeeded", native_session_id=OLD,
              result=dict(final_text="outputs/sky.html https://invalid.example/?signature=old", raw_log="ignoreme",
                          push=dict(pushed=True, branch=branch, commit_sha="b"*40), commit_sha="b"*40))
    for prompt, text in [("blue only", "colors done"), ("keep title", "footer pending")]:
        tid = send(p, prompt)["id"]
        p.take(A, tid)
        p.request(f"/w/tasks/{tid}/complete", worker_id=p.active.pop(tid), status="succeeded",
                  native_session_id=OLD, result=dict(final_text=text))
    p.block("offline")
    final = send(p, "address?")
    p.register("legacy:w")
    # Optional history never makes a worker without attachments / wb_history ineligible or obliged to fetch it.
    legacy = p.take("legacy:w", final["id"])
    assert "wb_history" not in legacy and not legacy.get("attachments") and legacy["history_attachment_ids"] == []
    assert "本工位版本不带入历史文件" in legacy["prompt"] and "theme.txt" in legacy["prompt"]
    assert all(t in legacy["prompt"] for t in
               ("make sky", "blue only", "keep title", "footer pending", "上传失败", branch, "b"*40))
    assert all(t not in str(legacy) for t in ("hidden", "ignoreme", "signature=old", OLD, "not-returned", "out-of-scope"))
    assert "重新上传" in p.request("/v1/tasks/" + final["id"], "GET")["workbench_warning"]
    p.finish(final["id"])
    p.request("/w/offline", worker_id="legacy:w")
    p.online.discard("legacy:w")
    s.db.run("""UPDATE workers SET features='["slots","prep","attachments","wb_output_isolation","wb_history"]'
                WHERE id=?""", B)
    signed = []
    real_view = s.attach_view
    monkeypatch.setattr(s, "attach_view", lambda a, ttl=None: signed.append(a["id"]) or real_view(a, ttl))
    nxt = send(p, "address again?")
    got = p.take(B, nxt["id"])
    assert got["base_ref"] == "b"*40 and got["work_subdir"].endswith("/" + nxt["id"])
    manifest = got["wb_history"]
    assert got["attachments"] == [] and got["history_attachment_ids"] == [] and not signed
    assert {f["name"] for f in manifest["files"]} == {"theme.txt", "sky.html"}
    assert "storage.invalid" not in str(got) and "url" not in str(manifest["files"])
    ids = [f["id"] for f in manifest["files"]]
    answer = p.request(f"/w/tasks/{nxt['id']}/history", worker_id=B, attempt=got["attempt"],
                       leased_at=got["leased_at"], ids=ids + [foreign["id"], "a_bogus"])
    assert sorted(f["id"] for f in answer["files"]) == sorted(ids)
    assert answer["missing"] == [foreign["id"], "a_bogus"]
    r = p.client.post(f"/w/tasks/{nxt['id']}/history", headers={"Authorization": "Bearer synthetic-worker"},
                      json={"worker_id": A, "ids": ids})
    assert r.status_code == 409  # only the lease holder may ask

    @contextmanager
    def stream(method, url, **kw):
        yield httpx.Response(200, content=objects[url])

    monkeypatch.setattr(httpx, "stream", stream)
    from worker import wb_history
    spec = wb_history.spec_of(got)
    root_dir = tmp_path / "work"
    root_dir.mkdir()
    cache, cached, need, skipped = wb_history.plan(root_dir, spec)
    files = {f["id"]: f["url"] for f in answer["files"]}
    downloaded, failed = wb_history.download(cache, [f | {"url": files[f["id"]]} for f in need], time.monotonic() + 30)
    rows = wb_history.materialize(tmp_path, spec, downloaded)
    assert not failed and not skipped and {(tmp_path / r["path"]).read_bytes() for r in rows} == {b"blue", b"<html>Sky</html>"}
    sky = next(f for f in answer["files"] if f["name"] == "sky.html")
    objects[sky["url"]] = b"corrupt"
    fresh = tmp_path / "other-machine"
    fresh.mkdir()
    cache, cached, need, skipped = wb_history.plan(fresh, spec)
    downloaded, failed = wb_history.download(cache, [f | {"url": files[f["id"]]} for f in need], time.monotonic() + 30)
    assert failed == [sky["id"]] and len(downloaded) == 1


def test_failed_upload_no_claim(pool):
    from server import app as s
    p = pool
    p.register(A)
    p.register(B)
    root = send(p)["id"]
    p.take(A, root)
    s.db.event(root, "attachment", {"error": "OUTPUT_UPLOAD", "detail": "must not transfer"})
    p.request(f"/w/tasks/{root}/complete", worker_id=p.active.pop(root), status="succeeded",
              result=dict(final_text="outputs/sky-tempest.html"))
    p.block("offline")
    got = p.take(B, send(p)["id"])
    assert "上传失败" in got["prompt"] and "must not transfer" not in got["prompt"]
    assert not got.get("attachments") and not got["history_attachment_ids"]


def test_fixed_and_checkpoint(pool):
    from server import app as s
    p = pool
    start(p, **REPO)
    p.register(B)
    s.set_machine("beta", {"num": 2})
    p.block("offline")
    tid = send(p, "npm run build", task_type="coding")["id"]
    assert not p.poll(B)
    p.register("delta:w")
    original = p.take("delta:w", tid)
    p.request(f"/w/tasks/{tid}/complete", worker_id=p.active.pop(tid), status="failed", error_code="AGENT_SIGTERM",
              result=dict(commit_sha="c"*40, base_commit="a"*40))
    p.register("gamma:w")
    assert not p.poll("gamma:w")
    restored = p.take("delta:w", tid)
    assert restored["work_subdir"] == original["work_subdir"] and restored["resume_commit"] == "c"*40


def test_zero_excluded(pool):
    from server import app as s
    p = pool
    p.register(A)
    p.register(B)
    s.set_machine("beta", {"num": 0})
    tid = send(p, task_type="coding")["id"]
    p.take(A, tid)
    p.block("offline")
    assert p.poll(B) is None
    p.register("delta:w")
    p.take("delta:w", tid)


def test_dead_native():
    from worker.main import lost_workbench_session
    task = dict(workbench_continuation=True, native_session_id="fake")
    error = "Error: No conversation found with session ID: fake"
    assert lost_workbench_session(task, dict(exit_code=1), error)
    assert not lost_workbench_session({}, dict(exit_code=1), error)
    assert not lost_workbench_session(task, dict(exit_code=1, final_text="started"), error)
    assert not lost_workbench_session(task, dict(exit_code=1), "timeout")


def test_same_host_busy_switch(pool):
    p = pool
    start(p)
    p.register(A, CODE, ALT)
    busy = p.fill()
    tid = send(p)["id"]
    got = p.take(A, tid, ALT)
    assert got["handoff"] and not got["native_session_id"]
    assert p.request("/v1/tasks/" + busy, "GET")["status"] == "leased"


def test_interrupted_shared_checkout(pool):
    p = pool
    root = start(p, repo=REPO["repo"])
    p.register(B)
    tid = send(p)["id"]
    step = p.take(A, tid)
    assert root["work_subdir"] != step["work_subdir"]
    p.request(f"/w/tasks/{tid}/complete", worker_id=p.active.pop(tid), status="failed", error_code="AGENT_SIGTERM",
              result=dict(commit_sha="c"*40, base_commit="a"*40))
    assert not p.poll(B)
    restored = p.take(A, tid)
    assert restored["work_subdir"] == step["work_subdir"] and restored["resume_commit"] == "c"*40


def test_revoked_and_site_switch_never_leased(pool, monkeypatch):
    from server import app as s
    p = pool
    start(p)
    tid = send(p)["id"]
    with monkeypatch.context() as patch:
        patch.setattr(s, "project", lambda: "different-site")
        s.db.run("INSERT INTO members(project,email,role,created_at) VALUES(?,?,?,?)",
                 "different-site", ALICE, "admin", s.now())
        assert not p.poll(A)
    s.db.run("DELETE FROM member_projects WHERE email=?", ALICE)
    assert not p.poll(A)
    assert s.get_task(tid)["status"] == "queued"


@pytest.mark.parametrize("code", ["MEM_PRESSURE", "NO_PROGRESS", "RUN_TIMEOUT"])
def test_no_resource_failover(pool, code):
    p = pool
    p.register(A)
    p.register(B)
    tid = send(p)["id"]
    p.take(A, tid)
    p.request(f"/w/tasks/{tid}/complete", worker_id=p.active.pop(tid), status="failed", error_code=code)
    assert not p.poll(B)


def test_lost_resume_real_lease(pool, tmp_path, monkeypatch):
    import asyncio
    from pathlib import Path
    from unittest.mock import Mock
    from worker import main as worker

    p = pool
    root = start(p)
    tid = send(p, "continue sky")["id"]
    got = p.take(A, tid)
    calls = []

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()
            self.diagnostic = ""

        async def submit(self, prompt, cwd, resume=None):
            calls.append((prompt, Path(cwd), resume))

        async def result(self):
            if len(calls) == 1:
                self.diagnostic = "No conversation found with session ID: " + OLD
                return dict(ok=False, exit_code=1)
            return dict(ok=True, native_session_id="replacement", final_text="done", exit_code=0)

    async def post(path, body):
        return p.client.post(path, headers={"Authorization": "Bearer synthetic-worker"}, json=body)

    monkeypatch.setitem(worker.ADAPTERS, CODE, Agent)
    w = worker.Worker.__new__(worker.Worker)
    w.__dict__.update(work_root=tmp_path / "work", worker_id=A, live_adapters={}, stopping=False,
                      busy_dirs=set(), retrying={}, adapters=[CODE], procs=Mock(), post=post)
    asyncio.run(w.run_task(got))
    assert [r[2] for r in calls] == [OLD, None]
    assert calls[0][:2] == calls[1][:2] and "make sky" in calls[1][0]
    assert calls[1][1] == w.work_root / got["work_subdir"]
    assert calls[1][1] != w.work_root / root["work_subdir"]
    assert p.request("/v1/tasks/" + tid, "GET")["status"] == "succeeded"


def _worker_for_real_lease(p, tmp_path, monkeypatch, adapter_name, Agent):
    import asyncio
    from unittest.mock import Mock
    from worker import main as worker

    async def post(path, body):
        return p.client.post(path, headers={"Authorization": "Bearer synthetic-worker"}, json=body)

    monkeypatch.setitem(worker.ADAPTERS, adapter_name, Agent)
    w = worker.Worker.__new__(worker.Worker)
    w.__dict__.update(work_root=tmp_path / "work", worker_id=A, live_adapters={}, stopping=False,
                      busy_dirs=set(), retrying={}, adapters=[adapter_name], procs=Mock(), post=post,
                      claude_fallback=None)
    return w, asyncio


@pytest.mark.parametrize("adapter", [CODE, ALT])
def test_lost_session_resume_keeps_model_and_order(pool, tmp_path, monkeypatch, adapter):
    """A lost workbench session is retried on the same lease with its authorized context before any model
    limit fallback, for both Claude and Codex: no downgrade even when the failed result also reports a limit."""
    p = pool
    p.register(A, adapter)
    first = send(p, "make sky", adapter=adapter)
    p.take(A, first["id"], adapter)
    p.finish(first["id"], OLD)
    tid = send(p, "continue sky", adapter=adapter)["id"]
    got = p.take(A, tid, adapter)
    calls, made = [], []

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()
            self.diagnostic = ""
            self.requested_model = "fable"
            made.append(self)

        async def submit(self, prompt, cwd, resume=None):
            calls.append((prompt, cwd, resume))

        async def result(self):
            if len(calls) == 1:
                self.diagnostic = "No conversation found with session ID: " + OLD
                return dict(ok=False, exit_code=1, model_limited={"model": "fable", "resets_at": "6pm"})
            return dict(ok=True, native_session_id="replacement", final_text="done", exit_code=0)

    w, asyncio = _worker_for_real_lease(p, tmp_path, monkeypatch, adapter, Agent)
    asyncio.run(w.run_task(got))
    assert [c[2] for c in calls] == [OLD, None]
    assert calls[0][:2] == calls[1][:2] and "make sky" in calls[1][0]
    assert len(made) == 2 and made[0].requested_model == made[1].requested_model   # the lease's own default, kept
    assert p.request("/v1/tasks/" + tid, "GET")["status"] == "succeeded"


@pytest.mark.parametrize("adapter,fallback,expected", [(CODE, None, "opus"), (ALT, None, "opus"),
                                                       (ALT, "sonnet", "sonnet")])
def test_model_limit_fallback_order_for_claude_and_codex(pool, tmp_path, monkeypatch, adapter, fallback, expected):
    p = pool
    p.register(A, adapter)
    first = send(p, "make sky", adapter=adapter)
    p.take(A, first["id"], adapter)
    p.finish(first["id"], OLD)
    tid = send(p, "continue sky", adapter=adapter)["id"]
    got = p.take(A, tid, adapter)
    for key in ("model_policy", "requested_model", "requested_effort", "requested_model_is_default"):
        got.pop(key, None)      # an older server's lease: the machine's own list decides, as before
    calls, made = [], []

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()
            self.diagnostic = ""
            self.requested_model = "fable"
            made.append(self)

        async def submit(self, prompt, cwd, resume=None):
            calls.append((prompt, cwd, resume))

        async def result(self):
            if len(calls) == 1:
                return dict(ok=False, exit_code=1, model_limited={"model": "fable", "resets_at": "6pm"})
            return dict(ok=True, native_session_id="replacement", final_text="done", exit_code=0)

    w, asyncio = _worker_for_real_lease(p, tmp_path, monkeypatch, adapter, Agent)
    w.claude_fallback = fallback
    asyncio.run(w.run_task(got))
    assert [c[2] for c in calls] == [OLD, OLD]
    assert [a.requested_model for a in made] == ["fable", expected]
    body = p.request("/v1/tasks/" + tid, "GET")
    assert body["status"] == "succeeded" and body["result"]["model_limited"] == {"model": "fable", "resets_at": "6pm"}


@pytest.mark.parametrize("backup", [None, "claude-opus-5-5"])
def test_model_limit_stays_inside_the_opened_models(pool, tmp_path, monkeypatch, backup):
    """With the administrator's list a limited default only ever goes on with the backup model; without one the order
    is reported as it is and the scheduler moves it on."""
    from model_policy_kit import tick
    from server import app as s
    p = pool
    tick(s, "claude", backup=backup)
    p.register(A, "claude_code")
    s.db.run("UPDATE workers SET features=? WHERE id=?", '["slots","prep","task_model_v1","model_policy_v1"]', A)
    tid = send(p, "make sky", adapter="claude_code")["id"]
    got = p.take(A, tid, "claude_code")
    calls, made = [], []

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()
            self.diagnostic = ""
            self.requested_model = None
            made.append(self)

        async def submit(self, prompt, cwd, resume=None):
            calls.append(self.requested_model)

        async def result(self):
            if len(calls) == 1:
                return dict(ok=False, exit_code=1, model_limited={"model": "claude-opus-5-6", "resets_at": "6pm"})
            return dict(ok=True, native_session_id="replacement", final_text="done", exit_code=0)

    w, asyncio = _worker_for_real_lease(p, tmp_path, monkeypatch, "claude_code", Agent)
    w.claude_fallback = "sonnet"        # the machine's own choice no longer counts
    asyncio.run(w.run_task(got))
    assert calls == ["claude-opus-5-6"] + ([backup] if backup else [])
    assert (p.request("/v1/tasks/" + tid, "GET")["status"] == "succeeded") is bool(backup)


def test_queued_before_first_claim_with_equal_timestamps(pool, monkeypatch):
    from server import app as s
    p = pool
    p.register(A)
    p.register(B)
    first = send(p, "original")
    next_turn = send(p, "keep footer", priority=0)
    last = send(p, "where", priority=0)
    assert first["created_at"] == next_turn["created_at"] == last["created_at"]
    p.take(A, first["id"])
    assert not p.poll(B)
    p.request(f"/w/tasks/{first['id']}/complete", worker_id=p.active.pop(first["id"]), status="succeeded",
              native_session_id=OLD, result={})
    monkeypatch.setattr(s, "polling", {A: 1})
    assert not p.poll(B)
    assert p.take(A, next_turn["id"])["native_session_id"] == OLD
    p.finish(next_turn["id"], "replacement")
    assert p.take(A, last["id"])["native_session_id"] == "replacement"


def test_draft_membership_at_upload_submit_and_lease(pool, monkeypatch):
    from server import app as s
    p = pool

    class Storage:
        def presign(self, *args):
            return "https://storage.invalid/file"

        def head_size(self, key):
            return 1

    monkeypatch.setattr(s, "storage", Storage)
    url = "/v1/attachments"
    payload = dict(name="a.txt", size=1, sha256=hashlib.sha256(b"a").hexdigest())
    a = p.request(url, headers=web(), **payload)
    path = url + "/" + a["id"]
    assert p.client.post(path + "/complete", headers=web(BOB)).status_code == 403
    assert p.client.post(url, headers=web(BOB), json=payload | dict(draft_id=a["task_id"])).status_code == 403
    assert p.client.delete(path, headers=web(BOB)).status_code == 403
    p.request(path + "/complete", headers=web())
    body = dict(project=PROJECT, prompt="bad", attachments=[a["id"]])
    for mode in ("next", ""):
        assert p.client.post("/v1/tasks", headers=web(BOB, mode), json=body).status_code == 403
    with monkeypatch.context() as patch:
        patch.setattr(s, "project", lambda: "other-site")
        assert s.wb_turns.scope_for(s, ALICE, None) is None
    root = send(p, attachments=[a["id"]])
    assert not root["continued_from"]
    p.register(A)
    s.db.run("""UPDATE workers SET features=json_insert(features,'$[#]','attachments')""")
    owner = s.db.one("SELECT created_by FROM attachments WHERE id=?", a["id"])["created_by"]
    s.db.run("UPDATE attachments SET created_by='api'")
    assert not p.poll(A)
    s.db.run("UPDATE attachments SET created_by=?", owner)
    assert p.take(A, root["id"])["attachments"][0]["id"] == a["id"]
    p.finish(root["id"])
    s.db.run("UPDATE attachments SET created_by='api'")
    got = p.take(A, send(p)["id"])
    assert not got["attachments"] and "a.txt" not in got["prompt"]


def finish_repo(p, tid, base, tip, native="native-b", **extra):
    p.request(f"/w/tasks/{tid}/complete", worker_id=p.active.pop(tid), status="succeeded",
              native_session_id=native, result=dict(base_commit=base*40, commit_sha=tip*40, **extra))


@pytest.mark.parametrize("move", [False, True])
def test_local_history_survives_query(pool, move):
    from server import app as s
    p = pool
    p.register(A)
    p.register(B)
    holder, spare = (B, A) if move else (A, B)
    tid = send(p, repo=REPO["repo"], base_ref="main")["id"]
    origin = p.take(A, tid)
    if move:
        finish_repo(p, tid, "a", "a", OLD)
        p.block("quota")
        tid = send(p)["id"]
        original = p.take(B, tid)
        assert original["handoff"] and OLD not in str(original)
        assert original["work_subdir"] != origin["work_subdir"]
    else:
        original = origin
    finish_repo(p, tid, "a", "b")
    query = send(p, "what did you do?")["id"]
    got = p.take(holder, query)
    assert got["work_subdir"] != original["work_subdir"]
    assert got["native_session_id"] == "native-b" and OLD not in str(got)
    assert "resume_commit" not in got and "start_from" not in got
    finish_repo(p, query, "a", "a", push={"skipped": "no_changes"})
    assert s.session_keeps(s.get_task(query))
    last = send(p)["id"]
    p.request("/w/offline", worker_id=holder)
    p.online.remove(holder)
    if move:
        p.request("/w/heartbeat", worker_id=A, usage={CODE: {"health": "ok"}})
    p.advance(901)
    resumed = p.take(spare, last)
    assert resumed["work_subdir"] != original["work_subdir"] and "resume_commit" not in resumed
    assert "what did you do?" in resumed["prompt"] and "b"*40 not in resumed["prompt"]


@pytest.mark.parametrize("change", [dict(base_ref="other"), dict(push=True), dict(push="other")])
@pytest.mark.parametrize("local", [False, True])
def test_distinct_checkout(pool, change, local):
    p = pool
    p.register(A)
    tid = send(p, repo=REPO["repo"], base_ref="main")["id"]
    initial = p.take(A, tid)
    finish_repo(p, tid, "a", "b" if local else "a")
    query = send(p, **change)["id"]
    got = p.take(A, query)
    assert got["work_subdir"] != initial["work_subdir"] and "resume_commit" not in got
    assert got["native_session_id"] == "native-b" and "start_from" not in got


@pytest.mark.parametrize("local", [False, True])
def test_old_worker_no_shared_checkout(pool, local):
    p = pool
    p.register(A)
    first = send(p, **({"repo": REPO["repo"]} if local else {}))["id"]
    initial = p.take(A, first)
    if local:
        finish_repo(p, first, "a", "b")
    else:
        p.finish(first, OLD)
    p.request("/w/register", host="alpha", name="w", adapters=[CODE],
              features=["slots", "prep", "attachments"])
    tid = send(p)["id"]
    got = p.take(A, tid)
    assert got["work_subdir"] != initial["work_subdir"] and "resume_commit" not in got
    assert "wb_output_isolation" not in got and "没有恢复" in got["prompt"]


def test_real_worker_keeps_unique_overlimit_output(pool, tmp_path, monkeypatch):
    import asyncio
    from pathlib import Path
    from unittest.mock import Mock
    from worker import main as worker

    p = pool
    p.request("/w/register", host="alpha", name="w", adapters=[CODE],
              features=["slots", "prep", "attachments", "wb_output_isolation"])
    runs = []
    requests = []

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()
            self.diagnostic = ""

        async def submit(self, prompt, cwd, resume=None):
            folder = Path(cwd) / "outputs"
            assert not folder.exists()
            runs.append((prompt, Path(cwd), resume))
            if len(runs) != 2:
                folder.mkdir()
                (folder / "sky.html").write_text("original" if len(runs) == 1 else "new")

        async def result(self):
            return dict(ok=True, native_session_id=OLD, final_text="outputs/sky.html", exit_code=0)

    async def post(path, body):
        requests.append(path)
        return p.client.post(path, headers={"Authorization": "Bearer synthetic-worker"}, json=body)

    monkeypatch.setitem(worker.ADAPTERS, CODE, Agent)
    w = worker.Worker.__new__(worker.Worker)
    w.__dict__.update(work_root=tmp_path / "work", worker_id=A, live_adapters={}, stopping=False,
                      busy_dirs=set(), retrying={}, adapters=[CODE], procs=Mock(), post=post)
    for prompt in ("build", "where?", "new sky"):
        tid = send(p, prompt)["id"]
        got = p.take(A, tid)
        assert got["attachments"] == [] and got["wb_output_isolation"]
        asyncio.run(w.run_task(got | {"output_max_bytes": 1}))
        assert p.request("/v1/tasks/" + tid, "GET")["status"] == "succeeded"
    assert len(runs) == 3 and [run[2] for run in runs] == [None, OLD, OLD]
    assert len({run[1] for run in runs}) == 3
    assert "上传失败" in runs[1][0] and "本机留存" in runs[1][0]
    assert (runs[0][1] / "outputs/sky.html").read_text() == "original"
    assert (runs[2][1] / "outputs/sky.html").read_text() == "new"
    assert not any(path.endswith("/attachments") for path in requests)


def test_unpublished_checkpoint_survives_unchanged_completion(pool):
    p = pool
    root = start(p, repo=REPO["repo"])
    p.register(B)
    tid = send(p)["id"]
    p.take(A, tid)
    p.request(f"/w/tasks/{tid}/complete", worker_id=p.active.pop(tid), status="failed", error_code="AGENT_SIGTERM",
              result=dict(commit_sha="c"*40, base_commit="a"*40))
    assert p.take(A, tid)["resume_commit"] == "c"*40
    finish_repo(p, tid, "c", "c", OLD)
    query = send(p)["id"]
    got = p.take(A, query)
    assert "resume_commit" not in got and got["work_subdir"] != root["work_subdir"]
    finish_repo(p, query, "a", "a", OLD)
    p.block("offline")
    moved = p.take(B, send(p)["id"])
    assert "start_from" not in moved and "c"*40 not in moved["prompt"]


@pytest.mark.parametrize("proof", ["skipped", "other_branch", "confirmed"])
def test_previous_local_head_release_needs_matching_push(pool, proof):
    p = pool
    p.register(A)
    p.register(B)
    tid = send(p, repo=REPO["repo"], push="feature")["id"]
    first = p.take(A, tid)
    finish_repo(p, tid, "a", "b", OLD)
    query = send(p)["id"]
    assert p.take(A, query)["work_subdir"] != first["work_subdir"]
    evidence = dict(branch="other" if proof == "other_branch" else "feature", pushed=True, commit_sha="b"*40)
    if proof == "skipped":
        evidence = {"skipped": "no_changes"}
    finish_repo(p, query, "b", "b", OLD, push=evidence)
    p.block("offline")
    tid = send(p)["id"]
    got = p.take(B, tid)
    assert got["handoff"] and OLD not in str(got)
    assert ("b"*40 in got["prompt"]) == (proof == "confirmed")
    assert ("start_from" in got) == (proof == "confirmed")


def test_no_unverified_local_reference(tmp_path):
    from worker.main import isolate_workbench_outputs
    root = tmp_path / "work"
    directory = root / "projects" / PROJECT / "t_one"
    directory.mkdir(parents=True)
    first = dict(id="t_one", wb_output_isolation="scope-one")
    assert not isolate_workbench_outputs(root, directory, first)
    outputs = directory / "outputs"
    outputs.mkdir()
    (outputs / "sky.html").write_bytes(b"keep")
    second = dict(id="t_two", wb_previous="t_one", wb_output_isolation="scope-two")
    assert not isolate_workbench_outputs(root, directory, second)
    assert not list(directory.rglob("sky.html"))
    assert [f.read_bytes() for f in root.rglob("sky.html")] == [b"keep"]
    elsewhere = tmp_path / "synthetic"
    elsewhere.mkdir()
    (elsewhere / "keep").write_bytes(b"safe")
    outputs.symlink_to(elsewhere, target_is_directory=True)
    assert not isolate_workbench_outputs(root, directory, dict(first, wb_previous="t_two", wb_output_isolation="scope-two"))
    assert not outputs.is_symlink() and (elsewhere / "keep").read_bytes() == b"safe"


@pytest.mark.parametrize("head", ["local", "stale", "missing"])
def test_new_station_worker_preserves_unpublished_git(pool, tmp_path, monkeypatch, head):
    import asyncio
    import subprocess
    from pathlib import Path
    from unittest.mock import Mock
    from worker import main as worker
    from server import app as s

    p = pool
    start(p, repo=REPO["repo"], base_ref="main")
    p.register(B)
    p.block("quota")
    tid = send(p)["id"]
    moved = p.take(B, tid)
    assert moved["handoff"] and OLD not in str(moved)
    work = tmp_path / "work"
    repo = work / moved["work_subdir"] / "repo"
    repo.mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", "-c", "user.email=test@example.invalid", "-c", "user.name=test", *args],
                       check=True, cwd=repo)

    git("init", "-q")
    # A real managed checkout: borrows objects from the worker mirror and names its origin.
    (tmp_path / "mirror" / "objects").mkdir(parents=True)
    (repo / ".git/objects/info").mkdir(parents=True, exist_ok=True)
    (repo / ".git/objects/info/alternates").write_bytes(
        os.fsencode((tmp_path / "mirror" / "objects").resolve()) + b"\n")
    git("remote", "add", "origin", "synthetic")
    git("commit", "-qm", "base", "--allow-empty")
    import shutil
    base = worker.prep.head(repo)
    baseline = tmp_path / "baseline"
    shutil.copytree(repo, baseline)
    git("commit", "-qm", "local", "--allow-empty")
    sha = worker.prep.head(repo)
    p.request(f"/w/tasks/{tid}/complete", worker_id=p.active.pop(tid), status="succeeded",
              native_session_id="new-native-b", result=dict(base_commit=base, commit_sha=sha))
    if head == "stale":
        git("checkout", "--detach", "-q", base)
    elif head == "missing":
        repo.rename(repo.with_name("saved-repo"))
    tid = send(p)["id"]
    got = p.take(B, tid)
    assert OLD not in str(got) and "resume_commit" not in got and "start_from" not in got
    assert got["work_subdir"] != moved["work_subdir"]
    seen = []

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, prompt, cwd, resume=None):
            seen.append((Path(cwd), worker.prep.head(Path(cwd) / "repo"), resume))

        async def result(self):
            return dict(ok=True, exit_code=0)

    async def post(path, body):
        return p.client.post(path, headers={"Authorization": "Bearer synthetic-worker"}, json=body)

    monkeypatch.setattr(worker.prep, "ensure_mirror", lambda *_: (tmp_path / "mirror", "synthetic"))
    monkeypatch.setattr(worker.deps, "ensure", lambda *_: None)
    checkouts = []

    def again(mirror, url, dest, start, branch, ctx, **kwargs):
        assert dest != repo
        checkouts.append(start)
        shutil.copytree(baseline, dest)
        subprocess.run(["git", "-C", dest, "checkout", "-q", "-B", branch, base], check=True)
        return {"commit": base, "branch": branch, "base_ref": start}
    monkeypatch.setattr(worker.prep, "checkout", again)
    monkeypatch.setattr(worker.prep, "push", lambda *_: pytest.fail("must not push"))
    monkeypatch.setitem(worker.ADAPTERS, CODE, Agent)
    w = worker.Worker.__new__(worker.Worker)
    w.__dict__.update(work_root=work, worker_id=B, live_adapters={}, stopping=False, busy_dirs=set(),
                      retrying={}, adapters=[CODE], procs=Mock(), post=post)
    asyncio.run(w.run_task(got))
    assert checkouts == [got["base_ref"]] and seen == [(work / got["work_subdir"], base, "new-native-b")]
    assert s.get_task(tid)["status"] == "succeeded"
    prior = repo.with_name("saved-repo") if head == "missing" else repo
    assert worker.prep.head(prior) == (base if head == "stale" else sha)


def test_workbench_inherited_public_pin_falls_back_under_pressure(pool):
    from server import app as s
    p = pool
    p.register(A)
    p.register(B)
    s.set_machine("alpha", {"num": 4})
    s.set_machine("beta", {"num": 3})
    root = send(p, "previous instruction", pin_worker=A, **REPO)["id"]
    p.take(A, root)
    branch, sha = f"ar/{PROJECT}-{root}", "b" * 40
    p.request(f"/w/tasks/{root}/complete", worker_id=p.active.pop(root), status="succeeded",
              native_session_id=OLD, result={"final_text": "previous receipt", "commit_sha": sha,
              "push": {"pushed": True, "branch": branch, "commit_sha": sha}})
    p.request("/w/heartbeat", worker_id=A, machine={"mem_avail_mb": 4096, "mem_total_mb": 8192,
                                                    "mem": {"high": True}})
    child = send(p, "next instruction")
    assert child["continued_from"] == root and not child.get("pin_worker")
    assert p.queue_view(child["id"])["handoff_reason"] == "memory_pressure"
    got = p.take(B, child["id"])
    assert not got["native_session_id"] and got["base_ref"] == sha
    assert all(x in got["prompt"] for x in ("previous instruction", "previous receipt", branch, "next instruction"))
    assert OLD not in str(got)
