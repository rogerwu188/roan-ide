"""the lifecycle of an authorized dispatcher's key. Deleting it from the client list (after a
revocation, a member's removal or a personal reset) must never let its queued orders fall back to the
unconfigured rules: queue, unlease, handoff, continuation, checkpoint, receipts and slot reasons agree, and the
reason promises nothing. Unconfigured keys, web orders, shared keys, running orders and other dispatchers of the
same email are unchanged. Isolated temporary SQLite, synthetic people, keys and workers only."""
import json

from test_dispatch_scope2 import (ADMIN, ALICE, BOB, REPO, agent_key, drain, lease, rt, scope, submit,  # noqa: F401
                                  succeed)


def reason(c, tid):
    v = c.get(f"/v1/tasks/{tid}", headers=ADMIN).json()
    return v.get("queue_reason"), v.get("queue_reason_text") or ""


def revoke_delete(c, kid):
    assert c.post(f"/v1/clients/{kid}/revoke", headers=ADMIN).is_success
    r = c.delete(f"/v1/clients/{kid}", headers=ADMIN)
    assert r.is_success, r.text


def gone(c, s, tid):
    code, text = reason(c, tid)
    assert code == "dispatcher_gone", (code, text)
    assert "恢复" not in text and ALICE not in text
    assert s.get_task(tid)["status"] == "queued"


def test_deleted_key_never_revives_queued_orders(rt):
    s, c, web = rt
    a1, k1 = agent_key(s, ALICE)
    a2, k2 = agent_key(s, ALICE, "ROAN IDE · keep")   # same email, its own client_id
    scope(c, a1, ["alpha", "beta"])
    scope(c, a2, ["alpha"])
    running = submit(c, k1, project="alpha")
    assert lease(c, "one:w")["id"] == running
    plain = submit(c, k1, project="alpha")
    pinned = submit(c, k1, project="beta", pin_worker="two:w")
    named = submit(c, k1, project="alpha", session_key="synthetic-named")
    handback = submit(c, k1, project="beta", priority=0)
    assert lease(c, "two:w")["id"] == handback                  # leased, then handed back after the delete
    keep = submit(c, k2, project="alpha")
    web_order = submit(c, web[ALICE], project="alpha")

    revoke_delete(c, a1)
    assert not s.db.one("SELECT 1 FROM client_keys WHERE id=?", a1)
    assert a1 not in json.dumps(c.get("/v1/clients", headers=ADMIN).json())          # gone from the list
    assert a1 not in json.dumps(c.get("/v1/dispatchers", headers=ADMIN).json())
    s.unlease(handback, "two:w")
    for tid in (plain, pinned, named, handback):
        gone(c, s, tid)
    got = set()
    for _ in range(4):
        got |= set(drain(c))
        for tid in list(got):
            if s.get_task(tid)["status"] == "leased":
                succeed(c, tid, s.get_task(tid)["worker_id"])
    assert {keep, web_order} <= got and not got & {plain, pinned, named, handback}
    assert s.get_task(running)["status"] in ("leased", "running", "succeeded")       # never stopped
    succeed(c, running, "one:w")
    assert s.get_task(running)["status"] == "succeeded"
    groups = {g["queue_reason"] for g in c.get("/v1/slots", headers=ADMIN).json()["queue_reasons"]}
    assert "dispatcher_gone" in groups
    # an admin cannot "restore" what no longer exists
    assert c.delete(f"/v1/dispatchers/{a1}/projects", headers=ADMIN).status_code == 404
    assert c.put(f"/v1/dispatchers/{a1}/projects", headers=ADMIN, json={"projects": ["alpha"]}).status_code == 404
    gone(c, s, plain)


def test_continuation_and_checkpoint_after_delete(rt):
    s, c, web = rt
    a1, k1 = agent_key(s, ALICE)
    scope(c, a1, ["alpha"])
    root = submit(c, k1, project="alpha", repo=REPO, push=True)
    assert lease(c, "one:w")["id"] == root
    succeed(c, root, "one:w")
    step = submit(c, k1, prompt="step", continue_from=root)
    held = submit(c, k1, project="alpha")
    s.db.run("UPDATE tasks SET stops=? WHERE id=?", json.dumps([{
        "reason": "AGENT_SIGTERM", "worker_id": "one:w", "host": "one", "published": False,
        "commit_sha": "c" * 40}]), held)                        # an unpublished checkpoint on one:w
    s.db.run("UPDATE workers SET status='offline' WHERE id='one:w'")   # the step would be handed over
    revoke_delete(c, a1)
    assert lease(c, "two:w") is None
    s.db.run("UPDATE workers SET status='online' WHERE id='one:w'")
    assert lease(c, "one:w") is None                             # not even its checkpoint holder
    for tid in (step, held):
        gone(c, s, tid)
        assert "没有可核验" in s.continuation.context(s, s.get_task(tid))   # no history passed on
    # a new key (same name, same person) cannot continue the old chain or see it
    _, k_new = agent_key(s, ALICE)
    assert c.post("/v1/tasks", headers=k_new, json={"prompt": "x", "continue_from": root}).status_code == 404
    # reading its own project's tasks is the existing scope; it sees the same dead reason, nothing to restore
    assert c.get(f"/v1/tasks/{step}", headers=k_new).json()["queue_reason"] == "dispatcher_gone"
    assert lease(c, "two:w") is None


def test_member_removal_then_delete(rt):
    s, c, web = rt
    a1, k1 = agent_key(s, ALICE)
    scope(c, a1, ["alpha"])
    tid = submit(c, k1, project="alpha")
    assert c.delete(f"/v1/members/{ALICE}", headers=ADMIN).is_success     # revokes her keys
    assert reason(c, tid)[0] == "dispatcher_gone" and lease(c, "two:w") is None
    assert c.delete(f"/v1/clients/{a1}", headers=ADMIN).is_success
    gone(c, s, tid)
    # invited again: a new start, the old order stays dead
    assert c.post("/v1/members", headers=ADMIN, json=dict(email=ALICE, role="member", invite=False,
                                                          projects=["alpha"])).status_code == 201
    _, k_new = agent_key(s, ALICE)
    fresh = submit(c, k_new, project="alpha")
    assert drain(c) == [fresh]
    gone(c, s, tid)


def test_personal_reset_then_delete_old(rt):
    s, c, web = rt
    first = c.post("/v1/me/key", headers=web[ALICE], json={"project": "alpha"}).json()
    old = s.db.one("SELECT id FROM client_keys WHERE client_type='personal' AND revoked_at IS NULL")["id"]
    scope(c, old, ["alpha"])
    tid = submit(c, {"Authorization": "Bearer " + first["key"]})   # queued before the reset
    r = c.post("/v1/me/key", headers=web[ALICE], json={"project": "alpha", "reset": True})
    assert r.status_code == 201
    new = s.db.one("SELECT id FROM client_keys WHERE client_type='personal' AND revoked_at IS NULL")["id"]
    assert s.dispatcher_limit(new) == {"alpha"}
    assert reason(c, tid)[0] == "dispatcher_gone"                # revoked by the reset
    assert c.delete(f"/v1/clients/{old}", headers=ADMIN).is_success   # 清理旧记录
    gone(c, s, tid)
    nk = {"Authorization": "Bearer " + r.json()["key"]}
    fresh = submit(c, nk)
    assert drain(c) == [fresh]


def test_unconfigured_and_shared_unchanged(rt):
    s, c, web = rt
    a1, k1 = agent_key(s, ALICE)                                    # never configured
    tid = submit(c, k1, project="alpha")
    revoke_delete(c, a1)
    assert not s.db.one("SELECT 1 FROM dispatcher_retired WHERE client_id=?", a1)
    assert reason(c, tid)[0] not in ("dispatcher_gone", "dispatcher_scope")
    assert tid in drain(c)                                          # as before this change
    shared = c.post("/v1/clients", headers=ADMIN, json={"name": "alpha-bot", "project": "alpha"}).json()
    sid = shared["id"]
    st = submit(c, {"Authorization": "Bearer " + shared["key"]})
    revoke_delete(c, sid)
    assert st in drain(c)
    # a normal switch of authorization still works on a live key
    a2, k2 = agent_key(s, BOB)
    scope(c, a2, ["alpha"])
    t2 = submit(c, k2, project="alpha")
    scope(c, a2, [])
    assert reason(c, t2)[0] == "dispatcher_scope"
    scope(c, a2, ["alpha"])
    assert t2 in drain(c)
