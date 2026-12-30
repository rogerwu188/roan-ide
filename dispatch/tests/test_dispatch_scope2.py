"""a dispatcher's authorization (∩ its owner's projects) holds at every step, not only when
an order is sent: queue display, the lease and its transaction, continuation handoff and history, unlease.
Plus the default-project fix for configured keys, an explicit PUT body, and resets that keep the limit.
Isolated temporary SQLite, synthetic people, keys, workers and repos only; no network, no real machine."""
import json
import threading
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

ADMIN = {"Authorization": "Bearer admin-ds2-synthetic"}
WORKER = {"Authorization": "Bearer worker-ds2-synthetic"}
ALICE, BOB = "alice@example.org", "bob@example.org"
REPO = "synth-org/ds2-repo"


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin-ds2-synthetic")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker-ds2-synthetic")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "ds2.db"))
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "ds2.db")), raising=False)
    c = TestClient(s.app)
    for n in ("alpha", "beta", "gamma"):
        assert c.post("/v1/projects", headers=ADMIN, json={"name": n}).is_success
    s.project_repositories.grant(s.db, "alpha", REPO, REPO)
    web = {e: member(s, c, e, projects) for e, projects in ((ALICE, ["alpha", "beta"]), (BOB, ["alpha"]))}
    for host, name, adapters in (("one", "w", ["claude_code"]), ("two", "w", ["claude_code", "codex"])):
        r = c.post("/w/register", headers=WORKER, json=dict(host=host, name=name, max_concurrency=2,
                                                             adapters=adapters, features=["slots", "prep"]))
        assert r.is_success, r.text
    try:
        yield s, c, web
    finally:
        c.close()
        s.db.conn.close()


def member(s, c, email, projects, role="member"):
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role=role, invite=False, projects=projects))
    assert r.status_code == 201, r.text
    s.db.run("INSERT OR REPLACE INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("t-" + email), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=t-" + email, "X-AR-Session": "1"}


def agent_key(s, email, label=None):
    row, key = s.issue_client_key("A", "submitter", "desktop", "ROAN IDE" if label else None, email, "agent",
                                  owner_email=email, client_label=label)
    return row["id"], {"Authorization": "Bearer " + key}


def scope(c, cid, projects):
    r = c.put(f"/v1/dispatchers/{cid}/projects", headers=ADMIN, json={"projects": projects})
    assert r.is_success, r.text
    return r.json()


def lease(c, wid):
    r = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid})
    assert r.is_success, r.text
    return r.json()["task"]


def drain(c):
    got = []
    for wid in ("one:w", "two:w", "one:w", "two:w"):
        t = lease(c, wid)
        if t:
            got.append(t["id"])
    return got


def submit(c, h, **kw):
    r = c.post("/v1/tasks", headers=h, json={"prompt": "synthetic work", **kw})
    assert r.is_success, r.text
    return r.json()["id"]


def succeed(c, tid, wid):
    sha = (tid.encode().hex() * 40)[:40]
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=wid, status="succeeded", native_session_id="native-synthetic-" + tid,
        result={"final_text": "done " + tid, "branch": f"ar/{tid}", "commit_sha": sha,
                "push": {"pushed": True, "branch": f"ar/{tid}", "commit_sha": sha}}))
    assert r.is_success, r.text


# ---- 1. queue, lease, transaction, handoff, unlease -----------------------------------------------------

def test_lease_waits_for_authorization_and_resumes(rt):
    s, c, web = rt
    a1, k1 = agent_key(s, ALICE)
    a2, k2 = agent_key(s, ALICE, "ROAN IDE · synthetic")
    _, bob = agent_key(s, BOB)
    shared = c.post("/v1/clients", headers=ADMIN, json={"name": "alpha-bot", "project": "alpha"}).json()
    shared = {"Authorization": "Bearer " + shared["key"]}
    scope(c, a1, ["alpha", "beta"])
    running = submit(c, k1, project="alpha")
    assert lease(c, "one:w")["id"] == running
    plain = submit(c, k1, project="alpha")
    pinned = submit(c, k1, project="alpha", pin_worker="two:w")
    named = submit(c, k1, project="alpha", session_key="synthetic-named")
    beta = submit(c, k1, project="beta")
    others = [submit(c, k2, project="alpha"), submit(c, bob, project="alpha"), submit(c, shared),
              submit(c, web[ALICE], project="alpha")]

    scope(c, a1, ["beta"])   # narrowed after the orders were queued
    for tid in (plain, pinned, named):
        v = c.get(f"/v1/tasks/{tid}", headers=ADMIN).json()
        assert v["queue_reason"] == "dispatcher_scope" and "授权" in v["queue_reason_text"], v
        assert ALICE not in json.dumps(v["queue_reason_text"]) and a1 not in v["queue_reason_text"]
        assert c.get(f"/v1/tasks/{tid}", headers=web[ALICE]).json()["queue_reason"] == "dispatcher_scope"
        assert c.get(f"/v1/tasks/{tid}", headers=k1).status_code in (403, 404)   # no longer its project
    got = set()
    for _ in range(6):
        got |= set(drain(c))
        for tid in list(got):
            if s.get_task(tid)["status"] == "leased":
                succeed(c, tid, s.get_task(tid)["worker_id"])
    assert {beta, *others} <= got, got
    assert not got & {plain, pinned, named}
    for tid in (plain, pinned, named):
        assert s.get_task(tid)["status"] == "queued"
    assert s.get_task(running)["status"] in ("leased", "succeeded")   # never touched

    scope(c, a1, ["alpha", "beta"])   # restored: they go
    got = set()
    for _ in range(4):
        got |= set(drain(c))
        for tid in list(got):
            if s.get_task(tid)["status"] == "leased":
                succeed(c, tid, s.get_task(tid)["worker_id"])
    assert {plain, pinned, named} <= got


def test_transaction_recheck(rt, monkeypatch):
    """Narrowed between the candidate pass and the claim: the claim's own recheck refuses it."""
    s, c, _ = rt
    a1, k1 = agent_key(s, ALICE)
    scope(c, a1, ["alpha"])
    tid = submit(c, k1, project="alpha")
    real = s.continuation.project
    calls = {"n": 0}

    def narrowing(mod, row, w):
        calls["n"] += 1
        if calls["n"] == 2:   # the transaction's own call
            s.db.run("DELETE FROM dispatcher_projects WHERE client_id=?", a1)
        return real(mod, row, w)
    monkeypatch.setattr(s.continuation, "project", narrowing)
    assert lease(c, "two:w") is None
    assert calls["n"] >= 2 and s.get_task(tid)["status"] == "queued"


def test_continuation_handoff_unlease_and_history(rt, monkeypatch):
    s, c, web = rt
    a1, k1 = agent_key(s, ALICE)
    scope(c, a1, ["alpha"])
    root = submit(c, k1, project="alpha", repo=REPO, push=True)
    assert lease(c, "one:w")["id"] == root
    succeed(c, root, "one:w")
    step = submit(c, k1, prompt="step", continue_from=root)
    s.db.run("UPDATE workers SET status='offline' WHERE id='one:w'")   # would hand over to two:w
    scope(c, a1, [])   # narrowed to nothing (explicit empty)
    assert lease(c, "two:w") is None
    v = c.get(f"/v1/tasks/{step}", headers=ADMIN).json()
    assert v["queue_reason"] == "dispatcher_scope" and not v.get("handoff_reason")
    assert "没有可核验" in s.continuation.context(s, s.get_task(step))   # no history passed on
    scope(c, a1, ["alpha"])
    got = lease(c, "two:w")
    assert got["id"] == step and "done " + root in got["prompt"]
    # an order that was handed back (unlease) and narrowed meanwhile waits again
    s.unlease(step, "two:w")
    assert s.get_task(step)["status"] == "queued"
    scope(c, a1, [])
    assert lease(c, "two:w") is None
    scope(c, a1, ["alpha"])
    assert lease(c, "two:w")["id"] == step


def test_busy_affinity_900s_handoff_waits(rt, monkeypatch):
    s, c, _ = rt
    a1, k1 = agent_key(s, ALICE)
    scope(c, a1, ["alpha"])
    root = submit(c, k1, project="alpha", repo=REPO, push=True)
    assert lease(c, "one:w")["id"] == root
    succeed(c, root, "one:w")
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('one','claude_code',1)")
    busy = submit(c, ADMIN, prompt="busy", pin_worker="one:w")
    assert lease(c, "one:w")["id"] == busy
    step = submit(c, k1, prompt="step", continue_from=root)
    start = datetime.fromisoformat(s.get_task(step)["created_at"].rstrip("Z"))
    monkeypatch.setattr(s, "now", lambda offset=0: (start + timedelta(seconds=901 + offset))
                        .strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    s.db.run("UPDATE workers SET last_heartbeat_at=?", s.now())
    scope(c, a1, ["beta"])
    assert lease(c, "two:w") is None
    assert c.get(f"/v1/tasks/{step}", headers=ADMIN).json()["queue_reason"] == "dispatcher_scope"
    scope(c, a1, ["alpha", "beta"])
    assert lease(c, "two:w")["id"] == step


def test_member_rights_and_removal(rt):
    s, c, web = rt
    a1, k1 = agent_key(s, ALICE)
    _, k_open = agent_key(s, ALICE, "ROAN IDE · open")   # not configured: old behaviour
    scope(c, a1, ["alpha", "beta"])
    t1 = submit(c, k1, project="alpha")
    t_open = submit(c, k_open, project="alpha")
    assert c.patch(f"/v1/members/{ALICE}", headers=ADMIN, json={"projects": ["beta"]}).is_success
    assert c.get(f"/v1/tasks/{t1}", headers=ADMIN).json()["queue_reason"] == "dispatcher_scope"
    got = drain(c)
    assert t1 not in got and t_open in got   # an unconfigured dispatcher keeps the old (queue-time) rule
    assert c.patch(f"/v1/members/{ALICE}", headers=ADMIN, json={"projects": ["alpha", "beta"]}).is_success
    assert t1 in drain(c)
    t2 = submit(c, k1, project="beta")
    assert c.delete(f"/v1/members/{ALICE}", headers=ADMIN).is_success
    assert t2 not in drain(c) and s.get_task(t2)["status"] == "queued"
    assert c.get(f"/v1/tasks/{t2}", headers=ADMIN).json()["queue_reason"] == "dispatcher_gone"


# ---- 2. a configured dispatcher is held to its authorization, not to its old default ----------------------

def test_configured_key_survives_default_loss(rt):
    s, c, web = rt
    key = c.post("/v1/me/key", headers=web[ALICE], json={"project": "alpha"}).json()
    k = {"Authorization": "Bearer " + key["key"]}
    kid = s.db.one("SELECT id FROM client_keys WHERE client_type='personal' AND owner_email=?", ALICE)["id"]
    scope(c, kid, ["alpha", "beta"])
    assert c.patch(f"/v1/members/{ALICE}", headers=ADMIN, json={"projects": ["beta"]}).is_success  # default A taken
    assert [p["name"] for p in c.get("/v1/projects", headers=k).json()["projects"]] == ["beta"]
    r = c.post("/v1/tasks", headers=k, json={"prompt": "x"})
    assert r.is_success and (r.json()["project"], r.json()["project_from"]) == ("beta", "single")
    assert c.post("/v1/tasks", headers=k, json={"prompt": "x", "project": "beta"}).json()["project"] == "beta"
    assert c.post("/v1/tasks", headers=k, json={"prompt": "x", "project": "alpha"}).status_code == 403
    v = next(d for d in c.get("/v1/dispatchers", headers=ADMIN).json()["dispatchers"] if d["id"] == kid)
    assert v["projects"] == ["beta"] and v["default_project"] is None
    # archived default with an explicit grant elsewhere
    assert c.patch(f"/v1/members/{ALICE}", headers=ADMIN, json={"projects": ["alpha", "beta", "gamma"]}).is_success
    scope(c, kid, ["alpha", "beta", "gamma"])
    assert c.delete("/v1/projects/alpha", headers=ADMIN).status_code in (200, 204)
    r = c.post("/v1/tasks", headers=k, json={"prompt": "x"})
    assert r.status_code == 400 and r.json()["error_code"] == "CLIENT_PROJECT_UNSET"   # several: asked, not guessed
    assert {p["name"] for p in r.json()["projects"]} == {"beta", "gamma"}
    assert c.post("/v1/tasks", headers=k, json={"prompt": "x", "project": "gamma"}).json()["project"] == "gamma"
    assert c.put("/v1/projects/gamma/repos", headers=ADMIN, json={"repos": [REPO]}).is_success
    r = c.post("/v1/tasks", headers=k, json={"prompt": "x", "repo": REPO})
    assert (r.json()["project"], r.json()["project_from"]) == ("gamma", "repo")
    r = c.post("/v1/tasks", headers=k | {"X-Roan-Project": "beta"}, json={"prompt": "x"})
    assert (r.json()["project"], r.json()["project_from"]) == ("beta", "workspace")
    # leaving this site or revocation ends it
    c.post(f"/v1/clients/{kid}/revoke", headers=ADMIN)
    assert c.get("/v1/projects", headers=k).status_code == 401


def test_unconfigured_key_keeps_old_constraints(rt):
    s, c, web = rt
    key = c.post("/v1/me/key", headers=web[ALICE], json={"project": "alpha"}).json()
    k = {"Authorization": "Bearer " + key["key"]}
    assert c.delete("/v1/projects/alpha", headers=ADMIN).status_code in (200, 204)
    assert c.get("/v1/projects", headers=k).status_code == 409   # PROJECT_DELETED, as before


def test_removed_owner_is_refused(rt):
    s, c, web = rt
    a1, k1 = agent_key(s, ALICE)
    scope(c, a1, ["alpha"])
    s.db.run("DELETE FROM members WHERE email=?", ALICE)   # left this site (keys not even revoked)
    assert c.get("/v1/projects", headers=k1).status_code == 403
    key = s.issue_client_key("P", "submitter", None, None, BOB, "personal", project="alpha", owner_email=BOB)
    pid, pk = key[0]["id"], {"Authorization": "Bearer " + key[1]}
    scope(c, pid, ["alpha"])
    s.db.run("DELETE FROM members WHERE email=?", BOB)
    assert c.get("/v1/projects", headers=pk).status_code == 403


# ---- 3. explicit body, restore, resets, roles, concurrency --------------------------------------------------

def test_put_needs_projects_and_restore_is_delete(rt):
    s, c, _ = rt
    a1, k1 = agent_key(s, ALICE)
    for body in ({}, {"projects": None}):
        r = c.put(f"/v1/dispatchers/{a1}/projects", headers=ADMIN, json=body)
        assert r.status_code == 400 and r.json()["error_code"] == "PROJECTS_REQUIRED"
        assert not s.db.one("SELECT 1 FROM dispatcher_scopes WHERE client_id=?", a1)
    scope(c, a1, ["alpha"])
    r = c.put(f"/v1/dispatchers/{a1}/projects", headers=ADMIN, json={"projects": None})
    assert r.status_code == 400 and s.dispatcher_limit(a1) == {"alpha"}   # not silently restored
    assert scope(c, a1, [])["projects"] == []                               # 撤回全部派单权
    assert c.get("/v1/projects", headers=k1).json()["projects"] == []
    r = c.delete(f"/v1/dispatchers/{a1}/projects", headers=ADMIN)           # 恢复成员权限
    assert r.is_success and not r.json()["configured"] and r.json()["projects"] == ["alpha", "beta"]


def test_reset_keeps_limit_per_dispatcher(rt):
    s, c, web = rt
    first = c.post("/v1/me/key", headers=web[ALICE], json={"project": "alpha"}).json()
    kid = s.db.one("SELECT id FROM client_keys WHERE client_type='personal' AND revoked_at IS NULL")["id"]
    other, k_other = agent_key(s, ALICE, "ROAN IDE · other")
    scope(c, kid, ["beta"])
    r = c.post("/v1/me/key", headers=web[ALICE], json={"project": "alpha", "reset": True})
    assert r.status_code == 201, r.text
    new = s.db.one("SELECT id FROM client_keys WHERE client_type='personal' AND revoked_at IS NULL")["id"]
    assert new != kid and s.dispatcher_limit(new) == {"beta"}
    nk = {"Authorization": "Bearer " + r.json()["key"]}
    assert [p["name"] for p in c.get("/v1/projects", headers=nk).json()["projects"]] == ["beta"]
    assert c.get("/v1/projects", headers={"Authorization": "Bearer " + first["key"]}).status_code == 401
    assert s.dispatcher_limit(other) is None   # same email, other dispatcher: untouched
    assert [p["name"] for p in c.get("/v1/projects", headers=k_other).json()["projects"]] == ["alpha", "beta"]
    # the 个人接入密钥 reset keeps it too
    r = c.post("/v1/me/agent-key", headers=web[ALICE], json={})
    assert r.status_code == 201, r.text
    aid = r.json()["id"]
    scope(c, aid, [])
    r = c.post("/v1/me/agent-key", headers=web[ALICE], json={"reset": True})
    assert r.status_code == 201 and r.json()["id"] != aid
    assert s.dispatcher_limit(r.json()["id"]) == set()
    assert c.get("/v1/projects", headers={"Authorization": "Bearer " + r.json()["key"]}).json()["projects"] == []


def test_inherit_never_guesses(rt):
    s, c, _ = rt
    a, _ = agent_key(s, ALICE)
    b, _ = agent_key(s, ALICE, "ROAN IDE · b")
    n1, _ = agent_key(s, ALICE, "ROAN IDE · n1")
    n2, _ = agent_key(s, ALICE, "ROAN IDE · n2")
    scope(c, a, ["alpha"])
    s.inherit_dispatcher_scope([a, b], n1)        # one limited, one not: ambiguous
    assert s.dispatcher_limit(n1) == set()
    s.inherit_dispatcher_scope([b], n2)           # nothing configured: nothing written
    assert s.dispatcher_limit(n2) is None


def test_concurrent_resets_keep_limit(rt):
    s, c, web = rt
    c.post("/v1/me/key", headers=web[ALICE], json={"project": "alpha"})
    kid = s.db.one("SELECT id FROM client_keys WHERE client_type='personal' AND revoked_at IS NULL")["id"]
    scope(c, kid, ["beta"])
    barrier, codes = threading.Barrier(4), []

    def reset():
        cl = TestClient(s.app)
        barrier.wait(timeout=10)
        codes.append(cl.post("/v1/me/key", headers=web[ALICE], json={"project": "alpha", "reset": True}).status_code)
        cl.close()
    threads = [threading.Thread(target=reset) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert codes and all(x == 201 for x in codes), codes
    live = s.db.all("SELECT id FROM client_keys WHERE client_type='personal' AND revoked_at IS NULL")
    assert len(live) == 1 and s.dispatcher_limit(live[0]["id"]) == {"beta"}


def test_roles(rt):
    s, c, web = rt
    member(s, c, "root@example.org", [], role="admin")   # so Alice is not the last admin
    a1, k1 = agent_key(s, ALICE)
    scope(c, a1, ["beta", "alpha"])
    assert c.patch(f"/v1/members/{ALICE}", headers=ADMIN, json={"role": "admin"}).is_success
    assert [p["name"] for p in c.get("/v1/projects", headers=k1).json()["projects"]] == ["alpha", "beta"]
    assert c.patch(f"/v1/members/{ALICE}", headers=ADMIN, json={"role": "member", "projects": ["beta"]}).is_success
    assert [p["name"] for p in c.get("/v1/projects", headers=k1).json()["projects"]] == ["beta"]
    scope(c, a1, ["beta"])
    assert s.db.one("SELECT role FROM members WHERE email=?", ALICE)["role"] == "member"
    # web session of the member is never narrowed
    assert {p["name"] for p in c.get("/v1/projects", headers=web[ALICE]).json()["projects"]} == {"beta"}
