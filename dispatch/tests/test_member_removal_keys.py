"""Remove a project lead using a disposable site and synthetic credentials."""
from pathlib import Path

from test_task_append import ADMIN, login, new_key, rt
from page_source import chinese

EMAIL = "lead@example.org"


def test_remove_issuer_revokes_active_keys_only(rt):
    s, c, _ = rt
    lead = login(s, c, EMAIL)
    s.project_roles.set_lead(s.db, "default", EMAIL, None, s.now())
    issued = c.post("/v1/clients", headers=lead,
                    json=dict(name="shared", project="default", client="program"))
    assert issued.status_code == 201
    shared = issued.json()
    assert shared["owner_email"] is None and shared["created_by"] == EMAIL
    auth = {"Authorization": "Bearer " + shared["key"]}
    assert c.post("/v1/tasks", headers=auth, json={"prompt": "before"}).status_code == 201
    assert c.put("/v1/projects/default/connector-role", headers=ADMIN,
                 json={"role": "Coordinator", "client_id": shared["id"]}).is_success
    owned, _ = s.issue_client_key("owned", "submitter", None, None, "setup", owner_email=EMAIL, project="default")
    both, _ = s.issue_client_key("both", "submitter", None, None, EMAIL, "agent", owner_email=EMAIL)
    old, _ = s.issue_client_key("old", "session", None, None, EMAIL)
    assert c.post(f"/v1/clients/{old['id']}/revoke", headers=ADMIN).is_success
    _, unrelated = new_key(c, "other")
    pending = c.post("/v1/connect", headers=lead | {"X-Forwarded-Proto": "https"},
                     json=dict(name="pending", project="default", client_type="ar"))
    assert pending.status_code == 201

    response = c.delete("/v1/members/" + EMAIL, headers=ADMIN)
    assert response.status_code == 200
    expected = sorted([{"id": k["id"], "name": k["name"]} for k in [shared, owned, both]], key=lambda k: k["id"])
    assert response.json() == {"ok": True, "revoked_keys": expected, "workers": []}
    assert not s.db.one("SELECT 1 FROM connector_roles WHERE client_id=?", shared["id"])
    assert c.post("/v1/tasks", headers=auth, json={"prompt": "after"}).status_code == 401
    assert c.post("/v1/tasks", headers=unrelated, json={"prompt": "ok"}).status_code == 201
    assert c.post("/v1/connect/claim", json={"code": pending.json()["code"]}).status_code == 401
    assert c.get("/v1/me", headers=lead).status_code == 401


def test_worker_review_includes_pending_registration_without_revocation(rt):
    s, c, _ = rt
    login(s, c, EMAIL)
    s.db.run("UPDATE workers SET owner_email=? WHERE id='one:w'", EMAIL)
    for wid, owner, revoked in [("one:w", EMAIL, None), ("new:w", EMAIL, None),
                                ("old:w", EMAIL, s.now()), ("other:w", "other@example.org", None)]:
        s.db.run("INSERT INTO worker_tokens(worker_id,token_hash,owner_email,revoked_at) VALUES(?,?,?,?)",
                 wid, s.token_hash(wid), owner, revoked)
    before = s.db.all("SELECT worker_id, owner_email, revoked_at FROM worker_tokens ORDER BY worker_id")
    result = c.delete("/v1/members/" + EMAIL, headers=ADMIN).json()
    assert result == {"ok": True, "revoked_keys": [],
                      "workers": [{"id": "new:w", "name": "new:w"}, {"id": "one:w", "name": "w"}]}
    assert s.db.all("SELECT worker_id, owner_email, revoked_at FROM worker_tokens ORDER BY worker_id") == before
    assert s.worker_user("new:w")["worker_id"] == "new:w"


def test_removal_confirmation_mentions_shared_keys():
    html = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text())
    text = html.split('ask(`移除成员 ${', 1)[1].split('"移除", true', 1)[0]
    assert "个人及签发的共享密钥将被吊销" in text


def test_removal_revokes_only_pending_requests_of_that_member(rt):
    s, c, _ = rt
    lead = login(s, c, EMAIL)
    other = login(s, c, "other@example.org")
    queue = "/v1/project-requests"

    def apply(user, name):
        made = c.post("/v1/projects", headers=user, json={"name": name, "repos": ["demo/app"]})
        assert made.status_code == 201
        assert c.put(f"/v1/projects/{name}/trusted", headers=ADMIN, json={"trusted": False}).is_success
        trust = c.post(f"/v1/projects/{name}/trust-requests", headers=user, json={"reason": "测试本机资源"})
        assert trust.is_success
        return {made.json()["repo_requests"][0]["id"], trust.json()["trust_request"]["id"]}

    def approve(rid):
        return c.post(f"{queue}/{rid}/decision", headers=ADMIN, json={"decision": "approve"})

    removed = apply(lead, "catalog")
    kept = apply(other, "studio")
    past = c.post("/v1/projects/catalog/repos", headers=lead, json={"repo": "demo/approved"})
    approved = next(r["id"] for r in past.json()["repo_requests"] if r["repo"] == "demo/approved")
    assert approve(approved).is_success
    assert c.get(queue, headers=ADMIN).json()["count"] == 4

    assert c.delete("/v1/members/" + EMAIL, headers=ADMIN).is_success
    pending = c.get(queue, headers=ADMIN).json()
    assert pending["count"] == 2 and {r["id"] for r in pending["requests"]} == kept
    board = c.get("/v1/projects/catalog/board", headers=ADMIN).json()
    assert not board["trusted"] and not board["trust_pending"]
    assert board["confirmed_repos"] == ["demo/approved"]
    history = {r["id"]: r for r in [board["trust_request"], *board["repo_requests"]]}
    assert history[approved]["status"] == "approved"
    for rid in removed:
        assert history[rid]["status"] == "revoked" and history[rid]["decided_at"]
        response = approve(rid)
        assert response.status_code == 409 and response.json()["error_code"] == "REQUEST_CLOSED"
