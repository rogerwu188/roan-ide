"""an earlier change. Synthetic stored events and live batches, no worker or CLI required."""
import json
import sqlite3

import pytest

from server import run_models as models, token_usage as usage

DAY = "2026-12-19"
INIT = {"type": "gemini.init", "model": "gemini-3-pro-preview"}
TURN = {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 12,
                                           "cached_input_tokens": 60}}


class Store:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE tasks(id PRIMARY KEY,kind,project,finished_at,worker_id,adapter,result,run_models);
            CREATE TABLE events(id INTEGER PRIMARY KEY,task_id,kind,payload);
            CREATE TABLE workers(id,host);
            CREATE TABLE worker_meta(worker_id,host);
        """)
        usage.install(self.conn)
        self.run("INSERT INTO tasks VALUES('t','run','p',?,'w','gemini',?,NULL)", DAY, json.dumps({"result": TURN}))
        self.task = dict(self.all("SELECT * FROM tasks")[0], started_at=DAY, leased_at="last", status="succeeded")

    def run(self, sql, *args):
        return self.conn.execute(sql, args)

    def all(self, sql, *args):
        return self.run(sql, *args).fetchall()

    def event(self, obj, kind="stdout"):
        return self.run("INSERT INTO events VALUES(NULL,'t',?,?)", kind, json.dumps(obj)).lastrowid

    def lease(self, adapter="gemini", worker="w"):
        eid = self.event(dict(adapter=adapter, worker_id=worker), "leased")
        self.run("INSERT INTO token_leases VALUES(?,?,'subscription')", eid, worker)

    def summary(self):
        usage.record(self.conn, "t", DAY)
        return usage.task_summary(self.conn, self.task)


@pytest.fixture
def db():
    store = Store()
    yield store
    store.conn.close()


@pytest.mark.parametrize("bad", [None, [], "gemini-", "gemini-x y", "gpt-5", "gemini-../x",
                                 "gemini-x\n", "gemini-" + "x"*74])
def test_model_source(bad):
    for obj in (dict(INIT, model=bad), dict(INIT, type="init"), dict(INIT, type="thread.started"),
                dict(TURN, model=INIT["model"]), {"text": json.dumps(INIT)}, {"message": INIT}):
        assert models.models_in("gemini", obj) == ([], [])
    for adapter in ("codex", "claude_code", None):
        assert models.models_in(adapter, INIT) == ([], [])


def test_backfill_and_live(db):
    db.event(INIT)
    db.lease("codex", "a")
    db.event({"type": "thread.started", "model": "gpt-test"})
    db.event(INIT)
    db.event({}, "requeued")
    db.lease()
    db.event(INIT, "stderr")
    db.event({"text": json.dumps(INIT)})
    models.ensure(db, db.task)
    assert models.view(db.task)["state"] == "unreported"
    db.event(INIT)
    models.on_events(db, db.task, [dict(kind="stdout", payload=INIT)]*2)
    view = models.view(db.task)
    assert view["current"] == 1 and view["models"] == [INIT["model"]]
    # This legacy Codex attempt has a model name but no structured execution report.
    assert view["attempts"][0] == {
        "adapter": "codex", "models": ["gpt-test"], "confirmation": "unreported",
        "reasoning_effort": None, "effort_state": "unreported",
        "reported": [], "configured": [], "requested": [],
    }
    assert models.view(dict(db.task, worker_id="other"))["state"] == "unreported"
    assert models.view(dict(db.task, leased_at="new"))["models"] == []
    assert models.view(dict(db.task, status="queued"))["state"] == "pending"
    assert models.view(dict(db.task, run_models=db.all("SELECT run_models FROM tasks")[0][0])) == view
    assert models.view(dict(db.task, run_models=json.dumps(models.backfill(db, db.task)))) == view


@pytest.mark.parametrize("close", ["requeued", "lease_returned"])
def test_boundaries_and_retries(db, close):
    db.event(TURN)
    db.lease("claude_code", "a")
    db.event({"type": "result", "usage": dict(input_tokens=10, cache_read_input_tokens=10,
                                             cache_creation_input_tokens=5, output_tokens=5)})
    db.lease(worker="b")
    db.event({}, close)
    db.event(TURN)
    db.event(INIT)
    db.lease("codex", "c")
    db.event(TURN)
    db.lease()
    db.event(TURN, "stderr")
    db.event(dict(TURN, type="result"))
    db.event(TURN)
    db.event(dict(TURN, turn_id="second", usage=dict(TURN["usage"], cache_creation_input_tokens=50,
                                  cache_read_input_tokens=60, total_tokens=999)))
    assert all(not e["models"] for e in models.backfill(db, db.task))
    out = db.summary()
    assert db.summary() == out
    assert [p["reported"] for p in out["attempts"]] == [True, False, True, True]
    assert out["state"] == "partial"
    assert (out["input_tokens"], out["output_tokens"], out["total_tokens"]) == (325, 41, 366)
    assert out["cache_hit_rate"] == round(190/325, 4)
    assert out["attempts"][-1]["cache_hit_rate"] == 0.6
    assert out["attempts"][-1]["cache_write_tokens"] is None
    report = usage.report(db.conn, "1", [], DAY, 1)
    p, = report["projects"]
    assert (p["tasks"], p["gemini"], p["gpt"], p["claude"], p["relay"]) == (1, 224, 112, 30, 0)
    assert report["daily"][DAY] == 366


def test_no_lease_or_result_fallback(db):
    db.event(TURN)
    assert db.summary()["state"] == "unreported"


@pytest.mark.parametrize("bad", [True, -1, 1.5, "3", 2**60, float("inf"), [], {}])
def test_bad_counters(db, bad):
    db.lease()
    for k in TURN["usage"]:
        event = dict(TURN, usage={**TURN["usage"], k: bad})
        assert usage.tokens_from_event(event) == 0
        if k == "input_tokens":
            # A bad input counter is unknown, not zero or a fabricated total: known output/cache stay.
            assert usage.counts(event, "gemini") == (None, 12, 60, None, None)
        else:
            assert usage.counts(event, "gemini") is None
        db.event(event)
    for u in (None, {}, {"total_tokens": 40}, {"input_tokens": 4}, dict(TURN["usage"], cached_input_tokens=101)):
        assert usage.counts(dict(TURN, usage=u), "gemini") is None
        db.event(dict(TURN, usage=u))
    db.event({"usage": TURN["usage"]})
    out = db.summary()
    assert (out["state"], out["input_tokens"], out["output_tokens"], out["cache_read_tokens"],
            out["total_tokens"], out["cache_hit_rate"]) == ("partial", None, 12, 60, None, None)
    assert out["attempts"][0]["cache_hit_rate"] is None


def test_unknown_input_is_not_zero_and_real_zero_counts(db):
    from adapters.gemini import turn_usage
    # Missing or invalid input_tokens with cache 4 and output 2: unknown input is preserved, cache stays known.
    for raw in ({"cache_read_tokens": 4, "output_tokens": 2},
                {"input_tokens": "bad", "cache_read_tokens": 4, "output_tokens": 2},
                {"input_tokens": True, "cache_read_tokens": 4, "output_tokens": 2}):
        emitted = {"type": "turn.completed", "usage": turn_usage(raw)}
        assert "input_tokens" not in emitted["usage"] and emitted["usage"]["cached_input_tokens"] == 4
        assert usage.counts(emitted, "gemini") == (None, 2, 4, None, None)
        assert usage.tokens_from_event(emitted) == 0
    # The same chain with a real input_tokens=0 is a complete count: input inclusive 0+4, total 6, hit 100%.
    zero_raw = {"input_tokens": 0, "cache_read_tokens": 4, "output_tokens": 2}
    zero = {"type": "turn.completed", "usage": turn_usage(zero_raw)}
    assert zero["usage"] == {"input_tokens": 4, "output_tokens": 2, "cached_input_tokens": 4}
    assert usage.counts(zero, "gemini") == (4, 2, 4, None, 6)
    assert usage.tokens_from_event(zero) == 6

    db.lease()
    db.event({"type": "turn.completed", "usage": turn_usage({"cache_read_tokens": 4, "output_tokens": 2})})
    out = db.summary()
    assert (out["state"], out["input_tokens"], out["output_tokens"], out["cache_read_tokens"],
            out["cache_write_tokens"], out["total_tokens"], out["cache_hit_rate"]) == (
        "partial", None, 2, 4, None, None, None)
    assert out["attempts"] == [{"adapter": "gemini", "reported": True, "input_tokens": None,
                                "output_tokens": 2, "cache_read_tokens": 4, "cache_write_tokens": None,
                                "cache_hit_rate": None}]
    report = usage.report(db.conn, "1", [], DAY, 1)
    p, = report["projects"]
    assert (p["tasks"], p["missing"], p["gemini"], p["details"][0]["tokens"]) == (1, 1, 0, None)
    # Historical backfill never turns an unknown total into a number.
    assert list(usage.historical_totals(db.conn)) == []

    other = Store()
    try:
        other.lease()
        other.event(dict(TURN, turn_id="zero", usage=turn_usage(zero_raw)))
        out = other.summary()
        assert (out["state"], out["input_tokens"], out["output_tokens"], out["cache_read_tokens"],
                out["total_tokens"], out["cache_hit_rate"]) == ("reported", 4, 2, 4, 6, 1.0)
    finally:
        other.conn.close()


def test_zero_and_missing_cache(db):
    db.lease()
    db.event(dict(TURN, usage=dict(input_tokens=0, output_tokens=0)))
    out = db.summary()
    assert out["state"] == "reported" and out["total_tokens"] == 0
    assert out["cache_hit_rate"] is out["cache_read_tokens"] is None


def test_already_stored_history(db):
    db.run("INSERT INTO task_tokens VALUES('t',0,'p',?,'w','gemini',NULL,100,12,60,NULL,112,1,NULL)", DAY)
    db.event(TURN)
    out = db.summary()
    assert out["input_tokens"] == 100 and out["cache_hit_rate"] == 0.6
    assert out["total_tokens"] == usage.tokens_from_event(TURN) == 112


def test_overflow_cannot_break_completion(db):
    db.lease()
    for i in range(10):
        db.event(dict(TURN, turn_id=str(i), usage=dict(input_tokens=2**60-1, output_tokens=1)))
    assert db.summary()["state"] == "unreported"


def test_missing_cache_does_not_dilute_rate(db):
    db.lease()
    db.event(TURN)
    db.event(dict(TURN, turn_id="second", usage=dict(input_tokens=100, output_tokens=5)))
    out = db.summary()
    assert out["total_tokens"] == 217 and out["cache_hit_rate"] is None


def test_malformed_lease_closes_previous(db):
    db.lease()
    db.event({"worker_id": "w"}, "leased")
    db.event(TURN)
    db.event(INIT)
    assert db.summary()["state"] == "unreported"
    assert not any(e["models"] for e in models.backfill(db, db.task))


def test_live_first_event_and_invalid_history(db):
    db.task["run_models"] = json.dumps([None, dict(adapter="gemini", worker_id="w", lease="last",
                                                  models=None, usage=["gemini-configured"])])
    assert models.view(db.task)["models"] == []
    models.on_events(db, db.task, [dict(kind="stdout", payload=INIT)])
    assert models.view(db.task)["models"] == [INIT["model"]]


def test_replay_and_lease_authority(db):
    db.event({"worker_id": "w", "adapter": "gemini"}, "leased")  # no scheduler snapshot
    db.event(INIT)
    db.event(TURN)
    db.lease()
    db.event(dict(TURN, role="tool"))
    db.event(dict(INIT, role="tool"))
    db.event(TURN)
    db.event(TURN)
    db.event(dict(TURN, turn_id="next"))
    db.event(dict(TURN, turn_id="next"))
    db.event({}, "succeeded")
    db.event(dict(TURN, turn_id="after"))
    db.event(INIT)
    assert not any(e["models"] for e in models.backfill(db, db.task))
    assert db.summary()["total_tokens"] == 224
    assert list(usage.historical_totals(db.conn)) == [("p", "w", "gemini", 224)]


def test_replay_keys_scoped_to_each_lease(db):
    for wid in ("one", "w"):
        db.lease(worker=wid)
        db.event(TURN)
        db.event(TURN)
        if wid == "one":
            db.event({}, "requeued")
            db.event(dict(TURN, turn_id="late"))
    assert db.summary()["total_tokens"] == 224
    assert list(usage.historical_totals(db.conn)) == [("p", "one", "gemini", 112), ("p", "w", "gemini", 112)]


def test_mixed_turns_unknown_total_never_looks_complete(db):
    """an earlier change review: a known Gemini turn followed by a turn with a missing input in the same lease keeps
    the known components (output/cache) but leaves input, total and hit rate unknown and says partial;
    stored counters and historical backfill agree instead of reporting 112 / 64% as if complete."""
    db.lease()
    db.event(dict(TURN, turn_id="first"))
    db.event({"type": "turn.completed", "turn_id": "second",
              "usage": {"output_tokens": 2, "cached_input_tokens": 4}})
    out = db.summary()
    assert out["state"] == "partial"
    assert (out["input_tokens"], out["output_tokens"], out["cache_read_tokens"], out["cache_write_tokens"],
            out["total_tokens"], out["cache_hit_rate"]) == (None, 14, 64, None, None, None)
    assert out["attempts"] == [{"adapter": "gemini", "reported": True, "input_tokens": None,
                                "output_tokens": 14, "cache_read_tokens": 64, "cache_write_tokens": None,
                                "cache_hit_rate": None}]
    row, = db.all("SELECT input_tokens,output_tokens,cache_read,cache_write,tokens FROM task_tokens")
    assert tuple(row) == (None, 14, 64, None, None)
    report = usage.report(db.conn, "1", [], DAY, 1)
    p, = report["projects"]
    assert (p["tasks"], p["missing"], p["gemini"], p["details"][0]["tokens"]) == (1, 1, 0, None)
    assert report["daily"][DAY] == 0
    assert list(usage.historical_totals(db.conn)) == []
    # The unknown-first order behaves the same.
    other = Store()
    try:
        other.lease()
        other.event({"type": "turn.completed", "turn_id": "missing",
                     "usage": {"output_tokens": 2, "cached_input_tokens": 4}})
        other.event(dict(TURN, turn_id="later"))
        o = other.summary()
        assert (o["state"], o["input_tokens"], o["output_tokens"], o["cache_read_tokens"],
                o["total_tokens"], o["cache_hit_rate"]) == ("partial", None, 14, 64, None, None)
        assert list(usage.historical_totals(other.conn)) == []
    finally:
        other.conn.close()


def test_codex_and_claude_keep_original_event_totals(db):
    """an earlier change review: Gemini's paired input/output validation must not change Codex/Claude sums."""
    codex = {"type": "turn.completed", "usage": {"input_tokens": 9}}
    assert usage.counts(codex, "codex") == (9, None, None, None, 9)
    assert usage.tokens_from_event(codex) == 9
    assert usage.tokens_from_event(codex, "codex") == 9
    claude = {"type": "result", "usage": {"input_tokens": 4, "cache_creation_input_tokens": 100,
                                          "cache_read_input_tokens": 1000, "output_tokens": 50}}
    assert usage.counts(claude, "claude_code") == (4, 50, 1000, 100, 1154)
    assert usage.tokens_from_event(claude) == 1154
    assert usage.tokens_from_event({"type": "turn.completed", "usage": {
        "input_tokens": 2000, "cached_input_tokens": 1500, "output_tokens": 7}}, "codex") == 2007
    other = Store()
    try:
        other.lease("codex", "w")
        other.event(codex)
        out = other.summary()
        assert (out["state"], out["input_tokens"], out["output_tokens"], out["total_tokens"]) == (
            "partial", 9, None, 9)
    finally:
        other.conn.close()
