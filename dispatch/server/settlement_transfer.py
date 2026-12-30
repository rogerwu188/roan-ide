"""Opt-in Unix relay for frozen mirror events. No poller or policy installed here."""
import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from decimal import Decimal, localcontext

from common import config
from server import mirror_storage, settlement_evidence as evidence, site_models, site_relay
from server import site_identity as sites

LIMIT = 64
MAX_PERIODS = 1024
MIRROR = """
CREATE TABLE IF NOT EXISTS settlement_delivery(
    owner TEXT, event TEXT, attempted INTEGER NOT NULL, review TEXT,
    PRIMARY KEY(owner,event)) WITHOUT ROWID;
"""
# Put the disjoint windows first with CROSS JOIN so SQLite seeks by
# (owner,usage time) for each window instead of walking the site's entire history.
IN_WINDOW = "{column}>=json_extract(w.value,'$[0]') AND {column}<json_extract(w.value,'$[1]')"


def _digest(key, data):
    # Detect crossed deployments, stale acknowledgements and different replays.
    # Authentication is provided by the caller's transport.
    raw = json.dumps([key, data], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _windows(periods, through, *, wire=False):
    result = []
    for period in periods:
        if wire and type(period) is not list:
            raise ValueError
        start, end = period
        if end is None and not wire:
            end = through + 1
        if (type(start) is not int or type(end) is not int or not 0 < start < end <= through + 1
                or (result and result[-1][1] > start) or len(result) == MAX_PERIODS):
            raise ValueError
        result.append([start, end])
    return result


def _local(db, primary, site):
    if not site or site.name == "main" or sites.local_site(primary) != site:
        raise PermissionError
    origin = db.conn.execute("SELECT owner FROM internal_origin WHERE primary_site=0").fetchone()
    if not origin or origin[0] != site_models.owner(site):
        raise PermissionError


def _request(db, primary, site, **fields):
    _local(db, primary, site)
    reply = site_relay._exchange(dict(op=site_relay.SETTLEMENT_EVENTS, **fields), 65536, wait=5)
    _local(db, primary, site)
    keys = {"batch", "accepted"} if fields else {"through", "periods", "timing"}
    if (type(reply) is not dict or reply.keys() != keys | {"site", "hostname", "instance"}
            or sites.Site(reply["site"], reply["hostname"], reply["instance"]) != site):
        raise ValueError
    return reply


def _remember(conn, key, event, attempted, review):
    # A racing failure cannot un-acknowledge a committed delivery.
    conn.execute("""INSERT INTO settlement_delivery VALUES(?,?,?,?)
        ON CONFLICT(owner,event) DO UPDATE SET attempted=excluded.attempted,review=excluded.review
        WHERE settlement_delivery.review IS NOT NULL""", (key, event, attempted, review))


def send_once(db, primary):
    """Explicit mirror call, no socket IO under a transaction. None means retry."""
    conn, site = db.conn, db.settlement_site
    if conn._transaction_owner == threading.get_ident():
        raise RuntimeError("cannot relay inside a transaction")
    try:
        sent = time.time_ns()
        grant = _request(db, primary, site)
        through = grant["through"]
        if (type(grant["timing"]) is not int or grant["timing"] != 2
                or type(through) is not int or (not config.self_managed() and not sent <= through <= time.time_ns())
                or type(grant["periods"]) is not list):
            raise ValueError
        periods = _windows(grant["periods"], through, wire=True)
        if not periods:
            return 0
        key = site_models.owner(site)
        with conn.transaction():
            conn.executescript(MIRROR)
            # Missing times have no window to seek. Record a bounded batch
            # for review without touching the journal or displacing valid work.
            conn.execute(f"""INSERT OR IGNORE INTO settlement_delivery
                SELECT e.owner,e.event,?,'usage_time' FROM internal_events e
                WHERE e.owner=? AND e.used_stamp IS NULL 
                  AND NOT EXISTS (SELECT 1 FROM settlement_delivery d WHERE d.owner=e.owner AND d.event=e.event)
                LIMIT ?""", (sent, key, LIMIT))
        rows, invalid = [], []
        # Units vary in size. Account for the JSON envelope, separators and
        # final newline used by site_relay._exchange before sending a batch.
        envelope = dict(op=site_relay.SETTLEMENT_EVENTS, batch="0"*64, rows=[])
        capacity = site_relay.SETTLEMENT_FRAME_LIMIT - len(json.dumps(envelope)) - 1
        remaining = capacity
        # Include low ids frozen late. Rotate rejected events behind fresh work.
        with conn.reading() as reader:
            candidates = reader.execute(f"""SELECT e.event,e.stamp,e.used_stamp,e.time_key,e.day,e.family,
                    e.model,e.proof,e.task,e.part,
                    e.official,e.covered,
                    CASE WHEN e.task IS NOT NULL THEN 'task' WHEN e.bucket IS NOT NULL THEN 'api' END AS kind
                FROM json_each(?) w CROSS JOIN internal_events e ON {IN_WINDOW.format(column="e.used_stamp")}
                LEFT JOIN settlement_delivery d ON d.owner=e.owner AND d.event=e.event
                WHERE e.owner=? 
                  AND e.stamp<=? AND (d.event IS NULL OR d.review IS NOT NULL)
                ORDER BY d.attempted,e.id LIMIT ?""", (json.dumps(periods), key, through, LIMIT)).fetchall()
            for row in candidates:
                try:
                    item = evidence.project(row, reader=reader, public=True)
                    if evidence.usage_time(key, item, through) is None:
                        invalid.append((row["event"], "usage_time"))
                        continue
                    size = len(json.dumps(item))
                    if size > capacity:
                        raise ValueError
                    if rows:
                        size += 2
                    if size > remaining:
                        break
                    rows.append(item)
                    remaining -= size
                except evidence.INVALID:
                    invalid.append((row["event"], "proof"))
        if invalid:
            with conn.transaction():
                for event, issue in invalid:
                    _remember(conn, key, event, sent, issue)
        if not rows:
            return 0
        batch = _digest(key, rows)
        reply = _request(db, primary, site, batch=batch, rows=rows)
        accepted = reply["accepted"]
        if (reply["batch"] != batch or type(accepted) is not list or len(set(accepted)) != len(accepted)
                or not set(accepted) <= {r["event"] for r in rows}):
            raise ValueError
        with conn.transaction():
            _local(db, primary, site)
            for row in rows:
                event = row["event"]
                _remember(conn, key, event, sent, None if event in accepted else "rejected")
        return len(accepted)
    except (*evidence.INVALID, OSError, sqlite3.Error, mirror_storage.StorageError):
        return None
