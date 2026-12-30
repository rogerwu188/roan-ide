"""SUB-FIRST-WARN: a project_auto order (no policy ranking) choosing between project sessions.

A paid executor leaves it to an idle-polling subscription session only when that machine could really take it
now (eligible: heavy limit, capabilities, repo/pool access, quota, free slot, idle session). Disk warnings only
warn (2026-12-17 Maintainer): they never change which machine takes the order, never hold it back and never touch a
running order. MEM-ROOM (维护者 2026-12-22: 内存不够时先不接新单, on by default at 1536 MB per order) changed memory
only: a machine whose available memory cannot hold one more order takes none this round and is not waited for.
With AGENT_RUNTIME_MEM_PER_ORDER_MB=0 memory warnings only warn again, like disk warnings. Synthetic data on an
isolated temp database only.
"""
import asyncio
import json

import pytest

from server import app as server

PROJECT = "projx"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin-subwarn")
    db = server.DB(str(tmp_path / "subwarn.db"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "package_info", lambda: {})
    monkeypatch.setattr(server, "polling", {})
    db.run("INSERT INTO meta(key,value) VALUES(?,?)", server.SHARED_GRACE_KEY, server.now())
    db.run("INSERT INTO projects(name,created_at) VALUES(?,?)", PROJECT, server.now())
    for wid, host, kind in (("wpaid", "hpaid", "relay"), ("wsub", "hsub", "subscription")):
        db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
                  VALUES(?,?,?,'["codex"]','["prep"]','online',2,?)""", wid, wid, host, server.now())
        db.run("INSERT INTO adapter_usage(host,adapter,account_auto) VALUES(?,?,?)", host, "codex", kind)
        db.run("""INSERT INTO project_sessions(project,name,worker_id,adapter,created_at)
                  VALUES(?,?,?,?,?)""", PROJECT, f"s-{wid}", wid, "codex", server.now())
    assert server.paid_account("hpaid", "codex") and not server.paid_account("hsub", "codex")
    yield db
    db.conn.close()


def worker(db, wid):
    return db.one("SELECT * FROM workers WHERE id=?", wid)


def submit(**kw):
    kw.setdefault("repo", "owner/heavy-repo")
    kw.setdefault("resource_class", "heavy")
    return server.create_task(server.TaskIn(prompt="synthetic order", project=PROJECT, adapter="codex", **kw))[0]


def warn(db, host, disk=True, mem=True):
    """Disk + memory warnings through the real heartbeat path."""
    machine = {}
    if disk:
        machine["disk_free_mb"] = 1
    if mem:
        machine |= {"mem_avail_mb": 10, "mem_total_mb": 16384}
    w = worker(db, "wpaid" if host == "hpaid" else "wsub")
    asyncio.run(server.heartbeat(server.HeartbeatIn(worker_id=w["id"], machine=machine)))
    if disk:
        assert server.low_disk(host)


def lease(db, wid):
    t = server.try_lease(worker(db, wid))
    return t and t["id"]


def poll_sub():
    server.polling["wsub"] = 1


def pick(db, warned_hosts=(), mem=False):
    """Paid worker polls first while the subscription worker is idle-polling; then the subscription one."""
    t = submit()
    assert server.project_auto(db.one("SELECT * FROM tasks WHERE id=?", t["id"]))
    for h in warned_hosts:
        warn(db, h, mem=mem)
    poll_sub()
    first = lease(db, "wpaid")
    if first:
        return t["id"], "wpaid" if first == t["id"] else first
    return t["id"], "wsub" if lease(db, "wsub") == t["id"] else None


def test_no_warning_paid_yields_to_idle_subscription(env):
    tid, who = pick(env)
    assert who == "wsub"


@pytest.mark.parametrize("hosts", [("hsub",), ("hpaid",), ("hsub", "hpaid")])
def test_warnings_do_not_change_the_choice(env, hosts):
    """Disk warnings on either machine: the same machine is chosen as with no warning."""
    tid, who = pick(env, hosts)
    assert who == "wsub", f"a disk warning moved the order to {who}"


def test_memory_short_subscription_is_not_waited_for(env):
    """MEM-ROOM: 10 MB available on the subscription machine: it takes nothing new, the paid one takes it."""
    tid, who = pick(env, ("hsub",), mem=True)
    assert who == "wpaid"


def test_memory_short_paid_leaves_it_to_subscription(env):
    tid, who = pick(env, ("hpaid",), mem=True)
    assert who == "wsub"


@pytest.mark.parametrize("hosts", [("hsub",), ("hpaid",), ("hsub", "hpaid")])
def test_memory_warnings_do_not_change_the_choice_when_off(env, monkeypatch, hosts):
    """AGENT_RUNTIME_MEM_PER_ORDER_MB=0 (MEM-ROOM explicitly off): disk + memory warnings on either machine leave
    the choice as with no warning."""
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "0")
    tid, who = pick(env, hosts, mem=True)
    assert who == "wsub", f"a disk/memory warning moved the order to {who}"


def test_no_subscription_polling_paid_takes_it(env):
    t = submit()
    warn(env, "hsub")
    assert lease(env, "wpaid") == t["id"]


def test_subscription_heavy_limit_full_paid_takes_it(env):
    env.run("INSERT INTO machine_heavy_limit(host,heavy_limit,updated_at) VALUES('hsub',0,?)", server.now())
    t = submit()
    poll_sub()
    assert lease(env, "wpaid") == t["id"], "paid yielded to a machine at its heavy limit (deadlock)"


def test_subscription_heavy_limit_full_light_order_still_yields(env):
    env.run("INSERT INTO machine_heavy_limit(host,heavy_limit,updated_at) VALUES('hsub',0,?)", server.now())
    t = submit(repo=None, resource_class="light")
    poll_sub()
    assert lease(env, "wpaid") is None and lease(env, "wsub") == t["id"]


def test_subscription_missing_capability_paid_takes_it(env):
    caps = {"items": {"repo_access": {"ok": False, "code": "REPO_DENIED"}}}
    env.run("UPDATE workers SET capabilities=? WHERE id='wsub'", json.dumps(caps))
    t = submit()
    poll_sub()
    assert lease(env, "wpaid") == t["id"], "paid yielded to a machine missing a needed capability"


def test_subscription_quota_exhausted_paid_takes_it(env):
    env.run("UPDATE adapter_usage SET manual_pct=0, manual_at=? WHERE host='hsub'", server.now())
    assert "codex" in server.blocked_adapters("hsub")
    t = submit()
    poll_sub()
    assert lease(env, "wpaid") == t["id"]


def test_subscription_busy_paid_takes_it(env):
    env.run("UPDATE workers SET max_concurrency=1 WHERE id='wsub'")
    busy = submit(repo=None, resource_class="light", pin_worker="wsub")
    assert lease(env, "wsub") == busy["id"]
    t = submit()
    poll_sub()
    assert lease(env, "wpaid") == t["id"]


@pytest.mark.parametrize("mem", [False, True])
def test_running_order_untouched_by_warnings(env, mem):
    running = submit(pin_worker="wsub")
    assert lease(env, "wsub") == running["id"]
    env.run("UPDATE tasks SET status='running' WHERE id=?", running["id"])
    warn(env, "hsub", mem=mem)
    warn(env, "hpaid", mem=mem)
    t = submit()
    poll_sub()
    lease(env, "wpaid")
    lease(env, "wsub")
    row = env.one("SELECT status, worker_id FROM tasks WHERE id=?", running["id"])
    assert (row["status"], row["worker_id"]) == ("running", "wsub")
    # disk warnings only warn; MEM-ROOM: with no memory for one more on either machine the new order waits
    assert env.one("SELECT status FROM tasks WHERE id=?", t["id"])["status"] == ("queued" if mem else "leased")


def test_running_order_and_new_order_untouched_by_memory_warnings_when_off(env, monkeypatch):
    """AGENT_RUNTIME_MEM_PER_ORDER_MB=0: memory warnings only warn, the new order goes out as before MEM-ROOM."""
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "0")
    running = submit(pin_worker="wsub")
    assert lease(env, "wsub") == running["id"]
    env.run("UPDATE tasks SET status='running' WHERE id=?", running["id"])
    warn(env, "hsub")
    warn(env, "hpaid")
    t = submit()
    poll_sub()
    lease(env, "wpaid")
    lease(env, "wsub")
    row = env.one("SELECT status, worker_id FROM tasks WHERE id=?", running["id"])
    assert (row["status"], row["worker_id"]) == ("running", "wsub")
    assert env.one("SELECT status FROM tasks WHERE id=?", t["id"])["status"] == "leased"
