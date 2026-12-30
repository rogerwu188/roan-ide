"""Synthetic in-process REST/MCP and a fake numeric process table only."""
import json
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

from server import executor_view as view
from test_progress_notes import ADMIN, WORKER, claim, runtime, start
from worker.executor_view import sample


@pytest.fixture
def running(runtime):
    s, c = runtime
    for host in ("one", "two"):
        assert c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", max_concurrency=1,
                      adapters=["claude_code"], features=["progress_notes", "executor_view"])).is_success
    task, _ = claim(c)
    tid = task["id"]
    owner = {k: task[k] for k in ("attempt", "leased_at", "executor_lease")}
    owner["worker_id"] = "one:w"
    return s, c, tid, owner


def tool(name="Read"):
    return dict(kind="stdout", payload=dict(type="assistant", message=dict(content=[
        dict(type="thinking", thinking="private"), dict(type="tool_use", name=name,
             input={"path": "/private", "url": "https://invalid/?sig=synthetic"})])))


def test_tail_and_access(running, monkeypatch):
    s, c, tid, owner = running
    events = [tool("Bash")] * 10 + [tool()] * 79 + [
        dict(kind="stdout", payload={"type": "item.completed", "item": {"type": "command_execution",
             "aggregated_output": "private"}}), tool("Bash\nsig=bad"), tool(["Read"]),
        dict(kind="stderr", payload=dict(text="private")), dict(kind="stdout", payload=dict(text="Bearer")),
        dict(kind="stdout", payload=dict(text="synthetic")), dict(kind="stdout", payload=dict(
             type="item.completed", item=dict(type="reasoning", text="private")))]
    assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=owner | dict(events=events)).is_success
    url = "/v1/tasks/" + tid
    result = c.get(url, headers=ADMIN).json()["executor"]
    assert len(json.dumps(result).encode()) <= view.MAX_BYTES
    assert [line["text"] for line in result["output"]] == ["读取开始"] * 79 + ["命令结束"]
    assert all(set(line) == {"at", "text"} and view.valid_stamp(line["at"]) for line in result["output"])
    assert set(result) == {"output"}
    s.db.run("UPDATE tasks SET submitter_email=? WHERE id=?", "a@example.invalid", tid)
    for via, attrs, allowed in [
        ("session", dict(email="a@example.invalid"), True),
        ("session", dict(email="b@example.invalid"), False),
        ("client", dict(agent_owner="a@example.invalid", kind="submitter"), True),
        ("client", dict(key_owner="a@example.invalid", kind="session"), False),
        ("client", dict(kind="submitter"), False),
    ]:
        user = dict(via=via, role="member", name="same", projects=[s.DEFAULT_PROJECT], **attrs)
        token = s.CUR_USER.set(user)
        try:
            assert ("executor" in s.op_status(tid)) == allowed
        finally:
            s.CUR_USER.reset(token)
    # another machine's worker cannot read the order at all
    token = s.CUR_USER.set(dict(via="worker", role="member", name="same", worker_id="two:w", host="two",
                                email="a@example.invalid", projects=[s.DEFAULT_PROJECT]))
    try:
        with pytest.raises(s.HTTPException) as refused:
            s.op_status(tid)
        assert refused.value.status_code == 403 and refused.value.detail["error_code"] == "NOT_YOUR_TASK"
    finally:
        s.CUR_USER.reset(token)
    monkeypatch.setattr(view, "detail", lambda *a: pytest.fail("list performed a detail lookup"))
    assert c.get("/v1/tasks", headers=ADMIN).is_success


def test_mcp(running):
    s, c, tid, owner = running
    assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=owner | dict(events=[tool()])).is_success
    mcp, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as client:
        for project in (None, s.DEFAULT_PROJECT, "other"):
            auth = ADMIN
            if project:
                key = s.issue_client_key(project, "submitter", "program", None, None, project=project)[1]
                auth = {"Authorization": "Bearer " + key}
            headers = dict(auth, Host="127.0.0.1:8787", Accept="application/json, text/event-stream")
            result = client.post("/mcp", headers=headers, json=dict(jsonrpc="2.0", id=1, method="tools/call",
                params=dict(name="get_task_status", arguments=dict(task_id=tid)))).json()["result"]
            if project == "other":
                assert result["isError"] and c.get("/v1/tasks/" + tid, headers=auth).status_code == 404
            else:
                assert not result.get("isError")
                detail = result.get("structuredContent") or json.loads(result["content"][0]["text"])
                assert ("executor" in detail) == (project is None)


def test_sample_retry_and_legacy(running):
    s, c, tid, owner = running
    path = f"/w/tasks/{tid}/"
    def get():
        return c.get("/v1/tasks/" + tid, headers=ADMIN).json()["executor"]

    def send(value, **updates):
        assert c.post(path + "renew", headers=WORKER, json=owner | updates | dict(executor_sample=value)).is_success

    assert c.post(path + "events", headers=WORKER, json=owner | dict(events=[tool()])).is_success
    row = dict(name="executor", cpu_percent=12.3)
    data = dict(sampled_at=s.now(), processes=[row, dict(name="child", cpu_percent=153.0)])
    for bad in [dict(), dict(sampled_at="invalid"), dict(processes=[row | dict(args="private")]),
                dict(processes=[row | dict(cpu_percent=True)]), dict(processes=[row] * 33),
                dict(processes=[row | dict(name="/private")]), dict(sampled_at=s.now(100))]:
        send(data | bad if bad else {})
        assert "sampled_at" not in get()
    send(data, executor_lease=owner["executor_lease"] + 1)
    assert "sampled_at" not in get()
    send(data)
    assert get()["processes"] == data["processes"] and get()["sampled_at"] == data["sampled_at"]
    s.now.clock[0] += timedelta(seconds=76)
    assert "sampled_at" not in get()
    s.now.clock[0] -= timedelta(seconds=76)
    assert c.post(path + "complete", headers=WORKER,
                  json=dict(worker_id="one:w", status="failed", error_code="NO_PROGRESS")).is_success
    task, _ = claim(c, "two", tid)
    assert task["executor_lease"] != owner["executor_lease"]
    start(c, tid, "two:w")
    owner.update(worker_id="two:w", attempt=task["attempt"], leased_at=task["leased_at"])
    assert c.post(path + "events", headers=WORKER, json=owner | dict(events=[tool()])).is_success
    send(data | dict(sampled_at=s.now()))
    assert get() == {"output": []}
    old, _ = claim(c, "old")
    assert "executor_lease" not in old
    assert "executor" not in c.get("/v1/tasks/" + old["id"], headers=ADMIN).json()


def test_tree():
    proc = SimpleNamespace(pid=101, returncode=None)
    def fake(cmd, **kw):
        assert cmd[-1] == "pid=,ppid=,pcpu=,stat="
        return SimpleNamespace(stdout=f"""101 {os.getpid()} 1.2 S
102 101 155.1 R
103 102 0.0 S
104 101 9.9 Z
105 {os.getpid()} 88.0 S
106 105 90.0 R""")
    result = sample(proc, fake)
    assert view.valid_stamp(result["sampled_at"])
    assert result["processes"] == [dict(name="executor", cpu_percent=1.2),
                                   dict(name="child", cpu_percent=155.1), dict(name="child", cpu_percent=0)]
    def ended(*args, **kw):
        proc.returncode = 0
        return fake(*args, **kw)
    assert sample(proc, ended) is None


def test_worker_transport(running, tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import Mock
    from worker import main

    s, c, tid, owner = running
    task = dict(owner, id=tid, prompt="synthetic", adapter="claude_code")
    delivered = asyncio.Event()
    samples = []

    class FakeAdapter:
        proc = None
        native_ids = set()

        def __init__(self, emit):
            self.emit = emit

        async def submit(self, *args, **kwargs):
            self.proc = SimpleNamespace(pid=101, returncode=None)
            await self.emit("stdout", tool()["payload"])

        async def result(self):
            await asyncio.wait_for(delivered.wait(), timeout=3)
            self.proc.returncode = 0
            return dict(ok=True, exit_code=0)

    def synthetic(proc):
        if proc:
            return dict(sampled_at=s.now(), processes=[dict(name="executor", cpu_percent=7.5)])

    async def post(path, body):
        response = c.post(path, headers=WORKER, json=body)
        if path.endswith("/renew") and body.get("executor_sample"):
            samples.append(c.get("/v1/tasks/" + tid, headers=ADMIN).json()["executor"])
            delivered.set()
        return response

    monkeypatch.setitem(main.ADAPTERS, "claude_code", FakeAdapter)
    monkeypatch.setattr(main, "RENEW_SECONDS", 0.08)
    monkeypatch.setattr(main.executor_view, "sample", synthetic)
    worker = main.Worker.__new__(main.Worker)
    worker.__dict__.update(work_root=tmp_path, worker_id="one:w", live_adapters={}, stopping=False,
                           busy_dirs=set(), retrying={}, adapters=["claude_code"], procs=Mock(), post=post,
                           claude_fallback=None, task_residue=Mock(), repos=lambda: {})
    asyncio.run(worker.run_task(task))
    assert samples[0]["processes"] == [dict(name="executor", cpu_percent=7.5)]
    final = c.get("/v1/tasks/" + tid, headers=ADMIN).json()
    assert final["status"] == "succeeded"
    assert [line["text"] for line in final["executor"]["output"]] == ["执行器启动", "读取开始"]
    assert "processes" not in final["executor"]
