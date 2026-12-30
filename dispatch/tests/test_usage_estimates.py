"""Synthetic per-lease estimates. No external price or worker dependencies."""
import sqlite3
from decimal import Decimal

import pytest

from server import official_prices, token_usage
from server.usage_estimates import Pricing, default_model, structure


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    token_usage.install(conn)
    try:
        yield conn
    finally:
        conn.close()


DAY = "2026-12-19"


def row(**updates):
    return dict(dict(day=DAY, input_tokens=900000, output_tokens=100000, cache_read=800000,
                     cache_write=0, tokens=1000000, amount=None, estimated_amount=None,
                     price_info=None, incomplete=1, evidence=None), **updates)


def test_default_and_structure():
    assert default_model("claude_code", "2026-12-22") == "claude-opus-5-5"
    assert default_model("claude_code", "2026-12-23") == "claude-opus-5-6"
    assert default_model("codex", DAY) == "gpt-6.3-astra"
    assert structure(row()) == "codex"
    assert structure(row(input_tokens=100000)) == "claude_code"
    assert structure(row(cache_read=0)) is None


def test_predecessor_short_context_and_empty_catalog(db, monkeypatch):
    monkeypatch.setattr(official_prices, "_today", lambda: DAY)
    db.execute("""INSERT INTO official_context_prices VALUES
        ('codex','gpt-6.2-astra',?,?,272000,'3','11','0.03','4','8','6','17','0.06','7','9')""",
        (DAY, official_prices._OPENAI))
    basis = {}
    price = Pricing(db)
    assert price.estimate(row(), "codex", "gpt-6.3-astra", basis) == Decimal("1.424")
    assert basis["short"] and basis["priced_as"] == "gpt-6.2-astra"
    basis = {}
    assert price.estimate(row(input_tokens=100000), "claude_code", "claude-opus-5-5", basis) == Decimal("2.56")
    assert basis["reference"]
    basis = {}
    assert price.estimate(row(), None, None, basis) == Decimal("1.992")
    assert basis["empty_day"]
    assert price.estimate(row(tokens=0), None, None, {}) is None
    assert price.estimate(row(estimated_amount="0.001"), "codex", None, {}) is None


def test_weighted_daily_average_ignores_other_days_and_zero_balances(db):
    for task, adapter, day, tokens, amount in [
        ("a", "codex", DAY, 100, "1"), ("b", "claude_code", DAY, 300, "7"),
        ("c", "codex", DAY, 100, "0"), ("d", "codex", "2026-12-18", 200, "100"),
        ("e", "gemini", DAY, 50, "80")]:
        db.execute("INSERT INTO task_tokens(task_id,part,adapter,day,tokens) VALUES(?,0,?,?,?)",
                   (task, adapter, day, tokens))
        db.execute("INSERT INTO usage_usd(task_id,part,amount) VALUES(?,0,?)", (task, amount))
    basis = {}
    assert Pricing(db).estimate(row(), None, None, basis) == Decimal("20000")
    assert basis["claude_share"] == "0.875"


def test_closest_actual_model_and_historical_account(db):
    from server import usage_history
    db.executescript(usage_history.SCHEMA)
    history = usage_history.History(db)
    for tid, host, adapter, day, model in [
        ("past", "a", "codex", "2026-12-18", "gpt-5.2"),
        ("future", "a", "codex", "2026-12-20", "gpt-5.1"),
        ("self", "a", "codex", DAY, "gpt-5.4"),
        ("other", "b", "codex", DAY, "gpt-5.4"),
        ("wrong", "a", "claude_code", DAY, "claude-opus-5-6")]:
        db.execute("""INSERT INTO usage_history(task_id,part,host,executed,day,reported,account)
            VALUES(?,0,?,?,?,?,'api')""", (tid, host, adapter, day, model))
    target = row(task_id="self", machine="a", executed=None, reported=None, recorded_account=None)
    adapter, account, model, basis = history.infer(target)
    assert (adapter, account, model) == ("codex", "api", "gpt-5.2")
    assert basis == dict(executor="tokens", account_day="2026-12-18", model_day="2026-12-18")
    assert history.infer(dict(target, cache_read=0))[:3] == ("claude_code", "api", "claude-opus-5-6")
    assert history.infer(dict(target, machine=None))[:3] == ("codex", None, "gpt-6.3-astra")
    assert history.infer(dict(target, machine=None, cache_read=0))[:3] == (None, None, None)
    db.execute("UPDATE usage_history SET day=? WHERE task_id='future'", (DAY,))
    history = usage_history.History(db)  # next batch
    assert history.infer(target)[2] == "gpt-5.1"
    assert history.infer(dict(target, cache_read=0))[0] is None
