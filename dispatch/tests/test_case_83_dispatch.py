"""exercise real lease and completion paths against isolated SQLite."""
import re

import pytest
from fastapi.testclient import TestClient
from page_source import chinese

ADMIN = {"Authorization": "Bearer admin83"}
WORKER = {"Authorization": "Bearer worker83"}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin83")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker83")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "db")), raising=False)
    c = TestClient(s.app, headers=ADMIN)
    register(c)
    s.project_repositories.grant(s.db, "default", "org/repo", "org/repo")
    yield s, c
    c.close()
    s.db.conn.close()


def register(c, host="one"):
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", max_concurrency=10,
               adapters=["claude_code", "codex"], features=["slots", "prep"]))
    assert r.is_success, r.text


def submit(c, **kw):
    r = c.post("/v1/tasks", json=dict(prompt="job", max_attempts=2, **kw))
    assert r.is_success, r.text
    return r.json()["id"]


def lease(c, host="one"):
    return c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": host+":w"}).json()["task"]


@pytest.mark.parametrize("adapter", [None, "codex"])
def test_pin(runtime, adapter):
    s, c = runtime
    s.op_project_create(s.ProjectIn(name="studio"))
    s.db.run("UPDATE projects SET default_adapter='claude_code', concurrency_limit=1 WHERE name='studio'")
    s.db.run("UPDATE projects SET reserved_slots=10 WHERE name='default'")
    s.apply_usage_report("one", {"claude_code": {"health": "quota"}})
    tid = submit(c, project="studio", pin_worker="one:w", adapter=adapter)
    assert not s.get_task(tid)["policy_overridden"] and s.get_task(tid)["prefer"] == adapter
    assert lease(c)["adapter"] == "codex"
    next_id = submit(c, project="studio", pin_worker="one:w")
    # The project limit is a borrowing threshold. An explicit pin bypasses the public reserve.
    assert s.reserve_full("studio", 1)
    assert lease(c)["id"] == next_id
    shared = submit(c, project="studio")
    assert lease(c) is None
    assert s.get_task(shared)["status"] == "queued"


def fail(c, tid, host="one", code="AGENT_FAILED", **result):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(worker_id=host+":w", status="failed",
               error_code=code, result=result))
    assert r.is_success, r.text
    return r.json()


def test_repo_cache(runtime):
    s, c = runtime
    register(c, "two")
    tid = submit(c, repo="Org/Repo.git")
    assert lease(c)["id"] == tid
    assert fail(c, tid, code="REPO_AUTH")["status"] == "queued"
    assert "没有该仓库权限，已改派" in s.receipts.history(s.db, tid)[-1]["message"]
    assert lease(c) is None
    assert lease(c, "two")["attempt"] == 0
    assert fail(c, tid, "two", "REPO_AUTH")["status"] == "failed"
    error = s.get_task(tid)["error_msg"]
    assert "one:w" in error and "two:w" in error
    assert c.get("/v1/workers").json()["workers"][0]["repo_denials"] == ["org/repo"]
    assert c.delete("/v1/workers/two:w/repo-denials?repo=org/repo").is_success
    next_id = submit(c, repo="https://github.com/org/repo")
    assert lease(c) is None
    assert lease(c, "two")["id"] == next_id
    register(c)
    assert not s.db.all("SELECT * FROM repo_denials")


def test_repo_expiry(runtime):
    s, c = runtime
    tid = submit(c, repo="Org/Repo")
    lease(c)
    fail(c, tid, code="REPO_AUTH")
    assert s.get_task(tid)["attempt"] == 0
    s.db.run("UPDATE repo_denials SET expires_at=?", s.now(-1))
    assert submit(c, repo="Org/Repo") == lease(c)["id"]


@pytest.mark.parametrize("result", [
    {"model_limited": {"model": "5-hour", "resets_at": "6:20am"}},
    {"fallback_limited": True, "resets_at": "6:20am"},
    {"final_text": "You've hit your 5-hour limit · resets 6:20am"},
])
def test_quota(runtime, result):
    # QUOTA-PAUSE: an order pinned to the machine with a free executor choice moves to the machine's other
    # executor (one that named its executor waits: tests/test_quota_pause.py)
    s, c = runtime
    tid = submit(c, pin_worker="one:w")
    assert lease(c)["adapter"] == "claude_code"
    assert fail(c, tid, **result)["status"] == "queued"
    s.apply_usage_report("one", {"claude_code": {"health": "ok"}})
    assert s.blocked_adapters("one") == {"claude_code"}
    new = lease(c)
    assert (new["adapter"], new["attempt"]) == ("codex", 0)
    assert re.search(r"Claude 额度已用完（1[34]:20 UTC 重置），已改用 Codex", s.receipts.history(s.db, tid)[-2]["message"])   # 6:20am Pacific
    s.db.run("UPDATE adapter_usage SET quota_until=?", s.now(-1))
    assert not s.blocked_adapters("one")


def test_reset():
    from datetime import datetime, timezone
    from common.executor_limits import reset_time
    now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
    assert reset_time("6:20am (America/Los_Angeles)", now, timezone.utc) == now.replace(hour=14, minute=20)
    assert reset_time("unknown", now, timezone.utc) == now.replace(hour=13)


@pytest.mark.parametrize("exit_code", [143, 137, -15, -9])
def test_interrupt(runtime, exit_code):
    s, c = runtime
    tid = submit(c, repo="org/repo")
    lease(c)
    assert fail(c, tid, exit_code=exit_code, commit_sha="a"*40)["status"] == "queued"
    retry = lease(c)
    assert retry["attempt"] == 0 and retry["resume_commit"] == "a"*40
    for attempt in (0, 1):
        assert fail(c, tid, exit_code=exit_code)["status"] == "queued"
        assert lease(c)["attempt"] == attempt
    assert fail(c, tid, exit_code=exit_code)["status"] == "failed"
    assert s.get_task(tid)["error_code"] == "AGENT_SIGTERM"


def test_no_auto_retry(runtime):
    s, c = runtime
    tid = submit(c, no_auto_retry=True)
    lease(c)
    assert fail(c, tid, exit_code=143)["status"] == "failed"
    assert s.get_task(tid)["error_code"] == "NEEDS_CONFIRM"


def test_checkpoint(tmp_path):
    import subprocess
    from worker import prep
    repo, mirror = tmp_path / "repo", tmp_path / "mirror"

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "-q", str(repo))
    git("init", "--bare", "-q", str(mirror))
    git("-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com",
        "commit", "--allow-empty", "-m", "save")
    sha = git("-C", str(repo), "rev-parse", "HEAD")
    assert prep.checkpoint(mirror, repo, "t_83", sha)
    assert prep.fetch_ref(mirror, sha) == sha


def test_pending_upgrade_does_not_block_sibling(runtime):
    s, c = runtime
    r = c.post("/w/register", headers=WORKER, json=dict(
        host="one", name="second", adapters=["codex"], features=["idle_upgrade"], upgrade_pending=True))
    assert r.is_success, r.text
    assert s.require_worker("one:second")["upgrade_pending"]
    tid = submit(c, pin_worker="one:w")
    assert lease(c)["id"] == tid


def test_cached_pin_and_numbered_receipt(runtime):
    s, c = runtime
    register(c, "two")
    s.db.run("INSERT OR REPLACE INTO machines(host,num) VALUES('one',3)")
    tid = submit(c, repo="org/repo", pin_worker=f"{3:d}#")
    assert lease(c)["id"] == tid
    assert fail(c, tid, code="REPO_AUTH")["status"] == "queued"
    later = submit(c, repo="git@github.com:ORG/Repo.git", pin_worker=f"{3:d}#")
    assert s.receipts.history(s.db, tid)[-1]["message"] == f"{3:d}# 没有该仓库权限，等待解除指定或恢复授权"
    # A cached denial prevents the second checkout without a new failed attempt.
    assert s.repo_denied(s.get_task(later), {"id": "one:w"})
    assert lease(c) is None
    assert not s.get_task(later)["attempt"]
    for task in (tid, later):
        assert s.get_task(task)["pin_worker"] == "one:w"
        assert lease(c, "two") is None
        released = c.post(f"/v1/tasks/{task}/release-pin")
        assert released.is_success, released.text
        assert lease(c, "two")["id"] == task
        c.post(f"/w/tasks/{task}/complete", headers=WORKER, json=dict(worker_id="two:w", status="succeeded"))


def test_machine_panel_permission_warning():
    from pathlib import Path
    page = chinese((Path(__file__).parents[1] / "server/static/admin.html").read_text())
    panel = page.split("function machinePanel(", 1)[1].split("function renderSlots(", 1)[0]
    assert panel.index("machineHead") < panel.index("repoWarnings(m.host)") < panel.index("machineMetrics")
    # 「清除」 became the block that says what is missing and checks again (tests/test_repo_access_page.py)
    assert "无 GitHub 权限：" in page and "/v1/repo-access/recheck" in page


def test_numbered_pin_bypasses_unrelated_project_session(runtime):
    s, c = runtime
    register(c, "two")
    s.db.run("INSERT OR REPLACE INTO machines(host,num) VALUES('one',3)")
    s.op_project_create(s.ProjectIn(name="studio"))
    session = c.post("/v1/projects/studio/sessions", json=dict(
        name="elsewhere", worker="two:w", adapter="claude_code", role="review", display_name="elsewhere"))
    assert session.is_success, session.text
    tid = submit(c, project="studio", pin_worker=f"{3:d}#", adapter="codex")
    s.db.run("UPDATE tasks SET created_at=? WHERE id=?", s.now(-310), tid)
    s.reap_waiting()
    waiting = s.receipts.history(s.db, tid)[-1]
    assert waiting["type"] == "waiting" and waiting["reason"] == "awaiting_lease"
    assert waiting["worker_id"] == "one:w" and "ahead" not in waiting
    assert lease(c, "two") is None
    got = lease(c)
    assert (got["id"], got["adapter"], got["session_key"]) == (tid, "codex", None)


def test_pin_follows_policy_then_skips_full_adapter(runtime):
    s, c = runtime
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('one','codex',1)")
    for expected in ("codex", "claude_code"):
        tid = submit(c, pin_worker="one:w", task_type="other")
        got = lease(c)
        assert (got["id"], got["adapter"]) == (tid, expected)


def test_worker_resumes_committed_head(runtime, tmp_path, monkeypatch):
    import asyncio
    import subprocess
    from pathlib import Path
    from unittest.mock import Mock
    from worker import main as worker

    s, c = runtime
    source, mirror = tmp_path / "source", tmp_path / "mirror"

    def git(*args):
        return subprocess.check_output(["git", *map(str, args)], text=True).strip()

    git("init", "-q", source)
    git("-C", source, "-c", "user.name=test", "-c", "user.email=test@example.com",
        "commit", "--allow-empty", "-m", "base")
    git("clone", "--bare", source, mirror)
    monkeypatch.setattr(worker.prep, "ensure_mirror", lambda *_: (mirror, str(source)))
    monkeypatch.setattr(worker.deps, "ensure", lambda *_: None)
    prompts = []

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, prompt, cwd, **kwargs):
            repo = Path(cwd) / "repo"
            prompts.append((prompt, worker.prep.head(repo)))
            if len(prompts) == 1:
                git("-C", repo, "commit", "--allow-empty", "-m", "partial")

        async def result(self):
            return dict(ok=len(prompts) == 2, exit_code=137 if len(prompts) == 1 else 0)

    async def post(path, body):
        return c.post(path, headers=WORKER, json=body)

    monkeypatch.setitem(worker.ADAPTERS, "codex", Agent)
    w = worker.Worker.__new__(worker.Worker)
    w.__dict__.update(work_root=tmp_path, worker_id="one:w", live_adapters={}, stopping=False,
                      busy_dirs=set(), retrying={}, adapters=["codex"], procs=Mock(), post=post)
    tid = submit(c, repo="org/repo", adapter="codex", base_ref=worker.prep.head(source))
    asyncio.run(w.run_task(lease(c)))
    retry = lease(c)
    assert retry and retry["attempt"] == 0
    asyncio.run(w.run_task(retry))
    assert s.get_task(tid)["status"] == "succeeded"
    assert prompts[1][1] == retry["resume_commit"] != prompts[0][1]
    # A reused checkout is described by its original base and short current HEAD.
    assert f"基于 {prompts[0][1]} 的 {retry['resume_commit'][:7]}" in prompts[1][0]


def test_cross_machine_quota(runtime):
    s, c = runtime
    register(c, "two")
    s.apply_usage_report("one", {"claude_code": {"health": "quota"}})
    # QUOTA-PAUSE: not pinned, so it may go to another machine with the executor it named (a pinned one waits)
    tid = submit(c, adapter="codex")
    assert lease(c)["adapter"] == "codex"
    earliest = s.now(3600)
    assert fail(c, tid, error="You've hit your 5-hour limit")["status"] == "queued"
    reset = s.db.one("SELECT quota_until FROM adapter_usage WHERE host='one' AND adapter='codex'")
    assert earliest <= reset["quota_until"] <= s.now(3600)
    assert lease(c) is None
    new = lease(c, "two")
    assert (new["id"], new["attempt"]) == (tid, 0)
    retry = s.receipts.history(s.db, tid)[-2]
    assert retry["to_worker"] == "two:w" and "Codex 额度已用完" in retry["message"]
    # Quota redirects and both free interruptions must not inflate the charged attempt.
    for exit_code, attempt in [(143, 0), (-9, 0), (137, 1)]:
        assert fail(c, tid, "two", exit_code=exit_code)["status"] == "queued"
        assert s.receipts.history(s.db, tid)[-1]["attempt"] == s.get_task(tid)["attempt"] == attempt
        assert lease(c, "two")["attempt"] == attempt


def test_auto_session_can_redispatch(runtime):
    s, c = runtime
    register(c, "two")
    s.op_project_create(s.ProjectIn(name="studio"))
    for name in ("one", "two"):
        session = c.post("/v1/projects/studio/sessions", json=dict(
            name=name, worker=name + ":w", adapter="codex", role="review", display_name=name))
        assert session.is_success, session.text
    tid = submit(c, project="studio")
    assert lease(c)["session_key"] == "ps:studio/one"
    assert fail(c, tid, model_limited=True)["status"] == "queued"
    assert lease(c, "two")["session_key"] == "ps:studio/two"


def test_codex_quota_on_stderr():
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from adapters.codex import CodexAdapter
    from common.executor_limits import limit_info

    async def run():
        agent = CodexAdapter(AsyncMock())
        agent.proc = Mock(stderr=asyncio.StreamReader())
        agent.proc.stderr.feed_data(b"You've hit your 5-hour limit\n")
        agent.proc.stderr.feed_eof()
        await agent._pump_stderr()
        assert limit_info({}, agent.diagnostic)

    asyncio.run(run())
