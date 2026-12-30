"""Gemini subscriptions, shared reservations, account usage and machine management.
Synthetic identities and a disposable SQLite only; no network, no credentials."""
import asyncio

import pytest
from fastapi import HTTPException

EMAIL = "one@example.invalid"
USER = dict(via="session", role="member", name="One", email=EMAIL, projects=["default", "p2"])
ADMIN = dict(via="session", role="admin", name="Two", email="two@example.invalid")
PEER = dict(via="session", role="member", name="Three", email="three@example.invalid", projects=["default"])
OK = dict(health="ok", active_model="gemini-test", account_type="subscription")


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_RUNTIME_PROJECT", raising=False)
    from server import app as s
    db = s.DB(str(tmp_path / "site.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    for user in (USER, ADMIN, PEER):
        db.run("INSERT INTO members(project,email,role) VALUES(?,?,?)", s.project(), user["email"], user["role"])
    db.run("INSERT OR IGNORE INTO projects(name,created_at) VALUES('p2',?)", s.now())
    for email, pname in ((EMAIL, "default"), (EMAIL, "p2"), (PEER["email"], "default")):
        db.run("INSERT INTO member_projects(project,email,pname) VALUES(?,?,?)", s.project(), email, pname)
    ctx = s.CUR_USER.set(USER)
    try:
        yield s
    finally:
        s.CUR_USER.reset(ctx)
        db.conn.close()


def register(s, wid="a", *, owner=EMAIL, adapters=("codex", "gemini"), host=None):
    if owner:
        s.db.run("INSERT OR IGNORE INTO worker_tokens(token_hash,worker_id,owner_email) VALUES(?,?,?)",
                 "fixture-" + wid, wid, owner)
    body = s.RegisterIn(name=wid, id=wid, host=host or wid, adapters=list(adapters),
                        features=["slots", "gemini_personal_v1"], usage={"gemini": OK})
    return asyncio.run(s.register(body, None))


def submit(s, user=USER, project="p2", **kw):
    return s.op_submit(s.TaskIn(prompt="fixture", project=project, **kw), user)


def lease(s, wid="a"):
    return s.try_lease(s.db.one("SELECT * FROM workers WHERE id=?", wid))


def hold_reserve(s, cap=3):
    """A real full reserve: the default project's floor covers every shared slot in the pool."""
    s.db.run("UPDATE projects SET concurrency_limit=? WHERE name='p2'", cap)
    s.db.run("UPDATE projects SET reserved_slots=? WHERE name='default'", sum(s.pool_total().values()))
    assert s.reserve_full("p2", cap)


def views(s, user):
    ctx = s.CUR_USER.set(user)
    try:
        return {w["id"]: w for w in s.op_workers()["workers"]}
    finally:
        s.CUR_USER.reset(ctx)


def full_views(s, user):
    """worker_view before the member projection (what an owner-admin page gets)."""
    ctx = s.CUR_USER.set(user)
    try:
        return {w["id"]: s.worker_view(w) for w in s.db.all("SELECT * FROM workers")}
    finally:
        s.CUR_USER.reset(ctx)


@pytest.mark.parametrize("caller", [USER, ADMIN])
def test_public_gemini_follows_the_same_project_reserve_as_codex(runtime, caller):
    s = runtime
    register(s)
    hold_reserve(s)
    task = s.get_task(submit(s, caller)["id"])
    worker = s.require_worker("a")
    assert set(s.order_adapters(task, worker)) == {"codex", "gemini"}
    assert not s.order_adapters(s.reserve_mark(task), worker)


def test_reserve_pinned_and_private_unchanged(runtime):
    s = runtime
    register(s)
    hold_reserve(s)
    pinned = submit(s, ADMIN, adapter="codex", pin_worker="a")   # a chosen worker keeps its old behaviour
    got = lease(s)
    assert got["id"] == pinned["id"] and got["adapter"] == "codex"
    t = s.reserve_mark(dict(s.get_task(pinned["id"])))
    assert not t["_reserve_shared"]
    # Default project is never held by its own reserve.
    plain = submit(s, ADMIN, project="default")
    got = lease(s)
    assert got["id"] == plain["id"] and got["adapter"] == "codex"


def test_shared_gemini_takes_default_project_member_order(runtime):
    s = runtime
    register(s)                               # EMAIL's machine
    s.op_set_slots("a", "codex", 1)
    hold_reserve(s)
    peer = s.op_submit(s.TaskIn(prompt="fixture", project="default", prefer="gemini"), PEER)
    other = submit(s, ADMIN, prefer="gemini")
    got = lease(s)
    assert got["id"] == peer["id"] and got["adapter"] == "gemini"
    assert lease(s)["id"] == other["id"]


def complete(s, tid, wid):
    t = s.get_task(tid)
    return s._complete(tid, s.CompleteIn(worker_id=wid, status="succeeded", attempt=t["attempt"],
                                         leased_at=t["leased_at"]))


def gem_usage(view):
    return next((u for u in view["usage"] if u["adapter"] == "gemini"), None)


def test_subscription_usage_is_shared_and_history_is_unchanged(runtime):
    s = runtime
    register(s, "a1", host="h", adapters=["gemini"])
    register(s, "a2", host="h", adapters=["gemini"])
    s.db.run("INSERT INTO gemini_personal_used VALUES(?, 'a1', 4, 80)", s.member_instance(EMAIL))
    s.add_used("h", "gemini", tasks=40, tokens=900)
    job = submit(s, PEER, project="default", adapter="gemini", pin_worker="a1")
    assert lease(s, "a1")["id"] == job["id"]
    complete(s, job["id"], "a1")
    asyncio.run(s.set_machine_owner("h", s.MachineOwnerIn(owner_email=ADMIN["email"])))
    for w in full_views(s, ADMIN).values():
        assert gem_usage(w)["used"] == {"tasks": 41, "tokens": 900}
    assert s.db.all("SELECT used_tasks,used_tokens FROM gemini_personal_used") == [
        {"used_tasks": 4, "used_tokens": 80}]


def test_assigned_machine_keeps_subscription(runtime):
    s = runtime
    register(s, "m", owner=ADMIN["email"])
    asyncio.run(s.set_machine_owner("m", s.MachineOwnerIn(owner_email=EMAIL)))
    w = s.require_worker("m")
    assert w["owner_email"] == EMAIL and s.gemini_enabled(w)
    for who in (USER, ADMIN, PEER):
        v = views(s, who)["m"]
        assert v["gemini_available"] and "gemini" in v["adapters"]
        assert v["gemini_setup"] == (who == USER)
    job = submit(s, PEER, project="default", prefer="gemini")
    got = lease(s, "m")
    assert got["id"] == job["id"] and got["adapter"] == "gemini"
    with pytest.raises(HTTPException) as e:
        s.admin_auth(USER)
    assert e.value.status_code == 403


def test_entry_status_self_enrolled_and_mirror(runtime, monkeypatch):
    s = runtime
    register(s, "z")                                  # enrolled and owned by the same member instance
    v = views(s, USER)["z"]
    assert v["gemini_setup"] is True and v.get("gemini_status") is None
    # No project grant: real reason, nothing granted.
    s.db.run("DELETE FROM member_projects WHERE email=?", EMAIL)
    w = s.require_worker("z")
    assert s.gemini_caller(USER) is None
    assert s.gemini_entry_status(w, USER)["code"] == "no_grant"
    s.db.run("INSERT INTO member_projects(project,email,pname) VALUES(?,?,'default')", s.project(), EMAIL)
    # Mirror / other site: the member row belongs to the main site, so nothing carries over.
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "mirror-site")
    w = s.require_worker("z")
    assert not s.gemini_owned(w)
    assert s.gemini_entry_status(w, USER)["code"] == "member_changed"
    monkeypatch.delenv("AGENT_RUNTIME_PROJECT")
    assert s.gemini_owned(s.require_worker("z"))
    assert s.gemini_entry_status(s.require_worker("z"), ADMIN)["code"] == "unverified"
