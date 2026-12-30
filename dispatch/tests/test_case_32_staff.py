"""in-process REST and MCP with temporary SQLite and a simulated worker."""
from contextlib import asynccontextmanager
from pathlib import Path
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

from site_origin import upgrade_existing
from page_source import chinese

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ADMIN = {"Authorization": "Bearer std32-test"}
SESSIONS = "/v1/projects/default/sessions"
STAFF = "/v1/projects/default/staff"
DISABLE = dict(disabled=True, confirm=True)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "std32-test")
    from server import app as s
    db = s.DB(str(tmp_path / "test.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at)
              VALUES('w','w','host','["codex"]',2,'online',?)""", s.now())
    s.op_project_create(s.ProjectIn(name="other"))
    key = s.issue_client_key("desk", "submitter", "desktop", None, None, project="default")[1]
    client = TestClient(s.app)
    try:
        yield s, client, {"Authorization": "Bearer " + key}
    finally:
        client.close()
        db.conn.close()


def send(c, **args):
    return c.post("/v1/tasks", headers=ADMIN, json=dict(prompt="test", **args))


def test_inbox(runtime):
    s, c, auth = runtime
    args = dict(kind="inbox", target="ExampleDesk", idempotency_key="retry")
    t = send(c, **args).json()
    assert send(c, **args).json()["id"] == t["id"]
    path = STAFF + "/inbox/AR1"
    assert c.patch(path, headers=ADMIN, json=dict(disabled=True)).status_code == 400
    assert c.patch(path, headers=ADMIN, json=DISABLE).is_success
    assert send(c, kind="inbox", target="ExampleDesk").json()["error_code"] == "STAFF_DISABLED"
    other = send(c, kind="inbox", target="ExampleDesk").json()
    r = c.post("/v1/tasks/" + other["id"] + "/redirect", headers=ADMIN, json=dict(target="ExampleDesk"))
    assert r.json()["error_code"] == "STAFF_DISABLED"
    assert s.get_task(other["id"])["target"] == "ExampleDesk"
    old = c.get("/v1/inbox/AR1", headers=auth).json()["tasks"][0]
    assert old["id"] == t["id"] and old["status"] == "queued"
    assert c.patch(path, headers=ADMIN, json=dict(disabled=False)).is_success
    assert send(c, kind="inbox", target="ExampleDesk").status_code == 201


def test_project(runtime):
    s, c, auth = runtime
    assert c.post(SESSIONS, headers=ADMIN, json=dict(name="L2", role="开发", display_name="Roan-开发-1")).status_code == 201
    t = send(c, session_key="ps:default/L2").json()
    assert t["session_key"] == "ps:default/L2" and t["psession"] == "L2"
    path = STAFF + "/project/L2"
    assert c.patch(path, headers=ADMIN, json=DISABLE).is_success
    for args in [dict(session="default/L2"), dict(session_key="ps:default/L2")]:
        assert send(c, **args).json()["error_code"] == "STAFF_DISABLED"
    r = c.post("/v1/tasks/" + t["id"] + "/messages", headers=auth, json={"prompt": "more"})
    assert r.json()["error_code"] == "STAFF_DISABLED"
    worker = s.db.one("SELECT * FROM workers")
    assert not s.try_lease(worker) and s.get_task(t["id"])["status"] == "queued"
    assert not s.project_candidates(dict(project="default", adapter=None), worker)
    assert c.patch(path, headers=ADMIN, json=dict(disabled=False)).is_success
    assert send(c, session="default/L2").status_code == 201
    assert s.try_lease(worker)["id"] == t["id"]
    assert send(c, session_key="C21").json()["session_key"] == "C21"


def test_role(runtime):
    s, c, auth = runtime
    url = STAFF + "/inbox"
    assert c.post(url, headers=ADMIN, json=dict(target="A3")).json()["error_code"] == "ROLE_REQUIRED"
    assert c.post(url, headers=ADMIN, json=dict(target="A3", role="查收", display_name="查收")).status_code == 201
    assert c.post(url, headers=ADMIN, json=dict(target="A3", role="替换", display_name="替换")).status_code == 409
    for extra in ({}, {"worker": "w", "role": "  "}):
        r = c.post(SESSIONS, headers=ADMIN, json=dict(name="A3", **extra))
        assert r.status_code == 422 and r.json()["error_code"] == "ROLE_REQUIRED"   # an earlier change
    assert send(c, session="A3", create_session=True).json()["error_code"] == "ROLE_REQUIRED"
    url = "/v1/openai/responses"
    body = dict(input="hi", model="gpt-test", metadata=dict(session="A3", create_session=True), background=True)
    r = c.post(url, headers=auth, json=body)
    assert r.status_code == 400 and "role" in r.text
    body["metadata"].update(role="开发", display_name="项目-开发-1")
    assert c.post(url, headers=auth, json=body).is_success
    assert s.psession_get("default", "A3")["display_name"] == "项目-开发-1"


def test_mcp(runtime):
    s, _, auth = runtime
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    app = FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])
    with TestClient(app) as mcp:
        def create(**args):
            params = dict(name="create_project_session", arguments=dict(name="M1", **args))
            return mcp.post("/mcp", headers=auth | {"Host": "127.0.0.1:8787",
                            "Accept": "application/json, text/event-stream"},
                            json=dict(jsonrpc="2.0", id=1, method="tools/call", params=params)).json()["result"]
        error = create()
        assert error["isError"] and "ROLE_REQUIRED" in str(error) and "role" in str(error["content"])
        assert not create(role="测试").get("isError")


def test_idle(runtime):
    s, c, auth = runtime
    send(c, kind="inbox", target="C21")
    c.get("/v1/inbox/C21", headers=auth)
    s.db.run("UPDATE inbox_sessions SET last_poll_at=?", s.now(-7 * 86400))
    row = c.get("/v1/inbox", headers=auth).json()["staff"][0]
    assert row["idle"] and row["pending"] == 1 and not row["disabled"] and not row["display_name"]
    assert send(c, kind="inbox", target="C21").is_success
    assert c.get("/v1/inbox", headers=auth).json()["staff"][0]["idle"]
    assert len(c.get("/v1/inbox/C21", headers=auth).json()["tasks"]) == 2
    assert not c.get("/v1/inbox", headers=auth).json()["staff"][0]["idle"]
    c.post(SESSIONS, headers=ADMIN, json=dict(name="P1", role="开发", display_name="Roan-开发-2"))
    s.db.run("UPDATE project_sessions SET created_at=?", s.now(-8 * 86400))
    assert c.get(SESSIONS, headers=auth).json()["sessions"][0]["idle"]
    html = chinese(s.ADMIN_HTML.read_text())
    for needle in ('<details class="card" id="idleStaff" hidden>', 'retired.map(staffRow)', 'lastSessions.filter(sessLate)',
                   'const sessLate = (x) => x.group !== "retired"', '停用后暂停接收任务，保留历史和待处理消息。", "停用", true', 'class="primary">新建</button>', '"新建固定会话"'):
        assert needle in html
    row_js = html.split("function staffRow(x) {", 1)[1].split("function psFill()", 1)[0]
    assert "const name = x.display_name || code" in row_js
    assert not any(text in row_js for text in ("—", "box-shadow", "项目会话", "待命名"))


def test_map(runtime, tmp_path):
    s, c, _ = runtime
    upgrade_existing(s)   # a new site does not get our own staff map
    assert send(c, kind="inbox", target="副Coordinator1").is_success
    assert send(c, kind="inbox", target="ExampleDesk").is_success
    assert c.patch(STAFF + "/inbox/HM", headers=ADMIN,
                   json=dict(display_name="手改", where="", owner="Maintainer")).is_success
    c.post(SESSIONS, headers=ADMIN, json=dict(name="ExampleDesk", role="自定义", display_name="调度中心-开发-1"))
    reopened = s.DB(str(tmp_path / "test.db"))
    try:
        row = reopened.one("SELECT * FROM inbox_staff WHERE target='ExampleDesk'")
        assert row["display_name"] == "手改" and row["owner"] == "Maintainer"
        assert row["location"] == "Maintainer 的 Codex 桌面线程"
        row = reopened.one("SELECT * FROM project_sessions WHERE name='ExampleDesk'")
        assert row["display_name"] == "调度中心-开发-1" and row["role"] == "自定义"
    finally:
        reopened.conn.close()


def test_owner_scope(runtime):
    s, c, auth = runtime
    email = "test@example.org"
    s.db.run("INSERT INTO members(project,email,role) VALUES(?,?,'owner')", s.project(), email)
    s.set_member_projects(email, ["default"], None)
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("owner"), s.project(), email, s.now(3600))
    owner = {"Cookie": s.SESSION_COOKIE + "=owner", "X-AR-Session": "1"}
    for p in ("default", "other"):
        send(c, kind="inbox", target="L2", project=p)
        c.post(f"/v1/projects/{p}/sessions", headers=ADMIN, json=dict(name="L2", role="开发", display_name="L2"))
    for kind in ("project", "inbox"):
        path = f"{STAFF}/{kind}/L2"
        edit = dict(display_name="本项目", role="巡检", where="桌面线程", owner="我", **DISABLE)
        assert c.patch(path, headers=auth, json=edit).status_code == 403
        assert c.patch(path, headers=owner, json=edit).is_success
        assert c.patch(path.replace("default", "other"), headers=owner, json=edit).status_code == 403
    assert send(c, project="other", kind="inbox", target="L2").is_success
    assert send(c, project="other", session="L2").is_success
    rows = c.get("/v1/inbox", headers=owner).json()["staff"]
    assert len(rows) == 1 and rows[0]["display_name"] == "本项目" and rows[0]["disabled"]
