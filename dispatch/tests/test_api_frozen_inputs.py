"""API-SEL: a plain API / MCP submission (new order or continuation) freezes exactly the input files it named.

The bug: only workbench submissions froze their choice. An API continuation that named 7 ready files of a draft
that also held 5 files still uploading stayed queued for ever (the 5 had no download link), while later orders
were leased. Now:

1. Every submission naming files freezes them (wb-sel:<task>): unchosen rows, ready or uploading, are never
   delivered, never wait for, refuse a late receipt, may be removed by their uploader, and are reaped.
2. An order submitted before the snapshot existed is judged only on its first `queued` event (number of files
   sent, submission time; for a converted ticket: the ticket's): the rows ready before it and not deleted before
   it, all from one uploader, exactly that many. Otherwise (missing, extra, late, mixed) it is held - never
   leased short, never with an unproven file. Stragglers never block it; its rows and meta are never changed or
   deleted; an order without files runs as before.
3. A chosen file that expired, was deleted, has a broken row or cannot be signed holds the order back: it never
   starts with fewer files and is never treated as unchosen.
4. Retries, idempotent replays, output_refs and the inbox->run conversion keep the same choice.

Synthetic data only: local TestClient, temporary SQLite, loopback fake S3 (the output_refs `site` fixture).
"""
import hashlib
import json
from datetime import datetime, timedelta

import httpx
import pytest

from test_output_refs import site  # noqa: F401
from test_backlog15_acceptance import pool  # noqa: F401  (site's dependency chain)

FIRST, SECOND = "first:sim", "second:sim"


def begin(s, post, name, data, draft=None):
    body = dict(name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest())
    if draft:
        body["draft_id"] = draft
    r = post("/v1/attachments", **body)
    assert r.status_code == 201, r.text
    a = r.json()
    assert httpx.put(a["upload"]["url"], content=data).is_success
    return a


def ready(s, post, name, data, draft=None):
    a = begin(s, post, name, data, draft)
    r = post(f"/v1/attachments/{a['id']}/complete")
    assert r.is_success, r.text
    return a


def draft_7_plus_5(s, post):
    """7 ready files and 5 still uploading, all in one draft."""
    first = ready(s, post, "r0.txt", b"ready-0")
    tid = first["task_id"]
    chosen = [first] + [ready(s, post, f"r{i}.txt", f"ready-{i}".encode(), tid) for i in range(1, 7)]
    pending = [begin(s, post, f"u{i}.txt", f"pending-{i}".encode(), tid) for i in range(5)]
    return tid, chosen, pending


def poll(post, wid):
    r = post("/w/lease?wait=0", worker_id=wid)
    assert r.is_success, r.text
    return r.json()["task"]


def ids(task):
    return sorted(a["id"] for a in task["attachments"])


def status(s, aid):
    return s.db.one("SELECT status FROM attachments WHERE id=?", aid)["status"]


def rows(s, tid):
    return [dict(r) for r in s.db.all("SELECT * FROM attachments WHERE task_id=? ORDER BY id", tid)]


def meta(s):
    return [dict(r) for r in s.db.all("SELECT key,value FROM meta WHERE key LIKE 'wb-%' ORDER BY key")]


def make_legacy(s, tid):
    """What an order queued by the previous build looks like: no selection snapshot, no left-out marks."""
    s.db.run("DELETE FROM meta WHERE key=?", "wb-sel:" + tid)
    s.db.run("DELETE FROM meta WHERE key LIKE 'wb-left:%' AND value=?", tid)
    assert s.db.one("SELECT 1 FROM meta WHERE key=?", "wb-sel:" + tid) is None


def drain(post):
    """Lease the fixture's leftovers so each test starts with idle hosts."""
    for wid in (FIRST, SECOND):
        while (t := poll(post, wid)):
            post(f"/w/tasks/{t['id']}/complete", worker_id=wid, status="succeeded", result={})


# ---- 1. new API continuation: frozen choice, the reported 7 + 5 case ----

def test_api_continuation_7_ready_5_uploading_is_leased_with_exactly_7(site):
    s, fake, post, ref, a, upload = site
    tid, chosen, pending = draft_7_plus_5(s, post)
    r = post("/v1/tasks", prompt="go on", continue_from=ref["task_id"], attachments=[x["id"] for x in chosen])
    assert r.status_code == 201, r.text
    assert r.json()["id"] == tid
    assert sorted(json.loads(s.db.one("SELECT value FROM meta WHERE key=?", "wb-sel:" + tid)["value"])) == \
        sorted(x["id"] for x in chosen)
    # A later order on the same pool must not overtake it any more.
    later = post("/v1/tasks", prompt="later", adapter="codex").json()["id"]
    got = poll(post, FIRST)
    assert got["id"] == tid and ids(got) == sorted(x["id"] for x in chosen)
    assert poll(post, SECOND)["id"] == later
    # The 5 can no longer be completed or get part links, never show up in the task, and are reaped.
    for p in pending:
        r = post(f"/v1/attachments/{p['id']}/complete")
        assert r.status_code == 409 and "ALREADY_SUBMITTED" in r.text
        assert status(s, p["id"]) == "uploading" and s.left_out(p["id"])
    view = s.task_attachments(tid)
    assert sorted(v["id"] for v in view if v["role"] == "input") == sorted(x["id"] for x in chosen)
    s.reap_attachments()
    assert all(status(s, p["id"]) == "deleted" for p in pending)
    assert all(status(s, x["id"]) == "ready" for x in chosen)


def test_api_new_order_leaves_unnamed_ready_out(site):
    """An unnamed file that finished uploading before the send is not handed to the executor either."""
    s, fake, post, ref, a, upload = site
    drain(post)
    keep = ready(s, post, "keep.txt", b"keep")
    extra = ready(s, post, "extra.txt", b"not chosen", keep["task_id"])
    late = begin(s, post, "late.txt", b"still uploading", keep["task_id"])
    r = post("/v1/tasks", prompt="use keep", adapter="codex", attachments=[keep["id"]])
    assert r.status_code == 201, r.text
    got = poll(post, FIRST)
    assert got["id"] == keep["task_id"] and ids(got) == [keep["id"]]
    assert s.left_out(extra["id"]) and s.left_out(late["id"])
    # Its uploader may still take it back; no other row is touched.
    from fastapi.testclient import TestClient
    c = TestClient(s.app)
    assert c.delete(f"/v1/attachments/{extra['id']}", headers={"Authorization": "Bearer testkey"}).is_success
    assert status(s, extra["id"]) == "deleted" and status(s, keep["id"]) == "ready"


# ---- 2. orders queued by the previous build (no snapshot): only the submission event is evidence ----

def submitted_at(s, tid):
    """ts of the order's first `queued` event (its submission); payload carries the number of files sent."""
    return s.db.one("SELECT ts FROM events WHERE task_id=? AND kind='queued' ORDER BY id LIMIT 1", tid)["ts"]


def shift(ts, seconds):
    """A fixed, strictly ordered time relative to `ts` (never equal by accident)."""
    t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ") + timedelta(seconds=seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def old_7_plus_5(s, post, ref, continuation=True):
    """An order queued by the previous build: 7 named ready files, 5 stragglers, no snapshot, no marks.
    Every row's time is pinned relative to the submission event (ready 10 s before it)."""
    tid, chosen, pending = draft_7_plus_5(s, post)
    how = dict(continue_from=ref["task_id"]) if continuation else dict(adapter="codex")
    r = post("/v1/tasks", prompt="go on", attachments=[x["id"] for x in chosen], **how)
    assert r.status_code == 201, r.text
    make_legacy(s, tid)
    t0 = submitted_at(s, tid)
    first = json.loads(s.db.one("SELECT payload FROM events WHERE task_id=? AND kind='queued' ORDER BY id LIMIT 1",
                                tid)["payload"])
    assert first["attachments"] == 7
    for x in chosen:
        s.db.run("UPDATE attachments SET ready_at=? WHERE id=?", shift(t0, -10), x["id"])
    return tid, chosen, pending, t0


def held(s, post, tid):
    assert poll(post, FIRST) is None and poll(post, SECOND) is None
    assert s.get_task(tid)["status"] == "queued"
    assert s.chosen_inputs(tid) is None or s.chosen_inputs(tid) != set()
    assert s.needs_inputs({"id": tid})


def test_old_queued_7_plus_5_is_leased_without_touching_its_rows(site):
    s, fake, post, ref, a, upload = site
    tid, chosen, pending, t0 = old_7_plus_5(s, post, ref)
    before_rows, before_meta = rows(s, tid), meta(s)
    objects = dict(fake.objects)
    # A late receipt for one of the 5 (submission took only ready files, nothing may be added afterwards).
    r = post(f"/v1/attachments/{pending[0]['id']}/complete")
    assert r.status_code == 409 and "ALREADY_SUBMITTED" in r.text
    # An old order's rows are never "left out": its uploader cannot remove them, the reaper never deletes them.
    assert not any(s.left_out(x["id"]) for x in chosen + pending)
    assert s.needs_inputs({"id": tid}) and s.chosen_inputs(tid) == {x["id"] for x in chosen}
    s.reap_attachments()
    # Detail read = lease read.
    assert sorted(v["id"] for v in s.task_attachments(tid, role="input")) == sorted(x["id"] for x in chosen)
    later = post("/v1/tasks", prompt="later", adapter="codex").json()["id"]
    got = poll(post, FIRST)
    assert got["id"] == tid and ids(got) == sorted(x["id"] for x in chosen)
    assert poll(post, SECOND)["id"] == later
    assert rows(s, tid) == before_rows and meta(s) == before_meta
    assert all(k in fake.objects for k in objects)


def test_old_order_late_straggler_receipt_is_not_delivered(site):
    """The previous build accepted a straggler's receipt after the send: it is not one of the 7 (ready after the
    submission event), the 7 are still proven and leased."""
    s, fake, post, ref, a, upload = site
    tid, chosen, pending, t0 = old_7_plus_5(s, post, ref)
    s.db.run("UPDATE attachments SET status='ready', ready_at=?, upload_id=NULL WHERE id=?", shift(t0, 5),
             pending[0]["id"])
    got = poll(post, FIRST)
    assert got["id"] == tid and ids(got) == sorted(x["id"] for x in chosen)


def test_old_order_chosen_file_ready_after_submission_is_held(site):
    """One of the 7 shows a ready_at after the submission: only 6 are proven, the order is held (never 6)."""
    s, fake, post, ref, a, upload = site
    tid, chosen, pending, t0 = old_7_plus_5(s, post, ref)
    s.db.run("UPDATE attachments SET ready_at=? WHERE id=?", shift(t0, 5), chosen[3]["id"])
    held(s, post, tid)
    assert s.task_attachments(tid, role="input") == []      # detail read agrees: nothing proven


def test_old_order_extra_ready_row_is_held(site):
    """Same draft, one more file ready before the submission: 8 candidates for 7 sent - held, never 8."""
    s, fake, post, ref, a, upload = site
    tid, chosen, pending, t0 = old_7_plus_5(s, post, ref)
    s.db.run("UPDATE attachments SET status='ready', ready_at=?, upload_id=NULL WHERE id=?", shift(t0, -3),
             pending[1]["id"])
    held(s, post, tid)
    assert s.task_attachments(tid, role="input") == []


def test_old_order_extra_named_less_than_ready_is_held(site):
    """Only 1 of 2 ready files was named (no snapshot can say which): held, neither file is delivered."""
    s, fake, post, ref, a, upload = site
    drain(post)
    one = ready(s, post, "one.txt", b"one")
    ready(s, post, "two.txt", b"two", one["task_id"])
    assert post("/v1/tasks", prompt="old", adapter="codex", attachments=[one["id"]]).status_code == 201
    make_legacy(s, one["task_id"])
    held(s, post, one["task_id"])


@pytest.mark.parametrize("how", ["one-row-gone", "one-row-deleted", "all-rows-gone", "all-rows-deleted"])
def test_old_order_missing_files_are_held(site, how):
    """Partly or wholly missing (row removed, or deleted after the submission): never 6, never 0."""
    s, fake, post, ref, a, upload = site
    tid, chosen, pending, t0 = old_7_plus_5(s, post, ref)
    victims = chosen[:1] if how.startswith("one") else chosen
    for x in victims:
        if how.endswith("gone"):
            s.db.run("DELETE FROM attachments WHERE id=?", x["id"])
        else:
            s.db.run("UPDATE attachments SET status='deleted', deleted_at=? WHERE id=?", shift(t0, 60), x["id"])
    if how == "all-rows-gone":
        for x in pending:
            s.db.run("DELETE FROM attachments WHERE id=?", x["id"])
        assert not s.db.one("SELECT 1 FROM attachments WHERE task_id=?", tid)
    held(s, post, tid)


def test_old_order_mixed_uploader_is_held(site):
    s, fake, post, ref, a, upload = site
    tid, chosen, pending, t0 = old_7_plus_5(s, post, ref)
    s.db.run("UPDATE attachments SET created_by=? WHERE id=?", "web:" + "b" * 64, chosen[0]["id"])
    held(s, post, tid)


def test_old_order_without_files_runs_normally(site):
    s, fake, post, ref, a, upload = site
    drain(post)
    tid = post("/v1/tasks", prompt="plain", adapter="codex").json()["id"]
    make_legacy(s, tid)
    assert s.chosen_inputs(tid) == set() and not s.needs_inputs({"id": tid})
    got = poll(post, FIRST)
    assert got["id"] == tid and got["attachments"] == []


def test_old_order_requeued_keeps_its_evidence(site):
    """A requeue (machine offline) adds events and moves queued_at; the first `queued` event still decides.
    (A plain order: a continuation would wait for its own session's machine.)"""
    s, fake, post, ref, a, upload = site
    drain(post)
    tid, chosen, pending, t0 = old_7_plus_5(s, post, ref, continuation=False)
    assert ids(poll(post, FIRST)) == sorted(x["id"] for x in chosen)
    assert post("/w/offline", worker_id=FIRST).is_success
    assert s.get_task(tid)["status"] == "queued" and submitted_at(s, tid) == t0
    again = poll(post, SECOND)
    assert again["id"] == tid and ids(again) == sorted(x["id"] for x in chosen)


def ticket_with_files(s, post, extra=False):
    """An inbox ticket from the previous build carrying 2 named files (and maybe an unnamed ready one)."""
    one = ready(s, post, "one.txt", b"one")
    two = ready(s, post, "two.txt", b"two", one["task_id"])
    if extra:
        ready(s, post, "three.txt", b"three", one["task_id"])
    r = post("/v1/tasks", prompt="for S1", kind="inbox", target="S1", attachments=[one["id"], two["id"]])
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    make_legacy(s, tid)
    return tid, [one, two]


def test_old_ticket_converted_to_run_is_checked_on_the_ticket(site):
    """Ticket -> run task: the choice is proven on the ticket (its own submission event) and frozen for the new
    task (CONV-ATTACH conv-in). The rows and objects stay the ticket's, so check_object passes unchanged and
    the run task is leased with exactly the ticket's files."""
    s, fake, post, ref, a, upload = site
    drain(post)
    tid, files = ticket_with_files(s, post)
    before = rows(s, tid)
    r = post(f"/v1/tasks/{tid}/redirect", to_run=True)
    assert r.status_code == 200, r.text
    new = r.json()["id"]
    assert s.chosen_inputs(new) == {f["id"] for f in files} and rows(s, tid) == before and rows(s, new) == []
    views = s.task_attachments(new, s.LEASE_URL_TTL, "input")
    assert not any(v.get("storage_error") for v in views)
    got = poll(post, FIRST)
    assert got["id"] == new and ids(got) == sorted(f["id"] for f in files)


def test_old_ticket_with_unproven_files_is_not_converted(site):
    s, fake, post, ref, a, upload = site
    drain(post)
    tid, files = ticket_with_files(s, post, extra=True)
    assert s.chosen_inputs(tid) is None
    before = rows(s, tid)
    r = post(f"/v1/tasks/{tid}/redirect", to_run=True)
    assert r.status_code == 409 and r.json()["error_code"] == "ATTACHMENT_UNPROVEN", r.text
    assert s.get_task(tid)["status"] == "queued" and rows(s, tid) == before
    assert not s.db.one("SELECT 1 FROM tasks WHERE kind='run' AND status='queued'")


# ---- 3. a chosen file that is not available holds the order back ----

def spoil_expired(s, fake, a):
    s.db.run("UPDATE attachments SET expires_at=? WHERE id=?", s.now(-60), a["id"])


def spoil_deleted(s, fake, a):
    s.db.run("UPDATE attachments SET status='deleted', deleted_at=? WHERE id=?", s.now(1), a["id"])


def spoil_row(s, fake, a):
    s.db.run("UPDATE attachments SET key='elsewhere/' || key WHERE id=?", a["id"])


def spoil_gone(s, fake, a):
    s.db.run("DELETE FROM attachments WHERE id=?", a["id"])


@pytest.mark.parametrize("straggler", [False, True], ids=["alone", "with-straggler"])
@pytest.mark.parametrize("legacy", [False, True], ids=["snapshot", "old-order"])
@pytest.mark.parametrize("spoil", [spoil_expired, spoil_deleted, spoil_row, spoil_gone],
                         ids=["expired", "deleted", "broken-row", "row-missing"])
def test_chosen_file_unavailable_never_starts_short(site, spoil, legacy, straggler):
    s, fake, post, ref, a, upload = site
    drain(post)
    one = ready(s, post, "one.txt", b"one")
    two = ready(s, post, "two.txt", b"two", one["task_id"])
    if straggler:
        begin(s, post, "pending.txt", b"pending", one["task_id"])
    tid = post("/v1/tasks", prompt="both", adapter="codex", attachments=[one["id"], two["id"]]).json()["id"]
    if legacy:
        make_legacy(s, tid)
    spoil(s, fake, two)
    before = rows(s, tid)
    assert s.needs_inputs({"id": tid})
    assert poll(post, FIRST) is None and poll(post, SECOND) is None
    assert s.get_task(tid)["status"] == "queued" and rows(s, tid) == before
    assert not s.left_out(one["id"])


def test_unsigned_chosen_file_never_starts_short(site, monkeypatch):
    s, fake, post, ref, a, upload = site
    drain(post)
    one = ready(s, post, "one.txt", b"one")
    tid = post("/v1/tasks", prompt="one", adapter="codex", attachments=[one["id"]]).json()["id"]
    real = s.attach_view

    def unsigned(row, url_ttl=None):
        if url_ttl and row["id"] == one["id"]:
            raise s.HTTPException(502, {"error_code": "STORAGE_UNAVAILABLE"})
        return real(row, url_ttl)

    monkeypatch.setattr(s, "attach_view", unsigned)
    assert poll(post, FIRST) is None and s.get_task(tid)["status"] == "queued"
    monkeypatch.setattr(s, "attach_view", real)
    assert ids(poll(post, FIRST)) == [one["id"]]


# ---- 4. retries, replays, output_refs, conversion ----

def test_retry_and_idempotent_replay_keep_the_choice(site):
    s, fake, post, ref, a, upload = site
    drain(post)
    tid, chosen, pending = draft_7_plus_5(s, post)
    body = dict(prompt="go on", adapter="codex", attachments=[x["id"] for x in chosen], idempotency_key="api-sel-1")
    assert post("/v1/tasks", **body).status_code == 201
    frozen = s.db.one("SELECT value FROM meta WHERE key=?", "wb-sel:" + tid)["value"]
    again = post("/v1/tasks", **body)
    assert again.status_code == 200 and again.json()["id"] == tid
    assert s.db.one("SELECT value FROM meta WHERE key=?", "wb-sel:" + tid)["value"] == frozen
    # Replay with a different choice is the same order (idempotent) and does not widen it.
    widened = post("/v1/tasks", **(body | {"attachments": [x["id"] for x in chosen[:2]]}))
    assert widened.json()["id"] == tid
    assert s.db.one("SELECT value FROM meta WHERE key=?", "wb-sel:" + tid)["value"] == frozen
    got = poll(post, FIRST)
    assert got["id"] == tid and ids(got) == sorted(x["id"] for x in chosen)
    # The machine goes away: the order is requeued and leased again with the same 7.
    assert post("/w/offline", worker_id=FIRST).is_success
    assert s.get_task(tid)["status"] == "queued"
    again = poll(post, SECOND)
    assert again["id"] == tid and ids(again) == sorted(x["id"] for x in chosen)


def test_output_refs_with_attachments_and_a_straggler(site):
    s, fake, post, ref, a, upload = site
    drain(post)
    manual = ready(s, post, "manual.txt", b"manual")
    straggler = begin(s, post, "straggler.txt", b"late", manual["task_id"])
    r = post("/v1/tasks", prompt="fix", adapter="codex", output_refs=[ref], attachments=[manual["id"]])
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    got = poll(post, SECOND)
    assert got["id"] == tid
    names = sorted(x["name"] for x in got["attachments"])
    assert names == ["manual.txt", "review.txt"] and straggler["id"] not in str(got["attachments"])
    assert s.left_out(straggler["id"])


def test_workbench_draft_cannot_be_taken_by_the_api(site):
    """Cross-owner: a member's private workbench draft is never submitted (or frozen) by another caller."""
    s, fake, post, ref, a, upload = site
    row = ready(s, post, "mine.txt", b"mine")
    s.db.run("UPDATE attachments SET created_by=? WHERE id=?", "web:" + "a" * 64, row["id"])
    r = post("/v1/tasks", prompt="steal", adapter="codex", attachments=[row["id"]])
    assert r.status_code == 403 and "PRIVATE_ATTACHMENT" in r.text
    assert s.db.one("SELECT 1 FROM meta WHERE key=?", "wb-sel:" + row["task_id"]) is None
