"""per-machine heavy limit from stable hardware totals, with admin settings.

Synthetic only: a throwaway SQLite database, made-up workers/machines, in-process requests. No real site,
machine, account, credential or user data is read or changed.

Rule under test (fixed initial policy, not measured per-order cost):
value = min(8, host slot total, max(1, mem_total_mb // 2560), max(1, disk_total_mb // 32768));
missing totals fall back to the original effective default. Explicit settings take priority.
"""
import json
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from server import app as server
from server import heavy_limit, slots
from page_source import chinese

ROOT = Path(__file__).resolve().parent.parent
HTML = chinese((ROOT / "server" / "static" / "admin.html").read_text(encoding="utf-8"))
ADMIN = {"Authorization": "Bearer test-admin-heavy-auto"}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin-heavy-auto")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    db = server.DB(str(tmp_path / "heavy-auto.db"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "package_info", lambda: {})
    add_worker(db, "w", "host-1")
    yield db
    db.conn.close()


def add_worker(db, wid, host, adapters=("claude_code", "codex")):
    db.run("""INSERT OR REPLACE INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
              VALUES(?,?,?,?,?,'online',10,?)""",
           wid, wid, host, json.dumps(list(adapters)), json.dumps(["attachments", "prep", "slots"]), server.now())
    return db.one("SELECT * FROM workers WHERE id=?", wid)


def set_machine(db, host, mem_total=None, disk_total=None, mem_avail=None, disk_free=None):
    db.run("""INSERT INTO machine_info(host, computer_name, model, os, mem_avail_mb, mem_total_mb,
              disk_free_mb, disk_total_mb, reported_at) VALUES(?,?,?,?,?,?,?,?,?)
              ON CONFLICT(host) DO UPDATE SET mem_avail_mb=excluded.mem_avail_mb,
              mem_total_mb=excluded.mem_total_mb, disk_free_mb=excluded.disk_free_mb,
              disk_total_mb=excluded.disk_total_mb, reported_at=excluded.reported_at""",
           host, host, "synthetic", "linux", mem_avail, mem_total, disk_free, disk_total, server.now())


def submit(**kw):
    kw.setdefault("prompt", "x")
    return server.op_submit(server.TaskIn(**kw), {"via": "key"})


def worker(db, wid="w"):
    return db.one("SELECT * FROM workers WHERE id=?", wid)


def count_db_calls(db, monkeypatch):
    """Record every db.one / db.all / db.run statement (synthetic in-process DB only)."""
    calls = []
    orig_one, orig_all, orig_run = db.one, db.all, db.run

    def one(sql, *args):
        calls.append((sql, args))
        return orig_one(sql, *args)

    def all_(sql, *args):
        calls.append((sql, args))
        return orig_all(sql, *args)

    def run(sql, *args):
        calls.append((sql, args))
        return orig_run(sql, *args)

    monkeypatch.setattr(db, "one", one)
    monkeypatch.setattr(db, "all", all_)
    monkeypatch.setattr(db, "run", run)
    return calls


# ---------------------------------------------------------------- pure fixed rule

def test_auto_rule_examples_tiers_and_missing_totals():
    # missing or invalid stable inputs never invent a number (caller falls back to the original default)
    assert heavy_limit.auto_limit(None, 512 * 1024, 10) is None
    assert heavy_limit.auto_limit(16384, None, 10) is None
    assert heavy_limit.auto_limit(16384, 512 * 1024, None) is None
    assert heavy_limit.auto_limit(0, 512 * 1024, 10) is None
    assert heavy_limit.auto_limit(True, 512 * 1024, 10) is None
    assert heavy_limit.auto_limit(16384, -1, 10) is None
    assert heavy_limit.auto_limit(16384, 512 * 1024, True) is None
    assert heavy_limit.auto_limit(16384, 512 * 1024, -1) is None

    # the two measured typical shapes, with 10 工位, both yield 3 (common default concurrency preserved)
    a = heavy_limit.auto_limit(7686, 118554, 10)
    assert (a["value"], a["mem_slots"], a["disk_slots"]) == (3, 3, 3)
    b = heavy_limit.auto_limit(8192, 233752, 10)
    assert (b["value"], b["mem_slots"], b["disk_slots"]) == (3, 3, 7)
    assert a["slot_total"] == 10 and a["ceiling"] == 8

    # one heavy place per 2.5 GiB memory and per 32 GiB disk; floor; non-zero hardware at least 1
    assert heavy_limit.MEM_MB_PER_SLOT == 2560 and heavy_limit.DISK_MB_PER_SLOT == 32768
    assert heavy_limit.auto_limit(4096, 64 * 1024, 10)["value"] == 1       # smaller machine
    assert heavy_limit.auto_limit(100, 100, 10)["value"] == 1              # non-zero tiny hardware still 1
    assert heavy_limit.auto_limit(12 * 1024, 200 * 1024, 10)["value"] == 4  # 4 vs 6 -> memory bound
    assert heavy_limit.auto_limit(16 * 1024, 128 * 1024, 10)["value"] == 4  # disk 4 vs memory 6 -> disk bound
    assert heavy_limit.auto_limit(32 * 1024, 1024 * 1024, 10)["value"] == 8  # 8 ceiling
    assert heavy_limit.auto_limit(256 * 1024, 4096 * 1024, 50)["value"] == 8
    assert heavy_limit.auto_limit(32 * 1024, 1024 * 1024, 3)["value"] == 3   # physical 工位 cap
    assert heavy_limit.auto_limit(32 * 1024, 1024 * 1024, 0)["value"] == 0   # 0 slots stays 0
    assert a["rule"] == heavy_limit.RULE
    assert "2560" in heavy_limit.RULE and "32768" in heavy_limit.RULE
    assert "内存、磁盘总容量和工位数" in heavy_limit.RULE_ZH and "默认值" in heavy_limit.RULE_ZH
    assert "最多 8 个" in heavy_limit.RULE_ZH and "初始" not in heavy_limit.RULE_ZH

    # monotonic in the stable totals (never a larger tier for a smaller machine)
    vals = [heavy_limit.auto_limit(mem, disk, 10)["value"]
            for mem in (2560, 5120, 7680, 10240) for disk in (32768, 65536, 131072, 262144)]
    for i in (0, 4, 8, 12):
        row = vals[i:i + 4]
        assert row == sorted(row)
    for j in range(4):
        col = [vals[i + j] for i in (0, 4, 8, 12)]
        assert col == sorted(col)


# ---------------------------------------------------------------- runtime: dispatch + unified function

def test_auto_dispatch_common_machine_and_queue_reason(runtime):
    db = runtime
    # MEM-ROOM: available memory has room for the 3 young heavy orders and the light one at 1.5 GiB each
    set_machine(db, "host-1", mem_total=7686, disk_total=118554, mem_avail=7600, disk_free=50000)
    info = server.host_heavy_limit_info("host-1")
    assert info["value"] == 3 and info["source"] == "auto" and info["choice"] == "inherit"
    assert (info["auto"]["mem_slots"], info["auto"]["disk_slots"], info["auto"]["slot_total"]) == (3, 3, 10)
    assert info["auto"]["mem_total_mb"] == 7686 and info["auto"]["disk_total_mb"] == 118554
    assert server.host_heavy_limit("host-1") == 3 and server.heavy_limit_mode() == "auto"

    w = worker(db)
    leased = []
    for i in range(3):
        t = submit(title=f"heavy {i}", resource_class="heavy")
        leased.append(t)
        assert server.try_lease(w)["id"] == t["id"], i
    waiting = submit(title="heavy waiting", resource_class="heavy")
    light = submit(title="light order", prompt="只读查询")

    # Without a current free-memory reading the computed cap still protects this host.
    set_machine(db, "host-1", mem_total=7686, disk_total=118554, disk_free=50000)
    assert server.try_lease(w)["id"] == light["id"]
    # Machine identity and exact load are an administrator's view.
    user = server.CUR_USER.set({"via": "key", "role": "admin"})
    try:
        listed = {t["id"]: t for t in server.op_list_tasks(status="queued", kind="run")["tasks"]}
    finally:
        server.CUR_USER.reset(user)
    row = listed[waiting["id"]]
    assert row["wait_reason"] == "heavy_limit"
    assert row["wait_reason_text"] == "高负载任务名额已满（3/3）"
    assert row["queue_reason"] == "heavy_cap_full" and row["queue_reason_text"] == "host-1 高负载任务名额已满（3/3）"
    detail = server.op_status(waiting["id"])
    assert detail["wait_reason_text"] == "高负载任务名额已满（3/3）"
    assert detail["queue_reason"] == "heavy_cap_full"

    # terminal and overview read the same host_heavy_limit_info / host_heavy_limit result
    s = server.op_slots()
    m = next(x for x in s["machines"] if x["host"] == "host-1")
    assert (m["heavy_running"], m["heavy_limit"], m["heavy_limit_override"]) == (3, 3, None)
    assert m["heavy_limit_source"] == "auto" and m["heavy_limit_source_label"] == "自动计算"
    assert m["heavy_limit_choice"] == "inherit" and m["heavy_limit_auto"]["value"] == 3
    assert s["heavy_limit_mode"] == "auto" and s["heavy_limit_default"] == 3
    assert s["heavy_limit_rule"] == heavy_limit.RULE

    # finishing one heavy frees exactly one heavy place
    first = leased[0]
    db.run("UPDATE tasks SET status='succeeded' WHERE id=?", first["id"])
    assert server.try_lease(w)["id"] == waiting["id"]


def test_different_hardware_and_old_machines_without_totals(runtime):
    db = runtime
    add_worker(db, "wa", "small")
    add_worker(db, "wb", "typical2")
    add_worker(db, "wc", "big")
    add_worker(db, "wd", "legacy")
    add_worker(db, "we", "partial")
    add_worker(db, "wf", "no-slots", adapters=("claude_code",))
    set_machine(db, "host-1", mem_total=7686, disk_total=118554)
    set_machine(db, "small", mem_total=4096, disk_total=65536)
    set_machine(db, "typical2", mem_total=8192, disk_total=233752)
    set_machine(db, "big", mem_total=32768, disk_total=1048576)
    set_machine(db, "partial", mem_total=16384)
    set_machine(db, "no-slots", mem_total=65536, disk_total=2097152)
    server.op_set_slots("no-slots", "claude_code", 0)

    assert server.host_heavy_limit("host-1") == 3
    assert server.host_heavy_limit("small") == 1
    assert server.host_heavy_limit("typical2") == 3
    assert server.host_heavy_limit("big") == 8
    assert server.host_heavy_limit("no-slots") == 0

    # missing totals: original effective default 3, source says auto fallback
    for host in ("legacy", "partial"):
        info = server.host_heavy_limit_info(host)
        assert info["value"] == 3 and info["source"] == "auto_fallback"
        assert info["auto"]["reason"] == "missing_total" and info["auto"]["fallback"] == 3
        assert "默认值" in info["source_label"]
    assert "disk_total_mb" in server.host_heavy_limit_info("partial")["auto"]["missing"]
    assert set(server.host_heavy_limit_info("legacy")["auto"]["missing"]) == {"mem_total_mb", "disk_total_mb"}

    # a legacy machine keeps the old default: exactly 3 heavy can be leased there
    wc = worker(db, "wd")
    for i in range(3):
        t = submit(title=f"legacy heavy {i}", resource_class="heavy", pin_worker="wd")
        assert server.try_lease(wc)["id"] == t["id"]
    extra = submit(title="legacy heavy 4", resource_class="heavy", pin_worker="wd")
    light = submit(title="legacy light", prompt="读文档", pin_worker="wd")
    assert server.try_lease(wc)["id"] == light["id"]
    assert server.op_status(extra["id"])["wait_reason_text"] == "高负载任务名额已满（3/3）"

    # the terminal list reports each machine's real value and source through the same function
    by_host = {m["host"]: m for m in server.op_slots()["machines"]}
    assert by_host["small"]["heavy_limit"] == 1 and by_host["small"]["heavy_limit_source"] == "auto"
    assert by_host["typical2"]["heavy_limit"] == 3 and by_host["typical2"]["heavy_limit_source"] == "auto"
    assert by_host["big"]["heavy_limit"] == 8 and by_host["big"]["heavy_limit_source"] == "auto"
    assert by_host["legacy"]["heavy_limit"] == 3 and by_host["legacy"]["heavy_limit_source"] == "auto_fallback"
    assert by_host["partial"]["heavy_limit"] == 3 and by_host["partial"]["heavy_limit_source"] == "auto_fallback"
    assert by_host["no-slots"]["heavy_limit"] == 0 and by_host["no-slots"]["heavy_limit_source"] == "auto"


def test_free_amounts_and_alerts_never_change_limit_or_tasks(runtime):
    db = runtime
    set_machine(db, "host-1", mem_total=8192, disk_total=233752, mem_avail=6000, disk_free=150000)
    before = server.host_heavy_limit_info("host-1")
    assert before["value"] == 3

    w = worker(db)
    running = [submit(title=f"running heavy {i}", resource_class="heavy") for i in range(3)]
    leased = [server.try_lease(w) for _ in range(3)]
    assert [t["id"] for t in leased] == [t["id"] for t in running]
    waiting_heavy = submit(title="waiting heavy", resource_class="heavy")

    # Free memory / disk crash to warning levels and the disk is marked low: recorded only.
    set_machine(db, "host-1", mem_total=8192, disk_total=233752, mem_avail=10, disk_free=100)
    db.run("INSERT INTO disk_policy(host, gib, low) VALUES('host-1', 10, 1) ON CONFLICT(host) DO UPDATE SET low=1")
    after = server.host_heavy_limit_info("host-1")
    assert (after["value"], after["source"]) == (before["value"], before["source"])
    assert server.host_heavy_limit("host-1") == 3

    # Existing leased orders are untouched; a light order still goes out; heavy keeps the same 3-place limit.
    for t in leased:
        row = db.one("SELECT status, worker_id FROM tasks WHERE id=?", t["id"])
        assert (row["status"], row["worker_id"]) == ("leased", "w")
    light = submit(title="light under warnings", prompt="只读查询")
    # MEM-ROOM (2026-12-22): 10 MB available cannot hold one more order: none this round (the heavy limit and
    # the running orders are untouched); the next report with room lets it go out under the disk warning
    assert server.try_lease(w) is None
    set_machine(db, "host-1", mem_total=8192, disk_total=233752, mem_avail=7800, disk_free=100)
    assert server.try_lease(w)["id"] == waiting_heavy["id"]
    assert server.host_heavy_running("host-1") == 4
    assert server.try_lease(w)["id"] == light["id"]
    s = server.op_slots()
    m = next(x for x in s["machines"] if x["host"] == "host-1")
    assert m["heavy_limit"] == 3 and m["machine"]["resource_warn"] == ["disk"]
    assert server.host_takes_orders("host-1", server.slot_hosts()["host-1"]) is True

    # Free figures moving the other way change nothing too; only the stable totals change the rule.
    set_machine(db, "host-1", mem_total=8192, disk_total=233752, mem_avail=7800, disk_free=220000)
    assert server.host_heavy_limit("host-1") == 3
    set_machine(db, "host-1", mem_total=32768, disk_total=233752, mem_avail=7800, disk_free=220000)
    assert server.host_heavy_limit("host-1") == 7      # mem 12, disk 7, slots 10 -> 7
    # no running order was stopped or moved by any of this
    for t in leased:
        assert db.one("SELECT status, worker_id FROM tasks WHERE id=?", t["id"]) == {"status": "leased", "worker_id": "w"}


def test_memory_alert_never_holds_orders_when_mem_room_off(runtime, monkeypatch):
    """AGENT_RUNTIME_MEM_PER_ORDER_MB=0 (MEM-ROOM explicitly off): 10 MB available only warns, as before 2026-12-22;
    the light order goes out at once and the heavy limit stays the same."""
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "0")
    db = runtime
    set_machine(db, "host-1", mem_total=8192, disk_total=233752, mem_avail=6000, disk_free=150000)
    w = worker(db)
    leased = [server.try_lease(w) for _ in [submit(title=f"running heavy {i}", resource_class="heavy")
                                            for i in range(3)]]
    set_machine(db, "host-1", mem_total=8192, disk_total=233752, mem_avail=10, disk_free=100)
    light = submit(title="light under warnings", prompt="只读查询")
    assert server.try_lease(w)["id"] == light["id"]
    assert server.host_heavy_limit("host-1") == 3
    for t in leased:
        assert db.one("SELECT status, worker_id FROM tasks WHERE id=?", t["id"]) == {"status": "leased", "worker_id": "w"}


def test_manual_auto_switch_fallback_and_recovery(runtime):
    db = runtime
    set_machine(db, "host-1", mem_total=32768, disk_total=1048576, mem_avail=1000, disk_free=1000)
    assert server.host_heavy_limit("host-1") == 8 and server.heavy_limit_mode() == "auto"

    # manual global setting (old call shape) keeps its exact value even with hardware totals present
    r = server.op_set_heavy_limit(2)
    assert (r["heavy_limit"], r["default"], r["max"], r["mode"]) == (2, 2, 999, "manual")
    assert server.host_heavy_limit("host-1") == 2
    assert server.host_heavy_limit_info("host-1")["source"] == "global"
    assert server.heavy_limit_settings_view()["mode"] == "manual"
    assert server.heavy_limit_settings_view()["auto_constants"] == {"mem_mb_per_slot": 2560,
                                                                     "disk_mb_per_slot": 32768, "ceiling": 8}

    # switch back to auto (value='auto' and mode='auto' both work): hardware rule applies again
    r = server.op_set_heavy_limit("auto")
    assert r["mode"] == "auto" and r["heavy_limit"] == 2     # numeric stays as missing-total fallback
    assert server.host_heavy_limit("host-1") == 8
    r = server.op_set_heavy_limit(mode="manual")
    assert r["mode"] == "manual" and server.host_heavy_limit("host-1") == 2
    r = server.op_set_heavy_limit(mode="auto")
    assert r["mode"] == "auto" and server.host_heavy_limit("host-1") == 8

    # missing totals under auto: original effective default (the stored numeric fallback)
    set_machine(db, "host-1", mem_total=None, disk_total=None)
    info = server.host_heavy_limit_info("host-1")
    assert (info["value"], info["source"]) == (2, "auto_fallback")
    assert server.host_heavy_limit("host-1") == 2
    # restore totals -> automatic computation recovers
    set_machine(db, "host-1", mem_total=7686, disk_total=118554)
    assert server.host_heavy_limit("host-1") == 3 and server.host_heavy_limit_info("host-1")["source"] == "auto"
    set_machine(db, "host-1", mem_total=32768, disk_total=1048576)
    assert server.host_heavy_limit("host-1") == 8

    # per-machine auto works under a manual global setting and returns to global when cleared
    server.op_set_heavy_limit(2)
    r = server.op_set_machine_heavy_limit("host-1", "auto")
    assert (r["heavy_limit"], r["source"], r["choice"], r["override"]) == (8, "auto", "auto", None)
    assert server.host_heavy_limit("host-1") == 8
    r = server.op_set_machine_heavy_limit("host-1", None)
    assert (r["heavy_limit"], r["source"], r["choice"]) == (2, "global", "inherit")
    assert server.host_heavy_limit("host-1") == 2

    # invalid inputs keep the old error code
    for bad in ("x", None, -1, 1000, True):
        with pytest.raises(server.HTTPException) as exc:
            server.op_set_heavy_limit(bad)
        assert exc.value.detail["error_code"] == "BAD_HEAVY_LIMIT"
    for bad in ("x", -1, 1000, True):
        with pytest.raises(server.HTTPException) as exc:
            server.op_set_machine_heavy_limit("host-1", bad)
        assert exc.value.detail["error_code"] == "BAD_HEAVY_LIMIT"
    with pytest.raises(server.HTTPException) as exc:
        server.op_set_heavy_limit(2, mode="sometimes")
    assert exc.value.detail["error_code"] == "BAD_HEAVY_LIMIT"


def test_old_config_and_overrides_including_zero_preserved(runtime):
    db = runtime
    # an existing database that had an explicit global value but no mode key stays manual
    db.run("INSERT INTO meta(key,value) VALUES(?,?)", server.HEAVY_LIMIT_KEY, "2")
    assert server.heavy_limit_mode() == "manual"
    set_machine(db, "host-1", mem_total=64 * 1024, disk_total=2048 * 1024)

    add_worker(db, "w0", "pinned-zero")
    set_machine(db, "pinned-zero", mem_total=64 * 1024, disk_total=2048 * 1024)
    # legacy row shape: heavy_limit set, mode NULL
    db.run("INSERT INTO machine_heavy_limit(host, heavy_limit, updated_at) VALUES('pinned-zero', 0, ?)", server.now())
    db.run("INSERT INTO machine_heavy_limit(host, heavy_limit, updated_at) VALUES('host-1', 4, ?)", server.now())

    assert server.host_heavy_limit("host-1") == 4
    assert server.host_heavy_limit_info("host-1")["source"] == "override"
    zero = server.host_heavy_limit_info("pinned-zero")
    assert (zero["value"], zero["source"], zero["override"], zero["choice"]) == (0, "override", 0, "override")

    # 0 really means no heavy orders, while light orders still run
    w0 = worker(db, "w0")
    heavy0 = submit(title="heavy on zero machine", resource_class="heavy", pin_worker="w0")
    light0 = submit(title="light on zero machine", prompt="读文档", pin_worker="w0")
    assert server.try_lease(w0)["id"] == light0["id"]
    assert server.op_status(heavy0["id"])["wait_reason_text"] == "高负载任务名额已满（0/0）"

    # switching the global setting to auto never overrides the per-machine 0 or explicit override
    server.op_set_heavy_limit("auto")
    assert server.host_heavy_limit("host-1") == 4 and server.host_heavy_limit("pinned-zero") == 0
    # clearing an override returns to the global auto rule
    r = server.op_set_machine_heavy_limit("pinned-zero", None)
    assert (r["heavy_limit"], r["source"], r["override"]) == (8, "auto", None)
    assert server.host_heavy_limit("pinned-zero") == 8
    # clearing host-1's override under global manual returns to the explicit global value
    server.op_set_heavy_limit(2)
    r = server.op_set_machine_heavy_limit("host-1", None)
    assert (r["heavy_limit"], r["source"]) == (2, "global")

    # host slots 0 caps auto at 0 even with large totals
    add_worker(db, "wzero", "no-slots", adapters=("claude_code",))
    set_machine(db, "no-slots", mem_total=64 * 1024, disk_total=1024 * 1024)
    server.op_set_slots("no-slots", "claude_code", 0)
    server.op_set_heavy_limit("auto")
    assert server.host_heavy_limit("no-slots") == 0


def test_lowering_limit_never_interrupts_running_tasks(runtime):
    db = runtime
    set_machine(db, "host-1", mem_total=32768, disk_total=1048576)
    w = worker(db)
    running = [submit(title=f"running {i}", resource_class="heavy") for i in range(4)]
    for t in running:
        assert server.try_lease(w)["id"] == t["id"]
    queued = submit(title="queued heavy", resource_class="heavy")
    events_before = db.one("SELECT COUNT(*) n FROM events")["n"]
    before = {t["id"]: tuple(db.one("SELECT status, worker_id, attempt FROM tasks WHERE id=?", t["id"]))
              for t in running}

    # admin turns the limit off: nothing running is stopped, requeued or moved
    r = server.op_set_machine_heavy_limit("host-1", 0)
    assert r["heavy_limit"] == 0 and r["running"] == 4
    for t in running:
        assert tuple(db.one("SELECT status, worker_id, attempt FROM tasks WHERE id=?", t["id"])) == before[t["id"]]
    assert db.one("SELECT status FROM tasks WHERE id=?", queued["id"])["status"] == "queued"
    assert db.one("SELECT COUNT(*) n FROM events")["n"] == events_before
    light = submit(title="light while heavy off", prompt="读文档")
    assert server.try_lease(w)["id"] == light["id"]

    # switching back to auto recovers the computed limit without touching running orders
    server.op_set_machine_heavy_limit("host-1", "auto")
    assert server.host_heavy_limit("host-1") == 8
    assert server.try_lease(w)["id"] == queued["id"]
    for t in running:
        assert db.one("SELECT status, worker_id FROM tasks WHERE id=?", t["id"]) == {"status": "leased", "worker_id": "w"}


def test_same_host_multiple_workers_not_double_counted(runtime):
    db = runtime
    # two workers on one host: slots are a property of the machine, union of executors counted once
    add_worker(db, "w2", "host-1", adapters=("claude_code", "codex"))
    assert server.host_slot_total("host-1") == 10        # 5 + 5, not 20
    set_machine(db, "host-1", mem_total=32768, disk_total=1048576)
    info = server.host_heavy_limit_info("host-1")
    assert info["auto"]["slot_total"] == 10 and info["auto"]["mem_slots"] == 12
    assert info["value"] == 8

    # one worker reports only claude_code; the other both: union is still two executors (10 slots)
    db.run("UPDATE workers SET adapters=? WHERE id='w'", json.dumps(["claude_code"]))
    assert server.host_slot_total("host-1") == 10
    # both report the same single executor: union is 5 slots, not 10
    db.run("UPDATE workers SET adapters=? WHERE id IN ('w','w2')", json.dumps(["claude_code"]))
    assert server.host_slot_total("host-1") == 5
    assert server.host_heavy_limit("host-1") == 5       # min(8, 5 slots, 12, 32) = 5

    # the heavy count and limit are host-level: two workers cannot each take the one heavy place
    set_machine(db, "host-1", mem_total=8192, disk_total=233752)
    assert server.host_heavy_limit("host-1") == 3
    w1, w2 = worker(db, "w"), worker(db, "w2")
    heavies = [submit(title=f"heavy {i}", resource_class="heavy") for i in range(4)]
    light = submit(title="light here", prompt="读文档")
    assert server.try_lease(w1)["id"] == heavies[0]["id"]
    assert server.try_lease(w2)["id"] == heavies[1]["id"]
    assert server.try_lease(w1)["id"] == heavies[2]["id"]
    assert server.try_lease(w2)["id"] == light["id"]       # heavy 4 waits; light still runs on the other worker
    assert server.op_status(heavies[3]["id"])["wait_reason_text"] == "高负载任务名额已满（3/3）"
    m = next(x for x in server.op_slots()["machines"] if x["host"] == "host-1")
    assert (m["heavy_running"], m["heavy_limit"], m["workers"]) == (3, 3, ["w", "w2"])

    # a host-level manual override applies to both workers; the running heavy orders count once each
    server.op_set_machine_heavy_limit("host-1", 4)
    assert server.host_heavy_limit("host-1") == 4
    assert server.try_lease(w1)["id"] == heavies[3]["id"]
    fourth = submit(title="heavy 5", resource_class="heavy")
    assert server.try_lease(w2) is None
    assert server.op_status(fourth["id"])["wait_reason_text"] == "高负载任务名额已满（4/4）"


# ---------------------------------------------------------------- permission filtering

def test_slot_machines_hide_heavy_auto_details_from_restricted_callers(runtime, monkeypatch):
    db = runtime
    set_machine(db, "host-1", mem_total=7686, disk_total=118554, mem_avail=5000, disk_free=50000)
    add_worker(db, "w2", "host-2")
    set_machine(db, "host-2", mem_total=8192, disk_total=233752, mem_avail=5000, disk_free=50000)
    member_email, owner_email = "member@example.org", "owner@example.org"
    db.run("UPDATE workers SET owner_email=? WHERE host='host-1'", member_email)
    db.run("UPDATE workers SET owner_email=? WHERE host='host-2'", owner_email)
    for name in ("p1", "p2"):
        server.op_project_create(server.ProjectIn(name=name, note="synthetic"))
    for email, role in ((member_email, "member"), (owner_email, "owner")):
        db.run("INSERT INTO members(project,email,name,role) VALUES(?,?,?,?)", server.project(), email, role, role)
        db.run("INSERT INTO member_projects(project,email,pname) VALUES(?,?,?)", server.project(), email, "p1")
        db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
               server.token_hash(role + "-token"), server.project(), email, server.now(3600))

    t_p1_a = submit(project="p1", title="p1 visible on host-1", pin_worker="w")
    t_p2_a = submit(project="p2", title="p2 secret on host-1", pin_worker="w")
    t_p1_b = submit(project="p1", title="p1 visible on host-2", pin_worker="w2")
    t_p2_b = submit(project="p2", title="p2 secret on host-2", pin_worker="w2")
    assert server.try_lease(worker(db, "w"))["id"] == t_p1_a["id"]
    assert server.try_lease(worker(db, "w"))["id"] == t_p2_a["id"]
    assert server.try_lease(worker(db, "w2"))["id"] == t_p1_b["id"]
    assert server.try_lease(worker(db, "w2"))["id"] == t_p2_b["id"]

    c = TestClient(server.app)
    try:
        # admin / full machine permission gets the exact calculation detail
        admin = c.get("/v1/slots", headers=ADMIN)
        assert admin.status_code == 200, admin.text
        sa = admin.json()
        assert sa["heavy_limit_rule"] == heavy_limit.RULE and sa["heavy_limit_mode"] == "auto"
        m_admin = next(m for m in sa["machines"] if m["host"] == "host-1")
        assert m_admin["heavy_limit"] == 3 and m_admin["heavy_limit_source"] == "auto"
        assert m_admin["heavy_limit_auto"]["mem_total_mb"] == 7686
        assert m_admin["heavy_limit_auto"]["disk_total_mb"] == 118554
        assert m_admin["heavy_limit_auto"]["mem_slots"] == 3 and m_admin["heavy_limit_auto"]["disk_slots"] == 3
        assert m_admin["heavy_limit_auto"]["rule"] == heavy_limit.RULE
        assert m_admin["heavy_limit_choice"] == "inherit"
        assert "p2 secret on host-1" in admin.text

        # a project-scoped client key (tool client): only effective limit + visible source, no hardware totals
        rk = c.post("/v1/clients", headers=ADMIN, json={"name": "p1-bot", "kind": "submitter",
                                                        "client": "program", "project": "p1"})
        assert rk.status_code == 201, rk.text
        scoped = c.get("/v1/slots", headers={"Authorization": "Bearer " + rk.json()["key"]})
        assert scoped.status_code == 200, scoped.text
        ss = scoped.json()
        assert ss["scoped"] is True
        assert "heavy_limit_rule" not in ss
        for m in ss["machines"]:
            assert m["heavy_limit"] == 3 and m["heavy_limit_source"] == "auto"
            assert m["heavy_limit_source_label"] == "自动计算"
            assert "heavy_limit_auto" not in m and "heavy_limit_choice" not in m
            assert "mem_total_mb" not in m["machine"] and "disk_total_mb" not in m["machine"]
        blob = scoped.text
        for secret in ("7686", "118554", "8192", "233752", "mem_total_mb", "disk_total_mb",
                       "mem_slots", "disk_slots", "heavy_limit_auto", "heavy_limit_rule",
                       "p2 secret on host-1", "p2 secret on host-2", t_p2_a["id"], t_p2_b["id"]):
            assert secret not in blob, secret
        assert "p1 visible on host-1" in blob and "p1 visible on host-2" in blob
        cells = [cell["task"] for m in ss["machines"] for g in m["groups"] for cell in g["cells"] if cell["state"] == "busy"]
        assert sum(1 for x in cells if x.get("other")) == 2

        # project owner (role owner) and member workbench sessions: their own machine only, no auto detail
        for role, host, visible, secret in (("owner", "host-2", "p1 visible on host-2", "p2 secret on host-2"),
                                             ("member", "host-1", "p1 visible on host-1", "p2 secret on host-1")):
            auth = {"Cookie": server.SESSION_COOKIE + "=" + role + "-token", "X-AR-Session": "1"}
            r = c.get("/v1/me/workbench", headers=auth)
            assert r.status_code == 200, (role, r.text)
            data = r.json()
            assert [m["host"] for m in data["machines"]] == [host]
            m = data["machines"][0]
            assert m["heavy_limit"] == 3 and m["heavy_limit_source"] == "auto"
            assert "heavy_limit_auto" not in m and "heavy_limit_choice" not in m
            assert "mem_total_mb" not in m["machine"] and "disk_total_mb" not in m["machine"]
            for word in ("7686", "118554", "8192", "233752", "mem_slots", "disk_slots",
                         "heavy_limit_auto", secret, "p2 secret on host-1", "p2 secret on host-2"):
                assert word not in r.text, (role, word)
            assert visible in r.text
            busy = [cell["task"] for g in m["groups"] for cell in g["cells"] if cell["state"] == "busy"]
            assert any(x.get("other") for x in busy) and not any(x.get("title") == secret for x in busy)
    finally:
        c.close()


# ---------------------------------------------------------------- host-only slot reads + poll cache

def test_host_slot_total_reads_only_current_host_and_reuses_within_poll(runtime, monkeypatch):
    db = runtime
    set_machine(db, "host-1", mem_total=7686, disk_total=118554)
    assert server.host_slot_total("host-1") == 10

    calls = count_db_calls(db, monkeypatch)
    calls.clear()
    assert server.host_slot_total("host-1") == 10
    first_count = len(calls)
    assert first_count <= 4
    assert any("workers WHERE host=?" in sql for sql, _ in calls)
    assert not any("FROM workers ORDER BY id" in sql for sql, _ in calls)

    # adding many other hosts / workers must not enlarge the query cost for this host
    for i in range(30):
        add_worker(db, f"other-{i}", f"other-host-{i}")
    calls.clear()
    assert server.host_slot_total("host-1") == 10
    assert len(calls) == first_count
    assert all("host-1" in str(args) or "worker_tokens" in sql for sql, args in calls)

    # one poll scope reuses the stable limit, slot total and running count across repeated checks
    calls.clear()
    with server.heavy_poll_scope():
        value = server.host_heavy_limit("host-1")
        assert value == 3
        assert server.host_heavy_full("host-1") is False
        first = len(calls)
        for _ in range(50):
            assert server.host_heavy_limit("host-1") == 3
            assert server.host_heavy_full("host-1") is False
        assert len(calls) == first
    assert any("machine_heavy_limit" in sql for sql, _ in calls[:first])
    assert not any("FROM workers ORDER BY id" in sql for sql, _ in calls[:first])

    # try_lease candidate selection reuses heavy facts across many queued heavy orders (one read per host)
    w = worker(db)
    for i in range(3):
        submit(title=f"busy heavy {i}", resource_class="heavy", pin_worker="w")
        assert server.try_lease(w) is not None
    for i in range(20):
        submit(title=f"waiting heavy {i}", resource_class="heavy", pin_worker="w")
    calls.clear()
    assert server.try_lease(w) is None
    heavy_reads = [sql for sql, _ in calls if "machine_heavy_limit" in sql]
    info_reads = [sql for sql, _ in calls if "FROM machine_info" in sql]
    slot_worker_reads = [sql for sql, _ in calls if "FROM workers WHERE host=?" in sql]
    assert len(heavy_reads) == 1, len(heavy_reads)
    assert len(info_reads) == 1, len(info_reads)
    assert len(slot_worker_reads) == 1, len(slot_worker_reads)


def test_lease_write_lock_rechecks_selected_host_fresh(runtime, monkeypatch):
    """A stale poll cache must not let two pollers exceed the heavy limit: the write-lock check is fresh."""
    db = runtime
    set_machine(db, "host-1", mem_total=2560, disk_total=32768)   # auto rule: 1 heavy place
    assert server.host_heavy_limit("host-1") == 1
    w = worker(db)
    a = submit(title="heavy a", resource_class="heavy", priority=1)
    b = submit(title="heavy b", resource_class="heavy", priority=2)
    racer = submit(title="heavy racer", resource_class="heavy", priority=9)

    orig = server.policy_pair
    fired = []

    def racing_policy_pair(host, adapter):
        if not fired:
            fired.append(True)
            # Simulate another poller taking the only heavy place after this poll's candidate read,
            # but before its write transaction starts.
            db.run("""UPDATE tasks SET status='leased', worker_id=?, worker_host=?, leased_at=?, lease_expires_at=?
                      WHERE id=? AND status='queued'""", "w", "host-1", server.now(), server.now(300), racer["id"])
        return orig(host, adapter)

    monkeypatch.setattr(server, "policy_pair", racing_policy_pair)
    try:
        got = server.try_lease(w)
    finally:
        monkeypatch.setattr(server, "policy_pair", orig)
    assert fired == [True]
    assert got is None
    rows = {t["id"]: t["status"] for t in db.all("SELECT id, status FROM tasks WHERE id IN (?,?,?)", a["id"], b["id"], racer["id"])}
    assert rows == {a["id"]: "queued", b["id"]: "queued", racer["id"]: "leased"}
    assert server.host_heavy_running("host-1") == 1


# ---------------------------------------------------------------- admin settings + HTTP compatibility

def test_settings_page_and_http_compatibility(runtime):
    db = runtime
    set_machine(db, "host-1", mem_total=7686, disk_total=118554)

    # static page: original entry stays; one brief Chinese help (no repeated min/max formula),
    # default hint shows effective value and source.
    for s in ("每台终端上限", "高负载任务", "/v1/settings/heavy-limit", "/heavy-limit", "重任务名额已满",
              "function editHeavyLimit", "function loadHeavyLimit", "heavyMode", "heavyAutoRule",
              "heavyDlg", "heavy_limit_source", "自动计算", "恢复自动计算"):
        if s == "heavy_limit_source":
            assert s in HTML or "m.heavy_limit_source" in HTML, s
            continue
        assert s in HTML, s
    head = HTML[HTML.index('<div class="sset adminOnly" id="heavyCard">'):HTML.index('<div class="sset" id="diskCard">')]
    assert "—" not in head
    assert "min(8," not in HTML and "min(8, " not in head
    assert "实际上限" in head and "终端池" in head and "恢复自动计算" in head
    for phrase in ("2.5 GiB", "32 GiB", "向下取整", "至少计 1", "工位数取最小值", "最多 8", "单独设置", "缺少容量信息时使用"):
        assert phrase in head, phrase

    c = TestClient(server.app)
    try:
        # admin auth unchanged: no credential is refused, admin key works on both old and new routes
        r = c.get("/v1/settings/heavy-limit")
        assert r.status_code == 401, r.text
        r = c.put("/v1/machines/host-1/heavy-limit", json={"heavy_limit": 3})
        assert r.status_code == 401, r.text

        r = c.get("/v1/settings/heavy-limit", headers=ADMIN)
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["heavy_limit"], body["default"], body["max"], body["mode"]) == (3, 3, 999, "auto")
        assert body["auto_rule"] == heavy_limit.RULE and body["auto_rule_text"] == heavy_limit.RULE_ZH
        assert body["auto_constants"] == {"mem_mb_per_slot": 2560, "disk_mb_per_slot": 32768, "ceiling": 8}

        # old global call shape still works (manual number)
        r = c.put("/v1/settings/heavy-limit", headers=ADMIN, json={"heavy_limit": 2})
        assert r.status_code == 200, r.text
        assert (r.json()["heavy_limit"], r.json()["mode"]) == (2, "manual")
        assert server.host_heavy_limit("host-1") == 2

        # new optional mode switches back to auto; old alias path too
        r = c.put("/v1/settings/heavy_limit", headers=ADMIN, json={"mode": "auto"})
        assert r.status_code == 200, r.text
        assert (r.json()["mode"], server.host_heavy_limit("host-1")) == ("auto", 3)
        r = c.put("/v1/settings/heavy-limit", headers=ADMIN, json={"heavy_limit": "auto"})
        assert r.status_code == 200 and r.json()["mode"] == "auto"

        # per-machine old call shapes and new auto switch on every existing alias
        r = c.put("/v1/machines/host-1/heavy-limit", headers=ADMIN, json={"heavy_limit": 4})
        assert r.status_code == 200, r.text
        assert (r.json()["heavy_limit"], r.json()["override"], r.json()["source"]) == (4, 4, "override")
        r = c.put("/v1/machines/host-1/heavy_limit", headers=ADMIN, json={"heavy_limit": "auto"})
        assert r.status_code == 200, r.text
        assert (r.json()["heavy_limit"], r.json()["source"], r.json()["choice"]) == (3, "auto", "auto")
        r = c.put("/v1/slots/host-1/heavy-limit", headers=ADMIN, json={"heavy_limit": None})
        assert r.status_code == 200, r.text
        assert (r.json()["heavy_limit"], r.json()["source"], r.json()["choice"]) == (3, "auto", "inherit")
        r = c.put("/v1/machines/host-1/heavy-limit", headers=ADMIN, json={"mode": "auto"})
        assert r.status_code == 200 and r.json()["source"] == "auto"
        r = c.put("/v1/machines/host-1/heavy-limit", headers=ADMIN, json={"heavy_limit": -1})
        err = r.json()
        assert r.status_code == 400 and (err.get("error_code") or (err.get("detail") or {}).get("error_code")) == "BAD_HEAVY_LIMIT"

        # list_workers top-level shape untouched by this task (workers / shared_token / server)
        r = c.get("/v1/workers", headers=ADMIN)
        assert r.status_code == 200 and set(r.json()) == {"workers", "shared_token", "server"}
    finally:
        c.close()


def test_old_database_without_mode_column_migrates_without_touching_overrides(tmp_path, monkeypatch):
    """An existing database opened by this server gains the optional mode column; old overrides (incl 0) stay."""
    import sqlite3
    path = tmp_path / "legacy.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE machine_heavy_limit(host TEXT PRIMARY KEY, heavy_limit INT NULL, updated_at TEXT, updated_by TEXT NULL);
        INSERT INTO machine_heavy_limit(host, heavy_limit, updated_at, updated_by) VALUES('host-1', 0, 't', 'admin');
        INSERT INTO machine_heavy_limit(host, heavy_limit, updated_at, updated_by) VALUES('host-2', 4, 't', 'admin');
    """)
    con.commit()
    con.close()
    db = server.DB(str(path))
    monkeypatch.setattr(server, "db", db)
    try:
        cols = {r[1] for r in db.conn.execute("PRAGMA table_info(machine_heavy_limit)")}
        assert "mode" in cols
        for host, value in (("host-1", 0), ("host-2", 4)):
            info = server.host_heavy_limit_info(host)
            assert (info["value"], info["source"], info["override"], info["choice"]) == (value, "override", value, "override")
        # clearing one old override returns to the global auto rule (no hardware totals here: original default 3)
        add_worker(db, "w2", "host-2")
        assert server.op_set_machine_heavy_limit("host-2", None)["heavy_limit"] == 3
    finally:
        db.conn.close()


# ---------------------------------------------------------------- follow-up fixes (sample_task)

def _error_body(r):
    j = r.json()
    d = j.get("detail") if isinstance(j.get("detail"), dict) else j
    return d.get("error_code"), d.get("error_msg")


def test_manual_mode_without_number_is_rejected_and_preserves_override(runtime):
    """mode='manual' with no number (omitted or null) must error and keep an existing override, 0 included.
    Old no-mode null still clears; inherit still clears; valid 0 and global legacy calls still work."""
    db = runtime
    set_machine(db, "host-1", mem_total=7686, disk_total=118554)

    def row_for(host="host-1"):
        return db.one("SELECT heavy_limit, mode FROM machine_heavy_limit WHERE host=?", host)

    # direct API: valid manual override, then null/missing number in explicit manual mode
    out = server.op_set_machine_heavy_limit("host-1", 2, "admin", "manual")
    assert (out["heavy_limit"], out["override"], out["source"]) == (2, 2, "override")
    with pytest.raises(HTTPException) as exc:
        server.op_set_machine_heavy_limit("host-1", None, "admin", "manual")
    assert exc.value.status_code == 400 and exc.value.detail["error_code"] == "BAD_HEAVY_LIMIT"
    assert "manual" in exc.value.detail["error_msg"] and "integer" in exc.value.detail["error_msg"]
    assert row_for()["heavy_limit"] == 2
    assert server.host_heavy_limit_info("host-1", fresh=True)["override"] == 2

    # an existing override of 0 is equally preserved (never mistaken for absent)
    out = server.op_set_machine_heavy_limit("host-1", 0, "admin", "manual")
    assert (out["heavy_limit"], out["override"], out["source"]) == (0, 0, "override")
    with pytest.raises(HTTPException) as exc:
        server.op_set_machine_heavy_limit("host-1", None, "admin", "manual")
    assert exc.value.status_code == 400
    assert row_for()["heavy_limit"] == 0 and row_for()["mode"] is None
    info = server.host_heavy_limit_info("host-1", fresh=True)
    assert (info["value"], info["override"], info["source"]) == (0, 0, "override")

    c = TestClient(server.app)
    try:
        # same rule over HTTP: missing field and explicit null both fail without deleting the override
        r = c.put("/v1/machines/host-1/heavy-limit", headers=ADMIN,
                  json={"heavy_limit": 5, "mode": "manual"})
        assert r.status_code == 200, r.text
        assert r.json()["override"] == 5
        for payload in ({"mode": "manual"}, {"mode": "manual", "heavy_limit": None}):
            r = c.put("/v1/machines/host-1/heavy-limit", headers=ADMIN, json=payload)
            assert r.status_code == 400, (payload, r.text)
            code, msg = _error_body(r)
            assert code == "BAD_HEAVY_LIMIT" and "manual" in msg
            assert row_for()["heavy_limit"] == 5
        r = c.put("/v1/machines/host-1/heavy-limit", headers=ADMIN,
                  json={"heavy_limit": 0, "mode": "manual"})
        assert r.status_code == 200 and r.json()["override"] == 0
        r = c.put("/v1/machines/host-1/heavy-limit", headers=ADMIN, json={"mode": "manual"})
        assert r.status_code == 400 and row_for()["heavy_limit"] == 0

        # old call without mode and explicit null still clears the override (existing compatibility)
        r = c.put("/v1/machines/host-1/heavy-limit", headers=ADMIN, json={"heavy_limit": None})
        assert r.status_code == 200, r.text
        assert r.json()["override"] is None and row_for() is None
        assert r.json()["source"] == "auto" and r.json()["choice"] == "inherit"

        # global legacy call (int) keeps working as explicit manual; inherit clears a per-machine override
        assert server.op_set_heavy_limit(6)["mode"] == "manual"
        r = c.put("/v1/machines/host-1/heavy-limit", headers=ADMIN, json={"heavy_limit": 3})
        assert r.status_code == 200 and r.json()["source"] == "override"
        r = c.put("/v1/machines/host-1/heavy-limit", headers=ADMIN, json={"mode": "inherit"})
        assert r.status_code == 200, r.text
        assert (r.json()["override"], r.json()["heavy_limit"], r.json()["source"]) == (None, 6, "global")
        assert row_for() is None

        # original global routes/fields: old int call sets manual; new mode=auto switches back
        r = c.put("/v1/settings/heavy-limit", headers=ADMIN, json={"heavy_limit": 4})
        assert r.status_code == 200, r.text
        assert (r.json()["heavy_limit"], r.json()["mode"]) == (4, "manual")
        r = c.put("/v1/settings/heavy-limit", headers=ADMIN, json={"mode": "auto"})
        assert r.status_code == 200 and r.json()["mode"] == "auto"
        assert server.host_heavy_limit_info("host-1", fresh=True)["value"] == 3
    finally:
        c.close()


def test_global_default_value_and_mode_commit_in_one_transaction(runtime, monkeypatch):
    """A failure after writing the numeric default must roll the transaction back, leaving neither half."""
    db = runtime
    assert server.op_set_heavy_limit(2)["mode"] == "manual"
    keys = (server.HEAVY_LIMIT_KEY, server.HEAVY_LIMIT_MODE_KEY)

    def stored():
        return {r["key"]: r["value"] for r in db.all(
            "SELECT key, value FROM meta WHERE key IN (?, ?)", *keys)}

    assert stored() == {server.HEAVY_LIMIT_KEY: "2", server.HEAVY_LIMIT_MODE_KEY: "manual"}
    orig = server._set_heavy_meta
    calls = []

    def fail_on_mode(key, value):
        calls.append((key, value))
        if key == server.HEAVY_LIMIT_MODE_KEY:
            raise RuntimeError("simulated mode write failure")
        return orig(key, value)

    monkeypatch.setattr(server, "_set_heavy_meta", fail_on_mode)
    # both shapes: new (value + mode) and old (value only) write the numeric default first, mode second
    for args in ((7, "auto"), (9, None)):
        calls.clear()
        with pytest.raises(RuntimeError):
            server.op_set_heavy_limit(*args)
        assert calls and calls[0][0] == server.HEAVY_LIMIT_KEY and calls[-1][0] == server.HEAVY_LIMIT_MODE_KEY
        assert stored() == {server.HEAVY_LIMIT_KEY: "2", server.HEAVY_LIMIT_MODE_KEY: "manual"}
        view = server.heavy_limit_settings_view(fresh=True)
        assert (view["heavy_limit"], view["mode"]) == (2, "manual")

    monkeypatch.setattr(server, "_set_heavy_meta", orig)
    out = server.op_set_heavy_limit(7, "auto")
    assert (out["heavy_limit"], out["mode"]) == (7, "auto")
    assert stored() == {server.HEAVY_LIMIT_KEY: "7", server.HEAVY_LIMIT_MODE_KEY: "auto"}
    # old call still sets a manual global value
    out = server.op_set_heavy_limit(4)
    assert (out["heavy_limit"], out["mode"]) == (4, "manual")
    assert stored() == {server.HEAVY_LIMIT_KEY: "4", server.HEAVY_LIMIT_MODE_KEY: "manual"}


def test_auto_slot_total_matches_slot_machines_and_excludes_missing_executors(runtime):
    """The auto formula's slot total is the same installed-slot count slot_machines shows:
    one union per host (two workers never double count), executors reported health='missing' not installed."""
    db = runtime
    add_worker(db, "w2", "host-1", adapters=("claude_code", "codex"))
    server.op_set_slots("host-1", "claude_code", 4, "admin")
    server.op_set_slots("host-1", "codex", 4, "admin")
    set_machine(db, "host-1", mem_total=65536, disk_total=1048576)

    def machine_entry():
        machines, _ = server.slot_machines(None)
        return next(m for m in machines if m["host"] == "host-1")

    # both executors installed on both workers: union slots = 4 + 4 = 8, not 16; auto limit = 8
    assert server.host_slot_total("host-1") == 8
    m = machine_entry()
    assert m["slot_total"] == 8 and m["heavy_limit"] == 8 and m["heavy_limit_source"] == "auto"
    info = server.host_heavy_limit_info("host-1", fresh=True)
    assert (info["value"], info["source"], info["auto"]["slot_total"]) == (8, "auto", 8)

    # codex explicitly reports missing: not installed, so its 4 slots leave both slot_machines and the auto rule
    server.apply_usage_report("host-1", {"codex": {"health": "missing"}})
    assert server.host_slot_total("host-1") == 4
    m = machine_entry()
    assert m["slot_total"] == 4 and m["heavy_limit"] == 4 and m["heavy_limit_source"] == "auto"
    groups = {g["adapter"]: g for g in m["groups"]}
    assert groups["claude_code"]["installed"] is True and groups["codex"]["installed"] is False
    info = server.host_heavy_limit_info("host-1", fresh=True)
    assert (info["value"], info["source"], info["auto"]["slot_total"]) == (4, "auto", 4)
    # the shared op_slots view reports the same limit and slot count
    sl = server.op_slots()
    sm = next(x for x in sl["machines"] if x["host"] == "host-1")
    assert (sm["slot_total"], sm["heavy_limit"]) == (4, 4)

    # a fresh working probe restores the executor and the former limit; nothing was changed permanently
    server.apply_usage_report("host-1", {"codex": {"health": "ok"}})
    assert server.host_slot_total("host-1") == 8
    assert server.host_heavy_limit_info("host-1", fresh=True)["value"] == 8


def test_http_submit_and_lease_follow_installed_slot_total(runtime):
    """Real synthetic HTTP requests: heavy limit comes from the same installed-slot total; missing codex slots
    are not counted and the fifth heavy waits with the normal queue/limit reason. Also checks permission shape."""
    db = runtime
    add_worker(db, "w2", "host-1", adapters=("claude_code", "codex"))
    server.op_set_slots("host-1", "claude_code", 4, "admin")
    server.op_set_slots("host-1", "codex", 4, "admin")
    set_machine(db, "host-1", mem_total=65536, disk_total=1048576)
    server.apply_usage_report("host-1", {"codex": {"health": "missing"}})
    for wid in ("w", "w2"):
        db.run("INSERT OR REPLACE INTO worker_tokens(token_hash, worker_id, created_at) VALUES(?,?,?)",
               server.token_hash("worker-token-" + wid), wid, server.now())

    c = TestClient(server.app)
    try:
        ids = []
        for i in range(5):
            r = c.post("/v1/tasks", headers=ADMIN,
                       json={"prompt": "synthetic heavy job", "title": f"http heavy {i}",
                             "resource_class": "heavy"})
            assert r.status_code in (200, 201), r.text
            ids.append(r.json()["id"])

        headers = {wid: {"Authorization": "Bearer worker-token-" + wid} for wid in ("w", "w2")}
        leased = []
        for i in range(4):
            wid = "w" if i % 2 == 0 else "w2"
            r = c.post("/w/lease?wait=0", headers=headers[wid], json={"worker_id": wid})
            assert r.status_code == 200, r.text
            task = r.json()["task"]
            assert task is not None, i
            leased.append(task["id"])
        assert len(set(leased)) == 4 and set(leased) <= set(ids)
        waiting_id = next(i for i in ids if i not in leased)
        for wid in ("w", "w2"):
            r = c.post("/w/lease?wait=0", headers=headers[wid], json={"worker_id": wid})
            assert r.status_code == 200 and r.json()["task"] is None

        detail = c.get(f"/v1/tasks/{waiting_id}", headers=ADMIN).json()
        assert detail["wait_reason"] == "heavy_limit"
        assert detail["wait_reason_text"] == "高负载任务名额已满（4/4）"
        assert detail["queue_reason"] == "heavy_cap_full"

        admin_slots = c.get("/v1/slots", headers=ADMIN).json()
        m = next(x for x in admin_slots["machines"] if x["host"] == "host-1")
        assert (m["slot_total"], m["heavy_limit"], m["heavy_limit_source"]) == (4, 4, "auto")
        assert m["heavy_limit_auto"]["slot_total"] == 4
        assert admin_slots["queue_reasons"] is not None   # new-base queue explanation preserved

        # completing one heavy frees exactly one heavy place over the same HTTP lease path
        db.run("UPDATE tasks SET status='succeeded' WHERE id=?", leased[0])
        r = c.post("/w/lease?wait=0", headers=headers["w"], json={"worker_id": "w"})
        assert r.status_code == 200 and r.json()["task"]["id"] == waiting_id
    finally:
        c.close()


MIXED = "跑全量测试。执行构建。"
BUILD_ONLY = dict(actions=["build"], mem_mb_per_slot=1024, disk_mb_per_slot=2048, ceiling=5)


def test_machine_rules_routes_and_requeue(runtime):
    db = runtime
    w = worker(db)
    other = add_worker(db, "b", "host-b")
    assert server.resource_rules.heavy_terms(None, MIXED) == ["full_test", "build"]
    server.op_set_machine_heavy_limit("host-1", 0, heavy_rules=BUILD_ONLY)
    server.op_set_machine_heavy_limit("host-b", 0, heavy_rules=BUILD_ONLY | {"actions": []})
    t = submit(prompt=MIXED)
    assert not server.try_lease(w)
    assert server.heavy_wait(server.get_task(t["id"]), [w, other]) is None
    got = server.try_lease(other)
    assert (got["id"], got["resource_class"]) == (t["id"], "light")
    server.unlease(t["id"], "b")
    server.op_set_machine_heavy_limit("host-b", heavy_rules=None)
    assert server.op_status(t["id"])["wait_reason"] == "heavy_limit"
    assert not server.try_lease(other)
    server.op_set_machine_heavy_limit("host-1", 1)
    assert server.try_lease(w)["resource_class"] == "heavy"
    db.run("UPDATE tasks SET status='running' WHERE id=?", t["id"])
    server.op_set_machine_heavy_limit("host-1", 0, heavy_rules=BUILD_ONLY | {"actions": []})
    assert server.host_heavy_running("host-1") == 1
    assert server.get_task(t["id"])["status"] == "running"
    submit(prompt=MIXED, resource_class="heavy", pin_worker="w")
    assert not server.try_lease(w)
    server.op_set_machine_heavy_limit("host-1", heavy_rules=BUILD_ONLY)
    for kw in [dict(prompt=MIXED, resource_class="light"), dict(prompt="不要执行构建。复审构建日志。"),
               dict(title=MIXED, prompt="跑全量测试")]:
        light = submit(**kw, pin_worker="w")
        assert server.try_lease(w)["id"] == light["id"]
    assert server.host_heavy_running("host-1") == 1


def test_machine_rules_shared_host_and_race(runtime, monkeypatch):
    db = runtime
    a, b = worker(db), add_worker(db, "b", "host-1")
    server.op_set_machine_heavy_limit("host-1", 1, heavy_rules=BUILD_ONLY)
    submit(prompt=MIXED, pin_worker="w")
    assert server.try_lease(a)["resource_class"] == "heavy"
    t = submit(prompt="跑全量测试", pin_worker="b")
    original = server.policy_pair
    fired = []

    def change_before_lock(host, adapter):
        if not fired:
            fired.append(host)
            server.op_set_machine_heavy_limit(host, heavy_rules=None)
        return original(host, adapter)

    monkeypatch.setattr(server, "policy_pair", change_before_lock)
    assert not server.try_lease(b)
    assert fired == ["host-1"]
    assert server.op_status(t["id"])["queue_reason"] == "heavy_cap_full"
    server.op_set_machine_heavy_limit("host-1", heavy_rules=BUILD_ONLY)
    assert server.try_lease(b)["resource_class"] == "light"
    server.op_set_machine_heavy_limit("host-1", heavy_rules=None)
    m = server.op_slots()["machines"][0]
    assert (m["heavy_running"], m["light_running"]) == (1, 1)


def test_machine_rules_api_atomic_restart_and_site(runtime, tmp_path, monkeypatch):
    db = runtime
    path = "/v1/machines/host-1/heavy-limit"
    user = {"role": "admin", "name": "synthetic"}
    monkeypatch.setitem(server.app.dependency_overrides, server.api_auth, lambda: user)
    c = TestClient(server.app)
    try:
        def put(**body):
            return c.put(path, json=body)

        assert put(heavy_limit=0).json()["heavy_rules_source"] == "default"
        assert put(heavy_rules=BUILD_ONLY).json()["override"] == 0
        assert put(heavy_limit=2).json()["heavy_rules"] == BUILD_ONLY
        for bad in [{}, [], BUILD_ONLY | {"extra": 1}, BUILD_ONLY | {"actions": ["x"]},
                    BUILD_ONLY | {"actions": ["build"] * 2}, BUILD_ONLY | {"actions": "build"},
                    BUILD_ONLY | {"ceiling": 1000}, BUILD_ONLY | {"mem_mb_per_slot": True},
                    BUILD_ONLY | {"disk_mb_per_slot": 0}, BUILD_ONLY | {"ceiling": 1.5},
                    BUILD_ONLY | {"disk_mb_per_slot": 2**31}]:
            assert put(heavy_limit=0, heavy_rules=bad).status_code == 400
        assert put(heavy_limit=-1, heavy_rules=None).status_code == 400
        user["role"] = "member"
        assert put(heavy_limit=0, heavy_rules=None).status_code == 403
        user["role"] = "admin"
        assert server.host_heavy_limit("host-1") == 2
        assert db.all("SELECT updated_by FROM machine_heavy_rules_log") == [{"updated_by": "synthetic"}]
        assert put(mode="auto").json()["source"] == "auto_fallback"
        set_machine(db, "host-1", 8192, 8192)
        result = put(mode="inherit").json()
        assert result["heavy_limit"] == 4 and result["auto"]["ceiling"] == 5
        assert c.get("/v1/slots").json()["machines"][0]["heavy_rules"] == BUILD_ONLY
        for path_db, source in [(str(tmp_path / "mirror.db"), "default"), (db.path, "override")]:
            site = server.DB(path_db)
            try:
                monkeypatch.setattr(server, "db", site)
                add_worker(site, "w", "host-1")
                assert server.host_heavy_limit_info("host-1")["heavy_rules_source"] == source
            finally:
                site.conn.close()
                monkeypatch.setattr(server, "db", db)
        reset = put(heavy_rules=None).json()
        assert reset["heavy_rules_source"] == "default"
        assert reset["heavy_rules"] == server.default_machine_rules()
        assert reset["choice"] == "inherit"
    finally:
        c.close()


def test_machine_rules_rollback_on_audit_error(runtime, monkeypatch):
    db = runtime
    server.op_set_machine_heavy_limit("host-1", 0, heavy_rules=BUILD_ONLY)
    run = db.run

    def fail_log(sql, *args):
        if "INSERT INTO machine_heavy_rules_log" in sql:
            raise RuntimeError("synthetic audit failure")
        return run(sql, *args)

    monkeypatch.setattr(db, "run", fail_log)
    with pytest.raises(RuntimeError, match="synthetic audit failure"):
        server.op_set_machine_heavy_limit("host-1", 7, heavy_rules=None)
    info = server.host_heavy_limit_info("host-1")
    assert info["override"] == 0 and info["heavy_rules"] == BUILD_ONLY


def test_machine_rules_competing_workers(runtime):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    db = runtime
    workers = [worker(db), add_worker(db, "b", "host-1")]
    server.op_set_machine_heavy_limit("host-1", 1, heavy_rules=BUILD_ONLY)
    for w in workers:
        submit(prompt=MIXED, pin_worker=w["id"])
    start = Barrier(2)

    def claim(w):
        start.wait(timeout=10)
        return server.try_lease(w)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, workers))
    assert sum(r is not None for r in results) == 1
    assert server.host_heavy_running("host-1") == 1
