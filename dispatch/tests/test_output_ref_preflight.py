"""Concurrent polls against the synthetic attachment site. No real worker or remote storage."""
import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from test_output_refs import site  # noqa: F401


def submit(post, ref):
    result = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref])
    assert result.status_code == 201
    return result.json()["id"]


def poll(post, worker="second:sim"):
    result = post("/w/lease?wait=0", worker_id=worker)
    assert result.status_code == 200
    task = result.json()["task"]
    return task and task["id"]


def test_four_polls_one_read(site, monkeypatch):
    s, _, post, ref, *_ = site
    tid = submit(post, ref)
    start = threading.Barrier(4)
    reads = []
    verify = s.refs.verify

    def slow(store, rows):
        reads.append(rows[0]["task_id"])
        time.sleep(0.9)
        verify(store, rows)

    def concurrent(_):
        start.wait(timeout=5)
        return poll(post)

    monkeypatch.setattr(s.refs, "verify", slow)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(concurrent, range(4)))
    assert results.count(tid) == 1 and results.count(None) == 3
    assert len(reads) == 1
    s.unlease(tid, "second:sim")
    assert poll(post) == tid
    assert len(reads) == 2


class SlowFirst:
    """Hold just the first simulated storage read while other requests make progress."""

    def __init__(self, s, monkeypatch, failure=None):
        self.started = threading.Event()
        self.resume = threading.Event()
        self.calls = []
        self.failure = failure
        self.verify = s.refs.verify
        monkeypatch.setattr(s.refs, "verify", self)

    def __call__(self, store, rows):
        self.calls.append(rows[0]["task_id"])
        if len(self.calls) == 1:
            self.started.set()
            assert self.resume.wait(timeout=10)
            if self.failure:
                raise self.failure
        self.verify(store, rows)


def test_busy_task_does_not_block_another(site, monkeypatch):
    s, _, post, ref, *_ = site
    first, second = submit(post, ref), submit(post, ref)
    gate = SlowFirst(s, monkeypatch)
    with ThreadPoolExecutor(2) as pool:
        owner = pool.submit(poll, post)
        try:
            assert gate.started.wait(timeout=5)
            other = pool.submit(poll, post, "first:sim")
            assert other.result(timeout=5) == second
            assert gate.calls == [first, second]
        finally:
            gate.resume.set()
        assert owner.result(timeout=5) == first
    assert not s.db.ref_checks.active


@pytest.mark.parametrize("change", ["lease_returned", "attempt", "inputs", "expired", "revoked", "claimed", "cancelled"])
def test_change_during_read(site, monkeypatch, change):
    s, _, post, ref, *_ = site
    tid = submit(post, ref)
    gate = SlowFirst(s, monkeypatch, s.refs.storage_error() if change == "lease_returned" else None)
    with ThreadPoolExecutor(1) as pool:
        owner = pool.submit(poll, post)
        try:
            assert gate.started.wait(timeout=5)
            if change == "lease_returned":
                s.db.event(tid, "lease_returned", {})
            elif change == "attempt":
                s.db.run("UPDATE tasks SET attempt=attempt+1 WHERE id=?", tid)
            elif change == "revoked":
                s.db.run("DELETE FROM meta WHERE key=?", "admin-run:" + ref["task_id"])
            elif change == "claimed":
                s.db.run("UPDATE tasks SET status='leased', worker_id='first:sim' WHERE id=?", tid)
            elif change == "cancelled":
                s.db.run("UPDATE tasks SET status='cancelled' WHERE id=?", tid)
            else:
                expiry = s.now(-1 if change == "expired" else 600)
                s.db.run("UPDATE attachments SET expires_at=? WHERE task_id=?", expiry, tid)
        finally:
            gate.resume.set()
        assert owner.result(timeout=5) is None
    assert not s.db.ref_checks.active
    task = s.get_task(tid)
    if change == "expired":
        assert task["error_code"] == "OUTPUT_REF_EXPIRED"
    elif change == "revoked":
        assert task["error_code"] == "OUTPUT_REF_UNAVAILABLE"
    elif change == "claimed":
        assert task["status"] == "leased" and task["worker_id"] == "first:sim"
    elif change == "cancelled":
        assert task["status"] == "cancelled" and not task["error_code"]
    else:
        assert task["status"] == "queued" and not task["error_code"]
        assert poll(post) == tid and gate.calls == [tid, tid]


def test_old_failure_cannot_release_new_owner(site, monkeypatch):
    s, _, post, ref, *_ = site
    tid = submit(post, ref)
    old = SlowFirst(s, monkeypatch, s.refs.storage_error())
    with ThreadPoolExecutor(3) as pool:
        first = pool.submit(poll, post)
        assert old.started.wait(timeout=5)
        s.db.event(tid, "requeued", {})
        monkeypatch.setattr(s.refs, "verify", old.verify)
        new = SlowFirst(s, monkeypatch)
        second = pool.submit(poll, post)
        try:
            assert new.started.wait(timeout=5)
            old.resume.set()
            assert first.result(timeout=5) is None
            assert s.get_task(tid)["status"] == "queued"
            assert pool.submit(poll, post).result(timeout=5) is None
            assert len(new.calls) == 1
        finally:
            old.resume.set()
            new.resume.set()
        assert second.result(timeout=5) == tid
    assert not s.db.ref_checks.active


@pytest.mark.parametrize("exit_mode", ["cancel", "disconnect", "exception"])
def test_preflight_release_and_retry(site, monkeypatch, exit_mode):
    s, _, post, ref, *_ = site
    tid = submit(post, ref)
    failure = RuntimeError("synthetic fault") if exit_mode == "exception" else None
    gate = SlowFirst(s, monkeypatch, failure)
    worker = s.LeaseIn(worker_id="second:sim")

    async def disconnected():
        return exit_mode == "disconnect" and gate.resume.is_set()

    async def scenario():
        request = SimpleNamespace(is_disconnected=disconnected)
        owner = asyncio.create_task(s.lease(worker, request, wait=0))
        try:
            assert await asyncio.to_thread(gate.started.wait, 5)
            assert await s.lease(worker, request, wait=0) == {"task": None}
            if exit_mode == "cancel":
                owner.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await owner
                # Cancelling the request cannot stop its thread or start a second read.
                assert await s.lease(worker, request, wait=0) == {"task": None}
        finally:
            gate.resume.set()
        if exit_mode == "disconnect":
            assert await owner == {"task": None}
        if exit_mode == "exception":
            with pytest.raises(s.HTTPException) as err:
                await owner
            assert err.value.detail == s.refs.storage_error().detail

    asyncio.run(scenario())
    assert not s.db.ref_checks.active
    assert s.get_task(tid)["status"] == "queued"
    assert poll(post) == tid and gate.calls == [tid, tid]


def test_transaction_rejects_return_between_check_and_claim(site, monkeypatch):
    s, _, post, ref, *_ = site
    tid = submit(post, ref)
    original = s.refs.lease_inputs
    admissions = []

    def returned(*args):
        inputs = original(*args)
        if inputs:
            admissions.append(tid)
            if len(admissions) == 1:
                s.db.event(tid, "lease_returned", {})
        return inputs

    monkeypatch.setattr(s.refs, "lease_inputs", returned)
    assert poll(post) is None
    assert s.get_task(tid)["status"] == "queued"
    assert not s.db.ref_checks.active
    assert poll(post) == tid
    assert len(admissions) == 2


def test_failed_owner_single_receipt_and_new_submission(site, monkeypatch):
    s, _, post, ref, *_ = site
    tid = submit(post, ref)
    gate = SlowFirst(s, monkeypatch, s.refs.storage_error())
    with ThreadPoolExecutor(2) as pool:
        owner = pool.submit(poll, post)
        try:
            assert gate.started.wait(timeout=5)
            assert pool.submit(poll, post).result(timeout=5) is None
        finally:
            gate.resume.set()
        assert owner.result(timeout=5) is None
    assert gate.calls == [tid] and not s.db.ref_checks.active
    task = s.get_task(tid)
    assert task["error_code"] == "OUTPUT_REF_STORAGE" and not task["leased_at"]
    assert len(s.db.all("SELECT 1 FROM receipts WHERE task_id=? AND type='finished'", tid)) == 1
    retry = submit(post, ref)
    assert poll(post) == retry and gate.calls == [tid, retry]
