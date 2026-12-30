"""D24.1 + D23.2 merged-tree synthetic integration test.

Synthetic data only: isolated SQLite, in-process HTTP/MCP, local fake S3, synthetic members and client keys.
Covers the same task with three appends (each receipt queryable by id), outputs list, verification, token
usage, permission revocation, a concurrent append/complete race, and the absence of conflict markers.
"""
import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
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

ADMIN = {"Authorization": "Bearer admin-merge"}
WORKER = {"Authorization": "Bearer worker-merge"}
ONE = "one:w"
ACCESS, SECRET = "AKSYNTHETICMERGE0001", "synthetic/merge+secret-000000"
MCP_H = {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream",
         "Content-Type": "application/json"}
MARKER = "合并联测追加原文-MARKER-9c1f"
USAGE = {"type": "result",
         "usage": {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 80,
                   "cache_creation_input_tokens": 30},
         "modelUsage": {"claude-opus-5-5": {"inputTokens": 100, "outputTokens": 10,
                                            "cacheReadInputTokens": 80, "cacheCreationInputTokens": 30}}}


@pytest.fixture
def rt(tmp_path, monkeypatch):
    fake = FakeS3(ACCESS, SECRET)
    creds = tmp_path / "s3.env"
    creds.write_text(f"- AccessKey: {ACCESS}\n- SecretKey: {SECRET}\n")
    env = {"AGENT_RUNTIME_ENV_FILE": str(tmp_path / "none"), "AGENT_RUNTIME_API_KEY": "admin-merge",
           "AGENT_RUNTIME_WORKER_TOKEN": "worker-merge", "AGENT_RUNTIME_DB": str(tmp_path / "test.db"),
           "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1", "AGENT_RUNTIME_S3_ENDPOINT": fake.endpoint,
           "AGENT_RUNTIME_S3_CREDS": str(creds), "AGENT_RUNTIME_PROJECT": "testproj"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    from server import app as s
    monkeypatch.setattr(s, "_storage", None)
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")), raising=False)
    c = TestClient(s.app)
    assert c.post("/w/register", headers=WORKER, json=dict(host="one", name="w", max_concurrency=4,
                  adapters=["claude_code", "codex"],
                  features=["attachments", "task_append_v1"])).is_success
    try:
        yield SimpleNamespace(s=s, c=c, fake=fake, tmp_path=tmp_path, m=monkeypatch)
    finally:
        c.close()
        s.db.conn.close()
        fake.close()


def member(s, c, email, projects=("default",)):
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role="member", invite=False,
                                                      projects=list(projects)))
    assert r.status_code == 201, r.text
    token = email.split("@")[0]
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(token), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + token, "X-AR-Session": "1"}


def new_key(c, name="Alice"):
    r = c.post("/v1/clients", headers=ADMIN, json={"name": name, "client": "program"})
    assert r.status_code == 201, r.text
    return r.json(), {"Authorization": "Bearer " + r.json()["key"]}


def submit(c, h, **kw):
    r = c.post("/v1/tasks", headers=h, json={"prompt": "job", "adapter": "claude_code", **kw})
    assert r.is_success, r.text
    return r.json()


def lease(c, tid=None):
    task = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": ONE}).json()["task"]
    assert task, "no task leased"
    if tid:
        assert task["id"] == tid
    return task


def wact(c, tid, task, **kw):
    body = dict(worker_id=ONE, attempt=task["attempt"], leased_at=task["leased_at"]) | kw
    return c.post(f"/w/tasks/{tid}/append", headers=WORKER, json=body)


def append(c, h, tid, prompt, key=None):
    body = {"prompt": prompt}
    if key is not None:
        body["idempotency_key"] = key
    return c.post(f"/v1/tasks/{tid}/append", headers=h, json=body)


def detail(c, tid, headers):
    r = c.get(f"/v1/tasks/{tid}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def result(c, tid, headers):
    r = c.get(f"/v1/tasks/{tid}/result", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def upload_output(c, tid, name, data, mime):
    body = dict(worker_id=ONE, name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest(), mime=mime)
    r = c.post(f"/w/tasks/{tid}/attachments", headers=WORKER, json=body)
    assert r.status_code == 201, r.text
    a = r.json()
    assert httpx.put(a["upload"]["url"], content=data, headers=a["upload"]["headers"]).status_code == 200
    assert c.post(f"/w/tasks/{tid}/attachments/{a['id']}/complete", headers=WORKER,
                  json={"worker_id": ONE}).is_success
    return a["id"]


def complete(c, tid, task, status="succeeded", **extra):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER,
               json=dict(worker_id=ONE, attempt=task["attempt"], leased_at=task["leased_at"],
                         status=status, **extra))
    assert r.is_success, r.text
    return r


@contextmanager
def mcp_client(s, headers):
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as client:
        def call(tool_name, **args):
            r = client.post("/mcp", headers=MCP_H | headers,
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": tool_name, "arguments": args}})
            assert r.status_code == 200, r.status_code
            res = r.json()["result"]
            text = "".join(x.get("text", "") for x in res.get("content", []))
            assert not res.get("isError"), text
            return res.get("structuredContent") or json.loads(text)
        yield call


def test_three_appends_receipts_outputs_verification_tokens_and_revocation(rt):
    s, c = rt.s, rt.c
    alice_key, alice = new_key(c, "Alice")
    _, bob = new_key(c, "Bob")

    tid = submit(c, alice)["id"]
    task = lease(c, tid)
    assert task["task_append_v1"] is True
    assert wact(c, tid, task, action="open").json() == {"open": True}

    # three appends on the same task, each with its own idempotency key
    prompts = [f"{MARKER}-1", f"{MARKER}-2", f"{MARKER}-3"]
    created = []
    for i, p in enumerate(prompts, 1):
        r = append(c, alice, tid, p, key=f"k{i}")
        assert r.status_code == 201, r.text
        assert r.json()["created"] is True and r.json()["addition"]["state"] == "pending"
        created.append(r.json()["addition"]["id"])
    assert len(set(created)) == 3
    # idempotent replay does not create a fourth item
    assert append(c, alice, tid, prompts[0], key="k1").status_code == 200
    assert [x["id"] for x in detail(c, tid, alice)["additions"]] == created

    items = wact(c, tid, task, action="poll").json()["items"]
    assert [x["id"] for x in items] == created
    assert wact(c, tid, task, action="reply", id=created[0], state="done", reply="第一条已处理").json() == {"ok": True}
    assert wact(c, tid, task, action="reply", id=created[1], state="failed",
                reason="第二条无法完成").json() == {"ok": True}
    assert wact(c, tid, task, action="reply", id=created[2], state="done", reply="第三条已处理").json() == {"ok": True}

    # outputs uploaded during the run, then completion with test evidence and token usage
    txt, html = b"merged output", b"<html><script>alert(1)</script></html>"
    a1 = upload_output(c, tid, "report.txt", txt, "text/plain")
    a2 = upload_output(c, tid, "page.html", html, "text/html")
    complete(c, tid, task, result={
        "final_text": "done", "exit_code": 0, "outputs": ["report.txt", "page.html"],
        "usage": USAGE["usage"],
        "test_evidence": {"version": 1, "passed": 5, "failed": 0, "blocked": 0}}, usage_report=USAGE)

    want_v = {"state": "passed", "reason": "reported", "passed": 5, "failed": 0}
    want_usage = {"state": "reported", "input_tokens": 210, "output_tokens": 10, "cache_read_tokens": 80,
                  "cache_write_tokens": 30, "total_tokens": 220, "cache_hit_rate": round(80 / 210, 4)}
    want_additions = [
        {"id": created[0], "prompt": prompts[0], "state": "done", "reply": "第一条已处理", "reason": None},
        {"id": created[1], "prompt": prompts[1], "state": "failed", "reply": None, "reason": "第二条无法完成"},
        {"id": created[2], "prompt": prompts[2], "state": "done", "reply": "第三条已处理", "reason": None},
    ]

    for getter in (lambda: detail(c, tid, alice), lambda: result(c, tid, alice)):
        body = getter()
        assert body["status"] == "succeeded"
        assert body["can_append"] is False and body["append_reason"]
        assert body["additions"] == want_additions
        assert body["verification"] == want_v
        assert all(body["token_usage"].get(k) == v for k, v in want_usage.items()), body["token_usage"]
        outs = {o["name"]: o for o in body["outputs"]}
        assert set(outs) == {"report.txt", "page.html"}
        for o, data, mime in ((outs["report.txt"], txt, "text/plain"), (outs["page.html"], html, "text/html")):
            assert (o["id"], o["size"], o["mime"], o["status"]) == (
                {"report.txt": a1, "page.html": a2}[o["name"]], len(data), mime, "ready")
            assert o["download_url"] and o["url_expires_at"] and o.get("download_path")
            got = httpx.get(o["download_url"])
            assert got.status_code == 200 and got.content == data

    # every append's completion receipt is queryable individually by its append id
    for want in want_additions:
        r = c.get(f"/v1/tasks/{tid}/append/{want['id']}", headers=alice)
        assert r.status_code == 200 and r.json() == {"task_id": tid, "addition": want}

    # finished receipt in /v1/events carries outputs + verification and no raw append text
    fin = [e for e in c.get("/v1/events", headers=alice).json()["events"]
           if e["task_id"] == tid and e["type"] == "finished"]
    assert len(fin) == 1 and fin[0]["verification"] == want_v
    assert {o["name"] for o in fin[0]["outputs"]} == {"report.txt", "page.html"}
    for table in ("events", "receipts"):
        rows = s.db.all(f"SELECT payload FROM {table} WHERE task_id=?", tid)
        assert rows and all(MARKER not in (r["payload"] or "") for r in rows), table
    flat = {k: v for k, v in detail(c, tid, alice).items() if k != "additions"}
    assert MARKER not in json.dumps(flat, ensure_ascii=False)

    # MCP exposes the same merged fields
    with mcp_client(s, alice) as call:
        st = call("get_task_status", task_id=tid)
        rs = call("get_task_result", task_id=tid)
    for body in (st, rs):
        assert body["verification"] == want_v
        assert body["additions"] == want_additions
        assert {o["name"] for o in body["outputs"]} == {"report.txt", "page.html"}
        assert body["token_usage"]["total_tokens"] == 220

    # another dispatcher of the same project: no additions/reason, cannot append, receipts not visible
    other = detail(c, tid, bob)
    assert other["can_append"] is False and "append_reason" not in other and "additions" not in other
    assert append(c, bob, tid, "intruder").status_code == 403
    assert c.get(f"/v1/tasks/{tid}/append/{created[0]}", headers=bob).status_code == 404

    # revoking the dispatcher key removes all content, including outputs/verification and append receipts
    assert c.post(f"/v1/clients/{alice_key['id']}/revoke", headers=ADMIN).is_success
    for path in (f"/v1/tasks/{tid}", f"/v1/tasks/{tid}/result", f"/v1/tasks/{tid}/append/{created[0]}"):
        assert c.get(path, headers=alice).status_code == 401
    assert append(c, alice, tid, "after revoke").status_code == 401


def test_live_permission_revocation_stops_delivery_and_fails_item(rt):
    s, c = rt.s, rt.c
    bob = member(s, c, "bob@example.org")
    tid = submit(c, bob)["id"]
    task = lease(c, tid)
    assert wact(c, tid, task, action="open").json() == {"open": True}
    aid = append(c, bob, tid, "待下发").json()["addition"]["id"]
    assert [x["id"] for x in wact(c, tid, task, action="poll").json()["items"]] == [aid]

    assert c.patch("/v1/members/bob@example.org", headers=ADMIN, json={"projects": []}).is_success
    r = wact(c, tid, task, action="poll")
    assert r.status_code == 200 and r.json()["open"] is False and r.json()["items"] == []
    row = s.db.one("SELECT state, reason FROM task_additions WHERE id=?", aid)
    assert row == {"state": "failed", "reason": "提交人授权已撤销，已停止下发。"}
    assert c.get(f"/v1/tasks/{tid}", headers=bob).status_code == 404

    # a finished task's outputs/verification/additions disappear once the member's project access is revoked
    carol = member(s, c, "carol@example.org")
    tid2 = submit(c, carol)["id"]
    task2 = lease(c, tid2)
    assert wact(c, tid2, task2, action="open").json() == {"open": True}
    aid2 = append(c, carol, tid2, "已处理").json()["addition"]["id"]
    wact(c, tid2, task2, action="poll")
    assert wact(c, tid2, task2, action="reply", id=aid2, state="done", reply="好").json() == {"ok": True}
    upload_output(c, tid2, "result.txt", b"ok", "text/plain")
    complete(c, tid2, task2, result={"final_text": "ok", "exit_code": 0,
                                     "test_evidence": {"version": 1, "passed": 1, "failed": 0, "blocked": 0}})
    before = detail(c, tid2, carol)
    assert before["verification"]["state"] == "passed" and [o["name"] for o in before["outputs"]] == ["result.txt"]
    assert before["additions"][0]["state"] == "done"
    assert c.patch("/v1/members/carol@example.org", headers=ADMIN, json={"projects": []}).is_success
    for path in (f"/v1/tasks/{tid2}", f"/v1/tasks/{tid2}/result", f"/v1/tasks/{tid2}/append/{aid2}"):
        assert c.get(path, headers=carol).status_code == 404


def test_concurrent_append_and_completion_never_regress(rt):
    s, c = rt.s, rt.c
    _, key = new_key(c, "Racer")
    tid = submit(c, key)["id"]
    task = lease(c, tid)
    assert wact(c, tid, task, action="open").json() == {"open": True}

    def do_append(i):
        return append(c, key, tid, f"race-{i}")

    def do_complete(_):
        return complete(c, tid, task, result={
            "final_text": "done", "exit_code": 0, "usage": USAGE["usage"],
            "test_evidence": {"version": 1, "passed": 2, "failed": 0, "blocked": 0}}, usage_report=USAGE)

    with ThreadPoolExecutor(5) as pool:
        appends = [pool.submit(do_append, i) for i in range(4)]
        done = pool.submit(do_complete, 0)
        done.result()
        outs = [f.result() for f in appends]

    accepted = [r.json()["addition"]["id"] for r in outs if r.status_code == 201]
    for r in outs:
        assert r.status_code in (200, 201, 409), r.text
        if r.status_code == 409:
            assert r.json()["error_code"] in ("APPEND_FINISHED", "APPEND_SEALED", "APPEND_NOT_OPEN")
    body = detail(c, tid, key)
    assert body["status"] == "succeeded"
    assert body["can_append"] is False
    # Unanswered items are forwarded once, and are still traceable from the original receipt.
    assert sorted(x["id"] for x in body["additions"]) == sorted(accepted)
    assert all(x["state"] == "pending" and x["forwarded_to"] for x in body["additions"])
    assert len({x["forwarded_to"] for x in body["additions"]}) == int(bool(accepted))
    # merged features survive the race
    assert body["verification"] == {"state": "passed", "reason": "reported", "passed": 2, "failed": 0}
    assert body["outputs"] == []
    assert body["token_usage"]["state"] == "reported" and body["token_usage"]["total_tokens"] == 220
    fin = [e for e in c.get("/v1/events", headers=key).json()["events"]
           if e["task_id"] == tid and e["type"] == "finished"]
    assert len(fin) == 1 and fin[0]["verification"]["state"] == "passed" and fin[0]["outputs"] == []
    # after completion, a late append is rejected cleanly and the task stays unchanged
    late = append(c, key, tid, "late")
    assert late.status_code == 409 and late.json()["error_code"] == "APPEND_FINISHED"
    assert detail(c, tid, key)["additions"] == body["additions"]


def test_merged_tree_has_no_conflict_markers_and_keeps_both_features():
    root = Path(__file__).resolve().parent.parent
    offenders = []
    for path in root.rglob("*"):
        if not path.is_file() or ".git" in path.parts or "evidence" in path.parts:
            continue
        if path.suffix in (".png", ".jpg", ".pdf", ".zip", ".gz", ".db", ".mp4", ".webm"):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if line.startswith(("<<<<<<< ", ">>>>>>> ")) or line.rstrip() == "=======":
                offenders.append(f"{path.relative_to(root)}:{n}")
    assert not offenders, offenders[:20]

    app_src = (root / "server" / "app.py").read_text(encoding="utf-8")
    op_result = app_src.split("def op_result(", 1)[1].split("\nclass AppendIn", 1)[0]
    assert "verification.from_result" in op_result and "task_append.annotate" in op_result
    mcp_src = (root / "server" / "mcp_app.py").read_text(encoding="utf-8")
    assert "Top-level verification" in mcp_src and "can_append" in mcp_src
    assert "verification: {state: passed | failed | not_tested" in mcp_src
