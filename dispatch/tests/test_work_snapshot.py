"""Synthetic worker leases, disposable SQLite and a loopback object store."""
import hashlib
import json

import httpx
import pytest

from common.work_snapshot import FEATURE, MAX_BYTES
from fake_s3 import FakeS3
from server import work_snapshot as ws
from test_cont_quota_acceptance import WORKER, REPO, rt, submit, task, report_limit


@pytest.fixture
def store(rt, tmp_path, monkeypatch):
    s, _, _ = rt
    fake = FakeS3("AKTESTACCESS000000001", "dummy/TEST+do-not-leak-9f8e7d6c5b4a")
    creds = tmp_path / "s3.env"
    creds.write_text(f"AccessKey: {fake.access}\nSecretKey: {fake.secret}\n")
    monkeypatch.setenv("AGENT_RUNTIME_S3_ENDPOINT", fake.endpoint)
    monkeypatch.setenv("AGENT_RUNTIME_S3_CREDS", str(creds))
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "synth")
    monkeypatch.setattr(s, "_storage", None)
    try:
        yield fake
    finally:
        fake.close()


def claim(c, wid):
    r = c.post("/w/lease?wait=0", headers=WORKER, json=dict(worker_id=wid, features=[FEATURE]))
    assert r.is_success, r.text
    return r.json()["task"]


def expire(s, tid):
    # Per-order reclaim: a lease only expires after its own last contact is past the grace period.
    old = s.now(-700)
    s.db.run("""UPDATE tasks SET lease_expires_at=?, leased_at=?, last_heartbeat_at=?, last_lease_renew_at=?,
                last_output_at=? WHERE id=?""", s.now(-1), old, old, old, old, tid)


def request(c, job, wid, action, **kw):
    data = {k: job[k] for k in ("leased_at", "attempt", "progress_proof", "executor_lease")}
    return c.post(f"/w/tasks/{job['id']}/snapshot", headers=WORKER,
                  json=dict(data, worker_id=wid, action=action, **kw))


def upload(c, job, wid, data):
    sha = hashlib.sha256(data).hexdigest()
    r = request(c, job, wid, "prepare", sha256=sha, tree=sha, size=len(data))
    assert r.is_success, r.text
    plan = r.json()
    httpx.put(plan["url"], content=data).raise_for_status()
    r = request(c, job, wid, "commit", id=plan["id"])
    assert r.is_success, r.text
    return plan["id"]


def test_lease_bound_and_latest_only(rt, store):
    s, c, key = rt
    tid = submit(c, key, prompt="make a game")
    original = claim(c, "one:w")
    assert original[FEATURE] == {}
    assert request(c, original, "one:w", "prepare", size=MAX_BYTES+1).status_code == 422
    old = upload(c, original, "one:w", b"first")
    sid = upload(c, original, "one:w", b"new")
    assert len(store.objects) == 1 and "/work-snapshots/" in next(iter(store.objects))
    assert not s.db.one("SELECT * FROM attachments WHERE task_id=?", tid)
    assert sid not in json.dumps(task(c, key, tid))
    assert request(c, original, "one:w", "download", id=sid).status_code == 409
    report_limit(c, tid)
    assert request(c, original, "one:w", "download", id=sid).status_code == 409
    nxt = claim(c, "two:w")
    assert nxt[FEATURE]["id"] == sid
    assert request(c, nxt, "one:w", "download", id=sid).status_code == 409
    assert request(c, nxt, "two:w", "download", id=old).status_code == 409
    assert request(c, nxt | {"progress_proof": original["progress_proof"]},
                   "two:w", "download", id=sid).status_code == 409
    assert request(c, nxt | {"id": submit(c, key, prompt="other")}, "two:w", "download", id=sid).status_code == 409
    r = request(c, nxt, "two:w", "download", id=sid)
    assert r.content == b"new" and "location" not in r.headers
    c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id="two:w", status="succeeded", result=dict(final_text="OK"))).raise_for_status()
    assert task(c, key, tid)["status"] == "succeeded"
    assert not store.objects and not ws.current(s.db, tid)


def claim_replay(c, wid):
    r = c.post("/w/lease?wait=0", headers=WORKER, json=dict(worker_id=wid, features=[FEATURE, "completion_replay"]))
    assert r.is_success, r.text
    return r.json()["task"]


def test_late_result_does_not_touch_current_snapshot(rt, store):
    s, c, key = rt
    tid = submit(c, key, prompt="draft")
    old = claim_replay(c, "one:w")
    old_sid = upload(c, old, "one:w", b"first")
    expire(s, tid)
    s.check_expired(tid)
    assert task(c, key, tid)["status"] == "queued"
    current = claim_replay(c, "two:w")
    assert current[FEATURE]["id"] == old_sid
    new_sid = upload(c, current, "two:w", b"second")
    before = task(c, key, tid)
    packet = dict(worker_id="one:w", status="succeeded", attempt=old["attempt"], leased_at=old["leased_at"],
                  completion_key=old["completion_key"], result=dict(final_text="old answer"),
                  snapshot_outcome="restored")
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=packet)
    assert r.json() == {"ok": True, "recovered": True, "adopted": False}
    # A recovered round cannot write its snapshot or its restore receipt any more.
    assert request(c, old, "one:w", "report", id=old_sid, outcome="restored").status_code == 409
    assert request(c, old, "one:w", "prepare", sha256="a" * 64, tree="b" * 64, size=1).status_code == 409
    assert ws.current(s.db, tid)["id"] == new_sid and len(store.objects) == 1
    assert [data for data, _ in store.objects.values()] == [b"second"]
    assert request(c, current, "two:w", "download", id=old_sid).status_code == 409
    assert c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=packet).json()["duplicate"] is True
    after = task(c, key, tid)
    assert after["stops"] == before["stops"] and after["status"] == "leased"
    assert ws.current(s.db, tid)["id"] == new_sid


@pytest.mark.parametrize("status", ["cancelled", "failed"])
def test_expiry_and_retry_delete(rt, store, status):
    s, c, key = rt
    tid = submit(c, key, prompt="draft")
    job = claim(c, "one:w")
    sid = upload(c, job, "one:w", b"file")
    s.db.run("UPDATE tasks SET status=?,finished_at=? WHERE id=?", status, s.now(-259100), tid)
    ws.reap(s)
    assert store.objects and request(c, job, "one:w", "download", id=sid).status_code == 409
    s.db.run("UPDATE tasks SET finished_at=? WHERE id=?", s.now(-259201), tid)
    store.fail_next = 1
    ws.reap(s)
    assert store.objects
    ws.reap(s)
    assert not store.objects and not s.db.one("SELECT * FROM work_snapshots WHERE tid=?", tid)


def test_expired_or_repo_lease(rt, store):
    s, c, key = rt
    submit(c, key, prompt="implement", repo=REPO, task_type="coding")
    assert FEATURE not in claim(c, "one:w")
    tid = submit(c, key, prompt="draft")
    job = claim(c, "two:w")
    s.db.run("UPDATE tasks SET lease_expires_at=? WHERE id=?", s.now(-1), tid)
    assert request(c, job, "two:w", "prepare", sha256="0"*64, tree="1"*64, size=1).status_code == 409
    assert not store.objects


def test_mirror_scope(rt, store, monkeypatch):
    s, c, key = rt
    tid = submit(c, key, prompt="draft")
    job = claim(c, "one:w")
    upload(c, job, "one:w", b"file")
    row = ws.current(s.db, tid)
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "another")
    for action in ("get", "delete"):
        with pytest.raises(ws.HTTPException):
            ws.storage(s, row, action)
    msg = dict(op="snapshot", action="put", task=tid, id=row["id"])
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "synth")
    relay = ws.attachment_relay
    for mid in ("1"*32, "2"*32):
        plan = relay.dispatch(s, ("example", mid), msg)
        assert f"/pool-example/{mid}/work-snapshots/" in plan["url"]
    with pytest.raises(s.attach.StorageError):
        relay.dispatch(s, ("example", mid), msg | {"scope": row["scope"]})
    with pytest.raises(s.attach.StorageError):
        relay.dispatch(s, ("example", mid), msg | {"task": "../other"})


def test_resume_imported_snapshot_on_customer_disk(rt, tmp_path, monkeypatch):
    s, c, key = rt
    tid = submit(c, key, prompt="resume after moving")
    job = claim(c, "one:w")
    mid, sid = "1" * 32, "2" * 32
    content = b"x" * (512 << 10) + b"last block"
    sha = hashlib.sha256(content).hexdigest()
    scope = f"original/pool-example/{mid}"
    s.db.run("""INSERT INTO work_snapshots(id,tid,generation,scope,state,at,size,sha256,tree,notes,dropped)
                VALUES(?,?,?,?,'current',?,?,?,?,'[]','[]')""",
             sid, tid, job["executor_lease"], scope, s.now(), len(content), sha, sha)
    report_limit(c, tid)

    # A hosted snapshot keeps its original scope, but only the verified local copy is available.
    monkeypatch.setattr(s.config, "ENV_FILE", tmp_path / "server.env")
    origin = dict(site="example", source="example.roan.example.com", hostname="customer.example.org", instance=mid)
    (tmp_path / "move-origin.json").write_text(json.dumps(origin))
    (tmp_path / sha).write_bytes(content)
    monkeypatch.setenv("AGENT_RUNTIME_SITE_MODE", "self")
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", origin["hostname"])
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "pool-example")
    monkeypatch.setenv("AGENT_RUNTIME_S3_PREFIX", "original")
    monkeypatch.setenv("AGENT_RUNTIME_LOCAL_STORAGE_DIR", str(tmp_path))
    creds = tmp_path / "customer-s3.env"
    monkeypatch.setenv("AGENT_RUNTIME_S3_CREDS", str(creds))
    assert s.mirror_storage.source(s.storage_conf()) == creds
    assert s.storage().scope == scope + "/"
    nxt = claim(c, "two:w")
    assert nxt[FEATURE]["id"] == sid
    assert request(c, job, "one:w", "download", id=sid).status_code == 409
    response = request(c, nxt, "two:w", "download", id=sid)
    assert response.content == content and "no-store" in response.headers["cache-control"]
    monkeypatch.setenv("AGENT_RUNTIME_S3_PREFIX", "unrelated")
    assert request(c, nxt, "two:w", "download", id=sid).status_code == 409


def test_expiry_during_upload_leaves_last_good_copy(rt, store):
    s, c, key = rt
    tid = submit(c, key, prompt="save work")
    job = claim(c, "one:w")
    original = upload(c, job, "one:w", b"recoverable")
    plan = request(c, job, "one:w", "prepare", size=3, sha256="a"*64, tree="b"*64).json()
    httpx.put(plan["url"], content=b"new").raise_for_status()
    expire(s, tid)
    s.check_expired(tid)
    nxt = claim(c, "two:w")
    assert request(c, job, "one:w", "commit", id=plan["id"]).status_code == 409
    assert request(c, nxt, "two:w", "commit", id=plan["id"]).status_code == 409
    s.db.run("UPDATE work_snapshots SET at=? WHERE id=?", s.now(-901), plan["id"])
    ws.reap(s)
    assert len(store.objects) == 1
    assert request(c, nxt, "two:w", "download", id=original).content == b"recoverable"
    assert request(c, nxt, "two:w", "clear").is_success
    assert not store.objects and not ws.current(s.db, tid)
