"""Private host controls, real one-time enroll/register and competing lease requests."""
import pytest

from common import trial_isolation
from test_task_append_outputs_integration import rt, ADMIN, member, submit, WORKER, ONE, USAGE

PATH = "/v1/me/terminals"
EMAIL = "sam@example.org"
BEN = "ben@example.org"
HOST = "studio"
FEATURES = [trial_isolation.FEATURE, "attachments", "task_append_v1"]


def enroll(t, host=HOST):
    r = t.c.post(PATH + "/enroll", headers=t.owner, json={"note": "Studio"})
    assert r.status_code == 201, r.text
    body = dict(host=host, name="w", code=r.json()["code"])
    joined = t.c.post("/w/enroll", json=body)
    assert joined.is_success, joined.text
    assert not t.c.post("/w/enroll", json=body).is_success
    auth = {"Authorization": "Bearer " + joined.json()["worker_token"]}
    r = t.c.post("/w/register", headers=auth, json=dict(host=host, name="w", adapters=["claude_code"],
                 max_concurrency=4, features=FEATURES))
    assert r.is_success, r.text
    return auth


@pytest.fixture
def personal(rt):
    t = rt
    t.owner = member(t.s, t.c, EMAIL, [])
    t.other = member(t.s, t.c, BEN, ["default"])
    assert t.c.post("/v1/projects", headers=t.owner, json=dict(name="studioapp")).is_success
    assert t.c.post("/v1/projects/studioapp/members", headers=t.owner, json=dict(email=BEN)).is_success
    t.auth = enroll(t)
    return t


def take(t, mine=True):
    r = t.c.post("/w/lease?wait=0", headers=t.auth if mine else WORKER,
                 json=dict(worker_id="studio:w" if mine else ONE, features=FEATURES))
    assert r.is_success, r.text
    return r.json()["task"]


def test_lease_and_source(personal):
    t = personal
    t.s.apply_usage_report(HOST, {"claude_code": dict(health="ok", account_type="subscription")})
    unrelated = submit(t.c, t.other, project="default")["id"]
    assert not take(t)
    assert take(t, False)["id"] == unrelated
    t.s.db.run("UPDATE meta SET value='audit' WHERE key='worker_access_mode'")
    for suffix in ("", "/result", "/events/recent"):
        assert t.c.get("/v1/tasks/" + unrelated + suffix, headers=t.auth).status_code == 403
    for user in (t.owner, t.other):
        tid = submit(t.c, user, project="studioapp")["id"]
        assert not take(t, False)
        task = take(t)
        assert task and task["id"] == tid
        detail = t.c.get("/v1/tasks/" + tid, headers=user).json()
        assert detail["terminal_source"] == "own" and detail["own_source"] is True
        result = t.c.post(f"/w/tasks/{tid}/complete", headers=t.auth, json=dict(
            worker_id="studio:w", attempt=task["attempt"], leased_at=task["leased_at"], status="succeeded",
            result=dict(exit_code=0, final_text="done", usage=USAGE["usage"]), usage_report=USAGE))
        assert result.is_success, result.text
        assert t.s.db.one("SELECT 1 FROM own_source_parts WHERE task_id=?", tid)


def test_offline_and_pref(personal):
    t = personal
    edit = PATH + "/" + HOST
    assert t.c.patch(edit, headers=t.owner, json=dict(state="offline", name="Desk")).is_success
    tid = submit(t.c, t.other, project="studioapp")["id"]
    assert not take(t)
    assert take(t, False)["id"] == tid
    assert t.c.get("/v1/tasks/" + tid, headers=t.other).json()["terminal_source"] == "public"
    prefs = "/v1/projects/studioapp/prefs"
    assert t.c.patch(prefs, headers=t.other, json={"own_only": True}).status_code == 403
    assert t.c.patch(prefs, headers=t.owner, json={"own_only": True}).is_success
    tid = submit(t.c, t.owner, project="studioapp")["id"]
    assert not take(t, False)
    for state, projects in (("paused", None), ("active", []), ("active", ["studioapp"])):
        assert t.c.patch(edit, headers=t.owner, json=dict(state=state, projects=projects)).is_success
        assert not take(t, False)
        if not projects:
            assert not take(t)
    assert take(t)["id"] == tid


def test_access_and_delete(personal):
    t = personal
    assert t.s.pool_policy(HOST)["state"] == "private"
    assert t.c.get(PATH, headers=t.other).json()["terminals"] == []
    pool = f"/v1/machines/{HOST}/pool"
    assert t.c.get(pool, headers=t.other).status_code == 403
    assert t.c.put(pool, headers=t.other, json={"state": "public"}).status_code == 403
    assert t.s.pool_policy(HOST)["state"] == "private"
    assert t.c.get(PATH, headers=t.owner).json()["terminals"][0]["name"] == "Studio"
    for path in ("workers", "slots", "pool/summary", "me/workbench"):
        assert '"studio"' not in t.c.get("/v1/" + path, headers=t.other).text
    assert EMAIL in t.c.get("/v1/workers", headers=ADMIN).text
    for host in (HOST, "absent"):
        assert t.c.patch(PATH + "/" + host, headers=t.other, json={"state": "paused"}).status_code == 404
        assert t.c.delete(PATH + "/" + host, headers=t.other).status_code == 404
        assert t.c.post(f"/v1/workers/{host}:w/account-test/codex", headers=t.other).status_code == 404
        assert t.c.post(f"/v1/workers/{host}:w/gemini", headers=t.other, json={"enabled": True}).status_code == 404
    assert t.c.patch(PATH + "/" + HOST, headers=t.owner, json={"projects": ["default"]}).status_code == 403
    assert t.c.delete(PATH + "/" + HOST, headers=t.owner).is_success
    assert t.s.worker_token_kind("studio:w") == "revoked"
    assert not t.c.get(PATH, headers=t.owner).json()["terminals"]


def test_team_loss(personal):
    t = personal
    tid = submit(t.c, t.other, project="studioapp")["id"]
    assert t.c.delete("/v1/projects/studioapp/members/" + t.s.member_instance(BEN), headers=t.owner).is_success
    assert not take(t)
    assert t.c.get("/v1/tasks/" + tid, headers=t.other).status_code in (403, 404)


def test_private_access_rechecked_after_transfer(personal):
    t = personal
    tid = submit(t.c, t.owner, project="studioapp")["id"]
    assert not take(t, False)
    assert t.c.put("/v1/projects/studioapp/lead", headers=t.owner,
                   json=dict(member_id=t.s.member_instance(BEN))).is_success
    assert not take(t)
    assert take(t, False)["id"] == tid
    assert t.c.patch(PATH + "/" + HOST, headers=t.owner, json={"projects": ["studioapp"]}).status_code == 403
    assert t.c.delete(PATH + "/" + HOST, headers=t.other).status_code == 404


def test_member_cannot_replace_terminal(personal):
    t = personal
    code = t.c.post(PATH + "/enroll", headers=t.other, json={}).json()["code"]
    r = t.c.post("/w/enroll", json=dict(host=HOST, name="w", code=code))
    assert r.status_code == 409
    assert not take(t)
    assert t.s.db.one("SELECT member_id FROM member_terminals WHERE host=?", HOST)["member_id"] == t.s.member_instance(EMAIL)


def test_enroll_defaults_and_no_unilateral_sharing(personal):
    t = personal
    assert t.s.pool_policy(HOST)["state"] == "private"
    assert t.c.patch(PATH + "/" + HOST, headers=t.owner, json={"state":"public"}).status_code == 422
    for headers in (t.owner, ADMIN):
        assert not t.c.put(f"/v1/machines/{HOST}/pool", headers=headers, json={"state":"public"}).is_success
    assert t.s.pool_policy(HOST)["state"] == "private"
    for host, body, state in (("common", {}, "public"), ("hidden", {"private": True}, "private")):
        res = t.c.post("/v1/enroll", headers=ADMIN, json=body)
        assert res.status_code == 201
        joined = t.c.post("/w/enroll", json=dict(host=host, name="w", code=res.json()["code"]))
        assert joined.is_success, joined.text
        assert t.s.pool_policy(host)["state"] == state
    res = t.c.post("/v1/enroll", headers=ADMIN, json={})
    assert not t.c.post("/w/enroll", json=dict(host=HOST, name="w", code=res.json()["code"])).is_success
    assert t.s.pool_policy(HOST)["state"] == "private"


def test_no_free_slot_uses_public_pool(personal):
    t = personal
    t.s.db.run("UPDATE workers SET max_concurrency=1 WHERE host=?", HOST)
    first = submit(t.c, t.owner, project="studioapp")["id"]
    assert not take(t, False)
    assert take(t)["id"] == first
    second = submit(t.c, t.owner, project="studioapp")["id"]
    assert take(t, False)["id"] == second
