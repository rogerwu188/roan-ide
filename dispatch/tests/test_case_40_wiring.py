"""an earlier change wiring. All workers, sessions and databases are local test doubles or temporary."""
import asyncio
import sqlite3

import httpx
import pytest

ADMIN = {"Authorization": "Bearer test-admin-40"}
WORKER = {"Authorization": "Bearer test-worker-40"}


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "test-worker-40")
    from worker import main
    monkeypatch.setattr(main, "available", lambda _: ["codex"])
    monkeypatch.setattr(main, "resolve_programs", lambda: {})
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **kw: None)
    return main


@pytest.mark.parametrize("machine,trusted,expected,why", [
    ("internal", True, True, ""),
    ("internal", False, False, "project"),
    ("sandbox", True, False, "machine"),
])
def test_adapter_and_retry(worker, monkeypatch, machine, trusted, expected, why):
    monkeypatch.setenv("AGENT_RUNTIME_TRUST_MODE", machine)
    flags, events = [], []

    class Adapter:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, *args, **kwargs):
            flags.append(self.trusted)

        async def result(self):
            return {"ok": True} if len(flags) > 1 else {"ok": False, "model_limited": "first"}

    async def post(path, body):
        events.extend(body.get("events", []))
        return httpx.Response(200)

    monkeypatch.setitem(worker.ADAPTERS, "codex", Adapter)
    monkeypatch.setattr(worker.probes, "candidates", lambda *_: ["second"])
    w = worker.Worker()
    w.post = post
    asyncio.run(w.run_task(dict(id="job", adapter="codex", prompt="test", trusted=trusted)))
    assert flags == [expected, expected]
    started = next(e["payload"] for e in events if e["kind"] == "started")
    assert started["run_mode"] == ("internal" if expected else "sandbox")
    assert started["run_mode_why"] == why


def test_work_root_and_reports(worker, tmp_path, monkeypatch):
    root = tmp_path / "mount"
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(root))
    monkeypatch.setenv("AGENT_RUNTIME_TRUST_MODE", "internal")
    monkeypatch.setitem(worker.config.DEFAULTS, "AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    reports = {}

    async def post(path, body):
        reports[path] = body
        return httpx.Response(200, request=httpx.Request("POST", "http://localhost" + path),
                              json={"worker_id": "fake"})

    async def check():
        w = worker.Worker()
        assert w.work_root == tmp_path and not root.exists()
        w.post = post
        await asyncio.wait_for(w.register(), 2)
        await w.send_heartbeat({})
        for path in ("/w/register", "/w/heartbeat"):
            assert reports[path]["work_root_warning"] == "工作目录回落到系统盘"
            assert reports[path]["trust_mode"] == "internal"
        root.mkdir()
        restored = worker.Worker()
        assert restored.work_root == root and restored.work_root_warning is None
        with monkeypatch.context() as patch:
            def denied(**kwargs):
                raise PermissionError()
            patch.setattr(worker.tempfile, "TemporaryFile", denied)
            assert worker.Worker().work_root == tmp_path

    asyncio.run(check())


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    path = tmp_path / "runtime.db"
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(path))
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin-40")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "test-worker-40")
    from fastapi.testclient import TestClient
    from server import app as s
    conn = sqlite3.connect(path)
    conn.executescript("""CREATE TABLE projects(name TEXT PRIMARY KEY,note TEXT,created_at TEXT,archived_at TEXT);
                          INSERT INTO projects(name) VALUES('legacy');""")
    conn.close()
    monkeypatch.setattr(s, "db", s.DB(str(path)))
    c = TestClient(s.app)
    try:
        yield c, s
    finally:
        c.close()
        s.db.conn.close()


def test_projects(runtime):
    c, s = runtime

    def login(role):
        email = role + "@example.org"
        s.db.run("INSERT INTO members(project,email,name,role) VALUES(?,?,?,?)", s.project(), email, role, role)
        s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
                 s.token_hash(role), s.project(), email, s.now(3600))
        return {"Cookie": s.SESSION_COOKIE + "=" + role, "X-AR-Session": "1"}

    def projects():
        return {p["name"]: p["trusted"] for p in c.get("/v1/projects", headers=ADMIN).json()["projects"]}

    member, owner = login("member"), login("owner")
    assert projects() == {"legacy": True, "default": True}
    assert c.post("/v1/projects", headers=member, json={"name": "mine", "trusted": True}).json()["trusted"] is True
    assert c.post("/v1/projects", headers=ADMIN, json={"name": "team"}).json()["trusted"] is True
    s.set_member_projects("owner@example.org", ["mine"], "admin")
    url = "/v1/projects/mine/trusted"
    assert c.put(url, headers=ADMIN, json={"trusted": False}).is_success
    for headers in (member, owner):
        assert c.put(url, headers=headers, json={"trusted": True}).status_code == 403
    assert projects()["mine"] is False   # only admins can grant trust
    for value in (True, False):
        assert c.put(url, headers=ADMIN, json={"trusted": value}).is_success
        assert projects()["mine"] is value


@pytest.mark.parametrize("project", [None, "legacy"])
def test_lease_and_history(runtime, project, monkeypatch):
    c, s = runtime
    monkeypatch.setenv("AGENT_RUNTIME_TRUST_HOSTS", "one, two")
    for host in ("one", "two"):
        assert c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", adapters=["codex"],
                      features=["subdir"], trust_mode="internal")).is_success
    assert c.post("/w/heartbeat", headers=WORKER, json=dict(worker_id="two:w", trust_mode="sandbox",
                  work_root_warning="工作目录回落到系统盘")).is_success
    workers = {w["id"]: w for w in c.get("/v1/workers", headers=ADMIN).json()["workers"]}
    assert workers["one:w"]["trust_mode"] == "internal"
    assert workers["two:w"]["trust_mode"] == "sandbox" and workers["two:w"]["work_root_warning"]
    tid = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "test", "project": project}).json()["id"]
    for wid, trusted, mode, why in [("one:w", True, "internal", ""), ("two:w", False, "sandbox", "machine")]:
        if not trusted:
            s.requeue_worker_tasks("one:w", "offline")
            assert c.put(f"/v1/projects/{project or 'default'}/trusted", headers=ADMIN, json={"trusted": False}).is_success
        task = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid}).json()["task"]
        assert task["id"] == tid and task["trusted"] is trusted
        event = dict(kind="started", payload=dict(run_mode=mode, run_mode_why=why))
        assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(worker_id=wid, events=[event])).is_success
        detail = c.get("/v1/tasks/" + tid, headers=ADMIN).json()
        assert (detail["run_mode"], detail["run_mode_why"]) == (mode, why)
    assert [x["run_mode"] for x in detail["run_attempts"]] == ["internal", "sandbox"]


def test_restart(runtime):
    c, s = runtime
    later = s.now(900)
    for tid, status, expiry in [("a", "leased", s.now(-10)), ("b", "running", s.now(1)), ("c", "running", later)]:
        s.db.run("INSERT INTO tasks(id,status,lease_expires_at) VALUES(?,?,?)", tid, status, expiry)
    s.db.conn.close()
    floor = s.now(300)
    with c:
        s.reap_expired_leases()
        for tid in ("a", "b", "c"):
            row = s.get_task(tid)
            assert row["status"] in ("leased", "running") and row["lease_expires_at"] >= floor
        assert s.get_task("c")["lease_expires_at"] == later


@pytest.mark.parametrize("hosts,expected", [(None, True), ("worker3", False), ("other, one", True), ("*", True), ("", False)])
def test_rollout_hosts(runtime, monkeypatch, hosts, expected):
    """分批生效: a trusted project's task is told yes only on a machine the server's host list names."""
    c, s = runtime
    if hosts is None:
        monkeypatch.delenv("AGENT_RUNTIME_TRUST_HOSTS", raising=False)
        assert s.config.DEFAULTS["AGENT_RUNTIME_TRUST_HOSTS"] == "*"
    else:
        monkeypatch.setenv("AGENT_RUNTIME_TRUST_HOSTS", hosts)
    assert c.post("/w/register", headers=WORKER, json=dict(host="one", name="w", adapters=["codex"],
                  features=["subdir"], trust_mode="internal")).is_success
    tid = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "test"}).json()["id"]
    task = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": "one:w"}).json()["task"]
    assert task["id"] == tid and task["trusted"] is expected
