"""Lease clocks through isolated ASGI, synthetic CLI streams and an in-memory object store."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

from test_exec_model import ADMIN, WORKER, ONE, TWO, lease, member, post, runtime, submit  # noqa: F401
from server.task_times import FIELDS

EMPTY = dict.fromkeys(FIELDS)
SHA = "ab" * 20


def clocks(row):
    return {k: row[k] for k in FIELDS}


def detail(c, tid):
    return c.get("/v1/tasks/" + tid, headers=ADMIN).json()


def send(c, tid, path, **data):
    return c.post(f"/w/tasks/{tid}/{path}", headers=WORKER, json={"worker_id": ONE, **data})


def mcp_call(s, name, **args):
    mcp, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as client:
        headers = ADMIN | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"}
        res = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": args}}).json()["result"]
        assert not res.get("isError")
        return res.get("structuredContent") or json.loads(res["content"][0]["text"])


def test_clocks(runtime, monkeypatch):
    s, c, a, _ = runtime
    tid = submit(c, a, "claude_code")
    task = lease(c, tid)
    owner = {k: task[k] for k in ("attempt", "leased_at")}
    assert clocks(detail(c, tid)) == EMPTY
    assert send(c, tid, "renew", **owner).is_success
    beat = detail(c, tid)["last_heartbeat_at"]
    assert beat and not detail(c, tid)["last_output_at"]
    noise = [{"kind": k, "payload": {"text": "noise"}} for k in
             ("started", "prep", "activity", "mem", "heartbeat", "renew", "stderr", "attachment", "commit")]
    assert send(c, tid, "events", events=noise).is_success
    assert post(c, tid, ONE, {"text": "  "}, {"text": "keep-alive"}, {"type": "system", "subtype": "init"},
                {"type": "turn.started"}, {"msg": {"type": "session_configured"}},
                {"type": "assistant", "message": {"content": []}}).is_success
    row = detail(c, tid)
    assert row["last_output_at"] and clocks(row) == EMPTY | {"last_heartbeat_at": beat}

    from adapters.base import CliAdapter
    events = []

    async def emit(kind, payload):
        events.append(dict(kind=kind, payload=payload))

    async def pump():
        cli = CliAdapter(emit)
        cli.proc = SimpleNamespace(stdout=asyncio.StreamReader())
        cli.proc.stdout.feed_data(b'{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Read"}]}}\n')
        cli.proc.stdout.feed_eof()
        await cli._pump_stdout()

    asyncio.run(pump())
    assert send(c, tid, "events", events=events, **owner).is_success
    output = detail(c, tid)["last_agent_output_at"]
    assert output > beat
    assert send(c, tid, "events", events=[{"kind": "commit", "payload": {"commit_sha": SHA}}]).is_success
    assert detail(c, tid)["last_commit_at"] > output
    assert detail(c, tid)["last_agent_output_at"] == output

    store = SimpleNamespace(presign=lambda *args: "https://example.invalid", head_size=lambda key: None)
    monkeypatch.setattr(s, "storage", lambda: store)
    monkeypatch.setattr(s, "attachment_key", lambda *parts: "/".join(parts))
    aid = send(c, tid, "attachments", name="out.txt", size=3, sha256="a"*64, **owner).json()["id"]
    path = f"attachments/{aid}/complete"
    assert send(c, tid, path, **owner).status_code == 409
    assert detail(c, tid)["last_artifact_at"] is None
    store.head_size = lambda key: 3
    ready = send(c, tid, path, **owner).json()["ready_at"]
    assert send(c, tid, "complete", status="succeeded", **owner).is_success
    expected = clocks(detail(c, tid))
    assert expected["last_artifact_at"] == ready and all(expected.values())
    assert clocks(c.get("/v1/tasks", headers=a).json()["tasks"][0]) == expected
    assert clocks(mcp_call(s, "get_task_status", task_id=tid)) == expected
    assert clocks(mcp_call(s, "list_tasks")["tasks"][0]) == expected


def test_lease_boundaries(runtime):
    s, c, a, _ = runtime
    tid = submit(c, a, "codex")
    first = lease(c, tid)
    old = {k: first[k] for k in ("attempt", "leased_at")}
    assert send(c, tid, "renew", **old).is_success
    s.unlease(tid, ONE)
    assert clocks(detail(c, tid)) == EMPTY
    lease(c, tid)
    assert send(c, tid, "renew", **old).status_code == 409
    assert post(c, tid, ONE, {"text": "late"}, **old).status_code == 409
    assert clocks(detail(c, tid)) == EMPTY
    for payload in ({"text": "work"}, {"msg": {"type": "agent_message", "message": "work"}},
                    {"type": "item.started", "item": {"type": "command_execution", "command": "synthetic"}}):
        before = detail(c, tid)["last_agent_output_at"] or ""
        assert post(c, tid, ONE, payload).is_success
        assert detail(c, tid)["last_agent_output_at"] > before
    assert send(c, tid, "complete", status="failed", error_code="NO_PROGRESS").is_success
    assert clocks(detail(c, tid)) == EMPTY
    lease(c, tid, TWO)
    assert send(c, tid, "renew").status_code == 409
    assert clocks(detail(c, tid)) == EMPTY


def test_upgrade(runtime, tmp_path):
    s, c, a, _ = runtime
    tid = submit(c, a, "codex")
    lease(c, tid)
    assert post(c, tid, ONE, {"text": "historical"}).is_success
    for field in FIELDS:
        s.db.run(f"ALTER TABLE tasks DROP COLUMN {field}")
    s.db.conn.close()
    s.db = s.DB(str(tmp_path / "test.db"))
    row = detail(c, tid)
    assert row["last_output_at"] and clocks(row) == EMPTY
    assert clocks(c.get("/v1/tasks", headers=a).json()["tasks"][0]) == EMPTY


def test_same_host_and_access(runtime):
    s, c, a, _ = runtime
    assert c.post("/w/register", headers=WORKER, json=dict(host="one", name="w", max_concurrency=2,
                  adapters=["claude_code", "codex"])).is_success
    for name in ("p1", "p2"):
        assert c.post("/v1/projects", headers=ADMIN, json={"name": name}).is_success
    other = member(s, c, "other@example.org", ["p2"])
    tid = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "job", "adapter": "codex", "project": "p1"}).json()["id"]
    task = lease(c, tid)
    second = submit(c, a, "codex")
    lease(c, second)
    assert send(c, second, "renew").is_success
    assert post(c, second, ONE, {"text": "other job"}).is_success
    assert clocks(detail(c, tid)) == EMPTY
    owner = {"worker_id": ONE, "leased_at": task["leased_at"], "attempt": task["attempt"]}
    assert c.post("/w/heartbeat", headers=WORKER, json={"worker_id": ONE, "retrying": {tid: owner}}).is_success
    assert detail(c, tid)["last_heartbeat_at"] > detail(c, second)["last_heartbeat_at"]
    assert not detail(c, tid)["last_agent_output_at"]
    assert c.get("/v1/tasks/" + tid, headers=other).status_code == 404
    assert tid not in {row["id"] for row in c.get("/v1/tasks", headers=other).json()["tasks"]}


def test_expired_evidence(runtime):
    s, c, a, _ = runtime
    tid = submit(c, a, "codex")
    lease(c, tid)
    for route, payload in (("renew", {}), ("events", {"events": [
            {"kind": "stdout", "payload": {"text": "late"}},
            {"kind": "commit", "payload": {"commit_sha": SHA}}]})):
        s.db.run("UPDATE tasks SET lease_expires_at=? WHERE id=?", s.now(-5), tid)
        # Preserve reconnect behavior; do not attribute the late packet to a live lease.
        assert send(c, tid, route, **payload).is_success
        assert clocks(detail(c, tid)) == EMPTY


def test_completion_evidence_and_coincident_clocks(runtime, monkeypatch):
    s, c, a, _ = runtime
    for base in (SHA, None, "cd" * 20):
        tid = submit(c, a, "codex")
        lease(c, tid)
        with monkeypatch.context() as patch:
            tick = s.now
            ts = tick()
            patch.setattr(s, "now", lambda offset=0: tick(offset) if offset else ts)
            assert send(c, tid, "events", events=[{"kind": "prep", "payload": {"text": "stage"}}]).is_success
            assert s.db.one("SELECT last_renew_at FROM machine_leases WHERE host='one'")["last_renew_at"] == ts
            row = detail(c, tid)
            assert row["last_output_at"] == ts and clocks(row) == EMPTY
        result = {"commit_sha": SHA, "base_commit": base}
        assert send(c, tid, "complete", status="succeeded", result=result).is_success
        assert bool(detail(c, tid)["last_commit_at"]) == bool(base and base != SHA)
