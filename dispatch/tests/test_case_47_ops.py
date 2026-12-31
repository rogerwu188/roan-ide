import pytest
from fastapi.testclient import TestClient

from server import app as server
from page_source import chinese


def test_version(tmp_path, monkeypatch):
    client = TestClient(server.app)
    for content in (None, "bad", "a" * 40):
        if content:
            (tmp_path / ".release").write_text(content)
        monkeypatch.setattr(server, "SERVER_VERSION", server.release_info(tmp_path))
        data = client.get("/version").json()
        if content == "a" * 40:
            assert data["commit"] == content and data["short"] == "aaaaaaa"
            assert data["released_at"].endswith("+00:00")
        else:
            assert data == dict.fromkeys(["commit", "short", "released_at"], "unknown") | {"version": None, "version_at": None}


def test_deployment(monkeypatch):
    sha = "a" * 40
    monkeypatch.setattr(server, "SERVER_CODE", sha)
    task = dict(repo="https://github.com/example/roan.git", title="example-change", status="succeeded",
                push="1", result={"push": {"pushed": True, "commit_sha": sha}})
    assert server.deployment_status(task) == "已上线"
    for change in [dict(repo="other/sampleproject"), dict(title="other"), dict(status="failed"), dict(push=None)]:
        assert server.deployment_status(task | change) is None
    task["result"]["push"]["commit_sha"] = "b" * 40
    assert "尚未发布" in server.deployment_status(task)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin-47")
    db = server.DB(str(tmp_path / "ops.db"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "package_info", lambda: {})
    db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
              VALUES('w','worker','local','["codex"]','["prep"]','online',8,?)""", server.now())
    db.run("INSERT INTO meta(key,value) VALUES(?,?)", server.SHARED_GRACE_KEY, server.now())
    yield db.one("SELECT * FROM workers WHERE id='w'")
    db.conn.close()


def submit(**kw):
    return server.create_task(server.TaskIn(prompt="test", **kw))[0]


def beat(mb, cleanup=None):
    import asyncio
    return asyncio.run(server.heartbeat(server.HeartbeatIn(
        worker_id="w", machine={"disk_free_mb": mb}, cleanup=cleanup)))


def notices():
    return server.db.all("SELECT * FROM tasks WHERE created_by='disk-monitor'")


def test_disk_settings(runtime):
    client = TestClient(server.app)
    path = "/v1/settings/disk/local"
    for n in (0, 1, 2, 3, 4, 99, None):
        server.set_machine("local", {"num": n})
        assert server.disk_limit("local") == 2
    assert client.put(path, json={"gib": 1}).status_code == 401
    client.headers["Authorization"] = "Bearer test-admin-47"
    assert client.put(path, json={"gib": -1}).status_code == 422
    assert client.put(path, json={"gib": 2.5}).status_code == 200
    assert client.get("/v1/settings/disk").json()["machines"][0]["gib"] == 2.5
    assert not beat(2560).get("cleanup_now")
    assert beat(2559)["cleanup_now"]


def test_disk_transition(runtime):
    server.db.ensure_inbox("default", "Operations")
    server.db.run("UPDATE inbox_staff SET disabled_at=? WHERE target='Operations'", server.now())
    for name in (f"foo@{1:d}#", f"foo@{2:d}#", "bar"):
        submit(submitter=name)
        assert server.try_lease(runtime)
    server.project_repositories.grant(server.db, "default", "owner/name", "owner/name")
    heavy = submit(repo="owner/name")
    light = submit(title="发布", task_type="coding")
    cmd = beat(2047)
    assert cmd["cleanup_now"] and server.machine_view("local")["low_disk"]
    assert {t["target"] for t in notices()} == {"foo", "bar", server.ADMIN_SUBMITTER}
    # 2026-12-17 Maintainer: low disk only warns; heavy and light orders both still go
    assert {server.try_lease(runtime)["id"], server.try_lease(runtime)["id"]} == {heavy["id"], light["id"]}
    assert server.op_status(heavy["id"]).get("wait_reason") != "low_resource"
    report = dict(at=123, request_id=cmd["cleanup_id"], removed=1, freed_bytes=2**30, free_bytes=4*2**30)
    for _ in range(2):
        assert not beat(2047, report).get("cleanup_now")
    assert len(notices()) == 3
    assert all(t["prompt"].count("释放 1.00 GiB，剩余 4.00 GiB") == 1 for t in notices())
    assert server.low_disk("local")
    beat(2048)
    assert not server.low_disk("local")
    beat(2049)
    # nobody handled the 告急 tickets: they are closed with 「已恢复」, no 已恢复 ticket is added
    assert not [t for t in notices() if "恢复" in t["title"]]
    assert all(t["status"] == "succeeded" and "已恢复" in t["result"] for t in notices())
    assert beat(1)["cleanup_now"]
    assert len(notices()) == 3                                  # alerted within 30 minutes: no new ticket
    server.db.run("UPDATE machine_cleanup SET alerted_at=?", server.now(-1801))
    beat(1)
    assert len(notices()) > 6                                   # the leased tasks add their submitter


def test_heavy():
    for word in ("出片", "打包", "蒸馏", "发布"):
        assert server.heavy(dict(task_type="other", title=word))
        assert not server.heavy(dict(title=word))
        assert not server.heavy(dict(task_type="coding", title=word))


def test_disk_queue_window(runtime):
    beat(1)
    for i in range(200):
        heavy = submit(task_type="other", title="任务" + server.HEAVY_TITLES[i % 4])
    submit(task_type="other", title="巡检")
    got = server.try_lease(runtime)   # low disk holds nothing back: the queue order decides
    assert got and got["title"].startswith("任务")
    assert not any(t.get("wait_reason") == "low_resource"
                   for t in server.op_list_tasks(status="queued", kind="run")["tasks"])


def test_disk_receipt_owners_and_recovery(runtime, monkeypatch):
    db = server.db
    db.run("INSERT INTO projects(name, display_name) VALUES('studio', '剪辑室')")
    db.ensure_inbox("studio", "retired")
    db.run("UPDATE inbox_staff SET disabled_at=? WHERE target='retired'", server.now())
    for name, key in [("retired", "a"), ("retired", "a"), ("desk", "b"), ("direct", None)]:
        task = submit(project="studio", submitter=name)
        db.run("UPDATE tasks SET client_key_id=? WHERE id=?", key, task["id"])
        assert server.try_lease(runtime)["id"] == task["id"]
    submit(submitter="idle")

    def alerts(owner):
        return [r for r in server.receipts.page(server.db, owner)["events"] if r["type"].startswith("machine_")]

    owners = ("key:a", "key:b", "name:direct", "name:" + server.ADMIN_SUBMITTER)
    beat(12)
    beat(13)
    for owner in owners:
        low, = alerts(owner)
        assert low["type"] == "machine_low_disk" and low["host"] == "local" and low["disk_free_mb"] == 12
        assert "剪辑室" in low["message"] and "studio" not in low["title"]
    assert not alerts("name:idle") and not alerts("name:retired")
    assert {t["target"] for t in notices()} == {"desk", "direct"}
    beat(13, dict(at=1, removed=0, freed_bytes=0, free_bytes=13 * 2**20))
    assert {t["target"] for t in notices()} == {"Operations", "desk", "direct"}
    assert all("剪辑室" in t["prompt"] for t in notices() if t["project"] == "studio")
    db.run("UPDATE projects SET display_name='新剪辑室' WHERE name='studio'")
    db.run("UPDATE tasks SET status='succeeded', worker_id=NULL WHERE kind='run'")
    db.run("UPDATE inbox_staff SET disabled_at=? WHERE target='desk'", server.now())
    path = db.one("PRAGMA database_list")["file"]
    reopened = server.DB(path)
    monkeypatch.setattr(server, "db", reopened)
    try:
        beat(11264)
        beat(11265)
        for owner in owners:
            low, ok = alerts(owner)
            assert ok["type"] == "machine_disk_ok" and "新剪辑室" in ok["message"]
            assert ok["task_id"] == low["task_id"]
        # the unhandled 告急 tickets are closed with 「已恢复」 instead of a second ticket each
        assert not [t for t in notices() if "恢复" in t["title"]]
        assert {t["target"] for t in notices() if t["status"] == "succeeded" and "已恢复" in t["result"]} == \
            {"Operations", "desk", "direct"}
    finally:
        reopened.conn.close()


def test_worker_cleanup_command(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import httpx
    from worker.main import Worker

    async def machine():
        return {"machine": {"disk_free_mb": 15000}}

    async def post(path, body):
        return httpx.Response(200, json={"cleanup_now": True, "cleanup_id": "request"})

    worker = SimpleNamespace(machine_report=machine, post=post, worker_id="w", runtime_report=lambda: {},
                             check_disk=lambda *a: None, cleanup_report=None, cleanup_id=None, cleanup_requested=asyncio.Event())
    asyncio.run(Worker.send_heartbeat(worker, {}))
    assert worker.cleanup_requested.is_set() and worker.cleanup_id == "request"


@pytest.mark.parametrize("reason", ["LEASE_EXPIRED", "WORKER_ERROR", "NO_PROGRESS", "RUN_TIMEOUT", "WORKER_STOPPING"])
@pytest.mark.parametrize("protected", [False, True])
def test_interruption(runtime, reason, protected):
    import asyncio
    task = submit(no_auto_retry=protected)
    tid = task["id"]
    assert server.try_lease(runtime)["id"] == tid
    stamp = server.now(-700 if reason == "LEASE_EXPIRED" else -2)
    server.db.run("UPDATE tasks SET stage=?,last_output_at=?,lease_expires_at=? WHERE id=?",
                  "拉取代码" if reason == "LEASE_EXPIRED" else None, stamp, stamp, tid)
    if reason == "LEASE_EXPIRED":
        server.db.run("UPDATE workers SET last_heartbeat_at=?", server.now(-601))
        server.db.run("UPDATE tasks SET leased_at=? WHERE id=?", server.now(-700), tid)
        server.db.reap_after = 0
        server.reap_expired_leases()
    elif reason == "WORKER_STOPPING":
        assert server.requeue_worker_tasks("w", reason) == ([] if protected else [tid])
    else:
        asyncio.run(server.complete(tid, server.CompleteIn(worker_id="w", status="failed", error_code=reason)))
    current = server.op_status(tid)
    row = server.op_list_tasks()["tasks"][0]
    if protected:
        assert current["status"] == "failed" and current["error_code"] == "NEEDS_CONFIRM"
        assert row["last_stop_reason"] == reason
        # A worker shutdown is recorded but does not spend a retry.
        assert row["attempt"] == (0 if reason == "WORKER_STOPPING" else 1)
        assert reason in current["error_msg"] and "需人工确认" in current["error_msg"]
        assert ("拉取代码" if reason == "LEASE_EXPIRED" else stamp) in current["error_msg"]
        assert server.try_lease(runtime) is None
    elif reason == "WORKER_ERROR":
        assert current["error_code"] == reason and current["status"] == "failed"
    else:
        assert current["status"] == "queued"
        assert server.try_lease(runtime)["id"] == tid


def test_feed():
    from pathlib import Path
    html = chinese((Path(server.__file__).parent / "static/admin.html").read_text())
    for label in ("需人工确认", "停止记录", "STOP_WHY[t.last_stop_reason]", "t.error_code", "磁盘告警阈值",
                  "工作盘不足 2 GB，构建与编译任务暂停",
                  "发版于", "t.deployment_status"):
        assert label in html


def test_submission_contract(runtime, monkeypatch):
    import asyncio
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    client = TestClient(server.app)
    client.headers["Authorization"] = "Bearer test-admin-47"
    for opts in ({}, {"no_auto_retry": True}):
        task = client.post("/v1/tasks", json={"prompt": "test", **opts}).json()
        assert task["no_auto_retry"] is opts.get("no_auto_retry", False)
    assert client.post("/v1/tasks", json={"prompt": "test", "no_auto_retry": "yes"}).status_code == 422
    tools = asyncio.run(server.mcp_server.list_tools())
    schema = next(t.input_schema for t in tools if t.name == "submit_task")
    assert schema["properties"]["no_auto_retry"]["type"] == "boolean"
    assert "no_auto_retry" not in schema["required"]


def test_last_reason(runtime):
    task = submit()
    for reason in ["RUN_TIMEOUT", "NO_PROGRESS"]:
        assert server.try_lease(runtime)["id"] == task["id"]
        server.stop_task(server.get_task(task["id"]), reason, "test", "server")
        row = server.op_list_tasks()["tasks"][0]
        assert row["last_stop_reason"] == reason
    assert row["status"] == "failed" and row["error_code"] == "NO_PROGRESS"
