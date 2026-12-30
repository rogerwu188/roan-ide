f"""MEM-ROOM (2026-12-22 Coordinator工单: {4:d}# ran 3 Claude coding orders + 1 more with 347 MiB available, swap used up,
went out of memory and dropped off; meanwhile {3:d}# was online with Codex 5/5 free and took nothing).

- the heartbeat's memory report (MemAvailable / macOS equivalent + total) shows as 「可用内存」 in /v1/workers and
  MCP list_workers (mem_avail_mb, mem_total_mb, mem_label)
- ON BY DEFAULT (维护者 2026-12-22 morning: 「内存不够时先不接新单」, replacing the 2026-12-16 / 2026-12-17 rule):
  coding, checkout and heavy orders count at AGENT_RUNTIME_MEM_PER_ORDER_MB (unset / invalid = 1536 = 1.5 GiB); when available
  memory cannot hold one more the machine takes no new order this round, capacity_summary shows
  the available and required memory, and running orders are never stopped, handed back or moved.
  The fixture leaves the variable unset, so these tests run on the default.
- an order pinned to a memory-short machine keeps waiting for it (never moved) and its queue reason says
  the same memory explanation as the card; an unpinned order goes to another machine with memory
- an explicit AGENT_RUNTIME_MEM_PER_ORDER_MB=0 turns it off: memory is only reported and shown (test_explicit_off_*)
- disk warnings only warn, also with the rule on
- {3:d}#'s cause: coding orders rank Claude (any machine) before Codex. With Claude 额度用尽 on {3:d}#, {3:d}# only offers Codex
  and yields every order to a polling machine with a free Claude slot ({4:d}#), which slot counting alone said was free
  although it had no memory. A memory-short machine is now not a candidate, so {3:d}# takes the order on Codex.
- isolated in-process FastAPI TestClient, throwaway SQLite, synthetic data only
"""
import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from page_source import chinese

ADMIN_TOKEN = "admin-mem-room"
WORKER_TOKEN = "worker-mem-room"
ADMIN = {"Authorization": "Bearer " + ADMIN_TOKEN}


@pytest.fixture(scope="module")
def server_client(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("memroom")
    mp = pytest.MonkeyPatch()
    mp.setenv("AGENT_RUNTIME_API_KEY", ADMIN_TOKEN)
    mp.setenv("AGENT_RUNTIME_WORKER_TOKEN", WORKER_TOKEN)
    mp.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    mp.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp / "none"))
    mp.setenv("AGENT_RUNTIME_DB", str(tmp / "boot.db"))
    from server import app as s
    with TestClient(s.app, headers=ADMIN) as c:
        yield s, c
    mp.undo()


@pytest.fixture
def rt(tmp_path, monkeypatch, server_client):
    s, c = server_client
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", ADMIN_TOKEN)
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", WORKER_TOKEN)
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.delenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", raising=False)   # MEM-ROOM's default (on, 1536)
    monkeypatch.delenv("AGENT_RUNTIME_MEM_PER_LIGHT_ORDER_MB", raising=False)
    monkeypatch.setattr(s, "polling", {})
    old = s.db
    s.db = s.DB(str(tmp_path / "db"))
    yield s, c
    s.db.conn.close()
    s.db = old


def register(c, host, adapters=("claude_code", "codex")):
    r = c.post("/w/register", headers={"Authorization": "Bearer " + WORKER_TOKEN},
               json={"name": "w", "host": host, "adapters": list(adapters), "max_concurrency": 10,
                     "features": ["slots", "prep"]})
    assert r.status_code == 200, r.text
    return r.json()["worker_id"]


def beat(c, wid, avail, total=16384, system="linux", *, used=None):
    """A real heartbeat carrying the machine's memory report (machines of 8 GiB or less also keep a margin of 256 MB
    and count a coding order at 768 MB, see test_mem_admission_1223.py)."""
    machine = {"os": system, "mem_avail_mb": avail, "mem_total_mb": total}
    if used is not None:
        machine["mem"] = {"high": False, "tasks": used}
    r = c.post("/w/heartbeat", headers={"Authorization": "Bearer " + WORKER_TOKEN},
               json={"worker_id": wid, "machine": machine})
    assert r.status_code == 200, r.text


def submit(c, **kw):
    r = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "修 bug", **kw})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def lease(c, wid):
    r = c.post("/w/lease?wait=0", headers={"Authorization": "Bearer " + WORKER_TOKEN}, json={"worker_id": wid})
    assert r.status_code == 200, r.text
    return r.json()["task"]


def view(c, wid):
    r = c.get("/v1/workers", headers=ADMIN)
    assert r.status_code == 200, r.text
    return next(w for w in r.json()["workers"] if w["id"] == wid)


def mcp_view(c, wid):
    r = c.post("/mcp", headers={"Authorization": "Bearer " + ADMIN_TOKEN, "Host": "127.0.0.1:8787",
                                 "Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
               json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "list_workers", "arguments": {}}})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert not res.get("isError"), res
    data = res.get("structuredContent") or json.loads(res["content"][0]["text"])
    return next(w for w in data["workers"] if w["id"] == wid)


def quota_out(s, host, adapter="claude_code"):
    s.apply_usage_report(host, {adapter: {"health": "quota", "health_reason": "额度用尽"}})
    assert s.blocked_adapters(host) == {adapter}


def test_default_is_1536_and_explicit_zero_turns_it_off(rt, monkeypatch):
    s, c = rt
    assert s.MEM_PER_ORDER_DEFAULT_MB == 1536 and s.mem_per_order_mb() == 1536
    for bad in ("", "  ", "abc", "1.5", "-5"):
        monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", bad)
        assert s.mem_per_order_mb() == 1536, bad
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "2048")
    assert s.mem_per_order_mb() == 2048
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "0")
    assert s.mem_per_order_mb() == 0


def test_explicit_off_10_mb_available_still_takes_orders(rt, monkeypatch):
    """AGENT_RUNTIME_MEM_PER_ORDER_MB=0: a machine reporting only 10 MB available memory takes orders exactly as
    before MEM-ROOM; memory is still reported and shown, but never holds anything back and no 「内存不足」 text."""
    s, c = rt
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "0")
    wid = register(c, "tiny")
    beat(c, wid, 10, 8192)
    tids = [submit(c) for _ in range(3)]
    assert [lease(c, wid)["id"] for _ in tids] == tids
    assert s.mem_ok(s.db.one("SELECT * FROM workers WHERE id=?", wid)) is True
    assert s.host_mem_room("tiny") is None
    for w in (view(c, wid), mcp_view(c, wid)):
        assert (w["mem_avail_mb"], w["mem_total_mb"]) == (10, 8192)
        assert w["mem_label"] == "可用内存 10 MiB / 共 8.0 GiB"
        assert w["mem_short"] is False and w["mem_per_order_mb"] == 0 and w["mem_room_orders"] is None
        assert "内存不足" not in w["capacity_summary"]
        for e in w["executor_capacity"]:
            assert e["available"] == e["free"] and e["reason"] is None and "内存不足" not in e["status_label"]
    assert view(c, wid)["slot_available"] == 10 - len(tids)


def test_default_10_mb_available_holds_then_resumes(rt):
    """Default settings: 10 MB available holds new orders; the next report with room lets them go out by itself."""
    s, c = rt
    wid = register(c, "tiny")
    beat(c, wid, 10, 8192)
    tids = [submit(c) for _ in range(2)]
    assert lease(c, wid) is None
    for w in (view(c, wid), mcp_view(c, wid)):
        assert w["mem_avail_mb"] == 10 and w["mem_short"] is True and w["mem_per_order_mb"] == 768
        assert "内存不足：可用 10 MB，新任务需 1 GB" in w["capacity_summary"]
    assert all(s.get_task(t)["status"] == "queued" for t in tids)
    beat(c, wid, 7000, 8192)        # memory freed: the next heartbeat decides again
    assert [lease(c, wid)["id"] for _ in tids] == tids
    assert view(c, wid)["mem_short"] is False


def test_pinned_order_waits_for_its_machine_with_memory_reason(rt):
    """An order pinned to a memory-short machine keeps waiting for it, even with another machine free, and its
    queue reason says the machine is short of memory instead of 「等待执行器接收任务」."""
    s, c = rt
    four, three = register(c, "four"), register(c, "three")
    beat(c, four, 347)
    beat(c, three, 12000, 16384)
    s.polling[three] = 1
    tid = submit(c, pin_worker=four)
    assert lease(c, three) is None and lease(c, four) is None
    row = s.get_task(tid)
    assert (row["status"], row["pin_worker"], row["worker_id"]) == ("queued", four, None)
    detail = c.get(f"/v1/tasks/{tid}", headers=ADMIN).json()
    listed = next(t for t in c.get("/v1/tasks?limit=20", headers=ADMIN).json()["tasks"] if t["id"] == tid)
    for t in (detail, listed):
        assert t["queue_reason"] == "memory_short", t["queue_reason"]
        assert t["queue_reason_text"] == "four " + view(c, four)["mem_status_label"]
        assert "等待执行器接收任务" not in t["queue_reason_text"]
    online = s.online_executors()
    reason = s.waiting_reason(s.db.one("SELECT * FROM tasks WHERE id=?", tid), online)
    assert reason["reason"] == "low_memory" and reason["wait_reason_text"] == "机器内存不足，等待释放"
    # memory freed on its own machine: it goes there, nowhere else
    beat(c, four, 8000)
    assert c.get(f"/v1/tasks/{tid}", headers=ADMIN).json()["queue_reason"] == "awaiting_lease"
    got = lease(c, four)
    assert got["id"] == tid and s.get_task(tid)["worker_id"] == four


def test_unpinned_order_goes_to_another_machine_with_memory(rt):
    s, c = rt
    four, three = register(c, "four"), register(c, "three")
    beat(c, four, 347)
    beat(c, three, 12000, 16384)
    s.polling[four] = 1
    tid = submit(c)
    assert lease(c, four) is None
    assert c.get(f"/v1/tasks/{tid}", headers=ADMIN).json()["queue_reason"] == "awaiting_lease"
    got = lease(c, three)
    assert got["id"] == tid and s.get_task(tid)["worker_id"] == three


def test_disk_warning_still_only_warns_with_mem_room_on(rt):
    s, c = rt
    wid = register(c, "disky")
    r = c.post("/w/heartbeat", headers={"Authorization": "Bearer " + WORKER_TOKEN},
               json={"worker_id": wid, "machine": {"os": "linux", "mem_avail_mb": 8000, "mem_total_mb": 8192,
                                                   "disk_free_mb": 1}})
    assert r.status_code == 200, r.text
    assert s.low_disk("disky")
    tid = submit(c)
    assert lease(c, wid)["id"] == tid


def test_heartbeat_memory_shows_as_available_memory(rt):
    s, c = rt
    wid = register(c, "m1")
    w = view(c, wid)
    assert w["mem_avail_mb"] is None and w["mem_label"] is None and w["mem_short"] is False
    beat(c, wid, 6000, 16384)
    for w in (view(c, wid), mcp_view(c, wid)):
        assert (w["mem_avail_mb"], w["mem_total_mb"]) == (6000, 16384)
        assert w["mem_label"] == "可用内存 5.9 GiB / 共 16.0 GiB"
        assert w["mem_per_order_mb"] == 1536 and w["mem_room_orders"] == 3 and w["mem_short"] is False
        assert "内存不足" not in w["capacity_summary"]
    # existing fields keep their shape
    assert w["machine"]["mem_avail_mb"] == 6000 and w["slot_available"] == 10


def test_short_memory_takes_no_new_order_and_says_so(rt):
    s, c = rt
    wid = register(c, "four")
    beat(c, wid, 347)
    tid = submit(c)
    assert lease(c, wid) is None
    w = view(c, wid)
    assert w["mem_short"] is True and w["mem_room_orders"] == 0 and w["slot_available"] == 0
    label = "内存不足：可用 347 MB，新任务需 1 GB"
    assert all(e["available"] == 0 and e["reason"] == "low_memory" and e["status_label"] == label
               for e in w["executor_capacity"])
    assert w["mem_status_label"] == label and label in w["capacity_summary"]
    assert mcp_view(c, wid)["capacity_summary"] == w["capacity_summary"]
    assert s.get_task(tid)["status"] == "queued"
    # the next heartbeat with room decides again
    beat(c, wid, 6000)
    assert lease(c, wid)["id"] == tid
    assert "内存不足" not in view(c, wid)["capacity_summary"]


def test_memory_reserved_until_enough_holds_expire(rt, monkeypatch):
    f"""{2:d}# has 2600 MB free. Only five of the six jobs still hold memory, the first releases too little."""
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "768")  # explicit reservation policy
    s, c = rt
    wid = register(c, "two")
    s.set_machine("two", {"num": 2})
    beat(c, wid, 7800, 7800)
    jobs = [submit(c, pin_worker=wid, task_type="coding") for _ in range(6)]
    assert [lease(c, wid)["id"] for _ in jobs] == jobs
    ages = [300, 430, 180, 550, 240, 60]
    for tid, age in zip(jobs, ages):
        s.db.run("UPDATE tasks SET status='running', leased_at=? WHERE id=?", s.now(-age), tid)
    beat(c, wid, 2600, 7800, used=dict(zip(jobs, [224, 324, 224, 668, 278, 1200])))
    queued = submit(c, pin_worker=wid)
    expiry = datetime.fromisoformat(s.get_task(jobs[1])["leased_at"]) + timedelta(seconds=600)
    at = expiry.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    label = f"已为新启动的 5 个任务预留内存，最晚 {expiry:%H:%M} 恢复接收任务"
    for w in (view(c, wid), mcp_view(c, wid)):
        assert (w["mem_avail_mb"], w["mem_margin_mb"], w["mem_young_mb"], w["mem_room_mb"]) == (2600, 256, 2122, 222)
        assert w["mem_young"] == 5 and w["mem_resume_at"] == at
        assert w["mem_status_label"] == label and w["capacity_summary"].count(label) == 1
        assert "内存不足" not in w["capacity_summary"] and w["slot_available"] == 0
        assert f"by {expiry:%H:%M}" in w["mem_status_label_en"] in w["capacity_summary_en"]
    card = c.get("/v1/slots").json()["machines"][0]
    assert card["mem_resume_at"] == at and card["mem_status_label"] == label
    assert all(g["stop_label"] == label for g in card["groups"] if g["free"])
    detail = c.get(f"/v1/tasks/{queued}").json()
    listed = next(t for t in c.get("/v1/tasks").json()["tasks"] if t["id"] == queued)
    for t in (detail, listed):
        assert (t["queue_reason"], t["queue_reason_text"]) == ("memory_short", f"{2:d}#机 " + label)
        assert t["queue_mem_resume_at"] == [at] and w["mem_status_label_en"] in t["queue_reason_text_en"]
    restricted = s.queue_view.views(s, [s.get_task(queued)], {"client_id": "client", "project": "default"})[queued]
    assert "预留内存" in restricted["queue_reason_text"]
    assert all(k not in restricted["queue_reason_text"] for k in (f"{2:d}#", "5 个任务", "MB", "GB"))
    # No new memory sample or completed task is needed for the warning to clear.
    s.db.run("UPDATE tasks SET leased_at=? WHERE worker_id=?", s.now(-600), wid)
    w = view(c, wid)
    assert w["mem_status_label"] is None and not w.get("mem_resume_at") and w["mem_young_mb"] == 0
    assert "预留内存" not in w["capacity_summary"] and w["slot_available"] > 0
    assert "预留内存" not in str(c.get("/v1/slots").json()["machines"])
    row = c.get(f"/v1/tasks/{queued}").json()
    assert row["queue_reason"] == "awaiting_lease" and "预留内存" not in row["queue_reason_text"]


def test_measured_shortage_even_with_active_hold(rt):
    s, c = rt
    wid = register(c, "two")
    beat(c, wid, 4271, 7800)
    job = submit(c, pin_worker=wid)
    assert lease(c, wid)["id"] == job
    beat(c, wid, 443, 7800)
    queued = submit(c, pin_worker=wid)
    label = "内存不足：可用 443 MB，新任务需 1 GB"
    w = mcp_view(c, wid)
    assert w["mem_young_mb"] > 0 and w["mem_room_mb"] == 0 and not w.get("mem_resume_at")
    assert w["mem_status_label"] == label and label in w["capacity_summary"]
    assert "443 MB available" in w["mem_status_label_en"]
    row = c.get(f"/v1/tasks/{queued}").json()
    assert row["queue_reason"] == "memory_short" and row["queue_reason_text"] == "two " + label
    assert w["mem_status_label_en"] in row["queue_reason_text_en"]
    assert c.get("/v1/slots").json()["machines"][0]["mem_status_label"] == label


def test_margin_stays_reserved_and_missing_expiry_uses_fallback(rt, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "768")  # explicit reservation policy
    s, c = rt
    wid = register(c, "small")
    beat(c, wid, 2048, 7800)
    tid = submit(c)
    assert lease(c, wid)["id"] == tid
    beat(c, wid, 256 + 511, 7800)
    w = view(c, wid)
    assert "内存不足：可用 767 MB，新任务需 1 GB" in w["mem_status_label"]
    assert "恢复接收任务" not in w["mem_status_label"]
    # Exactly one light task will fit once the hold expires, even though the room is clamped to zero.
    beat(c, wid, 1024, 7800)
    assert view(c, wid)["mem_resume_at"]
    monkeypatch.setattr(s, "mem_resume_at", lambda *_: None)
    w = view(c, wid)
    assert w["mem_status_label"] == "已为新启动的 1 个任务预留内存，数分钟内恢复接收任务"
    assert "within a few minutes" in w["mem_status_label_en"]
    assert w["mem_status_label"] in c.get("/v1/tasks/" + submit(c)).json()["queue_reason_text"]


def test_mem_expiry_includes_deficit_below_zero(rt, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "768")  # explicit reservation policy
    s, c = rt
    wid = register(c, "small")
    beat(c, wid, 4000, 7800)
    first, second = submit(c), submit(c)
    assert [lease(c, wid)["id"] for _ in range(2)] == [first, second]
    # An unmeasured job expires after 90 s. That only brings the raw budget back to zero.
    beat(c, wid, 256 + 768, 7800, used={first: 0, second: None})
    w = view(c, wid)
    assert w["mem_young_mb"] == 1536 and w["mem_room_mb"] == 0
    assert datetime.fromisoformat(w["mem_resume_at"]) == (
        datetime.fromisoformat(s.get_task(first)["leased_at"]) + timedelta(seconds=600))


def test_pressure_with_free_memory_agrees_across_queue_card_and_list_workers(rt):
    s, c = rt
    wid = register(c, "four")
    s.set_machine("four", {"num": 4})
    high = {"mem_avail_mb": 6000, "mem_total_mb": 7686, "mem": {"high": True, "tasks": {}}}
    r = c.post("/w/heartbeat", headers={"Authorization": "Bearer " + WORKER_TOKEN},
               json={"worker_id": wid, "slot_cap": 2, "machine": high})
    assert r.is_success, r.text
    tid = light(c, pin_worker=wid)
    label = "内存压力高，暂停接收任务"
    row = c.get(f"/v1/tasks/{tid}", headers=ADMIN).json()
    assert (row["queue_reason"], row["queue_reason_text"]) == ("memory_pressure", f"{4:d}#机 " + label)
    assert row["queue_detail"] == "capacity_exhausted"
    slots = c.get("/v1/slots", headers=ADMIN).json()
    assert slots["queue_reasons"][0]["queue_reason"] == "memory_pressure"
    card = slots["machines"][0]
    assert slots["slot_available"] == card["slot_available"] == 0
    assert all(g["available"] == 0 and g["stop_label"] == label for g in card["groups"] if g["installed"])
    for worker in (view(c, wid), mcp_view(c, wid)):
        assert worker["mem_pressure_high"] and worker["mem_room_mb"] > 0
        assert worker["slot_available"] == 0 and worker["mem_status_label"] == label
        assert all(e["available"] == 0 and e["status_label"] == label for e in worker["executor_capacity"])
    assert lease(c, wid) is None
    beat(c, wid, 6000, 7686)
    assert mcp_view(c, wid)["slot_available"] == 2
    assert lease(c, wid)["id"] == tid


def test_running_orders_are_never_touched(rt):
    s, c = rt
    wid = register(c, "four")
    beat(c, wid, 8000)
    running = [submit(c, pin_worker=wid, adapter="claude_code") for _ in range(3)]
    assert [lease(c, wid)["id"] for _ in running] == running
    beat(c, wid, 347)
    waiting = submit(c, pin_worker=wid, adapter="claude_code")
    assert lease(c, wid) is None
    for tid in running:
        r = c.post(f"/w/tasks/{tid}/renew", headers={"Authorization": "Bearer " + WORKER_TOKEN},
                   json={"worker_id": wid})
        assert r.status_code == 200 and r.json()["ok"], r.text
        assert s.get_task(tid)["status"] in ("leased", "running") and s.get_task(tid)["worker_id"] == wid
    assert s.get_task(waiting)["status"] == "queued" and s.get_task(waiting)["pin_worker"] == wid


def test_3_codex_takes_when_claude_quota_out_and_4_short_of_memory(rt):
    f"""The incident: {3:d}# Claude 额度用尽 + Codex 5/5 free, {4:d}# polling with free Claude slots but no memory."""
    s, c = rt
    three, four = register(c, "three"), register(c, "four")
    quota_out(s, "three")
    beat(c, three, 12000, 16384)
    beat(c, four, 8000)
    s.polling[four] = 1   # 示例工位's long poll is open
    # with memory for it, 示例工位's free Claude slot ranks first: 示例工位 leaves the order to it (policy unchanged)
    first = submit(c)
    assert lease(c, three) is None
    assert lease(c, four)["adapter"] == "claude_code"
    # 示例工位 out of memory (347 MiB, swap used up): it is no longer a candidate, 示例工位 takes the orders on Codex
    beat(c, four, 347)
    tids = [submit(c) for _ in range(3)]
    got = [lease(c, three) for _ in tids]
    assert [(t["id"], t["adapter"]) for t in got] == [(t, "codex") for t in tids]
    assert lease(c, four) is None
    assert s.get_task(first)["worker_id"] == four   # the order already on 示例工位 stays there
    w = view(c, three)
    assert w["executor_capacity"][1]["running"] == 3 and "内存不足" not in w["capacity_summary"]


def test_only_young_orders_reserve_memory(rt, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "1536")  # explicit reservation policy
    s, c = rt
    wid = register(c, "m2")
    beat(c, wid, 2000, 16384)      # room for one 1.5 GiB order
    a, b = submit(c), submit(c)
    assert lease(c, wid)["id"] == a
    assert lease(c, wid) is None   # a is young: its memory is not in the report yet
    assert s.host_mem_room("m2")["mem_young"] == 1
    beat(c, wid, 4000, 16384)
    assert lease(c, wid)["id"] == b
    # The two settled orders are already reflected in the heartbeat, even on a 3 GiB machine.
    s.db.run("UPDATE tasks SET leased_at=? WHERE id IN (?,?)", s.now(-600), a, b)
    beat(c, wid, 3000, 3072)
    tid = submit(c)
    assert view(c, wid)["mem_room_mb"] == 3000 - 256   # a small machine keeps its margin
    assert lease(c, wid)["id"] == tid


def test_five_settled_orders_leave_room_for_two_new_orders(rt, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "768")  # explicit reservation policy
    s, c = rt
    wid = register(c, "m2")
    beat(c, wid, 7800, 7800)
    old = [submit(c, adapter="claude_code") for _ in range(5)]
    assert [lease(c, wid)["id"] for _ in old] == old
    s.db.run("UPDATE tasks SET status='running', leased_at=? WHERE worker_id=?", s.now(-120), wid)
    beat(c, wid, 2000, 7800)
    new = [submit(c, adapter="codex") for _ in range(3)]
    for w in (view(c, wid), mcp_view(c, wid)):
        assert (w["mem_running_mb"], w["mem_young_mb"], w["mem_room_mb"], w["mem_room_orders"]) == (3840, 0, 2000 - 256, 2)
        caps = {e["adapter"]: e for e in w["executor_capacity"]}
        assert caps["claude_code"]["status_label"] == "已满"
        assert caps["codex"]["available"] == 3 and "内存不足" not in w["capacity_summary"]
    assert c.get(f"/v1/tasks/{new[0]}", headers=ADMIN).json()["queue_reason"] == "awaiting_lease"
    assert [lease(c, wid)["id"] for _ in range(2)] == new[:2]
    assert lease(c, wid) is None
    w = view(c, wid)
    assert (w["mem_young_mb"], w["mem_room_mb"], w["mem_room_orders"]) == (1536, 208, 0)
    assert c.get(f"/v1/tasks/{new[2]}", headers=ADMIN).json()["queue_reason"] == "memory_short"
    s.db.run("UPDATE tasks SET leased_at=? WHERE id IN (?,?)", s.now(-90), *new[:2])
    beat(c, wid, 1500, 7800)
    w = view(c, wid)
    assert (w["mem_young_mb"], w["mem_room_mb"], w["mem_room_orders"]) == (0, 1244, 1)
    assert lease(c, wid)["id"] == new[2]
    # The same heartbeat now leaves 208 MiB. Only the executor with free slots is memory-blocked.
    slots = c.get("/v1/slots", headers=ADMIN).json()
    groups = {g["adapter"]: g for g in slots["machines"][0]["groups"]}
    assert groups["claude_code"]["status_label"] == "已满" and groups["claude_code"]["stop_label"] is None
    assert groups["codex"]["stop_label"] == view(c, wid)["mem_status_label"]
    assert "已为新启动的 1 个任务预留内存" in groups["codex"]["status_label"]
    assert view(c, wid)["mem_resume_at"] == (
        datetime.fromisoformat(s.get_task(new[2])["leased_at"]) + timedelta(seconds=90)
    ).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    assert all(s.get_task(t)["status"] == "running" for t in old)


def test_estimate_is_configurable_and_zero_turns_it_off(rt, monkeypatch):
    s, c = rt
    wid = register(c, "m3")
    beat(c, wid, 1000)
    tid = submit(c)
    assert lease(c, wid) is None
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "512")
    assert view(c, wid)["mem_per_order_mb"] == 512
    assert lease(c, wid) is None
    beat(c, wid, 1024)
    assert lease(c, wid)["id"] == tid
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "0")
    beat(c, wid, 10)
    t2 = submit(c)
    assert lease(c, wid)["id"] == t2 and view(c, wid)["mem_short"] is False


def test_missing_or_stale_report_holds_nothing(rt):
    s, c = rt
    wid = register(c, "m4")
    t1 = submit(c)
    assert lease(c, wid)["id"] == t1   # an older worker that reports no memory: slots only, as before
    beat(c, wid, 100)
    s.db.run("UPDATE machine_info SET reported_at=? WHERE host='m4'", s.now(-s.slotmod.MEM_REPORT_STALE_S - 5))
    t2 = submit(c)
    assert lease(c, wid)["id"] == t2


def test_admin_card_shows_available_memory():
    from pathlib import Path
    page = chinese((Path(__file__).resolve().parents[1] / "server" / "static" / "admin.html").read_text(encoding="utf-8"))
    js = page[page.index("function resKids("):]
    js = js[:js.index("return out;")]
    assert '`可用内存 ${' in js and "w.mem_status_label" in js
    assert "resKids(w.machine, w.slot_total, w.slot_running, w)" in page
    assert "w.mem_per_light_order_mb" in js and "w.mem_room_light_orders" in js
    assert "low_memory: memoryLabel(w)" in page and "内存不足，暂不领新单" not in page


def light(c, **kwargs):
    return submit(c, **{"task_type": "other", "prompt": "只读巡检", "resource_class": "light", **kwargs})


def test_light_only_then_neither_fits(rt):
    s, c = rt
    wid = register(c, "low")
    beat(c, wid, 256 + 700, 7800)
    code = submit(c)
    easy = light(c)
    assert view(c, wid)["mem_short"]
    assert lease(c, wid) is None
    assert s.get_task(easy)["status"] == "queued"
    beat(c, wid, 400, 7800)
    another = light(c)
    assert lease(c, wid) is None
    assert view(c, wid)["mem_short"]
    for tid in (code, easy, another):
        assert c.get(f"/v1/tasks/{tid}", headers=ADMIN).json()["queue_reason"] == "memory_short"


def test_codex_only_four_light_orders_and_urgent_fifth(rt, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "768")  # explicit reservation policy
    s, c = rt
    wid = register(c, "mac", ("codex",))
    # A synthetic Mac heartbeat. The old flat rate already closed admission after one order.
    beat(c, wid, 256 + 2560, 8192, system="macos")
    orders = [light(c, pin_worker=wid) for _ in range(4)]
    assert [lease(c, wid)["id"] for _ in orders] == orders
    code = submit(c, task_type="coding", resource_class="light", pin_worker=wid)
    urgent = light(c, pin_worker=wid)
    for w in (view(c, wid), mcp_view(c, wid)):
        assert (w["mem_running_mb"], w["mem_young_mb"], w["mem_room_mb"]) == (2048, 2048, 512)
        assert (w["mem_room_orders"], w["mem_room_light_orders"]) == (0, 1)
        assert not w["mem_short"] and w["mem_light_only"] and w["slot_available"] == 1
        assert w["mem_per_light_order_mb"] == 512 and w["capacity_summary"].count("可用内存较低，仅接收轻量任务") == 1
        assert w["executor_capacity"][0]["available"] == 1
        label = "可用内存较低，仅接收轻量任务（扣除预留后 512 MB，常规任务需 768 MB）"
        assert w["executor_capacity"][0]["status_label"] == label
    listed = {t["id"]: t for t in c.get("/v1/tasks", headers=ADMIN).json()["tasks"]}
    for tid, reason in ((code, "memory_short"), (urgent, "awaiting_lease")):
        detail = c.get(f"/v1/tasks/{tid}", headers=ADMIN).json()
        assert listed[tid]["queue_reason"] == detail["queue_reason"] == reason
        receipt = s.waiting_reason(s.get_task(tid), s.online_executors())
        assert receipt["reason"] == ("low_memory" if tid == code else reason)
    slots = c.get("/v1/slots", headers=ADMIN).json()
    group = next(g for g in slots["machines"][0]["groups"] if g["adapter"] == "codex")
    assert group["available"] == 1 and group["status_label"] == label
    assert {g["queue_reason"] for g in slots["queue_reasons"]} == {"memory_short", "awaiting_lease"}
    assert lease(c, wid)["id"] == urgent
    w = view(c, wid)
    assert w["mem_short"] and w["mem_status_label"] is None and "内存不足" not in w["capacity_summary"]
    assert w["executor_capacity"][0]["status_label"] == "已满" and w["executor_capacity"][0]["reason"] is None
    assert s.waiting_reason(s.get_task(code), s.online_executors())["reason"] == "target_busy"
    slots = c.get("/v1/slots", headers=ADMIN).json()
    group = next(g for g in slots["machines"][0]["groups"] if g["adapter"] == "codex")
    assert group["available"] == 0 and group["status_label"] == "已满" and group["stop_label"] is None
    assert s.get_task(code)["status"] == "queued"
    assert all(s.get_task(t)["worker_id"] == wid for t in orders)


@pytest.mark.parametrize("changes", [
    {"task_type": "coding"}, {"repo": "org/synthetic", "base_ref": "main"}, {"resource_class": "heavy"},
])
def test_standard_estimate_and_mixed_running_costs(rt, changes, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "1536")  # explicit reservation policy
    s, c = rt
    if "repo" in changes:
        s.project_repositories.add(s, s.DEFAULT_PROJECT, changes["repo"])  # leave other jobs checkout-free
    wid = register(c, "mixed")
    beat(c, wid, 1535)
    assert view(c, wid)["capacity_summary"].count("可用内存较低，仅接收轻量任务") == 1
    assert "可用 1535 MB，常规任务需 1536 MB" in view(c, wid)["mem_status_label"]
    standard = light(c, **changes)
    assert lease(c, wid) is None
    assert c.get(f"/v1/tasks/{standard}", headers=ADMIN).json()["queue_reason"] == "memory_short"
    easy = light(c)
    assert lease(c, wid)["id"] == easy
    beat(c, wid, 2048)
    assert lease(c, wid)["id"] == standard
    assert s.host_mem_room("mixed")["mem_young_mb"] == 2048
    s.db.run("UPDATE tasks SET leased_at=?, status='running' WHERE id=?", s.now(-300), standard)
    beat(c, wid, 2304)
    r = s.host_mem_room("mixed")
    assert (r["mem_running_mb"], r["mem_young_mb"], r["mem_room_mb"]) == (2048, 512, 1792)
    nxt = light(c)
    assert lease(c, wid)["id"] == nxt
    assert s.get_task(standard)["status"] == "running"


def test_light_configuration_disable_and_invalid_values(rt, monkeypatch):
    s, c = rt
    wid = register(c, "config")
    beat(c, wid, 511)
    tid = light(c)
    for value in ("", "bad", "-1", "0"):
        monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_LIGHT_ORDER_MB", value)
        assert view(c, wid)["mem_per_light_order_mb"] == 512
    assert lease(c, wid) is None
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_LIGHT_ORDER_MB", "384")
    assert lease(c, wid) is None
    beat(c, wid, 1024)
    assert lease(c, wid)["id"] == tid
    assert s.host_mem_room("config")["mem_young_mb"] == 384
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "0")
    beat(c, wid, 1)
    later = [light(c), submit(c)]
    assert [lease(c, wid)["id"] for _ in later] == later
    w = view(c, wid)
    assert w["mem_per_light_order_mb"] == 0 and w["mem_room_light_orders"] is None
    assert not w["mem_light_only"] and not w["mem_short"]


def test_preferred_poller_can_only_fit_light(rt, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "1536")  # explicit reservation policy
    s, c = rt
    claude = register(c, "small", ("claude_code",))
    codex = register(c, "large", ("codex",))
    beat(c, claude, 1024)
    beat(c, codex, 4096)
    s.polling[claude] = 1
    code = submit(c)
    assert lease(c, codex)["id"] == code
    assert s.get_task(code)["worker_id"] == codex
    assert view(c, claude)["slot_available"] == 2


def test_final_memory_check_bypasses_poll_cache(rt, monkeypatch):
    s, c = rt
    wid = register(c, "race")
    beat(c, wid, 512)
    tid = light(c)
    read = s.host_mem_room

    def lose_memory(host, fresh=False):
        if fresh:
            s.db.run("UPDATE machine_info SET mem_avail_mb=511 WHERE host=?", host)
        return read(host, fresh)

    monkeypatch.setattr(s, "host_mem_room", lose_memory)
    assert lease(c, wid) is None and s.get_task(tid)["status"] == "queued"
    assert view(c, wid)["mem_short"]


def test_estimates_shared_between_workers_and_candidate_class_is_host_specific(rt, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "1536")  # explicit reservation policy
    s, c = rt
    first = register(c, "shared", ("codex",))
    second = c.post("/w/register", headers={"Authorization": "Bearer " + WORKER_TOKEN},
                    json={"name": "second", "host": "shared", "adapters": ["claude_code"],
                          "max_concurrency": 5, "features": ["slots", "prep"]}).json()["worker_id"]
    beat(c, first, 1024)
    tid = light(c, pin_worker=first)
    assert lease(c, first)["id"] == tid
    assert view(c, second)["mem_room_mb"] == 512
    nxt = light(c, pin_worker=second)
    original = s.candidate_class

    def heavy_candidate(task, host, fresh=False):
        if task["id"] == nxt:
            return "heavy", "keyword"
        return original(task, host, fresh)

    with monkeypatch.context() as m:
        m.setattr(s, "candidate_class", heavy_candidate)
        assert lease(c, second) is None
        assert c.get(f"/v1/tasks/{nxt}", headers=ADMIN).json()["queue_reason"] == "memory_short"
    assert lease(c, second)["id"] == nxt
    assert s.host_mem_room("shared")["mem_short"]
