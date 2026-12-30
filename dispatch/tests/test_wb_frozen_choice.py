"""Review of 3210ab221 (WB-ATTACH / WB-HIST):

1. A workbench submission freezes the member's own chosen files. A late upload receipt (B's complete started before
   the send, finished after), a removal whose storage delete failed, a retry or a switched account can never bring
   the left-out file back: not ready again, not in the lease (the read and the locked recheck agree, so the turn is
   never skipped for ever), not in a later turn's history, and the reaper removes it.
2. History files are signed only for the exact, unexpired lease (attempt + leased_at), whose manifest was written
   for that lease, with the member, project, grants and original scope still matching.

Real REST handlers and leases; synthetic members, machines and storage in an isolated database and temp dirs.
"""
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_backlog15_acceptance import A, ALICE, BOB, OTHER, pool as synthetic_pool  # noqa: F401
from test_wb_history import rig  # noqa: F401
from test_wb_turns import pool, send, web  # noqa: F401


@pytest.fixture
def store(rig, monkeypatch):
    """Synthetic storage that can be told to fail deletes or hold one completion (never a real bucket)."""
    from server import app as s
    inner = s.storage()
    rig.deleted, rig.fail_delete, rig.hold = [], False, {}

    class Storage:
        presign = inner.presign

        def head_size(self, key):
            gate = rig.hold.get(key)
            if gate:
                gate["entered"].set()
                assert gate["go"].wait(10)
            return inner.head_size(key)

        def delete(self, key):
            if rig.fail_delete:
                raise s.attach.StorageError("STORAGE_UNAVAILABLE", "synthetic outage")
            rig.deleted.append(key)
            rig.objects.pop("https://storage.invalid/" + key, None)

        def abort_multipart(self, key, upload_id):
            rig.deleted.append(key)

    monkeypatch.setattr(s, "storage", lambda: Storage())
    return rig


def begin(rig, name, data, draft, actor=ALICE):
    f = rig.p.request("/v1/attachments", headers=web(actor), name=name, size=len(data),
                      sha256=hashlib.sha256(data).hexdigest(), draft_id=draft)
    rig.objects[f["upload"]["url"]] = data
    return f


def call(rig, method, path, actor=ALICE, **body):
    return rig.p.client.request(method, path, headers=web(actor), json=body or None)


def status(aid):
    from server import app as s
    return s.db.one("SELECT status FROM attachments WHERE id=?", aid)["status"]


def finish(p, tid):
    p.request(f"/w/tasks/{tid}/complete", worker_id=p.active.pop(tid), status="succeeded",
              result=dict(final_text="done"))


def next_turn_manifest(p, prompt="你输出的结果呢？"):
    nxt = send(p, prompt)
    got = p.take(A, nxt["id"])
    return nxt, got, {f["name"] for f in got["wb_history"]["files"]}


def test_late_receipt_racing_the_send_stays_out(store):
    """B's complete passed the draft check before the send and finishes after it: refused in the write
    transaction, B never becomes ready, the lease (read + locked recheck) takes only A, history never shows B."""
    from server import app as s
    rig, p = store, store.p
    rig.machine(A)
    a = rig.draft("a.txt", b"chosen")
    b = begin(rig, "b.txt", b"removed in the page", a["task_id"])
    gate = {"entered": threading.Event(), "go": threading.Event()}
    rig.hold[s.db.one("SELECT key FROM attachments WHERE id=?", b["id"])["key"]] = gate
    with ThreadPoolExecutor(1) as pool_:
        late = pool_.submit(call, rig, "POST", f"/v1/attachments/{b['id']}/complete")
        assert gate["entered"].wait(10)       # B's receipt is inside storage I/O, past the draft check
        task = send(p, "use a", attachments=[a["id"]])
        gate["go"].set()
        r = late.result(10)
    assert r.status_code == 409 and "ALREADY_SUBMITTED" in r.text
    assert status(b["id"]) == "uploading" and s.left_out(b["id"])
    assert [f["id"] for f in p.request("/v1/tasks/" + task["id"], "GET")["attachments"]] == [a["id"]]
    got = p.take(A, task["id"])
    assert [f["id"] for f in got["attachments"]] == [a["id"]]
    # A retried receipt is refused the same way.
    r = call(rig, "POST", f"/v1/attachments/{b['id']}/complete")
    assert r.status_code == 409 and status(b["id"]) == "uploading"
    finish(p, task["id"])
    _, _, names = next_turn_manifest(p)
    assert names == {"a.txt"}
    s.reap_attachments()
    assert status(b["id"]) == "deleted" and status(a["id"]) == "ready"


def test_completed_then_withdrawn_with_failed_delete(store):
    """B finished uploading, the member removed it but the storage delete failed: sending only A is accepted (it
    used to be refused with BAD_DRAFT), B stays out of the lease, of history and of another account's reach; a
    retried send and a retried delete behave."""
    from server import app as s
    rig, p = store, store.p
    rig.machine(A)
    a = rig.draft("a.txt", b"chosen")
    b = begin(rig, "b.txt", b"withdrawn after upload", a["task_id"])
    p.request(f"/v1/attachments/{b['id']}/complete", headers=web())
    assert status(b["id"]) == "ready"
    rig.fail_delete = True
    r = call(rig, "DELETE", f"/v1/attachments/{b['id']}")
    assert r.status_code == 502 and status(b["id"]) == "ready"
    task = send(p, "use a", attachments=[a["id"]], idempotency_key="wb-retry-1")
    assert task["id"] == a["task_id"] and s.left_out(b["id"]) and not s.left_out(a["id"])
    # The same send again (page retry) is the same turn with the same frozen choice.
    again = call(rig, "POST", "/v1/tasks", project=task["project"], prompt="use a", attachments=[a["id"]],
                 idempotency_key="wb-retry-1")
    assert again.status_code == 200 and again.json()["id"] == task["id"]
    assert s.db.one("SELECT value FROM meta WHERE key=?", "wb-sel:" + task["id"])["value"] == f'["{a["id"]}"]'
    # Another account can neither finish nor remove B, nor sneak it in.
    assert call(rig, "DELETE", f"/v1/attachments/{b['id']}", actor=BOB).status_code == 403
    assert call(rig, "POST", f"/v1/attachments/{b['id']}/complete", actor=BOB).status_code == 403
    # The reaper meets the same outage: B stays, nothing else is touched, no crash.
    s.reap_attachments()
    assert status(b["id"]) == "ready" and status(a["id"]) == "ready"
    # The lease's read and its locked recheck agree: the ready, left-out B never skips the turn.
    got = p.take(A, task["id"])
    assert [f["id"] for f in got["attachments"]] == [a["id"]]
    finish(p, task["id"])
    _, _, names = next_turn_manifest(p)
    assert names == {"a.txt"}
    # Storage back: the owner's retried delete works; A is untouched.
    rig.fail_delete = False
    assert call(rig, "DELETE", f"/v1/attachments/{b['id']}").status_code == 200
    assert status(b["id"]) == "deleted" and status(a["id"]) == "ready"


def test_reaper_removes_unchosen_row_without_left_mark(store):
    """A row of a frozen submission outside the chosen list (no wb-left mark, e.g. written by an older build) is
    still never delivered and is reaped; the chosen file stays."""
    from server import app as s
    rig, p = store, store.p
    rig.machine(A)
    a = rig.draft("a.txt", b"chosen")
    task = send(p, "use a", attachments=[a["id"]])
    row = dict(s.db.one("SELECT * FROM attachments WHERE id=?", a["id"]))
    stray = "a_" + "e" * 16
    s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,mime,sha256,key,status,created_by,created_at,
                expires_at,ready_at) VALUES(?,?,?,?,?,?,?,?,'ready',?,?,?,?)""", stray, task["id"], "input",
             "stray.txt", 1, "text/plain", "2" * 64, s.attachment_key(task["id"], stray, "stray.txt"),
             row["created_by"], row["created_at"], row["expires_at"], row["created_at"])
    assert s.left_out(stray) and not s.needs_inputs({"id": "t_" + "0" * 16})
    got = p.take(A, task["id"])
    assert [f["id"] for f in got["attachments"]] == [a["id"]]
    s.reap_attachments()
    assert status(stray) == "deleted" and status(a["id"]) == "ready"


# ---- 2. history signing bound to this exact lease ----

def chain(rig):
    p = rig.p
    rig.machine(A)
    a = rig.draft("a.txt", b"chosen")
    first = send(p, "make", attachments=[a["id"]])
    p.take(A, first["id"])
    finish(p, first["id"])
    nxt, got, names = next_turn_manifest(p)
    assert names == {"a.txt"}
    return nxt, got, [f["id"] for f in got["wb_history"]["files"]]


def history(rig, tid, ids, **owner):
    return rig.p.client.post(f"/w/tasks/{tid}/history", headers={"Authorization": "Bearer synthetic-worker"},
                             json={"worker_id": A, "ids": ids, **owner})


def proof(got):
    return {"attempt": got["attempt"], "leased_at": got["leased_at"]}


def test_history_signed_for_the_current_lease_only(store):
    from server import app as s
    rig = store
    nxt, got, ids = chain(rig)
    ok = history(rig, nxt["id"], ids, **proof(got)).json()
    assert [f["id"] for f in ok["files"]] == ids and ok["missing"] == []
    # Without the lease proof (attempt and leased_at), nothing is signed.
    for partial in ({}, {"attempt": got["attempt"]}, {"leased_at": got["leased_at"]}):
        r = history(rig, nxt["id"], ids, **partial)
        assert r.status_code == 200 and r.json() == {"files": [], "missing": ids}
    # A stale leased_at is not this lease.
    assert history(rig, nxt["id"], ids, attempt=got["attempt"], leased_at="2000-01-01T00:00:00Z").status_code == 409
    # Expired lease (not yet reaped): nothing signed.
    s.db.run("UPDATE tasks SET lease_expires_at=? WHERE id=?", s.now(-1), nxt["id"])
    assert history(rig, nxt["id"], ids, **proof(got)).json() == {"files": [], "missing": ids}


def test_retry_or_takeover_never_reuses_an_older_manifest(store):
    """Same machine, new lease of the same turn (attempt/leased_at changed) without a new manifest: the old proof is
    refused and the new lease gets nothing from the manifest written for the old one."""
    from server import app as s
    rig = store
    nxt, got, ids = chain(rig)
    s.db.run("UPDATE tasks SET attempt=attempt+1, leased_at=?, lease_expires_at=? WHERE id=?",
             s.now(1), s.now(600), nxt["id"])
    fresh = s.get_task(nxt["id"])
    assert history(rig, nxt["id"], ids, **proof(got)).status_code == 409
    assert history(rig, nxt["id"], ids, **proof(fresh)).json() == {"files": [], "missing": ids}


@pytest.mark.parametrize("change", ["revoked", "rebuilt", "archived", "moved", "unauthorized"])
def test_history_rechecks_member_project_and_scope(store, change, monkeypatch):
    from server import app as s
    from server import continuation
    rig = store
    nxt, got, ids = chain(rig)
    if change == "revoked":
        s.db.run("DELETE FROM member_projects WHERE email=?", ALICE)
    elif change == "rebuilt":   # removed and invited again: a new membership, not the original scope
        s.db.run("UPDATE members SET created_at=? WHERE email=?", s.now(5), ALICE)
    elif change == "archived":
        s.db.run("UPDATE projects SET archived_at=? WHERE name=?", s.now(), nxt["project"])
    elif change == "moved":
        s.db.run("UPDATE tasks SET project=? WHERE id=?", OTHER, nxt["id"])
    else:
        monkeypatch.setattr(continuation, "authorized", lambda *_: False)
    r = history(rig, nxt["id"], ids, **proof(got))
    assert r.status_code == 200 and r.json() == {"files": [], "missing": ids}
