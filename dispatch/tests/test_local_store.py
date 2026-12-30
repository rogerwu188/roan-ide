"""Self-hosted transfers use the real HTTP handlers, an isolated DB and an optional loopback S3."""
import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from fake_s3 import FakeS3
from server import attach, attachment_store, local_store, work_snapshot
from test_cont_quota_acceptance import rt, submit, report_limit  # noqa: F401
from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from test_work_snapshot import claim, request

BASE = "https://files.example.org"


def self_managed(monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_SITE_MODE", "self")
    # These small transfers must not require the production 2 GiB reserve on the test volume.
    monkeypatch.setenv("AGENT_RUNTIME_LOCAL_RESERVE_MB", "64")


@pytest.fixture
def disk(runtime, monkeypatch, tmp_path):
    s, c = runtime
    self_managed(monkeypatch)
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "pool-self")
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "files.example.org")
    monkeypatch.setenv("AGENT_RUNTIME_LOCAL_DIR", str(tmp_path / "objects"))
    monkeypatch.setenv("AGENT_RUNTIME_S3_CREDS", str(tmp_path / "absent"))
    monkeypatch.setattr(s, "_storage", None)
    return s, c


def body(data, name="图 1.txt", mime="text/plain"):
    return dict(name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest(), mime=mime)


def register(c, data, auth=ADMIN, **kw):
    r = c.post("/v1/attachments", headers=auth | {"Origin": BASE, "Host": "files.example.org"}, json=body(data, **kw))
    assert r.status_code == 201, r.text
    return r.json()


def complete(c, a, parts=None):
    r = c.post(f"/v1/attachments/{a['id']}/complete", headers=ADMIN, json=dict(parts=parts))
    assert r.status_code == 200, r.text
    return r.json()


def links(s, a):
    return s.attach_view(s.db.one("SELECT * FROM attachments WHERE id=?", a["id"]), 600)


def test_upload_download_delete_and_scope(disk, monkeypatch):
    s, c = disk
    cfg = c.get("/v1/settings/attachments", headers=ADMIN).json()
    assert cfg["storage"] == "local" and cfg["available_bytes"] > 0
    data = "这是文本".encode()
    a, other = register(c, data), register(c, b"other")
    url = a["upload"]["url"]
    assert url.startswith(BASE + local_store.ROUTE) and a["name"] not in url and a["key"] not in url
    assert c.get(url).status_code == 403
    assert c.put(url.replace(a["id"], other["id"]), content=data).status_code == 403
    assert c.put(url + "&sig=bad", content=data).status_code == 403
    assert c.put(url + "&download=1", content=data).status_code == 403
    assert c.put(url, content=b"short").status_code == 400
    assert c.put(url, content=b"x" * len(data)).status_code == 400
    assert c.put(url, content=data).status_code == 200
    complete(c, a)
    assert c.put(url, content=data).status_code == 403
    view = links(s, a)
    preview = c.get(view["url"])
    assert preview.content == data and preview.headers["content-type"].startswith("text/plain")
    assert "sandbox" in preview.headers["content-security-policy"]
    download = c.get(view["download_url"])
    assert download.content == data and download.headers["content-disposition"].startswith("attachment;")
    assert "%E5%9B%BE%201.txt" in download.headers["content-disposition"]
    assert c.get(view["url"] + "&download=1").status_code == 403
    assert c.get(view["url"].replace("sig=", "sig=0")).status_code == 403
    assert c.get(urlsplit(view["url"]).path).status_code == 403
    expired = s.storage().presign("GET", a["key"], 1, at=datetime.now(timezone.utc) - timedelta(seconds=30))
    assert c.get(expired).status_code == 403
    assert c.delete("/v1/attachments/" + a["id"], headers=ADMIN).status_code == 200
    assert c.get(view["url"]).status_code == 403 and s.storage().head_size(a["key"]) is None
    assert c.delete("/v1/attachments/" + other["id"], headers=ADMIN).is_success
    assert c.put(other["upload"]["url"], content=b"other").status_code == 403


def test_owner_and_range_resume(disk, monkeypatch):
    s, c = disk
    monkeypatch.setattr(attach, "PART_SIZE", 4)
    member = login(s, c, "member", [])
    other = register(c, b"private", auth=member)
    private = "/v1/attachments/" + other["id"]
    assert c.post(private + "/parts", json={"numbers": [1]}, headers=ADMIN).status_code == 403
    assert c.delete(private, headers=ADMIN).status_code == 403
    data = b"abcdefghij"
    a = register(c, data, mime="video/mp4")
    assert a["upload"]["resumable"]
    path = "/v1/attachments/" + a["id"]
    def plan():
        return c.post(path + "/parts", headers=ADMIN, json={"numbers": [1, 2, 3]}).json()
    urls = plan()["urls"]
    assert c.put(urls["1"].replace("partNumber=1", "partNumber=2"), content=data[:4]).status_code == 403
    assert c.put(urls["1"], content=b"12345").status_code == 400
    tag = c.put(urls["1"], content=data[:4]).headers["etag"]
    s.db.conn.close()
    s.db = s.DB(s.db.path)
    renewed = plan()
    assert renewed["received"] == {"1": tag}
    parts = [dict(n=1, etag=tag)]
    for n in [3, 2]:
        r = c.put(renewed["urls"][str(n)], content=data[4*(n-1):4*n])
        parts.append(dict(n=n, etag=r.headers["etag"]))
    assert c.post(path + "/complete", headers=ADMIN, json=dict(parts=parts[:-1])).status_code == 400
    assert c.post(path + "/complete", headers=ADMIN, json=dict(parts=[dict(n=i, etag="x") for i in range(1,4)])).is_error
    complete(c, a, parts)
    assert c.put(urls["1"], content=b"aaaa").status_code == 403
    view = links(s, a)
    assert c.get(view["url"]).content == data
    r = c.get(view["url"], headers={"Range": "bytes=3-8"})
    assert r.status_code == 206 and r.content == data[3:9] and r.headers["content-range"] == "bytes 3-8/10"
    assert c.get(view["url"], headers={"Range": "bytes=-3"}).content == data[-3:]
    assert c.get(view["url"], headers={"Range": "bytes=10-"}).status_code == 416
    assert s.input_prep.read(s.refs, s.storage(), a, 1, 7) == data[1:7]
    assert b"".join(s.refs.chunks(s.storage(), a)) == data
    s.db.run("UPDATE attachments SET expires_at=?", s.now(-1))
    assert c.get(view["url"]).status_code == 403
    assert s.reap_attachments() == 2
    assert not s.storage().folder(a["key"]).exists()


def test_disk_pressure_and_interrupted_upload(disk, monkeypatch):
    s, c = disk
    data = b"hello"
    a = register(c, data)
    free = s.storage().reserve + 8192
    monkeypatch.setattr(local_store.shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
    assert c.get("/v1/projects", headers=ADMIN).json()["storage_low"]
    r = c.post("/v1/attachments", headers=ADMIN, json=body(b"x" * 8193))
    assert r.status_code == 507 and r.json()["error_code"] == local_store.LOW
    assert s.db.one("SELECT count(*) n FROM attachments")["n"] == 1
    free = s.storage().reserve - 1
    assert c.put(a["upload"]["url"], content=data).status_code == 507
    assert s.storage().head_size(a["key"]) is None
    free += 100000
    assert c.put(a["upload"]["url"], content=data).is_success
    complete(c, a)
    free = 0
    assert c.get(links(s, a)["url"]).content == data
    assert c.delete("/v1/attachments/" + a["id"], headers=ADMIN).is_success


def test_local_and_s3_switch_both_ways(disk, tmp_path, monkeypatch):
    s, c = disk
    fake = FakeS3("AKLOCAL000001", "dummy-storage-key", bucket="customer-files")
    try:
        creds = tmp_path / "s3.env"
        creds.write_text(f"AccessKey: {fake.access}\nSecretKey: {fake.secret}\n")
        monkeypatch.setenv("AGENT_RUNTIME_S3_CREDS", str(creds))
        monkeypatch.setenv("AGENT_RUNTIME_S3_ENDPOINT", fake.endpoint)
        a = register(c, b"local")
        assert c.put(a["upload"]["url"], content=b"local").is_success
        complete(c, a)
        monkeypatch.setenv(attachment_store.SWITCH, "s3")
        # Missing customer settings must never silently select a hosted bucket.
        settings = c.get("/v1/settings/attachments", headers=ADMIN).json()
        assert settings["storage_error"] == "STORAGE_CONFIG" and "storage" not in settings
        rejected = c.post("/v1/attachments", headers=ADMIN, json=body(b"remote"))
        assert rejected.status_code == 503 and rejected.json()["error_code"] == "STORAGE_CONFIG"
        assert not fake.log
        monkeypatch.setenv("AGENT_RUNTIME_S3_BUCKET", fake.bucket)
        assert fake.bucket in c.get("/v1/settings/attachments", headers=ADMIN).json()["storage"]
        b = register(c, b"remote")
        assert httpx.put(b["upload"]["url"], content=b"remote").is_success
        complete(c, b)
        for where in ("local", "origin", "local"):
            monkeypatch.setenv(attachment_store.SWITCH, where)
            assert c.get(links(s, a)["url"]).content == b"local"
            assert httpx.get(links(s, b)["url"]).content == b"remote"
        assert c.delete("/v1/attachments/" + b["id"], headers=ADMIN).is_success
        assert not fake.objects
        monkeypatch.setenv(attachment_store.SWITCH, "s3")
        assert c.delete("/v1/attachments/" + a["id"], headers=ADMIN).is_success
        assert s.storage_at("local").head_size(a["key"]) is None
    finally:
        fake.close()


def test_untrusted_content_and_output(disk):
    s, c = disk
    tid = submit(c, ADMIN, prompt="generate report")
    data = b"<script>alert(1)</script>"
    a = s.new_attachment(tid, "output", s.AttachIn(**body(data, "a.html", "text/html")), "worker")
    assert c.put(a["upload"]["url"], content=data).is_success
    s.finish_upload(s.uploading(a["id"], tid), None)
    view = links(s, a)
    assert c.get(view["url"]).headers["content-type"] == "application/octet-stream"
    route = f"/v1/tasks/{tid}/outputs/{a['id']}/download"
    assert c.get(route).status_code == 401
    r = c.get(route, headers=ADMIN)
    assert r.content == data and "attachment" in r.headers["content-disposition"]
    assert r.headers["content-disposition"] == "attachment; filename*=UTF-8''a.html"
    assert r.headers["content-length"] == str(len(data))
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]
    assert "no-store" in r.headers["cache-control"]


def test_work_archive_and_lease_recheck(rt, monkeypatch):
    s, c, key = rt
    self_managed(monkeypatch)
    tid = submit(c, key, prompt="keep this progress")
    first = claim(c, "one:w")
    data = b"progress"
    sha = hashlib.sha256(data).hexdigest()
    plan = request(c, first, "one:w", "prepare", sha256=sha, tree=sha, size=len(data)).json()
    assert c.put(plan["url"], content=data).is_success
    assert request(c, first, "one:w", "commit", id=plan["id"]).is_success
    assert c.put(plan["url"], content=data).status_code == 403
    assert c.get(plan["url"]).status_code == 403
    report_limit(c, tid)
    nxt = claim(c, "two:w")
    monkeypatch.setenv(attachment_store.SWITCH, "s3")
    assert request(c, first, "one:w", "download", id=plan["id"]).status_code == 409
    assert request(c, nxt, "two:w", "download", id=plan["id"]).content == data
    s.db.run("UPDATE tasks SET status='succeeded' WHERE id=?", tid)
    work_snapshot.reap(s)
    assert not work_snapshot.current(s.db, tid)


def test_no_local_backend_on_hosted(runtime, monkeypatch):
    s, c = runtime
    monkeypatch.setenv(attachment_store.SWITCH, "local")
    assert attachment_store.destination(s.db) == "origin"
    assert c.get(local_store.ROUTE + "a_" + "a"*16).status_code == 404


def test_expiry_cleans_unfinished_parts_and_private_key(disk, monkeypatch):
    s, c = disk
    monkeypatch.setattr(attach, "PART_SIZE", 4)
    a = register(c, b"abcd123")
    store = s.storage()
    assert (store.root / ".signing-key").stat().st_mode & 0o777 == 0o600
    url = c.post(f"/v1/attachments/{a['id']}/parts", headers=ADMIN, json={"numbers": [2]}).json()["urls"]["2"]
    assert c.put(url, content=b"123").is_success
    s.db.run("UPDATE attachments SET expires_at=? WHERE id=?", s.now(-10), a["id"])
    assert c.put(url, content=b"123").status_code == 403
    assert s.reap_attachments() == 1 and not store.folder(a["key"]).exists()


def test_disk_pressure_during_write_and_path_isolation(disk, monkeypatch, tmp_path):
    s, c = disk
    data = b"123456"
    a = register(c, data)
    store = s.storage()
    folder = store.folder(a["key"])
    outside = tmp_path / "other"
    outside.mkdir(mode=0o700)
    folder.symlink_to(outside)
    assert c.put(a["upload"]["url"], content=data).is_error and not list(outside.iterdir())
    folder.unlink()
    monkeypatch.setattr(local_store, "BLOCK", 3)
    checks = iter((64000, 64000, 0))
    monkeypatch.setattr(local_store.Local, "available", lambda self: next(checks))
    assert c.put(a["upload"]["url"], content=data).status_code == 507
    assert not list(folder.iterdir())


@pytest.mark.page_words
def test_page_retries_only_missing_parts():
    import subprocess
    from pathlib import Path
    page = (Path(local_store.__file__).parent / "static/admin.html").read_text()
    js = page[page.index("  async function uploadOne("):page.index("  async function removeFile(")]
    subprocess.run(["node", "-"], input="""
        const assert = require("node:assert/strict"), $t = () => "", accountEpoch = 1, msgDraft = {};
        const renderFiles = () => {}, sha256File = async () => "digest", puts = [], received = {};
        let attempts = 0, created = 0, completed = [];
        const api = async (path, o) => {
          if (path === "/v1/attachments") {
            created++;
            return {id:"a", task_id:"t", upload:{resumable:true, multipart:true, parts:2, part_size:2}};
          }
          if (path.endsWith("/complete")) { completed = o.body.parts; return; }
          return {urls: {1:1,2:2}, received};
        };
        const putXhr = async (n, data) => {
          puts.push(n);
          if (n === 2 && attempts++ === 0) throw Error("broken network");
          return received[n] = data;
        };
        """ + js + """
        (async () => {
          const f = {file: {size:4, slice:(i,j) => "abcd".slice(i,j)}};
          await assert.rejects(uploadOne(f), /broken network/);
          await uploadOne(f);
          assert.equal(created, 1);
          assert.deepEqual(puts, [1,2,2]);
          assert.deepEqual(completed, [{n:1,etag:"ab"},{n:2,etag:"cd"}]);
        })().catch(e => { console.error(e); process.exitCode = 1; });
        """, check=True, text=True, timeout=20)


def test_worker_reuses_receipts_after_lost_response(disk, monkeypatch):
    s, c = disk
    monkeypatch.setattr(attach, "PART_SIZE", 4)
    tid = submit(c, ADMIN, prompt="report")
    data = b"abcdefgh"
    meta = s.WorkerAttachIn(worker_id="one", attempt=1, leased_at=s.now(-100),
                            upload_nonce="a" * 32, **body(data))
    a = s.new_attachment(tid, "output", meta, "one")
    row = s.uploading(a["id"], tid)
    urls = s.part_urls(row, [1, 2])["urls"]
    tag = c.put(urls["1"], content=data[:4]).headers["etag"]
    retry = s.new_attachment(tid, "output", meta, "one")
    assert retry["id"] == a["id"] and retry["upload"]["received"] == {1: tag}
    last = c.put(urls["2"], content=data[4:]).headers["etag"]
    s.storage().complete_multipart(a["key"], row["upload_id"], [(1, tag), (2, last)])
    # Simulate a restart after rename, before the database marked the output ready.
    assert s.part_urls(row, [1, 2])["received"] == {"1": tag, "2": last}
    s.finish_upload(row, [dict(n=1, etag=tag), dict(n=2, etag=last)])
    assert c.get(links(s, a)["url"]).content == data
