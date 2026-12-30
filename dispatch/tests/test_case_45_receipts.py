"""an earlier change. Isolated credentials, SQLite and a controllable server clock."""
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

ADMIN = {"Authorization": "Bearer admin45"}
WORKER = {"Authorization": "Bearer worker45"}
WID = "one:w"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin45")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker45")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    from server import app as s
    clock = [datetime.now(timezone.utc)]

    def advance(seconds):
        clock[0] += timedelta(seconds=seconds)

    monkeypatch.setattr(s, "now", lambda offset=0: (clock[0] + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")), raising=False)
    c = TestClient(s.app)
    keys = [c.post("/v1/clients", headers=ADMIN, json={"name": name}).json() for name in ("Alice", "Bob")]
    a, b = [{"Authorization": "Bearer " + k["key"]} for k in keys]
    try:
        yield s, c, a, b, advance
    finally:
        c.close()
        s.db.conn.close()


def submit(c, h, **kwargs):
    r = c.post("/v1/tasks", headers=h, json={"prompt": "job", **kwargs})
    assert r.is_success, r.text
    return r.json()


def register(c, host="one"):
    assert c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", max_concurrency=1,
                  adapters=["codex"])).is_success


def lease(c, tid, wid=WID):
    assert c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid}).json()["task"]["id"] == tid


def events(c, h, **params):
    return c.get("/v1/events", headers=h, params=params).json()["events"]


def test_isolation_and_cursor(runtime):
    s, c, a, b, advance = runtime
    first = submit(c, a, idempotency_key="once")
    assert not submit(c, a, idempotency_key="once")["created"]
    other = submit(c, b)
    second = submit(c, a)
    one, two = events(c, a)
    assert one["type"] == "accepted" and one["project"] == "default"
    assert one["expect"] == first["expect"] == "任意可用机器"
    assert first["queue_position"] == one["queue_position"] == 1
    assert [one["task_id"], two["task_id"]] == [first["id"], second["id"]]
    assert events(c, b)[0]["task_id"] == other["id"]
    assert "receipts" not in c.get("/v1/tasks/" + first["id"], headers=b).json()
    assert c.get("/v1/events", headers=b, params={"client_id": first["client_key_id"]}).status_code == 403
    assert events(c, ADMIN, client_id=first["client_key_id"]) == [one, two]
    assert c.post("/v1/events/ack", headers=b, json={"seq": one["seq"]}).status_code == 400
    page = c.get("/v1/events?limit=1", headers=a).json()
    assert page["events"] == [one] and page["unacked"] == 2
    assert events(c, a, since=page["next"]) == [two]
    assert events(c, a) == [one, two]
    for row in (one, two, one):
        assert c.post("/v1/events/ack", headers=a, json={"seq": row["seq"]}).is_success
    assert not events(c, a) and events(c, a, since="0") == [one, two]
    assert c.get("/v1/events?since=-1", headers=a).status_code == 400


def test_waiting_and_disconnect(runtime):
    s, c, a, b, advance = runtime
    register(c)
    register(c, "two")
    running = submit(c, b)["id"]
    lease(c, running)
    assert c.post(f"/w/tasks/{running}/events", headers=WORKER, json=dict(worker_id=WID, events=[
        dict(kind="started", payload=dict(run_mode="internal", run_mode_why=""))])).is_success
    busy = submit(c, a, pin_worker=WID, notify="desk")
    offline = submit(c, a, pin_worker="two:w")
    assert busy["expect"] == WID
    cursor = events(c, a)[-1]["seq"]
    for _ in range(2):
        advance(300)
        s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id=?", s.now(), WID)
        s.db.run("UPDATE tasks SET lease_expires_at=? WHERE id=?", s.now(90), running)
        s.reap_waiting()
        s.reap_waiting()
    rows = events(c, a, since=cursor)
    assert [r["type"] for r in events(c, b)] == ["accepted", "started"]
    assert events(c, b)[-1]["run_mode"] == "internal"
    assert len(rows) == 4 and all(r["type"] == "waiting" for r in rows)
    waits = [r for r in rows if r["task_id"] == busy["id"]]
    assert [r["waited_s"] for r in waits] == [300, 600]
    assert all(r["reason"] == "target_busy" and r["running_task_id"] == running for r in waits)
    assert [r["reason"] for r in rows if r["task_id"] == offline["id"]] == ["target_offline"] * 2
    assert not c.get("/v1/inbox/desk", headers=a).json()["tasks"]


def test_expiry_and_inbox(runtime):
    s, c, a, b, advance = runtime
    register(c)
    tid = submit(c, a, max_attempts=1, notify="desk")["id"]
    lease(c, tid)
    lines = [str(i) for i in range(65)]
    assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(worker_id=WID, events=[
        dict(kind="stdout", payload={"text": "\n".join(lines)}),
        dict(kind="push", payload=dict(pushed=True, branch="topic", commit_sha="def"))])).is_success
    advance(601)
    s.db.reap_after = 0
    s.reap_expired_leases()
    s.reap_expired_leases()
    accepted, started, failed = events(c, a)
    for event in (started, failed):
        assert event["policy_version"] == 1
        assert event["policy_selected"] == {"adapter": "codex", "account_type": "subscription"}
        assert event["first_choice_unavailable"] is True
        assert event["first_choice_reason"] == "无可用执行器"
    assert started["worker_id"] == WID and started["worker_label"] and started["adapter"] == "codex"
    assert failed["type"] == "finished" and failed["status"] == "failed"
    assert failed["error_code"] == "LEASE_EXPIRED" and failed["error_msg"]
    assert failed["last_output"] == lines[-50:]
    assert (failed["branch"], failed["commit_sha"]) == ("topic", "def")
    ticket, = c.get("/v1/inbox/desk", headers=a).json()["tasks"]
    assert ticket["title"] == "回执：默认项目 · job 失败 LEASE_EXPIRED" and json.loads(ticket["prompt"]) == failed
    assert c.get("/v1/tasks/" + tid, headers=ADMIN).json()["receipts"] == [accepted, started, failed]

    def flagged():
        return c.get("/v1/tasks?status=failed", headers=ADMIN).json()["tasks"][0]["receipt_unacked"]
    assert not flagged()
    advance(601)
    assert flagged()
    c.post("/v1/events/ack", headers=a, json={"seq": failed["seq"]})
    assert not flagged()


def test_retry_and_push(runtime):
    s, c, a, b, advance = runtime
    register(c)
    register(c, "two")
    tid = submit(c, a, notify="desk")["id"]
    lease(c, tid)
    path = f"/w/tasks/{tid}/complete"
    assert c.post(path, headers=WORKER, json=dict(worker_id=WID, status="failed", error_code="NO_PROGRESS")).is_success
    assert events(c, a)[-1]["type"] == "retry"
    lease(c, tid, "two:w")
    assert c.post(path, headers=WORKER, json=dict(worker_id="two:w", status="failed", error_code="EXIT",
                  result={"push": dict(pushed=True, branch="topic", commit_sha="abc")})).is_success
    _, _, retry, started, failed = events(c, a)
    assert (retry["attempt"], retry["reason"], retry["to_worker"]) == (1, "NO_PROGRESS", "two:w")
    assert (failed["branch"], failed["commit_sha"], failed["last_output"]) == ("topic", "abc", [])
    assert len(c.get("/v1/inbox/desk", headers=a).json()["tasks"]) == 2


def test_mcp(runtime):
    s, c, a, b, advance = runtime
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as m:
        def call(name, **args):
            headers = a | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"}
            r = m.post("/mcp", headers=headers, json=dict(jsonrpc="2.0", id=1, method="tools/call",
                       params=dict(name=name, arguments=args))).json()["result"]
            assert not r.get("isError"), r
            return json.loads(r["content"][0]["text"])
        task = call("submit_task", prompt="cancel", notify="desk")
        page = call("list_events")
        assert page["events"] == events(c, a)
        c.post("/v1/tasks/" + task["id"] + "/cancel", headers=a)
        last, = call("list_events", ack=page["next"])["events"]
        assert last["status"] == "cancelled" and last["cancelled_by"] == "Alice"
        assert not {"policy_selected", "first_choice_unavailable", "first_choice_reason"} & last.keys()
        assert events(c, a) == [last]
        assert json.loads(call("check_inbox", target="desk")["tasks"][0]["prompt"]) == last
        follow = call("submit_task", prompt="rerun", continue_from=task["id"])
        assert follow["continued_from"] == task["id"]
        assert follow["session_key"] == call("get_task_status", task_id=task["id"])["session_key"]


def test_remaining_waits_and_success(runtime):
    s, c, a, b, advance = runtime
    running = submit(c, a, session_key="chat", notify="desk")["id"]
    follow = submit(c, a, session_key="chat")["id"]
    queued = submit(c, a)["id"]
    advance(300)
    s.reap_waiting()
    assert events(c, a)[-1]["no_executor_reason"] == "NO_ADAPTER"
    register(c)
    lease(c, running)
    c.post(f"/w/tasks/{running}/events", headers=WORKER, json=dict(worker_id=WID, events=[
        dict(kind="prep", payload={"text": "拉取代码"})]))
    advance(300)
    s.db.run("UPDATE workers SET last_heartbeat_at=?", s.now())
    s.reap_waiting()
    by_task = {r["task_id"]: r for r in events(c, a)}
    assert by_task[running]["reason"] == "preparing" and by_task[running]["stage"] == "拉取代码"
    assert by_task[follow]["reason"] == "session_busy"
    assert by_task[queued]["reason"] == "queue" and by_task[queued]["ahead"] == 1
    assert c.post(f"/w/tasks/{running}/complete", headers=WORKER,
                  json=dict(worker_id=WID, status="succeeded")).is_success
    ticket, = c.get("/v1/inbox/desk", headers=a).json()["tasks"]
    assert json.loads(ticket["prompt"])["status"] == "succeeded"


def test_rollback_and_restart(runtime, monkeypatch):
    s, c, a, b, advance = runtime
    tid = submit(c, a, notify="desk")["id"]
    with monkeypatch.context() as patch:
        def fail(*args):
            raise RuntimeError("inbox unavailable")
        patch.setattr(s.db, "ensure_inbox", fail)
        with pytest.raises(RuntimeError):
            c.post("/v1/tasks/" + tid + "/cancel", headers=a)
    assert s.get_task(tid)["status"] == "queued"
    accepted, = events(c, a)
    c.post("/v1/events/ack", headers=a, json={"seq": accepted["seq"]})
    c.post("/v1/tasks/" + tid + "/cancel", headers=a)
    before = events(c, a)
    s.db.conn.close()
    s.db = s.DB(s.config.get("AGENT_RUNTIME_DB"))
    assert events(c, a) == before and len(before) == 1


def test_submitter_fallback_and_no_notify(runtime, monkeypatch):
    s, c, a, b, advance = runtime
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    tid = submit(c, ADMIN, submitter="Alice")["id"]
    c.post("/v1/tasks/" + tid + "/cancel", headers=ADMIN)
    assert not events(c, a)
    assert [r["type"] for r in events(c, ADMIN, client_id="Alice")] == ["accepted", "finished"]
    assert not s.db.one("SELECT 1 FROM tasks WHERE kind='inbox'")
