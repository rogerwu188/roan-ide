"""an earlier change. Local credentials and an isolated database only."""
import pytest
from fastapi.testclient import TestClient

FLAG = "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS"
ADMIN = {"Authorization": "Bearer local-42"}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "local-42")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "local.db"))
    monkeypatch.delenv(FLAG, raising=False)
    from server import app as s
    db = s.DB(str(tmp_path / "local.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    s.op_project_create(s.ProjectIn(name="studio"))
    try:
        yield s, TestClient(s.app)
    finally:
        db.conn.close()


def login(s, role):
    email = role + "@example.org"
    s.db.run("INSERT INTO members(project,email,name,role) VALUES(?,?,?,?)", s.project(), email, "Stone", role)
    s.set_member_projects(email, ["studio"], None)
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(role), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + role, "X-AR-Session": "1"}


def test_migration(runtime, tmp_path):
    s, c = runtime
    keys = {}
    for name, project in [("Coordinator", None), ("副Coordinator1", ""), ("bound", "studio")]:
        _, keys[name] = s.issue_client_key(name, "submitter", None, None, None, project="studio")
        s.db.run("UPDATE client_keys SET project=? WHERE name=?", project, name)
    for _ in range(2):
        db = s.DB(str(tmp_path / "local.db"))
        assert {k["name"]: k["project"] for k in db.all("SELECT name,project FROM client_keys")} == {
            "Coordinator": "default", "副Coordinator1": "default", "bound": "studio"}
        db.conn.close()
    for name, key in keys.items():
        t = c.post("/v1/tasks", headers={"Authorization": "Bearer " + key}, json={"prompt": "after upgrade"}).json()
        assert t["submitter"] == name and t["project"] == ("studio" if name == "bound" else "default")


def test_route_and_reassign(runtime):
    s, c = runtime
    k = c.post("/v1/clients", headers=ADMIN, json={"name": "Coordinator"}).json()
    auth = {"Authorization": "Bearer " + k["key"]}
    path = "/v1/client-keys/" + k["id"] + "/project"
    body = {"prompt": "hello", "submitter": "fake"}
    t = c.post("/v1/tasks", headers=auth, json=body).json()
    assert t["project"] == "default"
    for extra in ({"project": "studio"}, {"session": "studio/chat"}, {"session_key": "ps:studio/chat"},
                  {"kind": "inbox", "target": "Operations", "project": "studio"}):
        r = c.post("/v1/tasks", headers=auth, json=body | extra)
        assert r.status_code == 400 and r.json()["error_code"] == "PROJECT_MISMATCH"
        assert "属于项目 默认项目，无权向 studio 提交任务" in r.json()["error_msg"]
    for url in ("sessions", "staff/inbox"):
        r = c.post("/v1/projects/studio/" + url, headers=auth, json=dict(role="work", display_name="studio-work-1", name="desk", target="desk"))
        assert r.status_code == 400 and r.json()["error_code"] == "PROJECT_MISMATCH"
    for h in (auth, login(s, "owner"), login(s, "member")):
        assert c.put(path, headers=h, json={"project": "studio"}).status_code == 403
    assert c.put(path, headers=ADMIN, json={"project": "studio"}).json()["project"] == "studio"
    for extra in ({}, {"project": "studio"}, {"kind": "inbox", "target": "Operations"}):
        assert c.post("/v1/tasks", headers=auth, json=body | extra).json()["project"] == "studio"
    old = c.get("/v1/tasks/" + t["id"], headers=ADMIN).json()
    assert old["project"] == "default"
    for row in [old, *c.get("/v1/tasks", headers=ADMIN).json()["tasks"]]:
        assert (row["client_key_id"], row["submitter"]) == (k["id"], "Coordinator")


def test_web_and_system(runtime):
    s, c = runtime
    web = login(s, "member")
    body = dict(prompt="hi", project="studio", submitter="fake")
    t = c.post("/v1/tasks", headers=web, json=body).json()
    assert (t["client_label"], t["submitter"], t["project"]) == ("后台网页", "Stone", "studio")
    assert c.post("/v1/tasks", headers=web, json=dict(body, project="default")).status_code == 403
    s.note_cleanup("local", dict(at=1, removed=0, freed_bytes=0, free_bytes=500 * 2**20), {"disk_free_mb": 500})
    assert s.db.one("SELECT target FROM tasks WHERE kind='inbox' AND created_by='disk-monitor'") == {"target": "Operations"}


def test_admin_and_compat(runtime, monkeypatch):
    s, c = runtime
    assert s.config.get(FLAG) == "0"
    monkeypatch.setattr(s.compat_api, "WAIT", 0)
    s.db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at)
                VALUES('w','w','local','["codex","claude_code"]',2,'online',?)""", s.now())
    _, key = s.issue_client_key("desk", "submitter", None, None, None, project="studio")
    for path, body in [("/v1/tasks", dict(prompt="hi")),
                       ("/v1/tasks", dict(prompt="hi", kind="inbox", target="Operations", created_by="disk-monitor")),
                       ("/v1/openai/responses", dict(input="hi", background=True)),
                       ("/v1/anthropic/v1/messages", dict(messages=[{"role": "user", "content": "hi"}]))]:
        r = c.post(path, headers=ADMIN, json=body)
        assert r.status_code == 403 and r.json()["error_code"] == "UNREGISTERED_CLIENT", r.text
        assert r.json()["error_msg"] == "提交任务需使用已注册的接入方密钥。"
        if path != "/v1/tasks":
            auth = {"Authorization": "Bearer " + key}
            r = c.post(path, headers=auth, json=dict(body, metadata={"project": "default"}))
            assert r.status_code == 400 and r.json()["error_code"] == "PROJECT_MISMATCH"
            assert c.post(path, headers=auth, json=body).is_success
        with monkeypatch.context() as patch:
            patch.setenv(FLAG, "1")
            r = c.post(path, headers=ADMIN, json=body)
            assert r.is_success, r.text
    assert s.db.one("SELECT COUNT(*) n FROM tasks WHERE submitter='desk' AND project='studio'")["n"] == 2


def test_followup_and_worker(runtime):
    s, c = runtime
    s.db.run("INSERT INTO worker_tokens(token_hash,worker_id,created_at) VALUES(?,?,?)",
             s.token_hash("worker-local"), "local:w", s.now())
    worker = {"Authorization": "Bearer worker-local"}
    r = c.post("/v1/tasks", headers=worker, json=dict(prompt="x", kind="inbox", target="Operations", submitter="Operations"))
    assert r.status_code == 201 and r.json()["client_label"] == "命令行"
    r = c.post("/v1/tasks", headers=worker, json={"prompt": "run"})
    assert r.status_code == 403 and r.json()["error_code"] == "WORKER_TOKEN_NO_RUN"
    web = login(s, "member")
    parent = c.post("/v1/tasks", headers=web, json=dict(prompt="run", project="studio", session_key="chat")).json()
    path = "/v1/tasks/" + parent["id"] + "/messages"
    assert c.post(path, headers=ADMIN, json=dict(prompt="next")).status_code == 403
    k = c.post("/v1/me/key", headers=web, json={"project": "studio"}).json()
    auth = {"Authorization": "Bearer " + k["key"]}
    step = c.post(path, headers=auth, json=dict(prompt="next")).json()
    assert step["project"] == "studio" and step["client_key_id"] and step["submitter"] == "Stone"
    ticket = c.post("/v1/tasks", headers=auth, json=dict(prompt="hi", kind="inbox", target="Operations")).json()
    redirect = "/v1/tasks/" + ticket["id"] + "/redirect"
    assert c.post(redirect, headers=ADMIN, json={"to_run": True}).status_code == 403
    converted = c.post(redirect, headers=auth, json={"to_run": True}).json()
    assert converted["client_key_id"] == step["client_key_id"] and converted["project"] == "studio"


@pytest.mark.parametrize("role,projects,expected", [
    ("admin", [], "default"),
    ("member", ["redalert"], "redalert"),
    ("member", [], None),
    ("member", ["redalert", "studio"], None),
    ("owner", ["redalert", "studio"], None),
])
@pytest.mark.parametrize("provisional", [False, True])
def test_owned_migration(runtime, tmp_path, monkeypatch, role, projects, expected, provisional):
    s, c = runtime
    s.op_project_create(s.ProjectIn(name="redalert"))
    email = role + "@example.org"
    login(s, role)
    k, key = s.issue_client_key("desk", "submitter", None, None, None, "personal",
                                project="studio", owner_email=email)
    s.set_member_projects(email, projects, None)
    s.db.run("UPDATE client_keys SET project=?, shared_default=? WHERE id=?",
             "default" if provisional else None, provisional, k["id"])
    auth = {"Authorization": "Bearer " + key}
    url = "/v1/client-keys/" + k["id"] + "/project"

    def restart():
        s.db.conn.close()
        monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "local.db")))

    def order(**fields):
        return c.post("/v1/tasks", headers=auth, json=dict(prompt="hello", **fields))

    try:
        restart()
        row, = c.get("/v1/clients", headers=ADMIN).json()["clients"]
        assert row["project"] == expected and row["project_unset"] == (expected is None)
        if expected is None:
            for args in ({}, {"project": "default"}, {"project": "redalert"}):
                r = order(**args)
                assert r.status_code == 400 and r.json()["error_code"] == "CLIENT_PROJECT_UNSET"
                assert r.json()["error_msg"] == "接入方未关联项目。请改用个人接入密钥，或联系管理员指定项目。"
            assert c.put(url, headers=ADMIN, json={"project": "default"}).status_code == 403
            s.set_member_projects(email, ["redalert"], None)
            restart()
            assert order().json()["error_code"] == "CLIENT_PROJECT_UNSET"
            assert c.put(url, headers=ADMIN, json={"project": "redalert"}).status_code == 200
            expected = "redalert"
        restart()
        assert order().json()["project"] == expected
        if role != "admin":
            # a key issued to a person may use the projects that person can use; another is forbidden
            r = order(project="default")
            assert r.status_code == 403 and r.json()["error_code"] == "PROJECT_FORBIDDEN"
            assert "redalert" in r.json()["error_msg"]
            s.set_member_projects(email, ["studio"], None)
            assert order().status_code == 403
            assert order(project="studio").status_code == 403
            assert c.get("/v1/tasks", headers=auth).status_code == 403
    finally:
        s.db.conn.close()


def test_issue_owned_key(runtime):
    s, c = runtime
    web = login(s, "member")
    email = "member@example.org"
    # an admin no longer issues a member's own key; the member does (工作台)
    r = c.post("/v1/clients", headers=ADMIN, json=dict(name="desk", owner_email=email))
    assert r.status_code == 403 and r.json()["error_code"] == "CONNECTOR_SELF_ONLY"
    for path, headers, body in [("/v1/me/key", web, {})]:
        r = c.post(path, headers=headers, json=body)
        assert r.status_code == 201, r.text
        auth = {"Authorization": "Bearer " + r.json()["key"]}
        assert c.post("/v1/tasks", headers=auth, json={"prompt": "work"}).json()["project"] == "studio"
        for projects in ([], ["studio", "default"]):
            s.set_member_projects(email, projects, None)
            r = c.post(path, headers=headers, json=body)
            assert r.status_code == 400 and r.json()["error_code"] == "PROJECT_REQUIRED"
        assert c.post(path, headers=headers, json=dict(body, project="studio")).status_code == 201
        s.set_member_projects(email, ["studio"], None)
