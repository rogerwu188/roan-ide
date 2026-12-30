"""第三方 API — image / video generation run by the scheduler itself (server/media.py).

Synthetic only: an isolated SQLite file, in-process HTTP and MCP calls, a local fake S3 and a local fake upstream
(127.0.0.1, no network, no billing). Keys are made-up strings; the tests assert they never appear in any
response, event, receipt, task row, printed output or the database in plain text.
"""
import asyncio
import base64
import hashlib
import json
import os
import socket
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_s3 import FakeS3  # noqa: E402
from model_policy_kit import tick  # noqa: E402
from test_d23_outputs_verification import ACCESS, SECRET, mcp_client  # noqa: E402

ADMIN = {"Authorization": "Bearer admin-media1"}
WORKER = {"Authorization": "Bearer worker-media1"}
KEY = "sk-media1-SYNTHETIC-not-a-real-key-0001"
KEY2 = "sk-media1-SYNTHETIC-replacement-0002"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-png" * 20
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"synthetic-mp4" * 40
LEAKY = "Provider error (request id: aitk-1) owner@example.org Bearer " + KEY + " api_key=" + KEY


class FakeUpstream:
    """A TeamRelay-shaped async task API (and an OpenAI images endpoint) on 127.0.0.1."""

    def __init__(self):
        self.models = ["gpt-image-2", "nano-banana-pro", "seedance-2.0", "MiniMax-H3", "kling-v2-6", "gpt-4o"]
        self.plans = {}            # model -> (statuses, result kind)
        self.create_status = 200   # 503 = temporarily down
        self.tasks, self.log, self.seq = {}, [], 0
        self.availability = True
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body, ctype="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                fake.log.append(("GET", self.path, self.headers.get("Authorization"), None))
                if self.path.startswith("/files/"):
                    return self.reply(200, PNG if self.path.endswith(".png") else MP4,
                                      "image/png" if self.path.endswith(".png") else "video/mp4")
                if self.headers.get("Authorization") not in ("Bearer " + KEY, "Bearer " + KEY2):
                    return self.reply(401, {"error": {"message": "invalid key " + str(self.headers.get("Authorization"))}})
                if self.path == "/v1/models":
                    return self.reply(200, {"object": "list", "data": [{"id": m, "object": "model"} for m in fake.models]})
                if self.path == "/v1/models/availability":
                    return self.reply(200 if fake.availability else 404, {"ok": True} if fake.availability else b"no")
                if self.path.startswith("/v1/router/") and not fake.availability:
                    return self.reply(404, b"404 page not found", "text/plain")   # an OpenAI-only gateway
                if self.path.startswith("/v1/router/tasks/"):
                    tid = self.path.rsplit("/", 1)[1]
                    t = fake.tasks.get(tid)
                    if not t:
                        return self.reply(404, {"code": 404, "message": "task not found"})
                    plan, kind = t["plan"]
                    st = plan[min(t["polls"], len(plan) - 1)]
                    t["polls"] += 1
                    body = {"task_id": tid, "status": st}
                    if st == 2:
                        body["cost"] = 1.33
                        base = f"http://127.0.0.1:{fake.port}"
                        if kind == "url":
                            body["results"] = [{"urls": [base + "/files/a.png"]}]
                        elif kind == "b64":
                            body["result"] = {"data": [{"b64_json": base64.b64encode(PNG).decode()}]}
                        elif kind == "video":
                            body["result"] = {"content": {"video_url": base + "/files/v.mp4"}, "resolution": "480p",
                                              "usage": {"total_tokens": 1000}}
                        elif kind == "odd":     # an unknown shape with an address field somewhere
                            body["output"] = {"clips": [{"play_url": base + "/files/k.mp4", "cover_url": base + "/files/c.png"}]}
                        elif kind == "none":
                            body["output"] = {"note": "done"}
                    elif st == 3:
                        body.update(code=424, fail_reason=LEAKY)
                    elif st == 4:
                        body["message"] = "cancelled by provider"
                    return self.reply(200, body)
                if self.path.startswith("/v1/router/"):
                    return self.reply(404, {"code": 404, "message": "task not found"})
                return self.reply(404, b"not found", "text/plain")

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                fake.log.append(("POST", self.path, self.headers.get("Authorization"), body))
                if self.headers.get("Authorization") not in ("Bearer " + KEY, "Bearer " + KEY2):
                    return self.reply(401, {"error": {"message": "invalid key"}})
                if self.path == "/v1/router/task/create":
                    if fake.create_status != 200:
                        return self.reply(fake.create_status, {"code": fake.create_status, "message": "busy"})
                    fake.seq += 1
                    tid = f"tsk_{fake.seq:04d}"
                    fake.tasks[tid] = {"body": body, "polls": 0,
                                       "plan": fake.plans.get(body.get("model"), ([0, 1, 2], "url"))}
                    return self.reply(200, {"code": 200, "message": "success", "task_id": tid})
                if self.path == "/v1/router/task/stop":
                    return self.reply(200, {"code": 200})
                if self.path == "/v1/images/generations":
                    return self.reply(200, {"created": 1, "data": [{"b64_json": base64.b64encode(PNG).decode()}],
                                            "usage": {"total_tokens": 10}})
                return self.reply(404, b"not found", "text/plain")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def rt(tmp_path, monkeypatch):
    fake = FakeS3(ACCESS, SECRET)
    up = FakeUpstream()
    creds = tmp_path / "s3.env"
    creds.write_text(f"- AccessKey: {ACCESS}\n- SecretKey: {SECRET}\n")
    env = {"AGENT_RUNTIME_ENV_FILE": str(tmp_path / "none"), "AGENT_RUNTIME_API_KEY": "admin-media1",
           "AGENT_RUNTIME_WORKER_TOKEN": "worker-media1", "AGENT_RUNTIME_DB": str(tmp_path / "test.db"),
           "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1", "AGENT_RUNTIME_S3_ENDPOINT": fake.endpoint,
           "AGENT_RUNTIME_S3_CREDS": str(creds), "AGENT_RUNTIME_PROJECT": "testproj"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    from server import app as s
    from server import media
    monkeypatch.setattr(s, "_storage", None)
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")), raising=False)
    monkeypatch.setattr(media, "POLL_S", 0.0)
    monkeypatch.setattr(media, "CREATE_GAP_S", 0.05)
    monkeypatch.setattr(media, "FETCH_GAP_S", 0.0)
    monkeypatch.setattr(media, "TRUST_ENV", False)
    media._inflight.clear()
    c = TestClient(s.app)
    try:
        yield SimpleNamespace(s=s, m=media, c=c, fake=fake, up=up, tmp_path=tmp_path, mp=monkeypatch)
    finally:
        c.close()
        s.db.conn.close()
        fake.close()
        up.close()


def member(s, c, email, role="member", projects=("default",)):
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role=role, invite=False, projects=list(projects)))
    assert r.status_code == 201, r.text
    token = email.split("@")[0]
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(token), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + token, "X-AR-Session": "1"}


def client_key(c, name, project=None):
    r = c.post("/v1/clients", headers=ADMIN, json={"name": name} | ({"project": project} if project else {}))
    assert r.status_code == 201, r.text
    return {"Authorization": "Bearer " + r.json()["key"]}


def add_provider(rt, name="Hops", key=KEY, url=None):
    r = rt.c.post("/v1/media/providers", headers=ADMIN, json={"name": name, "base_url": (url or rt.up.url) + "/v1",
                                                                "api_key": key})
    assert r.status_code == 201, r.text
    return r.json()


def drive(rt, tid, limit=8.0):
    """Run the media loop's steps until the task is finished (what the server's background loop does)."""
    end = time.monotonic() + limit
    while time.monotonic() < end:
        asyncio.run(rt.m.run_due())
        t = rt.s.db.one("SELECT status FROM tasks WHERE id=?", tid)
        if t["status"] != "running":
            return t["status"]
        time.sleep(0.02)
    raise AssertionError("media task did not finish")


def no_secret(*texts):
    for text in texts:
        blob = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
        for secret in (KEY, KEY2, "owner@example.org"):
            assert secret not in blob, "secret leaked"


def db_text(s):
    return "\n".join(s.db.conn.iterdump())


def mcp_tools(s, headers=ADMIN):
    from contextlib import asynccontextmanager
    from fastapi import FastAPI
    from starlette.routing import Route
    from test_d23_outputs_verification import MCP_H
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as client:
        r = client.post("/mcp", headers=MCP_H | headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 200, r.text
        return {t["name"]: SimpleNamespace(**t) for t in r.json()["result"]["tools"]}


# ---- configuration (admin only, key write-only)

def test_admin_only_and_key_write_only(rt):
    s, c = rt.s, rt.c
    mem = member(s, c, "m1@example.org")
    ck = client_key(c, "dispatcher")
    body = {"name": "Hops", "base_url": rt.up.url, "api_key": KEY}
    for h in (mem, ck):
        assert c.get("/v1/media/providers", headers=h).status_code == 403
        assert c.post("/v1/media/providers", headers=h, json=body).status_code == 403
        assert c.post("/v1/media/providers/test", headers=h, json=body).status_code == 403
    created = add_provider(rt)
    assert created["key_set"] is True and created["base_url"] == rt.up.url   # /v1 suffix normalized
    assert created["counts"]["image"] == 2 and created["counts"]["video"] == 3 and created["counts"]["other"] == 1
    assert created["test"]["ok"] and created["protocol"] == "async_task"
    pid = created["id"]
    for h in (mem, ck):
        assert c.put(f"/v1/media/providers/{pid}", headers=h, json={"name": "x"}).status_code == 403
        assert c.delete(f"/v1/media/providers/{pid}", headers=h).status_code == 403
    listing = c.get("/v1/media/providers", headers=ADMIN)
    assert listing.status_code == 200 and listing.json()["providers"][0]["key_set"] is True
    no_secret(listing.text, created)
    assert "api_key" not in listing.text and "key_ct" not in listing.text
    # stored encrypted (key_vault material 0600 in a 0700 directory), never in plain text
    assert KEY not in db_text(s)
    row = s.db.one("SELECT key_alg, key_ct FROM media_providers WHERE id=?", pid)
    assert row["key_alg"] == "AESGCM-256" and row["key_ct"]
    mat = s.key_vault.material_path(s.agent_key_db_path(), "media-api:" + s.project())
    assert stat.S_IMODE(os.stat(mat).st_mode) == 0o600 and stat.S_IMODE(os.stat(mat.parent).st_mode) == 0o700
    # rewriting the key replaces it; an empty key leaves it as is; the upstream gets the new one
    r = c.put(f"/v1/media/providers/{pid}", headers=ADMIN, json={"api_key": KEY2})
    assert r.status_code == 200 and r.json()["key_set"]
    no_secret(r.text)
    assert c.put(f"/v1/media/providers/{pid}", headers=ADMIN, json={"name": "Hops2", "api_key": ""}).json()["name"] == "Hops2"
    t = c.post("/v1/media/providers/test", headers=ADMIN, json={"provider_id": pid})
    assert t.status_code == 200 and t.json()["ok"]
    assert rt.up.log[-1][2] == "Bearer " + KEY2
    # defaults: chosen from the list, else the first of the kind
    r = c.put(f"/v1/media/providers/{pid}", headers=ADMIN, json={"default_video": "MiniMax-H3"}).json()
    assert r["effective_video"] == "MiniMax-H3" and r["effective_image"] == "gpt-image-2"
    # delete
    assert c.delete(f"/v1/media/providers/{pid}", headers=ADMIN).json()["ok"]
    assert c.get("/v1/media/providers", headers=ADMIN).json()["providers"] == []


# ---- lenient address

ADDR_FORMS = ["relay.example.com", "https://relay.example.com/", "https://relay.example.com/v1", "https://relay.example.com/admin"]


def test_address_forms_normalize_to_one_base():
    from server import media
    for raw in ADDR_FORMS + ["  relay.example.com/v1/ ", "https://relay.example.com//v1//", "https://relay.example.com:443/v1/models",
                             "https://relay.example.com/console?tab=keys#x", "https://relay.example.com/docs/quickstart",
                             "relay.example.com/admin/"]:
        base, origin = media.parse_base(raw)
        assert origin == "https://relay.example.com", raw
        assert base in ("https://relay.example.com", "https://relay.example.com/admin", "https://relay.example.com/console",
                        "https://relay.example.com/docs/quickstart"), (raw, base)
    # the four forms the admin types: the bare-domain ones are already the canonical base; the page address falls
    # back to it (test_connection below), so all four end at one address and one set of endpoint paths
    for raw in ADDR_FORMS[:3]:
        base = media.norm_base(raw)
        assert base == "https://relay.example.com" and media.address(base) == "relay.example.com"
        assert media.api_url(base, "models") == "https://relay.example.com/v1/models"
        assert media.api_url(base, "router/task/create") == "https://relay.example.com/v1/router/task/create"
        assert media.api_url(base + "/", "/images/generations") == "https://relay.example.com/v1/images/generations"
    assert media.parse_base(ADDR_FORMS[3]) == ("https://relay.example.com/admin", "https://relay.example.com")
    for raw in ADDR_FORMS + ["relay.example.com/v1/v1", "https://relay.example.com/gw/v1"]:
        for path in ("models", "router/tasks/t1"):
            u = media.api_url(media.norm_base(raw), path)
            assert "/v1/v1" not in u and "//" not in u.split("://", 1)[1], (raw, u)
    assert media.norm_base("https://relay.example.com/gw/v1/") == "https://relay.example.com/gw"   # a gateway under a path
    assert media.norm_base("relay.example.com:8443") == "https://relay.example.com:8443"
    # only https; plain http just for this machine (tests)
    assert media.norm_base("http://127.0.0.1:8080/v1") == "http://127.0.0.1:8080"
    assert media.norm_base("http://localhost:9/") == "http://localhost:9"
    bad = {"http://relay.example.com": "https:// 开头", "ftp://relay.example.com": "仅支持 HTTPS", "ftp:relay.example.com": "仅支持 HTTPS",
           "ws://relay.example.com": "仅支持 HTTPS", "https://u:p@relay.example.com": "账号或密码", "teamrelay": "域名",
           "https://": "域名", "": "请填写", "hops api.com": "空格", "https://relay.example.com:99999": "无效"}
    for raw, why in bad.items():
        with pytest.raises(Exception) as e:
            media.parse_base(raw)
        d = e.value.detail
        assert d["error_code"] == "MEDIA_BAD_URL" and why in d["error_msg"] and "relay.example.com" in d["error_msg"], (raw, d)


def test_four_forms_reach_one_endpoint(monkeypatch):
    """relay.example.com, https://relay.example.com/, https://relay.example.com/v1, https://relay.example.com/admin: each ends at the base
    https://relay.example.com and asks https://relay.example.com/v1/models -- an in-process transport stands in for the
    network, no request leaves this machine."""
    import httpx
    from server import media
    seen = []

    def handler(req):
        seen.append(str(req.url))
        if req.headers.get("authorization") != "Bearer " + KEY:
            return httpx.Response(401, json={"error": {"message": "bad key"}})
        if str(req.url) == "https://relay.example.com/v1/models":
            return httpx.Response(200, json={"object": "list", "data": [{"id": "gpt-image-2"}, {"id": "seedance-2.0"}]})
        if str(req.url) == "https://relay.example.com/v1/models/availability":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, text="404 page not found")

    monkeypatch.setattr(media, "client", lambda timeout=media.HTTP_TIMEOUT: httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=False))
    for raw in ADDR_FORMS:
        seen.clear()
        res = media.test_connection(raw, KEY)
        assert res["ok"] and res["base_url"] == "https://relay.example.com", (raw, res)
        assert "https://relay.example.com/v1/models" in seen, (raw, seen)
        assert media.test_view(res)["address"] == "relay.example.com"
        assert all("/v1/v1" not in u and "//" not in u.split("://", 1)[1] for u in seen), seen
        if raw.endswith("/admin"):
            assert seen[0] == "https://relay.example.com/admin/v1/models" and res["note"] == "已改用 relay.example.com 作为接口地址"
        else:
            assert seen[0] == "https://relay.example.com/v1/models" and "note" not in res


def test_page_address_falls_back_to_domain(rt):
    c = rt.c
    for page in ("/admin", "/console", "/docs/quickstart"):
        t = c.post("/v1/media/providers/test", headers=ADMIN, json={"base_url": rt.up.url + page, "api_key": KEY}).json()
        assert t["ok"] and t["base_url"] == rt.up.url and t["note"] == f"已改用 {rt.up.url} 作为接口地址", t
    assert ("GET", "/admin/v1/models", "Bearer " + KEY, None) in rt.up.log   # tried as given first
    assert not any("/v1/v1" in x[1] or "//" in x[1] for x in rt.up.log)
    # an address that answers as given is kept as given, with no note
    t = c.post("/v1/media/providers/test", headers=ADMIN, json={"base_url": rt.up.url + "/v1/", "api_key": KEY}).json()
    assert t["ok"] and t["base_url"] == rt.up.url and "note" not in t
    # saving a page address stores the domain; the list shows the normalized address
    r = c.post("/v1/media/providers", headers=ADMIN, json={"name": "Hops", "base_url": rt.up.url + "/admin",
                                                            "api_key": KEY})
    assert r.status_code == 201, r.text
    p = r.json()
    assert p["base_url"] == rt.up.url and p["address"] == rt.up.url and p["test"]["note"].startswith("已改用")
    assert c.get("/v1/media/providers", headers=ADMIN).json()["providers"][0]["base_url"] == rt.up.url
    # editing it to another page address does the same
    r = c.put(f"/v1/media/providers/{p['id']}", headers=ADMIN, json={"base_url": rt.up.url + "/console/"}).json()
    assert r["base_url"] == rt.up.url
    # neither the page nor the domain answers: a clear failure, nothing switched
    t = c.post("/v1/media/providers/test", headers=ADMIN,
               json={"base_url": rt.up.url + "/admin", "api_key": KEY + "x"}).json()
    assert not t["ok"] and "note" not in t and "连接失败" in t["error"]
    no_secret(json.dumps(t))
    # with https the list shows just the domain
    from server import media
    assert media.provider_view(dict(s_row(rt, p["id"]), base_url="https://relay.example.com"))["address"] == "relay.example.com"


def s_row(rt, pid):
    return rt.s.db.one("SELECT * FROM media_providers WHERE id=?", pid)


def test_connection_test_results_and_failures(rt):
    c = rt.c
    ok = c.post("/v1/media/providers/test", headers=ADMIN, json={"base_url": rt.up.url, "api_key": KEY}).json()
    assert ok["ok"] and ok["status"] == 200 and ok["protocol"] == "async_task"
    assert ok["image_models"] == ["gpt-image-2", "nano-banana-pro"]
    assert ok["video_models"] == ["seedance-2.0", "MiniMax-H3", "kling-v2-6"]
    assert ok["counts"] == {"image": 2, "video": 3, "audio": 0, "other": 1}
    bad = c.post("/v1/media/providers/test", headers=ADMIN, json={"base_url": rt.up.url, "api_key": KEY + "x"})
    assert bad.status_code == 200 and not bad.json()["ok"] and bad.json()["status"] == 401
    assert "HTTP 401" in bad.json()["error"]
    no_secret(bad.text)
    assert "sk-media1" not in bad.text   # the wrong key echoed back by upstream is scrubbed too
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        dead = sock.getsockname()[1]
    down = c.post("/v1/media/providers/test", headers=ADMIN,
                  json={"base_url": f"http://127.0.0.1:{dead}", "api_key": KEY}).json()
    assert not down["ok"] and down["error"].startswith("连接失败")
    # a gateway whose router path is plainly missing speaks OpenAI images
    rt.up.availability = False
    rt.up.models = ["dall-e-3"]
    r = c.post("/v1/media/providers/test", headers=ADMIN, json={"base_url": rt.up.url, "api_key": KEY}).json()
    assert r["ok"] and r["image_models"] == ["dall-e-3"] and r["protocol"] == "openai_images"


# ---- generation

def test_image_url_flow_http(rt):
    s, c = rt.s, rt.c
    add_provider(rt)
    ck = client_key(c, "painter")
    r = c.post("/v1/media/image", headers=ck, json={"prompt": "一只橘猫", "aspect_ratio": "1:1"})
    assert r.status_code == 201, r.text
    out = r.json()
    tid = out["task_id"]
    assert out["status"] == "running" and out["model"] == "gpt-image-2" and out["machine"] == "第三方 API · Hops"
    assert out["type_label"] == "媒体生成" and out["submitter"] == "painter" and out["project"] == "default"
    assert out["task_type"] == "design" and "按量计费" in out["execution_route"]
    # listed like any task, never leasable by a worker, takes no slot
    row = next(t for t in c.get("/v1/tasks", headers=ADMIN).json()["tasks"] if t["id"] == tid)
    assert row["kind"] == "media" and row["worker_label"] == "第三方 API · Hops" and row["type_label"] == "媒体生成"
    assert c.post("/w/register", headers=WORKER, json=dict(host="one", name="w", max_concurrency=2,
                  adapters=["claude_code", "codex"], features=["attachments"])).is_success
    assert c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": "one:w"}).json().get("task") is None
    assert drive(rt, tid) == "succeeded"
    create = next(x for x in rt.up.log if x[1] == "/v1/router/task/create")
    assert create[2] == "Bearer " + KEY
    assert create[3] == {"model": "gpt-image-2", "task": "Txt2Img", "input": {"prompt": "一只橘猫", "aspect_ratio": "1:1"}}
    d = c.get(f"/v1/tasks/{tid}", headers=ck).json()
    assert d["status"] == "succeeded" and d["worker_label"] == "第三方 API · Hops"
    assert d["media"]["count"] == 1 and d["media"]["billing"] == {"cost": 1.33} and d["media"]["upstream_status"] == 2
    [o] = d["outputs"]
    assert o["name"] == "image-1.png" and o["status"] == "ready" and o["mime"] == "image/png"
    got = c.get(o["download_path"], headers=ck)
    assert got.status_code == 200 and got.content == PNG
    res = c.get(f"/v1/tasks/{tid}/result", headers=ck).json()
    assert res["outputs"][0]["name"] == "image-1.png" and "1 张图片" in res["result"]["final_text"]
    ev = c.get("/v1/events", headers=ck).json()["events"]
    fin = [e for e in ev if e["task_id"] == tid and e["type"] == "finished"]
    assert fin and fin[0]["status"] == "succeeded" and fin[0]["outputs"][0]["name"] == "image-1.png"
    assert [e["type"] for e in ev if e["task_id"] == tid][:2] == ["accepted", "started"]
    use = c.get("/v1/stats/usage?days=7", headers=ADMIN).json()["media"]
    assert use["projects"] == [{"project": "default", "n": 1, "total": 1}]
    assert use["submitters"] == [{"submitter": "painter", "n": 1, "total": 1}]
    no_secret(d, res, ev, c.get("/v1/tasks", headers=ADMIN).text,
              c.get(f"/v1/tasks/{tid}/events/recent", headers=ADMIN).text, db_text(s))


def test_b64_video_and_mcp_tools(rt):
    s, c = rt.s, rt.c
    add_provider(rt)
    tick(s, "image", "nano-banana-pro")
    rt.up.plans["nano-banana-pro"] = ([1, 2], "b64")
    tick(rt.s, "image", "nano-banana-pro")          # the provider has it; an administrator still has to open it
    assert rt.s.model_policy.group(rt.s, "video")["default"] == "MiniMax-H3"        # offered, and no channel default is set
    tick(rt.s, "video", default="seedance-2.0")
    rt.up.plans["seedance-2.0"] = ([0, 1, 1, 2], "video")
    with mcp_client(s, ADMIN) as call:
        models = call("list_media_models")
        assert models["configured"] and models["default_image"] == "gpt-image-2" and models["default_video"] == "seedance-2.0"
        assert "语音" in models["audio"]
        img = call("generate_image", prompt="海报", model="nano-banana-pro")
        vid = call("generate_video", prompt="海浪", images=["https://example.invalid/first.png"], duration=5,
                   resolution="480p", generate_audio=False)
        assert drive(rt, img["task_id"]) == "succeeded" and drive(rt, vid["task_id"]) == "succeeded"
        bodies = {b["model"]: b for m, p, a, b in rt.up.log if p == "/v1/router/task/create"}
        assert bodies["nano-banana-pro"]["input"] == {"prompt": "海报", "aspect_ratio": "1:1", "resolution": "2K"}
        assert bodies["seedance-2.0"] == {"model": "seedance-2.0", "task": "Img2Video", "input": {
            "prompt": "海浪", "images": ["https://example.invalid/first.png"], "resolution": "480p", "duration": 5,
            "generate_audio": False}}
        st = call("get_task_status", task_id=vid["task_id"])
        assert st["outputs"][0]["name"] == "video-1.mp4" and st["media"]["seconds"] == 5
        assert st["media"]["billing"]["cost"] == 1.33 and st["media"]["billing"]["usage"] == {"total_tokens": 1000}
        res = call("get_task_result", task_id=img["task_id"])
        assert res["outputs"][0]["name"] == "image-1.png" and res["status"] == "succeeded"
        assert c.get(res["outputs"][0]["download_path"], headers=ADMIN).content == PNG
        assert s.db.one("SELECT source FROM tasks WHERE id=?", img["task_id"])["source"] == "mcp"


def test_attachment_reference_and_unknown_shape(rt):
    s, c = rt.s, rt.c
    add_provider(rt)
    data = b"\x89PNG\r\n\x1a\nref"
    r = c.post("/v1/attachments", headers=ADMIN, json={"name": "ref.png", "size": len(data),
                                                        "sha256": hashlib.sha256(data).hexdigest(), "mime": "image/png"})
    assert r.status_code == 201, r.text
    a = r.json()
    import httpx
    assert httpx.put(a["upload"]["url"], content=data, headers=a["upload"]["headers"]).status_code == 200
    assert c.post(f"/v1/attachments/{a['id']}/complete", headers=ADMIN, json={}).is_success
    tick(s, "video", "kling-v2-6", "MiniMax-H3")
    rt.up.plans["kling-v2-6"] = ([2], "odd")
    tick(s, "video", "kling-v2-6", "MiniMax-H3")
    out = c.post("/v1/media/video", headers=ADMIN, json={"prompt": "动起来", "model": "kling-v2-6", "images": [a["id"]]}).json()
    assert drive(rt, out["task_id"]) == "succeeded"
    body = next(b for m, p, au, b in rt.up.log if p == "/v1/router/task/create")
    assert body["task"] == "Img2Video" and body["input"]["images"][0].startswith(rt.fake.endpoint)
    d = c.get(f"/v1/tasks/{out['task_id']}", headers=ADMIN).json()
    assert [o["name"] for o in d["outputs"]] == ["video-1.mp4"]   # play_url found, cover_url skipped
    rt.up.plans["MiniMax-H3"] = ([2], "none")
    out = c.post("/v1/media/video", headers=ADMIN, json={"prompt": "x", "model": "MiniMax-H3"}).json()
    assert drive(rt, out["task_id"]) == "failed"
    t = s.db.one("SELECT error_code, error_msg FROM tasks WHERE id=?", out["task_id"])
    assert t["error_code"] == "MEDIA_FORMAT_UNSUPPORTED" and "暂不支持该模型的返回格式。" in t["error_msg"]
    bad = c.post("/v1/media/image", headers=ADMIN, json={"prompt": "x", "images": ["file:///etc/passwd"]})
    assert bad.status_code == 400 and bad.json()["error_code"] == "MEDIA_BAD_IMAGE"


@pytest.mark.parametrize("final,code,text", [(3, "MEDIA_UPSTREAM_FAILED", "上游状态 3"),
                                             (4, "MEDIA_UPSTREAM_CANCELLED", "上游状态 4")])
def test_upstream_failure_and_cancel(rt, capsys, final, code, text):
    s, c = rt.s, rt.c
    add_provider(rt)
    rt.up.plans["gpt-image-2"] = ([0, final], "url")
    ck = client_key(c, "painter")
    tid = c.post("/v1/media/image", headers=ck, json={"prompt": "x"}).json()["task_id"]
    assert drive(rt, tid) == "failed"
    d = c.get(f"/v1/tasks/{tid}", headers=ck).json()
    assert d["error_code"] == code and text in d["error_msg"] and d["media"]["upstream_status"] == final
    if final == 3:
        assert "aitk-1" in d["error_msg"]      # the provider's request id stays (useful), the rest is scrubbed
    ev = c.get("/v1/events", headers=ck).json()["events"]
    fin = next(e for e in ev if e["task_id"] == tid and e["type"] == "finished")
    assert fin["status"] == "failed" and fin["error_code"] == code
    printed = capsys.readouterr()
    no_secret(d, ev, db_text(s), printed.out, printed.err)


def test_create_unreachable_fails_within_the_limit(rt):
    s, c = rt.s, rt.c
    rt.mp.setattr(rt.m, "CREATE_RETRY_S", 0.4)
    p = add_provider(rt)
    rt.up.create_status = 503
    t0 = time.monotonic()
    tid = c.post("/v1/media/image", headers=ADMIN, json={"prompt": "x"}).json()["task_id"]
    assert drive(rt, tid) == "failed" and time.monotonic() - t0 < 5
    t = s.db.one("SELECT error_code, error_msg FROM tasks WHERE id=?", tid)
    assert t["error_code"] == "MEDIA_UNREACHABLE" and "HTTP 503" in t["error_msg"]
    creates = [x for x in rt.up.log if x[1] == "/v1/router/task/create"]
    assert len(creates) >= 2                       # it retried
    # connection refused: same rule
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        dead = sock.getsockname()[1]
    s.db.run("UPDATE media_providers SET base_url=? WHERE id=?", f"http://127.0.0.1:{dead}", p["id"])
    t0 = time.monotonic()
    tid = c.post("/v1/media/image", headers=ADMIN, json={"prompt": "x"}).json()["task_id"]
    assert drive(rt, tid) == "failed" and time.monotonic() - t0 < 5
    assert s.db.one("SELECT error_code FROM tasks WHERE id=?", tid)["error_code"] == "MEDIA_UNREACHABLE"


def test_restart_continues_polling(rt):
    s, c = rt.s, rt.c
    add_provider(rt)
    rt.up.plans["gpt-image-2"] = ([0, 1, 1, 1, 2], "url")
    tid = c.post("/v1/media/image", headers=ADMIN, json={"prompt": "x"}).json()["task_id"]
    asyncio.run(rt.m.run_due())   # created upstream
    asyncio.run(rt.m.run_due())   # first poll
    job = s.db.one("SELECT phase, upstream_task_id FROM media_jobs WHERE task_id=?", tid)
    assert job["phase"] == "poll" and job["upstream_task_id"] == "tsk_0001"
    # "restart": a new process opens the database; its lifespan starts the media loop, which carries on
    s.db.conn.close()
    rt.m._inflight.clear()
    rt.mp.setattr(rt.m, "TICK_S", 0.05)
    # A restarted process gets a fresh MCP session manager. Each instance can run only once.
    server, _ = s.mcp_app.build(s, s.bearer_user)
    rt.mp.setattr(s, "mcp_server", server)
    with TestClient(s.app) as c2:
        end = time.monotonic() + 20
        while time.monotonic() < end and s.db.one("SELECT status FROM tasks WHERE id=?", tid)["status"] == "running":
            time.sleep(0.05)
        d = c2.get(f"/v1/tasks/{tid}", headers=ADMIN).json()
    assert d["status"] == "succeeded" and d["outputs"][0]["name"] == "image-1.png"
    assert sum(1 for x in rt.up.log if x[1] == "/v1/router/task/create") == 1   # not created twice


def test_not_configured_no_model_and_speech(rt):
    s, c = rt.s, rt.c
    for path in ("/v1/media/image", "/v1/media/video"):
        r = c.post(path, headers=ADMIN, json={"prompt": "x"})
        assert r.status_code == 409 and r.json()["error_msg"] == "尚未接入第三方 API，请联系管理员添加。"
    assert c.get("/v1/media/models", headers=ADMIN).json()["message"] == "尚未接入第三方 API，请联系管理员添加。"
    with mcp_client(s, ADMIN) as call:
        with pytest.raises(AssertionError, match="尚未接入第三方 API"):
            call("generate_image", prompt="x")
    rt.up.models = ["gpt-image-2"]
    add_provider(rt)
    r = c.post("/v1/media/video", headers=ADMIN, json={"prompt": "x"})
    assert r.status_code == 404 and r.json()["error_msg"] == "已接入的第三方 API 不支持该类模型。"
    r = c.post("/v1/media/image", headers=ADMIN, json={"prompt": "x", "model": "nope"})
    assert r.status_code == 400 and "gpt-image-2" in r.json()["error_msg"]
    r = c.post("/v1/media/speech", headers=ADMIN, json={"text": "你好"})
    assert r.status_code == 404 and r.json()["error_msg"] == "已接入的第三方 API 不支持语音模型。"
    assert s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == 0


def test_openai_images_fallback(rt):
    s, c = rt.s, rt.c
    rt.up.availability = False
    rt.up.models = ["dall-e-3"]
    p = add_provider(rt, name="Other")
    assert p["protocol"] == "openai_images"
    tid = c.post("/v1/media/image", headers=ADMIN, json={"prompt": "x", "resolution": "1024x1024"}).json()["task_id"]
    assert drive(rt, tid) == "succeeded"
    body = next(b for m, pth, a, b in rt.up.log if pth == "/v1/images/generations")
    assert body == {"model": "dall-e-3", "prompt": "x", "n": 1, "size": "1024x1024"}
    d = c.get(f"/v1/tasks/{tid}", headers=ADMIN).json()
    assert d["outputs"][0]["name"] == "image-1.png" and d["media"]["billing"] == {"usage": {"total_tokens": 10}}


def test_order_and_project_rules(rt):
    s, c = rt.s, rt.c
    add_provider(rt, name="A")
    rt.up.models = ["seedream-4"]
    add_provider(rt, name="B")
    assert c.post("/v1/projects", headers=ADMIN, json={"name": "studio"}).status_code == 201
    ck = client_key(c, "studio-bot", project="studio")
    out = c.post("/v1/media/image", headers=ck, json={"prompt": "x"}).json()
    assert out["provider"] == "A" and out["project"] == "studio"            # the first entry wins
    r = c.post("/v1/media/image", headers=ck, json={"prompt": "x", "model": "seedream-4"})
    assert r.status_code == 400 and r.json()["error_code"] == "MODEL_NOT_ALLOWED"   # offered by B, not opened
    tick(s, "image", "seedream-4")
    out = c.post("/v1/media/image", headers=ck, json={"prompt": "x", "model": "seedream-4"}).json()
    assert out["provider"] == "B"
    r = c.post("/v1/media/image", headers=ck, json={"prompt": "x", "project": "default"})
    assert r.status_code in (400, 403) and r.json()["error_code"] in ("PROJECT_MISMATCH", "PROJECT_FORBIDDEN")


def test_dispatch_rule_text_and_tools(rt):
    s = rt.s
    rule = "直接用 submit_task 一句话派单，自动分流生图、生视频、编程和其他任务。"
    with mcp_client(s, ADMIN) as call:
        assert rule in call("get_dispatch_rules")["rules"]
    tools = mcp_tools(s)
    for name in ("list_media_models", "generate_image", "generate_video"):
        assert name in tools and rule in tools[name].description
    assert rule in tools["submit_task"].description
    assert "不要用 submit_task" not in tools["submit_task"].description
    assert len(tools["generate_image"].description) < 120
    assert len(tools["generate_video"].description) < 120
    with mcp_client(s, ADMIN) as call:
        t = call("submit_task", prompt="海浪", task_type="video")
        assert t["task_type"] == "video" and t["error_code"] == "MEDIA_NOT_CONFIGURED"


def test_worker_token_and_ar_cli(rt, monkeypatch, capsys):
    s, c = rt.s, rt.c
    add_provider(rt)
    code = c.post("/v1/enroll", headers=ADMIN, json={}).json()["code"]
    tok = c.post("/w/enroll", json={"code": code, "name": "w1", "host": "mac-one"}).json()["worker_token"]
    worker = {"Authorization": "Bearer " + tok}
    r = c.post("/w/register", headers=worker, json=dict(host="mac-one", name="w1", max_concurrency=2,
                                                       adapters=["claude_code"], features=["attachments"]))
    assert r.is_success, r.text
    out = c.post("/v1/media/image", headers=worker, json={"prompt": "x"})
    assert out.status_code == 201, out.text
    assert out.json()["submitter"] and s.db.one("SELECT created_by FROM tasks WHERE id=?",
                                                out.json()["task_id"])["created_by"].startswith("worker:")
    import ar

    class Http:
        fallback = None

        def get(self, path, **kw):
            r = c.get(path, headers=worker)
            return SimpleNamespace(status_code=r.status_code, json=r.json, text=r.text)

        def post(self, path, json=None, **kw):
            r = c.post(path, headers=worker, json=json)
            return SimpleNamespace(status_code=r.status_code, json=r.json, text=r.text)

    monkeypatch.setattr(ar, "client", lambda: Http())
    for argv in (["ar.py", "media", "models"],
                 ["ar.py", "media", "image", "一只猫", "--aspect-ratio", "1:1"],
                 ["ar.py", "media", "video", "海浪", "--duration", "5", "--image", "https://example.invalid/a.png"]):
        monkeypatch.setattr(sys, "argv", argv)
        ar.main()
    text = capsys.readouterr().out
    assert "gpt-image-2" in text and text.count("\"task_id\"") == 2
    rows = s.db.all("SELECT prompt FROM tasks WHERE kind='media' ORDER BY created_at")
    assert [r["prompt"] for r in rows] == ["x", "一只猫", "海浪"]
    no_secret(text)


def test_safety_provider_refusal_on_media_job(rt, monkeypatch):
    import httpx
    s, c = rt.s, rt.c
    provider = add_provider(rt)
    auth = member(s, c, "member@example.org")
    r = c.post("/v1/media/image", headers=auth, json=dict(prompt="synthetic graphic", model="gpt-image-2"))
    tid = r.json()["task_id"]
    calls = []

    def rejected(*args, **kwargs):
        calls.append(1)
        return httpx.Response(400, json={"error": {"code": "content_policy_violation"}})

    monkeypatch.setattr(httpx.Client, "post", rejected)
    asyncio.run(rt.m.run_job(tid))
    assert len(calls) == 1
    assert s.get_task(tid)["error_code"] == "CONTENT_BLOCKED"
    event = s.db.one("SELECT * FROM safety_events")
    assert event["channel_id"] == provider["id"] and event["account"] == "Hops"
    assert event["task_id"] == tid and event["member_id"] and event["access_method"] == "web"
