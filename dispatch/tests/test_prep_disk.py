"""Synthetic worker HTTP calls only. No external repos, real processes or disk filling."""
import asyncio
import sqlite3
from contextlib import closing

import pytest

from test_continuation_poll_grace import (ORIGIN, OTHER, PROJECT, REPO, THIRD, WORKER, chain, continuation,
                                          lease, register, site, submit, succeed, task)  # noqa: F401

FULL = "PREP_DISK_FULL"


@pytest.fixture
def pool(site):
    s, c, key = site
    for host, num in (("origin", 3), ("other", 1), ("third", 0)):
        s.set_machine(host, {"num": num})
    return site


def order(pool, **kw):
    _, c, key = pool
    return submit(c, key, prompt="prepare code", repo=REPO, task_type="coding", max_attempts=1, **kw)


def fail(c, tid, wid=ORIGIN, code=FULL, msg="disk", **fields):
    return c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=wid, status="failed", error_code=code, error_msg=msg, **fields))


def events(c, tid, *rows):
    c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(
        worker_id=ORIGIN, events=[dict(kind=k, payload=p) for k, p in rows])).raise_for_status()


def history(s, tid, kind):
    return [r for r in s.receipts.history(s.db, tid) if r["type"] == kind]


@pytest.mark.parametrize("code,msg", [
    (FULL, "disk"), ("WORKER_ERROR", "[Errno 28] No space left on device"),
    ("REPO_CHECKOUT_FAILED", "fatal: EDQUOT"), ("REPO_FETCH_FAILED", "disk quota exceeded"),
    ("ENOSPC", ""), ("EDQUOT", ""), ("PREP_IO_ERROR", "工作副本磁盘空间或配额不足"),
    ("PREP_ENOSPC", ""), ("PREP_EDQUOT", ""), ("DISK_FULL", ""), ("WORKER_ERROR", "磁盘配额已用完"),
    ("BASE_REF_NOT_FOUND", "fatal: no space left on device"),
])
def test_legacy_retry_is_task_local_and_idempotent(pool, code, msg):
    s, c, key = pool
    peer = register(c, "origin", "peer", ["codex"])
    tid = order(pool)
    original = lease(c, ORIGIN)
    events(c, tid, ("prep", {"text": "checkout", "error": code}))
    assert fail(c, tid, code=code, msg=msg).json() == {"ok": True, "status": "queued"}
    assert fail(c, tid).status_code == 409
    row = task(c, key, tid)
    assert row["status"] == "queued" and row["attempt"] == original["attempt"]
    assert not any(row.get(k) for k in ("worker_id", "stage", "error_code", "finished_at", "machine_change_note"))
    assert not history(s, tid, "finished") and len(history(s, tid, "retry")) == 1
    assert not lease(c, ORIGIN) and not lease(c, peer)
    assert not s.lease_paused("origin")
    unrelated = order(pool)
    assert lease(c, ORIGIN)["id"] == unrelated
    got = lease(c, OTHER)
    assert got["id"] == tid and got["attempt"] == original["attempt"]
    assert fail(c, tid).status_code == 409
    assert s.get_task(tid)["worker_id"] == OTHER
    succeed(c, tid, OTHER, None, "done")
    row = task(c, key, tid)
    assert row["status"] == "succeeded"
    assert row["machine_change_note"] == f"{3:d}# 磁盘空间不足，已改由 {1:d}# 执行"
    assert history(s, tid, "retry")[0]["message"] == row["machine_change_note"]
    assert [r["status"] for r in history(s, tid, "finished")] == ["succeeded"]
    assert not s.db.one("SELECT 1 FROM events WHERE task_id=? AND kind='failed'", tid)
    assert s.get_task(unrelated)["status"] == "leased"


def test_exhausted_once_and_only_after_last_host(pool):
    s, c, key = pool
    tid = order(pool)
    for i, wid in enumerate((ORIGIN, OTHER, THIRD)):
        assert lease(c, wid)["id"] == tid
        fail(c, tid, wid).raise_for_status()
        if i < 2:
            assert s.get_task(tid)["status"] == "queued"
            assert not history(s, tid, "finished")
            assert not lease(c, ORIGIN) and not lease(c, wid)
    row = task(c, key, tid)
    assert row["status"] == "failed" and row["error_code"] == FULL
    assert row["error_msg"].endswith(f"{3:d}#、{1:d}#、{0:d}#")
    assert len(history(s, tid, "retry")) == 2
    assert fail(c, tid, THIRD).status_code == 409
    assert len(history(s, tid, "finished")) == 1
    assert not any(lease(c, wid) for wid in (ORIGIN, OTHER, THIRD))


@pytest.mark.parametrize("strict", [True, False, None])
def test_pin(pool, strict):
    s, c, key = pool
    tid = order(pool, pin_worker=ORIGIN, pin_strict=strict)
    assert lease(c, ORIGIN)["id"] == tid
    fail(c, tid, msg="original").raise_for_status()
    row = s.get_task(tid)
    if strict:
        assert row["pin_worker"] == ORIGIN and row["status"] == "failed" and row["error_msg"] == "original"
        assert not history(s, tid, "retry") and not lease(c, OTHER)
    else:
        assert not row["pin_worker"] and row["pin_original"] == ORIGIN
        assert not lease(c, ORIGIN) and lease(c, OTHER)["id"] == tid


@pytest.mark.parametrize("usage", [None, {"status": "no_records"}, {"status": "no_session"}])
def test_continuation_releases_polling_origin_without_losing_context(pool, usage):
    s, c, key = pool
    root, sha = chain(pool)
    tid = continuation(pool, root)
    assert lease(c, ORIGIN)["native_session_id"] == "native-origin-root"
    s.polling[ORIGIN] = 1
    fail(c, tid, session_usage=usage).raise_for_status()
    assert not lease(c, ORIGIN)
    got = lease(c, OTHER)
    assert got["id"] == tid and got["base_ref"] == sha and not got["native_session_id"]
    assert "summary root: done" in got["prompt"] and "follow-up requirement" in got["prompt"]
    assert task(c, key, tid)["handoff_reason"] == "prep_disk_full"
    assert s.get_task(root)["status"] == "succeeded"


@pytest.mark.parametrize("rows", [
    [("started", {})],
    [("prep_timing", {"launched": True})],
    [("stdout", {"text": "hello"}), ("prep_timing", {"launched": False})],
    [("started", {}), ("prep_timing", {"launched": True}), ("prep_timing", {"launched": False})],
])
def test_already_launched_or_ambiguous_legacy_run_never_moves(pool, rows):
    s, c, key = pool
    tid = order(pool)
    assert lease(c, ORIGIN)["id"] == tid
    events(c, tid, *rows)
    fail(c, tid, msg="original").raise_for_status()
    assert not lease(c, OTHER)
    row = task(c, key, tid)
    assert row["status"] == "failed" and row["error_msg"] == "original"
    assert not history(s, tid, "retry")


def test_preparation_can_follow_started(pool):
    s, c, key = pool
    tid = order(pool)
    assert lease(c, ORIGIN)["id"] == tid
    events(c, tid, ("started", {}), ("prep_timing", {"launched": False}))
    assert fail(c, tid).json()["status"] == "queued"
    assert lease(c, OTHER)["id"] == tid


@pytest.mark.parametrize("fields", [
    {"agent_done_ago_s": 0}, {"session_usage": {"status": "ok"}}, {"result": {"exit_code": 1}},
])
def test_already_run_evidence_in_completion_prevents_reassignment(pool, fields):
    s, c, key = pool
    tid = order(pool)
    assert lease(c, ORIGIN)["id"] == tid
    fail(c, tid, msg="original", **fields).raise_for_status()
    assert s.get_task(tid)["status"] == "failed" and not history(s, tid, "retry")


def test_standby_replays_completion_not_lease(pool, tmp_path, monkeypatch):
    s, c, key = pool
    tid = order(pool)
    request = dict(worker_id=ORIGIN, request_id="a" * 32, features=["completion_replay", "executor_view"])
    got = c.post("/w/lease?wait=0", headers=WORKER, json=request).json()["task"]
    proof = {k: got[k] for k in ("attempt", "leased_at", "completion_key")}
    assert fail(c, tid, **proof).json()["status"] == "queued"
    standby = str(tmp_path / "standby.db")
    with closing(sqlite3.connect(s.db.path)) as active, closing(sqlite3.connect(standby)) as replica:
        active.backup(replica)
    with monkeypatch.context() as patch:
        patch.setattr(s, "db", s.DB(standby))
        try:
            assert c.post("/w/lease?wait=0", headers=WORKER, json=request).json()["task"] is None
            assert not lease(c, ORIGIN)
            assert lease(c, OTHER)["id"] == tid
            assert fail(c, tid, **proof).json() == {"ok": True, "duplicate": True}
            assert len(history(s, tid, "retry")) == 1 and not history(s, tid, "finished")
            assert s.get_task(tid)["worker_id"] == OTHER
        finally:
            s.db.conn.close()


@pytest.mark.parametrize("primary", [False, True])
def test_prefer_live_peer_even_after_initial_window(pool, monkeypatch, primary):
    s, c, key = pool
    monkeypatch.setattr(s, "primary_site", lambda: primary)
    monkeypatch.setenv("AGENT_RUNTIME_SPREAD_WAIT_SECONDS", "0")
    s.note_machine("origin", {"disk_free_mb": 60})
    s.note_machine("other", {"disk_free_mb": 3000})
    tid = order(pool, prefer="codex")
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-60), tid)
    s.polling[OTHER] = 1
    assert not lease(c, ORIGIN)
    s.polling[ORIGIN] = 1
    assert lease(c, OTHER)["id"] == tid
    assert not s.lease_paused("origin")


@pytest.mark.parametrize("peer", ["also_short", "missing_poll", "offline", "wrong_adapter", "no_memory", "stale"])
def test_disk_is_only_a_preference(pool, peer):
    s, c, key = pool
    s.note_machine("origin", {"disk_free_mb": 60})
    s.note_machine("other", {"disk_free_mb": 60 if peer == "also_short" else 10000})
    if peer != "missing_poll":
        s.polling[OTHER] = 1
    if peer == "stale":
        s.db.run("UPDATE machine_info SET reported_at=? WHERE host='origin'", s.now(-181))
    if peer == "offline":
        s.db.run("UPDATE workers SET status='offline' WHERE id=?", OTHER)
    if peer == "wrong_adapter":
        s.db.run("UPDATE workers SET adapters='[]' WHERE id=?", OTHER)
    if peer == "no_memory":
        s.note_machine("other", {"disk_free_mb": 10000, "mem_avail_mb": 128, "mem_total_mb": 8192})
    tid = order(pool, adapter="codex")
    assert lease(c, ORIGIN)["id"] == tid


def test_same_checkout_estimate_from_existing_storage_report(pool):
    s, c, key = pool
    root, sha = chain(pool)
    s.storage_stats.record(s.db, "origin", dict(status="ok", shared=0, projects={
        PROJECT: dict(bytes=640 << 20, top=[dict(name=root, bytes=640 << 20, modified=0)])}), s.now())
    s.note_machine("origin", {"disk_free_mb": 639})
    s.note_machine("other", {"disk_free_mb": 640})
    tid = order(pool)
    assert s.prep_disk.estimate(s, s.get_task(tid)) == 640 << 20
    s.polling[OTHER] = 1
    assert not lease(c, ORIGIN)
    assert lease(c, OTHER)["id"] == tid


def test_no_other_eligible_host(pool):
    s, c, key = pool
    tid = order(pool)
    assert lease(c, ORIGIN)["id"] == tid
    register(c, "origin", "another", ["codex"])
    s.db.run("UPDATE workers SET maintenance_at=? WHERE id=?", s.now(), OTHER)
    s.db.run("UPDATE workers SET features='[]' WHERE id=?", THIRD)
    fail(c, tid).raise_for_status()
    assert s.get_task(tid)["status"] == "failed"
    assert s.get_task(tid)["error_msg"].endswith(f"{3:d}#")
    assert not history(s, tid, "retry")


def test_detail_localization(pool):
    s, c, key = pool
    tid = order(pool)
    lease(c, ORIGIN)
    fail(c, tid).raise_for_status()
    assert lease(c, OTHER)["id"] == tid
    localized = task(c, key | {"X-AR-Lang": "ko"}, tid)
    note = localized["machine_change_note_i18n"]
    assert note["args"] == [f"{3:d}#", f"{1:d}#"]
    for language in ("zh", "en", "ko", "es"):
        text = s.i18n.tr(language, note["key"], *note["args"])
        assert f"{3:d}#" in text and f"{1:d}#" in text
        assert (text == localized["machine_change_note"]) == (language == "zh")


def test_coordinated_poll_prioritizes_fit_even_over_cache_and_executor(pool, monkeypatch):
    s, c, key = pool
    s.note_machine("origin", {"disk_free_mb": 60})
    s.note_machine("other", {"disk_free_mb": 2048})
    monkeypatch.setattr(s, "affinity_hosts", lambda t: ["origin"])
    s.db.run("UPDATE workers SET adapters='[\"claude_code\"]' WHERE id=?", OTHER)
    tid = order(pool, prefer="codex")
    flags = dict(_checkout_poll=set(), _repair_poll=False, _gateway_poll=False,
                 _internal_poll=False, _exclude_adapters=set())

    async def select():
        s.polling.update({ORIGIN: 1, OTHER: 1})
        polls = [s.Poll(s.require_worker(wid) | flags) for wid in (ORIGIN, OTHER)]
        ticket, choice, _, _ = s.select_poll(polls, set(), {})
        assert ticket.wid == OTHER
        assert s.try_lease(ticket.worker | {"_choice": choice})["id"] == tid
    asyncio.run(select())


@pytest.mark.parametrize("has_peer", [False, True])
def test_prefer_space_on_portable_turn_but_keep_native_without_peer(pool, has_peer):
    s, c, key = pool
    root, sha = chain(pool)
    s.note_machine("origin", {"disk_free_mb": 60})
    s.note_machine("other", {"disk_free_mb": 4096})
    tid = continuation(pool, root)
    if has_peer:
        s.polling[OTHER] = 1
        assert not lease(c, ORIGIN)
        s.polling[ORIGIN] = 1
        got = lease(c, OTHER)
        assert got["id"] == tid and not got["native_session_id"] and got["base_ref"] == sha
        assert "summary root: done" in got["prompt"]
    else:
        got = lease(c, ORIGIN)
        assert got["id"] == tid and got["native_session_id"] == "native-origin-root"


def test_prefer_worker_does_not_reserve_returned_order(pool):
    s, c, key = pool
    tid = order(pool, prefer_worker=ORIGIN)
    assert lease(c, ORIGIN)["id"] == tid
    assert fail(c, tid).json()["status"] == "queued"
    assert lease(c, OTHER)["id"] == tid


def test_evidence_belongs_to_current_lease_only(pool):
    s, c, key = pool
    tid = order(pool)
    assert lease(c, ORIGIN)["id"] == tid
    events(c, tid, ("started", {}), ("prep_timing", {"launched": True}), ("stdout", {"text": "run"}))
    assert fail(c, tid, code="AGENT_SIGTERM").json()["status"] == "queued"
    assert lease(c, OTHER)["id"] == tid
    assert fail(c, tid, OTHER).json()["status"] == "queued"
    assert not lease(c, OTHER)
    assert lease(c, ORIGIN)["id"] == tid


@pytest.mark.parametrize("code,msg", [
    ("WORKER_ERROR", "subscription quota exceeded"), ("REPO_CHECKOUT_FAILED", "bad branch"),
    ("OUTPUT_DISK_FULL", "ENOSPC"), ("PUSH_FAILED", "disk quota exceeded"),
])
def test_other_errors_do_not_trigger_disk_reassignment(pool, code, msg):
    s, c, key = pool
    tid = order(pool)
    lease(c, ORIGIN)
    fail(c, tid, code=code, msg=msg).raise_for_status()
    assert s.get_task(tid)["status"] == "failed"
    assert not history(s, tid, "retry")
