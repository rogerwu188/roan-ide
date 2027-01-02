"""an earlier change. Temporary SQLite, synthetic web sessions, no external services."""
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route
from page_source import chinese


PATH = "/v1/me/workbench"
KEY = {"Authorization": "Bearer test-std37"}
RULE_ROWS = (
    ("默认", "任务都派给算力池。"),
    ("只有这三种留在本地", "必须用本机文件、屏幕或本机登录状态的；用户正在和你来回讨论、还没形成明确任务的；用户明确说「本地做」的。"),
)
DISPATCH_NOTICE = "派出去之前用一句话告诉用户「这件我派给算力池」，派完给出单号；不需要先征求同意。用户说「本地做」时以用户为准。"


def assert_dispatch_rules(text):
    for label, rule in RULE_ROWS:
        assert label in text and rule in text
    assert DISPATCH_NOTICE in text
    assert "拿不准就留在本地" not in text
    assert "几分钟就能做完" not in text


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-std37")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "test-legacy")
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "workbench.db")), raising=False)
    auth = {}
    for role in ("admin", "owner", "member"):
        email = role + "@example.org"
        s.db.run("INSERT INTO members(project,email,name,role) VALUES(?,?,?,?)", s.project(), email, "Stone", role)
        s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
                 s.token_hash(role), s.project(), email, s.now(3600))
        auth[role] = {"Cookie": s.SESSION_COOKIE + "=" + role, "X-AR-Session": "1"}
    s.db.run("INSERT INTO member_projects(project,email,pname) VALUES(?,?,?)",
             s.project(), "owner@example.org", "default")
    # rows written straight into the DB skip the one-time migration; the owner leads default
    s.project_roles.set_lead(s.db, "default", "owner@example.org", "test", s.now())
    try:
        yield s, TestClient(s.app), auth
    finally:
        s.db.conn.close()



def assigned_default(s):
    """a member sends only into the projects they were given; these tests send into default."""
    s.db.run("INSERT INTO member_projects(project,email,pname) SELECT project,email,'default' FROM members WHERE role='member'")


def test_mcp_descriptions(runtime):
    s, _, _ = runtime
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as c:
        def rpc(method, **params):
            return c.post("/mcp", headers=KEY | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"},
                          json=dict(jsonrpc="2.0", id=1, method=method, params=params)).json()["result"]
        init = rpc("initialize", protocolVersion="2025-03-26", capabilities={}, clientInfo=dict(name="test", version="1"))
        tool = next(t for t in rpc("tools/list")["tools"] if t["name"] == "submit_task")
        for description in (init["instructions"], tool["description"]):
            assert "默认项目" in description and "点名" in description and "list_my_projects" in description
            assert s.mcp_app.DISPATCH_RULES in description
            assert_dispatch_rules(description)
        assert tool["inputSchema"]["required"] == ["prompt"]


def test_members_and_connector(runtime):
    s, c, h = runtime
    assigned_default(s)
    for role in h:
        r = c.post("/v1/tasks", headers=h[role], json=dict(source="admin", prompt=role, submitter="Stone"))
        assert r.is_success and "submitter_email" not in r.json()
    body = dict(name="desktop", owner_email="owner@example.org")
    # the owner connects their own computer; an admin does not issue it for them
    assert c.post("/v1/clients", headers=h["admin"], json=body).json()["error_code"] == "CONNECTOR_SELF_ONLY"
    key = c.post("/v1/clients", headers=h["owner"], json=body).json()
    connector = {"Authorization": "Bearer " + key["key"]}
    assert c.post("/v1/tasks", headers=connector, json={"prompt": "via desktop"}).is_success
    assert c.get(PATH, headers=connector).status_code == 403
    assert c.get(PATH).status_code == 401
    for role in h:
        data = c.get(PATH, headers=h[role]).json()
        assert {t["title"] for t in data["tasks"]} == ({role, "via desktop"} if role == "owner" else {role})
        assert data["stats"]["queued"] == len(data["tasks"])
        target = {"email": role + "@example.org"}
        assert c.get(PATH, headers=h["admin"], params=target).json() == data
    assert c.get(PATH, headers=h["member"], params={"email": "owner@example.org"}).status_code == 403
    assert c.get(PATH, headers=h["admin"], params={"email": "missing@example.org"}).status_code == 404
    assert len(c.get("/v1/tasks", headers=h["member"]).json()["tasks"]) == 4


def test_recent_and_stats(runtime):
    s, c, h = runtime
    assigned_default(s)
    for n in range(23):
        t = c.post("/v1/tasks", headers=h["member"], json=dict(prompt=str(n))).json()
        if n < 2:
            s.db.run("UPDATE tasks SET status='succeeded', finished_at=? WHERE id=?", s.now(-86400 * n), t["id"])
    data = c.get(PATH, headers=h["member"], params={"since": s.now(-60)}).json()
    assert data["stats"] == dict(running=0, queued=21, done_since=1)
    assert [t["title"] for t in data["tasks"]] == [str(n) for n in reversed(range(3, 23))]


def test_legacy_attribution(runtime, tmp_path, monkeypatch):
    s, c, h = runtime
    assigned_default(s)
    s.db.run("UPDATE members SET name='Jane' WHERE role='member'")
    # real member rows always carry their creation time (now()); an earlier change only bind legacy rows to a member
    # instance whose UTC creation time provably precedes them, so the synthetic rows get one here
    s.db.run("UPDATE members SET created_at='2026-01-01T00:00:00.000000Z' WHERE created_at IS NULL")
    c.post("/v1/tasks", headers=h["member"], json=dict(source="admin", prompt="web"))
    c.post("/v1/tasks", headers=h["admin"], json=dict(source="admin", prompt="ambiguous"))
    key = c.post("/v1/clients", headers=h["owner"], json=dict(name="desk", owner_email="owner@example.org")).json()
    c.post("/v1/tasks", headers={"Authorization": "Bearer " + key["key"]}, json=dict(prompt="desktop"))
    s.db.run("DROP INDEX tasks_member")
    s.db.run("DROP INDEX tasks_calendar")
    s.db.run("ALTER TABLE tasks DROP COLUMN submitter_email")
    s.db.conn.close()
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "workbench.db")))
    for role, expected in (("member", ["web"]), ("owner", ["desktop"]), ("admin", [])):
        assert [t["title"] for t in c.get(PATH, headers=h[role]).json()["tasks"]] == expected


def test_machine_ownership_and_privacy(runtime):
    s, c, h = runtime
    assigned_default(s)
    w = dict(host="laptop", name="w", adapters=["codex"])
    legacy = {"Authorization": "Bearer test-legacy"}
    path = "/v1/machines/laptop/owner"
    body = {"owner_email": "owner@example.org"}
    assert c.post("/w/register", headers=legacy, json=w).is_success
    assert not c.get(PATH, headers=h["owner"]).json()["machines"]
    assert c.put(path, headers=h["member"], json=body).status_code == 403
    assert c.put(path, headers=h["admin"], json=body).is_success
    assert c.post("/w/register", headers=legacy, json=w).is_success
    assert c.put("/v1/machines/laptop/pool", headers=h["admin"], json={"state": "private"}).is_success
    admin_view = c.get(PATH, headers=h["admin"], params={"email": body["owner_email"]}).json()
    assert admin_view["machines"][0]["machine"]["can_pin"] is False
    assert c.put("/v1/machines/laptop/pool", headers=h["admin"], json={"state": "public"}).is_success
    assert c.post("/v1/projects", headers=h["admin"], json={"name": "secret"}).is_success
    s.db.run("INSERT INTO member_projects(project,email,pname) SELECT project,email,'secret' FROM members WHERE role='member'")
    for project, title in (("secret", "hidden title"), ("default", "visible title")):
        task = c.post("/v1/tasks", headers=h["member"], json=dict(source="admin", prompt=title, project=project)).json()
        leased = c.post("/w/lease?wait=0", headers=legacy, json={"worker_id": "laptop:w"}).json()["task"]
        assert leased["id"] == task["id"] and "submitter_email" not in leased
    result = c.get(PATH, headers=h["owner"])
    assert "secret" not in result.text and "hidden title" not in result.text
    m, = result.json()["machines"]
    tasks = [cell["task"] for g in m["groups"] for cell in g["cells"] if "task" in cell]
    assert tasks[0] == {"other": True, "color": s.slotmod.OTHER_COLOR}
    assert tasks[1]["title"] == "visible title" and tasks[1]["submitter"] == "Stone"
    assert not c.get(PATH, headers=h["admin"]).json()["machines"]
    assert c.get(PATH, headers=h["admin"], params={"email": body["owner_email"]}).json() == result.json()
    assert c.get(PATH, headers=h["member"]).json()["stats"]["running"] == 2
    assert "owner_email" not in c.get("/v1/workers", headers=h["member"]).text


def test_enroll(runtime):
    s, c, h = runtime
    code = c.post("/v1/enroll", headers=h["admin"], json={}).json()["code"]
    w = dict(host="desk", name="one")
    token = c.post("/w/enroll", json=dict(w, code=code)).json()
    assert set(token) == {"worker_id", "worker_token"}
    s.db.run("DELETE FROM enroll_codes")
    assert c.post("/w/register", headers={"Authorization": "Bearer " + token["worker_token"]}, json=w).is_success
    m, = c.get(PATH, headers=h["admin"]).json()["machines"]
    assert m["host"] == "desk" and m["machine"]["pool_state"] == "public"


def test_host_owner_survives_additional_workers(runtime):
    _, c, h = runtime
    path = "/v1/machines/desk/owner"
    legacy = {"Authorization": "Bearer test-legacy"}
    assert c.post("/w/register", headers=legacy, json=dict(host="desk", name="old")).is_success
    owner = {"owner_email": "member@example.org"}
    assert c.put(path, headers=h["admin"], json=owner).is_success
    code = c.post("/v1/enroll", headers=h["admin"], json={}).json()["code"]
    w = dict(host="desk", name="new", adapters=["codex"])
    token = c.post("/w/enroll", json=dict(w, code=code)).json()["worker_token"]
    worker = {"Authorization": "Bearer " + token}
    assert c.post("/w/register", headers=worker, json=w).is_success
    assert not c.get(PATH, headers=h["admin"]).json()["machines"]
    machine, = c.get(PATH, headers=h["member"]).json()["machines"]
    assert set(machine["workers"]) == {"desk:old", "desk:new"}
    assert c.put(path, headers=h["admin"], json={"owner_email": None}).is_success
    assert c.post("/w/register", headers=worker, json=w).is_success
    assert not c.get(PATH, headers=h["member"]).json()["machines"]
    assert not c.get(PATH, headers=h["admin"]).json()["machines"]


def test_connector_submitter_and_machine_destination(runtime):
    _, c, h = runtime
    legacy = {"Authorization": "Bearer test-legacy"}
    assert c.post("/w/register", headers=legacy, json=dict(host="desk", name="w", adapters=["codex"])).is_success
    assert c.put("/v1/machines/desk/owner", headers=h["admin"], json={"owner_email": "owner@example.org"}).is_success
    key = c.post("/v1/clients", headers=h["admin"], json=dict(name="desktop", owner_email="admin@example.org")).json()
    connector = {"Authorization": "Bearer " + key["key"]}
    order = c.post("/v1/tasks", headers=connector, json=dict(prompt="run tests", project="default")).json()
    assert order["submitter"] == "desktop"
    assert c.post("/w/lease?wait=0", headers=legacy, json={"worker_id": "desk:w"}).json()["task"]["id"] == order["id"]
    data = c.get(PATH, headers=h["owner"]).json()
    assert not data["tasks"]
    cell, = [x["task"] for g in data["machines"][0]["groups"] for x in g["cells"] if "task" in x]
    assert cell["submitter"] == "desktop" and cell["submitter_name"] == "Stone"
    assert "admin@example.org" not in str(cell)
    own, = c.get(PATH, headers=h["admin"]).json()["tasks"]
    assert own["worker_host"] == "desk" and own["worker_label"] == "未编号 W1"
    assert "submitter_name" not in c.get("/v1/slots", headers=h["admin"]).text


def test_project_flow(runtime):
    s, c, h = runtime
    me, admin = h["member"], h["admin"]
    assert c.get(PATH, headers=me).json()["projects"] == []
    project = c.post("/v1/projects", headers=me, json={"name": "studio", "reserved_slots": 20})
    assert project.status_code == 201 and project.json()["reserved_slots"] == 0
    assert s.member_projects("member@example.org") == ["studio"]
    assert c.get("/v1/me", headers=me).json()["role"] == "member"
    assert c.post("/v1/projects", headers=me, json={"name": "studio"}).status_code == 409
    assert c.post("/v1/projects", headers=me, json={"name": "Jane/Doe"}).status_code == 400
    assert c.post("/v1/projects", headers=admin, json={"name": "other"}).json()["reserved_slots"] == 1
    assert c.post("/v1/projects/other/archive", headers=me).status_code == 403
    assert c.put("/v1/projects/studio/reserved", headers=me, json={"reserved_slots": 1}).status_code == 403
    prefs = {"default_adapter": "codex"}
    assert c.patch("/v1/projects/other/prefs", headers=me, json=prefs).status_code == 403
    assert c.patch("/v1/projects/studio/prefs", headers=h["owner"], json=prefs).status_code == 403
    assert c.patch("/v1/projects/studio/prefs", headers=me, json=prefs).is_success
    assert c.patch("/v1/projects/other/prefs", headers=admin, json=prefs).is_success
    assert c.patch("/v1/projects/studio/prefs", headers=me, json={"default_adapter": "bad"}).status_code == 422
    body = {"name": "program", "owner_email": "member@example.org", "client": "program", "project": "studio"}
    assert c.post("/v1/clients", headers=me, json=body | {"project": "other"}).status_code == 403
    key = c.post("/v1/clients", headers=me, json=body).json()
    connector = {"Authorization": "Bearer " + key["key"]}
    # a key issued to a person may create a project (they become its owner) and use their own projects
    made = c.post("/v1/projects", headers=connector, json={"name": "oops"})
    assert made.status_code == 201 and made.json()["name"] == "oops", made.text
    assert s.db.one("SELECT creator_email FROM projects WHERE name='oops'")["creator_email"] == "member@example.org"
    assert c.patch("/v1/projects/studio/prefs", headers=connector, json=prefs).status_code == 403
    r = c.post("/v1/tasks", headers=connector, json={"project": "other", "prompt": "no"})
    assert r.status_code == 403 and r.json()["error_code"] == "PROJECT_FORBIDDEN", r.text
    for headers, args in ((me, {"project": "studio"}), (connector, {})):
        task = c.post("/v1/tasks", headers=headers, json={"prompt": "use default", **args}).json()
        assert task["adapter"] == "codex" and task["adapter_from_project"] and not task["adapter_auto"]
        assert c.get("/v1/tasks/" + task["id"], headers=headers).json()["adapter_from_project"]
    data = c.get(PATH, headers=me).json()
    assert len(data["tasks"]) == 2 and data["clients"][0]["connected"]
    assert {p["name"] for p in data["projects"]} == {"studio", "oops"}
    worker = {"Authorization": "Bearer test-legacy"}
    assert c.post("/w/register", headers=worker, json=dict(host="desk", name="w", adapters=["claude_code"])).is_success
    def lease():
        return c.post("/w/lease?wait=0", headers=worker, json={"worker_id": "desk:w"}).json()["task"]
    assert lease() is None
    task = c.post("/v1/tasks", headers=connector, json={"prompt": "override", "adapter": "claude_code",
                                                        "adapter_from_project": True}).json()
    assert task["adapter"] == "claude_code" and not task["adapter_from_project"]
    assert lease()["id"] == task["id"]
    personal = c.post("/v1/projects", headers=me, json={"name": "Jane Doe"})
    assert personal.status_code == 201 and personal.json()["display_name"] == "Jane Doe"
    assert personal.json()["name"] in s.managed_projects("member@example.org")


def test_existing_staff_keep_adapter(runtime):
    s, c, h = runtime
    me = h["member"]
    assert c.post("/v1/projects", headers=me, json={"name": "lab"}).is_success
    assert c.post("/v1/me/profile", headers=me, json={"name": "Jane"}).is_success
    assert s.member_projects("member@example.org") == ["lab"]
    assert c.post("/w/register", headers={"Authorization": "Bearer test-legacy"},
                  json=dict(host="desk", name="w", adapters=["claude_code", "codex"])).is_success
    employee = dict(name="review", role="Review code", display_name="lab-review-1", adapter="claude_code")
    assert c.post("/v1/projects/default/sessions", headers=me, json=employee).status_code == 403
    assert c.post("/v1/projects/lab/sessions", headers=me, json=employee).status_code == 201
    assert c.patch("/v1/projects/lab/prefs", headers=me, json={"default_adapter": "codex"}).is_success
    t = c.post("/v1/tasks", headers=me, json=dict(prompt="check", project="lab", session="review")).json()
    assert t["adapter"] == "claude_code" and not t["adapter_from_project"]
    assert c.get(PATH, headers=me).json()["projects"][0]["has_orders"]


def test_dispatch_changes_on_same_connector(runtime):
    s, c, h = runtime
    me = h["member"]
    assert c.post("/v1/projects", headers=me, json={"name": "studio"}).is_success
    body = dict(name="studio desktop", owner_email="member@example.org", project="studio", client_type="codex")
    local = {"Host": "127.0.0.1:8787"}
    code = c.post("/v1/connect", headers=me | local, json=body).json()
    key = c.post("/v1/connect/claim", headers=local, json={"code": code["code"]}).json()["key"]
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as m:
        def rpc(method, **params):
            headers = local | {"Authorization": "Bearer " + key, "Accept": "application/json, text/event-stream"}
            return m.post("/mcp", headers=headers, json=dict(jsonrpc="2.0", id=1, method=method, params=params)).json()["result"]
        texts = set()
        for mode in ("pool", "local", "custom"):
            prefs = dict(dispatch_mode=mode, dispatch_custom=dict(discussion=False, explicit_local=False))
            assert c.patch("/v1/projects/studio/prefs", headers=me, json=prefs).is_success
            init = rpc("initialize", protocolVersion="2025-03-26", capabilities={}, clientInfo=dict(name="test", version="1"))
            tools = {t["name"]: t for t in rpc("tools/list")["tools"]}
            assert tools["get_dispatch_rules"]["annotations"]["readOnlyHint"]
            reply = rpc("tools/call", name="get_dispatch_rules", arguments={})
            assert not reply.get("isError"), reply
            info = reply.get("structuredContent") or json.loads(reply["content"][0]["text"])
            assert info["project"] == "studio" and info["dispatch_mode"] == mode
            rules = info["rules"]
            for text in (init["instructions"], tools["submit_task"]["description"]):
                assert rules in text and "每次会话开始时调用一次" in text
            if mode == "pool":
                assert_dispatch_rules(rules)
            elif mode == "local":
                assert "除非用户明确说「派出去」" in rules
            else:
                assert "本机文件" in rules and "来回讨论" not in rules and "本地做" not in rules
            texts.add(rules)
        assert len(texts) == 3
    assert c.get("/v1/connect/" + code["id"], headers=me).json()["state"] == "connected"


def test_personal_key(runtime):
    s, c, h = runtime
    me = h["member"]
    body = {"project": "lab"}
    path = "/v1/me/key"
    assert c.post("/v1/projects", headers=me, json={"name": "lab"}).is_success
    assert c.post(path, headers=h["owner"], json=body).status_code == 403
    assert c.get(path, headers=h["owner"], params=body).status_code == 403
    assert c.get(path, headers=me, params=body).json()["prefix"] is None
    key = c.post(path, headers=me, json=body).json()["key"]
    auth = {"Authorization": "Bearer " + key}
    assert c.post(path, headers=me, json=body | {"reset": False}).status_code == 409
    assert c.post(path, headers=auth, json=body).status_code == 403
    worker = dict(host="desk", name="w", adapters=["codex", "claude_code"], features=["prep"])
    assert c.post("/w/register", headers={"Authorization": "Bearer test-legacy"}, json=worker).is_success
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as m:
        def rpc(method, sid=None, **params):
            headers = auth | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"}
            if sid:
                headers["Mcp-Session-Id"] = sid
            return m.post("/mcp", headers=headers, json=dict(jsonrpc="2.0", id=1, method=method, params=params))
        sessions = {}
        for name in ("Claude Desktop", "Codex", "Claude Code", "cursor-vscode", "unknown-app"):
            r = rpc("initialize", protocolVersion="2025-03-26", capabilities={}, clientInfo=dict(name=name, version="1"))
            assert r.json()["result"]["instructions"].startswith("默认派算力池：")
            assert "这是 ROAN OS 算力池的连接器" in r.json()["result"]["instructions"]
            sessions[name] = r.headers["mcp-session-id"]
        for name, sid in sessions.items():
            r = rpc("tools/call", sid, name="submit_task", arguments={"prompt": name})
            assert not r.json()["result"].get("isError")
        for ua in ("curl/8.0", "agent-runtime/1.0", "unrecognized"):
            assert c.post("/v1/tasks", headers=auth | {"User-Agent": ua},
                          json={"prompt": ua, "client_app": "spoof"}).is_success
        assert c.post("/v1/openai/responses", headers=auth | {"User-Agent": "OpenAI/Python 1"},
                      json={"input": "oa", "background": True}).is_success
        ant = {"x-api-key": key, "User-Agent": "Anthropic/Python 1"}
        msg = dict(model="claude-test", max_tokens=20, messages=[dict(role="user", content="hi")])
        assert c.post("/v1/anthropic/v1/messages/batches", headers=ant,
                      json={"requests": [dict(custom_id="ant", params=msg)]}).is_success
        rows = s.db.all("SELECT project,submitter_email,client,client_app FROM tasks ORDER BY rowid")
        assert {(x["project"], x["submitter_email"]) for x in rows} == {("lab", "member@example.org")}
        assert [(x["client"], x["client_app"]) for x in rows] == [
            ("desktop", "Claude 桌面"), ("desktop", "Codex"), ("cli", "Claude Code"), ("desktop", "Cursor"), ("program", None),
            ("cli", "cURL"), ("cli", "ar.py"), ("program", None),
            ("program", "OpenAI SDK"), ("program", "Anthropic SDK")]
        meta = c.get(path, headers=me, params=body)
        assert set(meta.json()) == {"prefix", "created_at", "last_used_at"}
        assert meta.json()["last_used_at"] and key.startswith(meta.json()["prefix"]) and key not in meta.text
        wb = c.get(PATH, headers=me)
        assert key not in wb.text and len(wb.json()["clients"]) == 9
        # Task attribution works before discovery, but only a successful tools/list verifies Cursor.
        assert next(x for x in wb.json()["clients"] if x["label"] == "Cursor")["connected"] is False
        assert rpc("tools/list", sessions["cursor-vscode"]).json()["result"]["tools"]
        clients = c.get(PATH, headers=me).json()["clients"]
        assert next(x for x in clients if x["label"] == "Cursor")["connected"] is True
        assert c.post(path, headers=me, json=body).json()["key"] != key
        assert rpc("tools/list").status_code == 401
        assert c.get("/v1/me", headers=auth).status_code == 401
        assert c.get("/v1/openai/models", headers=auth).status_code == 401
        assert c.get("/v1/anthropic/v1/models", headers=ant).status_code == 401
        assert c.get(PATH, headers=me).json()["clients"] == []


def test_reset_is_scoped_to_member_project_and_key_type(runtime):
    _, c, h = runtime
    me = h["member"]
    for p in ("alpha", "beta"):
        assert c.post("/v1/projects", headers=me, json={"name": p}).is_success
    def issue(project, headers):
        return c.post("/v1/me/key", headers=headers, json={"project": project}).json()["key"]
    old = issue("alpha", me)
    other_project = issue("beta", me)
    other_user = issue("alpha", h["admin"])
    legacy = c.post("/v1/clients", headers=me, json=dict(name="old", project="alpha", client="desktop",
                                                        owner_email="member@example.org")).json()["key"]
    active = issue("alpha", me)
    for key in (active, other_project, other_user, legacy, old):
        response = c.get("/v1/me", headers={"Authorization": "Bearer " + key})
        assert response.status_code == (401 if key == old else 200)


@pytest.fixture
def client_env(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Claude Desktop setup requires Node")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    # a supported version (>= 18) for the probe, so connect.sh uses this node and installs nothing
    (binaries / "node").write_text(f'#!/bin/sh\nif [ "$1" = --version ]; then echo v20.11.1; exit 0; fi\nexec "{node}" "$@"\n')
    (binaries / "node").chmod(0o700)
    for name, content in {
        "npx": "exit 0", "codex": "echo 'http_headers: Authorization'",
        "claude": 'printf "%s\\n" "$*" >> "$HOME/claude-actions"',
        "uname": "echo Linux",
    }.items():
        exe = binaries / name
        exe.write_text("#!/bin/sh\n" + content + "\n")
        exe.chmod(0o700)
    return dict(HOME=str(tmp_path), PATH=str(binaries) + os.pathsep + "/usr/bin:/bin",
                ROAN_NODE_DIST_URL=(tmp_path / "no-download").as_uri())


def test_auto_config(tmp_path, client_env):
    script = Path(__file__).resolve().parents[1] / "server/static/connect.sh"
    desktop = tmp_path / ".config/Claude/claude_desktop_config.json"
    desktop.parent.mkdir(parents=True)
    desktop.write_text('{"mcpServers":{"keep":{"command":"other"}}}')
    codex = tmp_path / ".codex/config.toml"
    codex.parent.mkdir()
    codex.write_text('[mcp_servers.keep]\ncommand = "other"\n')
    for value in ("a", "b"):
        key = "ark_c_" + value * 32
        env = dict(client_env, ROAN_KEY=key)
        r = subprocess.run(["bash", str(script), "--auto", "--instance", "lab", "--server", "https://example.org"],
                           env=env, text=True, capture_output=True, check=True, cwd=tmp_path)
        assert key not in r.stdout + r.stderr
        assert all(str(p) in r.stdout for p in (desktop, codex, tmp_path / ".claude.json"))
        servers = json.loads(desktop.read_text())["mcpServers"]
        tables = tomllib.loads(codex.read_text())["mcp_servers"]
        assert set(servers) == set(tables) == {"keep", "lab"}
        assert servers["lab"]["env"]["AUTH_HEADER"] == tables["lab"]["http_headers"]["Authorization"] == "Bearer " + key
        assert (tmp_path / "claude-actions").read_text().splitlines()[-1].endswith("Bearer " + key)


def wb_examples(page):
    start = page.index("function wbExamples(")
    return page[start:page.index("\n  }", start) + 4]


def test_cursor_example():
    node = shutil.which("node")
    if not node:
        pytest.skip("Workbench JavaScript requires Node")
    page = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text())
    js = 'const $t = {lang: "zh"};\n' + wb_examples(page)
    base = "https://custom.example.org:8443"
    js += f'console.log(JSON.stringify(wbExamples("{base}")))'
    tabs = json.loads(subprocess.check_output([node, "-e", js], text=True))
    assert next(row[2] for row in tabs if row[0] == "Codex").endswith(" --lang zh")
    labels = [row[0] for row in tabs]
    i = labels.index("Cursor")
    assert labels[i-1:i+2] == ["Claude Code", "Cursor", "cURL"]
    _, note, snippet = tabs[i]
    assert note == "将配置写入 ~/.cursor/mcp.json 后重启 Cursor。"
    assert '"Authorization": "Bearer $ROAN_KEY"' in snippet
    assert "ark_c_" not in note + snippet
    config = json.loads(snippet)
    headers = config["mcpServers"]["roan"]["headers"]
    assert headers == {"Authorization": "Bearer $ROAN_KEY"}
    assert config == {"mcpServers": {"roan": {"url": base + "/mcp", "headers": headers}}}
    for name, value in headers.items():
        assert f'-H "{name}: {value}"' in tabs[i+1][2]


@pytest.mark.parametrize("original", [
    "",
    '{"mcpServers":{"other":{"command":"keep"}},"enabled":true}',
    '{"mcpServers":{"other":{"command":"keep"},"roan":{"url":"old","headers":{"old":"remove"}}}}',
])
def test_cursor_auto_config(tmp_path, original, client_env):
    script = Path(__file__).resolve().parents[1] / "server/static/connect.sh"
    path = tmp_path / ".cursor/mcp.json"
    path.parent.mkdir()
    path.write_text(original)
    key = "ark_c_" + "x" * 32
    env = dict(client_env, ROAN_KEY=key)
    r = subprocess.run(["bash", str(script), "--auto", "--instance", "lab", "--server", "https://example.org"],
                       env=env, text=True, capture_output=True, check=True, cwd=tmp_path)
    assert key not in r.stdout + r.stderr and "Cursor" in r.stdout
    backup, = path.parent.glob("mcp.json.bak-*")
    assert backup.read_text() == original
    assert backup.stat().st_mode & 0o777 == path.stat().st_mode & 0o777 == 0o600
    expected = json.loads(original or "{}")
    expected.setdefault("mcpServers", {})["roan"] = {
        "url": "https://example.org/mcp", "headers": {"Authorization": "Bearer " + key}}
    assert json.loads(path.read_text()) == expected


def test_page():
    root = Path(__file__).resolve().parents[1]
    page = chinese((root / "server/static/admin.html").read_text())
    assert_dispatch_rules((root / "docs/PROTOCOL.md").read_text())
    assert "默认由算力池执行任务。" in page and "本地执行条件" in page
    assert "提交前发送通知，提交后返回任务编号。" in page
    examples = wb_examples(page)
    assert "$ROAN_KEY" in examples and "ark_c_" not in examples and ".key" not in examples
    for label in ("在终端运行命令后", "Claude 桌面", "Codex", "Claude Code", "cURL", "OpenAI SDK", "Anthropic SDK"):
        assert label in examples
    # no 未连接 line at all (the tool is optional); 已连接 only for the key in use
    assert "外部工具尚未连接" not in page and "不影响网页派单" not in page and '`已连接 ${connectToolName(using.label_display || using.label)}`' in page
    assert "等待首次连接" not in page and "重置后原密钥立即失效" in page
    assert "overflow-x: auto" in page and "wbQuick pre" in page
    assert 'const MEMBER_VIEWS = new Set(["workbench", "feed", "sessions"])' in page
    assert 'b.hidden = b.disabled || (!mayView(v) && !locked)' in page
    assert 'myRole === "admin" || lockedRoute(route)' in page and 'showView(direct ? route : "workbench"' in page
    for phrase in ("开始使用", "创建项目", "在已接入的工具中提交任务。", "在工具中提交测试任务", "项目设置", "公共池可借"):   # no 再接一个
        assert phrase in page
    assert 'const rules = $("#wbRules")' in page and 'rules.replaceChildren(' in page
    assert page.index('data-v="overview"') < page.index('data-v="workbench"') < page.index('data-v="feed"')
    for phrase in ("工作台", "任务动态", "暂无任务", "全部项目", "当前项目", "查看终端池", "添加算力终端",
                   "其他项目占用", "归属成员"):
        assert phrase in page
    assert "按主机名查找" not in page and "wbHostname" not in page
    quick = page.split(".wbQuick, .wbQuick > *", 1)[1].split(".wbQuick .wbLabel:empty", 1)[0]
    assert "—" not in examples and "box-shadow" not in quick
    assert "font-size: var(--caption)" in quick and "font: var(--body)/1.6 var(--mono)" in quick


def test_assigned_is_not_manager(runtime):
    """A project an admin let a member into is theirs to see and send into; only one they created is theirs to manage."""
    s, c, h = runtime
    me, admin = h["member"], h["admin"]
    email = s.db.one("SELECT email FROM members WHERE role='member'")["email"]
    assert c.post("/v1/projects", headers=admin, json={"name": "given"}).is_success
    assert c.post("/v1/projects", headers=me, json={"name": "mine"}).is_success
    assert c.patch("/v1/members/" + email, headers=admin, json={"projects": ["given", "mine"]}).is_success
    assert s.managed_projects(email) == ["mine"]          # the admin's edit kept who created it
    prefs = {"default_adapter": "codex"}
    assert c.patch("/v1/projects/given/prefs", headers=me, json=prefs).status_code == 403
    assert c.patch("/v1/projects/mine/prefs", headers=me, json=prefs).is_success
    manage = {p["name"]: p["manage"] for p in c.get(PATH, headers=me).json()["projects"]}
    assert manage == {"given": False, "mine": True}
    assert c.post("/v1/tasks", headers=me, json=dict(source="admin", prompt="x", project="given")).is_success
