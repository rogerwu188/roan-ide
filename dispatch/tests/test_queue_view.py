"""In-process REST / MCP, synthetic workers and per-test SQLite only."""
import json
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

from sources_util import subscriptions_first  # noqa: F401

WORKER = {"Authorization": "Bearer fake-worker"}
FIELDS = ("queue_reason", "queue_reason_text", "queue_position", "expected_worker_id", "queue_note")


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "fake-admin")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "fake-worker")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "queue.db")), raising=False)
    c = TestClient(s.app, headers={"Authorization": "Bearer fake-admin"})
    try:
        yield s, c
    finally:
        c.close()
        s.db.conn.close()


def register(c, host="one", legacy=False):
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", max_concurrency=1,
               adapters=["codex"] if legacy else ["codex", "claude_code"],
               features=[] if legacy else ["slots", "prep"]))
    assert r.is_success, r.text


def submit(c, **kw):
    r = c.post("/v1/tasks", json=dict(prompt="synthetic", **kw))
    assert r.is_success, r.text
    return r.json()


def lease(c):
    return c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": "one:w"}).json()["task"]


def check(c, task, code, initial=False):
    tid = task["id"]
    detail = c.get("/v1/tasks/" + tid).json()
    row = next(t for t in c.get("/v1/tasks").json()["tasks"] if t["id"] == tid)
    assert not {"prompt", "push", "needs", "pool_actor", "policy_items", "policy_version", "policy_scope", "internal_job"} & row.keys()
    assert row["queue_reason"] == code and row["queue_reason_text"]
    for k in FIELDS:
        assert detail[k] == row[k]
        if initial:
            assert task[k] == row[k]
    return row


def test_heavy_light_and_refresh(rt):
    s, c = rt
    register(c)
    s.op_set_heavy_limit(1)
    first = submit(c, resource_class="heavy")
    assert lease(c)["id"] == first["id"]
    waiting = submit(c, resource_class="heavy", idempotency_key="again")
    check(c, waiting, "heavy_cap_full", True)
    light = submit(c, resource_class="light")
    check(c, light, "awaiting_lease", True)
    assert lease(c)["id"] == light["id"]
    assert s.get_task(first["id"])["status"] == "leased"
    assert "queue_reason" not in c.get("/v1/tasks/" + first["id"]).json()
    s.op_set_heavy_limit(2)
    check(c, waiting, "awaiting_lease")
    again = submit(c, resource_class="heavy", idempotency_key="again")
    assert not again["created"] and again["queue_reason"] == "awaiting_lease"
    assert lease(c)["id"] == waiting["id"]


def test_quota_other_adapter_and_slots(rt, subscriptions_first):
    s, c = rt
    register(c)
    s.apply_usage_report("one", {"claude_code": {"health": "quota"}})
    # An explicit choice on the admin page is binding. A program's preference may use another subscription.
    t = submit(c, pin_worker="one:w", adapter="claude_code", source="admin")
    check(c, t, "adapter_quota_exhausted", True)
    named = submit(c, pin_worker="one:w", adapter="claude_code")
    check(c, named, "awaiting_lease" if subscriptions_first else "adapter_quota_exhausted", True)
    other = submit(c, pin_worker="one:w")
    check(c, other, "awaiting_lease", True)
    got = lease(c)
    assert (got["id"], got["adapter"]) == ((named if subscriptions_first else other)["id"], "codex")
    s.op_set_slots("one", "codex", 1)
    check(c, submit(c, adapter="codex", source="admin"), "slots_full", True)
    s.apply_usage_report("one", {"claude_code": {"health": "ok"}})
    check(c, t, "awaiting_lease")


def test_legacy_and_offline(rt, subscriptions_first):
    s, c = rt
    register(c, legacy=True)
    check(c, submit(c, adapter="claude_code", source="admin"), "no_matching_executor", True)
    named = submit(c, adapter="claude_code")
    check(c, named, "awaiting_lease" if subscriptions_first else "no_matching_executor", True)
    first = submit(c)
    assert first["expect"] == "任意可用机器"
    got = lease(c)
    assert (got["id"], got["adapter"]) == ((named if subscriptions_first else first)["id"], "codex")
    t = submit(c, pin_worker="one:w")
    check(c, t, "pinned_worker_busy", True)
    s.db.run("UPDATE workers SET last_heartbeat_at=?", s.now(-86400))
    check(c, t, "worker_offline")
    register(c, legacy=True)
    check(c, t, "pinned_worker_busy")


def test_session_and_binding_refresh(rt):
    s, c = rt
    register(c)
    register(c, "two")
    first = submit(c, session_key="chat")
    assert first["expected_worker_id"] is None
    t = submit(c, session_key="chat")
    assert check(c, t, "session_busy", True)["queue_position"] == 2
    assert c.post("/v1/tasks/" + first["id"] + "/cancel").is_success
    s.db.run("""INSERT INTO sessions(session_key,worker_id,adapter,native_session_id,updated_at)
                VALUES('chat','one:w','codex','fake',?)""", s.now())
    row = check(c, t, "awaiting_lease")
    assert row["queue_position"] == 1 and row["expected_worker_id"] == "one:w"
    s.db.run("UPDATE sessions SET worker_id='two:w' WHERE session_key='chat'")
    assert check(c, t, "awaiting_lease")["expected_worker_id"] == "two:w"


def test_limits(rt):
    s, c = rt
    register(c, legacy=True)
    s.op_project_create(s.ProjectIn(name="studio"))
    s.op_set_slots("one", "codex", 1)
    s.db.run("UPDATE projects SET concurrency_limit=1 WHERE name='studio'")
    s.db.run("UPDATE projects SET reserved_slots=1 WHERE name='default'")
    t = submit(c, project="studio")
    check(c, t, "awaiting_lease", True)
    assert lease(c)["id"] == t["id"]
    register(c, "two", legacy=True)
    second = submit(c, project="studio")
    check(c, second, "awaiting_lease", True)
    assert c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id":"two:w"}).json()["task"]["id"] == second["id"]
    assert lease(c) is None


def test_scoped_mcp(rt):
    s, c = rt
    register(c)
    submit(c)
    s.op_project_create(s.ProjectIn(name="studio"))
    submit(c, project="studio")
    key = s.issue_client_key("desk", "submitter", "program", None, None, project="studio")[1]
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as m:
        def call(name, **args):
            headers = {"Authorization": "Bearer " + key, "Host": "127.0.0.1:8787",
                       "Accept": "application/json, text/event-stream"}
            r = m.post("/mcp", headers=headers, json=dict(jsonrpc="2.0", id=1, method="tools/call",
                       params=dict(name=name, arguments=args))).json()["result"]
            assert not r.get("isError"), r
            return r.get("structuredContent") or json.loads(r["content"][0]["text"])

        t = call("submit_task", prompt="synthetic")
        detail = call("get_task_status", task_id=t["id"])
        row = next(r for r in call("list_tasks")["tasks"] if r["id"] == t["id"])
        for k in FIELDS:
            assert t[k] == detail[k] == row[k]
        assert t["queue_reason"] == "awaiting_lease" and t["expected_worker_id"] is None
        assert t["queue_position"] == 1 and "当前密钥" in t["queue_note"]
        assert all(not r.get("queue_position") for r in detail.get("receipts", []))
        s.apply_usage_report("one", {"codex": {"health": "quota"}, "claude_code": {"health": "quota"}})
        s.receipts.write(s.db, s.get_task(t["id"]), s.now(), "waiting",
                         {"worker_id": "hidden", "ahead": 88, "running_task_id": "other"})
        detail = call("get_task_status", task_id=t["id"])
        row = next(r for r in call("list_tasks")["tasks"] if r["id"] == t["id"])
        assert row["queue_reason"] == detail["queue_reason"] == "adapter_quota_exhausted"
        assert "one:w" not in row["wait_reason_text"]
        event = detail["receipts"][-1]
        assert event["worker_id"] is event["running_task_id"] is event["ahead"] is None
        assert s.receipts.history(s.db, t["id"])[-1]["ahead"] == 88


def test_warning_only_and_batch_cost(rt, monkeypatch):
    s, c = rt
    register(c)
    s.db.run("""INSERT OR REPLACE INTO machine_info(host,mem_avail_mb,mem_total_mb,disk_free_mb,reported_at)
                VALUES('one',8000,8192,1,?)""", s.now())   # disk warning only (MEM-ROOM: 1 MB free would hold)
    tasks = [submit(c, resource_class="heavy") for _ in range(8)]
    assert all(t["queue_reason"] == "awaiting_lease" for t in tasks)
    scans = []
    original = s.db.all

    def tracked(sql, *args):
        if "FROM tasks" in sql:
            scans.append(sql)
        return original(sql, *args)

    monkeypatch.setattr(s.db, "all", tracked)
    rows = c.get("/v1/tasks?limit=8").json()["tasks"]
    assert [r["queue_position"] for r in rows] == list(range(8, 0, -1))
    assert sum("ORDER BY priority,created_at,rowid" in sql for sql in scans) == 1
    assert sum("t.resource_class, t.title, t.prompt" in sql for sql in scans) <= 2
    assert lease(c)["id"] == tasks[0]["id"]


def test_memory_warning_only_when_mem_room_off(rt, monkeypatch):
    """AGENT_RUNTIME_MEM_PER_ORDER_MB=0: 1 MB available and a disk warning only warn; orders await a lease and go out."""
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "0")
    s, c = rt
    register(c)
    s.db.run("""INSERT OR REPLACE INTO machine_info(host,mem_avail_mb,mem_total_mb,disk_free_mb,reported_at)
                VALUES('one',1,8192,1,?)""", s.now())
    tasks = [submit(c, resource_class="heavy") for _ in range(3)]
    assert all(t["queue_reason"] == "awaiting_lease" for t in tasks)
    assert lease(c)["id"] == tasks[0]["id"]


def test_health_and_inbox(rt, subscriptions_first):
    s, c = rt
    register(c)
    s.apply_usage_report("one", {"codex": {"health": "auth"}})
    row = check(c, submit(c, adapter="codex", source="admin"), "no_matching_executor", True)
    assert row["no_executor_reason"] == "ADAPTER_AUTH" and "登录失效" in row["queue_reason_text"]
    assert "额度" not in row["wait_reason_text"]
    named = submit(c, adapter="codex")
    check(c, named, "awaiting_lease" if subscriptions_first else "no_matching_executor", True)
    if subscriptions_first:
        got = lease(c)
        assert (got["id"], got["adapter"]) == (named["id"], "claude_code")
    else:
        assert lease(c) is None
    ticket = submit(c, kind="inbox", target="desk")
    assert "queue_reason" not in ticket
    assert "queue_reason" not in c.get("/v1/tasks/" + ticket["id"]).json()
