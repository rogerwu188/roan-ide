"""Synthetic REST regressions for unbound heads, scope and per-poll capacity."""
import json

import pytest

from test_backlog15_acceptance import A, B, ALICE, ALT, BOB, CODE, OLD, PROJECT, REPO, THREAD
from test_backlog15_acceptance import pool as bare_pool  # noqa: F401


@pytest.fixture
def pool(bare_pool):  # noqa: F811
    """An order may only name a repository associated with its project."""
    from server import app as s
    s.project_repositories.grant(s.db, PROJECT, REPO["repo"], REPO["repo"])
    return bare_pool


@pytest.mark.parametrize("outcome", ["cancel", "failure", "local", "pin", "explicit"])
def test_prequeued_chain(pool, outcome):
    p = pool
    p.register(A)
    p.register(B)
    opts = {"pin": {"pin_worker": A}, "explicit": {"adapter": CODE}}.get(outcome, {})
    root = p.submit(prompt="初始目标", **REPO, **opts)
    child = p.submit(continue_from=root, priority=1, when_busy="wait")
    follower = p.submit(continue_from=child, priority=0, when_busy="wait")
    p.queued(child, "session_busy")
    p.queued(follower, "session_busy")
    if outcome in ("failure", "local"):
        p.take(A, root)
        assert not p.poll(B)
        p.request(f"/w/tasks/{root}/events", worker_id=A, events=[dict(kind="started", payload={})])
        p.queued(child, "session_busy")
        assert not p.poll(B)
        p.request(f"/w/tasks/{root}/complete", worker_id=p.active.pop(root), status="failed",
                  error_code="AGENT_FAILED", result=dict(base_commit="a"*40,
                  commit_sha=("b" if outcome == "local" else "a")*40))
    else:
        p.request(f"/v1/tasks/{root}/cancel")
    # Workspace recovery is optional for repository turns. Neither a pin on a previous
    # order nor a local-only commit is a checkout or a native session on the next worker.
    view = p.queued(child, "awaiting_lease")
    assert view["handoff_reason"] == "unbound" and "进度不完整" in view["queue_reason_text"]
    got = p.transfer(B, child)
    assert "进度有缺口" in got["prompt"] and "初始目标" in got["prompt"]
    assert got["base_ref"] == REPO["base_ref"] and "b" * 40 not in json.dumps(got)
    assert not p.poll(A)
    p.finish(child, "new")
    assert p.take(B, follower)["id"] == follower


@pytest.mark.parametrize("rule", ["prefer", "paid", "project", "avoid"])
def test_one_poll_one_offer(pool, monkeypatch, rule):
    from server import app as s
    p = pool
    p.register(A)
    p.register(B, ALT if rule == "prefer" else CODE)
    if rule == "project":
        for wid in (A, B):
            p.request(f"/v1/projects/{PROJECT}/sessions", name=wid[0], display_name="Synthetic",
                      worker_id=wid, adapter=CODE, role="review")
    if rule in ("paid", "project"):
        monkeypatch.setattr(s, "paid_account", lambda host, adapter: host == "alpha")
    first, second = [p.submit(prefer=ALT if rule == "prefer" else None) for _ in range(2)]
    if rule == "avoid":
        s.db.run("UPDATE tasks SET avoid_workers=?", json.dumps([A]))
    monkeypatch.setattr(s, "polling", {B: 1})
    p.take(A, second)
    p.take(B, first, ALT if rule == "prefer" else CODE)


def test_custom_bound_and_project_shared(pool):
    p = pool
    p.register(A)
    parent = p.parent(session_key=THREAD)
    child = p.submit(continue_from=parent)
    p.register(B)
    p.advance(901)
    assert not p.poll(B)
    assert p.take(A, child)["native_session_id"] == OLD
    p.finish(child, OLD)
    p.request(f"/v1/projects/{PROJECT}/sessions", name="desk", display_name="Synthetic",
              worker_id=A, adapter=CODE, role="review")
    p.parent(session="desk")
    shared = p.submit(actor=BOB, session="desk", **REPO)
    assert p.take(A, shared)["native_session_id"] == OLD


@pytest.mark.parametrize("missing", [True, False])
def test_old_mixed_custom_key(pool, missing):
    from server import app as s
    p = pool
    p.register(A)
    parent = p.parent(session_key=THREAD)
    child = p.submit(continue_from=parent)
    s.db.run("UPDATE tasks SET client_key_id=? WHERE id=?", p.identities[BOB][0], parent)
    if missing:
        s.db.run("DELETE FROM sessions WHERE session_key=?", THREAD)
    p.queued(child, "session_scope")
    assert not p.poll(A)
    r = p.client.post("/v1/tasks", headers=p.identities[ALICE][1],
                      json=dict(session_key=THREAD, project=PROJECT, prompt="next", **REPO))
    assert r.status_code == 404 and r.json()["error_code"] == "NOT_FOUND" and OLD not in r.text


def test_lost_previous_binding_keeps_conversation_without_native_state(pool):
    from server import app as s
    p = pool
    p.register(A)
    p.register(B)
    root = p.submit(**REPO)
    child = p.submit(continue_from=root)
    p.take(A, root)
    p.request(f"/w/tasks/{root}/complete", worker_id=p.active.pop(root), status="failed",
              native_session_id=OLD, error_code="AGENT_FAILED",
              result=dict(base_commit="a"*40, commit_sha="a"*40))
    key = s.get_task(root)["session_key"]
    assert s.db.run("DELETE FROM sessions WHERE session_key=?", key).rowcount == 1
    later = p.submit(continue_from=root)
    assert p.queued(child, "awaiting_lease")["handoff_reason"] == "unbound"
    p.queued(later, "session_busy")
    got = p.transfer(B, child)
    assert got["session_key"] == key and got["base_ref"] == REPO["base_ref"]
    assert not p.poll(A)


def test_mapping_without_history_cannot_supply_native(pool):
    from server import app as s
    p = pool
    p.register(A)
    s.db.run("INSERT INTO sessions(session_key,worker_id,adapter,native_session_id,updated_at) VALUES(?,?,?,?,?)",
             THREAD, A, CODE, OLD, s.now())
    r = p.client.post("/v1/tasks", headers=p.identities[ALICE][1],
                      json=dict(session_key=THREAD, project=PROJECT, prompt="next"))
    assert r.status_code == 409 and r.json()["error_code"] == "SESSION_SCOPE"
    assert not s.db.one("SELECT 1 FROM tasks") and OLD not in r.text and p.poll(A) is None


@pytest.mark.parametrize("linked", [False, True])
def test_legacy_unknown_actor_only_keeps_slot(pool, linked):
    from server import app as s
    p = pool
    p.register(A)
    parent = p.parent(session_key=THREAD)
    child = p.submit(continue_from=parent)
    if not linked:
        # A pre-upgrade session-only order can keep slot affinity, without inheriting any history.
        s.db.run("UPDATE tasks SET continued_from=NULL WHERE id=?", child)
    s.db.run("UPDATE tasks SET client_key_id=NULL,submitter_email=NULL WHERE session_key=?", THREAD)
    p.register(B)
    assert p.poll(B) is None
    if linked:
        # An explicit continuation requires a verifiable common submitter.
        p.queued(child, "session_scope")
        assert p.poll(A) is None
        return
    got = p.take(A, child)
    assert not got["native_session_id"] and not got["session_key"] and OLD not in json.dumps(got)
    assert got["work_subdir"].endswith("/" + child)


def test_mixed_auto_never_resumes_on_origin(pool, monkeypatch):
    from server import app as s
    p = pool
    p.register(A)
    parent = p.parent()
    child = p.submit(continue_from=parent)
    foreign = p.submit(actor=BOB, **REPO)
    s.db.run("UPDATE tasks SET session_key=?,status='cancelled',finished_at=? WHERE id=?",
             s.get_task(parent)["session_key"], s.now(), foreign)
    monkeypatch.setattr(s, "polling", {A: 1})   # the origin has a request open: the turn is not offered elsewhere
    p.queued(child, "session_scope")
    assert p.poll(A) is None
    monkeypatch.setattr(s, "polling", {})        # no request open there: offered to other machines, never to the origin
    assert p.queue_view(child)["queue_reason"] == "awaiting_lease"
    assert p.poll(A) is None
    p.register(B)
    got = p.poll(B)
    assert got["id"] == child and not got["native_session_id"] and OLD not in json.dumps(got)


def test_manual_chain_without_a_session_uses_only_the_declared_base(pool):
    p = pool
    p.register(A)
    p.register(B)
    parent = p.submit(session_key=THREAD, pin_worker=A, **REPO)
    child = p.submit(continue_from=parent)
    p.request(f"/v1/tasks/{parent}/cancel")
    assert p.queued(child, "awaiting_lease")["handoff_reason"] == "unbound"
    got = p.transfer(B, child)
    assert got["session_key"] == THREAD and got["base_ref"] == REPO["base_ref"]
    assert p.poll(A) is None
