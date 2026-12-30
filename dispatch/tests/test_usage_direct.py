"""Synthetic receipt fixtures. No prompts, identities or machine data."""
from copy import deepcopy
from decimal import Decimal

from server import usage_costs, usage_finance
from test_usage_costs import CLAUDE, CLAUDE_REPORT, DAY, db, feed, finish, lease, task  # noqa: F401


def result(db, key="t"):
    import json
    row = db.one("""SELECT k.*,u.evidence,u.amount,u.reason,u.incomplete FROM task_tokens k
                  JOIN usage_usd u USING(task_id,part) WHERE task_id=?""", key)
    return usage_finance._verified_parts(dict(row, pricing="normal"), json.loads(row["evidence"]))


def test_single_model_cumulative_uses_delta_once(db):
    task(db, "t")
    final = deepcopy(CLAUDE_REPORT)
    final["modelUsage"][CLAUDE] = dict(zip(usage_costs._MODEL_FIELDS, [200, 40, 160, 100]))
    lease(db, "t", "claude_code", CLAUDE_REPORT, {"type": "assistant", "message": {"model": CLAUDE}}, final)
    finish(db)
    line, = result(db)
    assert line["counts"] == [200, 160, 100, 40, 500]
    assert line["usd"] == Decimal("0.001114")


def test_smaller_summary_or_inconsistent_duration_cannot_authorize_delta():
    report = deepcopy(CLAUDE_REPORT)
    report["modelUsage"][CLAUDE] = dict(zip(usage_costs._MODEL_FIELDS, [99, 40, 160, 100]))
    assert usage_costs._claude_turn(report, {CLAUDE}, {}) == (None, False)
    report["usage"]["cache_creation_input_tokens"] = 49
    assert usage_costs._claude_turn(report, {CLAUDE}, {}) == (None, False)


def test_unspecified_duration_posts_only_non_writes(db):
    task(db, "t")
    report = deepcopy(CLAUDE_REPORT)
    del report["usage"]["cache_creation"]
    lease(db, "t", "claude_code", report)
    finish(db)
    posted, gap = result(db)
    assert posted["counts"] == [100, 80, 0, 20, 200]
    assert posted["usd"] == Decimal("0.00036")
    assert gap["reason"] == "ttl" and gap["counts"] == [0, 0, 50, 0, 50]


def test_cumulative_requires_all_prefixes_and_last_request():
    from server import usage_backfill as backfill

    def entry(raw, out, read, single=False):
        return usage_costs._codex_entry(DAY, "gpt-6.3-astra", (raw, out, read, 0, 0), single=single)

    requests = [entry(100, 2, 30, True), entry(300, 1, 100, True)]
    old = [entry(100, 2, 30), entry(400, 3, 130)]
    ledger = [500, 5, 160, None, 505]
    assert backfill.cumulative_prefixes(old, requests, ledger)
    assert not backfill.cumulative_prefixes(old, requests + requests, ledger)
    assert not backfill.cumulative_prefixes(old, requests[::-1], ledger)
    assert not backfill.cumulative_prefixes(old, [dict(requests[0], model="other"), requests[1]], ledger)
    assert not backfill.cumulative_prefixes([dict(old[0], quote={}), old[1]], requests, ledger)
    assert not backfill.cumulative_prefixes(old, requests, [500, 5, 99, None, 505])


def test_zero_and_live_activity_are_distinct_in_details_and_csv(db):
    from server import usage_report
    q = usage_report.Query(DAY, DAY, DAY, usage_report.Scope(None, None), {"rates": {"gpt": 100}}, {})
    for key in ("empty", "active", "prep"):
        task(db, key)
        db.run("UPDATE tasks SET status='failed' WHERE id=?", key)
        eid = lease(db, key, "codex")
        if key == "prep":
            db.event(key, "prep", {"error": "PREP_TIMEOUT"})
        else:
            db.event(key, "started", {})
        if key == "active":
            db.event(key, "stdout", {"type": "item.completed", "item": {"type": "command_execution",
                                                                       "command": "true"}}, eid)
        db.event(key, "failed", {})
        if key != "prep":
            from server import usage_backfill
            usage_backfill.mark_no_execution(db.conn, key, 0, "codex", "session_empty")
    totals = usage_report.report(db, q)["total"]
    assert totals["orders"] == 3
    assert totals["no_charge_orders"] == 2 and totals["unposted_orders"] == 1
    with usage_report.snapshot(db) as conn:
        rows = list(usage_report._csv_rows(conn, q, "details", "day", True))
    data = {r[1]: dict(zip(rows[0], r)) for r in rows[1:]}
    assert data["empty"]["Posting status"] == "No charge"
    assert data["prep"]["Posted amount USD"] == 0
    assert data["active"]["Posting status"] == "Unposted"


def test_unpaid_attempt_cannot_hide_other_attempt():
    from server import usage_lines
    a = dict(task_id="t", no_charge=True, confirmed_usd=Decimal(0), reason=None)
    b = dict(task_id="t", pending_reason="gap", reason="no_usage")
    usage_lines.assign([a, b], [a, b])
    assert b["unposted_orders"] == 1 and not b.get("partial_orders")
    assert not a["no_charge_orders"]


def test_only_generation_bound_provider_reports_confirm_model():
    import json
    run = dict(lease="e7", worker_id="w", adapter="claude_code",
               exec_report=dict(executor_lease=7, requested={"model": CLAUDE}))
    def names():
        return usage_costs.claude_history({"run_models": json.dumps([run])}, "w", 7, last=False)
    assert not names()
    run["exec_report"]["reported"] = dict(source="worker.launch", model=CLAUDE)
    assert not names()
    run["exec_report"]["reported"]["source"] = "system.init"
    assert names() == {CLAUDE}
    meter = usage_costs.Meter("claude_code", 7, DAY, history=names())
    event = dict(executor_lease=7, ts=DAY)
    report = dict(CLAUDE_REPORT, modelUsage={}, model="other")
    meter.observe(event, report)
    assert meter.entries[0]["model"] == CLAUDE
    run["exec_report"]["executor_lease"] = 6
    assert not names()
    meter = usage_costs.Meter("claude_code", 7, DAY)
    meter.observe(event, report)
    assert not meter.entries


def assistant(key):
    return {"type": "assistant", "message": dict(id=key, model=CLAUDE,
                                                  usage=deepcopy(CLAUDE_REPORT["usage"]))}


def test_message_tail_deduplicates_and_later_session_only_adds_delta(db, feed):
    from server import usage_backfill as bf
    feed.quote_for_usage = lambda *args, **kwargs: feed.price_for(*args)
    task(db, "t")
    db.run("UPDATE tasks SET adapter='claude_code',leased_at=? WHERE id='t'", DAY)
    eid = lease(db, "t", "claude_code", assistant("one"), assistant("one"), assistant(""))
    finish(db)
    paid, gap = result(db)
    assert paid["counts"][-1] == 250 and gap["reason"] == "no_usage"
    day = dict(day=DAY, model=CLAUDE, input_tokens=200, output_tokens=40, cache_read=160,
               cache_write_5m=60, cache_write_1h=40, requests=[[100, 20, 80, 30, 20]] * 2)
    report = dict(part=0, executor_lease=eid, adapter="claude_code", task_id="t", status="ok",
                  models=[CLAUDE], days=[day])
    assert bf._apply(db.conn, "w", report, DAY, bf._task(db.conn, "t")) == "priced"
    both, = result(db)
    assert both["counts"][-1] == 500 and both["usd"] == 2 * paid["usd"]
    assert bf._apply(db.conn, "w", report, DAY, bf._task(db.conn, "t")) == "kept"


def test_message_consumed_by_result_is_not_added_and_a_growing_one_counts_once(db):
    task(db, "t")
    changed = assistant("two")
    changed["message"]["usage"]["output_tokens"] = 22
    lease(db, "t", "claude_code", assistant("one"), CLAUDE_REPORT, assistant("one"),
          assistant("two"), changed)
    finish(db)
    row = db.one("SELECT input_tokens i,output_tokens o,cache_read r,cache_write w,tokens n FROM task_tokens")
    # The closed call once, plus the largest report of the interrupted one.
    assert tuple(row.values() if isinstance(row, dict) else row) == (200, 42, 160, 100, 502)
    assert sum(p["counts"][-1] for p in result(db)) == 502


def test_only_exact_nonwrite_balance_preserves_the_original_quote():
    from server.usage_backfill import _preserve_nonwrites
    old = [dict(model=CLAUDE, day=DAY, tokens=[100, 20, 80, 0, 0], quote={"input": "1"})]
    calls = [dict(model=CLAUDE, day=DAY, tokens=[100, 20, 80, 30, 20], context_tokens=230)]
    assert not _preserve_nonwrites(old, [dict(calls[0], day="2026-11-29")])
    assert not _preserve_nonwrites(old, calls + calls)
    assert _preserve_nonwrites(old, calls)
    assert calls[0] == old[0] and calls[1]["tokens"] == [0, 0, 0, 30, 20]
    assert calls[1]["receipt_context"] == 230


def test_versioned_recovery_is_read_only_until_publication_and_resumes(db, feed):
    import json
    from server import usage_maintenance, usage_receipts, usage_rebuild
    feed.quote_for_usage = lambda *args, **kwargs: feed.price_for(*args)
    for key in ("first", "second", "untouched"):
        task(db, key)
        db.run("UPDATE tasks SET adapter='claude_code',leased_at=? WHERE id=?", DAY, key)
        lease(db, key, "claude_code", CLAUDE_REPORT)
        finish(db, key)
    raw = json.dumps(dict(adapter="claude_code", entries=[], incomplete=True, reason="no_usage"))
    db.run("""UPDATE usage_usd SET evidence=?,amount=NULL,evidence_key=NULL,incomplete=1,
           reason='no_usage',pending=0 WHERE task_id!='untouched'""", raw)
    db.run("DELETE FROM usage_receipt_pass")
    usage_receipts.install(db.conn)
    with usage_maintenance.connection(db.path) as conn:
        assert usage_rebuild.progress(conn) < 100
        assert usage_receipts.step(conn, 1)
        assert 0 < usage_receipts.progress(conn) < 100
    usage_receipts.install(db.conn)
    with usage_maintenance.connection(db.path) as conn:
        while usage_receipts.step(conn, 1):
            pass
        assert usage_receipts.progress(conn) == 100
        assert not usage_receipts.step(conn, 1)
    for key in ("first", "second", "untouched"):
        assert result(db, key)[0]["usd"] == Decimal("0.000557")
    assert db.one("SELECT count(*) n FROM usage_late_postings")["n"] == 2


def test_repair_rejects_cross_lease_and_frozen_amount_changes(db):
    from server import usage_receipts, usage_maintenance
    task(db, "t")
    lease(db, "t", "claude_code", CLAUDE_REPORT)
    finish(db)
    db.run("UPDATE usage_usd SET amount='42',incomplete=1,reason='no_usage'")
    db.run("DELETE FROM usage_receipt_pass")
    usage_receipts.install(db.conn)
    with usage_maintenance.connection(db.path) as conn:
        assert usage_receipts.step(conn, 1)
    assert db.one("SELECT amount FROM usage_usd")["amount"] == "42"
    event = dict(executor_lease=2, ts=DAY)
    meter = usage_costs.Meter("claude_code", 1, DAY)
    meter.observe(event, CLAUDE_REPORT)
    assert not meter.entries


def test_verified_endpoint_only_unlocks_the_nonwrite_balance(db, feed):
    import json
    from server import usage_receipts, usage_maintenance
    feed.quote_for_usage = lambda *args, **kwargs: feed.price_for(*args)
    for key, output in (("exact", 40), ("short", 39)):
        task(db, key)
        db.run("UPDATE tasks SET adapter='claude_code',leased_at=? WHERE id=?", DAY, key)
        summary = dict(zip(usage_costs._MODEL_FIELDS, [200, output, 160, 100]))
        lease(db, key, "claude_code", dict(CLAUDE_REPORT, modelUsage={CLAUDE: summary}))
        finish(db, key)
        db.run("""UPDATE task_tokens SET input_tokens=200, output_tokens=40,
                cache_read=160,cache_write=100,tokens=500 WHERE task_id=?""", key)
        db.run("""UPDATE usage_usd SET amount=NULL,evidence=?,incomplete=1,reason='no_model',
               evidence_key=NULL WHERE task_id=?""", json.dumps(dict(adapter="claude_code",
                                                                    entries=[], incomplete=True)), key)
    db.run("DELETE FROM usage_receipt_pass")
    usage_receipts.install(db.conn)
    with usage_maintenance.connection(db.path) as conn:
        while usage_receipts.step(conn, 2):
            pass
    exact, gap = result(db, "exact")
    assert exact["counts"] == [200, 160, 50, 40, 450]
    assert gap["reason"] == "ttl" and gap["counts"][-1] == 50
    short, gap = result(db, "short")
    assert short["counts"][-1] == gap["counts"][-1] == 250 and gap["reason"] == "no_model"


def test_activity_survives_pruned_output_and_suppresses_free_status(db):
    from server import usage_backfill
    task(db, "t")
    db.run("UPDATE tasks SET status='failed',last_agent_output_at=? WHERE id='t'", DAY)
    lease(db, "t", "codex")
    db.event("t", "failed", {})
    usage_backfill.mark_no_execution(db.conn, "t", 0, "codex", "session_empty")
    row = db.one("SELECT lines FROM usage_ledger")
    assert "no_charge" not in row["lines"] and "no_usage" in row["lines"]


def test_task_poll_keeps_order_and_limit_on_equal_timestamps(db):
    import asyncio
    from server import app
    for key in ("a", "b", "c"):
        task(db, key)
    db.run("UPDATE tasks SET created_at=?", DAY)
    items = asyncio.run(app.list_tasks(limit=2))["tasks"]
    assert [r["id"] for r in items] == ["c", "b"]
    items = asyncio.run(app.list_tasks(status="succeeded", limit=1))["tasks"]
    assert [r["id"] for r in items] == ["c"]


def test_free_retry_does_not_reopen_a_paid_final_lease(db):
    from server import usage_report
    task(db, "t")
    lease(db, "t", "codex")
    db.event("t", "prep", {"error": "PREP_TIMEOUT"})
    db.event("t", "requeued", {"reason": "PREP_TIMEOUT"})
    lease(db, "t", "claude_code", CLAUDE_REPORT)
    finish(db)
    query = usage_report.Query(DAY, DAY, DAY, usage_report.Scope(None, None), {"rates": {"claude": 100}}, {})
    total = usage_report.report(db, query)["total"]
    assert total["orders"] == total["posted_orders"] == 1
    assert not total["unposted_orders"] and not total["no_charge_orders"]
    assert Decimal(total["confirmed_usd"]) == Decimal("0.000557")


def test_message_without_duration_keeps_only_unmatched_writes_pending(db, feed):
    from server import usage_backfill as bf
    feed.quote_for_usage = lambda *args, **kwargs: feed.price_for(*args)
    task(db, "t")
    db.run("UPDATE tasks SET adapter='claude_code',leased_at=? WHERE id='t'", DAY)
    msg = assistant("partial")
    del msg["message"]["usage"]["cache_creation"]
    eid = lease(db, "t", "claude_code", msg, msg, {"type": "result", "usage": {}})
    finish(db)
    paid, gap = result(db)
    assert paid["counts"][-1] == 200 and gap["counts"][-1] == 50 and gap["reason"] == "ttl"
    day = dict(day=DAY, model=CLAUDE, input_tokens=200, output_tokens=40, cache_read=160,
               cache_write_5m=60, cache_write_1h=40, requests=[[100, 20, 80, 30, 20]] * 2)
    report = dict(part=0, executor_lease=eid, adapter="claude_code", task_id="t", status="ok",
                  models=[CLAUDE], days=[day])
    assert bf._apply(db.conn, "w", report, DAY, bf._task(db.conn, "t")) == "priced"
    final, = result(db)
    assert final["usd"] == Decimal("0.001114") and final["counts"][-1] == 500
    rollup = dict(zip(usage_costs._MODEL_FIELDS, [100, 20, 80, 50]))
    assert usage_costs._claude_turn(dict(usage={}, modelUsage={CLAUDE: rollup}), set(), {}) == (None, False)
