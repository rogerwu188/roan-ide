"""UTC settlement history. Revision order is the order of edits, independent of their effective dates."""
from bisect import bisect_right
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import NamedTuple



DAY = 86400 * 10**9
EPOCH = date(1970, 1, 1)


def midnight(day):
    parsed = date.fromisoformat(day)
    if parsed.isoformat() != day:
        raise ValueError("invalid UTC date")
    return (parsed - EPOCH).days * DAY


def utc(ns):
    seconds, nanos = divmod(ns, 10**9)
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{nanos:09d}Z"


def add(parts, family, rev, official, settled):
    values = parts.setdefault((family, rev), [Decimal(0), Decimal(0)])
    values[0] += Decimal(official)
    values[1] += Decimal(settled)
