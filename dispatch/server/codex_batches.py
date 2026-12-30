"""Transactional receipts for Codex metering. Lease IDs are scheduler event IDs."""
import hashlib
import json

from common import codex_reporting as wire


def install(conn):
    # Sequence zero records an unresolved delivery, never a worker batch.
    conn.execute("""CREATE TABLE IF NOT EXISTS codex_usage_batches(
        lease INTEGER, seq INTEGER, event_ids TEXT NOT NULL, digest TEXT,
        PRIMARY KEY(lease,seq)) WITHOUT ROWID""")


def uncertain(db, lease):
    db.run("INSERT OR IGNORE INTO codex_usage_batches VALUES(?,0,'[]',NULL)", lease)


def digest(items):
    clean = wire.batch_items(items)
    if clean:
        return hashlib.sha256(json.dumps(clean, sort_keys=True).encode()).hexdigest()


def duplicate(db, lease, seq, signature):
    row = db.one("SELECT digest FROM codex_usage_batches WHERE lease=? AND seq=?", lease, seq)
    if not row:
        return False
    if signature is None or row["digest"] != signature:
        uncertain(db, lease)
    return True


def record(db, lease, seq, event_ids, signature):
    db.run("INSERT INTO codex_usage_batches VALUES(?,?,?,?)", lease, seq, json.dumps(event_ids), signature)


def recover(db, task_id, lease, last_sent, report, append, more=None):
    """Called under the same write transaction as settlement and normal /events."""
    if last_sent is not None:
        if not wire.valid_batch(last_sent):
            uncertain(db, lease)
            return
        if report is None:
            # Normal delivery needs no replay data. Positive sequence numbers
            # are unique per lease, so count and maximum prove continuity.
            row = db.one("""SELECT COUNT(*) n, MAX(seq) last FROM codex_usage_batches
                            WHERE lease=? AND seq>0""", lease)
            if row["n"] != last_sent or row["last"] != last_sent:
                uncertain(db, lease)
            return
        if not isinstance(report, dict) or report.get("last") != last_sent or "version" not in report:
            uncertain(db, lease)
            return
    stored = db.all("SELECT seq,event_ids FROM codex_usage_batches WHERE lease=? AND seq>0", lease)
    arrived = {r["id"] for r in db.all("""SELECT id FROM events WHERE task_id=? AND id>? AND kind='stdout'
        AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.type') IN (?,?,?) END""",
        task_id, lease, *wire.METER_EVENTS)}
    if "version" not in report:
        # Old suffixes have no identity. Only an entirely empty lease stream
        # can prove that no element of such a suffix has already arrived.
        legacy = wire.recovery_report(report.get("after"), report.get("items"))
        if not stored and not arrived and legacy and legacy["after"] == 0:
            append(None, legacy["items"])
        else:
            uncertain(db, lease)
        return
    delivery = wire.read_delivery(report, more)
    if not delivery or arrived != {eid for row in stored for eid in json.loads(row["event_ids"])}:
        # Includes a rolling upgrade with unnumbered packets already on disk.
        uncertain(db, lease)
        return
    last, batches = delivery
    present = {r["seq"] for r in stored}
    if max(present, default=0) > last:
        uncertain(db, lease)
        return
    for seq, items in sorted(batches.items()):
        if seq in present:
            duplicate(db, lease, seq, digest(items))
        else:
            append(seq, items)
            present.add(seq)
    if len(present) != last:
        uncertain(db, lease)


def observe(conn, meter, events):
    """Reassemble responses and rollups by sender order, including late receipts."""
    rows = conn.execute("""SELECT seq,event_ids FROM codex_usage_batches
                           WHERE lease=? ORDER BY seq""", (meter.lease,)).fetchall()
    if not rows:
        for event, obj in events:
            meter.observe(event, obj)
        return
    batches = [(row["seq"], json.loads(row["event_ids"])) for row in rows]
    pending = {event["id"]: (event, obj) for event, obj in events}
    if pending.keys() - {eid for _, ids in batches for eid in ids}:
        # Unnumbered evidence from an older worker/server cannot participate
        # in reordering. Preserve its original stream and flag the uncertainty.
        meter.delivery_gap()
        for event, obj in events:
            meter.observe(event, obj)
        return
    previous = 0
    for seq, ids in batches:
        if seq == 0:
            meter.delivery_gap()
            continue
        if seq != previous + 1:
            meter.delivery_gap()
        previous = seq
        for event_id in ids:
            item = pending.pop(event_id, None)
            if item is None:
                meter.delivery_gap()
            else:
                meter.observe(*item)
