"""In-process replays of the reported queue states. Only synthetic data and an in-memory DB."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from server import app as s
from server.lease_wakeup import LeaseWakeup
from sources_util import subscriptions_first  # noqa: F401

WORKER = {"Authorization": "Bearer test-lease-worker"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-lease-admin")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "test-lease-worker")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setattr(s, "db", s.DB(":memory:"))
    monkeypatch.setattr(s, "polling", {})
    monkeypatch.setattr(s, "checking_inputs", {})
    monkeypatch.setattr(s, "package_info", lambda: {})
    c = TestClient(s.app, headers={"Authorization": "Bearer test-lease-admin"})
    try:
        yield c
    finally:
        c.close()
        s.db.conn.close()


@pytest.fixture
def rt(client):
    return s, client


def register(c, num=3, adapters=("codex",), name="w", version="0.5.15", features=("slots", "prep"), **report):
    host = f"host{num}"
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name=name, max_concurrency=2,
               adapters=adapters, features=features, release_version=version, **report))
    assert r.is_success, r.text
    s.set_machine(host, {"num": num})
    return r.json()["worker_id"]


def submit(c, **kw):
    r = c.post("/v1/tasks", json={"prompt": "写个摘要", **kw})
    assert r.is_success, r.text
    return r.json()["id"]


def lease(c, wid, wait=0):
    r = c.post(f"/w/lease?wait={wait}", headers=WORKER, json={"worker_id": wid})
    assert r.is_success, r.text
    return r.json()["task"]


def queued(c, tid, code, *parts):
    row = c.get("/v1/tasks/" + tid).json()
    listed = next(t for t in c.get("/v1/tasks").json()["tasks"] if t["id"] == tid)
    assert row["queue_reason"] == listed["queue_reason"] == code, row["queue_reason_text"]
    text = row["queue_reason_text"]
    assert listed["queue_reason_text"] == text
    assert all(part in text for part in parts), text
    return row


def capacity(c, wid, expected):
    w = next(w for w in c.get("/v1/workers").json()["workers"] if w["id"] == wid)
    m = next(m for m in c.get("/v1/slots").json()["machines"] if wid in m["workers"])
    assert w["slot_available"] == m["slot_available"] == expected, w["capacity_summary"]
    return w, m


def occupy(c, wid, adapter="codex", **kw):
    tid = submit(c, pin_worker=wid, adapter=adapter, **kw)
    assert lease(c, wid)["id"] == tid
    return tid


def heartbeat(c, wid, **fields):
    r = c.post("/w/heartbeat", headers=WORKER, json={"worker_id": wid, **fields})
    assert r.is_success, r.text
    return r.json()


def local_full(c, wid):
    heartbeat(c, wid, slot_cap=2, admission_paused=False,
              lease_state=dict(limit=2, running=2, phase="at_limit", waiting=False))
    w, m = capacity(c, wid, 0)
    assert w["max_concurrency"] == w["slot_cap"] == 2
    assert w["admission_label"] == m["admission_label"] == "本机上限 2 个任务，已满"
    assert w["admission_label"] in w["capacity_summary"] and not w["admission_paused"]
    assert "Codex 可接收 0 个任务" in w["capacity_summary"]
    assert next(e for e in w["executor_capacity"] if e["adapter"] == "codex")["reason"] == "local_limit"
    assert next(g for g in m["groups"] if g["adapter"] == "codex")["available"] == 0
    assert lease(c, wid) is None


def release_one(c, wid):
    tid = s.db.one("SELECT id FROM tasks WHERE worker_id=? AND status='running' LIMIT 1", wid)["id"]
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json={"worker_id": wid, "status": "succeeded"})
    assert r.is_success, r.text
    capacity(c, wid, 1)


def three_at_two(c, version="0.5.15"):
    wid = register(c, adapters=("codex", "claude_code"), version=version)
    s.apply_usage_report("host3", {"claude_code": {"health": "quota"}})
    s.op_set_slots("host3", "codex", 5)
    for _ in range(2):
        tid = occupy(c, wid)
        s.db.run("UPDATE tasks SET status='running',leased_at=? WHERE id=?", s.now(-180), tid)
    s.note_machine("host3", {"mem_avail_mb": 4200, "mem_total_mb": 7686, "disk_total_mb": 118554})
    w, _ = capacity(c, wid, 3)
    # With the small-machine margin, 4200 MiB still covers all three free slots.
    assert w["mem_margin_mb"] == 256 and w["mem_room_light_orders"] == 7 and not w["mem_short"]
    assert s.host_running("host3") == {"codex": 2}
    return wid


@pytest.mark.parametrize("age,fields,kind", [
    pytest.param(1445, dict(prefer="codex", task_type="other", resource_class="light"), "light",
                 id=f"t_{1:016x}"),
    pytest.param(435, dict(prefer="subscription", task_type="coding"), "light", id=f"t_{2:016x}"),
    pytest.param(521, dict(priority=0, prompt="跑全量测试"), "heavy", id=f"t_{3:016x}"),
])
def test_pinned_snapshot_first_eligible_poll(client, age, fields, kind):
    # Only the queue age is replayed. No historical poll cadence is assumed.
    wid = three_at_two(client)
    other = register(client, 4)
    tid = submit(client, pin_worker=f"{3:d}#", **fields)
    s.db.run("UPDATE tasks SET created_at=?,queued_at=? WHERE id=?", s.now(-age), s.now(-age), tid)
    task = s.get_task(tid)
    assert task["resource_class"] == kind and not task["repo"]
    if kind == "heavy":
        assert task["resource_class_from"] == "keyword" and task["priority"] == 0
    queued(client, tid, "awaiting_lease", f"{3:d}#机 等待可用工位接收任务")
    assert lease(client, other) is None
    local_full(client, wid)
    assert queued(client, tid, "local_limit")["queue_reason_text"] == f"{3:d}# 本机上限 2 个任务，已满"
    assert lease(client, other) is None
    release_one(client, wid)
    got = lease(client, wid)
    assert (got["id"], got["adapter"]) == (tid, "codex")


def test_returned_past_trace_vs_current_capacity(client):
    three = three_at_two(client, "0.5.20")
    zero, one = register(client, 0), register(client, 1)
    s.note_machine("host0", {"mem_avail_mb": 100, "mem_total_mb": 8192})
    s.op_set_slots("host1", "codex", 0)
    tid = submit(client, task_type="coding", resource_class="light")
    assert lease(client, three)["id"] == tid
    s.unlease(tid, three)
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-940), tid)
    # One possible earlier scan. A trace is not a synchronous all-host snapshot.
    s.op_set_slots("host3", "codex", 2)
    assert lease(client, three) is None
    trace = json.loads(s.get_task(tid)["policy_attempts"])
    reasons = {a["adapter"]: a["reason"] for a in trace if a["account_type"] == "subscription"}
    assert reasons["claude_code"] == "额度已用完" and reasons["codex"] == "工位已满"
    queued(client, tid, "multiple_blockers", f"{0:d}#机 内存不足：可用 100 MB", f"{1:d}#机", "已暂停接收任务", f"{3:d}#机", "工位已满")
    s.op_set_slots("host3", "codex", 5)
    capacity(client, three, 3)
    s.polling.update({zero: 1, one: 1})
    detail = queued(client, tid, "awaiting_lease", f"{3:d}#机 等待可用工位接收任务")
    assert detail["policy_attempts"] == trace
    assert "上次尝试" in detail["policy_attempts_note"]
    local_full(client, three)
    queued(client, tid, "multiple_blockers", f"{0:d}#机 内存不足：可用 100 MB", f"{1:d}#机", "已暂停接收任务", f"{3:d}# 本机上限 2 个任务，已满")
    release_one(client, three)
    got = lease(client, three)
    assert (got["id"], got["adapter"]) == (tid, "codex")


def test_guard_survives_peer_renewal_and_clears_on_recovery(client):
    wid = register(client, slot_cap=2, admission_paused=True)
    s.op_set_slots("host3", "codex", 5)
    tid = submit(client, pin_worker=wid)
    heartbeat(client, wid, retrying={})
    heartbeat(client, wid, slot_cap=True, admission_paused="false")
    w, m = capacity(client, wid, 0)
    assert w["admission_paused"] and m["admission_label"] == "本机已启用内存保护，暂停接收任务"
    assert queued(client, tid, "local_memory")["queue_reason_text"] == f"{3:d}# 本机已启用内存保护，暂停接收任务"
    assert lease(client, wid) is None
    heartbeat(client, wid, admission_paused=False)
    capacity(client, wid, 2)
    assert lease(client, wid)["id"] == tid


def test_effective_limit_only_worker_and_report_expiry(client):
    wid = register(client)
    s.op_set_slots("host3", "codex", 5)
    heartbeat(client, wid, lease_state=dict(limit=2, running=2, phase="at_limit", waiting=False))
    tid = submit(client, pin_worker=wid)
    capacity(client, wid, 0)
    queued(client, tid, "local_limit", f"{3:d}# 本机上限 2 个任务，已满")
    scoped = {"via": "client", "project": "default", "client_id": "scoped"}
    assert s.queue_view.views(s, [s.get_task(tid)], scoped)[tid]["queue_reason_text"] == "本机并发已满"
    data = json.loads(s.require_worker(wid)["admission"])
    data["at"] = s.now(-61)
    s.db.run("UPDATE workers SET admission=? WHERE id=?", json.dumps(data), wid)
    capacity(client, wid, 5)
    assert lease(client, wid)["id"] == tid


def test_register_and_admin_changes_never_latch_a_lower_server_setting(client):
    wid = register(client, slot_cap=2)
    s.op_set_slots("host3", "codex", 1)
    capacity(client, wid, 1)
    heartbeat(client, wid, slot_cap=2, lease_state=dict(limit=1, running=0, phase="idle", waiting=False))
    s.op_set_slots("host3", "codex", 5)
    capacity(client, wid, 2)
    heartbeat(client, wid, admission_paused=True)
    assert register(client, id=wid) == wid
    capacity(client, wid, 5)
    heartbeat(client, wid, slot_cap=None, lease_state=dict(limit=1, running=0, phase="idle", waiting=False))
    capacity(client, wid, 5)


@pytest.mark.parametrize("paused", [False, True])
def test_auto_selection_skips_locally_unavailable_worker_even_with_open_poll(client, paused):
    three, four = register(client, slot_cap=2), register(client, 4)
    s.op_set_slots("host3", "codex", 5)
    s.op_set_slots("host4", "codex", 2)
    occupy(client, four)
    if paused:
        heartbeat(client, three, admission_paused=True)
    else:
        local_full(client, three)
    # The empty server ledger makes 示例工位 look lighter than 示例工位. Neither the
    # 15-second spread preference nor a stale open poll should hold this order.
    tid = submit(client, task_type="coding")
    assert not s.spread_rivals(s.get_task(tid), s.require_worker(four), "codex", None, [], {})
    s.polling[three] = 1
    assert lease(client, four)["id"] == tid
    s.op_set_slots("host4", "codex", 3)
    staff = s.StaffFields(role="核对工位")
    s.connector_session({"role": "admin"}, "default", "auto", adapter="codex", staff=staff)
    assert s.psession_get("default", "auto")["worker_id"] == four
    s.connector_session({"role": "admin"}, "default", "pin", machine=f"{3:d}#", adapter="codex", staff=staff)
    assert s.psession_get("default", "pin")["worker_id"] == three


def test_auto_session_compares_remaining_local_capacity(client):
    three, four = register(client, slot_cap=2), register(client, 4)
    s.op_set_slots("host3", "codex", 5)
    s.op_set_slots("host4", "codex", 2)
    occupy(client, three)
    w, m = capacity(client, three, 1)
    assert s.worker_cap(s.require_worker(three)) == w["max_concurrency"] == 2
    group = next(g for g in m["groups"] if g["adapter"] == "codex")
    assert group["available"] == sum(cell["state"] == "idle" for cell in group["cells"]) == 1
    s.connector_session({"role": "admin"}, "default", "auto", adapter="codex", staff=s.StaffFields(role="核对工位"))
    assert s.psession_get("default", "auto")["worker_id"] == four


def test_peer_worker_shares_slots_but_not_local_memory_guard(client):
    blocked = register(client, slot_cap=2, admission_paused=True)
    ready = register(client, name="peer", slot_cap=2)
    s.op_set_slots("host3", "codex", 5)
    tid = submit(client, task_type="coding")
    assert lease(client, blocked) is None
    _, m = capacity(client, ready, 2)
    assert not m["admission_label"]
    assert lease(client, ready)["id"] == tid
    capacity(client, ready, 1)


def test_guard_rechecked_in_final_claim_transaction(client, monkeypatch):
    wid = register(client, slot_cap=2)
    tid = submit(client, task_type="coding")
    trace = s.policy_trace

    def pause_during_scan(*args, **kwargs):
        s.db.run("UPDATE workers SET admission=? WHERE id=?", json.dumps({"slot_cap": 2, "paused": True}), wid)
        return trace(*args, **kwargs)

    monkeypatch.setattr(s, "policy_trace", pause_during_scan)
    assert lease(client, wid) is None
    queued(client, tid, "local_memory", f"{3:d}# 本机已启用内存保护，暂停接收任务")


def test_project_cap_borrows_after_competing_project(client):
    wid = register(client)
    occupy(client, wid)
    s.db.run("UPDATE projects SET concurrency_limit=1 WHERE name='default'")
    tid = submit(client, pin_worker=wid)
    queued(client, tid, "awaiting_lease")
    s.op_project_create(s.ProjectIn(name="studio"))
    other = submit(client, project="studio")
    assert lease(client, wid)["id"] == other
    assert lease(client, wid)["id"] == tid


def test_reserved_public_slot(client):
    wid = register(client)
    s.op_set_slots("host3", "codex", 1)
    s.op_project_create(s.ProjectIn(name="studio"))
    s.db.run("UPDATE projects SET concurrency_limit=1 WHERE name='studio'")
    s.db.run("UPDATE projects SET reserved_slots=1 WHERE name='default'")
    tid = submit(client, project="studio")
    queued(client, tid, "awaiting_lease")
    owner = submit(client, priority=9)
    assert lease(client, wid)["id"] == owner
    assert lease(client, wid) is None
    s.db.run("UPDATE tasks SET status='succeeded' WHERE id=?", owner)
    assert lease(client, wid)["id"] == tid


def test_worker_aggregate_after_downsize(client):
    wid = register(client, adapters=("codex", "claude_code"))
    for _ in range(2):
        occupy(client, wid, "claude_code")
    s.op_set_slots("host3", "codex", 2)
    s.op_set_slots("host3", "claude_code", 0)
    tid = submit(client, pin_worker=wid, adapter="codex")
    queued(client, tid, "pinned_worker_busy", f"{3:d}#机", "工位总并发已满（2/2）")
    w, m = capacity(client, wid, 0)
    assert "工位总并发已满" in w["capacity_summary"]
    assert not any(g["available"] for g in m["groups"])
    assert lease(client, wid) is None
    s.op_set_slots("host3", "codex", 3)
    capacity(client, wid, 1)
    assert lease(client, wid)["id"] == tid


def test_adapter_full_with_other_slots_free(client, subscriptions_first):
    wid = register(client, adapters=("codex", "claude_code"))
    s.op_set_slots("host3", "codex", 1)
    occupy(client, wid)
    tid = submit(client, pin_worker=wid, adapter="codex", source="admin")
    queued(client, tid, "pinned_worker_busy", f"{3:d}#机", "Codex", "工位已满（1/1")
    assert lease(client, wid) is None
    named = submit(client, pin_worker=wid, adapter="codex")
    if subscriptions_first:
        queued(client, named, "awaiting_lease")
        got = lease(client, wid)
        assert (got["id"], got["adapter"]) == (named, "claude_code")
    else:
        queued(client, named, "pinned_worker_busy", "Codex")
        assert lease(client, wid) is None
        assert occupy(client, wid, "claude_code") != tid


def test_same_host_preparation_counts_once_across_workers(client):
    a, b = register(client), register(client, name="peer")
    assert a != b
    s.op_set_slots("host3", "codex", 2)
    occupy(client, a)
    capacity(client, b, 1)
    occupy(client, b)
    tid = submit(client, pin_worker=b)
    queued(client, tid, "pinned_worker_busy", f"{3:d}#机", "2/2，含准备中的任务 2 个")
    assert lease(client, b) is None
    capacity(client, a, 0)


def test_scoped_detail_omits_machine_and_other_orders(client):
    wid = register(client)
    s.op_set_slots("host3", "codex", 1)
    occupy(client, wid)
    tid = submit(client, pin_worker=wid)
    user = {"via": "client", "project": "default", "client_id": "scoped"}
    view = s.queue_view.views(s, [s.get_task(tid)], user)[tid]
    assert view["expected_worker_id"] is None
    assert "工位已满" in view["queue_reason_text"]
    assert all(p not in view["queue_reason_text"] for p in (f"{3:d}#", "host3", "备料", "1/1"))


def test_legacy_process_limit_is_shared_between_its_adapters(client):
    wid = register(client, adapters=("codex", "claude_code"), features=("prep",))
    capacity(client, wid, 2)
    occupy(client, wid)
    capacity(client, wid, 1)
    occupy(client, wid, "claude_code")
    capacity(client, wid, 0)
    tid = submit(client, pin_worker=wid)
    queued(client, tid, "pinned_worker_busy", f"{3:d}#机 工位总并发已满（2/2）")
    assert lease(client, wid) is None


def test_mixed_host_counts_a_legacy_process_only_once(client):
    busy = register(client)
    occupy(client, busy)
    s.db.run("UPDATE workers SET maintenance_at=? WHERE id=?", s.now(), busy)
    register(client, name="peer")
    register(client, name="old", adapters=("codex", "claude_code"), features=("prep",))
    # The peer has four shared Codex places. The old process has two in total.
    data = client.get("/v1/slots").json()
    assert data["slot_available"] == data["machines"][0]["slot_available"] == 6


def test_heavy_takes_one_slot_but_has_separate_shared_cap(client):
    a, b = register(client), register(client, name="peer")
    s.op_set_slots("host3", "codex", 3)
    s.op_set_heavy_limit(1)
    occupy(client, a, resource_class="heavy")
    capacity(client, b, 2)
    tid = submit(client, pin_worker=b, priority=0, prompt="跑全量测试")
    queued(client, tid, "heavy_cap_full", f"{3:d}#机", "高负载任务名额已满（1/1）")
    assert lease(client, b) is None
    occupy(client, b, resource_class="light")
    s.op_set_heavy_limit(2)
    assert lease(client, b)["id"] == tid


@pytest.mark.parametrize("kind", ["heavy", "light"])
def test_zero_is_paused(client, kind):
    wid = register(client)
    s.op_set_slots("host3", "codex", 0)
    tid = submit(client, pin_worker=wid, resource_class=kind)
    queued(client, tid, "slots_paused", f"{3:d}#机", "已暂停接收任务")
    w, m = capacity(client, wid, 0)
    assert "已暂停接收任务" in w["capacity_summary"]
    assert next(g for g in m["groups"] if g["adapter"] == "codex")["status_label"] == "已暂停接收任务"
    assert lease(client, wid) is None


@pytest.mark.parametrize("health,code,label", [("auth", "no_matching_executor", "登录失效"),
                                               ("quota", "adapter_quota_exhausted", "额度")])
def test_blocked_executor_excluded_in_both_views(client, health, code, label):
    wid = register(client)
    s.apply_usage_report("host3", {"codex": {"health": "ok"}})
    s.apply_usage_report("host3", {"codex": {"health": health}})
    tid = submit(client, pin_worker=wid)
    queued(client, tid, code, f"{3:d}#机", label)
    w, m = capacity(client, wid, 0)
    assert label in w["capacity_summary"] and w["slot_free"] > 0
    assert label in next(g for g in m["groups"] if g["adapter"] == "codex")["status_label"]
    assert lease(client, wid) is None


def test_startup_fault_and_local_guard_recover_independently(client, subscriptions_first):
    wid = register(client, adapters=("codex", "claude_code"), slot_cap=2)
    heartbeat(client, wid, usage={"codex": {"health": "timeout", "timeout_streak": 2}})
    w, m = capacity(client, wid, 2)
    message = f"{3:d}# Codex 启动无响应，暂停接收任务"
    assert w["startup_warnings"] == m["startup_warnings"] == [message]
    for rows in (w["executor_capacity"], m["groups"]):
        assert {e["adapter"]: e["available"] for e in rows if e["adapter"] in ("codex", "claude_code")} == {
            "codex": 0, "claude_code": 2}
    tid = submit(client, adapter="codex", pin_worker=wid, source="admin")
    assert queued(client, tid, "no_matching_executor")["queue_reason_text"] == message
    assert lease(client, wid) is None
    named = submit(client, adapter="codex", pin_worker=wid)
    if subscriptions_first:
        got = lease(client, wid)
        assert (got["id"], got["adapter"]) == (named, "claude_code")
    else:
        assert queued(client, named, "no_matching_executor")["queue_reason_text"] == message
        assert lease(client, wid) is None
        occupy(client, wid, adapter="claude_code")
    capacity(client, wid, 1)
    heartbeat(client, wid, admission_paused=True)
    capacity(client, wid, 0)
    assert queued(client, tid, "no_matching_executor")["executor_fault"] == "adapter_startup_timeout"
    heartbeat(client, wid, usage={"codex": {"health": "ok"}})
    queued(client, tid, "local_memory", f"{3:d}# 本机已启用内存保护，暂停接收任务")
    assert lease(client, wid) is None
    heartbeat(client, wid, admission_paused=False)
    capacity(client, wid, 1)
    assert lease(client, wid)["id"] == tid


def test_startup_fault_and_full_peer_do_not_hide_each_other(client):
    three, four = register(client, slot_cap=2), register(client, 4, slot_cap=1)
    occupy(client, four)
    heartbeat(client, three, usage={"codex": {"health": "timeout", "timeout_streak": 2}})
    capacity(client, three, 0)
    tid = submit(client, adapter="codex")
    queued(client, tid, "multiple_blockers", f"{3:d}# Codex 启动无响应，暂停接收任务", f"{4:d}# 本机上限 1 个任务，已满")
    user = {"via": "client", "project": "default", "client_id": "scoped"}
    text = s.queue_view.views(s, [s.get_task(tid)], user)[tid]["queue_reason_text"]
    assert "启动无响应" in text and "本机并发已满" in text and "#" not in text and "host3" not in text
    five = register(client, 5)
    s.polling[three] = 1
    queued(client, tid, "awaiting_lease", "5#机 等待可用工位接收任务")
    assert lease(client, five)["id"] == tid


def test_pressure_and_other_blockers_keep_per_machine_notes(client):
    three, four = register(client), register(client, 4)
    heartbeat(client, three, machine={"mem_avail_mb": 6000, "mem_total_mb": 7686, "mem": {"high": True}})
    heartbeat(client, four, machine={"mem_avail_mb": 100, "mem_total_mb": 7686})
    tid = submit(client, adapter="codex", task_type="coding")
    pressure = f"{3:d}#机 内存压力高，暂停接收任务"
    item = s.policy_pair("host3", "codex") | {"enabled": True}
    assert s.policy_reason(s.get_task(tid), item, [s.require_worker(three)]) == "内存压力高，暂停接收任务"
    queued(client, tid, "memory_short", pressure, f"{4:d}#机 内存不足：可用 100 MB")
    heartbeat(client, four, admission_paused=True)
    queued(client, tid, "multiple_blockers", pressure, f"{4:d}# 本机已启用内存保护，暂停接收任务")
    heartbeat(client, four, admission_paused=False, usage={"codex": {"health": "timeout", "timeout_streak": 2}})
    queued(client, tid, "multiple_blockers", pressure, f"{4:d}# Codex 启动无响应，暂停接收任务")
    user = {"via": "client", "project": "default", "client_id": "scoped"}
    text = s.queue_view.views(s, [s.get_task(tid)], user)[tid]["queue_reason_text"]
    assert "内存压力高" in text and "启动无响应" in text and "#" not in text and "host" not in text
    s.op_set_slots("host4", "codex", 0)
    queued(client, tid, "multiple_blockers", pressure, f"{4:d}#机 Codex 已暂停接收任务")


@pytest.mark.parametrize("kind", ["coding", "other"])
def test_auto_session_skips_pressure_even_with_free_bytes(client, kind):
    three, four = register(client), register(client, 4, slot_cap=1)
    heartbeat(client, three, machine={"mem_avail_mb": 6000, "mem_total_mb": 7686, "mem": {"high": True}})
    capacity(client, three, 0)
    staff = s.TaskIn(role="核对工位", prompt="核对结果", task_type=kind, resource_class="light")
    s.connector_session({"role": "admin"}, "default", "auto", adapter="codex", staff=staff)
    assert s.psession_get("default", "auto")["worker_id"] == four


def test_memory_floor_also_protects_light_tasks(client):
    wid = register(client)
    s.note_machine("host3", {"mem_avail_mb": 256 + 700, "mem_total_mb": 8192})
    tid = submit(client, task_type="coding", pin_worker=wid)
    queued(client, tid, "memory_short", f"{3:d}#机 内存不足")
    light = submit(client, task_type="other", resource_class="light")
    assert lease(client, wid) is None
    s.note_machine("host3", {"mem_avail_mb": 1024, "mem_total_mb": 8192})
    assert {lease(client, wid)["id"], lease(client, wid)["id"]} == {light, tid}


def test_pending_append_requires_worker_protocol(client):
    wid = register(client)
    tid = submit(client, pin_worker=wid)
    s.db.run("""INSERT INTO task_additions(id,task_id,seq,prompt,state,created_at)
                VALUES('a',?,1,'补充','pending',?)""", tid, s.now())
    queued(client, tid, "append_unsupported", f"{3:d}#机", "追加内容")
    assert lease(client, wid) is None


def test_diagnostic_write_between_scan_and_lease_does_not_cost_a_poll(client, monkeypatch):
    wid = register(client)
    tid = submit(client, task_type="coding")
    trace = s.policy_trace

    def concurrent_trace(t, workers, selected=None):
        s.db.run("UPDATE tasks SET policy_attempts='[]' WHERE id=?", tid)
        return trace(t, workers, selected)

    monkeypatch.setattr(s, "policy_trace", concurrent_trace)
    assert lease(client, wid)["id"] == tid


def test_real_constraint_change_still_invalidates_old_candidate(client, monkeypatch):
    wid = register(client)
    tid = submit(client, task_type="coding")
    trace = s.policy_trace

    def concurrent_pin(t, workers, selected=None):
        s.db.run("UPDATE tasks SET pin_worker='elsewhere',policy_attempts='[]' WHERE id=?", tid)
        return trace(t, workers, selected)

    monkeypatch.setattr(s, "policy_trace", concurrent_pin)
    assert lease(client, wid) is None and s.get_task(tid)["status"] == "queued"


def test_mixed_subscription_and_paid_pollers_do_not_yield_to_each_other(client):
    sub, paid = register(client), register(client, 4)
    s.apply_usage_report("host4", {"codex": {"account_type": "relay"}})
    assert s.paid_account("host4", "codex")
    occupy(client, sub)
    tid = submit(client, adapter="codex", source="admin")
    assert s.get_task(tid)["policy_overridden"]
    s.polling.update({sub: 1, paid: 1})
    assert lease(client, paid) is None
    assert lease(client, sub)["id"] == tid


def test_poller_checking_files_is_not_an_idle_offer(client):
    busy = register(client, 4, adapters=("claude_code",))
    ready = register(client)
    tid = submit(client, task_type="coding")
    s.polling[busy] = 1
    s.checking_inputs[busy] = 1
    assert lease(client, ready)["id"] == tid


def test_notify_between_scan_and_wait_is_not_lost():
    async def check():
        wake = LeaseWakeup()
        before = wake.snapshot()
        wake.notify()
        await asyncio.wait_for(wake.wait(before, 60), 0.5)
        tasks = [asyncio.create_task(wake.wait(wake.snapshot(), 60)) for _ in range(2)]
        await asyncio.sleep(0)
        wake.notify()
        await asyncio.wait_for(asyncio.gather(*tasks), 0.5)
        assert not wake._waiters
    asyncio.run(check())


@pytest.mark.parametrize("change", ["queued", "slots", "returned", "finished", "recovered"])
def test_open_lease_wakes_on_change(client, monkeypatch, change):
    wid = register(client)
    tid = None
    if change == "slots":
        s.op_set_slots("host3", "codex", 0)
        tid = submit(client)
    elif change == "returned":
        tid = occupy(client, wid)
    elif change == "finished":
        s.op_set_slots("host3", "codex", 1)
        active = occupy(client, wid)
        tid = submit(client)
    elif change == "recovered":
        heartbeat(client, wid, admission_paused=True)
        tid = submit(client)
    sleeping = Event()
    wait = s.db.lease_wakeup.wait

    async def observe(generation, timeout):
        sleeping.set()
        await wait(generation, 30)  # prove a notification arrived without the one-second fallback

    monkeypatch.setattr(s.db.lease_wakeup, "wait", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        poll = pool.submit(lease, client, wid, 5)
        assert sleeping.wait(3)
        if change == "queued":
            tid = submit(client)
        elif change == "slots":
            s.op_set_slots("host3", "codex", 1)
        elif change == "recovered":
            heartbeat(client, wid, admission_paused=False)
        elif change == "finished":
            r = client.post(f"/w/tasks/{active}/complete", headers=WORKER,
                            json={"worker_id": wid, "status": "succeeded"})
            assert r.is_success, r.text
        else:
            s.unlease(tid, wid)
        assert poll.result(timeout=3)["id"] == tid
    assert s.polling.get(wid, 0) == 0 and not s.db.lease_wakeup._waiters


def test_server_slots_after_upgrade_ignore_cap_and_count_existing_work(client):
    wid = register(client, slot_cap=2)
    s.op_set_slots("host3", "codex", 10)
    occupy(client, wid)
    occupy(client, wid)
    capacity(client, wid, 0)  # legacy agent
    heartbeat(client, wid, slot_cap=None, slot_cap_hint=2, admission_paused=False,
              lease_state=dict(limit=2, running=2, phase="at_limit", waiting=False))
    w, m = capacity(client, wid, 8)
    assert w["slot_cap"] is None and w["slot_cap_hint"] == 2
    assert m["slot_cap_hints"] == [2] and not m["admission_label"]
    for _ in range(8):
        occupy(client, wid)
    capacity(client, wid, 0)
    pending = submit(client)
    assert lease(client, wid) is None
    heartbeat(client, wid, slot_cap=None, slot_cap_hint="untrusted")
    assert capacity(client, wid, 0)[1]["slot_cap_hints"] == []
    s.op_set_slots("host3", "codex", 11)
    heartbeat(client, wid, admission_paused=True)
    assert lease(client, wid) is None
    heartbeat(client, wid, admission_paused=False)
    assert lease(client, wid)["id"] == pending
