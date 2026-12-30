"""Pushes of a running order: visible failures, retries, and a new branch after rewritten history. Local Git only."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from common import push_policy
from test_code_delivery import W
from test_cont_quota_acceptance import PROJECT, REPO, WORKER, lease, rt, submit, task
from test_push_backup import commit, git, origin
from worker import main, prep
from page_source import chinese


def amend(repo, content):
    (repo / "file").write_text(content)
    git(repo, "commit", "-qa", "--amend", "-m", "rewritten")
    return prep.head(repo)


@pytest.fixture
def pair(origin, tmp_path):
    """A bare remote and a checkout with its base commit."""
    remote, repo = tmp_path / "remote.git", tmp_path / "checkout"
    git(tmp_path, "clone", "-q", "--bare", str(origin), str(remote))
    git(tmp_path, "clone", "-q", str(remote), str(repo))
    return SimpleNamespace(remote=remote, repo=repo, url=str(remote), base=prep.head(repo))


def tip(remote, branch):
    return git(remote, "for-each-ref", "--format=%(objectname)", "refs/heads/" + branch)


@pytest.mark.parametrize("name,ok", [("ar/x-2", True), ("ar/x-10", True), ("ar/x-999", True), ("ar/x", False),
                                     ("ar/x-1", False), ("ar/x-02", False), ("ar/x-1000", False),
                                     ("ar/x-rescue", False), ("ar/x-2-3", False), (None, False)])
def test_numbered_names(name, ok):
    assert push_policy.numbered(name, "ar/x") is ok
    assert not push_policy.numbered("ar/x-2", None)


def test_rewritten_history_goes_to_the_next_branch(pair):
    p = pair
    first = commit(p.repo, "file", "one")
    assert prep.push_generated(p.repo, p.url, "ar/t", p.base)["branch"] == "ar/t"
    second = amend(p.repo, "two")
    proof = prep.push_generated(p.repo, p.url, "ar/t", p.base)
    assert proof == {"pushed": True, "branch": "ar/t-2", "commit_sha": second}
    assert (tip(p.remote, "ar/t"), tip(p.remote, "ar/t-2")) == (first, second)   # nothing was forced
    third = commit(p.repo, "more", "three")   # a retry that knows only the first name finds the order's own -2
    assert prep.push_generated(p.repo, p.url, "ar/t", p.base)["branch"] == "ar/t-2"
    fourth = amend(p.repo, "four")
    assert prep.push_generated(p.repo, p.url, "ar/t", p.base, "ar/t-2")["branch"] == "ar/t-3"
    assert (tip(p.remote, "ar/t-2"), tip(p.remote, "ar/t-3")) == (third, fourth)


def test_shared_name_never_moves_an_existing_branch(pair):
    p = pair
    commit(p.repo, "file", "one")
    prep.push(p.repo, p.url, "ar/session", p.base)
    git(p.remote, "branch", "ar/session-2", p.base)   # another session of that name: a fast-forward would fit
    amend(p.repo, "two")
    assert prep.push_generated(p.repo, p.url, "ar/session", p.base, own=False)["branch"] == "ar/session-3"
    assert tip(p.remote, "ar/session-2") == p.base


def test_other_refusals_do_not_change_the_branch(pair):
    p = pair
    hook = p.remote / "hooks/pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    commit(p.repo, "file", "one")
    proof = prep.push_generated(p.repo, p.url, "ar/t", p.base)
    assert proof["error"] == "PUSH_FAILED" and proof["branch"] == "ar/t" and "diverged" not in proof
    assert prep.push_reason(proof) == "远端规则拒绝了推送"
    assert not git(p.remote, "branch", "--list", "ar/*")


def periodic(monkeypatch, repo, results, *, stop_after, base="b" * 40):
    """Run periodic_push over scripted results. -> (calls, events, log lines, target)"""
    calls, events, lines, target = [], [], [], {}
    monkeypatch.setattr(main, "PUSH_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(main, "log", lines.append)

    async def run():
        done = asyncio.Event()
        loop = asyncio.get_running_loop()

        def push(dest, url, branch, start, timeout=None, **_):
            calls.append((branch, timeout))
            if len(calls) >= stop_after:
                loop.call_soon_threadsafe(done.set)
            result = results[min(len(calls), len(results)) - 1]
            if isinstance(result, Exception):
                raise result
            return dict(result, branch=branch)

        async def emit(kind, payload):
            events.append((kind, payload))

        monkeypatch.setattr(prep, "push", push)
        await asyncio.wait_for(main.periodic_push(repo, "url", "ar/t", base, done, lambda: False,
                                                  tid="t_1", emit=emit, target=target), 20)

    asyncio.run(run())
    return calls, events, lines, target


TIMEOUT = {"pushed": False, "error": "PUSH_FAILED", "detail": "git push timed out"}
DENIED = {"pushed": False, "error": "PUSH_FAILED", "detail": "fatal: Authentication failed for <url>"}


def test_timeout_is_said_once_then_retried(monkeypatch, origin):
    sha = prep.head(origin)
    ok = {"pushed": True, "commit_sha": sha}
    calls, events, lines, target = periodic(monkeypatch, origin, [TIMEOUT, TIMEOUT, TIMEOUT, ok], stop_after=4)
    assert calls == [("ar/t", 120)] * 4
    assert [kind for kind, _ in events] == ["push_note"] * 2   # never a push event: that is delivery evidence
    assert "推送超时" in events[0][1]["text"] and "自动重试" in events[0][1]["text"]
    assert "已恢复" in events[1][1]["text"] and "error" not in events[1][1]
    assert sum("推送超时" in line and "t_1" in line for line in lines) == 3   # the log has every round
    assert target == {"branch": "ar/t"}


def test_each_reason_once_and_no_credentials(monkeypatch, origin):
    leak = dict(DENIED, detail="fatal: Authentication failed secret-detail")
    calls, events, lines, _ = periodic(monkeypatch, origin, [TIMEOUT, leak, TIMEOUT, leak, OSError("secret-path")],
                                       stop_after=7)
    texts = [e["text"] for _, e in events]
    assert len(calls) == 7 and len(texts) == 3
    assert "推送超时" in texts[0] and "没有推送权限" in texts[1] and "推送检查出错" in texts[2]
    assert "secret" not in str(events) and "secret-path" not in str(lines)


def test_real_timeout_kills_git_and_reports(pair, monkeypatch):
    p = pair
    hook = p.remote / "hooks/pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexec sleep 5\n")
    hook.chmod(0o755)
    sha = commit(p.repo, "file", "one")
    proof = prep.push_generated(p.repo, p.url, "ar/t", p.base, timeout=0.5)
    assert prep.push_reason(proof) == "推送超时" and not proof["pushed"]
    hook.unlink()
    assert prep.push_generated(p.repo, p.url, "ar/t", p.base, timeout=30)["commit_sha"] == sha


@pytest.fixture
def order(rt, origin, tmp_path, monkeypatch):
    """One order end to end: real git pushes to a bare remote, the real server over ASGI."""
    s, c, key = rt
    remote, mirror = tmp_path / "remote.git", tmp_path / "mirror"
    git(tmp_path, "clone", "-q", "--bare", str(origin), str(remote))
    git(tmp_path, "init", "-q", "--bare", str(mirror))
    git(mirror, "remote", "add", "origin", str(remote))
    monkeypatch.setattr(prep, "ensure_mirror", lambda *_: (mirror, str(remote)))
    monkeypatch.setattr(main.deps, "ensure", lambda *_: None)
    monkeypatch.setattr(main, "PUSH_INTERVAL_SECONDS", 0.05)
    prompts = []

    def run(work, push=True, reply=None, features=None):
        tid = submit(c, key, repo=REPO, base_ref="main", push=push, task_type="coding", prompt="implement")
        if features is None:
            job = lease(c, W)
        else:
            job = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": W, "features": features}).json()["task"]
        assert job["id"] == tid
        job["attachments"] = []

        class Agent:
            def __init__(self, emit):
                self.native_ids = set()

            async def submit(self, prompt, cwd, **kwargs):
                prompts.append(prompt)
                self.repo = Path(cwd) / "repo"

            async def result(self):
                await work(self.repo, f"ar/{PROJECT}-{tid}")
                return dict(reply or dict(ok=True, exit_code=0, final_text="done"))

        async def post(path, body):
            return c.post(path, headers=WORKER, json=body)

        monkeypatch.setitem(main.ADAPTERS, "claude_code", Agent)
        w = main.Worker.__new__(main.Worker)
        w.__dict__.update(work_root=tmp_path / "work", worker_id=W, live_adapters={}, stopping=False,
                          busy_dirs=set(), retrying={}, adapters=["claude_code"], procs=Mock(), post=post,
                          claude_fallback=None)
        asyncio.run(w.run_task(job))
        return tid, task(c, key, tid)

    async def until(branch, sha):
        for _ in range(400):
            if tip(remote, branch) == sha:
                return
            await asyncio.sleep(0.025)
        raise AssertionError(f"{branch} never reached {sha}")

    return SimpleNamespace(run=run, until=until, remote=remote, s=s, c=c, key=key, prompts=prompts)


def notes(s, tid):
    return [e["text"] for e in s.code_delivery.lease_events(s, {"id": tid}, "push_note")]


@pytest.mark.parametrize("when", ["running", "final"])
def test_rewritten_order_is_delivered_on_the_new_branch(order, when):
    o, shas = order, []

    async def work(repo, own):
        shas.append(commit(repo, "file", "first"))
        await o.until(own, shas[0])
        shas.append(amend(repo, "second"))
        if when == "running":
            await o.until(own + "-2", shas[1])
            shas.append(commit(repo, "more", "after"))

    tid, row = o.run(work)
    own = f"ar/{PROJECT}-{tid}"
    assert row["status"] == "succeeded" and row["delivery"] == "delivered", row.get("error_msg")
    assert row["result"]["branch"] == own + "-2" and row["result"]["commit_sha"] == shas[-1]
    assert row["result"]["push"] == {"pushed": True, "branch": own + "-2", "commit_sha": shas[-1]}
    assert (tip(o.remote, own), tip(o.remote, own + "-2")) == (shas[0], shas[-1])
    assert not tip(o.remote, own + "-3")
    assert o.s.db.all("SELECT branch,commit_sha FROM merge_requests WHERE task_id=?", tid) == [
        dict(branch=own + "-2", commit_sha=shas[-1])]
    if when == "running":
        assert len(notes(o.s, tid)) == 1 and "已改推到 " + own + "-2" in notes(o.s, tid)[0]
        assert row["push_note"] == notes(o.s, tid)[0]
    # A continuation starts from what was really delivered.
    child = submit(o.c, o.key, continue_from=tid, task_type="coding", prompt="next")
    got = lease(o.c, W)
    assert got["id"] == child and got["base_ref"] == shas[-1]


def test_interrupted_rewritten_order_keeps_its_checkpoint(order):
    o, shas = order, []

    async def work(repo, own):
        shas.append(commit(repo, "file", "first"))
        await o.until(own, shas[0])
        shas.append(amend(repo, "second"))

    tid, row = o.run(work, reply=dict(ok=False, exit_code=1, api_error_status=429, resets_at="6pm",
                                      final_text="You've hit your limit"))
    cp = row["stops"][-1]
    assert cp["published"] is True and cp["commit_sha"] == shas[1], cp
    assert cp["published_branch"] == f"ar/{PROJECT}-{tid}-2"
    retry = lease(o.c, "two:w")   # another machine goes on from the rewritten commit
    assert retry["id"] == tid and retry["base_ref"] == shas[1] and retry["published_checkpoint"]
    assert o.s.code_delivery.verified_checkpoint(o.s, o.s.get_task(tid), cp)


def test_explicit_target_is_left_as_it_was(order):
    o, shas = order, []
    other = {}

    async def work(repo, own):
        shas.append(commit(repo, "file", "first"))
        await o.until(own, shas[0])
        shas.append(amend(repo, "second"))
        await o.until(own + "-2", shas[1])   # only the backup moves on

    # The named target already holds an unrelated commit.
    tree = git(o.remote, "rev-parse", "main^{tree}")
    other["sha"] = git(o.remote, "commit-tree", tree, "-m", "unrelated")
    git(o.remote, "update-ref", "refs/heads/review/explicit", other["sha"])
    tid, row = o.run(work, push="review/explicit")
    assert row["status"] == "failed" and row["error_code"] == "DELIVERY_PUSH_FAILED"
    assert row["result"]["push"]["branch"] == "review/explicit" and row["result"]["push"]["pushed"] is False
    assert row["result"]["branch"] == f"ar/{PROJECT}-{tid}"
    assert tip(o.remote, "review/explicit") == other["sha"] and not tip(o.remote, "review/explicit-2")

    shas.clear()
    git(o.remote, "update-ref", "-d", "refs/heads/review/explicit")
    tid, row = o.run(work, push="review/explicit")
    assert row["status"] == "succeeded" and row["result"]["branch"] == f"ar/{PROJECT}-{tid}"
    assert tip(o.remote, "review/explicit") == shas[1] == row["result"]["push"]["commit_sha"]


def test_server_refuses_foreign_or_mismatched_numbered_branches(rt):
    s, _, _ = rt
    t = dict(id="t_" + "1" * 16, project="p", psession=None, push="1", branch_repair=None)
    own = f"ar/p-{t['id']}"
    assert s.code_delivery.allowed(t, own + "-2") and s.code_delivery.allowed(t, own)
    for name in (own + "-1", own + "-rescue", "ar/p-t_" + "2" * 16 + "-2", "main-2", None, 2):
        assert not s.code_delivery.allowed(t, name)
    named = dict(t, push="review/x")
    assert s.code_delivery.allowed(named, "review/x") and not s.code_delivery.allowed(named, "review/x-2")


def test_failure_is_on_the_detail_page_and_is_no_progress(rt):
    s, c, key = rt
    tid = submit(c, key, repo=REPO, base_ref="main", push=True, task_type="coding", prompt="implement")
    lease(c, W)
    before = s.get_task(tid)
    payload = {"text": "提交还没推到远端：推送超时", "error": "PUSH_FAILED"}
    assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(
        worker_id=W, events=[dict(kind="push_note", payload=payload)])).is_success
    row, after = task(c, key, tid), s.get_task(tid)
    assert row["push_note"] == payload["text"]
    assert after["status"] == before["status"] and after["last_output_at"] == before["last_output_at"]
    page = chinese((Path(s.__file__).parent / "static/admin.html").read_text(encoding="utf-8"))
    assert 'push_note: "后台推送"' in page and '["后台推送", t.push_note]' in page


def test_executor_is_told(order):
    async def work(repo, own):
        commit(repo, "file", "first")

    order.run(work)
    assert "不要 amend、rebase 或 reset，只往后加提交" in order.prompts[0]
    assert "单条命令不要超过 10 分钟" in order.prompts[0]
