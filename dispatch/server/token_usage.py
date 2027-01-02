"""an earlier change drill-down. Attribute turns to leases, orders to their final lease and UTC finish date."""
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal, localcontext
from itertools import chain, groupby
from pathlib import Path
from typing import Any, Optional

from common import codex_reporting
from server import channel_display, codex_batches, site_reset, usage_costs, usage_finance


LEGACY_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def tokens_from_event(payload: Any, adapter: Optional[str] = None) -> int:
    """Tokens of one finished agent turn: claude's final {"type": "result", "usage": {...}} (input incl.
    cache reads/writes + output) or Codex/Gemini's {"type": "turn.completed", "usage": {...}} (its input_tokens
    already include the cached part). Other lines carry partial or repeated usage and count 0.

    Gemini's turn.completed is a paired report: a missing/invalid input or output, or a cached subset that
    is not a counter or exceeds the input, leaves the turn total unknown (never a fake zero).  Codex and
    Claude keep their original an earlier change sums; the Gemini pair check never applies to them."""
    if not isinstance(payload, dict) or payload.get("type") not in ("result", "turn.completed"):
        return 0
    u = payload.get("usage")
    if not isinstance(u, dict):
        return 0
    if adapter == "gemini" or (adapter is None and payload["type"] == "turn.completed"
                               and "cached_input_tokens" in u):
        cached = u.get("cached_input_tokens")
        if cached is not None and (not _counter(cached) or not _counter(u.get("input_tokens"))
                                   or cached > u["input_tokens"]):
            return 0
        if not _counter(u.get("input_tokens")) or not _counter(u.get("output_tokens")):
            return 0   # an unknown (missing/invalid) part leaves the turn total unknown, never a fake zero
        values = [u[k] for k in ("input_tokens", "output_tokens") if u.get(k) is not None]
        return sum(values) if all(map(_counter, values)) else 0
    # A Codex turn may include Claude-shaped cache aliases. Both reads and
    # writes are already included in input_tokens, including on the compat API.
    keys = LEGACY_USAGE_KEYS
    if payload["type"] == "turn.completed" and adapter in (None, "codex"):
        keys = ("input_tokens", "output_tokens")
    return sum(int(u[k]) for k in keys
               if isinstance(u.get(k), (int, float)) and u[k] > 0)


def _counter(n):
    return type(n) is int and 0 <= n < 2**60


def install(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS token_leases(
            event_id INTEGER PRIMARY KEY, host TEXT, account TEXT);
        CREATE TABLE IF NOT EXISTS own_source_leases(event_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS own_source_parts(
            task_id TEXT, part INTEGER, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
        CREATE TRIGGER IF NOT EXISTS forget_own_source AFTER DELETE ON token_leases BEGIN
            DELETE FROM own_source_leases WHERE event_id=OLD.event_id;
        END;
        CREATE TABLE IF NOT EXISTS site_lease_rates(event_id INTEGER PRIMARY KEY, factor TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS site_part_rates(
            task_id TEXT, part INTEGER, factor TEXT NOT NULL, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS gateway_parts(
            task_id TEXT, part INTEGER, platform TEXT, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS task_tokens(
            task_id TEXT, part INTEGER, project TEXT, day TEXT, host TEXT, adapter TEXT, account TEXT,
            input_tokens INTEGER, output_tokens INTEGER, cache_read INTEGER, cache_write INTEGER,
            tokens INTEGER, orders INTEGER, member_id TEXT, PRIMARY KEY(task_id,part));
        CREATE INDEX IF NOT EXISTS task_tokens_project ON task_tokens(project,day);
        CREATE INDEX IF NOT EXISTS task_tokens_day ON task_tokens(day);
        CREATE INDEX IF NOT EXISTS task_tokens_scope ON task_tokens(COALESCE(project,'default'),day);
        CREATE TABLE IF NOT EXISTS project_token_days(
            project TEXT, day TEXT, tokens INTEGER, PRIMARY KEY(project,day));
    """)
    parts = {r[1] for r in conn.execute("PRAGMA table_info(gateway_parts)")}
    for field, typ in (("vendor", "TEXT"), ("lease", "INTEGER"), ("estimated", "INTEGER")):
        if field not in parts:
            conn.execute(f"ALTER TABLE gateway_parts ADD COLUMN {field} {typ}")
    columns = {r[1] for r in conn.execute("PRAGMA table_info(task_tokens)")}
    for field in ("input_tokens", "output_tokens", "cache_read", "cache_write"):
        if field not in columns:
            conn.execute(f"ALTER TABLE task_tokens ADD COLUMN {field} INTEGER")
    if "member_id" not in columns:
        # Metadata only, whatever the table size. NULL = not filled in yet (read through tasks until
        # usage_backfill.fill_members gets there); '' = settled without a member identity.
        conn.execute("ALTER TABLE task_tokens ADD COLUMN member_id TEXT")
    codex_batches.install(conn)
    usage_costs.install(conn)
    for event in ("DELETE", "UPDATE OF day,adapter,tokens,input_tokens,output_tokens,cache_read,cache_write"):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS receipt_tokens_{event.split()[0]} AFTER {event} ON task_tokens
            BEGIN DELETE FROM usage_receipt_status WHERE task_id=OLD.task_id AND part=OLD.part; END""")
    from server import usage_backfill, usage_rebuild   # import this module
    usage_backfill.install(conn)
    usage_rebuild.install(conn)
    from server import usage_day_sums
    usage_day_sums.install(conn)


def parse(raw):
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except (ValueError, TypeError, RecursionError):
        return {}


def counts(payload, adapter):
    """Keep Codex/Gemini input inclusive of its cached subset, as in an earlier change."""
    if not isinstance(payload, dict):
        return
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return
    if adapter == "gemini":
        if payload.get("type") != "turn.completed" or payload.get("role") == "tool" or payload.get("tool_call_id"):
            return
        raw_prompt, raw_output, cached = (usage.get(k) for k in ("input_tokens", "output_tokens", "cached_input_tokens"))
        if not _counter(raw_output):
            return
        if cached is not None and not _counter(cached):
            return
        # A missing or invalid input_tokens is unknown, not zero: the known cache count and output stay,
        # while the input total (and therefore the total and hit rate) remains unknown. A real input_tokens=0
        # is a valid counter and counts normally.
        prompt = raw_prompt if _counter(raw_prompt) else None
        if prompt is not None and cached is not None and cached > prompt:
            return
        total = prompt + raw_output if prompt is not None else None
        return prompt, raw_output, cached, None, total
    kind = payload.get("type", "turn.completed" if adapter == "codex" else "result")
    keys = ("input_tokens", "output_tokens",
            "cached_input_tokens" if kind == "turn.completed" else "cache_read_input_tokens",
            "cache_creation_input_tokens")
    values = [usage.get(k) for k in keys]
    if any(v is not None and not _counter(v) for v in values):
        return
    if kind not in ("result", "turn.completed"):
        return
    if adapter == "claude_code" and kind == "result" and "cache_creation_input_tokens" not in usage:
        if split := usage_costs._claude_counts(usage):
            values[3] = sum(split[3:])
            usage = dict(usage, cache_creation_input_tokens=values[3])
    if adapter == "codex" and kind == "turn.completed":
        split = codex_reporting.counters(usage)
        if split:
            values[2] = split[2]  # including input_tokens_details.cached_tokens
        if split and any(n is not None for n in split[3:]):
            # Store the write subset once, regardless of the optional total alias.
            values[3] = sum(n or 0 for n in split[3:])
    if not any(v is not None for v in values[:2]):
        total = usage.get("total_tokens")
        if _counter(total):
            return (*values, total)
        return
    return (*values, tokens_from_event({"type": kind, "usage": {k: usage.get(k) for k in keys}}, adapter))


def gemini_turn(payload, seen):
    """A final report without a turn ID occupies the lease's single anonymous turn."""
    values = counts(payload, "gemini")
    if values is None:
        return
    key = payload.get("turn_id")
    if key is not None and (not isinstance(key, str) or not 0 < len(key) <= 128):
        return
    if key not in seen:
        seen.add(key)
        return values


def turns_total(adapter, turns):
    """Numeric token total of one lease's turns, or None when unknown.  For Gemini a single turn with an
    unknown total (missing/invalid input) makes the whole lease total unknown: the remaining turns are
    never presented as the lease's complete total."""
    totals = [turn[-1] for turn in turns]
    if not totals or any(n is None for n in totals):
        return None
    return sum(totals)


def lease_sums(adapter, turns):
    """task_tokens columns (input, output, cache_read, cache_write, tokens) for one lease.  Known
    components are kept; for Gemini any unknown input leaves the lease input and total unknown (None)
    rather than a partial sum that would look complete, and a missing cache stays unknown."""
    sums = []
    for col in zip(*turns) if turns else [()] * 5:
        known = [v for v in col if v is not None]
        sums.append(sum(known) if known else None)
    if adapter == "gemini":
        if any(turn[0] is None for turn in turns):
            sums[0] = None
        if any(turn[2] is None for turn in turns):
            sums[2] = None
        if any(turn[4] is None for turn in turns):
            sums[4] = None
    return sums


def lease_parts(conn, t, live_account=None, *, fallback=True, meters=None, through=None,
                gateway_through=None):
    """One parser for completion and the historical machine/project counters."""
    task_id = t["id"]

    def host_for(wid):
        row = conn.execute("""SELECT host FROM worker_meta WHERE worker_id=?
            UNION ALL SELECT host FROM workers WHERE id=? LIMIT 1""", (wid, wid)).fetchone()
        return row["host"] if row else wid

    host, adapter = host_for(t["worker_id"]), t["adapter"]
    account = None
    parts = []
    current = []
    # Older non-Gemini tasks can predate lease events.
    # Discard pre-lease counters at the first leased event.
    active = adapter != "gemini"
    have_lease = False
    seen = set()
    codex_turns = {}
    meter = usage_costs.Meter(adapter, None, t["finished_at"][:10]) if meters is not None else None
    codex_events = []

    gateway = None
    setup_only = False

    def finish_part():
        # The scheduler returned this handshake before dispatching user input.
        # Preserve any actual counters or provider receipts even in that case.
        if setup_only and not gateway and not current and not (meter and meter.entries):
            codex_events.clear()
            return
        if gateway:
            # One ledger part per channel used by this lease. Ignore CLI rollups,
            # retained results and backfill: only provider receipts are authoritative.
            groups = {}
            # Receipts can arrive after the event boundary for a lease already in progress.
            limit = gateway_through if gateway_through is not None else 2**63-1
            for row in conn.execute("""SELECT rowid AS receipt,channel,platform,counters,entry FROM gateway_requests
                    WHERE lease=? AND rowid<=? ORDER BY rowid""", (gateway["lease"], limit)):
                entry = json.loads(row["entry"])
                factor = (entry or {}).get("site_factor", "0")
                key = row["platform"], row["channel"], factor
                groups.setdefault(key, []).append((row["receipt"], row["counters"], entry))
            if setup_only and not groups:
                return
            for (name, _, factor), records in (groups or {(gateway["platform"], None, "0"): []}).items():
                turns = [v for _, counters, _ in records if (v := json.loads(counters))]
                parts.append((host, adapter, "relay", turns))
                if meter:
                    m = usage_costs.Meter(adapter, gateway["lease"], meter.day)
                    m.platform = name
                    m.site_factor = factor
                    for receipt, _, entry in records:
                        if entry:
                            m._observed(entry, receipt if meter.lease else None)
                    m.incomplete = len(m.entries) != len(records)
                    meters.append(m)
            return
        parts.append((host, adapter, account, current))
        if not meter:
            return
        if meter.adapter == "codex" and meter.lease:
            codex_batches.observe(conn, meter, codex_events)
            codex_events.clear()
        meters.append(meter)

    confirmed = usage_costs.confirmations(t) if meter else ()
    last_lease = None
    if meter and t["adapter"] in ("claude_code", "gemini") and "run_models" in t.keys() and t["run_models"]:
        last_lease = conn.execute("SELECT MAX(id) FROM events WHERE task_id=? AND kind='leased'",
                                  (task_id,)).fetchone()[0]
    for e in conn.execute("""SELECT e.*,l.host,l.account,l.event_id FROM events e
            LEFT JOIN token_leases l ON l.event_id=e.id WHERE task_id=? AND e.id<=? AND
            (kind IN ('leased','requeued','lease_returned','succeeded','failed','cancelled') OR
             (kind='stdout' AND (payload LIKE '%usage%' OR (? AND (payload LIKE '%"model%'
                OR payload LIKE '%"turn.started"%' OR payload LIKE '%"turn.completed"%'
                OR payload LIKE '%"response.completed"%')))))
            ORDER BY e.id""", (task_id, through if through is not None else 2**63-1, meters is not None)):
        if (active and not gateway and meter and meter.lease and adapter in ("codex", "claude_code")
                and e["kind"] in ("failed", "requeued")):
            end = parse(e["payload"])
            if (end.get("reason", end.get("error_code")) == "LEASE_EXPIRED"
                    or (end.get("error_code") == "NEEDS_CONFIRM" and end.get("by") == "server")):
                # Only closed turns have already advanced the live machine and
                # project counters. The final ledger can also include open calls.
                meter.interrupted_tokens = turns_total(adapter, current) or 0
        if e["kind"] in ("succeeded", "failed", "cancelled"):
            break
        if e["kind"] in ("requeued", "lease_returned"):
            if (active and e["kind"] == "lease_returned" and "ide_live" in t.keys() and t["ide_live"]
                    and parse(e["payload"]).get("reason") == "IDE_MODEL_CHANGED"):
                setup_only = True
            active = False
            continue
        obj = parse(e["payload"])
        if e["kind"] == "leased":
            if have_lease:
                finish_part()
            setup_only = False
            gateway = (dict(lease=e["id"], platform=obj["gateway"]) if obj.get("gateway") else None)
            current = []
            seen.clear()
            codex_turns.clear()
            active = all(isinstance(obj.get(k), str) and obj[k] for k in ("worker_id", "adapter"))
            have_lease = active
            if meters is not None:
                history = ()
                if active and obj["adapter"] == "claude_code":
                    history = usage_costs.claude_history(t, obj["worker_id"], e["id"], last=last_lease == e["id"])
                elif active and obj["adapter"] == "gemini" and hasattr(usage_costs, "gemini_history"):
                    history = usage_costs.gemini_history(t, obj["worker_id"], e["id"], last=last_lease == e["id"])
                rollout = None
                if active and obj["adapter"] == "codex" and hasattr(usage_costs, "rollout_model"):
                    # Read at settlement or review time: a turn_context reported after the turn still counts.
                    rollout = usage_costs.rollout_model(t, obj["worker_id"], e["id"])
                meter = usage_costs.Meter(obj["adapter"] if active else t["adapter"],
                                          e["id"] if active else None, t["finished_at"][:10],
                                          worker=obj.get("worker_id"), confirmed=confirmed,
                                          snapshot=e["event_id"] is not None, history=history,
                                          rollout=rollout)
            if not active:
                host, adapter, account = host_for(t["worker_id"]), t["adapter"], None
                continue
            host = e["host"] or host_for(obj["worker_id"])
            adapter, account = obj["adapter"], e["account"]
            if adapter == "gemini" and e["event_id"] is None:
                active = False
        elif active and not gateway:
            if meter:
                if adapter == "codex" and obj.get("type") in codex_reporting.METER_EVENTS:
                    codex_events.append((e, obj))
                else:
                    meter.observe(e, obj)
            if obj.get("type") not in ("turn.completed", "result"):
                continue
            values = gemini_turn(obj, seen) if adapter == "gemini" else counts(obj, adapter)
            if values:
                if meter and adapter == "codex" and (obj["type"] != "turn.completed"
                        or not codex_reporting.metadata(obj)
                        or ("executor_lease" in e.keys() and e["executor_lease"] not in (None, meter.lease))
                        or obj["usage"].get("total_tokens", values[-1]) != values[-1]):
                    meter.invalid_rollup = True
                if adapter == "codex" and (key := codex_reporting._key(obj, "turn_id")):
                    # Only an explicit replay identity proves a duplicate.
                    # Anonymous equal-sized calls and retries on other leases are distinct.
                    prior = codex_turns.setdefault(key, (e["id"], values))
                    if prior[0] != e["id"] and prior[1] == values:
                        continue
                current.append(values)
    # A quota event can identify a subscription for the first time during the run.
    # Never use today's configuration to classify a historical task.
    if account is None and live_account:
        account = live_account(host, adapter)
    if fallback and not gateway and not current and adapter != "gemini" and t["adapter"] != "gemini" and active:
        result = parse(t["result"])
        values = counts(result, adapter)
        if not values and isinstance(result.get("result"), dict):
            result = result["result"]
            values = counts(result, adapter)
        if values:
            current.append(values)
            if meter:
                meter.result_only = True
                if isinstance(result.get("model"), str) and usage_costs.run_models.MODEL_RE.fullmatch(result["model"]):
                    meter.result_model = result["model"]
            if (meter and t["adapter"] == adapter and t["worker_id"] == meter.worker
                    and "leased_at" in t.keys() and (t["leased_at"] or "")[:10] == meter.day):
                meter.retained_result(result)
    finish_part()
    return parts


def historical_totals(conn):
    tasks = conn.execute("""SELECT id,worker_id,adapter,project FROM tasks WHERE kind='run'
            AND EXISTS (SELECT 1 FROM events e WHERE e.task_id=tasks.id
                        AND ((e.kind='stdout' AND e.payload LIKE '%usage%')
                            OR (e.kind='leased' AND e.payload LIKE '%"gateway"%')))""")
    yield from task_totals(conn, tasks)


def task_totals(conn, tasks, through=None, gateway_through=None):
    for task in tasks:
        for host, adapter, _, turns in lease_parts(
                conn, task, fallback=False, through=through, gateway_through=gateway_through):
            n = turns_total(adapter, turns)
            if n is None:
                continue   # an unknown total is not a zero; leave it out of historical backfill
            if host and adapter and 0 < n < 2**63:
                yield task["project"] or "default", host, adapter, n


def preview(conn, task):
    """Same lease deduplication and prepared reconciliation as completion, without publishing."""
    meters = []
    parts = lease_parts(conn, task, meters=meters)
    for fields, meter, _, plan in _settlements_for_task(conn, task, meters, parts, prepare=True):
        if plan:
            values, compact, projection = plan
            lines = projection[0]  # usage_lines.PUBLISH bindings
            # Keep the same channel identity as the eventual ledger line.
            # The preview is private. Only the authorized channel label is displayed.
            yield dict(adapter=lines[1], account=lines[2], lines=lines[4],
                       platform=getattr(meter, "platform", None), lease=meter.lease,
                       own_source=_own_source(conn, meter, fields[6]))


def _own_source(conn, meter, account):
    # The marker is issued at claim time. A later gateway part can never inherit it.
    return bool(account == "subscription" and meter.lease and not getattr(meter, "platform", None)
                and conn.execute("SELECT 1 FROM own_source_leases WHERE event_id=?", (meter.lease,)).fetchone())


def record(conn, task_id, cutoff, live_account=None):
    by_lease = {}
    record_batch(conn, [task_id], cutoff, live_account, by_lease=by_lease)
    return by_lease


def record_batch(conn, task_ids, cutoff, live_account=None, *, by_lease=None):
    """Read and parse every event stream before the first write in the caller's transaction."""
    ready = []
    for task_id in task_ids:
        t = conn.execute("""SELECT * FROM tasks WHERE id=? AND kind='run' AND finished_at IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM task_tokens WHERE task_id=tasks.id)""", (task_id,)).fetchone()
        if not t:
            continue
        meters = []
        parts = lease_parts(conn, t, live_account, meters=meters)
        ready.append((t, meters, parts))
    for t, meters, parts in ready:
        _settle(conn, t, meters, parts, cutoff, by_lease=by_lease)


def _settlements_for_task(conn, t, meters, parts, *, prepare=False):
    task_id = t["id"]
    project, day = t["project"] or "default", t["finished_at"][:10]
    member = (t["submitter_member_id"] if "submitter_member_id" in t.keys() else None) or ""
    for i, (host, adapter, account, turns) in enumerate(parts):
        # NULL distinguishes unavailable counters from explicit zeroes.
        sums = lease_sums(adapter, turns)
        if any(n is not None and n >= 2**63 for n in sums):
            sums = [None] * 5  # corrupt cumulative counts must not break completion
            meters[i] = usage_costs.Meter(adapter, None, day)
        if not getattr(meters[i], "platform", None):
            from server import usage_backfill
            sums = usage_backfill.settle_session(conn, t, i, meters[i], sums, turns)
            sums = meters[i].include_open(meters[i].include_messages(sums))
        meter = meters[i]
        idle = all(n is None for n in sums) and not meter.entries and _idle_lease(conn, task_id, meter.lease)
        plan = None
        if prepare:
            source = dict(task_id=task_id, part=i, day=day, adapter=adapter, account=account, member_id=member,
                          generation=0, pricing="unexecuted" if idle else "normal",
                          **dict(zip(usage_costs.COUNTERS, sums)))
            plan = meter.save(conn, task_id, i, sums, prepare=source)
        yield (task_id, i, project, day, host, adapter, account, *sums, int(i == len(parts)-1), member), meter, idle, plan


def _settle(conn, t, meters, parts, cutoff, *, by_lease=None):
    _publish_task(conn, _settlements_for_task(conn, t, meters, parts), cutoff, by_lease=by_lease)


def _publish_task(conn, settlements, cutoff, *, by_lease=None):
    from server import usage_backfill, usage_lines, usage_owners, usage_threads
    settled = None
    for fields, meter, idle, plan in settlements:
        task_id, i, project, day, host, adapter, account, *sums, final, member = fields
        settled = task_id
        if by_lease is not None and meter.lease:
            # A single lease may have multiple channel parts. Expose exactly
            # the totals being published, including any recovered final turn.
            row = by_lease.setdefault(meter.lease, [0, 0])
            row[0] += sums[-1] or 0
            row[1] += sums[1] or 0
        conn.execute("""INSERT INTO task_tokens(task_id,part,project,day,host,adapter,account,
                      input_tokens,output_tokens,cache_read,cache_write,tokens,orders,member_id)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", fields)
        if _own_source(conn, meter, account):
            conn.execute("INSERT OR IGNORE INTO own_source_parts VALUES(?,?)", (task_id, i))
        usage_threads.record(conn, task_id, meter)
        if audit := getattr(meter, "replay_history", None):
            conn.execute("INSERT OR IGNORE INTO usage_replay_history VALUES(?,?,?,?,?)", audit)
        if platform := getattr(meter, "platform", None):
            vendor = next((e["vendor"] for e in meter.entries if e.get("vendor")), None)
            conn.execute("""INSERT INTO gateway_parts(task_id,part,platform,vendor,lease,estimated)
                VALUES(?,?,?,?,?,?)""", (task_id, i, platform, vendor, meter.lease,
                                          any(e.get("price_estimated") or e.get("estimated") for e in meter.entries)))
        factor = getattr(meter, "site_factor", None)
        if factor is None and meter.lease:
            rate = conn.execute("SELECT factor FROM site_lease_rates WHERE event_id=?", (meter.lease,)).fetchone()
            factor = rate[0] if rate else None
        if factor is not None:
            conn.execute("INSERT OR REPLACE INTO site_part_rates VALUES(?,?,?)", (task_id, i, factor))
        if plan:
            values, compact, projection = plan
            conn.execute("""INSERT INTO usage_usd
                (task_id,part,evidence,amount,incomplete,price_info,pending,reason,evidence_key,estimated_amount)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", (task_id, i, *values))
            usage_lines.publish(conn, task_id, i, projection)
            if compact:
                conn.execute("INSERT INTO usage_cost_summary VALUES(?,?,?,?)", (task_id, i, *compact))
        else:
            # Only record() publishes the live completion. Startup replay
            # must not turn an old counter set into a fresh usage timestamp.
            meter.save(conn, task_id, i, sums, live=by_lease is not None)
        if idle:
            usage_backfill.mark_no_execution(conn, task_id, i, adapter, "not_started")
            if plan:
                usage_lines.publish_live(conn, task_id, i)
        if day >= cutoff:
            conn.execute("""INSERT INTO project_token_days VALUES(?,?,?)
                ON CONFLICT(project,day) DO UPDATE SET tokens=tokens+excluded.tokens""",
                         (project, day, sums[-1] or 0))
    if settled:
        usage_owners.assign(conn, settled)   # after the last part: a gateway lease counts its parts


def backfill_task(conn, task_id, cutoff):
    """Stage a finished task on the maintenance reader. A live settlement wins."""
    task = conn.execute("""SELECT * FROM tasks WHERE id=? AND kind='run' AND finished_at IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM task_tokens WHERE task_id=tasks.id)""", (task_id,)).fetchone()
    if not task:
        return
    meters = []
    parts = lease_parts(conn, task, meters=meters)
    prepared = list(_settlements_for_task(conn, task, meters, parts, prepare=True))
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("""SELECT 1 FROM tasks WHERE id=? AND finished_at=? AND kind='run'
                AND NOT EXISTS (SELECT 1 FROM task_tokens WHERE task_id=tasks.id)""",
                (task_id, task["finished_at"])).fetchone():
            _publish_task(conn, prepared, cutoff)


def _idle_lease(conn, task_id, lease):
    from server import usage_backfill
    return usage_backfill.idle_lease(conn, task_id, lease)


def start(today, days):
    return (date.fromisoformat(today) - timedelta(days=days - 1)).isoformat()


def _daily(conn, where, args, today, days, answers):
    daily = {start(today, i): 0 for i in range(days or 90, 0, -1)}
    for row in conn.execute(f"""SELECT day,SUM(tokens) tokens FROM project_token_days
            WHERE {where} AND day BETWEEN ? AND ? GROUP BY day""", (*args, min(daily), today)):
        daily[row["day"]] = row["tokens"]
    for row in answers:
        if row["day"] in daily:
            daily[row["day"]] += row["tokens"]
    return daily


# A partial Responses report can have a measured total larger than its
# known directions. Only the finance parts retain that undirected remainder.
_ANSWER_TOKENS = """CASE WHEN instr(parts,'"partial:') THEN
    (SELECT SUM(json_extract(value,'$.counts[4]')) FROM json_each(parts))
    ELSE input_tokens + cache_read + cache_write + output_tokens +
    COALESCE(json_extract(parts,'$.total_only.counts[4]'),0) END"""


def _external_usage(conn, result, today):
    """Only unscoped administrators. Assistant keys already contributed to daily via their projects."""
    daily = dict.fromkeys(result["daily"], 0)
    keys = []
    # Group older days without fetching key names. Disabled or deleted keys still count.
    for row in conn.execute(f"""SELECT d.day, k.name, SUM({_ANSWER_TOKENS}) tokens
            FROM openai_usage_daily d LEFT JOIN openai_usage_finance USING(day,key_id,model,channel)
            LEFT JOIN openai_entry_keys k ON d.day=? AND k.id=d.key_id
            WHERE d.day BETWEEN ? AND ? AND NOT EXISTS (
                SELECT 1 FROM assist_principals a WHERE a.key_id=d.key_id)
            GROUP BY d.day,k.name ORDER BY d.day,tokens DESC,k.name""", (today, min(daily), today)):
        daily[row["day"]] += row["tokens"]
        if row["day"] == today:
            keys.append(dict(name=row["name"], tokens=row["tokens"]))
    if any(daily.values()):
        result.update(api_daily=daily, api_keys=keys)


def overview_tokens(conn, where, args, today, days, member, *, include_api):
    """The overview needs only UTC counts, without pricing, order details or raw request logs."""
    answers = list(conn.execute(f"""SELECT day,project,member,SUM({_ANSWER_TOKENS}) tokens
        FROM assist_principals JOIN openai_usage_daily USING(key_id)
        LEFT JOIN openai_usage_finance USING(day,key_id,model,channel)
        WHERE ({where}) AND day BETWEEN ? AND ? GROUP BY day,project,member""",
        (*args, start(today, days or 90), today)))
    tasks = conn.execute(f"""SELECT project,{_member_sql(conn, 'task_tokens')} actor,SUM(tokens) tokens
        FROM task_tokens WHERE ({where}) AND day=? AND tokens IS NOT NULL GROUP BY 1,2""", (*args, today))
    projects, people = Counter(), Counter()
    assistants = [(r["project"], r["member"], r["tokens"]) for r in answers if r["day"] == today]
    for project, actor, tokens in chain(tasks, assistants):
        projects[project] += tokens
        if member == ALL_MEMBERS or actor == member:
            people[actor] += tokens
    result = dict(daily=_daily(conn, where, args, today, days, answers),
                  assist_today=sum(tokens for _, _, tokens in assistants),
                  today_projects=[dict(project=p, tokens=n) for p, n in projects.items()],
                  today_members=[dict(member_id=m or None, name=_member_label(conn, m, None)[0], tokens=n)
                                 for m, n in people.items()])
    if include_api:
        _external_usage(conn, result, today)
    return result


def overview(db, where, args, today, days, *, discounts=None, member=None, unpriced=None, warnings_at=None,
             visibility=None, include_api=False):
    """Run off the event loop. A WAL reader leaves the shared writer free throughout the GROUP BY.
    member: also list usage per member, ALL_MEMBERS or only that member id."""
    def read(conn):
        from server import local_projects
        hidden = local_projects.hidden_order_ids(conn, visibility)
        result = report(conn, where, args, today, days, include_price_info=True, discounts=discounts,
                        member=member, unpriced=unpriced, hidden=hidden)
        if include_api:
            _external_usage(conn, result, today)
        if warnings_at:
            from server import price_warnings, usage_guard
            result["usage_warnings"] = usage_guard.read(conn, where, args, today)
            warnings = price_warnings.read(conn, where, args, warnings_at)
            if warnings:
                result["price_warnings"] = warnings
        return result

    if not db.path or db.path == ":memory:" or getattr(getattr(db, "conn", None), "display_since", None):
        with site_reset.display(db) as reader:
            return read(reader or db.conn)
    uri = Path(db.path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        usage_costs.register(conn)
        conn.execute("BEGIN")  # one read snapshot for the grouped rows and the daily series
        return read(conn)


def report(conn, where, args, today, days, *, include_price_info=False, discounts=None, member=None,
           unpriced=None, hidden=()):
    with localcontext() as ctx:
        ctx.prec = 72
        return _report(conn, where, args, today, days, include_price_info, discounts, member, unpriced, hidden)


# Look up the (potentially large) saved evidence only for empty candidates.
# A priced sibling, a pending quote or a damaged record must stay visible.
_NO_METER = """NOT EXISTS (
    SELECT 1 FROM usage_usd u WHERE u.task_id=task_tokens.task_id AND u.part=task_tokens.part
    AND (u.pending=1 OR u.reason IN ('pending','no_rate','no_context')
         OR u.evidence_key IS NOT NULL OR u.price_info IS NOT NULL OR
         CASE WHEN u.evidence IS NULL THEN 0 WHEN NOT json_valid(u.evidence) THEN 1
              ELSE json_type(u.evidence,'$.entries') IS NOT 'array'
                   OR json_array_length(u.evidence,'$.entries') > 0 END))"""


_KNOWN_ADAPTER = "adapter IN ('codex','claude_code','gemini')"


def has_deleted_usage(conn):
    # Offline reporting tools can also open a standalone ledger without scheduler tables.
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name='deleted_usage'").fetchone())


def _unassigned(conn):
    tasks = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    events = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
    if not tasks and not events:
        # Standalone ledgers only identify empty, unassigned orders by the
        # absence of an adapter. Never use this fallback with lifecycle data.
        return "NULLIF(TRIM(adapter), '') IS NULL"
    if not ({"id", "attempt", "worker_id", "leased_at", "started_at"} <= tasks
            and {"task_id", "kind"} <= events):
        return "0"
    # Dispatch can name an adapter before a lease. A free requeue can clear
    # every assignment field, but cannot erase an earlier lease event.
    live = """EXISTS (SELECT 1 FROM tasks t WHERE t.id=task_tokens.task_id AND t.attempt=0
                      AND NULLIF(t.worker_id,'') IS NULL AND NULLIF(t.leased_at,'') IS NULL
                      AND NULLIF(t.started_at,'') IS NULL)
        AND NOT EXISTS (SELECT 1 FROM events e WHERE e.task_id=task_tokens.task_id
                        AND e.kind IN ('leased','started','stdout','stderr','lease_returned','requeued'))"""

    if has_deleted_usage(conn):
        return f"(({live}) OR EXISTS(SELECT 1 FROM deleted_usage d WHERE d.id=task_tokens.task_id AND d.unassigned))"
    return live


# A complete all-zero report needs no quote. Check every normalized counter,
# including cache writes and Gemini thinking which may be absent from totals.
_ZERO_ENTRIES = """EXISTS (
    SELECT 1 FROM usage_usd u WHERE u.task_id=task_tokens.task_id AND u.part=task_tokens.part
    AND CASE WHEN json_valid(u.evidence) THEN
        json_type(u.evidence,'$.incomplete')='false' AND json_array_length(u.evidence,'$.entries')>0
        AND NOT EXISTS (SELECT 1 FROM json_each(u.evidence,'$.entries') e
            WHERE CASE WHEN e.type='object' THEN
                json_array_length(e.value,'$.tokens') IN (5,7,8)
                AND NOT EXISTS (SELECT 1 FROM json_each(e.value,'$.tokens') n
                                WHERE n.type!='integer' OR n.value!=0)
            END IS NOT TRUE)
        END)"""

# Some legacy totals sum just the reported side of a partial pair. Require
# both zeroes or an explicit total-only zero, and never discard cached use.
_ZERO_USAGE = f"""(tokens=0 AND COALESCE(cache_read,0)=0 AND COALESCE(cache_write,0)=0
    AND ((input_tokens=0 AND output_tokens=0) OR (input_tokens IS NULL AND output_tokens IS NULL))
    AND ({_NO_METER} OR {_ZERO_ENTRIES}))"""


# Keep the UTC cutover fixed even as the reporting window advances. Never
# retire the report's current day, including when replaying earlier snapshots.
_HISTORICAL_GAP = f"""(reviewed=1 AND pending=0 AND incomplete=1
    AND reason IN ('no_model','no_usage') AND {_KNOWN_ADAPTER}
    AND day < '2026-12-22' AND day < ? AND date(day, '+0 days') = day)"""


def _pricing_case(conn):
    # Only positive proof excludes a row. NULL from a missing join, an
    # uncertain review or a partial counter must fall through to normal pricing.
    return f"""CASE
        WHEN amount IS NOT NULL THEN 'normal'
        WHEN tokens IS NULL AND part IS 0 AND orders IS 1 AND NULLIF(host,'') IS NULL
             AND input_tokens IS NULL AND output_tokens IS NULL AND cache_read IS NULL AND cache_write IS NULL
             AND {_unassigned(conn)}
             AND NOT EXISTS (SELECT 1 FROM task_tokens sibling
                             WHERE sibling.task_id=task_tokens.task_id AND sibling.part IS NOT 0)
             AND {_NO_METER} THEN 'unexecuted'
        WHEN amount IS NULL AND reason='no_execution' AND incomplete=0 AND COALESCE(tokens,0)=0
             AND COALESCE(input_tokens,0)=0 AND COALESCE(output_tokens,0)=0 AND COALESCE(cache_read,0)=0
             AND COALESCE(cache_write,0)=0 THEN 'unexecuted'
        WHEN {_ZERO_USAGE} THEN 'zero'
        WHEN {_HISTORICAL_GAP} AND ({_NO_METER} OR (estimated_amount IS NOT NULL AND reason='no_usage'
             AND CASE WHEN json_valid(evidence) THEN json_type(evidence,'$.unsplit')='object' END))
             THEN 'historical'
        ELSE 'normal' END"""


# A page may read a few receipts itself. After an upgrade every order lacks its short summary: then the
# background pass reads the receipts and these orders count as being prepared. SQLite runs the check once.
_READ_INLINE = 100
_RECEIPTS = f"""CASE WHEN (SELECT COUNT(*) FROM (SELECT 1 FROM task_tokens k WHERE NOT EXISTS (
        SELECT 1 FROM usage_receipt_status s WHERE s.task_id=k.task_id AND s.part=k.part AND s.finance IS NOT NULL)
        LIMIT {_READ_INLINE}))<{_READ_INLINE} THEN evidence ELSE '{usage_finance.PREPARING}' END"""


def _settlements(pricing, where, scan=""):
    from server import usage_lines
    return f"""WITH settlements AS (
        SELECT task_id,part,project,day,host,COALESCE(h.inferred,g.posted_adapter,adapter) AS adapter,
            COALESCE(h.channel_account,account) AS account,input_tokens,output_tokens,cache_read,cache_write,
            tokens,orders,member_id,amount,estimated_amount,incomplete,price_info,reason,
            h.supplement,h.basis,h.published,{pricing} AS pricing,c.fallback_amount,
            COALESCE(g.posted,f.finance) AS cached,
            CASE WHEN COALESCE(g.posted,f.finance) IS NULL THEN {_RECEIPTS} END AS receipts
        FROM task_tokens {scan} LEFT JOIN usage_usd USING(task_id,part)
        LEFT JOIN usage_cost_summary c USING(task_id,part)
        LEFT JOIN usage_receipt_status f USING(task_id,part)
        LEFT JOIN (SELECT task_id,part,adapter AS posted_adapter,posted FROM usage_ledger
                   WHERE version={usage_lines.VERSION} AND posted IS NOT NULL) g USING(task_id,part)
        LEFT JOIN (SELECT task_id,part,inferred,channel_account,supplement,basis,1 AS published
                   FROM usage_history WHERE phase=2) h USING(task_id,part)
        WHERE {where} AND day BETWEEN ? AND ?)"""


_FINANCE = """usage_confirmed(task_id,day,adapter,pricing,amount,reason,input_tokens,output_tokens,
                cache_read,cache_write,tokens,receipts,cached) AS finance"""


def _confirmed(groups, discounts):
    for group in groups:
        balances, pending, borrowed, reasons = {}, set(), {}, set()
        for detail in group["details"]:
            raw, tasks, models, why = json.loads(detail.pop("finance"))
            reasons.update(why)
            pending.update(tasks)
            borrowed.update(models)
            key = usage_costs.BUCKETS.get(detail["adapter"])
            values = {}
            if key and raw is not None:
                amount = Decimal(raw)
                balances[key] = balances.get(key, 0) + amount
                values[key] = _number(amount)
            detail["confirmed"] = dict(values, pending_orders=len(tasks), reasons=why)
        group["confirmed"] = dict({k: _number(v) for k, v in balances.items()}, pending_orders=len(pending),
                                  total=_number(sum(balances.values())) if balances else None,
                                  borrowed_prices=borrowed, reasons=sorted(reasons))


def _cost_sql(info):
    # Only the display includes the reversible projection. Preserve the original
    # subtotal separately for the reconciliation API and meter recovery.
    return f"""usage_display_cost(CASE WHEN pricing='zero' THEN '0' ELSE amount END,
        amount IS NOT NULL AND (incomplete OR {_KNOWN_ADAPTER} IS NOT TRUE), {info},
        CASE WHEN {_KNOWN_ADAPTER} IS NOT TRUE THEN 'unknown_adapter' WHEN reason IS NOT NULL THEN reason
             WHEN input_tokens IS NULL OR output_tokens IS NULL THEN 'no_usage' ELSE 'pending' END,
        CASE WHEN published THEN estimated_amount END,supplement,
        CASE WHEN json_valid(basis) THEN json_extract(basis,'$.claude_share') END)
        FILTER (WHERE pricing IN ('normal','zero') OR (published AND tokens>0))"""


def _number(value):
    if value is not None:
        n = float(value)
        if math.isfinite(n):
            return n


class _Budget:
    """Keep absent balances distinct from a known zero."""
    def __init__(self):
        self.amounts = {}
        self.missing = 0
        self.has_rows = False

    @classmethod
    def from_cost(cls, row):
        part = cls()
        part.has_rows = True
        if row["cost"] is None:
            return part
        amount, counts, _, _, blended, claude = json.loads(row["cost"])
        bucket = usage_costs.BUCKETS.get(row["adapter"])
        part.missing = sum(counts.values())
        blended, claude = Decimal(blended), Decimal(claude)
        if blended:
            part.amounts["unknown"] = blended
        if bucket and amount is not None and (not blended or Decimal(amount) != blended):
            part.amounts[bucket] = (Decimal(amount) - blended)
        elif amount is not None and Decimal(amount).is_zero():
            part.amounts["unknown"] = Decimal(0)
        return part

    def merge(self, other):
        self.has_rows |= other.has_rows
        self.missing += other.missing
        for key, amount in other.amounts.items():
            self.amounts[key] = self.amounts.get(key, 0) + amount

    def total(self):
        if self.amounts:
            return _number(sum(self.amounts.values()))
        # Only empty calendar slots retain the zero-filled series convention.
        return None if self.has_rows else 0

    def breakdown(self):
        return dict(gpt=_number(self.amounts.get("gpt")), claude=_number(self.amounts.get("claude")),
                    gemini=_number(self.amounts.get("gemini")), total=self.total(), missing=self.missing)

    def summary(self):
        return dict(usd=self.total(), missing=self.missing)




def _apply_budget(groups):
    for group in groups:
        total = _Budget()
        for detail in group["details"]:
            part = _Budget.from_cost(detail)
            detail["budget_usd"] = part.breakdown()
            total.merge(part)
        group["budget_usd"] = total.breakdown()


def budget_rows(conn, where, args, since, until, today, pricing=None):
    """Settlements per UTC day and executor, before any discount (usage_day_sums keeps these for closed days).
    Group the small estimate metadata in the same scoped scan. Avoid reading
    request evidence or changing the existing budget series and exact totals."""
    return conn.execute(f"""{_settlements(pricing or _pricing_case(conn), where)}
        SELECT day,adapter,{_cost_sql("NULL")} cost,{_FINANCE},
            json_group_array(json_array(estimated_amount,supplement,basis,reason,price_info,published,fallback_amount))
                FILTER (WHERE estimated_amount IS NOT NULL OR supplement IS NOT NULL OR fallback_amount IS NOT NULL) estimates
        FROM settlements GROUP BY day,adapter""", (today, *args, since, until))


def budget_estimates(raw):
    """[estimated, borrowed, basis, reason, price_info, published], one entry for all leases explained the same way.
    A lease that has both amounts stays apart, so the reasons are first seen in the same order."""
    sums = {}
    for estimate, extra, basis, why, info, published, fallback in json.loads(raw):
        value = (usage_costs.money(estimate) or 0) + (usage_costs.money(extra) or 0)
        borrowed = usage_costs.money(fallback) or 0
        if value or borrowed:
            total = sums.setdefault((basis, why, info, published, bool(value), bool(borrowed)), [0, 0])
            total[0] += value
            total[1] += borrowed
    return [[str(value), str(borrowed), *key[:4]] for key, (value, borrowed) in sums.items()]


def _budget(conn, where, args, today, result, discounts, pricing):
    _apply_budget(result["projects"])

    # Same scoped snapshot and UTC settlement day. Even an all-time view needs
    # only the displayed series and month to date here. Each lease counts once.
    daily = {day: _Budget() for day in result["daily"]}
    first = today[:8] + "01"
    month = _Budget()
    from server import usage_day_sums, usage_report, usage_lines
    reasons = {"today": Counter(), "month": Counter()}
    unpublished = Counter()
    confirmed, pending = {}, {}
    month_pending = set()
    since = min(first, min(daily))
    stored = usage_day_sums.read(conn, where, since, today)

    def added_up(where, args):
        return [(r["day"], r["adapter"], r["cost"], json.loads(r["finance"])[:2], budget_estimates(r["estimates"]))
                for r in budget_rows(conn, where, args, since, today, today, pricing)]

    if stored:
        rows = [(day, *row) for day, data in stored.items() for row in data["rows"]]
        rows += added_up("day NOT IN (SELECT value FROM json_each(?))", [json.dumps(list(stored))])
        if loose := [key for data in stored.values() for key in data["loose"]]:
            rows += added_up(usage_day_sums.KEYS, [json.dumps(loose)])
        rows.sort(key=lambda r: (r[0], r[1] or ""))     # the order of the grouped scan
    else:
        rows = added_up(where, args)
    rows = [dict(zip(("day", "adapter", "cost", "finance", "estimates"), r)) for r in rows]
    for row in rows:
        part = _Budget.from_cost(row)
        day = row["day"]
        raw, tasks = row["finance"]
        key = usage_costs.BUCKETS.get(row["adapter"])
        if key and raw is not None:
            confirmed[day] = confirmed.get(day, 0) + Decimal(raw)
        pending.setdefault(day, set()).update(tasks)
        if day >= first:
            month_pending.update(tasks)
        if day in daily:
            daily[day].merge(part)
        if day >= first:
            month.merge(part)
            for estimated, borrowed, raw, why, info, published in row["estimates"]:
                basis = parse(raw)
                value = Decimal(estimated)
                borrowed = Decimal(borrowed)
                if not value and not borrowed:
                    continue
                data = dict(adapter=row["adapter"], reason=why, price_info=info)
                if mean := parse(info).get("mean_context"):
                    basis["mean_context"] = mean
                reason = usage_report._reason(dict(estimate_basis=usage_lines._explanation(data, basis, False),
                                                   estimate_basis_en=usage_lines._explanation(data, basis, True)))
                for period in (("today", "month") if day == today else ("month",)):
                    if value:
                        reasons[period][reason] += value
                        if not published:
                            unpublished[period] += value
                    if borrowed:
                        reasons[period][usage_lines.FALLBACK] += borrowed

    for row in _assist_rows(conn, where, args, min(first, min(daily)), today):
        day = row["day"]
        part = _Budget.from_cost(row)
        if day in daily:
            daily[day].merge(part)
        if day >= first:
            month.merge(part)
        raw = json.loads(row["finance"])[0]
        key = usage_costs.BUCKETS.get(row["adapter"])
        if key and raw is not None:
            confirmed[day] = confirmed.get(day, 0) + Decimal(raw)
    costs = {}
    for period, bucket in (("today", daily[today]), ("month", month)):
        total = bucket.total()
        if period in unpublished:
            total = (total or 0) + _number(unpublished[period])
        costs[period] = dict(total_usd=total, estimated_usd=_number(sum(reasons[period].values()) or None),
                             estimate_reasons=usage_report.top_reasons(reasons[period]))
    series = {day: dict(confirmed_usd=_number(confirmed.get(day, None if day in pending else 0)),
                        pending_orders=len(pending.get(day, ()))) for day in daily}
    costs["today"].update(series[today])
    amounts = [amount for day, amount in confirmed.items() if day >= first]
    costs["month"].update(confirmed_usd=_number(sum(amounts)) if amounts or not month.has_rows else None,
                          pending_orders=len(month_pending))
    result = dict(discounts, as_of=today, today=daily[today].summary(), month=month.summary(), costs=costs,
                  confirmed_daily=series, daily={day: value.summary() for day, value in daily.items()})
    if discounts.get("statement"):
        from server import site_amounts
        site_amounts.budget(conn, result)
    return result


ALL_MEMBERS = "*"   # never a member id (those are hex)
_MISSING = "SUM(CASE WHEN tokens IS NULL AND pricing!='unexecuted' THEN 1 ELSE 0 END)"


def _member_sql(conn, table):
    """The submitting member's id, '' when there is none. Rows the backfill has not reached are read through tasks."""
    tasks = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    lookup = (f"(SELECT t.submitter_member_id FROM tasks t WHERE t.id={table}.task_id)," if "submitter_member_id" in tasks
              else "")
    if has_deleted_usage(conn):
        lookup += f"(SELECT submitter_member_id FROM deleted_usage WHERE id={table}.task_id),"
    return f"COALESCE({table}.member_id,{lookup}'')"


def _member_label(conn, member_id, task_id):
    """(name, email, state). A removed member keeps the name and address they had."""
    if not member_id:
        return None, None, "unattributed"
    row = conn.execute("SELECT name,email FROM members WHERE instance_id=?", (member_id,)).fetchone()
    if row:
        return row["name"], row["email"], "active"
    row = conn.execute("SELECT name,email FROM removed_members WHERE member_id=?", (member_id,)).fetchone()
    if not row:
        row = conn.execute("SELECT NULL AS name,submitter_email AS email FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row and has_deleted_usage(conn):
        row = conn.execute("SELECT NULL AS name,submitter_email AS email FROM deleted_usage WHERE id=?", (task_id,)).fetchone()
    return (row["name"], row["email"], "removed") if row else (None, None, "removed")


def _assist_rows(conn, where, args, since, today, channels=None):
    """Same immutable daily answer totals as reconciliation. They contribute usage, never task counts."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='assist_principals'").fetchone():
        return
    from server import entry_usage, usage_posting
    tariffs = usage_posting.Tariffs(conn)
    for r in conn.execute(f"""SELECT *,{_ANSWER_TOKENS} AS tokens
                              FROM assist_principals JOIN openai_usage_daily USING(key_id)
                              LEFT JOIN openai_usage_finance USING(day,key_id,model,channel)
                              WHERE ({where}) AND day BETWEEN ? AND ? ORDER BY day DESC""", (*args, since, today)):
        cost = usage_costs._DisplayAggregate()
        cost.step(r["usd"], False, None, "no_rate", r["estimated_usd"], None, None)
        parts = usage_posting.post_answers(conn, r, entry_usage.daily_parts(r), tariffs)
        amount, reasons, borrowed = usage_finance._summary(parts.values())
        removed = channels and channels.answer(
            r["channel"], r["day"], r["key_id"], r["model"], r["requests"]) == channel_display.DELETED
        yield dict(member=r["member"], sample=None, project=r["project"], day=r["day"], adapter=r["adapter"],
                   account=r["channel"], host=None, tasks=0, missing=0, requests=r["requests"], channel_deleted=removed,
                   platform=None, vendor=None, price_estimated=None,
                   tokens=r["tokens"],
                   cost=cost.finalize(), finance=json.dumps([amount, [], borrowed, reasons], default=str))


def _members(conn, where, args, since, today, scan, pricing, discounts, only, answers=()):
    """The same settlements as the projects, grouped by submitting member and UTC settlement day."""
    if only != ALL_MEMBERS:
        where, args = f"({where}) AND {_member_sql(conn, 'task_tokens')}=?", [*args, only]
    rows = conn.execute(f"""{_settlements(pricing, where, scan)}
        SELECT {_member_sql(conn, "settlements")} member,day,adapter,SUM(orders) tasks,{_MISSING} missing,
        SUM(CASE WHEN EXISTS(SELECT 1 FROM own_source_parts o
            WHERE o.task_id=settlements.task_id AND o.part=settlements.part)
            THEN COALESCE(tokens,0) END) own_source_tokens,
        SUM(tokens) tokens,MAX(task_id) sample,{_cost_sql("NULL")} cost,{_FINANCE}
        FROM settlements GROUP BY 1,2,3 ORDER BY 1,2 DESC,3""", (today, *args, since, today))

    def group(**keys):
        return dict(keys, tasks=0, missing=0, tokens=None, claude=None, gpt=None, details=[])

    members, groups, by_day = {}, [], {}
    for row in chain(rows, (r for r in answers if only in (ALL_MEMBERS, r["member"]))):
        m = members.get(row["member"])
        if m is None:
            m = members[row["member"]] = group(member_id=row["member"] or None, daily=[])
            m["name"], m["email"], m["state"] = _member_label(conn, row["member"], row["sample"])
            groups.append(m)
        key = (row["member"], row["day"])
        if key not in by_day:
            by_day[key] = group(day=row["day"])
            m["daily"].append(by_day[key])
            groups.append(by_day[key])
        bucket = usage_costs.BUCKETS.get(row["adapter"], "unknown")
        for g in (m, by_day[key]):
            if "own_source_tokens" in row.keys() and row["own_source_tokens"] is not None:
                g["own_source"] = True
                g["own_source_tokens"] = g.get("own_source_tokens", 0) + row["own_source_tokens"]
            g["details"].append(dict(adapter=row["adapter"], cost=row["cost"], finance=row["finance"]))
            g["tasks"] += row["tasks"] or 0
            g["missing"] += row["missing"]
            g.setdefault(bucket, None)
            if row["tokens"] is not None:
                g["tokens"] = (g["tokens"] or 0) + row["tokens"]
                g[bucket] = (g[bucket] or 0) + row["tokens"]
    if discounts is not None:
        _apply_budget(groups)
    _confirmed(groups, discounts)
    usage_costs.summarize(groups, today)
    for g in groups:
        del g["details"]

    def order(m):
        shown = m.get("budget_usd", m["usd"])["total"]
        return (shown is None, -(shown or 0), -(m["usd"]["total"] or 0), -(m["tokens"] or 0), m["member_id"] or "")

    if answers:
        for m in members.values():
            m["daily"].sort(key=lambda d: d["day"], reverse=True)
    return sorted(members.values(), key=order)


class _Reconciliation:
    def __init__(self):
        self.accurate = self.estimated = None
        self.estimated_count = self.unpriced_count = 0
        self.reasons = Counter()

    def add(self, accurate=None, estimated=None, reasons=()):
        if accurate is not None:
            self.accurate = (self.accurate or Decimal(0)) + accurate
        if estimated is not None:
            self.estimated = (self.estimated or Decimal(0)) + estimated
            self.estimated_count += 1
        if reasons:
            self.unpriced_count += 1
            self.reasons.update(reasons)

    def summary(self):
        combined = None
        if self.accurate is not None or self.estimated is not None:
            combined = (self.accurate or Decimal(0)) + (self.estimated or Decimal(0))
        return dict(accurate_usd=_number(self.accurate), estimated_usd=_number(self.estimated),
                    total_usd=_number(combined),
                    estimated_count=self.estimated_count, unpriced_count=self.unpriced_count,
                    unpriced_reasons=dict(self.reasons))


def _reconcile(conn, result, where, args, since, today, pricing, scan, page, hidden=()):
    """Count orders, not leases. Retain historical gaps hidden by the legacy display.
    Only the selected page of IDs leaves this scoped read transaction."""
    selected, after, limit = page or (None, None, 100)
    ids, total = [], _Reconciliation()
    alerts, estimates = Counter(), {}
    projects = {p["project"]: _Reconciliation() for p in result["projects"]}
    # Reuse the exact decimal sums, including priced siblings of a partial
    # settlement. Only outstanding rows need a second grouping by order.
    check_amounts = False
    for project in result["projects"]:
        target = projects[project["project"]]
        for detail in project["details"]:
            if detail["cost"] is not None:
                _, counts, _, amount, *_ = json.loads(detail["cost"])
                if amount is not None:
                    target.add(accurate=Decimal(amount))
                    total.add(accurate=Decimal(amount))
                check_amounts |= "other" in counts

    rows = conn.execute(f"""{_settlements(pricing, where, scan)}
        SELECT task_id,project,adapter,amount,estimated_amount,supplement,incomplete,reason,
            input_tokens,output_tokens,price_info,tokens
        FROM settlements WHERE (amount IS NULL OR incomplete OR estimated_amount IS NOT NULL
            OR supplement IS NOT NULL OR {_KNOWN_ADAPTER} IS NOT TRUE OR ?)
          AND pricing IN ('normal','historical') ORDER BY task_id""", (today, *args, since, today, check_amounts))
    for tid, parts in groupby(rows, key=lambda r: r["task_id"]):
        reasons, estimate = set(), None
        missing_models = set()
        for row in parts:
            amount, reason = row["amount"], row["reason"]
            if extra := usage_costs.money(row["supplement"]):
                estimate = (estimate or 0) + extra + (usage_costs.money(row["estimated_amount"]) or 0)
                continue
            if amount is not None and usage_costs.money(amount) is None:
                reasons.add("other")
                continue
            if row["adapter"] not in usage_costs.BUCKETS:
                reasons.add("unknown_adapter")
                continue
            meta = parse(row["price_info"]) if row["price_info"] else {}
            if isinstance(meta.get("alerts"), list):
                missing_models.update(name for name in meta["alerts"] if isinstance(name, str))
            if row["estimated_amount"] is not None:
                value = usage_costs.money(row["estimated_amount"])
                if value is None:
                    reasons.add("other")
                    continue
                estimate = (estimate or Decimal(0)) + value
                if isinstance(meta.get("estimates"), list):
                    for item in meta["estimates"]:
                        if isinstance(item, dict):
                            estimates[json.dumps(item, sort_keys=True)] = item
                if not meta.get("unpriced"):
                    continue
            if amount is None or row["incomplete"]:
                if reason is None:
                    reason = "no_usage" if None in (row["input_tokens"], row["output_tokens"]) else "pending"
                reasons.add(reason if reason in usage_costs.REASONS else "other")
        alerts.update(missing_models)
        projects[row["project"]].add(estimated=estimate, reasons=reasons)
        total.add(estimated=estimate, reasons=reasons)
        if selected in reasons and len(ids) <= limit and (after is None or tid > after) and tid not in hidden:
            ids.append(tid)
    for project in result["projects"]:
        project["reconciliation"] = projects[project["project"]].summary()
    result["reconciliation"] = total.summary()
    if alerts:
        result["price_alerts"] = [dict(model=name, reason="no_series_price", count=count)
                                  for name, count in sorted(alerts.items())]
    if selected:
        result["unpriced"] = dict(reason=selected, task_ids=ids[:limit],
                                  next_after=ids[limit - 1] if len(ids) > limit else None)
    return list(estimates.values())


def _report(conn, where, args, today, days, include_price_info, discounts, member=None, unpriced=None, hidden=()):
    since = start(today, days) if days else ""
    pricing = _pricing_case(conn)
    # Avoid a day-index lookup for every row of an unfiltered all-time report.
    scan = "NOT INDEXED" if not days and where == "1" else ""
    channels = channel_display.Channels(conn)
    # Name-only records either side of a re-creation must not be reduced
    # into the same all-time terminal row.
    boundary = "" if not channels.registry else """,CASE WHEN account LIKE 'relay:%'
        OR (platform IS NOT NULL AND g.lease IS NULL) THEN day < (SELECT MIN(substr(created_at,1,10))
        FROM media_providers WHERE name=COALESCE(g.platform,substr(account,7))) END"""
    rows = conn.execute(f"""{_settlements(pricing, where, scan)}
        SELECT project,host,account,adapter,platform,vendor,{channels.gateway_id} cid,MIN(day) day,
        MAX(estimated) price_estimated,SUM(orders) tasks,
        {_MISSING} missing, SUM(tokens) tokens,
        {_cost_sql("price_info")} cost,{_FINANCE}
        FROM settlements LEFT JOIN gateway_parts g USING(task_id,part)
        GROUP BY project,host,account,adapter,platform,vendor,7{boundary} ORDER BY 1,2,3,4,5,6""",
        (today, *args, since, today))
    groups = {}
    answers = list(_assist_rows(conn, where, args, since, today, channels))
    for row in chain(rows, answers):
        p = groups.setdefault(row["project"], dict(project=row["project"], tasks=0, missing=0,
                              claude=0, gpt=0, gemini=0, relay=0, details=[]))
        detail = dict(row)
        account = detail["account"] or ""
        removed = detail.pop("channel_deleted", False)
        if "cid" in detail:
            removed = channels.task(account, detail["day"], detail["platform"], detail.pop("cid")) == channel_display.DELETED
        if removed:
            detail.update(platform=None, channel_deleted=True)
            if account.startswith("relay:"):
                detail["account"] = "relay"
        # Per-member selectors belong only in the authenticated member view.
        for field in ("member", "sample", "day"):
            detail.pop(field, None)
        if detail.get("platform"):
            detail["account_type"] = "api" if detail["vendor"] in ("anthropic", "openai", "azure") else "relay"
            detail["price_estimated"] = bool(detail["price_estimated"])
        else:
            for field in ("platform", "vendor", "price_estimated"):
                detail.pop(field)
        p["details"].append(detail)
        p["tasks"] += row["tasks"]
        p["missing"] += row["missing"]
        n = row["tokens"] or 0
        bucket = usage_costs.BUCKETS.get(row["adapter"], "unknown")
        if n:
            p[bucket] = p.get(bucket, 0) + n
        if row["account"] in ("relay", "TeamRelay") or (row["account"] or "").startswith("relay:"):
            p["relay"] += n
    daily = _daily(conn, where, args, today, days, answers)
    result = dict(projects=list(groups.values()), daily=daily)
    if member is not None:
        result["members"] = _members(conn, where, args, since, today, scan, pricing, discounts, member, answers)
    if discounts is not None:
        # summarize consumes the decimal cost projections and converts amounts to floats.
        result["budget"] = _budget(conn, where, args, today, result, discounts, pricing)
    if include_price_info:
        estimates = _reconcile(conn, result, where, args, since, today, pricing, scan, unpriced, hidden)
    _confirmed(result["projects"], discounts)
    info = usage_costs.summarize(result["projects"], today)
    if include_price_info:
        from server import price_refresh
        catalog = price_refresh.catalog(conn, today)
        if catalog:
            info["catalog"] = catalog
        if estimates:
            names = sorted({e["priced_as"] for e in estimates if isinstance(e.get("priced_as"), str)})
            info.update(estimates=estimates, priced_as=names[0] if len(names) == 1 else names,
                        reason="missing_official_price", estimated=True)
        result["price_info"] = info
    return result


# ---- one task's own counters for get_task_result / task detail. Read-only, from task_tokens
# (one row per lease, written once when the task finishes), so a retry adds only its own lease and nothing
# is counted twice. Counters are the executor's structured usage; nothing is estimated.

def _part(row) -> dict:
    """One lease. input_tokens is the whole prompt side: Claude reports cache reads and writes beside its
    input_tokens, so they are added; Codex and Gemini input_tokens already include its cached subset (cached_input_tokens,
    stored as cache_read), so it is taken as is. cache_hit_rate = cache_read / input_tokens."""
    raw_in, out, read, write = (row["input_tokens"], row["output_tokens"], row["cache_read"], row["cache_write"])
    inclusive = row["adapter"] in ("codex", "gemini")
    if row["adapter"] == "gemini" and (type(read) is not int or read < 0
                                       or (type(raw_in) is int and read > raw_in)):
        # A known cache count is kept even when the inclusive input is unknown; only a cache larger than a
        # known input is impossible.
        read = None
    if raw_in is None:
        total_in = None
    elif inclusive:
        total_in = raw_in
    else:
        total_in = raw_in + (read or 0) + (write or 0)
    reported = total_in is not None or out is not None or row["tokens"] is not None
    return {"adapter": row["adapter"], "input_tokens": total_in, "output_tokens": out,
            "cache_read_tokens": read, "cache_write_tokens": None if inclusive else write,
            "total_tokens": row["tokens"], "reported": reported,
            "complete": total_in is not None and out is not None}


def _rate(read, total_in):
    if not total_in or read is None:
        return None
    return round(min(read, total_in) / total_in, 4)


def task_summary(conn, t: dict) -> Optional[dict]:
    """token_usage for the API. state: pending (not finished yet: counters are recorded at the end) |
    reported | partial (some leases or counters missing; see note) | unreported (未上报).
    Totals add up every lease of this task once; attempts lists them oldest first."""
    if t.get("kind", "run") != "run":
        return None
    rows = conn.execute("""SELECT k.*,g.platform FROM task_tokens k LEFT JOIN gateway_parts g USING(task_id,part)
                        WHERE k.task_id=? ORDER BY part""", (t["id"],)).fetchall()
    empty = {"input_tokens": None, "output_tokens": None, "cache_read_tokens": None,
             "cache_write_tokens": None, "cache_hit_rate": None, "total_tokens": None}
    if not rows:
        state = "pending" if not t.get("finished_at") else "unreported"
        return {"state": state, **empty, "note": None, "attempts": []}
    parts = [_part(r) for r in rows]
    if any(r["platform"] for r in rows):
        channels = channel_display.Channels(conn)
        ids = dict(conn.execute(f"SELECT part,{channels.gateway_id} FROM gateway_parts g WHERE task_id=?", (t["id"],)))
        for row, part in zip(rows, parts):
            if row["platform"]:
                if channels.missing(ids[row["part"]], row["platform"], row["day"]):
                    part.update(account_type="relay", channel_deleted=True)
                else:
                    part.update(account_type="relay", platform=row["platform"])
    used = [p for p in parts if p["reported"]]
    if not used:
        return {"state": "unreported", **empty, "note": None,
                "attempts": [{k: p[k] for k in ("adapter", "reported", "account_type", "platform", "channel_deleted") if k in p} for p in parts]}

    def add(key, among):
        vals = [p[key] for p in among if p[key] is not None]
        return sum(vals) if vals else None

    totals = {k: add(k, used) for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens")}
    # the hit rate only over leases whose input side is known, so a missing lease does not dilute it
    known = [p for p in used if p["input_tokens"] is not None]
    totals["cache_hit_rate"] = _rate(add("cache_read_tokens", known), add("input_tokens", known))
    if any(p["adapter"] == "gemini" and p["cache_read_tokens"] is None for p in known):
        totals["cache_hit_rate"] = None
    notes = []
    if len(used) < len(parts):
        notes.append(f"{len(parts) - len(used)}/{len(parts)} 次执行未上报用量")
    if any(not p["complete"] for p in used):
        notes.append("部分执行只上报了总量或缺少输入/输出")
    state = "partial" if notes else "reported"
    attempts = [{"adapter": p["adapter"], "reported": p["reported"],
                 **{k: p[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                                     "account_type", "platform", "channel_deleted") if k in p},
                 "cache_hit_rate": _rate(p["cache_read_tokens"], p["input_tokens"])} for p in parts]
    return {"state": state, **totals, "note": "；".join(notes) or None, "attempts": attempts}
