"""an earlier change. Use a throwaway scheduler, including real REST and MCP request paths."""
import json
import re
import sqlite3

import pytest
from fastapi.testclient import TestClient

ADMIN = {"Authorization": "Bearer local-std48"}
LABEL = "调度中心Coordinator"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "local-std48")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    from server import app as s
    db = s.DB(str(tmp_path / "test.db"))
    monkeypatch.setattr(s, "db", db)
    client = TestClient(s.app)
    try:
        yield s, client
    finally:
        client.close()
        if s.db is not db:  # MCP lifespan opens its own connection
            s.db.conn.close()
        db.conn.close()


def create(c, name, auth=ADMIN):
    r = c.post("/v1/projects", headers=auth, json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()


def rename(c, key, label, auth=ADMIN):
    return c.put(f"/v1/projects/{key}/display-name", headers=auth, json={"display_name": label})


def login(s, c, role, assigned):
    email = role + "@example.org"
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role=role, invite=False, projects=assigned))
    assert r.status_code == 201, r.text
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(role), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + role, "X-AR-Session": "1"}


def test_upgrade(runtime, tmp_path):
    s, _ = runtime
    path = str(tmp_path / "legacy.db")
    old = sqlite3.connect(path)
    old.executescript(s.PROJECT_SCHEMA)
    old.execute("INSERT INTO projects(name,note) VALUES('old','原备注')")
    old.execute("INSERT INTO project_sessions(project,name,worker_id,adapter) VALUES('old','dev','w','codex')")
    old.commit()
    old.close()
    for _ in range(2):
        db = s.DB(path)
        try:
            assert db.one("SELECT note,display_name FROM projects WHERE name='old'") == {
                "note": "原备注", "display_name": None}
            assert db.one("SELECT project,name FROM project_sessions") == {"project": "old", "name": "dev"}
        finally:
            db.conn.close()


def test_names(runtime):
    s, c = runtime
    default = c.get("/v1/projects", headers=ADMIN).json()["projects"][0]
    assert default["display_name"] == "默认项目" and s.project_key("Example Project") == "default"
    ascii_project = create(c, "  studio_2-a  ")
    assert ascii_project["name"] == "studio_2-a" and ascii_project["display_name"] is None
    for name in (LABEL, "Roan", "a b", "-x", "😀" * 32):
        p = create(c, " " + name + " ")
        assert re.fullmatch("p-[0-9a-f]{8}", p["name"]) and p["display_name"] == name
        assert s.project_key(name) == p["name"]
    for name in ("Example Project", LABEL, "studio_2-a", p["name"]):
        r = c.post("/v1/projects", headers=ADMIN, json={"name": name})
        assert r.status_code == 409 and r.json()["error_code"] == "PROJECT_EXISTS"
        assert r.json()["error_msg"] == "已有同名项目"
        assert rename(c, "default" if name != "Example Project" else "studio_2-a", name).status_code == 409
    for name in ("", "  ", "中" * 33, "a/b", "a\\b", "a\n", "a\rb"):
        r = c.post("/v1/projects", headers=ADMIN, json={"name": name})
        assert r.status_code == 400 and r.json()["error_code"] == "BAD_PROJECT"
        assert r.json()["error_msg"].startswith("项目名")
    invalid = c.post("/v1/projects", headers=ADMIN, json={"name": 42})
    assert invalid.status_code == 422 and invalid.json()["error_code"] == "BAD_PROJECT"
    assert rename(c, "default", "主项目").json()["display_name"] == "主项目"
    assert s.project_key("主项目") == "default"
    assert c.post("/v1/projects/主项目/archive", headers=ADMIN).status_code == 400


def test_archived_label_and_hash_collision(runtime, monkeypatch):
    s, c = runtime
    monkeypatch.setattr(s, "now", lambda *args: "2026-12-15T00:00:00.000000Z")
    key = create(c, LABEL)["name"]
    assert c.post(f"/v1/projects/{LABEL}/archive", headers=ADMIN).is_success
    new = create(c, LABEL)["name"]
    assert new != key and s.project_key(LABEL) == new
    assert s.project_get(key)["archived_at"]


def test_scope_rename_and_sessions(runtime):
    s, c = runtime
    key = create(c, LABEL)["name"]
    other = create(c, "另一个项目")["name"]
    member = login(s, c, "member", [LABEL])
    owner = login(s, c, "owner", [LABEL])
    assert c.get("/v1/me", headers=member).json()["projects"] == [key]
    assert rename(c, key, "越权", member).status_code == 403
    assert rename(c, other, "越权", owner).status_code == 403
    mine = create(c, "自己建的", member)
    assert rename(c, mine["name"], "自己管理", member).is_success
    assert c.get("/v1/tasks?project=另一个项目", headers=member).status_code == 403
    assert c.post("/v1/tasks", headers=member, json=dict(prompt="hi", project="另一个项目")).status_code == 403
    s.db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at)
                VALUES('w','w','local','["codex"]',2,'online',?)""", s.now())
    session = c.post(f"/v1/projects/{LABEL}/sessions", headers=member, json=dict(name="dev", role="开发", display_name="dev"))
    assert session.json()["session_key"] == f"ps:{key}/dev"
    t = c.post("/v1/tasks", headers=member, json=dict(prompt="hi", project=LABEL, session="dev")).json()
    assert t["project"] == key and t["display_name"] == LABEL
    new = "新名字"
    p = rename(c, LABEL, new, owner).json()
    assert (p["name"], p["display_name"]) == (key, new)
    for path in ("projects", "slots", "me/workbench", "storage"):
        rows = c.get("/v1/" + path, headers=owner).json()["projects"]
        assert [(r.get("name", r.get("project")), r["display_name"]) for r in rows] == [(key, new)]
    assert c.get("/v1/tasks?project=新名字", headers=member).json()["tasks"][0]["display_name"] == new
    detail = c.get("/v1/tasks/" + t["id"], headers=member).json()
    assert (detail["project"], detail["display_name"], detail["session_key"]) == (key, new, f"ps:{key}/dev")
    assert c.get(f"/v1/projects/{LABEL}/sessions", headers=member).status_code == 403
    for args in (dict(session="新名字/dev"), dict(session_key="ps:新名字/dev")):
        task = c.post("/v1/tasks", headers=member, json=dict(prompt="hi", **args)).json()
        assert task["session_key"] == f"ps:{key}/dev"
    assert c.patch("/v1/projects/新名字/prefs", headers=owner, json={"dispatch_mode": "local"}).json()["name"] == key


def test_connector_mcp_and_compat(runtime):
    s, _ = runtime
    with TestClient(s.app) as c:
        key = create(c, LABEL)["name"]
        other = create(c, "其他项目")["name"]
        client = c.post("/v1/clients", headers=ADMIN, json=dict(name="Coordinator", project=LABEL)).json()
        assert client["project"] == key
        auth = {"Authorization": "Bearer " + client["key"]}
        assert rename(c, key, "新项目").is_success
        for value in (other, "其他项目"):
            r = c.post("/v1/tasks", headers=auth, json=dict(prompt="hi", project=value))
            assert r.json()["error_code"] == "PROJECT_MISMATCH"
            assert "属于项目 新项目，无权向 其他项目 提交任务" in r.json()["error_msg"]
        assert c.post("/v1/tasks", headers=auth, json=dict(prompt="hi", project="新项目")).json()["project"] == key

        def call(tool, **args):
            result = c.post("/mcp", headers=auth | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": tool, "arguments": args}}).json()["result"]
            assert not result.get("isError"), result
            return result.get("structuredContent") or json.loads(result["content"][0]["text"])

        assert call("list_my_projects")["projects"][0]["display_name"] == "新项目"
        assert call("submit_task", project="新项目", prompt="hi")["project"] == key
        assert call("get_dispatch_rules", project="新项目")["project"] == key
        s.db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at)
                    VALUES('w','w','local','["codex"]',2,'online',?)""", s.now())
        r = c.post("/v1/openai/responses", headers=auth,
                   json=dict(input="hi", background=True, metadata={"project": "新项目"}))
        assert r.is_success, r.text
        assert r.json()["metadata"]["project"] == key
        assert r.json()["metadata"]["display_name"] == "新项目"
        assert c.put("/v1/client-keys/" + client["id"] + "/project", headers=ADMIN,
                     json={"project": "其他项目"}).json()["project"] == other
