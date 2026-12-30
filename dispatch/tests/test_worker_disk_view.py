"""In-process MCP and throwaway SQLite only. No HTTP, enrollment or credentials."""
import asyncio
import json
from types import SimpleNamespace

import pytest

MIB = 1 << 20


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "absent"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    from server import app as s
    db = s.DB(str(tmp_path / "view.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    monkeypatch.setattr(s.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at,features)
              VALUES('w','worker','h','["codex"]',2,'online',?,'["prep"]')""", s.now())
    db.run("INSERT INTO machine_info(host,disk_free_mb,reported_at) VALUES('h',512,?)", s.now())
    yield s
    db.conn.close()


def listing(s, project="demo", user=None):
    context = s.mcp_app.CURRENT_USER
    reset = context.set(user or {"role": "admin", "via": "session"})
    try:
        result = asyncio.run(s.mcp_server.call_tool("list_workers", {"project": project}))
        assert not result.is_error
        return json.loads(result.content[0].text)["workers"][0]
    finally:
        context.reset(reset)


def order(s, tid="sample", project="demo", repo="org/example", status="queued", owner="a"):
    s.db.run("""INSERT INTO tasks(id,kind,status,project,repo,client_key_id,created_at)
                VALUES(?,'run',?,?,?,?,?)""", tid, status, project, repo, owner, s.now())


def fake_disk(s, monkeypatch):
    calls = []

    def check(server, task, worker, at, *, snapshot):
        calls.append(task["id"])
        room = snapshot["h"][1] - snapshot["h", "reserved"]
        if room < 500 * MIB:
            return dict(need_bytes=500 * MIB, available_bytes=room, host="secret", warm=True)

    disk = SimpleNamespace(free_bytes=lambda *_: (512 * MIB, s.now()), cache_state=lambda *_: set(),
                           reserved_bytes=lambda *_: 32 * MIB, check=check, applies=lambda *_: "full",
                           estimate=lambda *a, **kw: {"need_bytes": 500 * MIB})
    monkeypatch.setattr(s, "disk_admission", disk, raising=False)
    return disk, calls


def test_standalone_and_stale(rt, monkeypatch):
    s = rt
    monkeypatch.delattr(s, "disk_admission", raising=False)
    v = listing(s)["checkout_disk"]
    assert v == dict(status="unknown", free_bytes=512 * MIB, warning_2gib=True, warning_10gib=True,
                     available_bytes=None, reserved_bytes=None)
    s.db.run("UPDATE machine_info SET reported_at=?", s.now(-181))
    assert listing(s)["checkout_disk"] == dict(v, free_bytes=None, warning_2gib=None, warning_10gib=None)


@pytest.mark.parametrize("mb,low", [(2047, True), (2048, False), (2049, False), (8192, False)])
def test_physical_disk_warning(rt, monkeypatch, mb, low):
    monkeypatch.delattr(rt, "disk_admission", raising=False)
    rt.db.run("UPDATE machine_info SET disk_free_mb=?", mb)
    worker = listing(rt)
    view = worker["checkout_disk"]
    assert view["warning_2gib"] is view["warning_10gib"] is low
    assert ("disk" in worker["machine"]["resource_warn"]) is low


def test_mcp_project_and_user_boundary(rt, monkeypatch):
    s = rt
    disk, calls = fake_disk(s, monkeypatch)
    user = dict(via="client", role="member", kind="submitter", client_id="a",
                connector_projects=["demo"], project="demo")
    order(s, "other-project", project="hidden")
    order(s, "other-person", owner="b")
    order(s, "active", status="running")
    order(s, "plain", repo=None)
    before = listing(s, user=user)
    assert before["checkout_disk"]["status"] == "unknown" and not calls
    assert "disk_free_mb" not in before["machine"]
    order(s)
    after = listing(s, user=user)
    assert calls == ["sample"]
    assert after["checkout_disk"] == dict(status="disk_low", free_bytes=512 * MIB,
        reserved_bytes=32 * MIB, available_bytes=480 * MIB, warning_2gib=True, warning_10gib=True,
        need_bytes=500 * MIB, shortfall_bytes=20 * MIB)
    assert after["executor_capacity"] == before["executor_capacity"]
    assert after["slot_available"] == before["slot_available"]
    disk.reserved_bytes = lambda *_: 0
    view = listing(s, user=user)["checkout_disk"]
    assert view["status"] == "sample_fits" and view["need_bytes"] == 500 * MIB
    assert view["warning_10gib"] and "shortfall_bytes" not in view
    assert s.db.one("SELECT status FROM tasks WHERE id='sample'")["status"] == "queued"
    s.record_pool("h", "private", ["somebody"], "admin")
    assert "checkout_disk" not in listing(s, user=user)


def test_bounded_sample_and_missing_reading(rt, monkeypatch):
    s = rt
    disk, calls = fake_disk(s, monkeypatch)
    for i in range(40):
        order(s, str(i))
    disk.reserved_bytes = lambda *_: 0
    assert listing(s, None)["checkout_disk"]["status"] == "unknown" and not calls
    listing(s)
    assert len(calls) == 16
    disk.free_bytes = lambda *_: (None, None)
    assert listing(s)["checkout_disk"]["available_bytes"] is None
    assert len(calls) == 16


def test_shared_reading_unknown_cache_and_pinned_target(rt, monkeypatch):
    s = rt
    disk, calls = fake_disk(s, monkeypatch)
    reads = []
    disk.cache_state = lambda *args: None

    def reserve(server, host, *args):
        reads.append(host)
        return 0

    disk.reserved_bytes = reserve
    s.db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at,features)
              SELECT 'second','second',host,adapters,max_concurrency,status,last_heartbeat_at,features
              FROM workers WHERE id='w'""")
    order(s)
    s.db.run("UPDATE tasks SET pin_worker='w'")
    assert listing(s)["checkout_disk"]["status"] == "unknown"
    assert calls == ["sample"] and reads == ["h"]
    assert "checkout_disk" not in listing(s, user=dict(via="client", kind="session", client_id="b"))


def test_admin_diagnostics_with_checkout_disk_and_legacy_worker(rt, monkeypatch):
    s = rt
    diag = s.lease_diag_mod.LeaseDiagnostics()
    monkeypatch.setattr(s.lease_diag_mod, "LEASE_DIAG", diag)
    diag.start(s.now())
    diag.record_lease_request("w", s.now())
    before = listing(s)
    assert "diagnostics" not in before and before["checkout_disk"]["free_bytes"] == 512 * MIB
    context = s.mcp_app.CURRENT_USER
    reset = context.set({"role": "admin", "via": "session"})
    try:
        result = asyncio.run(s.mcp_server.call_tool("list_workers", {"project": "demo", "diagnostics": True}))
        assert not result.is_error
        worker = json.loads(result.content[0].text)["workers"][0]
        assert worker["checkout_disk"] == before["checkout_disk"]
        assert worker["diagnostics"]["lease"]["requests"] == 1
        assert worker["diagnostics"]["runtime"]["state"] == "not_reported"
    finally:
        context.reset(reset)
