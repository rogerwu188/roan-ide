"""WB-ATTACH: the files of a workbench submission are frozen at submit time.

Timeline from the field: file A is ready; file B is added and removed at once in the page, but B's upload request
was already on its way, so its late receipt leaves B "uploading" in the same draft. The member sends with only A
selected. Before: the lease took every input row of the task, B had no link, and the turn was skipped forever.

Real REST handlers and leases, synthetic members, workers and storage in an isolated database.
"""
import hashlib

import pytest

from test_backlog15_acceptance import A, ALICE, BOB, pool as synthetic_pool  # noqa: F401
from test_wb_history import rig  # noqa: F401
from test_wb_turns import pool, send, web  # noqa: F401
from page_source import chinese


@pytest.fixture(autouse=True)
def deletable(rig, monkeypatch):
    """The synthetic storage also deletes objects (recorded, never a real bucket)."""
    from server import app as s
    inner = s.storage()
    rig.deleted = []

    class Storage:
        presign = inner.presign
        head_size = inner.head_size

        def delete(self, key):
            rig.deleted.append(key)
            rig.objects.pop("https://storage.invalid/" + key, None)

        def abort_multipart(self, key, upload_id):
            rig.deleted.append(key)

    monkeypatch.setattr(s, "storage", lambda: Storage())


def begin(rig, name, data, draft, actor=ALICE):
    """Only the first step of an upload (the late receipt): the row exists, nothing was completed."""
    return rig.p.request("/v1/attachments", headers=web(actor), name=name, size=len(data),
                         sha256=hashlib.sha256(data).hexdigest(), draft_id=draft)


def call(rig, method, path, actor=ALICE, **body):
    return rig.p.client.request(method, path, headers=web(actor), json=body or None)


def test_late_unselected_file_never_blocks_the_lease(rig):
    from server import app as s
    p = rig.p
    rig.machine(A)
    a = rig.draft("a.txt", b"chosen file")
    b = begin(rig, "b.txt", b"removed in the page", a["task_id"])
    task = send(p, "use a", attachments=[a["id"]])
    assert task["id"] == a["task_id"]
    # Frozen at submit: B is recorded as left out; the task shows and leases only the chosen file.
    assert s.left_out(b["id"]) and not s.left_out(a["id"])
    assert [f["id"] for f in p.request("/v1/tasks/" + task["id"], "GET")["attachments"]] == [a["id"]]
    got = p.take(A, task["id"])
    assert [f["id"] for f in got["attachments"]] == [a["id"]] and got["attachments"][0]["url"]
    # The late upload receipt for B is refused, never added to the submitted turn.
    r = call(rig, "POST", f"/v1/attachments/{b['id']}/complete")
    assert r.status_code == 409 and "ALREADY_SUBMITTED" in r.text
    # Another member can neither finish nor remove it; the owner's page can.
    assert call(rig, "DELETE", f"/v1/attachments/{b['id']}", actor=BOB).status_code == 403
    assert call(rig, "DELETE", f"/v1/attachments/{b['id']}").status_code == 200
    assert s.db.one("SELECT status FROM attachments WHERE id=?", b["id"])["status"] == "deleted"
    assert s.db.one("SELECT status FROM attachments WHERE id=?", a["id"])["status"] == "ready"


def test_reaper_cleans_the_left_out_file_at_once(rig):
    from server import app as s
    p = rig.p
    rig.machine(A)
    a = rig.draft("a.txt", b"chosen")
    b = begin(rig, "b.txt", b"left out", a["task_id"])
    other = rig.draft("bob.txt", b"bob's own draft", actor=BOB)    # someone else's draft, not submitted
    send(p, "use a", attachments=[a["id"]])
    s.reap_attachments()
    status = {r["id"]: r["status"] for r in s.db.all("SELECT id,status FROM attachments")}
    assert status[b["id"]] == "deleted"
    assert status[a["id"]] == "ready" and status[other["id"]] == "ready"


def test_create_racing_submit_is_refused(rig):
    from server import app as s
    from fastapi import HTTPException
    p = rig.p
    a = rig.draft("a.txt", b"chosen")
    task = send(p, "use a", attachments=[a["id"]])
    owner = s.db.one("SELECT created_by FROM attachments WHERE id=?", a["id"])["created_by"]
    # The draft check passed just before the submission committed; the insert itself must still refuse.
    body = s.AttachIn(name="late.txt", size=4, sha256="0" * 64)
    try:
        s.new_attachment(task["id"], "input", body, owner)
    except HTTPException as e:
        assert e.status_code == 409 and e.detail["error_code"] == "ALREADY_SUBMITTED"
    else:
        raise AssertionError("late file joined a submitted task")
    assert [r["id"] for r in s.db.all("SELECT id FROM attachments WHERE task_id=?", task["id"])] == [a["id"]]


def test_older_straggler_on_a_submitted_turn_is_ignored(rig):
    """A turn submitted before this fix may still carry an uploading row: it was never selected (submission
    only accepts ready files and refuses later uploads), so the lease goes ahead with the chosen files."""
    from server import app as s
    p = rig.p
    rig.machine(A)
    a = rig.draft("a.txt", b"chosen file")
    task = send(p, "use a", attachments=[a["id"]])
    row = dict(s.db.one("SELECT * FROM attachments WHERE id=?", a["id"]))
    s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,mime,sha256,key,status,created_by,created_at,
                expires_at) VALUES(?,?,?,?,?,?,?,?,'uploading',?,?,?)""", "a_" + "f" * 16, task["id"], "input",
             "b.txt", 3, "text/plain", "1" * 64, row["key"] + "-b", row["created_by"], row["created_at"],
             row["expires_at"])
    got = p.take(A, task["id"])
    assert [f["id"] for f in got["attachments"]] == [a["id"]]


def test_every_selected_file_still_delivered(rig):
    p = rig.p
    rig.machine(A)
    a = rig.draft("a.txt", b"one")
    c = rig.draft("c.txt", b"two")
    c2 = begin(rig, "c2.txt", b"same draft", a["task_id"])
    assert c2["task_id"] == a["task_id"]
    # rig.draft puts c in its own draft; use two files of one draft instead.
    d = begin(rig, "d.txt", b"three", a["task_id"])
    rig.objects[d["upload"]["url"]] = b"three"
    p.request(f"/v1/attachments/{d['id']}/complete", headers=web())
    task = send(p, "use both", attachments=[a["id"], d["id"]])
    got = p.take(A, task["id"])
    assert sorted(f["id"] for f in got["attachments"]) == sorted([a["id"], d["id"]])
    assert all(f["url"] for f in got["attachments"]) and c["task_id"] != task["id"]


def test_page_takes_back_a_late_create_for_the_same_account_only():
    from pathlib import Path
    html = chinese((Path(__file__).resolve().parent.parent / "server/static/admin.html").read_text())
    start = html.index("async function uploadOne(")
    body = html[start:html.index("async function removeFile(", start)]
    late = body[body.index('const a = await api("/v1/attachments"'):body.index("d.id = a.task_id")]
    assert "const account = accountEpoch;" in body[:body.index('const a = await api("/v1/attachments"')]
    assert 'if (f.removed)' in late and 'account === accountEpoch' in late
    assert 'api("/v1/attachments/" + a.id, { method: "DELETE" })' in late
