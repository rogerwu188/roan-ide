"""The main site's database (2026-12-25: 991 MB). Waiting receipts get rarer and are dropped after 3 days, and so are the
last output lines of an order."""
import json

from test_case_45_receipts import events, runtime, submit   # noqa: F401

DAY = 86400


def waits(s, tid):
    return [json.loads(r["payload"])["waited_s"] for r in s.db.all(
        "SELECT payload FROM receipts WHERE task_id=? AND type='waiting' ORDER BY seq", tid)]


def test_waiting_receipts_get_rarer(runtime):   # noqa: F811
    s, c, a, b, advance = runtime
    order = submit(c, a)["id"]
    message = submit(c, a, kind="inbox", target="nobody")["id"]
    for _ in range(4 * DAY // 300):
        advance(300)
        s.reap_waiting()
    minutes = [w // 60 for w in waits(s, order)]
    assert minutes[:7] == [5, 10, 20, 40, 80, 160, 320] and all(y - x == 360 for x, y in zip(minutes[7:], minutes[8:]))
    assert waits(s, message)[:9] == waits(s, order)[:7] + [x * 60 for x in (640, 1280)] and len(waits(s, message)) <= 13
    # put back into the queue: it starts anew
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(), order)
    s.receipts.write(s.db, s.get_task(order), s.now(), "retry", {})
    n = len(waits(s, order))
    for _ in range(4):
        advance(300)
        s.reap_waiting()
    assert waits(s, order)[n:] == [300, 600, 1200]


def test_old_waiting_receipts_go(runtime):   # noqa: F811
    s, c, a, b, advance = runtime
    s.db.run("CREATE INDEX receipts_recent ON receipts(task_id,ts)")   # made by an older version
    order, other = s.get_task(submit(c, a)["id"]), s.get_task(submit(c, b)["id"])
    for _ in range(1200):
        s.receipts.write(s.db, order, s.now(), "waiting", {"waited_s": 1})
    s.receipts.write(s.db, order, s.now(), "started", {})
    theirs = s.db.one("SELECT max(seq) n FROM receipts")["n"] + 1
    s.receipts.write(s.db, other, s.now(), "waiting", {"waited_s": 1})
    middle = events(c, a, limit=600)[-1]["seq"]
    advance(3 * DAY + 60)
    s.receipts.write(s.db, order, s.now(), "waiting", {"waited_s": 2})
    rounds = 0
    while not s.receipts.prune(s.db, s.now(-3 * DAY)):
        rounds += 1
    assert rounds == 3 and s.receipts.prune(s.db, s.now(-3 * DAY))
    assert [r["type"] for r in events(c, a, since="0")] == ["accepted", "started", "waiting"]
    assert not s.db.one("SELECT 1 FROM sqlite_master WHERE name='receipts_recent'")
    # a client that had read up to one of the dropped rows goes on from there
    ack = lambda who, seq: c.post("/v1/events/ack", headers=who, json={"seq": seq})   # noqa: E731
    assert ack(a, middle).is_success and [r["type"] for r in events(c, a)] == ["started", "waiting"]
    assert ack(a, 10 ** 9).status_code == 400 and ack(b, theirs).is_success and ack(b, theirs + 1).status_code == 400
    # after a restart it looks through what is left, and drops nothing more
    s.db.receipts_pruned = 0
    n = s.db.one("SELECT count(*) n FROM receipts")["n"]
    while not s.receipts.prune(s.db, s.now(-3 * DAY)):
        pass
    assert s.db.one("SELECT count(*) n FROM receipts")["n"] == n


def test_last_lines_go_after_three_days(runtime):   # noqa: F811
    s, c, a, b, advance = runtime
    ids = {}
    for name, days, counted in (("new", .5, 1), ("two", 2, 1), ("old", 4, 1), ("uncounted", 4, 0)):
        tid = ids[name] = submit(c, a)["id"]
        s.db.run("UPDATE tasks SET status='succeeded',adapter='codex',finished_at=? WHERE id=?", s.now(-days * DAY), tid)
        for i in range(50):
            s.db.event(tid, "stdout", {"text": f"line {i}"})
        s.db.event(tid, "commit", {"commit_sha": "a" * 40})
        if counted:
            cols = [r["name"] for r in s.db.all("PRAGMA table_info(task_tokens)") if r["notnull"] and r["dflt_value"] is None and r["name"] != "task_id"]
            s.db.run(f"INSERT INTO task_tokens(task_id{''.join(',' + x for x in cols)}) VALUES(?{',0' * len(cols)})", tid)
    assert set(s.prune_candidates()) == {ids["two"], ids["old"]}
    s.prune_events()
    left = {name: s.db.one("SELECT count(*) n FROM events WHERE task_id=? AND kind='stdout'", tid)["n"] for name, tid in ids.items()}
    assert left == {"new": 50, "two": 30, "old": 0, "uncounted": 50}
    assert all(s.db.one("SELECT 1 FROM events WHERE task_id=? AND kind='commit'", tid) for tid in ids.values())
    assert not s.prune_candidates()
