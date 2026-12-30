"""CONV-ATTACH: an inbox ticket converted into a run task carries exactly the ticket's chosen files, where they are.

Rows and storage objects stay the ticket's (task_id and key never change; check_object is not relaxed). The run
task gets meta conv-in:<run> = the ticket's frozen (API-SEL / WB-ATTACH) or provably chosen set. A missing,
deleted, extra, expired, out-of-scope or unprovable file refuses the conversion and leaves the ticket as it was;
after conversion the same problems hold the lease (never started short) with a read-only reason in the detail.
Older conversions (rows renamed to the run task) are never rewritten: they are held with a clear reason.

Synthetic data only: temporary SQLite, loopback fake S3, the main site and a mirror going through the relay.
"""
import hashlib
import json

import httpx
import pytest
from test_output_refs import site  # noqa: F401
from test_backlog15_acceptance import pool  # noqa: F401

BOTH = pytest.mark.parametrize("site", ["main", "mirror"], indirect=True)
WID = "second:sim"


def add_file(post, data, draft_id=None, complete=True):
    body = dict(name="f.txt", size=len(data), sha256=hashlib.sha256(data).hexdigest())
    if draft_id:
        body["draft_id"] = draft_id
    r = post("/v1/attachments", **body)
    assert r.status_code == 201, r.text
    f = r.json()
    assert httpx.put(f["upload"]["url"], content=data).is_success
    if complete:
        assert post("/v1/attachments/" + f["id"] + "/complete").is_success
    return f


def draft(post, ready, uploading=()):
    files = []
    for d in ready:
        files.append(add_file(post, d, files[0]["task_id"] if files else None))
    rest = [add_file(post, d, files[0]["task_id"], complete=False) for d in uploading]
    return files, rest


def ticket(post, named):
    r = post("/v1/tasks", kind="inbox", target="C21", prompt="please run", attachments=[f["id"] for f in named])
    assert r.status_code == 201, r.text
    return r.json()


def to_run(post, tid):
    return post(f"/v1/tasks/{tid}/redirect", to_run=True, adapter="codex")


def lease(post):
    r = post("/w/lease?wait=0", worker_id=WID)
    assert r.is_success, r.text
    return r.json().get("task")


def rows(s, tid):
    return [dict(r) for r in s.db.all("SELECT * FROM attachments WHERE task_id=? ORDER BY id", tid)]



def hold(s, tid):
    return s.input_hold(s.get_task(tid))


def consistent(s, tid):
    """Detail, queue/list views and the lease agree on a task's input files; returns how many."""
    detail = [x["id"] for x in s.task_attachments(tid, role="input") if x["status"] == "ready"]
    listed = {t["id"]: t["n_attach"] for t in s.op_list_tasks(limit=500)["tasks"]}[tid]
    queued = s.db.one(f"SELECT {s.HAS_ATTACH_SQL} n FROM tasks WHERE id=?", tid)["n"]
    chosen = s.chosen_inputs(tid)
    assert listed == len(detail) and bool(queued) == bool(detail), (listed, queued, detail)
    assert chosen is None or chosen >= set(detail)
    if chosen is not None and s.input_hold(s.get_task(tid)) is None:
        assert chosen == set(detail)
    return len(detail)


def refused(s, post, tk, code, status=409):
    before = (dict(s.get_task(tk["id"])), rows(s, tk["id"]))
    runs = s.db.one("SELECT COUNT(*) n FROM tasks WHERE kind='run'")["n"]
    r = to_run(post, tk["id"])
    assert r.status_code == status and r.json()["error_code"] == code, r.text
    if code == "STORAGE_SCOPE":
        assert r.json()["error_msg"].endswith("不在原任务的存储范围内，无法转交，原任务已保留。")
    # the ticket stays exactly as it was: still queued for its session, same rows, no run task, no link
    assert (dict(s.get_task(tk["id"])), rows(s, tk["id"])) == before
    assert s.get_task(tk["id"])["status"] == "queued"
    assert s.db.one("SELECT COUNT(*) n FROM tasks WHERE kind='run'")["n"] == runs
    assert not s.db.one("SELECT 1 FROM meta WHERE key LIKE 'conv-in:%' AND value LIKE ?", f'%{tk["id"]}%')


def drain(post):
    while (t := lease(post)):
        post(f"/w/tasks/{t['id']}/complete", worker_id=WID, status="succeeded", result={})


def got_bytes(task, tmp_path):
    from worker.attachments import download_inputs
    return sorted((tmp_path / g["path"]).read_bytes() for g in download_inputs(task["attachments"], tmp_path))


# ---- converts and is really leased, same bytes, ownership unchanged ----

@BOTH
def test_converted_run_is_leased_with_the_same_bytes(site, tmp_path):
    s, fake, post, ref, a, upload = site
    (f,), _ = draft(post, [b"abc"])
    tk = ticket(post, [f])
    before = rows(s, tk["id"])
    r = to_run(post, tk["id"])
    assert r.status_code == 200, r.text
    run = r.json()
    assert run["converted_from"] == tk["id"] and run["kind"] == "run"
    assert s.carried_inputs(run["id"]) == {"from": tk["id"], "ids": [f["id"]]}
    assert rows(s, tk["id"]) == before and rows(s, run["id"]) == []      # nothing renamed
    assert fake.objects[before[0]["key"]][0] == b"abc"
    assert [x["id"] for x in s.task_attachments(run["id"], role="input")] == [f["id"]]
    assert [x["id"] for x in s.task_attachments(tk["id"], role="input")] == [f["id"]]   # 原单追溯
    assert s.chosen_inputs(run["id"]) == {f["id"]} and hold(s, run["id"]) is None
    assert consistent(s, run["id"]) == 1
    assert s.reap_attachments() == 0 and rows(s, tk["id"]) == before    # not reaped with the closed ticket
    drain_first = lease(post)
    assert drain_first and drain_first["id"] == run["id"], drain_first
    assert got_bytes(drain_first, tmp_path) == [b"abc"]
    assert rows(s, tk["id"]) == before


@BOTH
def test_only_the_named_files_go_along_7_plus_5(site, tmp_path):
    s, fake, post, ref, a, upload = site
    data = [f"ready-{i}".encode() for i in range(7)]
    files, pending = draft(post, data, [f"pending-{i}".encode() for i in range(5)])
    tk = ticket(post, files)
    run = to_run(post, tk["id"]).json()
    assert sorted(s.carried_inputs(run["id"])["ids"]) == sorted(f["id"] for f in files)
    assert consistent(s, run["id"]) == 7
    task = lease(post)
    assert task["id"] == run["id"] and sorted(x["id"] for x in task["attachments"]) == sorted(f["id"] for f in files)
    assert got_bytes(task, tmp_path) == sorted(data)


@BOTH
def test_only_the_chosen_part_of_a_draft_goes_along(site, tmp_path):
    s, fake, post, ref, a, upload = site
    (keep, other), _ = draft(post, [b"keep", b"other"])
    tk = ticket(post, [keep])
    # a ready row of the ticket the submission did not name is not carried (frozen choice), and does not refuse
    run = to_run(post, tk["id"]).json()
    assert s.carried_inputs(run["id"])["ids"] == [keep["id"]]
    assert consistent(s, run["id"]) == 1
    task = lease(post)
    assert [x["id"] for x in task["attachments"]] == [keep["id"]] and got_bytes(task, tmp_path) == [b"keep"]


# ---- the reported case and its family: refused, ticket unchanged ----

@BOTH
@pytest.mark.parametrize("how", ["row_removed", "deleted", "expired", "uploading", "out_of_scope"])
def test_unusable_chosen_file_refuses_the_conversion(site, how):
    s, fake, post, ref, a, upload = site
    (f,), _ = draft(post, [b"abc"])
    tk = ticket(post, [f])
    code, status = {"row_removed": ("ATTACHMENT_MISSING", 409), "deleted": ("ATTACHMENT_MISSING", 409),
                    "expired": ("ATTACHMENT_EXPIRED", 409), "uploading": ("ATTACHMENT_NOT_READY", 409),
                    "out_of_scope": ("STORAGE_SCOPE", 403)}[how]
    if how == "row_removed":     # the main reviewer's case: the only chosen row is gone from the database
        s.db.run("DELETE FROM attachments WHERE id=?", f["id"])
    elif how == "deleted":
        s.db.run("UPDATE attachments SET status='deleted', deleted_at=? WHERE id=?", s.now(), f["id"])
    elif how == "expired":
        s.db.run("UPDATE attachments SET expires_at=? WHERE id=?", s.now(-60), f["id"])
    elif how == "uploading":
        s.db.run("UPDATE attachments SET status='uploading' WHERE id=?", f["id"])
    else:
        s.db.run("UPDATE attachments SET key=? WHERE id=?", "elsewhere/" + f["id"], f["id"])
    refused(s, post, tk, code, status)
    assert lease(post) is None   # nothing was started with 0 files


@BOTH
def test_one_of_several_missing_refuses(site):
    s, fake, post, ref, a, upload = site
    files, _ = draft(post, [b"a", b"b", b"c"])
    tk = ticket(post, files)
    s.db.run("DELETE FROM attachments WHERE id=?", files[1]["id"])
    refused(s, post, tk, "ATTACHMENT_MISSING")


@BOTH
def test_frozen_list_and_recorded_count_must_agree(site):
    s, fake, post, ref, a, upload = site
    files, _ = draft(post, [b"a", b"b"])
    tk = ticket(post, files)
    s.db.run("UPDATE meta SET value=? WHERE key=?", json.dumps([files[0]["id"]]), "wb-sel:" + tk["id"])
    refused(s, post, tk, "ATTACHMENT_UNPROVEN")


def make_legacy(s, tid):
    s.db.run("DELETE FROM meta WHERE key=?", "wb-sel:" + tid)
    s.db.run("DELETE FROM meta WHERE key LIKE 'wb-left:%' AND value=?", tid)


@BOTH
def test_old_ticket_7_plus_5_is_proven_and_carried(site, tmp_path):
    s, fake, post, ref, a, upload = site
    data = [f"ready-{i}".encode() for i in range(7)]
    files, pending = draft(post, data, [f"pending-{i}".encode() for i in range(5)])
    tk = ticket(post, files)
    make_legacy(s, tk["id"])
    before = rows(s, tk["id"])
    run = to_run(post, tk["id"]).json()
    assert sorted(s.carried_inputs(run["id"])["ids"]) == sorted(f["id"] for f in files)
    assert rows(s, tk["id"]) == before
    task = lease(post)
    assert task["id"] == run["id"] and got_bytes(task, tmp_path) == sorted(data)


@BOTH
@pytest.mark.parametrize("how", ["extra_ready", "one_removed", "one_deleted"])
def test_old_ticket_unproven_is_refused(site, how):
    s, fake, post, ref, a, upload = site
    files, _ = draft(post, [b"a", b"b"])
    if how == "extra_ready":
        add_file(post, b"extra", files[0]["task_id"])   # ready before submission but not named
    tk = ticket(post, files)
    make_legacy(s, tk["id"])
    if how == "one_removed":
        s.db.run("DELETE FROM attachments WHERE id=?", files[0]["id"])
    elif how == "one_deleted":
        s.db.run("UPDATE attachments SET status='deleted', deleted_at=? WHERE id=?", s.now(), files[0]["id"])
    refused(s, post, tk, "ATTACHMENT_UNPROVEN" if how != "one_deleted" else "ATTACHMENT_MISSING")


# ---- after conversion: held, never started short, reason in the detail, files never deleted ----

@BOTH
@pytest.mark.parametrize("how", ["row_removed", "deleted", "expired", "link_project", "link_submitter", "link_msg"])
def test_after_conversion_problems_hold_the_lease(site, how):
    s, fake, post, ref, a, upload = site
    (f,), _ = draft(post, [b"abc"])
    tk = ticket(post, [f])
    run = to_run(post, tk["id"]).json()
    code = {"row_removed": "ATTACHMENT_MISSING", "deleted": "ATTACHMENT_MISSING", "expired": "ATTACHMENT_EXPIRED"
            }.get(how, "CONVERTED_INPUTS_UNPROVEN")
    if how == "row_removed":
        s.db.run("DELETE FROM attachments WHERE id=?", f["id"])
    elif how == "deleted":
        s.db.run("UPDATE attachments SET status='deleted', deleted_at=? WHERE id=?", s.now(), f["id"])
    elif how == "expired":
        s.db.run("UPDATE attachments SET expires_at=? WHERE id=?", s.now(-60), f["id"])
    else:
        field, value = {"link_project": ("project", "other"), "link_submitter": ("submitter", "mallory"),
                        "link_msg": ("error_msg", f"made a run task: t_{1:016x}")}[how]
        s.db.run(f"UPDATE tasks SET {field}=? WHERE id=?", value, tk["id"])
    snapshot = rows(s, tk["id"])
    assert lease(post) is None
    assert consistent(s, run["id"]) == 0 or how == "expired"
    t = s.get_task(run["id"])
    assert t["status"] == "queued" and hold(s, run["id"])["error_code"] == code
    assert rows(s, tk["id"]) == snapshot          # nothing rewritten or removed by the lease
    if how.startswith("link"):
        assert s.chosen_inputs(run["id"]) is None and rows(s, tk["id"])[0]["status"] == "ready"


@BOTH
def test_detail_shows_carried_files_and_hold(site):
    s, fake, post, ref, a, upload = site
    (f,), _ = draft(post, [b"abc"])
    tk = ticket(post, [f])
    run = to_run(post, tk["id"]).json()
    from fastapi.testclient import TestClient
    c = TestClient(s.app)
    h = {"Authorization": "Bearer testkey"}
    d = c.get(f"/v1/tasks/{run['id']}", headers=h).json()
    assert [x["id"] for x in d["attachments"]] == [f["id"]] and d["attachments"][0].get("url")
    assert "input_hold" not in d
    s.db.run("UPDATE attachments SET expires_at=? WHERE id=?", s.now(-60), f["id"])
    assert c.get(f"/v1/tasks/{run['id']}", headers=h).json()["input_hold"]["error_code"] == "ATTACHMENT_EXPIRED"


# ---- retries and requeue ----

@BOTH
def test_retry_is_idempotent_and_requeue_keeps_the_files(site, tmp_path):
    s, fake, post, ref, a, upload = site
    (f,), _ = draft(post, [b"abc"])
    tk = ticket(post, [f])
    first = to_run(post, tk["id"]).json()
    again = to_run(post, tk["id"])
    assert again.status_code == 200 and again.json()["id"] == first["id"], again.text
    assert s.db.one("SELECT COUNT(*) n FROM tasks WHERE kind='run' AND prompt LIKE '%please run%'")["n"] == 1
    task = lease(post)
    assert task["id"] == first["id"]
    # the machine goes away: requeued, leased again on the other machine with the same file and bytes
    assert post("/w/offline", worker_id=WID).is_success
    assert s.get_task(first["id"])["status"] == "queued"
    other = post("/w/lease?wait=0", worker_id="first:sim").json()["task"]
    assert other["id"] == first["id"] and got_bytes(other, tmp_path) == [b"abc"]
    post(f"/v1/tasks/{first['id']}/cancel")
    assert to_run(post, tk["id"]).status_code == 409     # a ticket is converted once


# ---- older conversions: never rewritten, held with a clear reason ----

@BOTH
def test_old_conversion_is_held_read_only(site):
    s, fake, post, ref, a, upload = site
    (f,), _ = draft(post, [b"abc"])
    tk = ticket(post, [f])
    run = to_run(post, tk["id"]).json()
    # what the previous build left: no link, rows renamed to the run task, objects still under the ticket
    s.db.run("DELETE FROM meta WHERE key=?", s.CONV_IN + run["id"])
    s.db.run("UPDATE attachments SET task_id=? WHERE task_id=? AND role='input'", run["id"], tk["id"])
    make_legacy(s, tk["id"])
    snapshot = (rows(s, run["id"]), [dict(r) for r in s.db.all("SELECT * FROM meta ORDER BY key")])
    assert lease(post) is None
    reason = hold(s, run["id"])
    assert reason["error_code"] == "CONVERTED_LEGACY_SCOPE" and tk["id"] in reason["error_msg"]
    assert s.task_attachments(run["id"], 600)[0]["storage_error"] == "STORAGE_SCOPE"
    assert not hasattr(s, "repair_converted")
    assert (rows(s, run["id"]), [dict(r) for r in s.db.all("SELECT * FROM meta ORDER BY key")]) == snapshot


@BOTH
def test_no_files_no_inputs(site):
    s, fake, post, ref, a, upload = site
    drain(post)
    tk = post("/v1/tasks", kind="inbox", target="C21", prompt="plain").json()
    run = to_run(post, tk["id"]).json()
    assert s.carried_inputs(run["id"]) == {"from": tk["id"], "ids": []}
    task = lease(post)
    assert task["id"] == run["id"] and not task.get("attachments")
