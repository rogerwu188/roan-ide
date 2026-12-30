"""立即清理: POST /v1/machines/{host}/cleanup (admin only) -> cleanup_now once at the next heartbeat -> report back."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

from server import app as server
from page_source import chinese

ADMIN = {"Authorization": "Bearer test-admin-cleanup"}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin-cleanup")
    db = server.DB(str(tmp_path / "cleanup.db"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "package_info", lambda: {})
    for wid, host, hb in (("w", "local", server.now()), ("w2", "away", server.now(-3600))):
        db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
                  VALUES(?,?,?,'["codex"]','["prep"]','online',8,?)""", wid, wid, host, hb)
    db.run("UPDATE workers SET status='offline' WHERE id='w2'")
    db.run("INSERT INTO meta(key,value) VALUES(?,?)", server.SHARED_GRACE_KEY, server.now())
    yield db
    db.conn.close()


def beat(mb, cleanup=None):
    return asyncio.run(server.heartbeat(server.HeartbeatIn(
        worker_id="w", machine={"disk_free_mb": mb}, cleanup=cleanup)))


def report(request_id, at=1_800_000_000):
    return dict(at=at, request_id=request_id, removed=3, freed_bytes=2 * 2**30, free_bytes=30 * 2**30)


def test_permissions(runtime):
    c = TestClient(server.app)
    path = "/v1/machines/local/cleanup"
    assert c.post(path).status_code == 401
    member = server.issue_client_key("desk", "submitter", "program", None, None, project="default")[1]
    r = c.post(path, headers={"Authorization": "Bearer " + member})
    assert r.status_code == 403 and r.json()["error_code"] == "ADMIN_ONLY"
    assert not runtime.one("SELECT pending FROM disk_policy WHERE host='local'")
    assert c.post("/v1/machines/nowhere/cleanup", headers=ADMIN).status_code == 404
    r = c.post("/v1/machines/away/cleanup", headers=ADMIN)
    assert r.status_code == 409 and r.json()["error_code"] == "MACHINE_OFFLINE"
    r = c.post(path, headers=ADMIN)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "pending" and body["request_id"] and not body["already_pending"]
    row = runtime.one("SELECT * FROM disk_cleanup_requests WHERE id=?", body["request_id"])
    assert row["host"] == "local" and json.loads(row["tickets"]) == []
    assert runtime.one("SELECT pending FROM disk_policy WHERE host='local'")["pending"] == body["request_id"]
    # asked again before the machine picked it up: the same request, not a second one
    again = c.post(path, headers=ADMIN).json()
    assert again["request_id"] == body["request_id"] and again["already_pending"]
    assert runtime.one("SELECT COUNT(*) n FROM disk_cleanup_requests")["n"] == 1


def test_pending_once_and_report(runtime):
    rid = server.op_cleanup_machine("local", {"role": "admin", "name": "admin"})["request_id"]
    assert server.machine_view("local")["cleanup_request"]["requested_at"]
    cmd = beat(50 * 1024)
    assert cmd["cleanup_now"] and cmd["cleanup_id"] == rid
    assert not beat(50 * 1024).get("cleanup_now")   # delivered once
    assert server.machine_view("local")["cleanup_request"]   # still waiting for the report
    for _ in range(2):   # the worker repeats its last report on every heartbeat
        assert not beat(30 * 1024, report(rid)).get("cleanup_now")
    view = server.machine_view("local")
    assert "cleanup_request" not in view
    assert view["cleanup"] == {"at": 1_800_000_000, "removed": 3, "freed_bytes": 2 * 2**30, "free_bytes": 30 * 2**30}
    assert not runtime.one("SELECT 1 FROM disk_cleanup_requests")
    assert not runtime.one("SELECT 1 FROM machine_cleanup_manual")
    # once delivered, a new click queues a new cleanup
    rid2 = server.op_cleanup_machine("local", {"role": "admin", "name": "admin"})["request_id"]
    assert rid2 != rid and beat(30 * 1024)["cleanup_id"] == rid2


def test_manual_survives_low_disk(runtime):
    rid = server.op_cleanup_machine("local", {"role": "admin", "name": "admin"})["request_id"]
    # the machine drops below the red line before picking it up: one cleanup, the alert waits for it
    beat_low = asyncio.run(server.heartbeat(server.HeartbeatIn(worker_id="w", machine={"disk_free_mb": 1024})))
    assert beat_low["cleanup_now"] and beat_low["cleanup_id"] == rid
    assert server.low_disk("local")
    tickets = json.loads(runtime.one("SELECT tickets FROM disk_cleanup_requests WHERE id=?", rid)["tickets"])
    assert not tickets and not server.disk_tickets("local")
    beat(30 * 1024, report(rid))
    assert not server.low_disk("local") and not server.disk_tickets("local")


def test_ops_only_after_cleanup_still_low_and_no_reopen_on_recovery(runtime):
    rid = beat(1024)["cleanup_id"]
    assert not server.disk_tickets("local")
    receipt = dict(report(rid), free_bytes=2**30, total_bytes=100 * 2**30,
                   stages=[dict(level=i, free_bytes=2**30, freed_bytes=0) for i in (1, 2, 3)])
    beat(1024, receipt)
    ticket, = server.disk_tickets("local")
    assert ticket["target"] == "Operations" and ticket["status"] == "queued"
    beat(2048, receipt)
    beat(4096, receipt)
    closed, = server.disk_tickets("local")
    assert closed["id"] == ticket["id"] and closed["status"] == "succeeded"
    runtime.run("UPDATE machine_cleanup SET alerted_at=?", server.now(-1801))
    assert beat(1024, receipt)["cleanup_now"]
    assert len(server.disk_tickets("local")) == 1


def test_manual_not_cancelled_by_recovery(runtime):
    beat(1024)   # low: an automatic cleanup is delivered
    rid = server.op_cleanup_machine("local", {"role": "admin", "name": "admin"})["request_id"]
    cmd = beat(50 * 1024)   # recovers in this very heartbeat; the admin's cleanup still goes out
    assert not server.low_disk("local") and cmd["cleanup_id"] == rid


def test_mcp_tool(runtime):
    member = server.issue_client_key("desk", "submitter", "program", None, None, project="default")[1]
    mcp, endpoint = server.mcp_app.build(server, server.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as client:
        def call(key, **arguments):
            headers = {"Authorization": "Bearer " + key, "Host": "127.0.0.1:8787",
                       "Accept": "application/json, text/event-stream"}
            return client.post("/mcp", headers=headers, json=dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(
                name="cleanup_machine", arguments=arguments))).json()["result"]

        refused = call(member, host="local")
        assert refused["isError"] and "ADMIN_ONLY" in refused["content"][0]["text"]
        assert call("test-admin-cleanup", host="away")["isError"]
        ok = call("test-admin-cleanup", host="local")
        assert not ok.get("isError")
        body = ok.get("structuredContent") or json.loads(ok["content"][0]["text"])
        assert body["status"] == "pending" and beat(50 * 1024)["cleanup_id"] == body["request_id"]


def test_admin_page_button():
    html = chinese(open(server.__file__.replace("app.py", "static/admin.html"), encoding="utf-8").read())
    assert "立即清理" in html and "清理进行中，完成后可以再次清理。" in html and "等待终端清理" not in html and "/cleanup\"" in html
    assert "#devCard .dd .machineCare > .clean button" in html and '"终端离线"}，上线后再清理`' in html
    assert html.count('admin && m ? cleanBox(m, info) : null') == 2      # with and without disk figures; both views open the same block


def test_deep_delete_receipt(runtime):
    client = TestClient(server.app)
    scan = "a" * 32
    path = "/Users/test/Downloads"
    receipt = dict(report("timer"), deep=dict(id=scan, measured=[], needs_confirm=[dict(path=path),
                   dict(path="/", kind="本地快照")], auto_freed=[], unaccounted_bytes=123))
    beat(30000, receipt)
    url = "/v1/machines/local/cleanup/delete"
    body = dict(id=scan, path=path, confirm=path)
    assert client.post(url, json=body).status_code == 401
    for change in [dict(confirm=""), dict(id="b"*32), dict(path="/", confirm="/"),
                   dict(path=path + "/..", confirm=path + "/.."), dict(path="/opt", confirm="/opt")]:
        assert client.post(url, headers=ADMIN, json=body | change).status_code == 409
    response = client.post(url, headers=ADMIN, json=body)
    assert response.status_code == 200
    assert client.post(url, headers=ADMIN, json=body).status_code == 409
    assert "deep_delete" not in beat(30000)
    command = beat(30000, receipt)["deep_delete"]
    assert command == dict(id=scan, path=path, request_id=response.json()["request_id"])
    receipt["confirmed"] = dict(command, status="已删除", freed_bytes=123)
    assert "deep_delete" not in beat(30000, receipt)
    view = server.machine_view("local")["cleanup"]
    assert view["confirmed"]["freed_bytes"] == 123
    assert client.post(url, headers=ADMIN, json=body).status_code == 409
    assert view["deep"]["needs_confirm"] == [dict(path="/", kind="本地快照")]


def test_deep_alert_only_on_transition(runtime):
    assert beat(1024)["deep_alert"]
    assert "deep_alert" not in beat(1024)
    beat(30000)
    assert beat(1024)["deep_alert"]
