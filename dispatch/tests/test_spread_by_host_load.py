"""within the tier an order lands in, the machine running fewer orders gets it.

Synthetic workers and a temporary SQLite only; an injected clock, never a real 15 s sleep.

  python -m pytest tests/test_spread_by_host_load.py
"""
import pytest
from fastapi.testclient import TestClient

from server import host_spread

ADMIN = {"Authorization": "Bearer admin-sp"}
WORKER = {"Authorization": "Bearer worker-sp"}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin-sp")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker-sp")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.delenv(host_spread.WAIT_ENV, raising=False)
    monkeypatch.delenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", raising=False)
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "db")), raising=False)
    monkeypatch.setattr(s, "polling", {})
    clock = Clock()
    monkeypatch.setattr(host_spread, "clock", clock)
    host_spread._held.clear()
    c = TestClient(s.app, headers=ADMIN)
    try:
        yield s, c, clock
    finally:
        host_spread._held.clear()
        c.close()
        s.db.conn.close()


def add_host(s, c, host, num, adapters=("claude_code",), name="w"):
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name=name, max_concurrency=10,
               adapters=list(adapters), features=["slots", "prep"]))
    assert r.is_success, r.text
    s.set_machine(host, {"num": num})
    s.op_set_machine_heavy_limit(host, 20)   # the heavy limit is its own rule, not under test here
    for a in adapters:   # room for the synthetic load (slots are their own rule)
        s.db.run("INSERT OR REPLACE INTO machine_slots(host,adapter,slots,updated_at) VALUES(?,?,10,?)", host, a, s.now())
    return r.json()["worker_id"]


def relay(s, host, adapter="claude_code"):
    s.db.run("INSERT OR IGNORE INTO adapter_usage(host,adapter) VALUES(?,?)", host, adapter)
    s.db.run("UPDATE adapter_usage SET account_auto='relay' WHERE host=? AND adapter=?", host, adapter)


def beat(c, wid, **machine):
    r = c.post("/w/heartbeat", headers=WORKER, json={"worker_id": wid, "machine": {"os": "linux", **machine}})
    assert r.is_success, r.text


def submit(c, **kw):
    r = c.post("/v1/tasks", json=dict(prompt="job", task_type="coding", max_attempts=1, **kw))
    assert r.is_success, r.text
    return r.json()["id"]


def lease(c, wid):
    return c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid}).json()["task"]


def finish(c, wid, tid):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json={"worker_id": wid, "status": "succeeded"})
    assert r.is_success, r.text


def load(s, c, wid, n):
    """n orders running on wid's machine (pinned: they never take part in the preference)."""
    for _ in range(n):
        tid = submit(c, worker_id=wid)
        got = lease(c, wid)
        assert got and got["id"] == tid, got
    s.polling.clear()


def note(c, tid):
    return c.get(f"/v1/tasks/{tid}").json().get("dispatch_note")


# ---------------------------------------------------------------- pure rule

def test_decide_and_wait_setting(monkeypatch):
    me = {"host": "a", "num": 2, "running": 5, "score": host_spread.score(5, None)}
    idle = {"host": "b", "num": 4, "running": 1, "score": host_spread.score(1, None)}
    assert host_spread.decide(me, [], None, 15) == ("take", None)
    verdict, lighter = host_spread.decide(me, [idle], None, 15)
    assert verdict == "hold" and lighter == [idle]
    assert host_spread.decide(me, [idle], 14.9, 15)[0] == "hold"
    verdict, text = host_spread.decide(me, [idle], 15, 15)
    assert verdict == "take" and f"{4:d}#（1 个任务）在 15 秒内未接收" in text and f"{2:d}#（5 个任务）" in text
    assert host_spread.decide(idle, [me], None, 15) == (
        "take", f"同档位有 2 台可用，选择运行中任务较少的 {4:d}#（1 个，{2:d}# 为 5 个）")
    # cores: 4 on 16 cores is lighter than 2 on 4 cores; an unreported machine counts its bare number
    assert host_spread.score(4, 16) < host_spread.score(2, 4)
    assert host_spread.score(3, None) == 3
    for raw, want in [(None, 15.0), ("", 15.0), ("x", 15.0), ("0", 0.0), ("-3", 0.0), ("2.5", 2.5)]:
        if raw is None:
            monkeypatch.delenv(host_spread.WAIT_ENV, raising=False)
        else:
            monkeypatch.setenv(host_spread.WAIT_ENV, raw)
        assert host_spread.wait_seconds() == want
    assert host_spread.cpus_of({"cpu_count": 4}) == 4
    assert host_spread.cpus_of({"cpu_count": True}) is None and host_spread.cpus_of({}) is None


# ---------------------------------------------------------------- the preference

def test_busy_comes_first_order_lands_on_idle_machine(rt):
    s, c, clock = rt
    busy, idle = add_host(s, c, "h2", 2), add_host(s, c, "h4", 4)
    load(s, c, busy, 5)
    tid = submit(c)
    s.polling[idle] = 1
    assert lease(c, busy) is None
    assert not host_spread._held
    got = lease(c, idle)
    assert got and got["id"] == tid
    assert note(c, tid) == f"同档位有 2 台可用，选择运行中任务较少的 {4:d}#（0 个，{2:d}# 为 5 个）"
    assert not host_spread._held


def test_idle_machine_polling_takes_it_at_once(rt):
    s, c, clock = rt
    busy, idle = add_host(s, c, "h2", 2), add_host(s, c, "h4", 4)
    load(s, c, busy, 3)
    s.polling[idle] = 1
    tid = submit(c)
    assert lease(c, busy) is None
    assert lease(c, idle)["id"] == tid


def test_idle_machine_does_not_come_within_15s(rt):
    s, c, clock = rt
    busy, idle = add_host(s, c, "h2", 2), add_host(s, c, "h4", 4)
    load(s, c, busy, 5)
    tid = submit(c)
    # A lighter host with no outstanding request cannot hold even one poll.
    assert lease(c, busy)["id"] == tid
    assert not host_spread._held and lease(c, idle) is None


def test_only_one_machine_can_take_it_no_wait(rt):
    s, c, clock = rt
    busy = add_host(s, c, "h2", 2)
    other = add_host(s, c, "h4", 4, adapters=("gemini",))   # online but cannot run a Claude coding order
    offline = add_host(s, c, "h5", 5)
    s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id=?", s.now(-3600), offline)
    load(s, c, busy, 6)
    tid = submit(c)
    got = lease(c, busy)
    assert got and got["id"] == tid and other
    assert note(c, tid) is None and not host_spread._held


def test_tiers_are_never_crossed(rt):
    s, c, clock = rt
    sub, paid = add_host(s, c, "h2", 2), add_host(s, c, "h1", 1)
    relay(s, "h1")
    load(s, c, sub, 6)
    s.polling[paid] = 1                    # the relay machine is idle and polling
    tid = submit(c)
    got = lease(c, sub)                    # still the subscription machine, at once
    assert got and got["id"] == tid and got["adapter"] == "claude_code"
    st = c.get(f"/v1/tasks/{tid}").json()
    assert st["policy_selected"] == {"adapter": "claude_code", "account_type": "subscription"}
    assert st.get("dispatch_note") is None


def test_pinned_and_continuation_untouched(rt):
    s, c, clock = rt
    busy, idle = add_host(s, c, "h2", 2), add_host(s, c, "h4", 4)
    load(s, c, busy, 4)
    pinned = submit(c, worker_id=busy)
    assert lease(c, busy)["id"] == pinned     # pinned: no wait, whatever the load
    finish(c, busy, pinned)
    follow = submit(c, continue_from=pinned)
    s.polling[idle] = 1
    assert lease(c, idle) is None             # continuation goes back to its machine
    got = lease(c, busy)
    assert got and got["id"] == follow
    assert note(c, follow) is None and not host_spread._held


def test_two_workers_on_one_host_count_together(rt):
    s, c, clock = rt
    w1 = add_host(s, c, "h2", 2, name="a")
    w2 = add_host(s, c, "h2", 2, name="b")
    other = add_host(s, c, "h4", 4)
    assert w1 != w2
    load(s, c, w2, 3)                          # host h2: 3 running, all on w2; w1 has none of its own
    load(s, c, other, 1)
    tid = submit(c)
    s.polling[other] = 1
    assert lease(c, w1) is None                # h2 runs 3, h4 runs 1: h4 is lighter
    assert not host_spread._held
    got = lease(c, other)
    assert got and got["id"] == tid
    assert note(c, tid) == f"同档位有 2 台可用，选择运行中任务较少的 {4:d}#（1 个，{2:d}# 为 3 个）"


def test_cpu_cores_reported_and_old_workers(rt):
    s, c, clock = rt
    small, big = add_host(s, c, "h2", 2), add_host(s, c, "h3", 3)
    beat(c, small, cpu_count=4)
    beat(c, big, cpu_count=16)
    assert host_spread.host_cpus(s.db, "h2") == 4 and host_spread.host_cpus(s.db, "h3") == 16
    load(s, c, small, 2)                       # 2 / 4 cores
    load(s, c, big, 4)                         # 4 / 16 cores: lighter
    tid = submit(c)
    s.polling[big] = 1
    assert lease(c, small) is None
    assert not host_spread._held
    assert lease(c, big)["id"] == tid
    beat(c, small)                             # an older worker reports no cores: unreported
    assert host_spread.host_cpus(s.db, "h2") is None


def test_env_zero_is_exactly_as_before(rt, monkeypatch):
    s, c, clock = rt
    monkeypatch.setenv(host_spread.WAIT_ENV, "0")
    w1 = add_host(s, c, "h2", 2, name="a")
    w2 = add_host(s, c, "h2", 2, name="b")
    other = add_host(s, c, "h4", 4)
    load(s, c, w2, 3)
    load(s, c, other, 1)
    # busy machine first, lighter machine online but not polling: taken at once
    tid = submit(c)
    assert lease(c, w2)["id"] == tid
    assert note(c, tid) is None
    # per-worker load as before: w1 (0 of its own) is not left behind for h4 (1) although h2 runs 4
    s.polling[other] = 1
    tid2 = submit(c)
    assert lease(c, w1)["id"] == tid2
    assert not host_spread._held
    assert not s.db.one("SELECT 1 FROM dispatch_spread")


def test_memory_short_rules_unchanged(rt):
    s, c, clock = rt
    busy, idle = add_host(s, c, "h2", 2), add_host(s, c, "h4", 4)
    load(s, c, busy, 3)
    beat(c, idle, mem_avail_mb=10, mem_total_mb=8192)     # the idle machine is short of memory
    tid = submit(c)
    got = lease(c, busy)                                  # not waited for: taken at once
    assert got and got["id"] == tid and note(c, tid) is None
    beat(c, busy, mem_avail_mb=10, mem_total_mb=8192)     # short machine takes nothing new, as before
    beat(c, idle, mem_avail_mb=12000, mem_total_mb=16384)
    tid2 = submit(c)
    assert lease(c, busy) is None
    assert lease(c, idle)["id"] == tid2
