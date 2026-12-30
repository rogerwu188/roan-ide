"""QUOTA-PAUSE: an executor that reported its quota as used up takes no new orders on its machine until the
reset (or a probe that ran after it says it works again); the machine's other executors, other machines and
running orders go on. Offline: isolated SQLite, real lease / complete / heartbeat paths."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from sources_util import subscriptions_first  # noqa: F401

ADMIN = {"Authorization": "Bearer adminqp"}
WORKER = {"Authorization": "Bearer workerqp"}
CLAUDE_LIMIT = "You've hit your limit · resets 6:20am (America/Los_Angeles)"


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "adminqp")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "workerqp")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "db")), raising=False)
    c = TestClient(s.app, headers=ADMIN)
    register(c, "one")
    yield s, c
    c.close()
    s.db.conn.close()


def register(c, host, name="w", adapters=("claude_code", "codex")):
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name=name, max_concurrency=10,
               adapters=list(adapters), features=["slots", "prep"]))
    assert r.is_success, r.text


def submit(c, **kw):
    r = c.post("/v1/tasks", json=dict(prompt="job", max_attempts=2, **kw))
    assert r.is_success, r.text
    return r.json()["id"]


def lease(c, wid="one:w"):
    return c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid}).json()["task"]


def done(c, tid, wid="one:w", status="succeeded", code=None, **result):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=wid, status=status, error_code=code, result=result))
    assert r.is_success, r.text
    return r.json()


def exhaust(s, c, adapter, wid="one:w", *, source="api", **result):
    """A real order on `adapter` that the CLI ended with an explicit quota message."""
    tid = submit(c, pin_worker=wid, adapter=adapter, source=source)
    got = lease(c, wid)
    assert (got["id"], got["adapter"]) == (tid, adapter)
    result = result or {"final_text": CLAUDE_LIMIT, "quota_limited": True}
    assert done(c, tid, wid, "failed", "AGENT_FAILED", **result)["status"] == "queued"
    return tid


@pytest.mark.parametrize("dead,alive", [("claude_code", "codex"), ("codex", "claude_code")])
def test_same_machine_other_executor_takes_new_orders(rt, subscriptions_first, dead, alive):
    s, c = rt
    register(c, "one", "w2")   # a second worker of the same machine: same quota source
    register(c, "two")
    first = exhaust(s, c, dead)
    assert s.blocked_adapters("one") == {dead}
    assert not s.blocked_adapters("two")
    assert lease(c, "two:w") is None and lease(c, "one:w2") is None
    if subscriptions_first:
        retry = lease(c)
        assert (retry["id"], retry["adapter"], retry["attempt"]) == (first, alive, 0)
    else:
        assert lease(c) is None
    for wid in ("one:w", "one:w2"):
        tid = submit(c)
        got = lease(c, wid)
        assert (got["id"], got["adapter"]) == (tid, alive)
    # the other machine still runs the executor that is used up on one
    tid = submit(c, adapter=dead, source="admin")
    assert lease(c, "one:w") is None and lease(c, "one:w2") is None
    got = lease(c, "two:w")
    assert (got["id"], got["adapter"]) == (tid, dead)


def test_running_orders_are_left_alone(rt):
    s, c = rt
    running = submit(c, pin_worker="one:w", adapter="claude_code")
    assert lease(c)["id"] == running
    exhaust(s, c, "claude_code")
    r = c.post(f"/w/tasks/{running}/renew", headers=WORKER, json={"worker_id": "one:w"})
    assert r.is_success and r.json()["ok"]
    r = c.post(f"/w/tasks/{running}/events", headers=WORKER,
               json={"worker_id": "one:w", "events": [{"kind": "stdout", "payload": {"text": "still going"}}]})
    assert r.is_success and r.json()["ok"]
    assert s.get_task(running)["status"] == "running"
    # the old order finishing well afterwards must not lift the block early
    assert done(c, running)["ok"]
    assert s.get_task(running)["status"] == "succeeded"
    assert s.blocked_adapters("one") == {"claude_code"}


def test_probe_quota_not_lifted_by_older_order_success(rt):
    """A probe said 额度用尽 while an order that started earlier was still running: that order finishing
    well afterwards says nothing about now."""
    s, c = rt
    old = submit(c, pin_worker="one:w", adapter="claude_code")
    assert lease(c)["id"] == old
    s.apply_usage_report("one", {"claude_code": {"health": "quota", "health_reason": "额度用尽"}})
    assert s.blocked_adapters("one") == {"claude_code"}
    done(c, old)
    assert s.blocked_adapters("one") == {"claude_code"}
    # the next probe that works is the authority
    s.apply_usage_report("one", {"claude_code": {"health": "ok"}})
    assert not s.blocked_adapters("one")


def test_stale_probe_and_heartbeat_do_not_lift_reported_quota(rt):
    s, c = rt
    exhaust(s, c, "claude_code")
    quota_at = s.db.one("SELECT * FROM adapter_usage WHERE host='one' AND adapter='claude_code'")
    # a probe that started before the quota was reported (or a worker that does not say when it probed)
    before = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
    for report in ({"health": "ok", "probed_at": before}, {"health": "ok"}):
        r = c.post("/w/heartbeat", headers=WORKER, json={"worker_id": "one:w", "usage": {"claude_code": report}})
        assert r.is_success, r.text
        assert s.blocked_adapters("one") == {"claude_code"}
    assert s.db.one("SELECT quota_until FROM adapter_usage WHERE host='one' AND adapter='claude_code'")[
        "quota_until"] == quota_at["quota_until"]


def test_probe_after_report_restores(rt):
    s, c = rt
    first = exhaust(s, c, "claude_code")
    after = (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat()
    r = c.post("/w/heartbeat", headers=WORKER,
               json={"worker_id": "one:w", "usage": {"claude_code": {"health": "ok", "probed_at": after}}})
    assert r.is_success, r.text
    assert not s.blocked_adapters("one")
    tid = submit(c, adapter="claude_code")
    assert [(g["id"], g["adapter"]) for g in (lease(c), lease(c))] == [(first, "claude_code"), (tid, "claude_code")]


def test_reset_restores_new_orders(rt, subscriptions_first):
    s, c = rt
    first = exhaust(s, c, "claude_code")
    tid = submit(c, adapter="claude_code")
    if subscriptions_first:
        for want in (first, tid):
            got = lease(c)
            assert (got["id"], got["adapter"], got["attempt"]) == (want, "codex", 0)
        first, tid = [submit(c, adapter="claude_code", source="admin") for _ in range(2)]
    assert lease(c) is None
    s.db.run("UPDATE adapter_usage SET quota_until=?", s.now(-1))
    for want in (first, tid, submit(c, adapter="claude_code")):
        got = lease(c)
        assert (got["id"], got["adapter"], got["attempt"]) == (want, "claude_code", 0)


def test_late_report_of_passed_window_does_not_block(rt):
    """A quota failure delivered after its own reset already passed (worker was offline) blocks nothing."""
    s, c = rt
    passed = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    exhaust(s, c, "claude_code", final_text=CLAUDE_LIMIT, quota_limited=True, quota_until=passed)
    assert not s.blocked_adapters("one")


@pytest.mark.parametrize("code,result,msg", [
    # the agent's own long answer quoting a user's text / tool output
    ("AGENT_FAILED", {"final_text": "下面是排查记录。\n" + "x" * 300 + "\n日志里有一行 'usage limit' 以及 "
                      "'rate limit reached'，这是第三方服务的提示，与本机执行器无关。\n" + "y" * 300}, None),
    # a worker-side network failure (not the executor) whose text happens to say rate limit
    ("WORKER_ERROR", {}, "HTTPStatusError('429 rate limit reached for github.com')"),
    # one model limited (the fallback model was not limited): the executor still works
    ("AGENT_FAILED", {"model_limited": {"model": "opus", "resets_at": "6pm"}}, None),
])
def test_not_whole_executor(rt, code, result, msg):
    s, c = rt
    tid = submit(c, pin_worker="one:w", adapter="claude_code")
    lease(c)
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id="one:w", status="failed", error_code=code, error_msg=msg, result=result))
    assert r.is_success, r.text
    assert not s.blocked_adapters("one")
    row = s.db.one("SELECT quota_until FROM adapter_usage WHERE host='one' AND adapter='claude_code'")
    assert not row or not row["quota_until"]


def test_both_models_limited_is_whole_executor(rt):
    s, c = rt
    exhaust(s, c, "claude_code", model_limited={"model": "opus", "resets_at": "6pm"},
            fallback_limited={"model": "sonnet", "resets_at": "6pm"})
    assert s.blocked_adapters("one") == {"claude_code"}


def test_explicit_constraints_wait_with_reason_and_reset(rt, subscriptions_first):
    """Pinned machine + locked executor: never moved elsewhere or to another executor; the waiting receipt
    says why and when the quota is known to come back."""
    s, c = rt
    register(c, "two")
    tid = exhaust(s, c, "claude_code", source="admin")
    t = s.get_task(tid)
    assert (t["pin_worker"], t["adapter"]) == ("one:w", "claude_code")
    assert lease(c, "two:w") is None and lease(c) is None
    until = s.db.one("SELECT quota_until FROM adapter_usage WHERE host='one' AND adapter='claude_code'")["quota_until"]
    why = s.waiting_reason(s.get_task(tid), s.online_executors())
    assert why["reason"] == "no_executor" and why["no_executor_reason"] == "QUOTA"
    assert why["resets_at"] == until and "额度已用完" in why["wait_reason_text"]
    listed = next(x for x in c.get("/v1/tasks").json()["tasks"] if x["id"] == tid)
    assert listed["no_executor_reason"] == "QUOTA" and listed["resets_at"] == until
    s.db.run("UPDATE adapter_usage SET quota_until=?", s.now(-1))
    got = lease(c)
    assert (got["id"], got["adapter"]) == (tid, "claude_code")


def test_session_follow_up_waits_on_its_executor(rt, subscriptions_first):
    s, c = rt
    register(c, "two")
    first = submit(c, session_key="conv-1", adapter="claude_code", pin_worker="one:w")
    assert lease(c)["id"] == first
    r = c.post(f"/w/tasks/{first}/complete", headers=WORKER, json=dict(
        worker_id="one:w", status="succeeded", native_session_id="native-1"))
    assert r.is_success
    waiting = exhaust(s, c, "claude_code")
    step = c.post(f"/v1/tasks/{first}/messages", json={"prompt": "next"}).json()["id"]
    if subscriptions_first:
        retry = lease(c)
        assert (retry["id"], retry["adapter"]) == (waiting, "codex")
    assert lease(c) is None and lease(c, "two:w") is None
    why = s.waiting_reason(s.get_task(step), s.online_executors())
    assert why["no_executor_reason"] == "QUOTA" and why["resets_at"]
    s.db.run("UPDATE adapter_usage SET quota_until=?", s.now(-1))
    if not subscriptions_first:
        assert lease(c)["id"] == waiting
    got = lease(c)
    assert (got["id"], got["adapter"], got["native_session_id"]) == (step, "claude_code", "native-1")


def test_auto_order_moves_to_other_executor(rt):
    """An order with free executor choice that hit the quota goes on another executor (as before)."""
    s, c = rt
    tid = submit(c)
    got = lease(c)
    adapter = got["adapter"]
    assert done(c, tid, status="failed", code="AGENT_FAILED", final_text=CLAUDE_LIMIT, quota_limited=True)[
        "status"] == "queued"
    again = lease(c)
    assert again["id"] == tid and again["adapter"] != adapter and again["attempt"] == 0


@pytest.mark.parametrize("reported", [True, False, None])
def test_recovery_never_promotes_a_retry_timer(rt, subscriptions_first, reported):
    s, c = rt
    until = s.now(3600)
    result = {"quota_limited": True, "quota_until": until}
    if reported is not None:
        result["quota_reset_reported"] = reported
    tid = exhaust(s, c, "codex", source="admin", **result)
    u = s.host_usage("one", ["codex"])[0]
    assert u["blocked"] and u["reset"] == until
    expected = until if reported else None
    assert u["quota_recovery_at"] == expected
    why = s.waiting_reason(s.get_task(tid), s.online_executors())
    listed = c.get("/v1/tasks").json()["tasks"][0]
    detail = c.get("/v1/tasks/" + tid).json()
    assert listed["queue_reason"] == "adapter_quota_exhausted"
    assert why["no_executor_reason"] == listed["no_executor_reason"] == "QUOTA"
    assert why["resets_at"] == listed["resets_at"] == detail["resets_at"] == expected
    if not reported:
        assert "恢复时间未知" in why["wait_reason_text"]
    s.apply_usage_report("one", {"codex": {"health": "ok", "quota": {"rate_limits": {
        "primary": {"used_percent": 100, "resets_at": int(datetime.fromisoformat(until.replace("Z", "+00:00")).timestamp()) + 500},
        "secondary": {"used_percent": 10, "resets_in_seconds": 9000},
    }}}})
    u = s.host_usage("one", ["codex"])[0]
    assert (u["quota_recovery_at"] > until) if reported else (u["quota_recovery_at"] is None)


def test_named_order_waits_only_when_no_subscription_can_take_it(rt, subscriptions_first):
    s, c = rt
    until = s.now(3600)
    tid = exhaust(s, c, "codex", quota_limited=True, quota_until=until, quota_reset_reported=True)
    why = s.waiting_reason(s.get_task(tid), s.online_executors())
    if subscriptions_first:
        assert why["reason"] == "awaiting_lease" and "resets_at" not in why
        s.apply_usage_report("one", {"claude_code": {"health": "quota"}})
    assert lease(c) is None
    why = s.waiting_reason(s.get_task(tid), s.online_executors())
    assert why["no_executor_reason"] == "QUOTA" and why["resets_at"] == until
    assert ("Claude" in why["wait_reason_text"]) is subscriptions_first


@pytest.mark.parametrize("short,week,expected", [
    (1, .39, "5 小时额度已满，23:00 UTC 恢复"),
    (.2, 1, "本周额度已满，1 月 2 日 12:00 UTC 恢复"),
    (1, 1, "本周额度已满，1 月 2 日 12:00 UTC 恢复"),
    (None, None, "额度已用完，预计 2098-12-30 23:00 UTC 恢复"),
])
def test_subscription_quota_text(rt, monkeypatch, short, week, expected):
    s, c = rt
    clock = datetime(2098, 12, 30, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(s, "now", lambda offset=0: s.utc_text(clock + timedelta(seconds=offset)))
    today = (clock + timedelta(hours=2)).timestamp()
    later = datetime(2099, 1, 2, 12, tzinfo=timezone.utc).timestamp()
    info = {"utilization": 1, "resetsAt": today} if short is None else {"unifiedWindows": {
        "five_hour": {"utilization": short, "resetsAt": today},
        "seven_day": {"utilization": week, "resetsAt": later},
        "seven_day_opus": {"utilization": 1, "resetsAt": later + 3600},
        "seven_day_overage_included": {"utilization": 1, "resetsAt": later + 7200},
    }}
    # Keep this order on Claude so the available GPT subscription cannot take it out of the quota queue.
    tid = submit(c, pin_worker="one:w", adapter="claude_code", source="admin")
    assert lease(c)["id"] == tid
    s.set_machine("one", {"num": 3})
    s.apply_usage_report("one", {"claude_code": {"health": "ok", "quota": {
        "type": "rate_limit_event", "rate_limit_info": info}}})
    w = c.get("/v1/workers").json()["workers"][0]
    u = next(x for x in w["usage"] if x["adapter"] == "claude_code")
    g = next(x for x in c.get("/v1/slots").json()["machines"][0]["groups"] if x["adapter"] == "claude_code")
    assert u["health"] == "ok" and g["stop_label"] == "额度已用完"
    assert expected in w["capacity_summary"]
    assert u["recovery_label"] == g["recovery_label"] == expected.removeprefix("额度已用完，")
    assert done(c, tid, status="failed", code="AGENT_FAILED", quota_limited=True,
                quota_until=s.now(7200), quota_reset_reported=True)["status"] == "queued"
    row = c.get("/v1/tasks").json()["tasks"][0]
    assert row["queue_reason"] == "adapter_quota_exhausted"
    assert expected in row["queue_reason_text"] and expected in row["wait_reason_text"]
    retry = s.receipts.history(s.db, tid)[-1]
    assert (expected if short is not None else "额度已用完（23:00 UTC 重置）") in retry["message"]
    for lang in ("en", "ko", "es"):
        for text in (u["recovery_label"], row["queue_reason_text"], row["wait_reason_text"], retry["message"]):
            translated = s.i18n.say(lang, text, "")
            assert ("12:00 UTC" if week == 1 else "23:00 UTC") in translated
            assert "额度" not in translated and "恢复" not in translated and "重置" not in translated
