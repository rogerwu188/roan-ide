"""Isolated synthetic CLI -> real worker -> in-process REST/MCP."""
import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

WORKER = {"Authorization": "Bearer synthetic-worker"}
ADMIN = {"Authorization": "Bearer synthetic-admin"}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "synthetic-admin")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "synthetic-worker")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")), raising=False)
    clock = [datetime.now(timezone.utc)]

    def now(offset=0):
        clock[0] += timedelta(milliseconds=1)
        return (clock[0] + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    now.clock = clock
    monkeypatch.setattr(s, "now", now)
    c = TestClient(s.app)
    for host in ("one", "two", "old"):
        features = [] if host == "old" else ["progress_notes"]
        assert c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", max_concurrency=1,
                      adapters=["claude_code"], features=features)).is_success
    try:
        yield s, c
    finally:
        c.close()
        s.db.conn.close()


def claim(c, host="one", tid=None):
    if not tid:
        tid = c.post("/v1/tasks", headers=ADMIN, json=dict(prompt="job", adapter="claude_code")).json()["id"]
    worker = host + ":w"
    task = c.post("/w/lease?wait=0", headers=WORKER, json=dict(worker_id=worker)).json()["task"]
    assert task["id"] == tid
    body = dict(worker_id=worker, attempt=task["attempt"], leased_at=task["leased_at"],
                progress_proof=task.get("progress_proof"), text="正在测试")
    return task, body


def start(c, tid, worker="one:w"):
    assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(worker_id=worker, events=[
        dict(kind="started", payload={}), dict(kind="stdout", payload={"progress_notes": ["正在测试"]})
    ])).is_success


def test_guard_and_limits(runtime):
    s, c = runtime
    task, body = claim(c)
    tid = task["id"]
    url = f"/w/tasks/{tid}/progress"

    def send(**kw):
        return c.post(url, headers=WORKER, json=body | kw)

    assert send().status_code == 409
    start(c, tid)
    assert c.post(url, headers=ADMIN, json=body).status_code == 401
    for k in ("attempt", "leased_at", "progress_proof"):
        assert c.post(url, headers=WORKER, json={i: v for i, v in body.items() if i != k}).status_code == 409
    for bad in [dict(worker_id="two:w"), dict(attempt=True), dict(attempt=999), dict(leased_at="old"),
                dict(progress_proof="0"*64)]:
        assert send(**bad).status_code == 409
    other, other_body = claim(c, "two")
    start(c, other["id"], "two:w")
    assert send(progress_proof=other_body["progress_proof"]).status_code == 409
    for text in ["", "测试中"*500, 1, {}, "正在测试\n", "正在测试 /tmp/x", r"C:\tmp\x",
                 "https://example.invalid/?sig=demo", "git status", "token=synthetic", "内部推理"]:
        r = send(text=text)
        assert r.status_code == 400 and r.json() == {"error_code": "INVALID_PROGRESS_NOTE"}
    assert send(task_id=other["id"]).status_code == 400
    assert "progress_notes" not in s.op_status(tid)
    before = s.get_task(tid)
    assert send().json() == {"accepted": True}
    assert send().json() == {"accepted": False}
    assert send(text="测试通过").status_code == 429
    for i in range(6):
        s.now.clock[0] += timedelta(seconds=11)
        assert send(text=f"正在测试 {i}%").is_success
    assert s.get_task(tid) == before
    notes = s.op_status(tid)["progress_notes"]
    assert [n["text"] for n in notes] == [f"正在测试 {i}%" for i in range(1, 6)]
    s.db.run("UPDATE tasks SET lease_expires_at=? WHERE id=?", s.now(-1), tid)
    assert send().status_code == 409


def test_retry_and_legacy(runtime):
    s, c = runtime
    old, _ = claim(c, "old")
    assert "progress_proof" not in old
    start(c, old["id"], "old:w")
    assert "progress_notes" not in s.op_status(old["id"])
    task, first = claim(c)
    tid = task["id"]
    url = f"/w/tasks/{tid}/progress"
    start(c, tid)
    assert c.post(url, headers=WORKER, json=first).is_success
    assert c.post(f"/w/tasks/{tid}/complete", headers=WORKER,
                  json=dict(worker_id="one:w", status="failed", error_code="NO_PROGRESS")).is_success
    _, second = claim(c, "two", tid)
    start(c, tid, "two:w")
    for stale in [first, second | {"progress_proof": first["progress_proof"]}]:
        assert c.post(url, headers=WORKER, json=stale).status_code == 409
    assert c.post(url, headers=WORKER, json=second).is_success
    notes = s.op_status(tid)["progress_notes"]
    assert [(n["attempt"], n["leased_at"]) for n in notes] == [(b["attempt"], b["leased_at"]) for b in (first, second)]


def check_mcp(s, c, tid, notes):
    mcp, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as client:
        for project in (s.DEFAULT_PROJECT, "other"):
            key = s.issue_client_key(project, "submitter", "program", None, None, project=project)[1]
            auth = {"Authorization": "Bearer " + key}
            headers = dict(auth, Host="127.0.0.1:8787", Accept="application/json, text/event-stream")
            result = client.post("/mcp", headers=headers, json=dict(jsonrpc="2.0", id=1, method="tools/call",
                params=dict(name="get_task_status", arguments=dict(task_id=tid)))).json()["result"]
            if project == "other":
                assert result["isError"] and "progress_notes" not in str(result)
                assert c.get("/v1/tasks/" + tid, headers=auth).status_code == 404
            else:
                assert not result.get("isError"), result["content"]
                detail = result.get("structuredContent") or json.loads(result["content"][0]["text"])
                assert detail["progress_notes"] == notes


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX")
def test_running_cli(runtime, monkeypatch, tmp_path):
    from worker.main import Worker
    s, c = runtime
    task, body = claim(c)
    tid = task["id"]
    cli = tmp_path / "fake-cli"
    monkeypatch.setenv("AGENT_RUNTIME_CLAUDE_BIN", str(cli))
    cli.write_text(f"#!{sys.executable}\n" + r'''
import sys, os, time
sys.stdin.read()
print('{"progress_notes":["准备测试"]}', flush=True)
with open(os.environ["AR_PROGRESS_PIPE"], "w") as pipe:
    print("wrong 正在编译", file=pipe)
    print(os.environ["AR_PROGRESS_TAG"], "已完成编译，正在测试 50%", file=pipe)
    print(os.environ["AR_PROGRESS_TAG"], "git status", file=pipe)
for _ in range(200):
    if os.path.exists("seen"):
        break
    time.sleep(0.05)
print('{"type":"result","result":"ok","is_error":false}')
''')
    cli.chmod(0o700)
    seen = []

    async def post(path, data):
        response = c.post(path, headers=WORKER, json=data)
        if path.endswith("/progress"):
            status = c.get("/v1/tasks/" + tid, headers=ADMIN).json()
            adapter = worker.live_adapters[tid]
            seen.append((adapter.proc.returncode, status))
            (tmp_path / adapter.workdir / "seen").touch()
        return response

    worker = Worker.__new__(Worker)
    worker.__dict__.update(work_root=tmp_path, worker_id="one:w", live_adapters={}, stopping=False,
                           busy_dirs=set(), retrying={}, adapters=["claude_code"], procs=Mock(), post=post,
                           claude_fallback=None)
    asyncio.run(worker.run_task(task))
    assert s.get_task(tid)["status"] == "succeeded"
    (exit_code, status), = seen
    assert exit_code is None and status["status"] == "running"
    notes = status["progress_notes"]
    assert len(notes) == 1 and notes[0]["text"] == "已完成编译，正在测试 50%"
    assert notes[0]["at"] >= task["leased_at"] and body["progress_proof"] not in json.dumps(status)
    assert c.post(f"/w/tasks/{tid}/progress", headers=WORKER, json=body).status_code == 409
    check_mcp(s, c, tid, notes)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX")
def test_local_channel_isolation_and_outage(tmp_path):
    from worker.progress_notes import Channel
    calls = []

    async def unavailable(path, data):
        calls.append(data["text"])
        raise OSError("offline")

    channel = Channel(tmp_path, unavailable, "demo", {}, "synthetic")
    try:
        with open(channel.env["AR_PROGRESS_PIPE"], "wb", buffering=0) as pipe:
            frame = (channel.tag + " 正在测试\n").encode()
            pipe.write("wrong 正在测试\n".encode() + b"x"*300)
            asyncio.run(channel.drain())
            pipe.write(frame + (channel.tag + " git status\n").encode())
            asyncio.run(channel.drain())
            assert not calls
            pipe.write(frame)
            asyncio.run(channel.drain())
            pipe.write((channel.tag + " 测试通过\n").encode())
            asyncio.run(channel.drain())
            assert calls == ["正在测试"]
    finally:
        channel.close()
    assert not os.path.exists(channel.env["AR_PROGRESS_PIPE"])
