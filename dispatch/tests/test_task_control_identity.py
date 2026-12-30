"""Task control with synthetic members, shared keys, session inboxes and legacy rows."""
from test_task_append import ADMIN, login, new_key, rt, submit


def agent(s, c, email, role="member"):
    web = login(s, c, email, role=role)
    _, key = s.issue_client_key("agent", "submitter", None, None, email, "agent", owner_email=email)
    return web, {"Authorization": "Bearer " + key}


def ticket(c, auth):
    return submit(c, auth, project="default", kind="inbox", target="inbox1")["id"]


def control(c, auth, tid, action):
    return c.post(f"/v1/tasks/{tid}/{action}", headers=auth, json={"target": "inbox2"})


def forbidden(c, auth, tid):
    for action in ("redirect", "cancel"):
        r = control(c, auth, tid, action)
        assert r.status_code == 403 and r.json()["error_code"] == "NOT_YOUR_TASK"


def permitted(c, auth, tid):
    assert control(c, auth, tid, "redirect").json()["target"] == "inbox2"
    assert control(c, auth, tid, "cancel").json()["status"] == "cancelled"


def test_same_name_after_rename_and_web_cancel(rt):
    s, c, _ = rt
    alice, a = agent(s, c, "alice@example.org")
    bob, b = agent(s, c, "bob@example.org")
    tid = ticket(c, a)
    assert c.post("/v1/me/profile", headers=bob, json={"name": s.get_task(tid)["submitter"]}).is_success
    forbidden(c, b, tid)
    assert s.get_task(tid)["target"] == "inbox1" and s.get_task(tid)["status"] == "queued"
    assert c.post("/v1/me/profile", headers=alice, json={"name": "renamed"}).is_success
    permitted(c, a, tid)
    run = submit(c, a, project="default")["id"]
    assert control(c, bob, run, "cancel").json()["status"] == "cancelled"


def test_key_and_member_instance_both_required(rt):
    s, c, _ = rt
    email = "alice@example.org"
    web, a = agent(s, c, email)
    tid = ticket(c, a)
    _, second = s.issue_client_key("alice", "submitter", None, None, email, "agent", owner_email=email,
                                   client_label="second")
    forbidden(c, {"Authorization": "Bearer " + second}, tid)
    forbidden(c, a, ticket(c, web))
    s.db.run("UPDATE members SET instance_id='replacement' WHERE project=? AND email=?", s.project(), email)
    forbidden(c, a, tid)


def test_shared_key_and_inbox_authority(rt):
    s, c, _ = rt
    _, shared = new_key(c)
    _, other = new_key(c, "Other")
    tid = ticket(c, shared)
    s.db.run("UPDATE tasks SET submitter='Other' WHERE id=?", tid)
    forbidden(c, other, tid)
    permitted(c, shared, tid)
    _, key = s.issue_client_key("inbox1", "session", None, None, None)
    inbox = {"Authorization": "Bearer " + key}
    tid = ticket(c, shared)
    assert control(c, inbox, tid, "redirect").status_code == 403
    assert control(c, inbox, tid, "cancel").is_success


def test_name_only_rows_require_management_or_web_cancel(rt):
    s, c, _ = rt
    web, alice = agent(s, c, "alice@example.org")
    lead_web, lead = agent(s, c, "lead@example.org")
    s.project_roles.set_lead(s.db, "default", "lead@example.org", None, s.now())

    def legacy():
        tid = ticket(c, alice)
        s.db.run("UPDATE tasks SET client_key_id=NULL, submitter_member_id=NULL, submitter_email=NULL WHERE id=?", tid)
        return tid

    tid = legacy()
    forbidden(c, alice, tid)
    assert control(c, web, tid, "redirect").status_code == 403
    assert control(c, web, tid, "cancel").is_success
    for auth in (lead_web, lead, ADMIN):
        permitted(c, auth, legacy())
