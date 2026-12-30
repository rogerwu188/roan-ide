"""an earlier change. Run with python tests/test_case_26_shared_connector.py. No network or real credentials."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test_case_1_sessions import KEY as ADMIN, std_server  # noqa: E402, F401
from fastapi.testclient import TestClient
from server import app as server

LOCAL = {"Host": "127.0.0.1:8787"}
EMAIL = "lead@example.com"


def bearer(key):
    return {"Authorization": "Bearer " + key}


def test_shared_connector(std_server):
    with TestClient(server.app) as c:
        def call(auth, tool, error=None, **args):
            r = c.post("/mcp", headers=auth | LOCAL | {"Accept": "application/json, text/event-stream"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": tool, "arguments": args}}).json()["result"]
            if error:
                assert r.get("isError") and error in str(r["content"]), r
                return str(r["content"])
            assert not r.get("isError"), r
            return r.get("structuredContent") or json.loads(r["content"][0]["text"])

        def register(host):
            code = c.post("/v1/enroll", headers=ADMIN, json={}).json()["code"]
            auth = bearer(c.post("/w/enroll", json={"code": code, "name": "w", "host": host}).json()["worker_token"])
            wid = c.post("/w/register", headers=auth, json={"name": "w", "host": host, "adapters": ["codex"],
                         "max_concurrency": 2, "features": ["attachments", "prep", "subdir"]}).json()["worker_id"]
            return wid, auth

        for p in ["roan", "redalert", "other"]:
            assert c.post("/v1/projects", headers=ADMIN, json={"name": p}).status_code == 201
        assert c.post("/v1/members", headers=ADMIN, json={"email": EMAIL, "role": "owner", "invite": False,
                      "projects": ["roan", "redalert"]}).status_code == 201
        # the member connects their own computer; an admin does not issue it for them
        server.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
                      server.token_hash("lead-session"), server.project(), EMAIL, server.now(3600))
        lead = {"Cookie": server.SESSION_COOKIE + "=lead-session", "X-AR-Session": "1"}
        setup = {"name": "desk", "client_type": "claude_desktop", "owner_email": EMAIL, "instance": "agents"}
        r = c.post("/v1/connect", headers=ADMIN | LOCAL, json=setup | {"project": "roan"})
        assert r.status_code == 403 and r.json()["error_code"] == "CONNECTOR_SELF_ONLY"
        r = c.post("/v1/connect", headers=lead | LOCAL, json=setup | {"project": ""})
        assert r.status_code == 403 and r.json()["error_code"] == "PROJECT_FORBIDDEN"
        setup["project"] = "roan"
        code = c.post("/v1/connect", headers=lead | LOCAL, json=setup).json()
        assert code["instance"] == "agents" and code["project"] == "roan"
        claim = c.post("/v1/connect/claim", headers=LOCAL, json={"code": code["code"]}).json()
        auth = bearer(claim["key"])
        def assigned():
            return [r["pname"] for r in server.db.all(
                """SELECT mp.pname FROM member_projects mp JOIN projects p ON p.name=mp.pname
                   WHERE p.archived_at IS NULL AND mp.project=? AND mp.email=?
                   ORDER BY mp.pname!='default', mp.pname""", server.project(), EMAIL)]
        def move(project):
            r = c.put("/v1/client-keys/" + claim["client_id"] + "/project", headers=ADMIN, json={"project": project})
            assert r.status_code == 200 and r.json()["project"] == project, r.text
            # a key issued to a person lists every project that person can use; own is its default
            listed = call(auth, "list_my_projects")
            assert listed["own"] == project
            assert [p["name"] for p in listed["projects"]] == assigned()

        assert [p["name"] for p in call(auth, "list_my_projects")["projects"]] == assigned() == ["redalert", "roan"]
        assert c.post("/v1/connect", headers=lead | LOCAL, json=setup).status_code == 409
        move("roan")
        for tool in ["list_tasks", "list_sessions", "list_projects", "list_workers", "list_project_sessions"]:
            call(auth, tool)
            call(auth, tool, "PROJECT_FORBIDDEN", project="other")
        for path in ["tasks", "projects/other/sessions"]:
            r = c.post("/v1/" + path, headers=auth, json={"project": "other", "name": "x", "prompt": "x"})
            assert r.status_code == 403 and r.json()["error_code"] == "PROJECT_FORBIDDEN"
        call(auth, "create_project_session", "PROJECT_FORBIDDEN", project="other", name="chat")
        call(auth, "close_project_session", "403", project="other", name="chat")
        role = {"role": "Coordinator", "client_id": claim["client_id"]}
        endpoint = "/v1/projects/{}/connector-role"
        assert c.put(endpoint.format("roan"), headers=auth, json=role).status_code == 403
        assert c.put(endpoint.format("other"), headers=ADMIN, json=role).status_code == 403
        assert c.put(endpoint.format("roan"), headers=ADMIN, json=role).status_code == 200

        register("paid")
        wid, worker = register("sub")
        for host, mode in [("paid", "api"), ("sub", "subscription")]:
            server.apply_usage_report(host, {"codex": {"account_type": mode}})
        s = call(auth, "create_project_session", project="roan", role="review", name="chat", note="review")
        assert (s["worker_id"], s["adapter"], s["creator_client"]) == (wid, "codex", claim["client_id"])
        second, _ = register("second")
        server.apply_usage_report("second", {"codex": {"account_type": "subscription"}})
        assert call(auth, "create_project_session", project="roan", role="review", name="balanced")["worker_id"] == second
        server.db.run("UPDATE workers SET status='offline' WHERE id=?", second)
        assert call(auth, "create_project_session", project="roan", role="review", name="online")["worker_id"] == wid
        for i in range(2):
            t = call(auth, "submit_task", project="roan", prompt="continue", session="chat")
            assert t["project"] == "roan"
            lease = c.post("/w/lease?wait=0", headers=worker, json={"worker_id": wid}).json()["task"]
            assert lease["id"] == t["id"]
            if i:
                assert lease["native_session_id"] == "native26"
            path = "/w/tasks/" + t["id"]
            event = {"kind": "stdout", "payload": {"type": "turn.completed", "usage": {"input_tokens": 9, "output_tokens": 2}}}
            assert c.post(path + "/events", headers=worker, json={"worker_id": wid, "events": [event]}).status_code == 200
            assert c.post(path + "/complete", headers=worker, json={"worker_id": wid, "status": "succeeded",
                          "result": {"ok": True}, "native_session_id": "native26"}).status_code == 200
        call(auth, "submit_task", "PROJECT_FORBIDDEN", project="other", prompt="fail")
        move("redalert")
        call(auth, "submit_task", "404", project="redalert", session="new", prompt="fail")
        call(auth, "submit_task", "EMPTY_PROMPT", project="redalert", session="new", create_session=True, role="review", prompt=" ")
        assert not call(auth, "list_project_sessions", project="redalert")["sessions"]
        new = call(auth, "submit_task", project="redalert", session="new", create_session=True, role="review", prompt="ok")
        assert new["project"] == "redalert"
        assert call(auth, "list_tasks", project="redalert")["tasks"][0]["id"] == new["id"]
        move("roan")
        assert c.get("/v1/stats?project=roan", headers=auth).json()["project_usage"] == [
            {"project": "roan", "display_name": None, "host": "sub", "adapter": "codex", "tasks": 2, "tokens": 22}]
        server.db.add_project_tokens("other", "paid", "codex", 123)
        # the key sees every project its owner can use (roan and redalert), never the others
        assert {r["project"] for r in c.get("/v1/stats", headers=auth).json()["project_usage"]} == {"roan", "redalert"}
        call(auth, "close_project_session", project="roan", name="chat")
        call(auth, "create_project_session", "SESSION_EXISTS", project="roan", role="review", name="chat")

        def change(names):
            assert c.patch("/v1/members/" + EMAIL, headers=ADMIN, json={"projects": names}).status_code == 200

        change(["roan", "redalert", "other"])
        # another project this member can use is allowed by name; the default stays the bound one
        assert call(auth, "submit_task", project="other", prompt="x")["project"] == "other"
        move("other")
        assert call(auth, "submit_task", prompt="assigned")["project"] == "other"
        change(["roan"])
        assert c.get("/v1/projects", headers=auth).status_code == 403
        move("roan")
        call(auth, "submit_task", "PROJECT_FORBIDDEN", prompt="x", project="redalert")
        assert c.get("/v1/tasks/" + new["id"], headers=auth).status_code == 403
        assert call(auth, "submit_task", prompt="single")["project"] == "roan"
        call(auth, "submit_task", "PROJECT_FORBIDDEN", project="roan", session_key="ps:other/hidden", prompt="blocked")
        call(auth, "create_project_session", role="review", name="inferred")
        assert c.delete("/v1/members/" + EMAIL, headers=ADMIN).status_code == 200
        assert c.get("/v1/projects", headers=auth).status_code == 401

        for bound in [None, "roan"]:
            old = c.post("/v1/clients", headers=ADMIN, json={"name": "old", "project": bound}).json()
            legacy = bearer(old["key"])
            assert old["legacy"]
            call(legacy, "create_project_session", project=bound or "default", role="review", name="old-" + str(bound))
            if bound:
                call(legacy, "submit_task", "PROJECT_MISMATCH", project="other", prompt="x")
                assert call(legacy, "submit_task", prompt="old")["project"] == bound
                grant = endpoint.format("other")
                denied = c.put(grant, headers=ADMIN, json=role | {"client_id": old["id"]})
                assert denied.status_code == 403 and denied.json()["error_code"] == "PROJECT_FORBIDDEN"
                assert c.put(endpoint.format(bound), headers=ADMIN, json=role | {"client_id": old["id"]}).status_code == 200
                call(legacy, "create_project_session", "PROJECT_MISMATCH", project="other", role="review", name="added")
                assert c.put(endpoint.format(bound), headers=ADMIN, json=role | {"client_id": None}).status_code == 200
                call(legacy, "list_tasks", "403", project="other")
    # Simulate upgrading an old database with historical events, then a normal restart.
    import sqlite3
    with sqlite3.connect(std_server / "test.db") as conn:
        conn.execute("DROP TABLE project_tokens")
    for _ in range(2):
        upgraded = server.DB(str(std_server / "test.db"))
        assert upgraded.one("SELECT tokens FROM project_tokens WHERE project='roan' AND host='sub'")["tokens"] == 22
        upgraded.conn.close()
    print("example-change shared connector: ok")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__]))
