"""STD42-COMPAT: a member's own web session (custom session_key) followed up from the task detail with that
member's own tool for the same project is accepted, queued in order, really leased to the original project,
and leased isolated (no native session id, no session directory, no history). Every other shape keeps the
DISPATCH/continuation protections. Isolated temporary SQLite, synthetic people, keys and workers only."""
import json

import pytest
from fastapi.testclient import TestClient

ADMIN = {"Authorization": "Bearer admin-b42-synthetic"}
WORKER = {"Authorization": "Bearer worker-b42-synthetic"}
E, OTHER = "stone@example.org", "rock@example.org"
NATIVE = "native-synthetic-b42"


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin-b42-synthetic")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker-b42-synthetic")
    monkeypatch.delenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", raising=False)
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "b42.db"))
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "b42.db")), raising=False)
    c = TestClient(s.app)
    for n in ("studio", "lab"):
        assert c.post("/v1/projects", headers=ADMIN, json={"name": n}).is_success
    web = {e: member(s, c, e) for e in (E, OTHER)}
    r = c.post("/w/register", headers=WORKER, json=dict(host="one", name="w", max_concurrency=2,
                                                         adapters=["claude_code"], features=["slots", "prep"]))
    assert r.is_success, r.text
    try:
        yield s, c, web
    finally:
        c.close()
        s.db.conn.close()


def member(s, c, email):
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role="member", invite=False,
                                                       projects=["studio", "lab"]))
    assert r.status_code == 201, r.text
    s.db.run("INSERT OR REPLACE INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("t-" + email), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=t-" + email, "X-AR-Session": "1"}


def personal_key(c, web, project="studio"):
    r = c.post("/v1/me/key", headers=web, json={"project": project})
    assert r.status_code == 201, r.text
    return {"Authorization": "Bearer " + r.json()["key"]}


def web_parent(c, web, **kw):
    r = c.post("/v1/tasks", headers=web, json=dict(prompt="first", project="studio", session_key="chat", **kw))
    assert r.is_success, r.text
    return r.json()["id"]


def follow(c, auth, parent):
    return c.post(f"/v1/tasks/{parent}/messages", headers=auth, json={"prompt": "next"})


def lease(c):
    r = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": "one:w"})
    assert r.is_success, r.text
    return r.json()["task"]


def done(c, tid):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id="one:w", status="succeeded", native_session_id=NATIVE,
        result={"final_text": "private history of " + tid}))
    assert r.is_success, r.text


def reason(c, tid):
    return c.get(f"/v1/tasks/{tid}", headers=ADMIN).json().get("queue_reason")


def test_own_tool_follow_up_is_leased_in_order_and_isolated(rt):
    s, c, web = rt
    parent = web_parent(c, web[E])
    auth = personal_key(c, web[E])
    r = follow(c, auth, parent)
    assert r.status_code == 201, r.text
    step = r.json()
    kid = s.db.one("SELECT id FROM client_keys WHERE owner_email=? AND client_type='personal'", E)["id"]
    assert (step["project"], step["client_key_id"], step["session_key"]) == ("studio", kid, "chat")
    assert reason(c, step["id"]) == "session_busy"           # waits for the parent, in order
    got = lease(c)
    assert got["id"] == parent                                # the parent first
    assert lease(c) is None and reason(c, step["id"]) == "session_busy"
    done(c, parent)
    assert reason(c, step["id"]) == "awaiting_lease"          # same answer the lease gives
    got = lease(c)
    assert got["id"] == step["id"] and got["project"] == "studio"
    text = json.dumps(got)
    assert got["native_session_id"] is None and got["session_key"] is None
    assert NATIVE not in text and "private history" not in text
    assert got["work_subdir"] == f"projects/studio/{step['id']}"
    done(c, step["id"])
    # a second follow-up along the step, same tool: still fine
    r = follow(c, auth, step["id"])
    assert r.status_code == 201 and lease(c)["id"] == r.json()["id"]
    # the member's own next web turn in that session is also leased isolated, never with the native id
    r = c.post(f"/v1/tasks/{parent}/messages", headers=web[E], json={"prompt": "web again"})
    assert r.status_code == 201, r.text
    done(c, s.db.one("SELECT id FROM tasks WHERE status='leased'")["id"])
    got = lease(c)
    assert got["id"] == r.json()["id"] and got["native_session_id"] is None


@pytest.mark.parametrize("case", ["admin", "other_member", "other_project_key", "agent_key", "second_tool",
                                  "raw_session_key", "pinned", "revoked", "removed", "empty_scope", "shared"])
def test_counterexamples(rt, case):
    s, c, web = rt
    parent = web_parent(c, web[E], **({"pin_worker": "one:w"} if case == "pinned" else {}))
    auth = personal_key(c, web[E])
    if case == "admin":
        assert follow(c, ADMIN, parent).status_code == 403
        return
    if case == "other_member":
        assert follow(c, personal_key(c, web[OTHER]), parent).status_code == 404
        return
    if case == "other_project_key":   # the member's own tool, but bound to another project
        assert follow(c, personal_key(c, web[E], "lab"), parent).status_code == 404
        return
    if case == "agent_key":           # the multi-project 个人接入密钥 is not "this project's tool"
        _, key = s.issue_client_key("Stone", "submitter", None, None, E, "agent", owner_email=E)
        assert follow(c, {"Authorization": "Bearer " + key}, parent).status_code == 404
        return
    if case == "second_tool":         # one bridged tool per session; a second key of the same email is refused
        assert follow(c, auth, parent).status_code == 201
        _, key = s.issue_client_key("desk2", "submitter", "cli", "Claude Code", None, "claude_code",
                                    project="studio", owner_email=E)
        assert follow(c, {"Authorization": "Bearer " + key}, parent).status_code == 404
        return
    if case == "shared":              # a project's shared key (no owner) is nobody's own tool
        r = c.post("/v1/clients", headers=ADMIN, json={"name": "studio-bot", "project": "studio"})
        assert follow(c, {"Authorization": "Bearer " + r.json()["key"]}, parent).status_code == 404
        return
    if case == "raw_session_key":     # not along an explicit parent
        r = c.post("/v1/tasks", headers=auth, json=dict(prompt="x", project="studio", session_key="chat"))
        assert r.status_code == 404
        return
    if case == "pinned":
        assert follow(c, auth, parent).status_code == 404
        return
    step = follow(c, auth, parent).json()["id"]
    assert lease(c)["id"] == parent
    done(c, parent)
    kid = s.db.one("SELECT client_key_id FROM tasks WHERE id=?", step)["client_key_id"]
    if case == "revoked":
        assert c.post(f"/v1/clients/{kid}/revoke", headers=ADMIN).is_success
        assert lease(c) is None and reason(c, step) == "dispatcher_gone"
    if case == "removed":
        s.db.run("DELETE FROM members WHERE email=?", E)
        assert lease(c) is None and reason(c, step) == "session_scope"
    if case == "empty_scope":         # 撤回全部派单权 on that tool: waits with the authorization reason
        assert c.put(f"/v1/dispatchers/{kid}/projects", headers=ADMIN, json={"projects": []}).is_success
        assert lease(c) is None and reason(c, step) == "dispatcher_scope"
        assert c.delete(f"/v1/dispatchers/{kid}/projects", headers=ADMIN).is_success
        assert lease(c)["id"] == step


def test_general_mixed_sessions_stay_blocked(rt):
    s, c, web = rt
    parent = web_parent(c, web[E])
    auth = personal_key(c, web[E])
    assert lease(c)["id"] == parent
    done(c, parent)
    step = follow(c, auth, parent).json()["id"]
    s.db.run("DELETE FROM meta WHERE key=?", "bridge:" + step)   # same rows without the explicit-parent mark
    assert lease(c) is None and reason(c, step) == "session_scope"


@pytest.mark.parametrize("change", ["revoke", "delete", "reset", "rebind", "withdraw"])
def test_web_lease_survives_lost_tool_before_first_pickup(rt, change):
    s, c, web = rt
    root = web_parent(c, web[E])
    auth = personal_key(c, web[E])
    step = follow(c, auth, root).json()["id"]
    kid = s.get_task(step)["client_key_id"]
    path = f"/v1/dispatchers/{kid}/projects"
    assert c.put(path, headers=ADMIN, json={"projects": ["studio"]}).is_success
    if change in ("revoke", "delete"):
        assert c.post(f"/v1/clients/{kid}/revoke", headers=ADMIN).is_success
        if change == "delete":
            assert c.delete(f"/v1/clients/{kid}", headers=ADMIN).is_success
    elif change == "reset":
        r = c.post("/v1/me/key", headers=web[E], json={"project": "studio", "reset": True})
        assert r.status_code == 201
        assert follow(c, {"Authorization": "Bearer " + r.json()["key"]}, root).status_code == 404
    elif change == "rebind":
        assert c.put(f"/v1/client-keys/{kid}/project", headers=ADMIN, json={"project": "lab"}).is_success
    else:
        assert c.put(path, headers=ADMIN, json={"projects": []}).is_success
    got = lease(c)
    assert got and got["id"] == root and got["session_key"] is None
    assert got["native_session_id"] is None and "next" not in got["prompt"]
    done(c, root)
    assert lease(c) is None
    if change == "withdraw":
        assert reason(c, step) == "dispatcher_scope"
        assert c.delete(path, headers=ADMIN).is_success
        assert lease(c)["id"] == step
        done(c, step)
    else:
        if change != "rebind":
            assert reason(c, step) == "dispatcher_gone"
        assert c.post(f"/v1/tasks/{step}/cancel", headers=ADMIN).is_success
    later = follow(c, web[E], root)
    assert later.status_code == 201
    got = lease(c)
    assert got and got["id"] == later.json()["id"]
    assert got["session_key"] is None and got["native_session_id"] is None
    assert "private history" not in json.dumps(got) and NATIVE not in json.dumps(got)


def test_unrelated_parent_marker_is_not_bridge_proof(rt):
    s, c, web = rt
    root = web_parent(c, web[E])
    step = follow(c, personal_key(c, web[E]), root).json()["id"]
    s.db.run("UPDATE meta SET value='unrelated' WHERE key=?", "bridge:" + step)
    assert lease(c) is None and reason(c, root) == "session_scope"
