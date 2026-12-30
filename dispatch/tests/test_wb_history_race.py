"""WB-HIST-RACE: a history-signing request that was valid when it started must not hand out URLs (or write its
"missing" warning) when, while the storage signer was busy, the turn was cancelled, leased again on the same
machine, taken over by another machine, expired, the member's project or grant was revoked, the membership was
rebuilt, or the manifest / an attachment stopped being the same one.

A synthetic signer blocks inside presign; the test changes state from the main thread (which also proves no write
lock is held across the signing I/O) and then lets the signer go. Real REST handlers and leases; synthetic members,
machines and storage in an isolated database and temp dirs; no real bucket, account or credential.
"""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_backlog15_acceptance import A, ALICE, B, pool as synthetic_pool  # noqa: F401
from test_wb_frozen_choice import chain, history, proof, store  # noqa: F401
from test_wb_history import rig  # noqa: F401
from test_wb_turns import pool  # noqa: F401

BOGUS = "a_ffffffffffffffff"   # never in the manifest: always reported missing, so a warning would be written


@pytest.fixture
def signer(store, monkeypatch):
    """Blocks the first presign until released. Everything else delegates to the synthetic storage."""
    from server import app as s
    inner = s.storage()
    gate = {"entered": threading.Event(), "go": threading.Event(), "armed": False}

    class Blocking:
        def __getattr__(self, name):
            return getattr(inner, name)

        def presign(self, *args, **kw):
            if gate["armed"] and args[0] == "GET":
                gate["armed"] = False      # block only the first history signature after arming
                gate["entered"].set()
                assert gate["go"].wait(10), "signer never released"
            return inner.presign(*args, **kw)

    monkeypatch.setattr(s, "storage", lambda: Blocking())
    store.gate = gate
    return store


def warning(tid):
    from server import app as s
    return s.db.one("SELECT warning FROM wb_turns WHERE tid=?", tid)["warning"]


def releasing(rig, tid, ids, owner, change):
    """Start the history request, change state while the signer is blocked, release it, return the response."""
    rig.gate["armed"] = True
    with ThreadPoolExecutor(1) as ex:
        fut = ex.submit(history, rig, tid, ids, **owner)
        assert rig.gate["entered"].wait(10), "signing never started"
        done = threading.Event()
        # A plain write from another thread must not wait for the signing request (no lock across the I/O).
        t = threading.Thread(target=lambda: (change(), done.set()))
        t.start()
        t.join(5)
        assert done.is_set(), "state change blocked behind the signing request"
        rig.gate["go"].set()
        r = fut.result(15)
    assert r.status_code == 200, r.text
    return r.json()


def relet(s, tid, wid):
    """A new lease of the same turn (what the lease path does): new attempt/leased_at and a fresh manifest."""
    from server import workbench
    s.db.run("UPDATE tasks SET worker_id=?, attempt=attempt+1, leased_at=?, lease_expires_at=?, status='leased' "
             "WHERE id=?", wid, s.now(1), s.now(600), tid)
    worker = s.db.one("SELECT * FROM workers WHERE id=?", wid)
    workbench.history_files(s, s.get_task(tid), worker)


def test_unchanged_lease_still_signs_and_warns(signer):
    rig = signer
    nxt, got, ids = chain(rig)
    out = releasing(rig, nxt["id"], ids + [BOGUS], proof(got), lambda: None)
    assert [f["id"] for f in out["files"]] == ids and out["missing"] == [BOGUS]
    assert out["files"][0]["url"]
    assert warning(nxt["id"])   # same lease: its own incomplete history is still reported


CHANGES = {
    "cancelled": lambda s, tid, rig: s.db.run("UPDATE tasks SET status='cancelled' WHERE id=?", tid),
    "same_machine_relet": lambda s, tid, rig: relet(s, tid, A),
    "other_machine": lambda s, tid, rig: (rig.machine(B), relet(s, tid, B)),
    "expired": lambda s, tid, rig: s.db.run("UPDATE tasks SET lease_expires_at=? WHERE id=?", s.now(-1), tid),
    "project_revoked": lambda s, tid, rig: s.db.run("DELETE FROM member_projects WHERE email=?", ALICE),
    "project_archived": lambda s, tid, rig: s.db.run(
        "UPDATE projects SET archived_at=? WHERE name=(SELECT project FROM tasks WHERE id=?)", s.now(), tid),
    "membership_rebuilt": lambda s, tid, rig: s.db.run(
        "UPDATE members SET created_at=? WHERE email=?", s.now(5), ALICE),
    "manifest_cleared": lambda s, tid, rig: s.db.run("DELETE FROM wb_history WHERE tid=?", tid),
    "manifest_rewritten": lambda s, tid, rig: s.db.run(
        "UPDATE meta SET value='other-lease' WHERE key=?", "wb-history-lease:" + tid),
}


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_lease_lost_while_signing_gets_nothing_and_writes_no_warning(signer, change):
    from server import app as s
    rig = signer
    nxt, got, ids = chain(rig)
    tid = nxt["id"]
    before = warning(tid)
    out = releasing(rig, tid, ids + [BOGUS], proof(got), lambda: CHANGES[change](s, tid, rig))
    assert out == {"files": [], "missing": ids + [BOGUS]}
    if change in ("same_machine_relet", "other_machine"):
        # The new lease wrote its own manifest and warning; the old attempt's warning never lands on it.
        assert warning(tid) is None
    elif change not in ("manifest_cleared",):
        assert warning(tid) == before


def test_dispatcher_grant_revoked_while_signing(signer, monkeypatch):
    from server import app as s
    from server import continuation
    rig = signer
    nxt, got, ids = chain(rig)
    out = releasing(rig, nxt["id"], ids, proof(got),
                    lambda: monkeypatch.setattr(continuation, "authorized", lambda *_: False))
    assert out == {"files": [], "missing": ids}
    assert s.db.one("SELECT 1 FROM tasks WHERE id=?", nxt["id"])


ATTACHMENT_CHANGES = {
    "deleted": "UPDATE attachments SET status='deleted', deleted_at='2000-01-01T00:00:00Z' WHERE id=?",
    "expired": "UPDATE attachments SET expires_at='2000-01-01T00:00:00Z' WHERE id=?",
    "replaced": "UPDATE attachments SET sha256='" + "0" * 64 + "', size=size+1 WHERE id=?",
    "rekeyed": "UPDATE attachments SET key=key || '.other' WHERE id=?",
    "left_out": "INSERT INTO meta(key,value) SELECT 'wb-left:' || ?, '1'",
}


@pytest.mark.parametrize("change", sorted(ATTACHMENT_CHANGES))
def test_attachment_no_longer_the_same_gets_nothing(signer, change):
    """The lease still holds but a manifest file changed: no URL for any file; this lease's own warning is set."""
    from server import app as s
    rig = signer
    nxt, got, ids = chain(rig)
    out = releasing(rig, nxt["id"], ids, proof(got), lambda: s.db.run(ATTACHMENT_CHANGES[change], ids[0]))
    assert out == {"files": [], "missing": ids}
    assert warning(nxt["id"])
