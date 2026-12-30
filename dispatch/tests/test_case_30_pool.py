"""an earlier change. TestClient, temporary database, no external login or worker."""
import pytest

from server.task_rules import RUN_INSTRUCTION
from server import slots


def test_public_capacity():
    assert slots.in_pool(True)
    assert not slots.in_pool(False)
    for state in ("private", "offline", "removed"):
        assert not slots.in_pool(True, state)


@pytest.fixture
def pool(tmp_path, monkeypatch):
    TestClient = pytest.importorskip("fastapi.testclient").TestClient
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "pool.db"))
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "test-shared")
    from server import app as ar
    monkeypatch.setattr(ar, "db", ar.DB(str(tmp_path / "pool.db")), raising=False)
    c = TestClient(ar.app)
    try:
        for role in ("admin", "member", "owner"):
            email = role + "@example.org"
            ar.db.run("INSERT INTO members(project,email,name,role) VALUES(?,?,?,?)", ar.project(), email, role, role)
            ar.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
                      ar.token_hash(role), ar.project(), email, ar.now(3600))
        yield c, ar
    finally:
        c.close()
        ar.db.conn.close()


def login(ar, role):
    return {"Cookie": ar.SESSION_COOKIE + "=" + role, "X-AR-Session": "1"}


def add(c, host="dev", name="w"):
    code = c.post("/v1/enroll", headers={"Authorization": "Bearer test-admin"}, json={}).json()["code"]
    body = {"name": name, "host": host}
    r = c.post("/w/enroll", json=dict(body, code=code)).json()
    headers = {"Authorization": "Bearer " + r["worker_token"]}
    assert c.post("/w/register", headers=headers, json=dict(body, adapters=["codex"])).is_success
    return headers


PATH = "/v1/machines/dev/pool"
W = {"worker_id": "dev:w"}


def lease(c, headers, wid="dev:w"):
    r = c.post("/w/lease?wait=0", headers=headers, json={"worker_id": wid})
    assert r.is_success, r.text
    return r.json()["task"]


def test_private_identity_and_auto(pool):
    c, ar = pool
    admin, member, owner = [login(ar, role) for role in ("admin", "member", "owner")]
    worker = add(c)
    assert c.get("/v1/slots", headers=admin).json()["total"] == 5
    assert c.get("/v1/workers", headers=admin).json()["workers"][0]["machine"]["pool_state"] == "public"
    for h in (owner, member):
        assert c.put(PATH, headers=h, json={"state": "offline"}).status_code == 403
    # a member sends only into the projects they were given
    assert c.patch("/v1/members/member@example.org", headers=admin, json={"projects": ["default"]}).is_success
    queued = c.post("/v1/tasks", headers=member, json=dict(W, prompt="pre-existing")).json()
    assert c.put(PATH, headers=admin, json={"state": "private"}).json()["members"] == ["admin@example.org"]
    assert c.get("/v1/slots", headers=admin).json()["total"] == 0
    assert c.get("/v1/workers", headers=owner).json()["workers"] == []
    m = c.get("/v1/workers", headers=admin).json()["workers"][0]["machine"]
    assert m["pool_label"] == "私用" and m["can_pin"]
    assert c.get(PATH, headers=owner).status_code == 403
    assert c.post("/v1/tasks", headers=member, json=dict(W, prompt="x", submitter="admin",
                  created_by="admin@example.org")).status_code == 403
    assert c.post("/v1/tasks", headers=admin, json={"prompt": "auto"}).is_success
    assert lease(c, worker) is None
    assert c.post("/v1/projects/default/sessions", headers=admin, json={"role": "review", "display_name": "auto", "name": "auto"}).status_code == 409
    task = c.post("/v1/tasks", headers=admin, json=dict(W, prompt="private")).json()
    assert lease(c, worker)["id"] == task["id"]
    assert c.get("/v1/slots", headers=admin).json()["running"] == 0
    assert c.put(PATH, headers=admin, json={"state": "private",
               "members": ["admin@example.org", "member@example.org"]}).is_success
    assert lease(c, worker)["id"] == queued["id"]
    assert c.get(PATH, headers=admin).json()["history"][0]["actor"] == "admin@example.org"


def test_offline_and_remove(pool):
    c, ar = pool
    admin = login(ar, "admin")
    worker, sibling, other = add(c), add(c, name="two"), add(c, "other")
    sessions = "/v1/projects/default/sessions"
    assert c.post(sessions, headers=admin, json={"role": "review", "display_name": "fixed", "name": "fixed", "worker": "dev:w", "adapter": "codex"}).is_success
    step = {"prompt": "first", "session": "default/fixed"}
    assert c.post("/v1/tasks", headers=admin, json=step).is_success
    tid = lease(c, worker)["id"]
    task = "/w/tasks/" + tid
    assert c.put(PATH, headers=admin, json={"state": "offline"}).is_success
    assert c.post("/w/heartbeat", headers=worker, json=W).is_success
    assert c.post("/v1/tasks", headers=admin, json={"prompt": "auto"}).is_success
    assert lease(c, worker) is None and lease(c, sibling, "dev:two") is None
    assert c.post(task + "/renew", headers=worker, json=W).is_success
    view = c.get("/v1/slots", headers=admin).json()
    assert view["total"] == 5 and view["running"] == 0
    assert not next(m for m in view["machines"] if m["host"] == "dev")["online"]

    def unavailable():
        assert c.get(sessions, headers=admin).json()["sessions"][0]["state_label"] == "机器不可用"
        r = c.post("/v1/tasks", headers=admin, json=step)
        assert r.status_code == 409 and r.json()["error_code"] == "MACHINE_UNAVAILABLE"
        assert lease(c, other, "other:w") is None

    assert lease(c, other, "other:w")["prompt"] == RUN_INSTRUCTION + "\n\nauto"
    unavailable()
    assert c.post(task + "/complete", headers=worker, json=dict(W, status="succeeded")).is_success
    assert c.put(PATH, headers=admin, json={"state": "public"}).is_success
    assert c.post("/v1/tasks", headers=admin, json=step).is_success
    task = "/w/tasks/" + lease(c, worker)["id"]
    assert c.put(PATH, headers=admin, json={"state": "removed"}).status_code == 409
    for role in ("owner", "member"):
        assert c.put(PATH, headers=login(ar, role), json={"state": "removed", "confirm_host": "dev"}).status_code == 403
    assert c.put(PATH, headers=admin, json={"state": "removed", "confirm_host": "dev"}).is_success
    assert c.get(PATH, headers=admin).json()["history"][0]["state"] == "removed"
    unavailable()
    for h, wid in ((worker, "dev:w"), (sibling, "dev:two")):
        assert c.post("/w/heartbeat", headers=h, json={"worker_id": wid}).status_code == 401
    assert c.post("/w/register", headers={"Authorization": "Bearer test-shared"},
                  json={"host": "dev", "name": "w"}).status_code == 401
    assert c.post("/w/lease?wait=0", headers=worker, json=W).status_code == 401
    assert c.post(task + "/renew", headers=worker, json=W).is_success
    assert c.post(task + "/complete", headers=worker, json=dict(W, status="succeeded")).is_success
    assert c.post(task + "/renew", headers=worker, json=W).status_code == 401
    assert len(c.get("/v1/workers", headers=admin).json()["workers"]) == 1
    add(c)
    assert c.post("/w/heartbeat", headers=worker, json=W).status_code == 401
    assert c.get("/v1/slots", headers=admin).json()["total"] == 10


def test_legacy_upgrade_and_shared_token(pool, tmp_path, monkeypatch):
    import sqlite3
    c, ar = pool
    path = str(tmp_path / "legacy.db")
    legacy = sqlite3.connect(path)
    legacy.execute("""CREATE TABLE workers(id TEXT PRIMARY KEY, name TEXT, host TEXT, adapters TEXT,
                    max_concurrency INT, status TEXT, last_heartbeat_at TEXT, version TEXT, created_at TEXT)""")
    legacy.execute("""INSERT INTO workers VALUES('dev:w','w','dev','["codex"]',2,'online',?,NULL,?)""",
                   (ar.now(), ar.now()))
    legacy.commit()
    legacy.close()
    db = ar.DB(path)
    original = ar.db
    monkeypatch.setattr(ar, "db", db)
    try:
        admin = {"Authorization": "Bearer test-admin"}
        shared = {"Authorization": "Bearer test-shared"}
        assert c.get("/v1/slots", headers=admin).json()["total"] == 5
        assert c.post("/w/heartbeat", headers=shared, json=W).is_success
        assert c.put(PATH, headers=admin, json={"state": "private"}).is_success
        assert c.post("/v1/tasks", headers=admin, json=dict(W, prompt="legacy")).is_success
        tid = lease(c, shared)["id"]
        assert c.put(PATH, headers=admin, json={"state": "removed", "confirm_host": "dev"}).is_success
        assert c.post("/w/lease?wait=0", headers=shared, json=W).status_code == 401
        assert c.post(f"/w/tasks/{tid}/complete", headers=shared, json=dict(W, status="succeeded")).is_success
        assert c.post("/w/register", headers=shared, json={"host": "dev", "name": "new"}).status_code == 401
        assert c.post("/w/register", headers=shared, json={"host": "other", "name": "w"}).is_success
    finally:
        db.conn.close()
        monkeypatch.setattr(ar, "db", original)


def test_private_project_session(pool):
    c, ar = pool
    admin, member = login(ar, "admin"), login(ar, "member")
    worker = add(c)
    assert c.put(PATH, headers=admin, json={"state": "private"}).is_success
    path = "/v1/projects/default/sessions"
    assert c.post(path, headers=admin, json={"role": "review", "display_name": "mine", "name": "mine", "worker": "dev:w", "adapter": "codex"}).is_success
    step = {"prompt": "continue", "session": "default/mine"}
    assert c.post("/v1/tasks", headers=member, json=step).status_code == 403
    assert c.post("/v1/tasks", headers=admin, json={"prompt": "auto", "project": "default"}).is_success
    assert lease(c, worker) is None
    assert c.post("/v1/tasks", headers=admin, json=step).is_success
    assert lease(c, worker)["prompt"] == RUN_INSTRUCTION + "\n\ncontinue"
    add(c, "other")
    r = c.post(path, headers=admin, json={"role": "review", "display_name": "auto", "name": "auto"})
    assert r.json()["worker_id"] == "other:w", r.text


def test_connector_uses_bound_member_not_display_name(pool):
    c, ar = pool
    worker = add(c)
    assert c.put(PATH, headers=login(ar, "admin"), json={"state": "private"}).is_success
    for owner, expected in [(None, 403), ("admin@example.org", 201)]:
        _, key = ar.issue_client_key("admin", "submitter", "program", None, None, owner_email=owner)
        headers = {"Authorization": "Bearer " + key}
        r = c.post("/v1/tasks", headers=headers, json=dict(W, prompt="pin", project="default"))
        assert r.status_code == expected, r.text
        assert c.put(PATH, headers=headers, json={"state": "public"}).status_code == 403
    assert lease(c, worker)["id"] == r.json()["id"]
