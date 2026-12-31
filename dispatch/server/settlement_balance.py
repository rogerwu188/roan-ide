"""Read posted USD balances, retaining a version, sign and proof time for admission.

sync(db, primary) returns {"status": "unknown"} on any missing proof or
unavailable read, {"status": "disabled"} for a verified closed book, or
{"status": "negative" | "zero" | "positive", "remaining": "<decimal>"}.
Only journaled credits, debits and adjustments count. This is never a work authorization.

The sole request field is op=settlement_balance_v2. The result carries site,
hostname, instance, version, sampled_ns, enabled and, iff enabled, remaining.
Remote hosted peers also reconcile public usage against the posted balance.
Deployment fields and metering cursors are never forwarded to the caller.
"""
from contextlib import contextmanager, nullcontext
from decimal import Decimal, localcontext
import json
import re
import sqlite3
import threading
import time

from server import internal_settlement, mirror_storage, site_models, site_relay
from server import site_identity as sites

TIMEOUT = 1.0
REPLY_BYTES = 640  # includes the result envelope and LF, even for a 253-byte hostname


class BindingLost(PermissionError):
    """The local deployment no longer matches the observer."""


def _left(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


@contextmanager
def _reading(conn, *, mirror_deadline=None):
    # Start a fresh committed snapshot, never a caller's pending write or old page.
    if conn._transaction_owner == threading.get_ident() or getattr(conn._here, "reader", None) is not None:
        raise RuntimeError("balance requires a fresh read")
    # The mirror needs one origin SELECT. Avoid opening a cold reader there:
    # its setup can wait for SQLite before we can apply our time limit.
    with (conn.reading() if mirror_deadline is None else nullcontext(conn)) as reader:
        # In-memory books also have only the shared connection.
        shared = reader is conn
        if shared:
            # Allow simultaneous mirror reads to finish their one SELECT.
            grace = 0 if mirror_deadline is None else min(0.05, _left(mirror_deadline))
            if not conn._lock.acquire(timeout=grace):
                raise TimeoutError
        try:
            if shared and conn.in_transaction:
                raise RuntimeError("uncommitted connection")
            # A file lock must not consume SQLite's multi-second default wait.
            # This is connection-local. Restore it before returning the reader.
            wait, = reader.execute("PRAGMA busy_timeout").fetchone()
            reader.execute("PRAGMA busy_timeout=0")
            try:
                yield
            finally:
                reader.execute(f"PRAGMA busy_timeout={wait}")
        finally:
            if shared:
                conn._lock.release()




def _local(db, primary, site, deadline):
    if (type(site) is not sites.Site or site.name == "main" or site != db.settlement_site
            or sites.local_site(primary) != site):
        raise BindingLost
    with _reading(db.conn, mirror_deadline=deadline):
        row = db.conn.execute("""SELECT v.version FROM internal_origin o
            LEFT JOIN internal_balance_version v USING(owner)
            WHERE o.primary_site=0 AND o.owner=?""", (site_models.owner(site),)).fetchone()
        if not row:
            raise BindingLost
        return int(row[0]) if row[0] is not None else -1


def _frame(channel, deadline):
    data = bytearray()
    while b"\n" not in data:
        if len(data) == REPLY_BYTES:
            raise ValueError
        channel.settimeout(_left(deadline))
        chunk = channel.recv(REPLY_BYTES - len(data))
        if not chunk:
            raise ValueError
        data.extend(chunk)
    if data.index(b"\n") != len(data) - 1:
        raise ValueError
    return json.loads(data.decode("utf-8"), object_pairs_hook=sites._unique)


def _fetch(deadline):
    # A single deadline covers connect, the optional legacy proof, and every
    # fragment of the reply. A successful balance reply always ends the stream.
    if mirror_storage.moved_site():
        from server.migration_billing import send
        return send({"op": site_relay.SETTLEMENT_BALANCE}, REPLY_BYTES, _left(deadline))
    with site_relay._channel(_left(deadline)) as channel:
        channel.settimeout(_left(deadline))
        channel.sendall(json.dumps({"op": site_relay.SETTLEMENT_BALANCE}).encode() + b"\n")
        reply = _frame(channel, deadline)
        if type(reply) is dict and set(reply) == {"echo"}:
            nonce = reply["echo"]
            if type(nonce) is not str or not re.fullmatch("[0-9a-f]{48}", nonce):
                raise ValueError
            channel.settimeout(_left(deadline))
            channel.sendall(nonce.encode() + b"\n")
            reply = _frame(channel, deadline)
        if type(reply) is not dict or set(reply) != {"result"}:
            raise ValueError
        channel.settimeout(_left(deadline))
        if channel.recv(1):
            raise ValueError
        return reply["result"]


def _accept(site, result):
    if type(result) is not dict or type(result.get("enabled")) is not bool:
        raise ValueError
    fields = {"site", "hostname", "instance", "enabled", "version", "sampled_ns"}
    if (type(result.get("version")) is not int or not 0 <= result["version"] < 3 * 2**63
            or type(result.get("sampled_ns")) is not int or not 0 < result["sampled_ns"] <= time.monotonic_ns()):
        raise ValueError
    if result["enabled"]:
        fields.add("remaining")
    if (set(result) != fields
            or sites.Site(result["site"], result["hostname"], result["instance"]) != site):
        raise ValueError
    if not result["enabled"]:
        return dict(status="disabled")
    return classify(result["remaining"])


_TOTAL = re.compile(r"(?:0|[1-9][0-9]{0,48})(?:\.[0-9]{1,40})?")


def classify(amount):
    """Validate fixed-point text and recover its sign without rounding."""
    if type(amount) is not str or not _TOTAL.fullmatch(amount.removeprefix("-")):
        raise ValueError
    value = Decimal(amount)
    if value.is_zero() and value.is_signed():
        raise ValueError
    status = "zero" if value.is_zero() else "negative" if value.is_signed() else "positive"
    return dict(status=status, remaining=amount)


def _meter(frame):
    from server import settlement_transfer
    data = frame.pop("meter")
    periods = data["periods"]
    if (set(data) != {"periods", "posted"} or not _TOTAL.fullmatch(data["posted"])
            or type(periods) is not list or not periods or periods[-1][1] is not None):
        raise ValueError
    settlement_transfer._windows(periods, 2**63 - 2)
    return data


def _spent(conn, owner, periods, after):
    # The journal is append-only. Catch late receipts by row ID, assign by usage time.
    high, total = after, Decimal(0)
    for ident, stamp, official in conn.execute("""SELECT id,COALESCE(used_stamp,stamp),official
            FROM internal_events WHERE owner=? AND id>? ORDER BY id""", (owner, after)):
        high = ident
        if any(start <= stamp and (end is None or stamp < end) for start, end in periods):
            total += Decimal(official)
    return high, total


def _credit(conn, owner, version, amount, meter):
    # A delivery ACK is not a debit. Only a later balance may release that reservation.
    key = "hosted_credit:" + owner
    saved = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    prior = json.loads(saved[0]) if saved else {}
    if prior.get("periods") != meter["periods"]:
        prior = {}
    with localcontext() as ctx:
        ctx.prec = 130
        high, delta = _spent(conn, owner, meter["periods"], prior.get("high", 0))
        total = Decimal(prior.get("total", "0")) + delta
        # Each private settlement rule is bounded by 100% of official usage.
        available = Decimal(amount) - max(Decimal(0), total - Decimal(meter["posted"]))
        state = dict(version=version, periods=meter["periods"], high=high,
                     total=str(total), available=str(available))
        conn.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(state)))


def credit_left(conn, site, version):
    owner = site_models.owner(site)
    own_write = conn._transaction_owner == threading.get_ident()
    with (nullcontext(conn) if own_write else conn.reading()) as reader, localcontext() as ctx:
        ctx.prec = 130
        saved = reader.execute("SELECT value FROM meta WHERE key=?", ("hosted_credit:" + owner,)).fetchone()
        state = json.loads(saved[0]) if saved else {}
        if state.get("version") != version:
            return None
        _, pending = _spent(reader, owner, state["periods"], state["high"])
        return Decimal(state["available"]) > pending


def record_version(conn, site, version, reply, deadline, verified_at, meter=None):
    """Compare large versions in Python and recheck under the writer lock.

    Even an unchanged positive book renews the outage window. Never store
    amounts or advance the timestamp on a replay or a conflicting reply.
    """
    owner = site_models.owner(site)
    fingerprint = internal_settlement.digest("balance", owner, reply)

    def current():
        row = conn.execute("""SELECT v.version,v.fingerprint,v.status,v.verified_at FROM internal_origin o
            LEFT JOIN internal_balance_version v USING(owner)
            WHERE o.primary_site=0 AND o.owner=?""", (owner,)).fetchone()
        if row is None:
            raise BindingLost
        if row[0] is None or int(row[0]) < version:
            return None
        if int(row[0]) > version:
            return False
        if row[1] != fingerprint:
            raise ValueError("conflicting balance version")
        if verified_at is None:
            return True
        if row[2] is None or (reply["status"] == "positive" and (row[3] is None or row[3] < verified_at)):
            return None
        return True

    with _reading(conn, mirror_deadline=deadline):
        known = current()
    if known is not None:
        return known
    with conn.transaction():
        _left(deadline)
        known = current()
        if known is not None:
            return known
        # A revoked page can invalidate an older version, but cannot grant
        # credit, switch off management or extend a positive deadline.
        status = reply["status"] if verified_at is not None else None
        conn.execute("""INSERT OR REPLACE INTO internal_balance_version
                     (owner,version,fingerprint,status,verified_at) VALUES(?,?,?,?,?)""",
                     (owner, str(version), fingerprint, status, verified_at))
        if meter is not None and status == "positive":
            _credit(conn, owner, version, reply["remaining"], meter)
            _left(deadline)
    return True


def sync(db, primary, *, distinguish_disconnect=False, observe=False):
    """Read outside transactions. The observer records the version after reauthorization.

    A lost connection counts separately only with both local proofs intact.
    Missing peer credentials, invalid frames and SQLite errors stay unknown.
    """
    deadline = time.monotonic() + TIMEOUT
    try:
        site, conn = db.settlement_site, db.conn
        floor = _local(db, primary, site, deadline)

        meter = None

        def snapshot():
            nonlocal meter
            sent = time.monotonic_ns()
            if mirror_storage.uses_site_link():
                from server import site_link_client
                reply = site_link_client.client().exchange({"op": site_relay.SETTLEMENT_BALANCE}, wait=_left(deadline))
                # A sample made on a different boot clock can never prove local freshness.
                if type(reply.get("sampled_ns")) is not int:
                    raise ValueError
                frame = dict(reply, sampled_ns=sent)
                if mirror_storage.remote_hosted() and frame.get("enabled"):
                    meter = _meter(frame)
            else:
                frame = _fetch(deadline)
            data = _accept(site, frame)
            if frame["version"] < floor:
                return None, None
            if observe and frame["sampled_ns"] < sent:
                # An old sample at the current version is not proof that the
                # site is still disabled, even if no newer book was observed.
                raise ValueError("expired balance observation")
            return data, frame["version"]

        try:
            reply, version = snapshot()
            if observe and reply == {"status": "disabled"}:
                # A higher version might not have reached this mirror yet.
                # Confirm *after* receipt, on another authenticated connection
                # within the same deadline, before accepting an off response.
                confirmed, latest = snapshot()
                if latest is None or latest < version:
                    reply = None
                elif latest == version and confirmed != reply:
                    raise ValueError("conflicting balance version")
                else:
                    reply, version = confirmed, latest
        except (ConnectionError, TimeoutError, FileNotFoundError):
            if not distinguish_disconnect:
                raise
            reply, version = dict(status="disconnected"), None
        if db.conn is not conn or db.settlement_site is not site:
            raise BindingLost
        floor = _local(db, primary, site, deadline)
        if reply is None or (version is not None and version < floor):
            return dict(status="stale" if observe else "unknown")
        if observe and version is not None:
            reply = dict(reply, version=version)
            if meter is not None:
                reply["meter"] = meter
        _left(deadline)
        return reply
    except BindingLost:
        return dict(status="unbound" if observe else "unknown")
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError, ArithmeticError,
            sqlite3.Error, mirror_storage.StorageError):
        return dict(status="unknown")
