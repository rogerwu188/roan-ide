"""a task's own token counters and its output files in get_task_result / task detail.

Synthetic data only: an isolated SQLite file, in-process requests (HTTP and MCP), a local fake S3 with made-up
keys, synthetic executor usage lines. No real worker, model, storage, credential or site. Signed download links
are never printed: assertions only compare their shape and expiry.
"""
import hashlib
import json
import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_s3 import FakeS3  # noqa: E402

from server import token_usage  # noqa: E402

ADMIN = {"Authorization": "Bearer admin-tr"}
WORKER = {"Authorization": "Bearer worker-tr"}
ONE, TWO = "one:w", "two:w"
ACCESS, SECRET = "AKSYNTHETIC000000001", "synthetic/secret+not-real-0000"
CLAUDE = {"type": "result", "usage": {"input_tokens": 100, "output_tokens": 20,
                                      "cache_creation_input_tokens": 300, "cache_read_input_tokens": 600}}
CODEX = {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 50}}
MCP_H = {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    fake = FakeS3(ACCESS, SECRET)
    creds = tmp_path / "s3.env"
    creds.write_text(f"- AccessKey: {ACCESS}\n- SecretKey: {SECRET}\n")
    for k, v in {"AGENT_RUNTIME_ENV_FILE": str(tmp_path / "none"), "AGENT_RUNTIME_API_KEY": "admin-tr",
                 "AGENT_RUNTIME_WORKER_TOKEN": "worker-tr", "AGENT_RUNTIME_DB": str(tmp_path / "test.db"),
                 "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1", "AGENT_RUNTIME_S3_ENDPOINT": fake.endpoint,
                 "AGENT_RUNTIME_S3_CREDS": str(creds), "AGENT_RUNTIME_PROJECT": "testproj"}.items():
        monkeypatch.setenv(k, v)
    from server import app as s
    monkeypatch.setattr(s, "_storage", None)
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")), raising=False)
    c = TestClient(s.app)
    for host in ("one", "two"):
        assert c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", max_concurrency=2,
                      adapters=["claude_code", "codex"], features=["attachments"])).is_success
    try:
        yield s, c, fake
    finally:
        c.close()
        s.db.conn.close()
        fake.close()


def submit(c, adapter, project=None, h=ADMIN):
    r = c.post("/v1/tasks", headers=h, json={"prompt": "job", "adapter": adapter} | ({"project": project} if project else {}))
    assert r.is_success, r.text
    return r.json()["id"]


def lease(c, tid, wid=ONE):
    task = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid}).json()["task"]
    assert task["id"] == tid
    return task


def post(c, tid, wid, *payloads):
    r = c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(
        worker_id=wid, events=[{"kind": "stdout", "payload": p} for p in payloads]))
    assert r.is_success, r.text


def complete(c, tid, wid, status="succeeded", **extra):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(worker_id=wid, status=status, **extra))
    assert r.is_success, r.text


def upload_output(c, tid, wid, name, data, mime, finish=True):
    body = dict(worker_id=wid, name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest(), mime=mime)
    r = c.post(f"/w/tasks/{tid}/attachments", headers=WORKER, json=body)
    assert r.status_code == 201, r.status_code
    a = r.json()
    if finish:
        assert httpx.put(a["upload"]["url"], content=data, headers=a["upload"]["headers"]).status_code == 200
        assert c.post(f"/w/tasks/{tid}/attachments/{a['id']}/complete", headers=WORKER,
                      json={"worker_id": wid}).is_success
    return a["id"]


def result(c, tid, h=ADMIN):
    r = c.get(f"/v1/tasks/{tid}/result", headers=h)
    assert r.status_code == 200, r.status_code
    return r.json()


def mcp_result(s, tid, h=ADMIN):
    """get_task_result through the real MCP stack (its own session manager per call, as in test_cleanup_now)."""
    mcp, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as client:
        r = client.post("/mcp", headers=MCP_H | h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "get_task_result", "arguments": {"task_id": tid}}})
    assert r.status_code == 200, r.status_code
    res = r.json()["result"]
    text = "".join(x.get("text", "") for x in res.get("content", []))
    return res.get("isError"), (text if res.get("isError") else res.get("structuredContent") or json.loads(text))


def test_claude_usage_and_outputs_over_http_and_mcp(runtime):
    s, c, fake = runtime
    # an input file the caller sent: never in the result's outputs
    tid = submit(c, "claude_code")
    lease(c, tid)
    post(c, tid, ONE, {"type": "assistant", "message": {"usage": {"input_tokens": 999}}}, CLAUDE)
    assert result(c, tid)["token_usage"]["state"] == "pending"          # counted once the run ends
    png, pdf = b"\x89PNG synthetic", b"%PDF-1.4 synthetic"
    upload_output(c, tid, ONE, "shot.png", png, "image/png")
    upload_output(c, tid, ONE, "report.pdf", pdf, "application/pdf")
    complete(c, tid, ONE, result={"final_text": "done", "exit_code": 0, "outputs": ["shot.png", "report.pdf"]})

    r = result(c, tid)
    # old fields kept
    for k in ("id", "project", "display_name", "status", "result", "error_code", "error_msg", "finished_at",
              "worker_id", "worker_label"):
        assert k in r
    assert r["result"]["final_text"] == "done" and r["result"]["outputs"] == ["shot.png", "report.pdf"]
    u = r["token_usage"]
    # Claude: input = input + cache write + cache read; hit rate = read / that input
    assert (u["state"], u["input_tokens"], u["output_tokens"], u["cache_read_tokens"], u["cache_write_tokens"],
            u["cache_hit_rate"]) == ("reported", 1000, 20, 600, 300, 0.6)
    assert len(u["attempts"]) == 1 and u["note"] is None
    outs = {o["name"]: o for o in r["outputs"]}
    assert set(outs) == {"shot.png", "report.pdf"}
    for o, data, mime in ((outs["shot.png"], png, "image/png"), (outs["report.pdf"], pdf, "application/pdf")):
        assert (o["status"], o["status_text"], o["size"], o["mime"]) == ("ready", "可下载", len(data), mime)
        assert o["url_expires_at"] <= o["expires_at"]
        assert o["url_expires_at"] <= s.now(s.VIEW_URL_TTL + 5)       # short-lived, not a long link
        signed = "X-Amz-Signature=" in o["download_url"]
        assert signed                                                  # (never printed)
        got = httpx.get(o["download_url"])
        fetched = got.status_code == 200 and got.content == data
        assert fetched                                                 # retrievable straight from storage
        assert not ({"key", "url", "task_id", "upload_id"} & set(o))
    # the storage key only ever appears inside the signed link itself, never as a field
    rest = json.dumps({**r, "outputs": [{k: v for k, v in o.items() if k != "download_url"} for o in r["outputs"]]})
    clean = "orchestrator-files" not in rest and '"stdout"' not in rest and SECRET not in json.dumps(r)
    assert clean

    # the same through MCP (structured)
    err, m = mcp_result(s, tid)
    assert not err
    assert m["token_usage"] == u
    assert [o["name"] for o in m["outputs"]] == [o["name"] for o in r["outputs"]]
    assert all(o["status"] == "ready" and o["download_url"] for o in m["outputs"])
    # the detail API has the same counters next to exec_model
    d = c.get("/v1/tasks/" + tid, headers=ADMIN).json()
    assert d["token_usage"] == u and "exec_model" in d
    # recording again (startup backfill / a second terminal event) never adds twice
    token_usage.record(s.db.conn, tid, "2000-01-01")
    assert result(c, tid)["token_usage"] == u


def test_codex_input_already_has_its_cache(runtime):
    s, c, _ = runtime
    tid = submit(c, "codex")
    lease(c, tid)
    post(c, tid, ONE, CODEX, CODEX)                 # two turns
    complete(c, tid, ONE, result={"final_text": "ok"})
    u = result(c, tid)["token_usage"]
    assert (u["state"], u["input_tokens"], u["output_tokens"], u["cache_read_tokens"], u["cache_write_tokens"],
            u["cache_hit_rate"]) == ("reported", 2000, 100, 800, None, 0.4)
    assert result(c, tid)["outputs"] == []


def test_retry_counts_each_run_once_and_partial(runtime):
    s, c, _ = runtime
    tid = submit(c, "claude_code")
    lease(c, tid, ONE)
    post(c, tid, ONE, CLAUDE)
    complete(c, tid, ONE, status="failed", error_code="NO_PROGRESS")     # re-queued: a retry
    assert result(c, tid)["token_usage"]["state"] == "pending"
    lease(c, tid, TWO)
    post(c, tid, TWO, CLAUDE)
    complete(c, tid, TWO, result={"final_text": "ok"})
    u = result(c, tid)["token_usage"]
    assert (u["state"], u["input_tokens"], u["output_tokens"], u["cache_read_tokens"], u["cache_hit_rate"]) == (
        "reported", 2000, 40, 1200, 0.6)
    assert [a["input_tokens"] for a in u["attempts"]] == [1000, 1000]
    # partial: the second run reported nothing; totals are the first run's only, with a note
    tid = submit(c, "claude_code")
    lease(c, tid, ONE)
    post(c, tid, ONE, CLAUDE)
    complete(c, tid, ONE, status="failed", error_code="NO_PROGRESS")
    lease(c, tid, TWO)
    complete(c, tid, TWO, result={"final_text": "ok"})
    u = result(c, tid)["token_usage"]
    assert (u["state"], u["input_tokens"], u["cache_hit_rate"]) == ("partial", 1000, 0.6)
    assert "1/2" in u["note"] and [a["reported"] for a in u["attempts"]] == [True, False]


def test_unreported_and_zero_denominator(runtime):
    s, c, _ = runtime
    tid = submit(c, "claude_code")
    lease(c, tid)
    complete(c, tid, ONE, result={"final_text": "ok"})
    u = result(c, tid)["token_usage"]
    assert u["state"] == "unreported" and u["cache_hit_rate"] is None and u["input_tokens"] is None
    tid = submit(c, "codex")
    lease(c, tid)
    post(c, tid, ONE, {"type": "turn.completed", "usage": {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}})
    complete(c, tid, ONE, result={"final_text": "ok"})
    u = result(c, tid)["token_usage"]
    assert u["state"] == "reported" and u["input_tokens"] == 0 and u["cache_hit_rate"] is None
    # only a total: partial, no rate
    tid = submit(c, "codex")
    lease(c, tid)
    complete(c, tid, ONE, result={"final_text": "ok", "usage": {"total_tokens": 77}})
    u = result(c, tid)["token_usage"]
    assert (u["state"], u["total_tokens"], u["cache_hit_rate"]) == ("partial", 77, None)
    # inbox tickets have no executor usage and no outputs list
    t = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "hi", "kind": "inbox", "target": "desk"}).json()
    r = result(c, t["id"])
    assert r["token_usage"] is None and "outputs" not in r


def test_output_states(runtime, monkeypatch):
    s, c, _ = runtime
    tid = submit(c, "claude_code")
    lease(c, tid)
    ok = upload_output(c, tid, ONE, "ok.txt", b"fine", "text/plain")
    old = upload_output(c, tid, ONE, "old.txt", b"old", "text/plain")
    gone = upload_output(c, tid, ONE, "gone.txt", b"gone", "text/plain")
    half = upload_output(c, tid, ONE, "half.bin", b"half", "application/octet-stream", finish=False)
    st = {o["name"]: o["status"] for o in result(c, tid)["outputs"]}
    assert st["half.bin"] == "uploading"                                   # still running: upload in progress
    s.db.run("UPDATE attachments SET expires_at=? WHERE id=?", s.now(-60), old)
    s.db.run("UPDATE attachments SET status='deleted', deleted_at=? WHERE id=?", s.now(), gone)
    # a file whose expiry is near: its link never outlives it
    s.db.run("UPDATE attachments SET expires_at=? WHERE id=?", s.now(30), ok)
    complete(c, tid, ONE, result={"final_text": "ok"})
    outs = {o["name"]: o for o in result(c, tid)["outputs"]}
    assert outs["ok.txt"]["status"] == "ready" and outs["ok.txt"]["url_expires_at"] <= outs["ok.txt"]["expires_at"]
    assert (outs["old.txt"]["status"], outs["old.txt"]["status_text"]) == ("expired", "已过期")
    assert outs["gone.txt"]["status"] == "expired" and "download_url" not in outs["gone.txt"]
    assert (outs["half.bin"]["status"], outs["half.bin"]["status_text"]) == ("failed", "上传失败")
    assert all("download_url" not in o for n, o in outs.items() if n != "ok.txt")
    # storage down: listed, no link, a code instead
    monkeypatch.setattr(s, "storage", lambda: (_ for _ in ()).throw(s.HTTPException(503, {"error_code": "STORAGE_NOT_READY"})))
    o = {o["name"]: o for o in result(c, tid)["outputs"]}["ok.txt"]
    assert (o["status"], o["error_code"]) == ("unavailable", "STORAGE_NOT_READY") and "download_url" not in o


def test_recovery_pending_and_missing(runtime):
    s, c, _ = runtime
    tid = submit(c, "claude_code")
    t = lease(c, tid)
    upload_output(c, tid, ONE, "a.txt", b"aaa", "text/plain", finish=False)
    complete(c, tid, ONE, status="failed", error_code="OUTPUT_UPLOAD", result={"final_text": "x"})
    row = s.db.one("SELECT * FROM tasks WHERE id=?", tid)
    s.db.run("""INSERT INTO delivery_runs(tid,run,worker,host,enrollment,enrolled,attempt,leased,site,expires,missing)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""", tid, "r1", ONE, "one", 1, "x", row["attempt"], row["leased_at"], "s",
             s.now(3600), 2)
    for name in ("a.txt", "b.txt"):
        s.db.run("INSERT INTO delivery_files(item,run,name,size,sha,stamp,aid) VALUES(?,?,?,?,?,?,?)",
                 name, "r1", name, 3, "0" * 64, "0" * 64, None)
    r = result(c, tid)
    outs = {o["name"]: o for o in r["outputs"]}
    assert len(r["outputs"]) == 2 and r["outputs_delivery"] == "pending"
    assert all(o["status"] == "recovery_pending" and o["status_text"] == "待补传" for o in outs.values())
    s.db.run("UPDATE delivery_runs SET expires=? WHERE run='r1'", s.now(-1))
    r = result(c, tid)
    assert {o["status"] for o in r["outputs"]} == {"missing"} and r["outputs_delivery"] == "expired"


def member(s, c, email, projects):
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role="member", invite=False, projects=projects))
    assert r.status_code == 201, r.text
    token = email.split("@")[0]
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(token), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + token, "X-AR-Session": "1"}


def test_cross_project_member_and_client_isolation(runtime):
    s, c, _ = runtime
    for name in ("p1", "p2"):
        assert c.post("/v1/projects", headers=ADMIN, json={"name": name}).status_code == 201
    m1, m2 = member(s, c, "m1@example.org", ["p1"]), member(s, c, "m2@example.org", ["p2"])
    tid = submit(c, "claude_code", "p1")
    lease(c, tid)
    post(c, tid, ONE, CLAUDE)
    upload_output(c, tid, ONE, "secret.txt", b"p1 only", "text/plain")
    complete(c, tid, ONE, result={"final_text": "ok"})
    assert result(c, tid, m1)["outputs"][0]["status"] == "ready"
    for path in (f"/v1/tasks/{tid}/result", f"/v1/tasks/{tid}"):
        r = c.get(path, headers=m2)
        hidden = r.status_code == 404 and "download_url" not in r.text and "token_usage" not in r.text
        assert hidden
    # a connector key bound to another project: refused over MCP and HTTP, nothing leaks
    key = s.issue_client_key("p2-desk", "submitter", "program", None, None, project="p2")[1]
    kh = {"Authorization": "Bearer " + key}
    err, text = mcp_result(s, tid, kh)
    refused = bool(err) and "download_url" not in str(text) and "secret.txt" not in str(text)
    assert refused
    r = c.get(f"/v1/tasks/{tid}/result", headers=kh)
    refused = r.status_code in (403, 404) and "download_url" not in r.text
    assert refused


def test_page_shows_token_usage_next_to_model(runtime):
    from urllib.parse import urlsplit
    from playwright.sync_api import expect, sync_playwright
    s, c, _ = runtime
    who = member(s, c, "member@example.org", ["default"])

    def order(prompt, adapter):
        r = c.post("/v1/tasks", headers=who, json=dict(project="default", prompt=prompt, adapter=adapter))
        assert r.is_success, r.text
        return r.json()["id"]

    done = order("用量完整的单", "claude_code")
    lease(c, done)
    post(c, done, ONE, {"type": "system", "subtype": "init", "model": "claude-opus-5-5"}, CLAUDE)
    complete(c, done, ONE, result={"final_text": "ok"})
    none = order("未上报用量的单", "codex")
    lease(c, none)
    complete(c, none, ONE, result={"final_text": "ok"})
    expect.set_options(timeout=30_000)

    def respond(route):
        url = urlsplit(route.request.url)
        if url.hostname != "testserver":
            return route.abort()
        r = c.request(route.request.method, url.path + "?" + url.query, content=route.request.post_data_buffer,
                      headers={**who, "Content-Type": "application/json"})
        route.fulfill(status=r.status_code, body=r.content, content_type=r.headers.get("content-type", "text/plain"))

    errors = []
    shots = os.environ.get("TOKEN_USAGE_SHOTS")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        for width in (1440, 360):
            page = browser.new_page(viewport={"width": width, "height": 900})
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", respond)
            page.add_init_script("localStorage.setItem('ar_project','default')")
            page.goto("http://testserver/admin#workbench")
            expect(page.locator("#wbTotals")).to_be_visible()
            full = "输入 1000 · 输出 20 · 缓存读 600 · 缓存写 300 · 命中率 60%"
            # 工作台 → 任务详情: the row right under 执行模型
            page.locator("#bPanel .activityRow", has_text="用量完整的单").click()
            run = page.locator("#tdRun")
            expect(run).to_contain_text("Token 用量" + full)
            labels = run.locator("dt").all_inner_texts()
            assert labels[labels.index("执行模型") + 1] == "Token 用量"
            fits = page.evaluate("""() => [...document.querySelectorAll('#tdRun dd')].every(d => d.scrollWidth <= d.clientWidth + 1)
                && document.documentElement.scrollWidth <= innerWidth + 1""")
            assert fits
            if shots:
                run.scroll_into_view_if_needed()
                page.screenshot(path=f"{shots}/token_usage_task_{width}.png")
            page.click("#tdBack" if page.locator("#tdBack").is_visible() else "#tdClose")
            # 任务动态 drawer
            page.evaluate("location.hash = 'feed'")
            for tid, want in ((done, full), (none, "未上报")):
                page.locator(f'#feed .item[data-id="{tid}"]').click()
                page.click("#tdRaw")
                meta = page.locator("#dMeta")
                expect(meta).to_contain_text("Token 用量" + want)
                labels = meta.locator("dt").all_inner_texts()
                assert labels[labels.index("执行模型") + 1] == "Token 用量"      # right next to the model
                fits = page.evaluate("""() => [...document.querySelectorAll('#dMeta dd')].every(d => d.scrollWidth <= d.clientWidth + 1)
                    && document.querySelector('#detail').scrollWidth <= document.querySelector('#detail').clientWidth + 1""")
                assert fits
                if shots and tid == done:
                    page.locator("#dMeta dt", has_text="Token 用量").scroll_into_view_if_needed()
                    page.screenshot(path=f"{shots}/token_usage_drawer_{width}.png")
                page.click("#dClose")
                page.click("#tdClose")
            page.close()
        browser.close()
    assert not errors
