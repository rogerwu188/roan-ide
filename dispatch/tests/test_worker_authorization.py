"""Worker authorization across REST, MCP and settlement. Disposable database and enrollments."""
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Route


@pytest.fixture(scope="module")
def site():
    from server import app as s
    # A session manager runs once. Give this module its own, without starting background services.
    mcp, asgi = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            yield

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("AGENT_RUNTIME_API_KEY", "test-worker-admin")
        mp.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
        mp.setattr(s, "package_info", lambda: {})
        router = s.app.router
        mp.setattr(router, "lifespan_context", lifespan)
        mp.setattr(router, "routes", [Route("/mcp", endpoint=asgi), *router.routes])
        # Each module mounts the same number of routes. Reusing the previous
        # index would send requests to its already closed MCP session manager.
        mp.setattr(router, "middleware_stack", s.route_index.RouteIndex(router))
        with TestClient(s.app, headers={"Authorization": "Bearer test-worker-admin"}) as c:
            yield s, c


def enroll(c, host, name="desk"):
    code = c.post("/v1/enroll", json={}).json()["code"]
    info = {"name": name, "host": host}
    result = c.post("/w/enroll", json=dict(info, code=code)).json()
    headers = {"Authorization": "Bearer " + result["worker_token"]}
    assert c.post("/w/register", headers=headers, json=dict(info, adapters=["codex"])).status_code == 200
    return headers


@pytest.fixture
def rt(site, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_ACCESS_MODE", "enforce")
    s, c = site
    db = s.DB(str(tmp_path / "site.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    try:
        yield s, c, enroll(c, "one"), enroll(c, "two")
    finally:
        db.conn.close()


def call(c, headers, tool, **args):
    r = c.post("/mcp", headers=headers | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"},
               json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": tool, "arguments": args}})
    assert r.status_code == 200
    return r.json()["result"]


def submit(c, headers=None, **kw):
    result = c.post("/v1/tasks", headers=headers, json={"prompt": "sample order", **kw})
    assert result.status_code == 201, result.text
    return result.json()["id"]


def lease(c, headers):
    tid = submit(c, adapter="codex")
    task = c.post("/w/lease?wait=0", headers=headers, json={"worker_id": "one:desk"}).json()["task"]
    assert task and task["id"] == tid
    return tid


def test_no_ambient_project_or_site_access(rt):
    s, c, a, _ = rt
    assert c.get("/v1/me", headers=a).json()["host"] == "one"
    assert s.allowed_projects({"via": "worker", "role": "member"}) == []
    assert s.allowed_projects({"via": "unknown"}) == []
    assert s.allowed_projects({"role": "admin", "via": "key"}) is None
    for path in ("tasks", "inbox", "workers", "machines", "projects", "project-sessions",
                 "projects/default/sessions", "stats", "facets", "drain", "settings/attachments",
                 "storage", "slots", "events", "workers/one:desk/maintenance"):
        assert c.get("/v1/" + path, headers=a).status_code == 403, path


def test_foreign_order_and_download_denied(rt):
    s, c, a, b = rt
    tid = lease(c, a)
    for path in ("", "/result", "/events/recent", "/outputs/a_missing/download"):
        assert c.get(f"/v1/tasks/{tid}{path}", headers=b).status_code == 403, path
    assert c.get(f"/v1/tasks/{tid}/outputs/a_missing/download", headers=a).status_code == 404
    assert c.get(f"/v1/tasks/{tid}", headers=a).json()["prompt"] == "sample order"
    assert c.get(f"/v1/tasks/{tid}/events/recent", headers=a).status_code == 200
    s.db.run("UPDATE tasks SET status='failed',finished_at=? WHERE id=?", s.now(), tid)
    assert c.get(f"/v1/tasks/{tid}/events", headers=b).status_code == 403
    assert c.get(f"/v1/tasks/{tid}/result", headers=a).status_code == 200
    s.db.run("UPDATE tasks SET finished_at=? WHERE id=?", s.now(-3600), tid)
    assert c.get(f"/v1/tasks/{tid}", headers=a).status_code == 403
    assert c.get(f"/v1/tasks/{tid}").status_code == 200


def test_mcp_has_the_same_boundary(rt):
    _, c, a, b = rt
    tid = lease(c, a)
    for tool in ("list_workers", "list_sessions", "list_tasks", "list_projects", "list_project_sessions",
                 "list_events", "get_dispatch_rules", "list_models"):
        assert call(c, b, tool)["isError"], tool
    for tool in ("get_task_status", "get_task_result"):
        assert call(c, b, tool, task_id=tid)["isError"]
        assert not call(c, a, tool, task_id=tid).get("isError")


def test_inbox_poll_heartbeat_and_private_mail(rt):
    s, c, a, b = rt
    assert c.get("/v1/inbox/local", headers=a).json()["tasks"] == []
    tid = submit(c, target="local", kind="inbox")
    assert c.get("/v1/inbox/local", headers=a).json()["tasks"][0]["id"] == tid
    stamp = s.db.one("SELECT last_poll_at FROM inbox_sessions WHERE target='local'")
    assert stamp["last_poll_at"]
    assert c.get("/v1/inbox/local", headers=b).status_code == 403
    assert call(c, b, "check_inbox", target="local")["isError"]
    assert s.db.one("SELECT last_poll_at FROM inbox_sessions WHERE target='local'") == stamp
    assert c.get(f"/v1/tasks/{tid}", headers=b).status_code == 403
    assert c.get(f"/v1/tasks/{tid}", headers=a).status_code == 200
    assert tid in str(call(c, a, "check_inbox", target="local"))


def test_send_replay_follow_and_cancel(rt):
    _, c, a, b = rt
    args = dict(kind="inbox", target="local", idempotency_key="release-local-success", submitter="release-monitor")
    tid = submit(c, a, **args)
    assert c.post("/v1/tasks", headers=a, json=dict(args, prompt="retry")).json()["id"] == tid
    assert c.post("/v1/tasks", headers=b, json=dict(args, prompt="retry")).status_code == 409
    assert c.get(f"/v1/tasks/{tid}/result", headers=a).status_code == 200
    assert c.get(f"/v1/tasks/{tid}", headers=b).status_code == 403
    assert c.post(f"/v1/tasks/{tid}/redirect", headers=a, json={"target": "elsewhere"}).status_code == 200
    assert c.post(f"/v1/tasks/{tid}/cancel", headers=a).status_code == 200
    assert c.post("/v1/tasks", headers=a, json={"prompt": "run"}).status_code == 403
    assert not call(c, a, "submit_task", prompt="hello", target="local", kind="inbox").get("isError")


@pytest.fixture
def store(site, monkeypatch):
    from types import SimpleNamespace
    s, _ = site
    monkeypatch.setattr(s, "attachment_key", lambda tid, aid, name: f"{tid}/{aid}/{name}")
    monkeypatch.setattr(s, "storage", lambda: SimpleNamespace(
        presign=lambda *args: "https://storage.invalid/object", head_size=lambda key: 4))


def test_mail_attachments_stay_with_sender_and_recipient(rt, store):
    _, c, a, b = rt
    data = dict(name="a.txt", size=4, sha256="0"*64)
    first = c.post("/v1/attachments", headers=a, json=data).json()
    aid = first["id"]
    assert call(c, b, "complete_upload", attachment_id=aid)["isError"]
    assert c.post(f"/v1/attachments/{aid}/complete", headers=b).status_code == 403
    assert c.post(f"/v1/attachments/{aid}/complete", headers=a).status_code == 200
    assert c.post("/v1/tasks", headers=b, json=dict(prompt="ticket", kind="inbox", target="local",
                                                   attachments=[aid])).status_code == 403
    tid = submit(c, a, target="local", kind="inbox", attachments=[aid])
    assert c.get(f"/v1/tasks/{tid}", headers=b).status_code == 403
    assert c.get("/v1/inbox/local", headers=b).status_code == 200
    assert c.get(f"/v1/tasks/{tid}", headers=b).json()["attachments"][0]["id"] == aid


def test_project_registration_takes_precedence_for_duplicate_names(rt):
    s, c, a, b = rt
    s.db.run("INSERT INTO projects(name,created_at) VALUES('other',?)", s.now())
    for project, worker in (("default", "one:desk"), ("other", "two:desk")):
        s.db.run("INSERT INTO project_sessions(project,name,worker_id,adapter) VALUES(?,'same',?,'codex')",
                 project, worker)
    first = submit(c, target="same", kind="inbox")
    second = submit(c, target="same", kind="inbox", project="other")
    for headers, visible, private in ((b, second, first), (a, first, second)):
        assert [r["id"] for r in c.get("/v1/inbox/same", headers=headers).json()["tasks"]] == [visible]
        assert c.get(f"/v1/tasks/{private}", headers=headers).status_code == 403


@pytest.fixture
def loopback(site, tmp_path, monkeypatch):
    """Disposable scheduler and private disk, with no background deployments or external services."""
    import socket
    import threading
    import time

    import uvicorn

    s, c = site
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        for name, value in dict(SITE_MODE="self", SERVER_URL=url, PROJECT="sample",
                                LOCAL_DIR=tmp_path / "objects", LOCAL_RESERVE_MB=64,
                                S3_CREDS=tmp_path / "absent", WORK_ROOT=tmp_path,
                                AUTO_UPGRADE=0, WORKER_NAME="desk").items():
            monkeypatch.setenv("AGENT_RUNTIME_" + name, str(value))
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setattr(s, "_storage", None)
        db = s.DB(str(tmp_path / "local.db"))
        monkeypatch.setattr(s, "db", db, raising=False)
        server = uvicorn.Server(uvicorn.Config(s.app, lifespan="off", access_log=False, log_config=None))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started or not thread.is_alive():
                    break
                time.sleep(.05)
            assert server.started and s.worker_access.mode(db) == "enforce"
            yield s, c, url
        finally:
            server.should_exit = True
            thread.join(10)
            db.conn.close()
            assert not thread.is_alive()


def test_enrolled_worker_roundtrip(loopback, tmp_path, monkeypatch):
    """Use the real worker and HTTP client. Only the model and machine sensors are synthetic."""
    import asyncio
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import ar
    import httpx
    from worker import main

    s, c, url = loopback
    client_key = c.post("/v1/clients", json={"name": "sender", "client": "program"}).json()["key"]
    sender = {"Authorization": "Bearer " + client_key}
    code = c.post("/v1/enroll", json={}).json()["code"]
    token = c.post("/w/enroll", json=dict(code=code, host="fresh", name="desk")).json()["worker_token"]
    source = tmp_path / "source.txt"
    source.write_bytes(b"sample input")
    draft = ar.upload_file(ar.Http(url, client_key), source, None)
    size = s.attach.PART_SIZE + 1
    received = []
    appended = asyncio.Event()

    class Adapter(main.ADAPTERS["codex"]):
        async def submit(self, prompt, cwd, resume=None):
            self.addition = json.loads(prompt.splitlines()[-1]) if resume else None
            if "successor order" in prompt:
                return
            if self.addition:
                received.append(self.addition["prompt"])
                return
            received.append((Path(cwd) / "attachments" / source.name).read_text())
            await self.emit("stdout", dict(type="item.completed", item=dict(type="agent_message", text="streaming")))
            await asyncio.wait_for(appended.wait(), 20)
            out = Path(cwd) / "outputs"
            out.mkdir(exist_ok=True)
            with (out / "result.bin").open("wb") as stream:
                stream.truncate(size)

        async def result(self):
            text = (json.dumps(dict(id=self.addition["id"], state="done", reply="received"))
                    if self.addition else "finished")
            return dict(ok=True, exit_code=0, final_text=text, native_session_id="local-test")

    monkeypatch.setitem(main.ADAPTERS, "codex", Adapter)
    monkeypatch.setattr(main, "resolve_programs", lambda: {})
    monkeypatch.setattr(main.Worker, "machine_report", AsyncMock(return_value={}))
    monkeypatch.setattr(main.Worker, "rustdesk_report", AsyncMock(return_value={}))
    monkeypatch.setattr(main.upgrade, "git_state", lambda: None)
    monkeypatch.setattr(main.probes, "candidates", lambda *_: [])

    async def go():
        with monkeypatch.context() as env:
            # The server must authenticate an enrollment, never a shared environment token.
            env.setenv("AGENT_RUNTIME_WORKER_TOKEN", token)
            first = main.Worker()
            env.setenv("AGENT_RUNTIME_STATE_DIR", str(tmp_path / ".state" / ".handover"))
            successor = main.Worker()
        try:
            for w in (first, successor):
                w.host, w.adapters = "fresh", ["codex"]
            await first.register()
            assert (await first.send_heartbeat({})).is_success
            tid = submit(c, sender, adapter="codex", attachments=[draft["id"]])
            _, job = await first.poll_lease()
            assert job and job["id"] == tid
            await successor.register()
            assert first.worker_id == successor.worker_id
            assert (await first.send_heartbeat({"draining": True})).is_success
            assert (await successor.send_heartbeat({})).is_success
            next_id = submit(c, sender, adapter="codex", prompt="successor order")
            _, next_job = await successor.poll_lease()
            assert next_job and next_job["id"] == next_id
            await successor.run_task(next_job)
            assert c.get("/v1/tasks/" + next_id, headers=sender).json()["status"] == "succeeded"
            owner = dict(worker_id=first.worker_id, attempt=job["attempt"], leased_at=job["leased_at"])
            assert await first.renew_once(tid, owner) == 200
            path = f"/v1/tasks/{tid}"

            async def watch():
                async with httpx.AsyncClient(trust_env=False, timeout=25) as reader:
                    async with reader.stream("GET", url + path + "/events", headers=first.headers) as response:
                        response.raise_for_status()
                        async for line in response.aiter_lines():
                            if "streaming" in line:
                                added = await reader.post(url + path + "/append", headers=sender, json={"prompt": "follow up"})
                                assert added.status_code == 201, added.text
                                appended.set()
                                return
                        pytest.fail("SSE ended before the first output")

            await asyncio.gather(first.run_task(job), watch())
            task = c.get(path, headers=sender).json()
            assert task["status"] == "succeeded", (task["status"], task.get("error_msg"))
            assert received == ["sample input", "follow up"]
            assert task["additions"][0]["reply"] == "received"
            output, = task["outputs"]
            assert output["status"] == "ready" and output["size"] == size
            with httpx.stream("GET", output["download_url"], trust_env=False) as result:
                assert result.is_success and sum(map(len, result.iter_bytes())) == size
            facts = await successor.task_status(SimpleNamespace(dry_run=True), [tmp_path / tid])
            assert facts["tasks"][tid]["outputs"] == "uploaded"
        finally:
            await first.http.aclose()
            await successor.http.aclose()

    asyncio.run(asyncio.wait_for(go(), 75))


def test_worker_cli_restarts_only_its_own_draft(loopback, tmp_path, monkeypatch):
    import ar

    s, c, url = loopback
    auth = enroll(c, "uploader")
    client = ar.Http(url, auth["Authorization"].removeprefix("Bearer "))
    path = tmp_path / "sample.bin"
    path.write_bytes(b"sample content")
    monkeypatch.setattr(s.attach, "PART_SIZE", 8)
    request = ar.http
    parts = []

    def restart_once(method, target, headers, *args, **kwargs):
        if target.endswith("/parts"):
            assert headers["Authorization"] == auth["Authorization"]
            parts.append(target.split("/")[-2])
            if len(parts) == 1:
                return ar.Reply(409, b'{"error_code":"UPLOAD_RESTART"}')
        return request(method, target, headers, *args, **kwargs)

    monkeypatch.setattr(ar, "http", restart_once)
    draft = ar.upload_file(client, path, None)
    assert parts[0] != draft["id"] and parts[1:] == [draft["id"]] * 2
    assert s.db.one("SELECT status FROM attachments WHERE id=?", parts[0])["status"] == "deleted"
    assert s.db.one("SELECT status FROM attachments WHERE id=?", draft["id"])["status"] == "ready"


def test_cli_does_not_switch_identity_between_upload_parts(monkeypatch, tmp_path):
    import sys

    import ar

    source = tmp_path / "sample.bin"
    source.write_bytes(b"ab")
    client = ar.Http("http://localhost", "first", fallback=("http://localhost", "second"))
    monkeypatch.setattr(ar, "client", lambda: client)
    monkeypatch.setattr(sys, "argv", ["ar.py", "submit", "sample", "--file", str(source)])
    calls = []

    def request(method, url, headers, *args, **kwargs):
        calls.append(headers["Authorization"])
        if url.endswith("/healthz"):
            return ar.Reply(200, b'{}')
        if url.endswith("/attachments"):
            return ar.Reply(201, b'{"id":"draft","upload":{"multipart":true,"parts":2,"part_size":1}}')
        assert url.endswith("/parts")
        raise OSError("interrupted")

    monkeypatch.setattr(ar, "http", request)
    with pytest.raises(SystemExit, match="interrupted"):
        ar.main()
    assert calls == ["Bearer first"] * 3
