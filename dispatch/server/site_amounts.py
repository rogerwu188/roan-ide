"""Self-managed sites exchange measured usage for calendar-day statements.

Only the authenticated primary resolves a booking instant to a settlement
revision. The customer can add complete days, never extrapolate a rate.
"""
import json
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from typing import NamedTuple

from server import settlement_schedule, site_link_wire as wire, site_identity as sites


class Measurement(NamedTuple):
    revision: int  # temporary grouping key in the existing evidence reducer: UTC ns

    def charge(self, official):
        return Decimal(official)


class Measurements:
    # No homogeneous-day shortcut: even two bookings in one day may be
    # separated by a change on the primary.
    rules = {}


    def at(self, family, stamp, day):
        return Measurement(stamp)


def measure(row):
    from server import site_usage
    result = {k: row[k] for k in site_usage.FIELDS}
    if 'official_usd' in row:
        result['confirmed_usd'] = row['official_usd']
    if row.get('slices') and not row.get('settlement_pending'):
        data = row['slices']
        result.update(measurements=[[f, stamp, usd] for f, stamp, usd, _ in data['parts']],
                      families=data['tokens'], basis=row.get('basis', {}))
    return result


def validate_usage(row):
    from server import site_usage, settlement_cover
    fields = set(site_usage.FIELDS)
    wire.check(type(row) is dict and set(row) in (fields, fields | {'measurements', 'families', 'basis'}))
    site_usage._values({k: row[k] for k in fields})
    if 'measurements' not in row:
        return
    for name, keys in (('families', sites.DEFAULTS), ('basis', settlement_cover.BASES)):
        counts = row[name]
        wire.check(type(counts) is dict and counts.keys() <= set(keys))
        for count in counts.values():
            wire.count(count)
        wire.check(sum(counts.values()) <= row['tokens'])
    parts = row['measurements']
    wire.check(type(parts) is list and parts and row['confirmed_usd'] is not None)
    with localcontext() as ctx:
        ctx.prec = 130
        total = Decimal(0)
        for part in parts:
            wire.check(type(part) is list and len(part) == 3)
            family, stamp, usd = part
            wire.check(family in row['families'] and re.fullmatch(r'[0-9]{1,24}(?:[.][0-9]{1,90})?', usd))
            wire.count(stamp)
            total += Decimal(usd)
        wire.check(total == Decimal(row['confirmed_usd']))


def fragments(rows, limit):
    """A busy model can have more distinct booking instants than fit in one frame.
    Carry its counters only once. The existing batch commits the entire day.
    """
    from server import site_usage
    for row in rows:
        parts = row.get('measurements')
        if not parts or len(json.dumps(row)) < limit - 256:
            yield row
            continue
        # Even the longest permitted family, timestamp and fixed decimal
        # together fit within 180 bytes in the relay's ASCII encoding.
        size = max(1, (limit - len(json.dumps(dict(row, measurements=[]))) - 256) // 180)
        with localcontext() as ctx:
            ctx.prec = 130
            for i in range(0, len(parts), size):
                group = parts[i:i+size]
                piece = dict(row, measurements=group,
                             confirmed_usd=format(sum(Decimal(p[2]) for p in group), 'f'))
                if i:
                    piece.update(dict.fromkeys(site_usage.COUNTS, 0))
                    piece.update(families=dict.fromkeys(row['families'], 0), basis={})
                yield piece


MONEY = ("official_usd", "settlement_usd", "confirmed_discounted")


def prepare(db, *, imported=False):
    """Upgrade a customer database without changing event IDs or delivery marks."""
    from server import site_models
    key = site_models.owner(db.settlement_site)
    with db.conn.transaction():
        db.run("""CREATE TABLE IF NOT EXISTS site_amount_days(
            owner TEXT, day TEXT, updated_at TEXT NOT NULL, amounts TEXT NOT NULL,
            PRIMARY KEY(owner,day)) WITHOUT ROWID""")
        # The original ledger and its delivery marks are covered by the migration
        # manifest. Preserve them byte for byte. New reports use primary statements.
        if imported or db.one("SELECT 1 FROM meta WHERE key=?", "amounts_v3:" + key):
            return
        if db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_fallbacks'"):
            db.run("UPDATE usage_fallbacks SET settled=NULL WHERE settled IS NOT NULL")
        db.run("""UPDATE internal_events SET revision=NULL,percent=NULL,settled=NULL
                  WHERE owner=? AND revision IS NOT NULL""", key)
        db.run("""UPDATE internal_task_balance SET amounts=json_set(amounts,'$[2]',NULL,'$[3]',1)
                  WHERE owner=?""", key)
        db.run("INSERT INTO meta(key,value) VALUES(?,?)", "amounts_v3:" + key, "1")


def fetch(first, last):
    from server import site_relay
    return site_relay._exchange(dict(op=wire.RATES, start=first, end=last), wire.MAX_BODY, wait=5)


def _save(db, site, key, first, last, result):
    wire.check(set(result) == {'site', 'hostname', 'instance', 'version', 'start', 'end', 'updated_at', 'days'})
    wire.check(sites.Site(result['site'], result['hostname'], result['instance']) == site
               and result['version'] == 3 and result['start'] == first and result['end'] == last)
    stamp = result['updated_at']
    wire.check(re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,9})?Z', stamp))
    datetime.fromisoformat(stamp[:-1].split('.')[0])
    days = result['days']
    wire.check(type(days) is dict)
    for day, values in days.items():
        wire.check(first <= day <= last and date.fromisoformat(day).isoformat() == day and set(values) == set(MONEY))
        for amount in values.values():
            wire.check(re.fullmatch(r'[0-9]{1,50}(?:[.][0-9]{1,100})?', amount))
    day = date.fromisoformat(first)
    end = date.fromisoformat(last)
    wire.check(0 <= (end - day).days < 366)
    with db.conn.transaction():
        while True:
            db.run("""INSERT INTO site_amount_days VALUES(?,?,?,?) ON CONFLICT(owner,day)
                      DO UPDATE SET amounts=excluded.amounts,updated_at=excluded.updated_at
                      WHERE excluded.updated_at>=updated_at""",
                   key, day.isoformat(), stamp, json.dumps(days.get(day.isoformat(), {})))
            if day == end:
                break
            day += timedelta(days=1)


def refresh(db, site, first=None, last=None):
    from server import site_models
    key = site_models.owner(site)
    today = datetime.now(timezone.utc).date().isoformat()
    month = today[:8] + '01'
    first, last = first or month, last or today
    status = dict(statement=True, status='unavailable')
    try:
        # Split long custom ranges by the years with recorded usage.
        start, end = date.fromisoformat(first), date.fromisoformat(last)
        periods = set()
        if (end - start).days >= 366:
            with db.conn.reading() as reader:
                for (year,) in reader.execute("""SELECT DISTINCT substr(day,1,4) FROM usage_ledger
                        WHERE day BETWEEN ? AND ? UNION SELECT DISTINCT substr(day,1,4) FROM internal_events
                        WHERE owner=? AND day BETWEEN ? AND ?""", (first, last, key, first, last)):
                    periods.add((max(first, year+'-01-01'), min(last, year+'-12-31')))
        else:
            periods.add((first, last))
        if not any(a <= month <= today <= b for a, b in periods):
            periods.add((month, today))
        for a, b in sorted(periods):
            _save(db, site, key, a, b, fetch(a, b))
        status['status'] = 'ok'
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, AttributeError):
        pass
    row = db.one("SELECT min(updated_at) AS stamp FROM site_amount_days WHERE owner=? AND day BETWEEN ? AND ?",
                 key, first, last)
    if row['stamp']:
        status.update(updated_at=row['stamp'], status='ok' if status['status'] == 'ok' else 'cached')
    return None, status


def apply(conn, query, result):
    """Do not disclose a site-wide amount to a filtered project/member view."""
    from server import usage_report

    if query.filters or query.scope.projects is not None or query.scope.member is not None:
        return
    origin = conn.execute("SELECT owner FROM internal_origin WHERE primary_site=0").fetchone()
    if not origin:
        return
    month = query.today[:8] + '01'
    groups = result['groups']
    for day, raw in conn.execute("""SELECT day,amounts FROM site_amount_days
            WHERE owner=? AND (day BETWEEN ? AND ? OR day BETWEEN ? AND ?)""",
            (origin[0], query.start, query.end, month, query.today)):
        amounts = json.loads(raw)
        if not amounts:
            continue
        targets = []
        if query.start <= day <= query.end:
            targets.extend([result['total'], groups.get('day', {}).get(day), groups.get('month', {}).get(day[:7])])
        if month <= day <= query.today:
            targets.append(result['month'])
            if day == query.today:
                targets.append(result['today'])
        for target in targets:
            if target is None:
                continue
            if 'settlement_usd' not in target:
                target.update(dict.fromkeys(MONEY, Decimal(0)))
            for k in MONEY:
                target[k] += Decimal(amounts[k])
    # An empty statement day may predate the first local booking. Check each
    # period's own counters after applying any actual amounts, even offline.
    for target in (result['today'], result['month'], result['total']):
        usage_report.zero_empty_prices(target)
    for by in ('day', 'month'):
        for target in groups.get(by, {}).values():
            usage_report.zero_empty_prices(target)


def budget(conn, result):
    """Use the same primary amounts for the administrator's unfiltered overview."""
    today = result['as_of']
    first = today[:8] + '01'
    month = Decimal(0)
    found = False

    def update(period, amount):
        result[period].update(usd=float(amount), missing=0)
        result['costs'][period].update(confirmed_usd=float(amount), total_usd=float(amount), pending_orders=0,
                                      estimated_usd=None, estimate_reasons=[])

    for day, raw in conn.execute("""SELECT day,amounts FROM site_amount_days JOIN internal_origin USING(owner)
            WHERE primary_site=0 AND day BETWEEN ? AND ?""", (min(first, min(result['daily'], default=first)), today)):
        values = json.loads(raw)
        if not values:
            continue
        amount = Decimal(values['confirmed_discounted'])
        if day >= first:
            month += amount
            found = True
        if day in result['daily']:
            result['daily'][day].update(usd=float(amount), missing=0)
            result['confirmed_daily'][day].update(confirmed_usd=float(amount), pending_orders=0)
        if day == today:
            update('today', amount)
    if found:
        update('month', month)


def sync(db, primary, first=None, last=None):
    site = sites.local_site(primary)
    if not site or site != db.settlement_site:
        return None, dict(status="unavailable")
    return refresh(db, site, first, last)
