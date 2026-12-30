"""D23.2/D23.4: top-level outputs + verification on status / result / finished receipts, and the web output
download route.

Synthetic data only: an isolated SQLite file, in-process HTTP and MCP calls, a local fake S3 with made-up
keys, synthetic members and client keys. No real worker, model, storage, credential or site. Signed download
links are never printed; assertions only compare their shape, origin and expiry.
"""
import hashlib
import json
import sys
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_s3 import FakeS3  # noqa: E402

from server import verification  # noqa: E402

ADMIN = {"Authorization": "Bearer admin-d23"}
WORKER = {"Authorization": "Bearer worker-d23"}
ONE = "one:w"
ACCESS, SECRET = "AKSYNTHETICD23000001", "synthetic/d23+secret-0000000"
MCP_H = {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def rt(tmp_path, monkeypatch):
    fake = FakeS3(ACCESS, SECRET)
    creds = tmp_path / "s3.env"
    creds.write_text(f"- AccessKey: {ACCESS}\n- SecretKey: {SECRET}\n")
    env = {"AGENT_RUNTIME_ENV_FILE": str(tmp_path / "none"), "AGENT_RUNTIME_API_KEY": "admin-d23",
           "AGENT_RUNTIME_WORKER_TOKEN": "worker-d23", "AGENT_RUNTIME_DB": str(tmp_path / "test.db"),
           "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1", "AGENT_RUNTIME_S3_ENDPOINT": fake.endpoint,
           "AGENT_RUNTIME_S3_CREDS": str(creds), "AGENT_RUNTIME_PROJECT": "testproj"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    from server import app as s
    monkeypatch.setattr(s, "_storage", None)
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")), raising=False)
    c = TestClient(s.app)
    assert c.post("/w/register", headers=WORKER, json=dict(host="one", name="w", max_concurrency=2,
                  adapters=["claude_code", "codex"], features=["attachments"])).is_success
    try:
        yield SimpleNamespace(s=s, c=c, fake=fake, tmp_path=tmp_path, m=monkeypatch)
    finally:
        c.close()
        s.db.conn.close()
        fake.close()


def admin_name():
    return sys.modules["server.app"].ADMIN_SUBMITTER


def submit(c, headers=ADMIN, **kw):
    if headers is ADMIN:
        kw.setdefault("submitter", admin_name())
    r = c.post("/v1/tasks", headers=headers, json={"prompt": "job", "adapter": "claude_code", **kw})
    assert r.is_success, r.text
    return r.json()["id"]


def lease(c, tid):
    task = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": ONE}).json()["task"]
    assert task["id"] == tid
    return task


def complete(c, tid, status="succeeded", **extra):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(worker_id=ONE, status=status, **extra))
    assert r.is_success, r.text


def upload_output(c, tid, name, data, mime, finish=True):
    body = dict(worker_id=ONE, name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest(), mime=mime)
    r = c.post(f"/w/tasks/{tid}/attachments", headers=WORKER, json=body)
    assert r.status_code == 201, r.text
    a = r.json()
    if finish:
        assert httpx.put(a["upload"]["url"], content=data, headers=a["upload"]["headers"]).status_code == 200
        assert c.post(f"/w/tasks/{tid}/attachments/{a['id']}/complete", headers=WORKER,
                      json={"worker_id": ONE}).is_success
    return a["id"]


def detail(c, tid, headers=ADMIN):
    r = c.get(f"/v1/tasks/{tid}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def result(c, tid, headers=ADMIN):
    r = c.get(f"/v1/tasks/{tid}/result", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def events(c, headers=ADMIN, **params):
    r = c.get("/v1/events", headers=headers, params=params)
    assert r.status_code == 200, r.text
    return r.json()["events"]


def member(s, c, email, projects):
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role="member", invite=False, projects=projects))
    assert r.status_code == 201, r.text
    token = email.split("@")[0]
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(token), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + token, "X-AR-Session": "1"}


def client_key(c, name, project=None):
    r = c.post("/v1/clients", headers=ADMIN, json={"name": name} | ({"project": project} if project else {}))
    assert r.status_code == 201, r.text
    return r.json(), {"Authorization": "Bearer " + r.json()["key"]}


@contextmanager
def mcp_client(s, headers=ADMIN):
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as client:
        def call(name, **args):
            r = client.post("/mcp", headers=MCP_H | headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": name, "arguments": args}})
            assert r.status_code == 200, r.status_code
            res = r.json()["result"]
            text = "".join(x.get("text", "") for x in res.get("content", []))
            assert not res.get("isError"), text
            return res.get("structuredContent") or json.loads(text)
        yield call


class FakeStream:
    """A storage response double: proves the route streams (content/read would fail) and lets tests shape errors."""
    def __init__(self, status=200, headers=None, chunks=(), fail_content=True):
        self.status_code = status
        self.headers = httpx.Headers(headers or {})
        self._chunks = list(chunks)
        self.fail_content = fail_content

    @property
    def content(self):
        if self.fail_content:
            raise AssertionError("the whole file must not be read into memory")
        return b"".join(self._chunks)

    def iter_bytes(self, size=65536):
        yield from self._chunks


def patch_stream(monkeypatch, s, response, seen=None):
    calls = seen if seen is not None else []

    @contextmanager
    def fake(method, url, **kwargs):
        calls.append((method, url, kwargs))
        yield response
    monkeypatch.setattr(s.httpx, "stream", fake)
    return calls


def test_verification_normalization_boundaries():
    ok = {"version": 1, "passed": 3, "failed": 0, "blocked": 0}
    assert verification.from_result({"test_evidence": ok}) == {
        "state": "passed", "reason": "reported", "passed": 3, "failed": 0}
    # failed wins over passed and blocked
    assert verification.from_result({"test_evidence": {"version": 1, "passed": 7, "failed": 2, "blocked": 1}}) == {
        "state": "failed", "reason": "reported", "passed": 7, "failed": 2}
    assert verification.from_result({"test_evidence": {"version": 1, "passed": 0, "failed": 1, "blocked": 0}})["state"] == "failed"
    # blocked without a failure is conservatively not tested / incomplete
    assert verification.from_result({"test_evidence": {"version": 1, "passed": 4, "failed": 0, "blocked": 2}}) == {
        "state": "not_tested", "reason": "reported", "passed": 4, "failed": 0}
    assert verification.from_result({"test_evidence": {"version": 1, "passed": 0, "failed": 0, "blocked": 1}})["state"] == "not_tested"
    # reported, but nothing passed and nothing failed
    assert verification.from_result({"test_evidence": {"version": 1, "passed": 0, "failed": 0, "blocked": 0}}) == {
        "state": "not_tested", "reason": "reported", "passed": 0, "failed": 0}
    # legacy: denied Bash without a positive record is not_tested/denied
    assert verification.from_result({"denied": ["Bash"]}) == {
        "state": "not_tested", "reason": "denied", "passed": 0, "failed": 0}
    assert verification.from_result({"denied": ["Read", "Bash"]})["reason"] == "denied"
    # legacy: other denied tools, no evidence, missing or odd results are unknown/no_evidence
    for bad in ({"denied": ["write_file"]}, {"denied": []}, {}, None, "text", [], 7,
                {"denied": "Bash"}, {"denied": [True]}):
        assert verification.from_result(bad) == {
            "state": "unknown", "reason": "no_evidence", "passed": 0, "failed": 0}
    # type boundaries: bool, negative, float, string, null, missing keys, other version, huge
    bad_evidence = [
        {"version": 1, "passed": True, "failed": 0, "blocked": 0},
        {"version": 1, "passed": 1, "failed": False, "blocked": 0},
        {"version": True, "passed": 1, "failed": 0, "blocked": 0},
        {"version": 1.0, "passed": 1, "failed": 0, "blocked": 0},
        {"version": "1", "passed": 1, "failed": 0, "blocked": 0},
        {"version": 2, "passed": 1, "failed": 0, "blocked": 0},
        {"version": 1, "passed": -1, "failed": 0, "blocked": 0},
        {"version": 1, "passed": 1, "failed": -1, "blocked": 0},
        {"version": 1, "passed": 1, "failed": 0, "blocked": -1},
        {"version": 1, "passed": 1.0, "failed": 0, "blocked": 0},
        {"version": 1, "passed": "1", "failed": 0, "blocked": 0},
        {"version": 1, "passed": None, "failed": 0, "blocked": 0},
        {"version": 1, "passed": 1, "failed": 0},
        {"version": 1, "passed": 2 ** 63, "failed": 0, "blocked": 0},
    ]
    for ev in bad_evidence:
        assert verification.from_result({"test_evidence": ev})["reason"] == "no_evidence", ev
    # non-dict evidence is ignored
    for ev in ([1, 0, 0], "reported", 1, None):
        assert verification.from_result({"test_evidence": ev})["reason"] == "no_evidence", ev
    # extra unknown keys do not invalidate a well-typed report
    assert verification.from_result({"test_evidence": {"version": 1, "passed": 1, "failed": 0, "blocked": 0,
                                                        "note": "x"}})["state"] == "passed"
    # invalid evidence falls back to legacy denied
    assert verification.from_result({"test_evidence": {"version": 1, "passed": "9", "failed": 0, "blocked": 0},
                                     "denied": ["Bash"]})["reason"] == "denied"
    # 64-bit boundary is accepted
    assert verification.from_result({"test_evidence": {"version": 1, "passed": 2 ** 63 - 1, "failed": 0,
                                                        "blocked": 0}})["passed"] == 2 ** 63 - 1


def test_top_level_outputs_and_verification_http_and_mcp(rt):
    s, c, fake = rt.s, rt.c, rt.fake
    tid = submit(c)
    lease(c, tid)
    txt, html = b"hello output", b"<html><script>alert(1)</script></html>"
    a1 = upload_output(c, tid, "report.txt", txt, "text/plain")
    a2 = upload_output(c, tid, "page.html", html, "text/html")
    complete(c, tid, result={"final_text": "done", "exit_code": 0, "outputs": ["report.txt", "page.html"],
                             "test_evidence": {"version": 1, "passed": 5, "failed": 0, "blocked": 0}})
    expected_v = {"state": "passed", "reason": "reported", "passed": 5, "failed": 0}
    for getter in (lambda: detail(c, tid), lambda: result(c, tid)):
        body = getter()
        assert body["verification"] == expected_v
        outs = {o["name"]: o for o in body["outputs"]}
        assert set(outs) == {"report.txt", "page.html"}
        for o, data, mime in ((outs["report.txt"], txt, "text/plain"), (outs["page.html"], html, "text/html")):
            assert (o["id"], o["size"], o["mime"], o["status"], o["status_text"]) == (
                {"report.txt": a1, "page.html": a2}[o["name"]], len(data), mime, "ready", "可下载")
            assert o["download_url"] and o["url_expires_at"]
            assert not ({"key", "url", "task_id"} & set(o))
            got = httpx.get(o["download_url"])
            assert got.status_code == 200 and got.content == data
    # the detail API keeps its old attachments list beside the new top-level outputs
    d = detail(c, tid)
    assert {a["role"] for a in d["attachments"]} == {"output"}
    # result keeps its old fields and delivery
    r = result(c, tid)
    assert r["delivery"] == "delivered" or r["delivery"] in ("pending", "recovered", "missing", "expired", None)
    with mcp_client(s) as call:
        st = call("get_task_status", task_id=tid)
        rs = call("get_task_result", task_id=tid)
    assert st["verification"] == expected_v and rs["verification"] == expected_v
    assert [o["name"] for o in st["outputs"]] == [o["name"] for o in r["outputs"]]
    assert [o["name"] for o in rs["outputs"]] == [o["name"] for o in r["outputs"]]
    assert all(o["status"] == "ready" and o["download_url"] for o in rs["outputs"])


def test_verification_failed_blocked_legacy_and_inbox(rt):
    s, c = rt.s, rt.c
    cases = [
        ({"test_evidence": {"version": 1, "passed": 2, "failed": 1, "blocked": 0}},
         {"state": "failed", "reason": "reported", "passed": 2, "failed": 1}),
        ({"test_evidence": {"version": 1, "passed": 3, "failed": 0, "blocked": 2}},
         {"state": "not_tested", "reason": "reported", "passed": 3, "failed": 0}),
        ({"test_evidence": {"version": 1, "passed": 0, "failed": 0, "blocked": 0}},
         {"state": "not_tested", "reason": "reported", "passed": 0, "failed": 0}),
        ({"test_evidence": {"version": 1, "passed": True, "failed": 0, "blocked": 0}, "denied": ["Bash"]},
         {"state": "not_tested", "reason": "denied", "passed": 0, "failed": 0}),
        ({"test_evidence": {"version": 2, "passed": 1, "failed": 0, "blocked": 0}},
         {"state": "unknown", "reason": "no_evidence", "passed": 0, "failed": 0}),
        ({"denied": ["Bash"]}, {"state": "not_tested", "reason": "denied", "passed": 0, "failed": 0}),
        ({"denied": ["write_file"]}, {"state": "unknown", "reason": "no_evidence", "passed": 0, "failed": 0}),
        ({"final_text": "no evidence"}, {"state": "unknown", "reason": "no_evidence", "passed": 0, "failed": 0}),
    ]
    for res, expected in cases:
        tid = submit(c)
        lease(c, tid)
        complete(c, tid, result=res)
        assert detail(c, tid)["verification"] == expected, res
        assert result(c, tid)["verification"] == expected, res
        # finished receipt carries the same top-level verification
        fin = [e for e in events(c) if e["task_id"] == tid and e["type"] == "finished"]
        assert len(fin) == 1 and fin[0]["verification"] == expected and fin[0]["outputs"] == []
    # a failed task's finished receipt carries the same top-level fields (failed wins)
    tid = submit(c)
    lease(c, tid)
    complete(c, tid, status="failed", error_code="AGENT_FAILED", error_msg="boom",
             result={"test_evidence": {"version": 1, "passed": 1, "failed": 2, "blocked": 0}})
    want_failed = {"state": "failed", "reason": "reported", "passed": 1, "failed": 2}
    assert detail(c, tid)["verification"] == want_failed and result(c, tid)["verification"] == want_failed
    fin = [e for e in events(c) if e["task_id"] == tid and e["type"] == "finished"][0]
    assert fin["status"] == "failed" and fin["verification"] == want_failed and fin["outputs"] == []
    # string-typed evidence / denied (JSON inside a JSON string) is never upgraded to a positive record
    tid = submit(c)
    lease(c, tid)
    complete(c, tid, result={"test_evidence": json.dumps({"version": 1, "passed": 5, "failed": 0, "blocked": 0}),
                             "denied": json.dumps(["Bash"])})
    want = {"state": "unknown", "reason": "no_evidence", "passed": 0, "failed": 0}
    assert detail(c, tid)["verification"] == want and result(c, tid)["verification"] == want
    fin = [e for e in events(c) if e["task_id"] == tid and e["type"] == "finished"][0]
    assert fin["verification"] == want
    # an old finished receipt without any result row still answers unknown/no_evidence
    tid = submit(c)
    lease(c, tid)
    complete(c, tid)
    s.db.run("UPDATE tasks SET result=NULL WHERE id=?", tid)
    assert result(c, tid)["verification"] == {"state": "unknown", "reason": "no_evidence", "passed": 0, "failed": 0}
    # inbox ticket: old result shape (no outputs key), verification present, no crash
    t = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "hi", "kind": "inbox", "target": "desk",
                                                   "submitter": admin_name()}).json()
    r = result(c, t["id"])
    assert "outputs" not in r and r["verification"] == {"state": "unknown", "reason": "no_evidence",
                                                        "passed": 0, "failed": 0}
    d = detail(c, t["id"])
    assert "outputs" not in d and d["verification"]["state"] == "unknown"
    # done ticket finished receipt gets outputs [] and verification
    assert c.post(f"/v1/tasks/{t['id']}/done", headers=ADMIN, json={"receipt": "ok"}).is_success
    fin = [e for e in events(c) if e["task_id"] == t["id"] and e["type"] == "finished"]
    assert len(fin) == 1 and fin[0]["outputs"] == [] and fin[0]["verification"]["state"] == "unknown"


def test_list_events_finished_outputs_verification_and_no_persisted_links(rt):
    s, c, fake = rt.s, rt.c, rt.fake
    tid = submit(c)
    lease(c, tid)
    data = b"the artifact"
    aid = upload_output(c, tid, "out.txt", data, "text/plain")
    complete(c, tid, result={"final_text": "done", "test_evidence": {"version": 1, "passed": 2, "failed": 0, "blocked": 0}})
    ev = events(c)
    accepted = [e for e in ev if e["task_id"] == tid and e["type"] == "accepted"]
    fin = [e for e in ev if e["task_id"] == tid and e["type"] == "finished"]
    assert len(accepted) == 1 and "outputs" not in accepted[0] and "verification" not in accepted[0]
    assert len(fin) == 1
    f = fin[0]
    assert f["verification"] == {"state": "passed", "reason": "reported", "passed": 2, "failed": 0}
    assert [o["id"] for o in f["outputs"]] == [aid]
    o = f["outputs"][0]
    assert (o["name"], o["size"], o["mime"], o["status"], o["status_text"]) == ("out.txt", len(data), "text/plain",
                                                                                 "ready", "可下载")
    assert "X-Amz-Signature=" in o["download_url"]
    assert httpx.get(o["download_url"]).content == data
    # signed links are never persisted into receipts, tasks or events
    row = s.db.one("SELECT payload FROM receipts WHERE task_id=? AND type='finished'", tid)
    stored = row["payload"]
    assert "download_url" not in stored and "X-Amz-Signature" not in stored and "outputs" not in stored
    for table, col in (("tasks", "result"), ("events", "payload")):
        rows = s.db.all(f"SELECT {col} v FROM {table} WHERE " + ("id=?" if table == "tasks" else "task_id=?"), tid)
        assert all("X-Amz-Signature" not in (r["v"] or "") for r in rows)
    # re-reading (since=0) gives the same shape again with fresh links
    again = [e for e in events(c, since="0") if e["task_id"] == tid and e["type"] == "finished"][0]
    assert again["verification"] == f["verification"] and again["outputs"][0]["id"] == aid
    # MCP list_events returns the same finished event
    with mcp_client(s) as call:
        page = call("list_events", since="0")
    mfin = [e for e in page["events"] if e["task_id"] == tid and e["type"] == "finished"][0]
    assert mfin["verification"] == f["verification"]
    assert [o["id"] for o in mfin["outputs"]] == [aid] and "X-Amz-Signature=" in mfin["outputs"][0]["download_url"]


def test_list_events_survives_storage_failure(rt):
    s, c, fake = rt.s, rt.c, rt.fake
    tid = submit(c)
    lease(c, tid)
    upload_output(c, tid, "a.txt", b"aaa", "text/plain")
    complete(c, tid, result={"test_evidence": {"version": 1, "passed": 1, "failed": 0, "blocked": 0}})
    # storage refuses / is not ready: list_events still answers, no link, code instead
    rt.m.setattr(s, "storage", lambda: (_ for _ in ()).throw(s.HTTPException(503, {"error_code": "STORAGE_NOT_READY"})))
    f = [e for e in events(c) if e["task_id"] == tid and e["type"] == "finished"][0]
    assert f["verification"]["state"] == "passed"
    assert len(f["outputs"]) == 1
    o = f["outputs"][0]
    assert (o["status"], o["error_code"]) == ("unavailable", "STORAGE_NOT_READY")
    assert "download_url" not in o and "X-Amz-Signature" not in json.dumps(f)
    # a raw storage error (not HTTPException) is contained as well
    rt.m.setattr(s, "storage", lambda: (_ for _ in ()).throw(s.attach.StorageError("STORAGE_UNREACHABLE")))
    f = [e for e in events(c) if e["task_id"] == tid and e["type"] == "finished"][0]
    assert f["verification"]["state"] == "passed" and len(f["outputs"]) == 1
    assert "download_url" not in f["outputs"][0]


def test_list_events_output_budget_per_page(rt):
    s, c = rt.s, rt.c
    tids = []
    for i in range(22):
        tid = submit(c)
        lease(c, tid)
        upload_output(c, tid, f"f{i}.txt", f"data {i}".encode(), "text/plain")
        complete(c, tid, result={"final_text": "ok"})
        tids.append(tid)
    ev = events(c, limit=1000)
    fins = [e for e in ev if e["type"] == "finished" and e["task_id"] in tids]
    assert len(fins) == 22
    # every authorized finished receipt lists its real outputs (never a fake empty array)
    for i, e in enumerate(fins):
        assert "verification" in e and [o["name"] for o in e["outputs"]] == [f"f{i}.txt"]
        o = e["outputs"][0]
        assert o["status"] == "ready" and o["status_text"] == "可下载"
        assert o["download_path"] == f"/v1/tasks/{e['task_id']}/outputs/{o['id']}/download"
    with_links = [e for e in fins if any(o.get("download_url") for o in e["outputs"])]
    deferred = [e for e in fins if any(o.get("links_deferred") for o in e["outputs"])]
    # the newest 20 receipts get signed links; the older two carry the authenticated relative path
    assert len(with_links) == 20 and [e["task_id"] for e in with_links] == tids[2:]
    assert [e["task_id"] for e in deferred] == tids[:2]
    for i, e in enumerate(deferred):
        o = e["outputs"][0]
        assert "download_url" not in o and "url_expires_at" not in o and o["download_path"]
        assert e["links_deferred"] is True and "get_task_result" in e["links_hint"]
        r = c.get(o["download_path"], headers=ADMIN)
        assert r.status_code == 200 and r.content == f"data {i}".encode()
    for e in with_links:
        assert e["outputs"][0]["download_url"] and not e["outputs"][0].get("links_deferred")
        assert not e.get("links_deferred")


def test_list_events_checks_current_permission(rt):
    s, c = rt.s, rt.c
    for name in ("p1", "p2"):
        assert c.post("/v1/projects", headers=ADMIN, json={"name": name}).status_code == 201
    who = member(s, c, "m1@example.org", ["p1"])
    tid = submit(c, headers=who, project="p1")
    lease(c, tid)
    aid = upload_output(c, tid, "secret.txt", b"p1 only", "text/plain")
    complete(c, tid, result={"test_evidence": {"version": 1, "passed": 1, "failed": 0, "blocked": 0}})
    mine = [e for e in events(c, headers=who) if e["task_id"] == tid and e["type"] == "finished"][0]
    assert mine["outputs"][0]["id"] == aid and "X-Amz-Signature=" in mine["outputs"][0]["download_url"]
    # project access is taken away: the receipt stays readable, but no file or link is produced
    s.db.run("DELETE FROM member_projects WHERE email=? AND pname=?", "m1@example.org", "p1")
    r = c.get("/v1/events", headers=who, params={"since": "0"})
    assert r.status_code == 200
    after = [e for e in r.json()["events"] if e["task_id"] == tid and e["type"] == "finished"][0]
    # revoked access: no outputs and no verification content at all
    assert "outputs" not in after and "verification" not in after and "links_hint" not in after
    assert "X-Amz-Signature" not in r.text and "secret.txt" not in r.text
    # the download route refuses the same caller too
    d = c.get(f"/v1/tasks/{tid}/outputs/{aid}/download", headers=who)
    assert d.status_code in (403, 404) and b"p1 only" not in d.content and "download_url" not in d.text
    # a member of another project sees neither the task nor its files
    other = member(s, c, "m2@example.org", ["p2"])
    assert c.get(f"/v1/tasks/{tid}/outputs/{aid}/download", headers=other).status_code == 404
    # a revoked client key is refused at authentication (401)
    k, kh = client_key(c, "p1-key", "p1")
    s.db.run("UPDATE client_keys SET revoked_at=? WHERE id=?", s.now(), k["id"])
    assert c.get("/v1/events", headers=kh).status_code == 401
    assert c.get(f"/v1/tasks/{tid}/outputs/{aid}/download", headers=kh).status_code == 401


def test_notify_ticket_prompt_is_decorated_at_read_time(rt):
    s, c = rt.s, rt.c
    tid = submit(c, notify="desk")
    lease(c, tid)
    upload_output(c, tid, "a.txt", b"aaa", "text/plain")
    complete(c, tid, result={"test_evidence": {"version": 1, "passed": 1, "failed": 0, "blocked": 0}})
    raw = s.db.one("SELECT prompt FROM tasks WHERE kind='inbox' AND target='desk'")
    assert "download_url" not in raw["prompt"] and "X-Amz-Signature" not in raw["prompt"]
    ticket, = c.get("/v1/inbox/desk", headers=ADMIN).json()["tasks"]
    prompt = json.loads(ticket["prompt"])
    fin = [e for e in events(c) if e["task_id"] == tid and e["type"] == "finished"][0]
    assert prompt["verification"] == fin["verification"]
    assert [o["id"] for o in prompt["outputs"]] == [o["id"] for o in fin["outputs"]]


def _output_route(tid, aid):
    return f"/v1/tasks/{tid}/outputs/{aid}/download"


def test_download_route_streams_outputs_with_safe_headers(rt):
    s, c = rt.s, rt.c
    who = member(s, c, "m1@example.org", ["default"])
    tid = submit(c)
    lease(c, tid)
    txt = b"plain text output"
    html = b"<html><body><script>alert(1)</script></body></html>"
    a_txt = upload_output(c, tid, "报告.txt", txt, "text/plain")
    a_html = upload_output(c, tid, "report.html", html, "text/html")
    complete(c, tid)
    for headers in (who, ADMIN):
        r = c.get(_output_route(tid, a_txt), headers=headers)
        assert r.status_code == 200 and r.content == txt
        assert r.headers["content-disposition"].startswith("attachment;")
        assert "filename*=UTF-8''" in r.headers["content-disposition"]
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["content-length"] == str(len(txt))
        assert "no-store" in r.headers["cache-control"]
        assert r.headers["content-type"].startswith("text/plain")
    r = c.get(_output_route(tid, a_html), headers=who)
    assert r.status_code == 200 and r.content == html
    assert r.headers["content-disposition"].startswith("attachment;")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "text/html" not in r.headers["content-type"]
    assert r.headers["content-type"].startswith("application/octet-stream")
    assert "sandbox" in r.headers["content-security-policy"]
    # no authentication -> 401 JSON, never the file or an HTML login page
    r = c.get(_output_route(tid, a_txt))
    assert r.status_code == 401 and r.json()["detail"]["error_code"] == "UNAUTHORIZED" and b"plain text" not in r.content
    # input files and other tasks' attachments are never outputs
    inp = b"input only"
    body = dict(name="in.txt", size=len(inp), sha256=hashlib.sha256(inp).hexdigest())
    a = c.post("/v1/attachments", headers=ADMIN, json=body).json()
    assert httpx.put(a["upload"]["url"], content=inp, headers=a["upload"]["headers"]).status_code == 200
    assert c.post(f"/v1/attachments/{a['id']}/complete", headers=ADMIN, json={}).is_success
    tid2 = submit(c, attachments=[a["id"]])
    lease(c, tid2)
    complete(c, tid2)
    for path in (_output_route(tid, a["id"]), _output_route(tid2, a["id"]), _output_route(tid, "a_" + "0" * 16),
                 _output_route("t_" + "0" * 16, a_txt)):
        r = c.get(path, headers=ADMIN)
        assert r.status_code == 404 and r.json()["detail"]["error_code"] == "NOT_FOUND", (path, r.status_code, r.text)
        assert b"input only" not in r.content and txt not in r.content
    # another project's member cannot reach it
    assert c.post("/v1/projects", headers=ADMIN, json={"name": "p2"}).status_code == 201
    other = member(s, c, "m2@example.org", ["p2"])
    assert c.get(_output_route(tid, a_txt), headers=other).status_code == 404


def test_download_route_state_errors(rt):
    s, c, fake = rt.s, rt.c, rt.fake
    tid = submit(c)
    lease(c, tid)
    ok = upload_output(c, tid, "ok.txt", b"fine", "text/plain")
    up = upload_output(c, tid, "up.txt", b"half", "text/plain", finish=False)
    failed = upload_output(c, tid, "bad.txt", b"bad", "text/plain")
    s.db.run("UPDATE attachments SET status='failed' WHERE id=?", failed)
    # while running: an unfinished upload is 409 with retry advice
    r = c.get(_output_route(tid, up), headers=ADMIN)
    assert r.status_code == 409 and r.json()["detail"]["error_code"] == "OUTPUT_UPLOADING"
    assert "重试" in r.json()["detail"]["error_msg"] or "稍后" in r.json()["detail"]["error_msg"]
    r = c.get(_output_route(tid, failed), headers=ADMIN)
    assert r.status_code == 409 and r.json()["detail"]["error_code"] == "OUTPUT_UPLOAD_FAILED"
    # expired and deleted rows are gone (410)
    s.db.run("UPDATE attachments SET expires_at=? WHERE id=?", s.now(-60), ok)
    r = c.get(_output_route(tid, ok), headers=ADMIN)
    assert r.status_code == 410 and r.json()["detail"]["error_code"] == "OUTPUT_EXPIRED"
    s.db.run("UPDATE attachments SET status='deleted' WHERE id=?", ok)
    r = c.get(_output_route(tid, ok), headers=ADMIN)
    assert r.status_code == 410 and r.json()["detail"]["error_code"] == "OUTPUT_EXPIRED"
    # recovery pending (补传) is 409, then 410 once the recovery window is gone
    s.db.run("UPDATE attachments SET status='uploading', expires_at=? WHERE id=?", s.now(3600), up)
    row = s.db.one("SELECT * FROM tasks WHERE id=?", tid)
    s.db.run("""INSERT INTO delivery_runs(tid,run,worker,host,enrollment,enrolled,attempt,leased,site,expires,missing)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""", tid, "r1", ONE, "one", 1, "x", row["attempt"], row["leased_at"], "s",
             s.now(3600), 1)
    s.db.run("INSERT INTO delivery_files(item,run,name,size,sha,stamp,aid) VALUES(?,?,?,?,?,?,?)",
             "item1", "r1", "up.txt", 4, "0" * 64, "0" * 64, up)
    r = c.get(_output_route(tid, up), headers=ADMIN)
    assert r.status_code == 409 and r.json()["detail"]["error_code"] == "OUTPUT_RECOVERY_PENDING"
    s.db.run("UPDATE delivery_runs SET expires=? WHERE run='r1'", s.now(-1))
    r = c.get(_output_route(tid, up), headers=ADMIN)
    assert r.status_code == 410 and r.json()["detail"]["error_code"] == "OUTPUT_MISSING"
    # object missing in storage: 404, never an empty 200
    good = upload_output(c, tid, "gone.txt", b"gone", "text/plain")
    complete(c, tid)
    key = s.db.one("SELECT key FROM attachments WHERE id=?", good)["key"]
    del fake.objects[key]
    r = c.get(_output_route(tid, good), headers=ADMIN)
    assert r.status_code == 404 and r.json()["detail"]["error_code"] == "OUTPUT_OBJECT_MISSING"
    assert "重试" in r.json()["detail"]["error_msg"] or "重新" in r.json()["detail"]["error_msg"]


def test_download_route_storage_failures_and_streaming(rt):
    s, c, fake = rt.s, rt.c, rt.fake
    tid = submit(c)
    lease(c, tid)
    aid = upload_output(c, tid, "a.txt", b"abcdef", "text/plain")
    chunks = [b"a" * 1024, b"b" * 1024, b"c" * 1024]
    big = upload_output(c, tid, "big.bin", b"".join(chunks), "application/octet-stream")
    complete(c, tid)
    # storage 500 -> 502 with retry advice
    fake.fail_next = 1
    r = c.get(_output_route(tid, aid), headers=ADMIN)
    assert r.status_code >= 500 and r.json()["detail"]["error_code"] == "STORAGE_REJECTED"
    assert "重试" in r.json()["detail"]["error_msg"]
    # network error
    def boom(*a, **k):
        raise httpx.ConnectError("down")
    rt.m.setattr(s.httpx, "stream", boom)
    r = c.get(_output_route(tid, aid), headers=ADMIN)
    assert r.status_code == 502 and r.json()["detail"]["error_code"] == "STORAGE_UNREACHABLE"
    assert "重试" in r.json()["detail"]["error_msg"]
    # timeout
    rt.m.setattr(s.httpx, "stream", lambda *a, **k: (_ for _ in ()).throw(httpx.ReadTimeout("slow")))
    r = c.get(_output_route(tid, aid), headers=ADMIN)
    assert r.status_code == 504 and r.json()["detail"]["error_code"] == "STORAGE_TIMEOUT"
    # redirect: never followed, fixed storage origin only
    seen = patch_stream(rt.m, s, FakeStream(302, {"location": "https://evil.example/login", "content-length": "0"}),
                        seen=[])
    r = c.get(_output_route(tid, aid), headers=ADMIN)
    assert r.status_code == 502 and r.json()["detail"]["error_code"] == "STORAGE_REDIRECT"
    assert seen and seen[0][2].get("follow_redirects") is False and seen[0][2].get("trust_env") is False
    # a storage web login page (200 text/html for a .txt file) is not treated as the file
    patch_stream(rt.m, s, FakeStream(200, {"content-type": "text/html; charset=utf-8", "content-length": "20"},
                                     [b"<html>please login</html>"]))
    r = c.get(_output_route(tid, aid), headers=ADMIN)
    assert r.status_code == 502 and r.json()["detail"]["error_code"] == "STORAGE_LOGIN_PAGE"
    assert b"please login" not in r.content
    # a wrong size is refused before streaming
    patch_stream(rt.m, s, FakeStream(200, {"content-type": "text/plain", "content-length": "999"}, [b"x" * 999]))
    r = c.get(_output_route(tid, aid), headers=ADMIN)
    assert r.status_code == 502 and r.json()["detail"]["error_code"] == "STORAGE_INVALID_RESPONSE"
    # large file streamed in chunks: iter_bytes is used, content/read never is
    patch_stream(rt.m, s, FakeStream(200, {"content-type": "application/octet-stream",
                                           "content-length": str(3 * 1024)}, chunks))
    r = c.get(_output_route(tid, big), headers=ADMIN)
    assert r.status_code == 200 and r.content == b"".join(chunks)
    # misconfigured storage and scope checks
    orig_storage = s.storage
    rt.m.setattr(s, "storage", lambda: (_ for _ in ()).throw(s.HTTPException(503, {"error_code": "STORAGE_NOT_READY"})))
    r = c.get(_output_route(tid, aid), headers=ADMIN)
    assert r.status_code == 503 and r.json()["detail"]["error_code"] == "STORAGE_NOT_READY"
    rt.m.setattr(s, "storage", orig_storage)  # restore the fake storage before tampering with the key
    s.db.run("UPDATE attachments SET key=? WHERE id=?", "other/project/key", aid)
    r = c.get(_output_route(tid, aid), headers=ADMIN)
    assert r.status_code == 403 and r.json()["detail"]["error_code"] == "STORAGE_SCOPE"


def test_download_route_mirror_relay(rt):
    s, c, fake = rt.s, rt.c, rt.fake
    tid = submit(c)
    lease(c, tid)
    data = b"mirror relay output"
    aid = upload_output(c, tid, "m.txt", data, "text/plain")
    complete(c, tid)
    key = s.db.one("SELECT key FROM attachments WHERE id=?", aid)["key"]
    real = s.storage()  # the direct fake-S3 client, used only to mint a same-origin relay URL
    client = s.attachment_relay.Client()
    rt.m.setattr(s, "_storage", (s.mirror_storage.scope(s.storage_conf()), client))
    calls = []

    def exchange(msg):
        calls.append(msg)
        assert msg["op"] == "view" and msg["aid"] == aid and msg["task"] == tid
        return {"url": real.presign("GET", key, 60),
                "download_url": real.presign("GET", key, 60, {"response-content-disposition": "attachment"}),
                "expires_in": 60}
    rt.m.setattr(s.attachment_relay, "exchange", exchange)
    r = c.get(_output_route(tid, aid), headers=ADMIN)
    assert r.status_code == 200 and r.content == data
    assert r.headers["content-disposition"].startswith("attachment;") and r.headers["x-content-type-options"] == "nosniff"
    assert [m["op"] for m in calls] == ["view"]
    # a relay link on another origin is refused, and no request is sent to it
    seen = patch_stream(rt.m, s, FakeStream(200, {"content-type": "text/plain", "content-length": str(len(data))}, [data]),
                        seen=[])
    rt.m.setattr(s.attachment_relay, "exchange", lambda msg: {"url": "https://evil.example/steal", "download_url": "",
                                                               "expires_in": 60})
    r = c.get(_output_route(tid, aid), headers=ADMIN)
    assert r.status_code == 502 and r.json()["detail"]["error_code"] == "STORAGE_SCOPE"
    assert seen == []
    # relay failure -> 503 with a code, never a 500
    def broken(msg):
        raise s.attach.StorageError("STORAGE_NOT_READY")
    rt.m.setattr(s.attachment_relay, "exchange", broken)
    r = c.get(_output_route(tid, aid), headers=ADMIN)
    assert r.status_code == 503 and r.json()["detail"]["error_code"] == "STORAGE_NOT_READY"

def test_large_history_full_lists_and_bounded_signing(rt):
    s, c = rt.s, rt.c
    tids, ids = [], {}
    for i in range(5):
        tid = submit(c)
        lease(c, tid)
        ids[tid] = [upload_output(c, tid, f"old{i}.txt", f"old {i}".encode(), "text/plain")]
        complete(c, tid, result={"final_text": "ok"})
        tids.append(tid)
    for i in range(20):
        tid = submit(c)
        lease(c, tid)
        ids[tid] = [upload_output(c, tid, f"new{i}-{j}.txt", f"new {i} {j}".encode(), "text/plain") for j in range(4)]
        complete(c, tid, result={"test_evidence": {"version": 1, "passed": 1, "failed": 0, "blocked": 0}})
        tids.append(tid)
    calls = []
    orig = s.attach_view

    def counting(a, ttl):
        calls.append(a["id"])
        return orig(a, ttl)

    rt.m.setattr(s, "attach_view", counting)
    ev = events(c, limit=1000)
    fins = [e for e in ev if e["type"] == "finished" and e["task_id"] in tids]
    assert len(fins) == 25
    for e in fins:
        assert [o["id"] for o in e["outputs"]] == ids[e["task_id"]]
        assert "verification" in e and len(e["outputs"]) == len(ids[e["task_id"]])
    signed = [o for e in fins for o in e["outputs"] if o.get("download_url")]
    deferred = [o for e in fins for o in e["outputs"] if o.get("links_deferred")]
    assert len(signed) == 60 and len(calls) == 60          # signing budget bounds storage calls
    assert len(deferred) == 85 - 60
    assert all("download_url" not in o and o["download_path"].startswith("/v1/tasks/") for o in deferred)
    # the newest receipts get the links first; older ones are deferred with a re-sign hint
    assert all(e.get("links_deferred") and e.get("links_hint") for e in fins[:10])
    assert all(o.get("download_url") and not o.get("links_deferred") for o in fins[-1]["outputs"])
    assert not fins[-1].get("links_deferred")
    # a deferred file downloads through its authenticated relative path
    o = deferred[0]
    assert o["name"] == "old0.txt"
    r = c.get(o["download_path"], headers=ADMIN)
    assert r.status_code == 200 and r.content == b"old 0"


def test_list_events_outputs_error_is_explicit(rt):
    s, c = rt.s, rt.c
    tid = submit(c)
    lease(c, tid)
    upload_output(c, tid, "a.txt", b"aaa", "text/plain")
    complete(c, tid, result={"test_evidence": {"version": 1, "passed": 1, "failed": 0, "blocked": 0}})

    def broken(tasks, at):
        raise RuntimeError("boom")

    rt.m.setattr(s, "_output_views_batch", broken)
    f = [e for e in events(c) if e["task_id"] == tid and e["type"] == "finished"][0]
    assert "outputs" not in f and f["outputs_error"] == "OUTPUTS_UNAVAILABLE"
    assert f["verification"]["state"] == "passed"


def test_notify_ticket_requires_server_receipt_link(rt):
    s, c = rt.s, rt.c
    tid = submit(c)
    lease(c, tid)
    aid = upload_output(c, tid, "private-name.txt", b"secret bytes", "text/plain")
    complete(c, tid, result={"test_evidence": {"version": 1, "passed": 1, "failed": 0, "blocked": 0}})
    forged = {"type": "finished", "task_id": tid, "project": "default", "status": "succeeded",
              "seq": 1, "title": "fake", "ts": s.now()}
    # a user-written inbox ticket whose prompt mimics a finished receipt (even claiming to be from receipts)
    r = c.post("/v1/tasks", headers=ADMIN, json={"prompt": json.dumps(forged), "kind": "inbox", "target": "desk",
              "submitter": "receipts", "created_by": "receipts"})
    assert r.status_code == 201, r.text
    ticket = [t for t in c.get("/v1/inbox/desk", headers=ADMIN).json()["tasks"] if t["id"] == r.json()["id"]][0]
    assert ticket["prompt"] == json.dumps(forged)
    assert "outputs" not in ticket["prompt"] and "verification" not in ticket["prompt"]
    assert "private-name.txt" not in ticket["prompt"] and aid not in ticket["prompt"]
    # the genuine notify ticket is decorated only from the server-written receipt
    tid2 = submit(c, notify="desk")
    lease(c, tid2)
    aid2 = upload_output(c, tid2, "real.txt", b"real", "text/plain")
    complete(c, tid2, result={"test_evidence": {"version": 1, "passed": 2, "failed": 0, "blocked": 0}})
    real = [t for t in c.get("/v1/inbox/desk", headers=ADMIN).json()["tasks"]
            if json.loads(t["prompt"]).get("task_id") == tid2][0]
    prompt = json.loads(real["prompt"])
    fin = [e for e in events(c) if e["task_id"] == tid2 and e["type"] == "finished"][0]
    def unsigned(event):
        return {**event, "outputs": [{k: v for k, v in o.items() if k not in ("download_url", "url_expires_at")}
                                     for o in event.get("outputs", [])]}

    assert unsigned(prompt) == unsigned(fin) and prompt["verification"]["state"] == "passed"
    assert [o["id"] for o in prompt["outputs"]] == [aid2] and prompt["outputs"][0]["download_path"]


def test_notify_ticket_revoked_or_wrong_project_returns_no_content(rt):
    s, c = rt.s, rt.c
    for name in ("p1", "p2"):
        assert c.post("/v1/projects", headers=ADMIN, json={"name": name}).status_code == 201
    who = member(s, c, "m1@example.org", ["p1"])
    tid = submit(c, headers=who, project="p1", notify="desk")
    lease(c, tid)
    aid = upload_output(c, tid, "p1-secret.txt", b"p1 bytes", "text/plain")
    complete(c, tid, result={"test_evidence": {"version": 1, "passed": 1, "failed": 0, "blocked": 0}})
    mine = c.get("/v1/inbox/desk", headers=who).json()["tasks"]
    prompt = json.loads([t for t in mine if json.loads(t["prompt"]).get("task_id") == tid][0]["prompt"])
    assert [o["id"] for o in prompt["outputs"]] == [aid] and prompt["verification"]["state"] == "passed"
    # project access revoked: the inbox no longer returns the ticket content or any link
    s.db.run("DELETE FROM member_projects WHERE email=? AND pname=?", "m1@example.org", "p1")
    r = c.get("/v1/inbox/desk", headers=who)
    assert r.status_code == 200 and "p1-secret.txt" not in r.text and "X-Amz-Signature" not in r.text
    assert all("outputs" not in (t.get("prompt") or "") for t in r.json()["tasks"])
    # a member of another project sees neither the ticket nor its files
    other = member(s, c, "m2@example.org", ["p2"])
    assert c.get("/v1/inbox/desk", headers=other).json()["tasks"] == []
    assert c.get(f"/v1/tasks/{tid}/outputs/{aid}/download", headers=other).status_code == 404


def test_receipt_ownership_and_project_mismatch_return_no_content(rt):
    s, c = rt.s, rt.c
    k, kh = client_key(c, "Alice", "default")
    tid = submit(c, headers=kh)
    lease(c, tid)
    upload_output(c, tid, "owned.txt", b"owned", "text/plain")
    complete(c, tid, result={"test_evidence": {"version": 1, "passed": 1, "failed": 0, "blocked": 0}})
    mine = [e for e in events(c, headers=kh) if e["task_id"] == tid and e["type"] == "finished"][0]
    assert mine["outputs"] and mine["verification"]["state"] == "passed"
    # the task's owner changes after the receipt was written: the old receipt no longer matches ownership
    s.db.run("UPDATE tasks SET client_key_id='key_other' WHERE id=?", tid)
    after = [e for e in events(c, headers=kh) if e["task_id"] == tid and e["type"] == "finished"][0]
    assert "outputs" not in after and "verification" not in after
    # restore ownership, then move the task to another project: project mismatch hides content too
    s.db.run("UPDATE tasks SET client_key_id=? WHERE id=?", k["id"], tid)
    s.db.run("UPDATE tasks SET project='other' WHERE id=?", tid)
    mismatch = [e for e in events(c, headers=kh) if e["task_id"] == tid and e["type"] == "finished"][0]
    assert "outputs" not in mismatch and "verification" not in mismatch
