"""Offline API-equivalent metering. Synthetic CLI reports and a local stand-in for D18.1 only."""
import asyncio
import json
import sqlite3
import threading
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from server import price_refresh, usage_costs


DAY, NEXT = "2026-11-30", "2026-12-01"
CLAUDE, GPT = "claude-synthetic", "gpt-synthetic"
A = "https://platform.claude.com/docs/en/about-claude/pricing"
B = "https://openai.com/api/pricing/"
RATES = dict(input="2", output="7", cache_read="0.25", cache_write_5m="3.1", cache_write_1h="5.2")
CLAUDE_REPORT = {"type": "result", "modelUsage": {CLAUDE: {}}, "usage": {
    "input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 80,
    "cache_creation_input_tokens": 50,
    "cache_creation": {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 20}}}
CODEX = {"type": "turn.completed", "model": GPT,
         "usage": {"input_tokens": 100, "output_tokens": 20, "cached_input_tokens": 80}}


@pytest.fixture
def feed(monkeypatch):
    def price(conn, day, adapter, model):
        calls.append((day, adapter, model))
        if (adapter, model) in (("codex", GPT), ("claude_code", CLAUDE)):
            return dict(RATES, as_of=day, source=A if adapter == "claude_code" else B)

    calls = []
    prices = SimpleNamespace(price_for=price, calls=calls, init_prices=lambda c: None)
    monkeypatch.setattr(usage_costs, "official_prices", prices)
    return prices


@pytest.fixture
def db(feed, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    from server import app
    store = app.DB(str(tmp_path / "usage.db"))
    monkeypatch.setattr(app, "db", store)
    monkeypatch.setattr(app, "now", lambda offset=0: DAY + "T23:59:50.000000Z")
    try:
        yield store
    finally:
        store.conn.close()


def task(db, tid, project="a", day=DAY, result=None):
    db.run("""INSERT INTO tasks(id,project,worker_id,adapter,finished_at,status,result)
              VALUES(?,?,'w','codex',?,'succeeded',?)""", tid, project, day, json.dumps(result))


def lease(db, tid, adapter, *events, account="subscription", proof=True):
    eid = db.event(tid, "leased", dict(adapter=adapter, worker_id="w"))
    db.run("INSERT INTO token_leases VALUES(?, 'host', ?)", eid, account)
    for obj in events:
        db.event(tid, "stdout", obj, eid if proof else None)
    return eid


def finish(db, tid="t"):
    db.event(tid, "succeeded", {})


def stats(project=None, days=7):
    from server import app
    return asyncio.run(app.stats_usage(days=days, project=project))


def test_prices_cache_retry_relay_month_end_and_scope(db, feed, monkeypatch):
    from server import app
    task(db, "t", day=NEXT, result=CODEX)
    lease(db, "t", "claude_code", CLAUDE_REPORT, account="relay")
    db.event("t", "requeued", {})
    db.event("t", "stdout", CLAUDE_REPORT)
    monkeypatch.setattr(app, "now", lambda offset=0: NEXT + "T00:00:01.000000Z")
    lease(db, "t", "codex", CODEX, account="TeamRelay")
    finish(db)
    finish(db)  # replaying settlement cannot add either charge again
    assert feed.calls == [(DAY, "claude_code", CLAUDE), (NEXT, "codex", GPT)]
    task(db, "other", project="b", day=NEXT)
    lease(db, "other", "claude_code", CLAUDE_REPORT)
    finish(db, "other")
    result = stats("a", days=1)
    p, = result["projects"]
    assert result["daily"] == {NEXT: 370}
    assert (p["tasks"], p["claude"], p["gpt"], p["relay"]) == (1, 250, 120, 370)
    assert p["usd"] == dict(gemini=None, claude=0.000557, gpt=0.0002, total=0.000757, missing=0)
    by = {d["adapter"]: d["usd"] for d in p["details"]}
    assert by["claude_code"] == dict(gemini=None, claude=0.000557, gpt=None, total=0.000557, missing=0)
    assert by["codex"] == dict(gemini=None, claude=None, gpt=0.0002, total=0.0002, missing=0)
    assert result["price_info"] == dict(as_of=NEXT, sources=sorted([A, B]), stale=False)
    owner = app.CUR_USER.set(dict(role=app.OWNER, projects=["b"]))
    try:
        view = stats()
        assert [p["project"] for p in view["projects"]] == ["b"]
        assert view["price_info"]["sources"] == [A]
        with pytest.raises(app.HTTPException) as exc:
            stats("a")
        assert exc.value.status_code == 403
    finally:
        app.CUR_USER.reset(owner)

    # The report must not revisit event history or consult a mutable catalog.
    db.run("DELETE FROM events")
    feed.price_for = lambda *args: pytest.fail("unexpected lookup")
    assert stats("a", days=1) == result
    raw = db.one("SELECT evidence FROM usage_usd WHERE task_id='t' AND part=0")
    assert json.loads(raw["evidence"])["entries"][0]["quote"] == dict(RATES, as_of=DAY, source=A)


@pytest.mark.parametrize("adapter,events", [
    ("codex", [dict(CODEX, model="gpt-synthetic-alias")]),
    ("codex", [dict(CODEX, role="tool")]),
    ("codex", [dict(CODEX, usage={"total_tokens": 120})]),
    ("codex", [dict(CODEX, usage=dict(CODEX["usage"], cached_input_tokens=101))]),
    ("codex", [dict(CODEX, usage=dict(CODEX["usage"], output_tokens=True))]),
    ("codex", [dict(CODEX, usage=dict(input_tokens=4, output_tokens=0))]),
    ("codex", [{"type": "turn.started", "model": GPT}, {"type": "turn.completed", "usage": CODEX["usage"]}]),
    ("codex", [{"type": "response.completed", "response": {"model": GPT}},
               {"type": "turn.started"}, {"type": "turn.completed", "usage": CODEX["usage"]}]),
    ("claude_code", [dict(CLAUDE_REPORT, usage=dict(CLAUDE_REPORT["usage"], cache_creation=None))]),
    ("claude_code", [dict(CLAUDE_REPORT, usage=dict(CLAUDE_REPORT["usage"], cache_creation_input_tokens=49))]),
    ("claude_code", [dict(CLAUDE_REPORT, modelUsage={CLAUDE: {}, "second": {}})]),
    ("claude_code", [dict(CLAUDE_REPORT, modelUsage={})]),
    ("claude_code", [dict(CLAUDE_REPORT, tool_call_id="forged")]),
    ("claude_code", [dict(CLAUDE_REPORT, usage={"total_tokens": 250})]),
    ("claude_code", [dict(CLAUDE_REPORT, usage=dict(CLAUDE_REPORT["usage"], cache_read_input_tokens=-1))]),
    ("codex", []),
])
def test_unpriceable_never_becomes_zero_or_guessed(db, adapter, events):
    task(db, "t", result=CODEX)
    lease(db, "t", adapter, *events)
    finish(db)
    result = stats()
    p, = result["projects"]
    assert sum(p["usd"]["reasons"].values()) == 1
    assert p["usd"] == dict(p["details"][0]["usd"], reasons=p["usd"]["reasons"])
    assert p["details"][0]["usd"] == dict(gemini=None, claude=None, gpt=None, total=None, missing=1)
    assert result["price_info"] == dict(as_of=None, sources=[], stale=True)


def test_codex_bound_confirmation_false_generation_and_partial(db):
    task(db, "t")
    lease(db, "t", "codex", CODEX, proof=False)
    db.event("t", "requeued", {})
    eid = lease(db, "t", "codex")
    db.event("t", "stdout", CODEX, eid + 1)
    db.event("t", "stdout", {"type": "response.completed", "response": {"model": GPT}}, eid)
    db.event("t", "stdout", {"type": "turn.completed", "usage": CODEX["usage"]}, eid)
    db.event("t", "stdout", {"type": "turn.completed", "usage": CODEX["usage"]}, eid)
    finish(db)
    p, = stats()["projects"]
    assert p["usd"] == dict(gemini=None, claude=None, gpt=0.0002, total=0.0002, missing=2, reasons={"no_model": 2})
    assert p["gpt"] == 480 and p["missing"] == 0 and p["tasks"] == 1


def test_multi_model_exact_breakdown_and_no_replay(db, feed):
    task(db, "t")
    old = feed.price_for

    def price(conn, day, adapter, model):
        if model == "claude-second":
            return dict(RATES, input="4", as_of=DAY, source=A)
        return old(conn, day, adapter, model)

    feed.price_for = price
    entries = {CLAUDE: dict(inputTokens=50, outputTokens=10, cacheReadInputTokens=80, cacheCreationInputTokens=50),
               "claude-second": dict(inputTokens=50, outputTokens=10, cacheReadInputTokens=0, cacheCreationInputTokens=0)}
    event = dict(CLAUDE_REPORT, uuid="same-result", modelUsage=entries)
    lease(db, "t", "claude_code", event, event)
    finish(db)
    p, = stats()["projects"]
    assert p["usd"] == dict(gemini=None, claude=0.000657, gpt=None, total=0.000657, missing=0)
    assert p["claude"] == 500  # preserve legacy counting


def test_zero_partial_price_precision_and_failed_feed(db, feed):
    task(db, "t")
    lease(db, "t", "codex", dict(CODEX, usage=dict(input_tokens=0, output_tokens=0, cached_input_tokens=0)))
    finish(db)
    assert stats()["projects"][0]["usd"] == dict(gemini=None, claude=None, gpt=0, total=0, missing=0)
    feed.price_for = lambda *a: dict(input="0.1", output="1.1", as_of=DAY, source=B)
    task(db, "cache")
    lease(db, "cache", "codex", CODEX)
    finish(db, "cache")
    feed.price_for = lambda *a: (_ for _ in ()).throw(ValueError())
    task(db, "outage")
    lease(db, "outage", "codex", CODEX)
    finish(db, "outage")
    assert stats()["projects"][0]["usd"] == dict(gemini=None, claude=None, gpt=0, total=0, missing=2, reasons={"no_rate": 2})
    feed.price_for = lambda *a: dict(input="0.01234567891", output="0.55", cache_read="0.1",
                                      as_of="2026-11-29", source=B)
    db.run("DELETE FROM events")
    price_refresh.retry_pending(db.conn, threading.Event(), DAY)
    value = (Decimal("0.01234567891") * 20 + Decimal("0.55") * 20 + 8) / 10**6
    assert Decimal(db.one("SELECT amount FROM usage_usd WHERE task_id='cache'")["amount"]) == value
    result = stats()
    assert result["projects"][0]["usd"] == dict(gemini=None, claude=None, gpt=float(value * 2), total=float(value * 2), missing=0)
    assert result["price_info"]["stale"]


def test_historical_reconcile_and_future_price_rejected(db, feed):
    for tid in ("full", "tail", "no_price"):
        task(db, tid)
        lease(db, tid, "claude_code", {"type": "assistant", "message": {"model": CLAUDE}},
              dict(CLAUDE_REPORT, modelUsage={}), proof=False)
        finish(db, tid)
    db.run("DELETE FROM usage_usd")
    db.run("UPDATE task_tokens SET tokens=500 WHERE task_id='tail'")
    db.run("DELETE FROM events WHERE task_id='no_price'")
    price_refresh.backfill(db.conn, threading.Event())
    price_refresh.backfill(db.conn, threading.Event())
    p, = stats()["projects"]
    assert p["usd"] == dict(gemini=None, claude=0.000557, gpt=None, total=0.000557, missing=2, reasons={"no_model": 2})
    assert p["claude"] == 1000
    feed.price_for = lambda *args: dict(RATES, as_of=NEXT, source=B)
    task(db, "future", project="b")
    lease(db, "future", "codex", CODEX)
    finish(db, "future")
    price_refresh.retry_pending(db.conn, threading.Event(), DAY)
    assert stats("b")["projects"][0]["usd"]["total"] is None


def test_refresh_background_restart_and_date_rollover(db, feed):
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def refresh(conn, day):
        calls.append((threading.current_thread().name, conn.in_transaction, day))
        started.set()
        release.wait(5)
        done.set()

    feed.refresh_prices = refresh
    stop = price_refresh.start(db.path)
    try:
        assert started.wait(5)
        # Writes and stats on the live connection are possible during network I/O.
        task(db, "t")
        lease(db, "t", "codex", CODEX)
        finish(db)
        assert stats()["projects"][0]["usd"]["total"] == 0.0002
        today = datetime.now(timezone.utc).date().isoformat()
        assert calls == [("official-prices", False, today)]
        with sqlite3.connect(db.path) as conn:
            price_refresh.refresh_once(conn, today)
            assert len(calls) == 1
    finally:
        stop.set()
        release.set()
    assert done.wait(5)
    with sqlite3.connect(db.path) as conn:
        price_refresh.refresh_once(conn, today)
        price_refresh.refresh_once(conn, "2099-01-01")
        price_refresh.refresh_once(conn, "2099-01-01")
        assert [r[2] for r in calls] == [today, "2099-01-01"]
        assert not any(r[1] for r in calls)


def test_post_events_generation_and_http_projection(db, monkeypatch):
    from fastapi.testclient import TestClient
    from server import app
    task(db, "t")
    start = app.now()
    db.run("""UPDATE tasks SET status='running',attempt=1,leased_at=?,started_at=?,lease_expires_at=?,
        finished_at=NULL WHERE id='t'""", start, start, NEXT)
    eid = lease(db, "t", "codex")
    db.run("INSERT INTO task_progress(task_id,notes,executor_lease) VALUES('t','[]',?)", eid)
    for generation in (eid + 1, eid):
        body = app.EventsIn(worker_id="w", attempt=1, leased_at=start, executor_lease=generation,
                            events=[dict(kind="stdout", payload=CODEX)])
        assert asyncio.run(app.post_events("t", body))["accepted"] == 1
    db.run("UPDATE tasks SET status='succeeded',finished_at=? WHERE id='t'", start)
    finish(db)
    monkeypatch.setitem(app.app.dependency_overrides, app.api_auth, lambda: None)
    c = TestClient(app.app)
    try:
        response = c.get("/v1/stats/usage?days=1")
        assert response.status_code == 200
        result = response.json()
        p, = result["projects"]
        assert p["gpt"] == 240 and p["usd"] == dict(gemini=None, claude=None, gpt=0.0002, total=0.0002, missing=1, reasons={"no_model": 1})
        assert result["price_info"] == dict(as_of=DAY, sources=[B], stale=False)
        assert c.get("/v1/stats/usage?days=2").status_code == 400
        assert GPT not in response.text and "evidence" not in response.text
    finally:
        c.close()


def test_historical_confirmation_requires_exact_worker_lease_and_completion(db):
    for tid, change in (("a", {}), ("b", {"executor_lease": -1}), ("c", {"source": "turn.started"}),
                        ("d", {"model": "gpt-other"})):
        task(db, tid)
        eid = lease(db, tid, "codex", CODEX, proof=False)
        fact = dict(executor_lease=eid, source="turn.completed", model=GPT) | change
        history = [dict(worker_id="w", adapter="codex", reported=[fact])]
        db.run("UPDATE tasks SET run_models=? WHERE id=?", json.dumps(history), tid)
        finish(db, tid)
    db.run("DELETE FROM usage_usd")
    price_refresh.backfill(db.conn, threading.Event())
    p, = stats()["projects"]
    assert p["usd"] == dict(gemini=None, claude=None, gpt=0.0002, total=0.0002, missing=3, reasons={"no_model": 3})


def test_refresh_failure_and_absent_module_are_nonfatal(db, feed, monkeypatch, capsys):
    def fail(conn, day):
        raise RuntimeError("untrusted detail")

    feed.refresh_prices = fail
    with sqlite3.connect(db.path) as conn:
        price_refresh.refresh_once(conn, DAY)
        price_refresh.refresh_once(conn, DAY)
        output = capsys.readouterr().out
        assert output.count("RuntimeError") == 1 and "untrusted" not in output
    monkeypatch.setattr(usage_costs, "official_prices", None)
    task(db, "t")
    lease(db, "t", "codex", CODEX)
    finish(db)
    p, = stats()["projects"]
    assert p["gpt"] == 120 and p["usd"]["total"] is None
    assert p["usd"]["missing"] == 1
    monkeypatch.setattr(usage_costs, "official_prices", feed)
    price_refresh.retry_pending(db.conn, threading.Event(), DAY)
    assert stats()["projects"][0]["usd"]["total"] == 0.0002


def test_refresh_race_only_revisits_current_day_fallback(db, feed):
    old = feed.price_for
    feed.price_for = lambda *a: dict(RATES, input="1", as_of="2026-11-29", source=B)
    task(db, "t")
    lease(db, "t", "codex", CODEX)
    finish(db)
    assert stats()["price_info"]["stale"]
    assert stats()["projects"][0]["usd"]["total"] == 0.00018
    feed.price_for = old
    price_refresh.retry_pending(db.conn, threading.Event(), DAY)
    assert not stats()["price_info"]["stale"]
    assert stats()["projects"][0]["usd"]["total"] == 0.0002
    feed.price_for = lambda *a: dict(RATES, input="10", as_of=DAY, source=B)
    price_refresh.retry_pending(db.conn, threading.Event(), NEXT)
    assert stats()["projects"][0]["usd"]["total"] == 0.0002


def test_timer_reaches_next_utc_day_without_real_network_or_sleep(db, feed, monkeypatch):
    days, delays = [], []
    feed.refresh_prices = lambda c, day: days.append((day, c.in_transaction))

    class Clock(datetime):
        @classmethod
        def now(cls, zone):
            assert zone == timezone.utc
            return datetime.fromisoformat([DAY + "T23:59:58+00:00", NEXT + "T00:00:00+00:00"][len(delays)])

    stop = SimpleNamespace(is_set=lambda: len(delays) == 2, wait=delays.append)
    monkeypatch.setattr(price_refresh, "datetime", Clock)
    price_refresh._run(db.path, stop)
    assert delays == [2, 86400]
    assert days == [(DAY, False), (NEXT, False)]


def test_claude_cli_init_is_lease_local_and_result_model_is_not_confirmation(db):
    task(db, "t")
    init = dict(type="system", subtype="init", model=CLAUDE)
    event = dict(CLAUDE_REPORT, modelUsage={}, model=CLAUDE)
    lease(db, "t", "claude_code", init, event, proof=False)
    db.event("t", "requeued", {})
    lease(db, "t", "claude_code", event)
    finish(db)
    p, = stats()["projects"]
    assert p["usd"] == dict(gemini=None, claude=0.000557, gpt=None, total=0.000557, missing=1, reasons={"no_model": 1})


def test_invalid_quotes_are_never_exposed_or_counted(feed):
    for override in (dict(source="https://openai.com.example.org/pricing"), dict(source=A),
                     dict(input="NaN"), dict(input="-0.01"), dict(input=1.5), dict(as_of=NEXT)):
        feed.price_for = lambda *args: dict(RATES, as_of=DAY, source=B) | override
        assert usage_costs._quote(None, DAY, "codex", GPT) is None
