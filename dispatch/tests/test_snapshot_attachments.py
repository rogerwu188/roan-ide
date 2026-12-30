"""an earlier change-WEB. Actual storage bytes, not browser/worker descriptions, gate snapshot availability."""
import base64
import hashlib
import json

import httpx
import pytest
from fastapi import HTTPException

from test_local_snapshot_api import DATA, NAME, order, poll, setup_project, upgrade, upload
from test_task_result_usage import TWO, WORKER, runtime  # noqa: F401

OUTPUT = "roan-changes-v1.json"
VALID = dict(version=1, id="a" * 32, changes=[dict(path="src/示例.py", text="x=2")])


def meta(name, data, **kw):
    return dict(name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest()) | kw


def put(c, path, headers, file, data, **kw):
    r = c.post(path, headers=headers, json=file)
    assert r.status_code == 201, r.status_code
    a = r.json()
    assert httpx.put(a["upload"]["url"], content=data, headers=a["upload"]["headers"]).is_success
    return c.post(path + "/" + a["id"] + "/complete", headers=headers, json=kw), a


def test_registration_limits(runtime):
    s, c, _ = runtime
    key = setup_project(s, c)
    h = {"Cookie": s.SESSION_COOKIE + "=web", "X-AR-Session": "1"}
    s.db.run("INSERT INTO members(project,email,name,role,created_at) VALUES(?,?,?,?,?)",
             s.project(), "web@example.org", "web", "member", s.now())
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("web"), s.project(), "web@example.org", s.now(3600))
    path = "/v1/attachments"
    body = meta(NAME, DATA, snapshot_file_count=1, snapshot_max_file_bytes=3)
    for auth in (key, h):
        for size in (0, (12 << 20) + 1):
            assert c.post(path, headers=auth, json=body | dict(size=size)).status_code == 413
        assert c.post(path, headers=auth, json=body | dict(name="../" + NAME)).status_code == 400
    for fields in (dict(snapshot_file_count=2001), dict(snapshot_file_count=0),
                   dict(snapshot_max_file_bytes=(1 << 20) + 1), dict(snapshot_max_file_bytes=None)):
        assert c.post(path, headers=h, json=body | fields).status_code in (400, 413)
    assert not s.db.one("SELECT 1 FROM attachments")
    assert put(c, path, h, body, DATA)[0].is_success
    # Ordinary web files have no snapshot restrictions.
    assert c.post(path, headers=h, json=meta("file.json", DATA, size=20 << 20)).status_code == 201


def test_invalid_bytes_never_become_ready(runtime):
    s, c, _ = runtime
    h = setup_project(s, c)
    for files in ([dict(path="../../etc", text="x")], [dict(path="main", text="", symlink=True)],
                  [dict(path="bad", text="x" * ((1 << 20) + 1))],
                  [dict(path=str(n), text="") for n in range(2001)]):
        data = json.dumps(dict(version=1, id="a" * 32, files=files)).encode()
        response, a = put(c, "/v1/attachments", h, meta(NAME, data), data)
        assert response.status_code == 400, response.status_code
        assert s.db.one("SELECT status FROM attachments WHERE id=?", a["id"])["status"] == "uploading"
        assert c.post("/v1/tasks", headers=h, json=order(a["id"])).status_code == 400
    response, _ = put(c, "/v1/attachments", h, meta(NAME, DATA), DATA.replace(b"x=1", b"x=2"))
    assert response.status_code == 409


def running(s, c):
    h = setup_project(s, c)
    upgrade(c)
    tid = c.post("/v1/tasks", headers=h, json=order(upload(c, h))).json()["id"]
    assert poll(c, TWO, ["attachments", "local_snapshot_v1"])["id"] == tid
    return tid


def test_output_requires_matching_changes(runtime):
    s, c, _ = runtime
    tid = running(s, c)
    path = f"/w/tasks/{tid}/attachments"
    valid = json.dumps(VALID).encode()
    body = meta(OUTPUT, valid, worker_id=TWO)
    for bad in ("x", "a/" + OUTPUT, NAME):
        assert c.post(path, headers=WORKER, json=body | dict(name=bad)).status_code == 400
    assert c.post(path, headers=WORKER, json=body | dict(size=(12 << 20) + 1)).status_code == 413
    for changes in (dict(id="b" * 32), dict(changes=[dict(path="a/../x", text=None)]),
                    dict(changes=[dict(path="main", symlink="other", text=None)])):
        data = json.dumps(VALID | changes).encode()
        r, _ = put(c, path, WORKER, meta(OUTPUT, data, worker_id=TWO), data, worker_id=TWO)
        assert r.status_code == 400
    r, a = put(c, path, WORKER, body, valid, worker_id=TWO)
    assert r.is_success
    assert c.post(path + "/" + a["id"] + "/complete", headers=WORKER, json={"worker_id": TWO}).is_success
    assert c.post(path, headers=WORKER, json=body).status_code == 409
    assert c.get("/v1/tasks/" + tid, headers=WORKER).status_code != 200


def test_recovery_validates_manifest_before_writing(runtime, monkeypatch):
    s, c, _ = runtime
    tid = running(s, c)
    rec = s.output_recovery
    for name, contents in (("x", VALID), (OUTPUT, VALID | dict(id="0" * 32)),
                           (OUTPUT, VALID | dict(changes=[dict(path="/root", text=None)]))):
        data = json.dumps(contents).encode()
        row = dict(tid=tid, aid="a_" + "1" * 16, name=name, done=0, size=len(data),
                   sha=hashlib.sha256(data).hexdigest())
        monkeypatch.setattr(rec, "check", lambda *args: row)
        body = rec.Retry(worker_id=TWO, item="i", stamp="s", content=base64.b64encode(data).decode())
        with pytest.raises(HTTPException):
            rec.transfer(s, body, None)
    assert not s.db.one("SELECT 1 FROM attachments WHERE task_id=? AND role='output'", tid)


def test_recovery_uses_one_enrolled_manifest(runtime):
    s, c, _ = runtime
    h = setup_project(s, c)
    upgrade(c)
    token = "synthetic-recovery-worker"
    auth = {"Authorization": "Bearer " + token}
    s.db.run("INSERT INTO worker_tokens(worker_id,created_at,token_hash) VALUES(?,?,?)",
             TWO, s.now(), s.token_hash(token))
    features = ["attachments", "local_snapshot_v1", "output_recovery"]
    r = c.post("/w/register", headers=auth, json=dict(host="two", name="w", max_concurrency=2,
               adapters=["claude_code", "codex"], features=features))
    assert r.is_success
    for index, name in enumerate(("other.json", OUTPUT)):
        req = order(upload(c, h)) | dict(idempotency_key=f"recover-{index}")
        tid = c.post("/v1/tasks", headers=h, json=req).json()["id"]
        lease = c.post("/w/lease?wait=0", headers=auth, json=dict(worker_id=TWO, features=features)).json()["task"]
        assert lease["id"] == tid
        data = json.dumps(VALID).encode()
        sha = hashlib.sha256(data).hexdigest()
        item = hashlib.sha256((lease["recovery_run"] + "\0" + name + "\0" + sha).encode()).hexdigest()
        proof = dict(item=item, stamp="d" * 64)
        recovery = [dict(name=name, size=len(data), sha256=sha, **proof)]
        done = c.post(f"/w/tasks/{tid}/complete", headers=auth,
                      json=dict(worker_id=TWO, attempt=lease["attempt"], leased_at=lease["leased_at"],
                                status="succeeded", result={"final_text": "done"}, missing=1, recovery=recovery))
        assert done.is_success
        body = dict(worker_id=TWO, content=base64.b64encode(data).decode(), **proof)
        r = c.post("/w/output-recovery", headers=auth, json=body)
        if index == 0:
            assert r.status_code == 409
            assert not s.db.one("SELECT 1 FROM delivery_files WHERE item=?", item)
        else:
            assert r.is_success, r.text
            a = s.db.one("SELECT * FROM attachments WHERE task_id=? AND role='output'", tid)
            assert a["status"] == "ready" and a["name"] == OUTPUT and a["sha256"] == sha
            assert s.snapshot_attachments.manifests(s, a) == (VALID["id"], {"src/示例.py": "x=2"})
