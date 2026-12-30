"""task attachments through presigned S3 URLs, against a local fake S3 (never real storage).

The tests run in order: the last one looks for the secret in everything the others saw.

- credentials: "- AccessKey: / - SecretKey:" lines (and KEY=VALUE) parsed; repr hides them; a bad file gives
  an error that names no content
- SigV4: presigned GET/PUT and header-signed calls accepted by the fake (which checks signatures); a tampered
  or expired URL is refused
- caller flow: register file -> PUT straight to storage -> complete (HEAD size check) -> submit; the task takes
  the draft id, so the key is orchestrator-files/<project>/<task id>/...; big files in parts; wrong size,
  missing upload, mixed drafts, not-ready files, re-used drafts refused; DELETE only before submitting
- task detail: inputs and outputs with fresh GET URLs that download the same bytes
- workers: only a worker that declares "attachments" leases a task with files (older code would run it
  without them: the task waits, shown as 无可用执行器); the lease carries GET URLs; the worker module downloads
  and checks sha256 (a bad file fails before the agent), uploads outputs/ (single and multipart)
- settings: keep days / max MB (bad values 400, too large 413); the reaper deletes expired files and old drafts
- /admin CSP allows the storage origin for upload, images and media
- the secret key appears nowhere: no response, no output, no DB row, no error (storage down, bad creds)
"""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from fake_s3 import FakeS3
from server import app as appmod
from server import attach
from worker import attachments as watt

ROOT = Path(__file__).resolve().parent.parent

ACCESS, SECRET = "AKTESTACCESS000000001", "sEcReT/TEST+do-not-leak-9f8e7d6c5b4a"
KEY = {"Authorization": "Bearer admin-attach1"}
WT = {"Authorization": "Bearer worker-attach1"}
SEEN: list[str] = []  # every response body and error text, checked for the secret at the end
TMP = CREDS = fake = None   # set by site() below


@pytest.fixture(autouse=True, scope="module")
def site(tmp_path_factory):
    """One throwaway scheduler and fake storage for the whole file."""
    global TMP, CREDS, fake
    TMP = tmp_path_factory.mktemp("attach1")
    fake = FakeS3(ACCESS, SECRET)
    CREDS = TMP / "s3.env"
    CREDS.write_text(f"# storage\n- AccessKey: {ACCESS}\n- SecretKey: {SECRET}\n")
    with pytest.MonkeyPatch.context() as mp:
        for k, v in {"AGENT_RUNTIME_DB": str(TMP / "test.db"), "AGENT_RUNTIME_S3_ENDPOINT": fake.endpoint,
                     "AGENT_RUNTIME_S3_CREDS": str(CREDS), "AGENT_RUNTIME_PROJECT": "testproj",
                     "AGENT_RUNTIME_API_KEY": "admin-attach1", "AGENT_RUNTIME_WORKER_TOKEN": "worker-attach1",
                     "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1", "AGENT_RUNTIME_SERVER_URL": "http://127.0.0.1:9",
                     "AGENT_RUNTIME_WORK_ROOT": str(TMP / "work")}.items():
            mp.setenv(k, v)
        db = appmod.DB(str(TMP / "test.db"))
        mp.setattr(appmod, "db", db)
        mp.setattr(appmod, "_storage", None)
        mp.setattr(attach, "PART_SIZE", 1024)  # small parts so the test exercises multipart
        yield
        if appmod.db is not db:   # the app opens its own connection when it starts
            appmod.db.conn.close()
        db.conn.close()
    fake.close()


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def rec(r):
    SEEN.append(r.text if hasattr(r, "text") else str(r))
    return r


def test_creds() -> None:
    c = attach.load_creds(CREDS)
    assert c.access == ACCESS and SECRET not in repr(c) and ACCESS not in repr(c) and SECRET not in str(c)
    kv = TMP / "kv.env"
    kv.write_text(f"AWS_ACCESS_KEY_ID={ACCESS}\nAWS_SECRET_ACCESS_KEY='{SECRET}'\n")
    assert attach.load_creds(kv).access == ACCESS
    bad = TMP / "bad.env"
    bad.write_text(f"- AccessKey: {ACCESS}\n")
    for p in (bad, TMP / "missing.env"):
        try:
            attach.load_creds(p)
            raise AssertionError("accepted")
        except attach.StorageError as e:
            SEEN.append(str(e))
            assert ACCESS not in str(e)
    s3 = attach.S3(fake.endpoint, "example-bucket", c)
    assert SECRET not in repr(s3)
    try:
        attach.S3("http://example.com", "example-bucket", c)
        raise AssertionError("plain http to a remote host accepted")
    except attach.StorageError:
        pass
    print("credentials: '- AccessKey/- SecretKey' and KEY=VALUE files parsed; repr hides them; a bad or missing "
          "file -> error naming no content; plain http only to this machine")


def test_sigv4() -> None:
    s3 = attach.S3(fake.endpoint, "example-bucket", attach.load_creds(CREDS))
    put = s3.presign("PUT", "orchestrator-files/x/t/a-名字 1.txt", 60)
    assert rec(httpx.put(put, content=b"hello")).status_code == 200
    get = s3.presign("GET", "orchestrator-files/x/t/a-名字 1.txt", 60)
    assert rec(httpx.get(get)).content == b"hello"
    assert s3.head_size("orchestrator-files/x/t/a-名字 1.txt") == 5
    assert rec(httpx.get(get.replace("X-Amz-Signature=", "X-Amz-Signature=0"))).status_code == 403
    assert rec(httpx.put(get, content=b"x")).status_code == 403  # a GET URL cannot PUT
    from datetime import datetime, timedelta, timezone
    old = s3.presign("GET", "orchestrator-files/x/t/a-名字 1.txt", 60, at=datetime.now(timezone.utc) - timedelta(minutes=5))
    assert rec(httpx.get(old)).status_code == 403
    s3.delete("orchestrator-files/x/t/a-名字 1.txt")
    assert s3.head_size("orchestrator-files/x/t/a-名字 1.txt") is None
    print("SigV4: presigned PUT/GET (non-ASCII key) and header-signed HEAD/DELETE accepted by the signature-checking "
          "fake; tampered, wrong-method and expired URLs -> 403")


def upload(c, name: str, data: bytes, draft=None, mime="text/plain") -> dict:
    body = {"name": name, "size": len(data), "sha256": sha(data), "mime": mime} | ({"draft_id": draft} if draft else {})
    r = rec(c.post("/v1/attachments", headers=KEY, json=body))
    assert r.status_code == 201, r.text
    a = r.json()
    up, parts = a["upload"], None
    if up.get("multipart"):
        parts = []
        for n in range(1, up["parts"] + 1):
            u = rec(c.post(f"/v1/attachments/{a['id']}/parts", headers=KEY, json={"numbers": [n]})).json()["urls"][str(n)]
            pr = httpx.put(u, content=data[(n - 1) * up["part_size"]: n * up["part_size"]])
            assert pr.status_code == 200
            parts.append({"n": n, "etag": pr.headers["etag"]})
    else:
        assert httpx.put(up["url"], content=data, headers=up["headers"]).status_code == 200
    r = rec(c.post(f"/v1/attachments/{a['id']}/complete", headers=KEY, json={"parts": parts}))
    assert r.status_code == 200 and r.json()["status"] == "ready", r.text
    return a


def test_api_and_worker(monkeypatch) -> None:
    with TestClient(appmod.app) as c:
        small, big = b"hello attachment\n", os.urandom(2500)
        a1 = upload(c, "notes.txt", small)
        draft = a1["task_id"]
        assert a1["key"] == f"orchestrator-files/testproj/{draft}/{a1['id']}-notes.txt", a1["key"]
        a2 = upload(c, "../../etc/图 1.bin", big, draft, "application/octet-stream")
        assert a2["name"] == "图 1.bin" and a2["upload"]["multipart"] and a2["upload"]["parts"] == 3
        # refused cases
        bad = rec(c.post("/v1/attachments", headers=KEY, json={"name": "x", "size": 3, "sha256": "nothex"}))
        assert bad.status_code == 400
        assert rec(c.post("/v1/attachments", headers=KEY, json={"name": "x", "size": 3, "sha256": sha(b"abc"),
                                                                 "draft_id": f"t_{1:016x}"})).status_code == 400
        x = rec(c.post("/v1/attachments", headers=KEY, json={"name": "x", "size": 3, "sha256": sha(b"abc"),
                                                              "draft_id": draft})).json()
        r = rec(c.post(f"/v1/attachments/{x['id']}/complete", headers=KEY, json={}))
        assert r.status_code == 409 and r.json()["error_code"] == "NOT_UPLOADED"
        httpx.put(x["upload"]["url"], content=b"abcd")
        r = rec(c.post(f"/v1/attachments/{x['id']}/complete", headers=KEY, json={}))
        assert r.status_code == 409 and r.json()["error_code"] == "SIZE_MISMATCH"
        r = rec(c.post("/v1/tasks", headers=KEY, json={"prompt": "p", "attachments": [a1["id"], x["id"]]}))
        assert r.status_code == 400 and r.json()["error_code"] == "ATTACHMENT_NOT_READY"
        assert rec(c.delete(f"/v1/attachments/{x['id']}", headers=KEY)).status_code == 200
        other = upload(c, "other.txt", b"other")
        r = rec(c.post("/v1/tasks", headers=KEY, json={"prompt": "p", "attachments": [a1["id"], other["id"]]}))
        assert r.status_code == 400 and r.json()["error_code"] == "BAD_DRAFT"
        print("caller flow: register -> PUT to storage -> complete; key orchestrator-files/testproj/<draft>/<id>-<name>; "
              "path parts stripped from names; 2500 bytes in 3 parts; bad sha256 / unknown draft -> 400; not "
              "uploaded / wrong size -> 409; not-ready or mixed-draft attachments -> 400; DELETE before submit ok")

        # submit: the task takes the draft id
        t = rec(c.post("/v1/tasks", headers=KEY, json={"prompt": "summarise the files", "attachments": [a1["id"], a2["id"]]}))
        assert t.status_code == 201 and t.json()["id"] == draft, t.text
        assert rec(c.post("/v1/attachments", headers=KEY, json={"name": "y", "size": 1, "sha256": sha(b"y"),
                                                                 "draft_id": draft})).status_code == 400
        assert rec(c.delete(f"/v1/attachments/{a1['id']}", headers=KEY)).status_code == 409
        d = rec(c.get(f"/v1/tasks/{draft}", headers=KEY)).json()
        got = {x["name"]: httpx.get(x["url"]).content for x in d["attachments"]}
        assert got == {"notes.txt": small, "图 1.bin": big}
        row = [x for x in rec(c.get("/v1/tasks", headers=KEY)).json()["tasks"] if x["id"] == draft][0]
        assert row["n_attach"] == 2
        print(f"submit: task id = draft id ({draft}); draft closed afterwards; detail lists both with 10-minute "
              "GET URLs that return the same bytes; list rows carry n_attach")

        # workers: an old one (no features) never gets it; a new one does, with GET URLs
        rec(c.post("/w/register", headers=WT, json={"name": "old", "host": "h", "adapters": ["codex"]}))
        assert rec(c.post("/w/lease?wait=0", headers=WT, json={"worker_id": "h:old"})).json()["task"] is None
        row = [x for x in c.get("/v1/tasks", headers=KEY).json()["tasks"] if x["id"] == draft][0]
        assert row["no_executor"], row
        rec(c.post("/w/register", headers=WT, json={"name": "new", "host": "h2", "adapters": ["codex"],
                                                     "features": ["attachments", "bogus"]}))
        lease = rec(c.post("/w/lease?wait=0", headers=WT, json={"worker_id": "h2:new"})).json()["task"]
        assert lease["id"] == draft and {f["name"] for f in lease["attachments"]} == {"notes.txt", "图 1.bin"}
        assert appmod.db.one("SELECT features FROM workers WHERE id='h2:new'")["features"] == '["attachments"]'
        wd = TMP / "wd"
        got = watt.download_inputs(lease["attachments"], wd)
        assert (wd / "attachments" / "notes.txt").read_bytes() == small and len(got) == 2
        assert "attachments/notes.txt" in watt.prompt_note(got)
        broken = [dict(lease["attachments"][0], sha256="0" * 64)]
        try:
            watt.download_inputs(broken, TMP / "wd2")
            raise AssertionError("bad sha256 accepted")
        except watt.AttachmentError as e:
            assert e.code == "ATTACHMENT_SHA256" and not (TMP / "wd2" / "attachments" / "notes.txt").exists()
        print("workers: one without the 'attachments' feature never leases it (task shows 无可用执行器); one with it "
              "gets 30-minute GET URLs; the worker module downloads into attachments/ and checks sha256 (bad -> "
              "ATTACHMENT_SHA256, file removed); unknown features ignored")

        # outputs: the worker uploads outputs/ (one small, one multipart)
        (wd / "outputs").mkdir()
        (wd / "outputs" / "report.md").write_text("# done\n")
        (wd / "outputs" / "big.bin").write_bytes(big)

        async def post(path, body):
            return rec(c.post(path, headers=WT, json=body))
        outs = asyncio.run(watt.upload_outputs(wd, post, draft, "h2:new", 10 << 20))
        assert {o["name"] for o in outs} == {"report.md", "big.bin"}
        d = c.get(f"/v1/tasks/{draft}", headers=KEY).json()
        outs = {x["name"]: x for x in d["attachments"] if x["role"] == "output"}
        assert httpx.get(outs["big.bin"]["url"]).content == big and outs["report.md"]["mime"] == "text/markdown"
        r = rec(c.post(f"/w/tasks/{draft}/attachments", headers=WT, json={"worker_id": "h:old", "name": "z",
                                                                            "size": 1, "sha256": sha(b"z")}))
        assert r.status_code == 409
        print("outputs: outputs/report.md (PUT) and big.bin (3 parts) uploaded by the worker with its token and "
              "listed as outputs with working URLs; another worker cannot add files to this task (409)")

        # the real worker loop (worker.main.Worker.run_task) with a stand-in agent
        from worker import main as wmain
        seen_prompts = []

        class StandIn:
            def __init__(self, emit):
                self.emit, self.native_ids, self.proc = emit, set(), None

            async def submit(self, prompt, cwd, resume=None):
                seen_prompts.append(prompt)
                d = Path(cwd)
                (d / "outputs").mkdir(exist_ok=True)
                (d / "outputs" / "answer.txt").write_bytes(b"read: " + (d / "attachments" / "in.txt").read_bytes())

            async def result(self):
                return {"ok": True, "final_text": "done", "exit_code": 0}

            async def cancel(self):
                pass

        monkeypatch.setitem(wmain.ADAPTERS, "standin", StandIn)
        rec(c.post("/w/register", headers=WT, json={"name": "e2e", "host": "h3", "adapters": ["standin"],
                                                     "features": ["attachments"]}))
        wk = wmain.Worker()
        wk.worker_id, wk.adapters = "h3:e2e", ["standin"]

        async def wpost(path, json, **kw):
            return rec(c.post(path, headers=WT, json=json))
        wk.post = wpost

        def run_one(data: bytes, tamper: bool) -> dict:
            a = upload(c, "in.txt", data)
            if tamper:
                appmod.db.run("UPDATE attachments SET sha256=? WHERE id=?", "f" * 64, a["id"])
            tid = rec(c.post("/v1/tasks", headers=KEY, json={"prompt": "use the file", "adapter": "standin",
                                                             "attachments": [a["id"]]})).json()["id"]
            task = rec(c.post("/w/lease?wait=0", headers=WT, json={"worker_id": "h3:e2e"})).json()["task"]
            assert task["id"] == tid, task
            asyncio.run(wk.run_task(task))
            return c.get(f"/v1/tasks/{tid}", headers=KEY).json()

        before = len(seen_prompts)
        t1 = run_one(b"payload-e2e", False)
        assert t1["status"] == "succeeded", t1
        assert "attachments/in.txt" in seen_prompts[-1] and "outputs/" in seen_prompts[-1]
        o = [x for x in t1["attachments"] if x["role"] == "output"]
        assert [x["name"] for x in o] == ["answer.txt"] and httpx.get(o[0]["url"]).content == b"read: payload-e2e"
        assert t1["result"]["outputs"] == ["answer.txt"]
        t2 = run_one(b"payload-bad", True)
        assert t2["status"] == "failed" and t2["error_code"] == "ATTACHMENT_SHA256", t2
        assert len(seen_prompts) == before + 1  # the agent never started for the bad file
        print("worker loop (Worker.run_task, stand-in agent): file in attachments/ and named in the prompt, outputs/"
              "answer.txt uploaded and listed in the result -> succeeded; a sha256 mismatch -> failed "
              "ATTACHMENT_SHA256 before the agent starts")

        # ar.py submit --file: same flow from the command line (single PUT and parts)
        import ar
        c2 = TestClient(appmod.app, headers=KEY)
        f1, f2 = TMP / "cli-small.txt", TMP / "cli-big.bin"
        f1.write_bytes(b"from the cli")
        f2.write_bytes(os.urandom(3000))
        with contextlib.redirect_stderr(io.StringIO()):
            u1 = ar.upload_file(c2, str(f1), None)
            u2 = ar.upload_file(c2, str(f2), u1["task_id"])
        assert u2["task_id"] == u1["task_id"] and u2["upload"]["multipart"]
        t = rec(c.post("/v1/tasks", headers=KEY, json={"prompt": "cli", "attachments": [u1["id"], u2["id"]]})).json()
        got = {x["name"]: httpx.get(x["url"]).content for x in c.get(f"/v1/tasks/{t['id']}", headers=KEY).json()["attachments"]}
        assert got == {"cli-small.txt": b"from the cli", "cli-big.bin": f2.read_bytes()}
        print("ar.py upload_file (submit --file): small file in one PUT, 3000 bytes in parts, same draft; task has both")

        # settings + limits + reaper
        assert rec(c.put("/v1/settings/attachments", headers=KEY, json={"ttl_days": 0})).status_code == 400
        assert rec(c.put("/v1/settings/attachments", headers=KEY, json={"max_mb": 1})).json()["max_mb"] == 1
        r = rec(c.post("/v1/attachments", headers=KEY, json={"name": "huge", "size": 2 << 20, "sha256": sha(b"")}))
        assert r.status_code == 413
        c.put("/v1/settings/attachments", headers=KEY, json={"max_mb": 2048, "ttl_days": 14})
        s = rec(c.get("/v1/settings/attachments", headers=KEY)).json()
        assert s["ttl_days"] == 14 and s["storage"].endswith("/example-bucket/orchestrator-files/testproj/")
        stale = upload(c, "stale.txt", b"stale")
        appmod.db.run("UPDATE attachments SET created_at=? WHERE id=?", appmod.now(-2 * 86400), stale["id"])
        appmod.db.run("UPDATE attachments SET expires_at=? WHERE id=?", appmod.now(-1), a1["id"])
        before = len(fake.objects)
        assert appmod.reap_attachments() == 2 and len(fake.objects) == before - 2
        assert appmod.db.one("SELECT status FROM attachments WHERE id=?", a1["id"])["status"] == "deleted"
        assert len(c.get(f"/v1/tasks/{draft}", headers=KEY).json()["attachments"]) == 3
        print("settings: keep 1..365 days, max 1..5120 MB (bad -> 400; over the cap -> 413); the reaper deletes "
              "expired files and drafts never submitted (>1 day) from storage and marks them deleted")

        csp = c.get("/admin").headers["content-security-policy"]
        assert f"connect-src 'self' {fake.endpoint};" in csp and f"img-src data: 'self' {fake.endpoint}; media-src {fake.endpoint};" in csp
        print("/admin CSP: connect/img/media allow the storage origin only")

        # storage down / bad creds: errors carry codes, never secrets
        fake.fail_next = 1
        r = rec(c.post("/v1/attachments", headers=KEY, json={"name": "m", "size": 5000, "sha256": sha(b"m")}))
        assert r.status_code == 502 and r.json()["error_code"] == "STORAGE_UNREACHABLE"
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            fake.fail_next = 5
            appmod.db.run("UPDATE attachments SET expires_at=? WHERE id=?", appmod.now(-1), a2["id"])
            appmod.reap_attachments()
        fake.fail_next = 0
        SEEN.append(out.getvalue())
        appmod._storage = None
        os.environ["AGENT_RUNTIME_S3_CREDS"] = str(TMP / "missing.env")
        r = rec(c.post("/v1/attachments", headers=KEY, json={"name": "m", "size": 1, "sha256": sha(b"m")}))
        assert r.status_code == 503 and r.json()["error_code"] == "STORAGE_CREDS"
        os.environ["AGENT_RUNTIME_S3_CREDS"] = str(CREDS)
        appmod._storage = None
        print("storage down -> 502 STORAGE_UNREACHABLE; reaper failure logs a code only; no credential file -> 503 "
              "STORAGE_CREDS")


def test_no_secret_anywhere() -> None:
    dump = "\n".join(appmod.db.conn.iterdump())
    assert SECRET not in dump and ACCESS not in dump
    for t in SEEN:
        assert SECRET not in t
    assert "s3.env" not in "".join(SEEN)
    assert "print(" not in (ROOT / "server/attach.py").read_text()
    print(f"secret key: not in {len(SEEN)} responses / errors / captured output, not in the DB dump (the access key "
          "id appears only inside presigned URLs, by design); attach.py prints nothing")

