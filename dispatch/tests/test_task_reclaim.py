f"""按单收回：每张单只看自己的续租和本单事件，同机其他单的动静不影响；笔记本宽限保留。

真实例子（2026-12-24，{2:d}#）：主进程 16:01:32Z 起没有心跳，按 10 分钟规则应 16:11:32Z 收回；
同机另一张单 t_{1:016x} 由另一个工位进程带着，还在上报，最后一条 17:10:28Z，
旧实现用同机心跳/续约，直到 17:20:38Z（17:10:28 + 10 分钟）才收回。"""
import asyncio
from types import SimpleNamespace

import pytest


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "bootstrap.db"))
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")))
    monkeypatch.setattr(s, "package_info", lambda: {})
    monkeypatch.setattr(s, "polling", {})
    monkeypatch.setattr(s, "LEASE_SECONDS", 90)
    origin = s.datetime(2026, 12, 24, 16, 0, 0, tzinfo=s.timezone.utc)
    clock = SimpleNamespace(t=0.0)
    monkeypatch.setattr(s, "now", lambda offset=0: (origin + s.timedelta(seconds=clock.t + offset)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"))
    for wid, host in (("w1", f"{2:d}#"), ("w2", f"{2:d}#"), ("lap", "laptop")):
        s.db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
                    VALUES(?,?,?,'["codex"]','["prep"]','online',8,?)""", wid, wid, host, s.now())
    yield s, clock, origin
    s.db.conn.close()


def stamp(origin, seconds):
    from datetime import timedelta
    return (origin + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def running(s, wid, host, leased, renewed, *, attempts=2, last_output=None):
    tid = s.create_task(s.TaskIn(prompt="job", max_attempts=attempts))[0]["id"]
    s.db.run("""UPDATE tasks SET worker_id=?, worker_host=?, status='running', attempt=0,
                leased_at=?, lease_expires_at=?, last_lease_renew_at=?, last_heartbeat_at=?,
                last_output_at=? WHERE id=?""",
             wid, host, leased, s.now(90), renewed, renewed,
             last_output if last_output is not None else leased, tid)
    return tid


def test_other_order_on_same_host_does_not_delay_reclaim(runtime):
    s, clock, origin = runtime
    t0 = clock.t
    # 16:01:00Z lease, last own renewal 16:01:32Z (t=92s); the other order keeps reporting until 17:10:28Z (t=4228s).
    a = running(s, "w1", f"{2:d}#", stamp(origin, 60), stamp(origin, 92))
    b_leased = stamp(origin, 0)
    b = running(s, "w2", f"{2:d}#", b_leased, stamp(origin, 0))
    owner_b = dict(worker_id="w2", attempt=0, leased_at=b_leased)
    reclaimed_at = None
    last_b = 0
    for t in [*range(0, 4229, 5), 4228]:
        clock.t = t
        if t % 15 == 0:
            asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="w2")))
        if t - last_b >= 30 and t <= 4228:
            last_b = t
            asyncio.run(s.post_events(b, s.EventsIn(**owner_b, events=[dict(kind="log", payload={"text": "still here"})])))
            asyncio.run(s.renew(b, s.WorkerIn(**owner_b)))
        s.reap_expired_leases()
        if reclaimed_at is None and s.get_task(a)["status"] != "running":
            reclaimed_at = s.now()
            stops = s._json_list(s.get_task(a)["stops"])
            assert stops[-1]["reason"] == "LEASE_EXPIRED"
        assert s.get_task(b)["status"] == "running"
    # 16:01:32Z + 10 minutes = 16:11:32Z (the 5-second reaper tick finds it at 16:11:35Z), never 17:20:38Z.
    assert "2026-12-24T16:11:32.000000Z" <= reclaimed_at <= "2026-12-24T16:11:37.000000Z", reclaimed_at
    assert reclaimed_at < stamp(origin, 4228 + 600)
    assert clock.t == 4228


def test_own_event_extends_only_this_order(runtime):
    s, clock, origin = runtime
    # Last renewal old, but this order's own event is recent (16:09:00Z): deadline is 16:19:00Z.
    a = running(s, "w1", f"{2:d}#", stamp(origin, 0), stamp(origin, 0), last_output=stamp(origin, 540))
    clock.t = 600  # 16:10:00Z, past renewal grace (16:10:00) but within event grace (16:19:00)
    s.reap_expired_leases()
    assert s.get_task(a)["status"] == "running"
    clock.t = 1140  # 16:19:00Z: own event + 10 minutes reached
    s.reap_expired_leases()
    t = s.get_task(a)
    assert t["status"] == "queued" and s._json_list(t["stops"])[-1]["reason"] == "LEASE_EXPIRED"


def test_laptop_keeps_its_own_grace(runtime, monkeypatch):
    s, clock, origin = runtime
    s.note_machine("laptop", dict(os="macos", model="MacBookAir10,1"))
    a = running(s, "lap", "laptop", stamp(origin, 0), stamp(origin, 92))
    clock.t = 92 + 600 + 1  # past the 10-minute rule
    s.reap_expired_leases()
    assert s.get_task(a)["status"] == "running"
    clock.t = 92 + 15 * 60
    s.reap_expired_leases()
    assert s.get_task(a)["status"] == "queued"


def test_reclaimed_round_cannot_touch_the_next_round(runtime):
    s, clock, origin = runtime
    a = running(s, "w1", f"{2:d}#", stamp(origin, 0), stamp(origin, 0), attempts=2)
    owner = dict(worker_id="w1", attempt=0, leased_at=stamp(origin, 0))
    clock.t = 601
    s.reap_expired_leases()
    assert s.get_task(a)["status"] == "queued"
    # Another worker takes the next round.
    asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="w2")))
    job = s.try_lease(s.require_worker("w2"))
    assert job and job["id"] == a and job["attempt"] == 1
    new_owner = dict(worker_id="w2", attempt=job["attempt"], leased_at=job["leased_at"])
    # The old round wakes up: nothing it sends may change the task or renew the new lease.
    before = s.get_task(a)
    assert asyncio.run(s.renew(a, s.WorkerIn(**owner))).status_code == 409
    assert asyncio.run(s.post_events(a, s.EventsIn(**owner, events=[dict(kind="log", payload={"text": "late"})]))).status_code == 409
    assert asyncio.run(s.complete(a, s.CompleteIn(**owner, status="failed"))).status_code == 409
    after = s.get_task(a)
    assert (after["status"], after["attempt"], after["worker_id"], after["leased_at"]) == (
        before["status"], before["attempt"], before["worker_id"], before["leased_at"])
    assert asyncio.run(s.renew(a, s.WorkerIn(**new_owner)))["ok"]
