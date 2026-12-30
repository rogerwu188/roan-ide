"""Versioned, undiscounted model lines. Only settlement and maintenance parse receipts."""
import json
import sqlite3
from decimal import Decimal, localcontext

from server import (internal_settlement, settlement_cover, token_usage, usage_costs, usage_estimates, usage_finance,
                    usage_posting)

VERSION = 6
UNKNOWN = "unknown"
COUNTERS = usage_finance.COUNTERS
FALLBACK = ("使用其他日期或模型的可用报价", "Used an available rate from another date or model")


def _money(raw):
    # Use exactly the ledger's validation, including non-finite and damaged balances.
    step = usage_costs._Aggregate()
    step.step(raw, False, None, None)
    return step.amount


def _models(row):
    """Split only when the individual frozen charges and counters reproduce the settlement.
    Keep the ledger authoritative for legacy, partial and multi-model records."""
    counts = usage_finance.counters(row)
    pricing = row["pricing"]
    if pricing == "free":
        model = row["reported"] or UNKNOWN
        row["portions"] = [dict(model=model, counts=counts, usd=Decimal(0), no_charge=True)]
        yield model, counts, Decimal(0), None, None, []
        return
    amount = Decimal(0) if pricing == "zero" else _money(row["amount"])
    estimate = _money(row["estimated_amount"])
    if row["estimated"] and estimate is None:
        estimate, amount = amount, None
    reason = None
    supplement = usage_estimates.positive(row["supplement"])
    if supplement:
        estimate = (estimate or 0) + supplement
    if counts[-1] and counts[-1] > 0:
        # A legacy reviewed gap, a damaged amount and a zero dollar balance
        # all need the same drill-down as a missing quote.
        amount, estimate = amount or None, estimate or None
        if not supplement and usage_estimates.outstanding(row):
            reason = row["reason"] or ("no_usage" if None in (counts[0], counts[3]) else "pending")
            if row["adapter"] not in usage_costs.BUCKETS:
                reason = "unknown_adapter"
            elif reason not in usage_costs.REASONS or (row["amount"] is not None and not amount):
                reason = "other"
    evidence = token_usage.parse(row["evidence"])
    entries = evidence.get("entries")
    valid = usage_costs._valid_entries(evidence, row["day"], row["adapter"])
    row["portions"] = usage_finance.portions(row, evidence, valid)
    if evidence.get("source") in ("session", "thread_delta", "result"):
        for portion in row["portions"]:
            portion["pricing_origin"] = "session"
    if not valid:
        yield row["portions"][0]["model"] if row["portions"] else row["reported"] or UNKNOWN, counts, amount, estimate, reason, []
        return
    parts = {}
    for entry in entries:
        model = entry["model"]
        quote = entry.get("quote")
        substituted = not quote
        if substituted:
            saved = entry.get("input_estimate") or entry.get("model_estimate") or entry.get("standard_estimate")
            quote = usage_costs._validated_quote(saved, entry["day"], row["adapter"])
            if quote and "input" in quote and isinstance(saved.get("at_input"), list):
                for field in saved["at_input"]:
                    if field in usage_costs.FIELDS[3:7]:
                        quote[field] = quote["input"]
        tokens = entry["tokens"]
        if quote and (quote.get("fallback") or entry.get("estimated") or entry.get("price_estimated")):
            row.setdefault("fallbacks", set()).add(model)
        if entry.get("mean_context"):
            row.setdefault("means", {})[model] = entry["mean_context"]
        if entry.get("cache_ttl_estimated"):
            row.setdefault("ttls", set()).add(model)
        if entry.get("price_model"):
            row.setdefault("price_models", {})[model] = entry["price_model"]
        piece = parts.setdefault(model, dict(counts=[0] * 5, quotes=[], usd=None, estimate=None, gap=False))
        # Gemini thinking is priced, but is not part of the executor's total Token counter.
        values = (tokens[0], tokens[2], sum(tokens[3:7]), tokens[1], sum(tokens[:7]))
        for i, n in enumerate(values):
            piece["counts"][i] += n
        if quote and all(k in quote for k, n in zip(usage_costs.FIELDS, tokens) if n):
            public = usage_costs.listed_rates(entry, quote)
            if public not in piece["quotes"]:
                piece["quotes"].append(public)
            guessed = substituted or quote.get("fallback") or entry.get("estimated") or entry.get("price_estimated")
            key = "estimate" if guessed else "usd"
            piece[key] = (piece[key] or 0) + usage_costs._cost(quote, tokens)
        else:
            piece["gap"] = True
    # Keep the unattributed remainder filterable separately from the observed model.
    for portion in row["portions"]:
        if portion.get("uncovered") and portion["model"] not in parts:
            parts[portion["model"]] = dict(counts=portion["counts"], quotes=[], usd=None, estimate=None, gap=True)
    gaps = [p for p in parts.values() if p["gap"]]
    if supplement and len(gaps) == 1:
        gaps[0]["estimate"] = (gaps[0]["estimate"] or 0) + supplement
    # A verified fallback quote may be included in the old amount column.
    exact = sum(p["usd"] or 0 for p in parts.values())
    approx = sum(p["estimate"] or 0 for p in parts.values())
    matches = exact + approx == (amount or 0) + (estimate or 0)
    if matches and approx >= (estimate or 0) and any(p["estimate"] is not None for p in parts.values()):
        estimate, amount = approx, exact if any(p["usd"] is not None for p in parts.values()) else None
    if (len(parts) > 1 and matches and exact == (amount or 0) and approx == (estimate or 0)
            and all(sum(p["counts"][i] or 0 for p in parts.values()) == (v or 0) for i, v in enumerate(counts))):
        row["split_models"] = True
        gap = next((k for k, p in parts.items() if p["gap"]), next(reversed(parts)))
        for name, p in parts.items():
            yield name, p["counts"], p["usd"], p["estimate"], reason if p["gap"] or name == gap else None, p["quotes"]
    else:
        name = next(iter(parts)) if len(parts) == 1 else UNKNOWN
        yield name, counts, amount, estimate, reason, [q for p in parts.values() for q in p["quotes"]]


def _explanation(row, basis, en):
    def text(zh, english):
        return english if en else zh

    notes = []
    model, priced = basis.get("model"), basis.get("priced_as")
    name = {"codex": "Codex", "claude_code": "Claude Code", "gemini": "Gemini"}.get(row["adapter"])
    executor = basis.get("executor")
    if executor == "tokens":
        notes.append(text("按 Token 结构推断执行器", "Executor inferred from token counts"))
    elif executor == "machine":
        notes.append(text("按同机当天记录推断执行器", "Executor inferred from same-day machine history"))
    if basis.get("daily"):
        if basis.get("empty_day"):
            notes.append(text("当天无已计价样本，按 Claude 和 GPT 默认价均值估算",
                              "No priced samples that day, averaged the Claude and GPT defaults"))
        else:
            notes.append(text("按当天全站 Claude 和 GPT 已计价金额除以总 Token 估算",
                              "Site-wide Claude and GPT cost per token for the day"))
    elif model and "model_day" in basis:
        notes.append(text(f"未记录模型，按 {name} 默认模型 {model} 估算", f"Missing model, estimated at {name} default {model}"))
        if day := basis["model_day"]:
            notes.append(text(f"同机同执行器 {day} 实报", f"Reported on this machine and executor on {day}"))
        else:
            notes.append(text("站点默认", "Site default"))
    if priced and (priced != model or basis.get("reference")):
        notes.append(text(f"暂无报价，采用 {priced} " + ("参考价" if basis.get("reference") else "报价"),
                          f"No quote, used {priced} " + ("reference rates" if basis.get("reference") else "rates")))
    if n := basis.get("mean_context"):
        notes.append(text(f"上下文档位未知，按平均每次输入 {n:,} Token 选档",
                          f"Unknown context tier, used mean input of {n:,} tokens per request"))
    elif basis.get("short") or row["reason"] == "no_context":
        notes.append(text("缺少请求次数，按短上下文估算，可能偏低",
                          "Request count unavailable, short context may underestimate cost"))
    if basis.get("counter_conflict"):
        notes.append(text("分项冲突，按总 Token 作输入", "Conflicting counts, treated total as input"))
    elif basis.get("unsplit"):
        notes.append(text("未拆分部分按输入价", "Unsplit tokens at input rate"))
    if ttl := basis.get("write_ttl"):
        notes.append(text(f"缓存写按 {ttl}", f"Cache writes at {ttl}"))
    if basis.get("remaining"):
        notes.append(text("仅补算未覆盖部分", "Only the uncovered portion was estimated"))
    if not notes and basis.get("fallback"):
        notes.append(text(*FALLBACK))
    if not notes:
        entries = token_usage.parse(row["price_info"]).get("estimates")
        for item in entries if isinstance(entries, list) else []:
            if isinstance(item, dict) and isinstance(item.get("priced_as"), str):
                notes.append(text("暂无报价，按 ", "Missing quote, used ") + item["priced_as"])
    return " · ".join(notes) or text("按可用报价或已知用量估算", "Based on available rates or usage")


def finance(parts, factor):
    result = dict(finance_lines=[])
    for part in parts:
        line = dict(model=part["model"], **dict(zip(COUNTERS, part["counts"])), quotes=part.get("quotes", []))
        if part.get("usage_origin") == "session":
            line["pricing_origin"] = "session"
        if part.get("pricing_origin"):
            line["pricing_origin"] = part["pricing_origin"]
        if part.get("no_charge"):
            line["no_charge"] = result["no_charge"] = True
        if "requests" in part:
            line["requests"] = part["requests"]
        if "usd" in part and not part.get("no_charge"):
            line["posting_basis"] = part.get("basis", "receipt")
        for field in ("gap", "gap_model"):
            if part.get(field):
                line[field] = part[field]
        if code := part.get("reason"):
            line["unposted_code"] = code
            if part.get("usage_origin") in ("reported", "legacy", "estimate"):
                line["usage_origin"] = part["usage_origin"]
            line["pending_reason"], line["pending_reason_en"] = usage_finance.REASONS[code]
            line["pending_tokens"] = line["tokens"]
            if line["tokens"] is not None:
                result["pending_tokens"] = result.get("pending_tokens", 0) + line["tokens"]
            for field in ("pending_reason", "pending_reason_en"):
                if line[field] not in result.get(field, ""):
                    result[field] = " · ".join(filter(None, (result.get(field), line[field])))
        else:
            charge = part["usd"]
            line["confirmed_usd"] = charge
            if "official" in part:
                line["listed_usd"] = Decimal(part["official"])
            result["listed_usd"] = result.get("listed_usd", 0) + line.get("listed_usd", charge)
            result["confirmed_usd"] = result.get("confirmed_usd", 0) + charge
            if part.get("priced_as"):
                line["priced_as"] = part["priced_as"]
                result.setdefault("borrowed_prices", {})[line["model"]] = line["priced_as"]
        result["finance_lines"].append(line)
    return result


def posting_bases(parts):
    """What the posted amounts rest on, strongest first."""
    found = {p.get("basis", "receipt") for p in parts if "usd" in p and not p.get("no_charge")}
    return [code for code in settlement_cover.BASES if code in found]


def at_par(row):
    """The primary settles every posted line at the official list price. The channel's own cost stays apart."""
    for piece in row["finance_lines"]:
        if "confirmed_usd" not in piece:
            continue
        listed = piece.get("listed_usd", piece["confirmed_usd"])
        piece.update(official_usd=listed, settlement_usd=listed)
        for field in ("official_usd", "settlement_usd"):
            row[field] = row.get(field, 0) + listed
        if basis := piece.get("posting_basis"):
            piece["settlement_basis"] = basis
            piece["pricing_basis"] = settlement_cover.PRICING_BASES[basis]
            settlement_cover.merge(row.setdefault("settlement_basis", {}), basis, piece.get("tokens"))


def assign(items, selected):
    # Assign the order and its status together, once across all retries and models.
    # Partial orders count as unposted. Confirmed money stays on its own lines.
    for r in selected:
        r["no_charge_orders"] = 0
    if all(r.get("no_charge") for r in items):
        selected[-1].update(orders=1, no_charge_orders=1)
        return
    posted = any(r.get("confirmed_usd") is not None and not r.get("no_charge") for r in selected)
    gap = next((r for r in reversed(selected) if r.get("pending_reason")), None)
    if not posted and gap is None and not all(r.get("no_charge") for r in selected):
        # Nothing ran, so there is neither a counter nor an amount to post.
        for r in selected:
            if r.get("confirmed_usd") is None:
                r["no_charge"] = True
        if all(r.get("no_charge") for r in items):
            selected[-1].update(orders=1, no_charge_orders=1)
            return
    owner = gap or next((r for r in reversed(selected) if not r.get("no_charge")), selected[-1])
    if owner["task_id"] is not None:
        owner["orders"] = 1
        owner["unposted_orders" if gap else "posted_orders"] = 1
        # A model/channel filter can hide the posted sibling of an unposted line.
        if gap and (posted or any(r.get("confirmed_usd") is not None and not r.get("no_charge") for r in items)):
            owner["partial_orders"] = 1
            for row in selected:
                row["partial"] = True
        if any(r.get("missing_tokens") for r in selected) and not any(r.get("tokens") for r in selected):
            owner["missing_orders"] = 1
    elif gap:
        # A public model key has daily request rollups, never synthetic order IDs.
        owner["unposted_batches"] = 1
    first_gap = next((r for r in selected if r["reason"]), None)
    if first_gap:
        first_gap["unpriced"] = 1


BALANCES = (*COUNTERS, "usd", "estimated_usd", "confirmed_usd", "pending_tokens", "orders",
            "posted_orders", "unposted_orders", "partial_orders", "unposted_batches", "unpriced",
            "missing_orders", "missing_tokens", "pending_orders", "no_charge_orders", "listed_usd")


def _bucket(row, line):
    from server.entry_usage import channel
    data = dict(line, **finance(line["portions"], None), task_id=row["task_id"],
                orders=0, unpriced=0, posted_orders=0, unposted_orders=0, partial_orders=0, unposted_batches=0)
    assign([data], [data])
    data["pending_orders"] = int(bool(data.get("pending_reason")))
    labels = {k: data[k] for k in ("model", "pending_reason", "pending_reason_en", "borrowed_prices",
                                   "estimate_basis", "estimate_basis_en") if data.get(k)}
    if bases := posting_bases(line["portions"]):
        labels["posting_basis"] = bases
    labels["channel"] = channel(row["adapter"], row["account"])
    if data.get("pending_reason"):
        labels["codes"] = sorted({p["unposted_code"] for p in data["finance_lines"] if "unposted_code" in p})
    return (json.dumps(labels, ensure_ascii=False, separators=(",", ":")),
            json.dumps([data.get(k) for k in BALANCES], default=str, separators=(",", ":")))


def _post(poster, row, evidence, pieces):
    # The compact projection drops request sizes. Reopen the full record only for a gap.
    full = evidence
    if row.get("original") and any(p.get("reason") for p in pieces):
        full = token_usage.parse(row["original"])
    pieces = poster.post(row, full, pieces)
    entries = evidence.get("entries")
    for piece in pieces:
        if "usd" in piece and "basis" not in piece and not piece.get("no_charge"):
            listed = usage_posting.official(piece, entries, row["adapter"])
            if listed != piece["usd"]:
                piece["official"] = listed
    charges = [p["usd"] for p in pieces if "usd" in p and not p.get("no_charge")]
    return pieces, sum(charges) if charges else Decimal(0) if pieces else None


def _encode(row):
    lines = []
    evidence = token_usage.parse(row["evidence"])
    row["adapter"] = row["inferred"] or row["adapter"]
    row["account"] = row["channel_account"] or row["account"]
    basis = token_usage.parse(row["basis"])
    for model, counts, amount, estimate, reason, quotes in _models(row):
        applied = basis if model in (UNKNOWN, basis.get("model")) or basis.get("daily") else {}
        if model in row.get("fallbacks", ()):
            applied = dict(applied, fallback=True)
        if model in row.get("means", {}):
            applied = dict(applied, mean_context=row["means"][model])
        if model in row.get("ttls", ()):
            applied = dict(applied, write_ttl="5m")
        if model in row.get("price_models", {}):
            applied = dict(applied, model=model, priced_as=row["price_models"][model])
        if estimate is not None and applied.get("quote"):
            quotes.append(applied["quote"])
        pieces = row["portions"]
        if row.get("split_models"):
            if len(pieces) == 1:
                # A whole-lease conflict must remain visible in every affected model.
                pieces = [dict(pieces[0], model=model, counts=counts)]
            else:
                pieces = [p for p in pieces if p["model"] == model]
        poster = row.get("poster")
        if poster:
            pieces, amount = _post(poster, row, evidence, pieces)
            estimate = reason = None
            names = {p["model"] for p in pieces if p.get("gap_model") == model}
            if len(names) == 1 and len({p["model"] for p in pieces}) == 1:
                model = names.pop()
        lines.append(dict(model=model, portions=pieces, **dict(zip(COUNTERS, counts)),
                          usd=amount, estimated_usd=estimate, reason=reason, quotes=quotes,
                          estimate_basis=_explanation(row, applied, False) if estimate is not None else None,
                          estimate_basis_en=_explanation(row, applied, True) if estimate is not None else None,
                          missing_tokens=int(counts[-1] is None and row["pricing"] not in ("unexecuted", "free"))))
    if row.get("poster") and row["adapter"] not in usage_costs.BUCKETS and any(
            p.get("basis") for line in lines for p in line["portions"]):
        row["adapter"] = settlement_cover.executor(None, lines[0]["model"])
    amounts = [p for line in lines for p in line["portions"]]
    posted = (json.dumps([str(sum(charges)) if (charges := [p["usd"] for p in amounts if "usd" in p]) else None, [],
                          {p["model"]: p["priced_as"] for p in amounts if p.get("priced_as")}, 1])
              if row.get("poster") and not any(p.get("reason") for p in amounts) else None)
    bucket = _bucket(row, lines[0]) if len(lines) == 1 and row["part"] == 0 else (None, None)
    return (row["member_id"], row["adapter"], row["account"], basis.get("claude_share") if basis.get("daily") else None,
            json.dumps(lines, default=str, separators=(",", ":"), ensure_ascii=False), *bucket, posted, VERSION,
            row["task_id"], row["part"], row["generation"])


SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_runs_cursor(cursor INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS usage_ledger(
    task_id TEXT, part INTEGER, day TEXT, project TEXT, member_id TEXT,
    adapter TEXT, account TEXT, claude_share TEXT, lines TEXT, bucket TEXT, numbers TEXT,
    version INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0,
    receipt INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS usage_ledger_day ON usage_ledger(day DESC,task_id,part);
CREATE INDEX IF NOT EXISTS usage_ledger_version ON usage_ledger(version,task_id,part,receipt,day,project,member_id);
CREATE INDEX IF NOT EXISTS usage_ledger_complex ON usage_ledger(task_id,version) WHERE bucket IS NULL OR part!=0;
CREATE INDEX IF NOT EXISTS usage_ledger_summary ON usage_ledger(
    day DESC,task_id,part,project,member_id,adapter,claude_share,bucket,numbers);
CREATE TRIGGER IF NOT EXISTS settlement_ledger_changed AFTER UPDATE OF lines ON usage_ledger
WHEN NEW.lines IS NOT OLD.lines
BEGIN
    INSERT INTO internal_dirty_days SELECT owner,NEW.day,1 FROM internal_origin WHERE primary_site=0
        ON CONFLICT(owner,day) DO UPDATE SET version=version+1;
END;
CREATE TRIGGER IF NOT EXISTS ledger_indexed AFTER INSERT ON usage_receipt_status
BEGIN UPDATE usage_ledger SET receipt=2 WHERE task_id=NEW.task_id AND part=NEW.part; END;
CREATE TRIGGER IF NOT EXISTS ledger_unindexed AFTER DELETE ON usage_receipt_status
BEGIN UPDATE usage_ledger SET receipt=1 WHERE task_id=OLD.task_id AND part=OLD.part AND receipt!=0; END;
CREATE TRIGGER IF NOT EXISTS ledger_new BEFORE INSERT ON task_tokens
BEGIN
    INSERT OR IGNORE INTO usage_ledger(task_id,part,day,project)
        VALUES(NEW.task_id,NEW.part,NEW.day,NEW.project);
END;
CREATE TRIGGER IF NOT EXISTS ledger_scope AFTER UPDATE OF project ON task_tokens
BEGIN
    UPDATE usage_ledger SET project=NEW.project WHERE task_id=NEW.task_id AND part=NEW.part;
END;
CREATE TRIGGER IF NOT EXISTS ledger_member BEFORE UPDATE OF member_id ON task_tokens
BEGIN
    UPDATE usage_ledger SET member_id=NULL,version=0,generation=generation+1
        WHERE task_id=NEW.task_id AND part=NEW.part;
END;
CREATE TRIGGER IF NOT EXISTS ledger_remove AFTER DELETE ON task_tokens
BEGIN DELETE FROM usage_ledger WHERE task_id=OLD.task_id AND part=OLD.part; END;
CREATE TRIGGER IF NOT EXISTS ledger_history AFTER UPDATE OF phase ON usage_history
WHEN NEW.phase=2
BEGIN
    UPDATE usage_ledger SET version=0,generation=generation+1 WHERE task_id=NEW.task_id AND part=NEW.part;
END;
"""
CHANGES = (
    ("task_tokens", "UPDATE OF day,host,adapter,account,tokens,input_tokens,output_tokens,cache_read,cache_write,orders"),
    ("usage_usd", "INSERT"),
    ("usage_usd", "UPDATE OF evidence,amount,estimated_amount,incomplete,reason,price_info"),
    ("usage_usd", "DELETE"),
)
PUBLISH = """UPDATE usage_ledger SET member_id=?,adapter=?,account=?,claude_share=?,lines=?,bucket=?,numbers=?,posted=?,version=?
             WHERE task_id=? AND part=? AND generation=?"""


def install(conn):
    fresh = not conn.execute("SELECT 1 FROM sqlite_master WHERE name='usage_ledger'").fetchone()
    conn.executescript(SCHEMA)
    if fresh:
        # Only small identifiers. No receipt reads or financial work during migration.
        conn.execute("""INSERT INTO usage_ledger(task_id,part,day,project,member_id)
                        SELECT task_id,part,day,project,member_id FROM task_tokens""")
    if "posted" not in {r[1] for r in conn.execute("PRAGMA table_info(usage_ledger)")}:
        conn.execute("ALTER TABLE usage_ledger ADD COLUMN posted TEXT")
    conn.executescript(usage_posting.SCHEMA)
    for table, event in CHANGES:
        ref = "OLD" if event == "DELETE" else "NEW"
        extra = ",day=NEW.day" if table == "task_tokens" else f",receipt={int(event != 'DELETE')}"
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS ledger_{table}_{event.split()[0]}
            BEFORE {event} ON {table} BEGIN
            UPDATE usage_ledger SET version=0,generation=generation+1{extra}
            WHERE task_id={ref}.task_id AND part={ref}.part;
        END""")
    install_runs(conn)
    bind(getattr(conn, "_c", conn))


def publish_live(conn, task, part, *, retain_history=False):
    source = read(conn, task, part, live=not retain_history)
    if source:
        with localcontext() as ctx:
            ctx.prec = 72
            try:
                values = _encode(source)
            except Exception as error:
                # A task must be able to finish. The row keeps version 0, so the background rebuild posts it.
                print(f"USAGE_POST_RETRY part={part} error={type(error).__name__}", flush=True)
                return
            conn.execute(PUBLISH, values)


def _publishable(row):
    """One damaged record must not stop the rebuild of all others. Its gap stays visible."""
    try:
        return _encode(dict(row))
    except Exception as error:
        print(f"USAGE_POST_FAILED part={row['part']} error={type(error).__name__}", flush=True)
        row["poster"] = None
        return _encode(row)


def bind(conn):
    """Only the application writer has synchronous hooks. External imports are
    invalidated by persistent SQL triggers and remain resumable without a UDF."""
    def settle(task, part):
        publish_live(conn, task, part)

    # The member column is optional during a legacy schema upgrade. Do not
    # reference NEW.member_id in stored triggers, which would prevent ALTER.
    def attribute(task, part):
        publish_live(conn, task, part, retain_history=True)

    conn.create_function("ar_usage_settle", 2, settle)
    conn.create_function("ar_usage_attribute", 2, attribute)
    conn.execute("""CREATE TEMP TRIGGER IF NOT EXISTS settle_member AFTER UPDATE OF member_id ON main.task_tokens
        BEGIN SELECT ar_usage_attribute(NEW.task_id,NEW.part); END""")
    for table, event in (*CHANGES, ("task_tokens", "INSERT")):
        ref = "OLD" if event == "DELETE" else "NEW"
        conn.execute(f"""CREATE TEMP TRIGGER IF NOT EXISTS settle_{table}_{event.split()[0]}
            AFTER {event} ON main.{table}
            BEGIN SELECT ar_usage_settle({ref}.task_id,{ref}.part); END""")


def read(conn, task, part, *, live=False, pricing=None, poster=None):
    # Historical vs normal only affects the separate overview. Neither changes
    # portions(). Freeze zero and unexecuted using the original ledger's proof.
    evidence = "u.evidence" if live else """CASE WHEN instr(c.projection,'"per_request"')
                THEN c.projection ELSE u.evidence END"""
    sql = f"""SELECT task_tokens.*,u.amount,u.incomplete,u.reason,{evidence} AS evidence,
        u.price_info,u.estimated_amount,NULL AS estimated,h.inferred,h.channel_account,h.supplement,
        h.basis,h.reported,l.generation,{pricing or token_usage._pricing_case(conn)} AS pricing,
        u.task_id IS NOT NULL AS present,u.evidence AS original,f.task_id IS NOT NULL AS indexed_receipt,
        (SELECT estimated FROM gateway_parts g WHERE g.task_id=task_tokens.task_id
            AND g.part=task_tokens.part) AS gateway_estimate
        FROM task_tokens JOIN (SELECT task_id,part,generation FROM usage_ledger) l USING(task_id,part)
        LEFT JOIN usage_usd u USING(task_id,part)
        LEFT JOIN usage_cost_summary c USING(task_id,part)
        LEFT JOIN (SELECT task_id,part,inferred,channel_account,supplement,basis,reported
                   FROM usage_history WHERE phase=2 AND {int(not live)}) h USING(task_id,part)
        LEFT JOIN (SELECT task_id,part FROM usage_receipt_status) f USING(task_id,part)
        WHERE task_tokens.task_id=? AND task_tokens.part=?"""
    cur = conn.execute(sql, ("9999-12-31", task, part))
    row = cur.fetchone()
    if row is not None:
        result = dict(zip((c[0] for c in cur.description), row), poster=poster or usage_posting.Poster(conn))
        if not result["tokens"]:
            from server import usage_backfill
            if usage_backfill.free_part(conn, result):
                result["pricing"] = "free"
            elif result["pricing"] in ("zero", "unexecuted"):
                result["pricing"] = "normal"
        return result


def invalidate(conn):
    """Schedule a complete rebuild, including any in-flight computations."""
    conn.execute("UPDATE usage_ledger SET version=0,generation=generation+1")


def backlog(conn):
    return conn.execute("""SELECT count(*) FROM usage_ledger l INDEXED BY usage_ledger_version WHERE version!=? OR receipt=1""", (VERSION,)).fetchone()[0]


def batch(reader, writer, size):
    keys = reader.execute("""SELECT task_id,part FROM usage_ledger
        WHERE version<? OR version>? LIMIT ?""", (VERSION, VERSION, size)).fetchall()
    if not keys:
        keys = reader.execute("""SELECT task_id,part FROM usage_ledger l INDEXED BY usage_ledger_version
            WHERE receipt=1 LIMIT ?""", (size,)).fetchall()
    if not keys:
        return False
    prepared = []
    pricing = token_usage._pricing_case(reader)
    poster = usage_posting.Poster(reader)
    with localcontext() as ctx:
        ctx.prec = 72
        for task, part in keys:
            row = read(reader, task, part, pricing=pricing, poster=poster)
            if not row:
                continue
            receipt = compact = None
            if row["present"] and not row["indexed_receipt"]:
                evidence = token_usage.parse(row["original"])
                entries = evidence.get("entries")
                pieces = usage_finance._verified_parts(dict(row, pricing="normal", reported=None), evidence)
                needs = usage_costs.needs_requests(evidence) if isinstance(entries, list) else 0
                receipt = (task, part, needs, json.dumps(usage_finance._summary(pieces)))
                if isinstance(entries, list) and len(entries) > 1 and usage_costs._valid_entries(
                        evidence, row["day"], row["adapter"]):
                    compact = row["evidence"] = usage_costs._compact(evidence)
            prepared.append((_publishable(row), receipt, row["present"], compact, row["gateway_estimate"]))
    with writer:
        writer.execute("BEGIN IMMEDIATE")
        for values, receipt, present, compact, gateway in prepared:
            if not writer.execute(PUBLISH, values).rowcount:
                continue
            key = values[-3:-1]
            if not receipt:
                writer.execute("UPDATE usage_ledger SET receipt=? WHERE task_id=? AND part=? AND receipt!=?",
                               (2 if present else 0, *key, 2 if present else 0))
            if receipt:
                writer.execute("INSERT OR REPLACE INTO usage_receipt_status VALUES(?,?,?,?)", receipt)
                if gateway:
                    writer.execute("UPDATE usage_usd SET pending=1 WHERE task_id=? AND part=?", key)
            if compact:
                writer.execute("""INSERT INTO usage_cost_summary(task_id,part,projection) VALUES(?,?,?)
                    ON CONFLICT(task_id,part) DO UPDATE SET projection=excluded.projection""", (*key, compact))
            # The version index is the cursor. Leave the uncommitted suffix
            # for the next pass if this writer is approaching its time budget.
            if getattr(writer, "yield_due", False):
                break
    return True


def install_runs(conn):
    # Even SELECTing a few columns of every task can fault in thousands of
    # payload pages. Populate the small all-time run counts source off-lock.
    fields = "id,kind,project,submitter_member_id,adapter,finished_at,client_key_id"
    if not set(fields.split(",")) <= {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}:
        return
    fresh = not conn.execute("SELECT 1 FROM sqlite_master WHERE name='usage_runs'").fetchone()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS usage_runs(
            id TEXT PRIMARY KEY,project TEXT,submitter_member_id TEXT,adapter TEXT,
            finished_at TEXT,client_key_id TEXT) WITHOUT ROWID;
        CREATE TRIGGER IF NOT EXISTS usage_runs_remove AFTER DELETE ON tasks
        BEGIN DELETE FROM usage_runs WHERE id=OLD.id; END;
        -- Keep persistent triggers compatible with tasks predating member ids.
        -- NULL denotes a write by an external connection, '' a known non-member.
        CREATE TEMP TRIGGER IF NOT EXISTS usage_runs_owner AFTER INSERT ON main.usage_runs
        WHEN NEW.submitter_member_id IS NULL
        BEGIN
            UPDATE usage_runs SET submitter_member_id=COALESCE(
                (SELECT submitter_member_id FROM tasks WHERE id=NEW.id),'') WHERE id=NEW.id;
        END;
    """)
    for event in ("INSERT", "UPDATE OF " + fields):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS usage_runs_{event.split()[0]} AFTER {event} ON tasks
            BEGIN
                DELETE FROM usage_runs WHERE id=NEW.id;
                INSERT INTO usage_runs SELECT NEW.id,NEW.project,NULL,
                    NEW.adapter,NEW.finished_at,NEW.client_key_id WHERE NEW.kind='run';
            END""")
    if fresh:
        conn.execute("INSERT INTO usage_runs_cursor SELECT 0 WHERE EXISTS (SELECT 1 FROM tasks)")


def runs_batch(reader, writer, size=24):
    state = reader.execute("SELECT cursor FROM usage_runs_cursor").fetchone()
    if not state:
        return False
    rows = reader.execute("""SELECT rowid,id,project,COALESCE(submitter_member_id,''),adapter,finished_at,client_key_id
        FROM tasks NOT INDEXED WHERE rowid>? AND kind='run' ORDER BY rowid LIMIT ?""", (state[0], size)).fetchall()
    with writer:
        writer.execute("BEGIN IMMEDIATE")
        if not writer.execute("DELETE FROM usage_runs_cursor WHERE cursor=?", (state[0],)).rowcount:
            return True
        # Live updates insert the newer version in the same transaction. An
        # indexed existence check also prevents resurrecting a deleted task.
        for row in rows:
            writer.execute("""INSERT OR IGNORE INTO usage_runs
                SELECT ?,?,?,?,?,? WHERE EXISTS (SELECT 1 FROM tasks WHERE id=?)""", (*row[1:], row[1]))
            if getattr(writer, "yield_due", False):
                writer.execute("INSERT INTO usage_runs_cursor VALUES(?)", (row[0],))
                break
        else:
            if len(rows) == size:
                writer.execute("INSERT INTO usage_runs_cursor VALUES(?)", (rows[-1][0],))
    return True


def prepare(source, values, previous, posted_at, compact, conn=None):
    """Derive every projection from the same post-repair row, without a writer."""
    task, part = source["task_id"], source["part"]
    row = dict(source, inferred=None, reported=None, channel_account=None, basis=None,
               supplement=None, estimated=None, evidence=values[0], amount=values[1],
               original=values[0], incomplete=values[2], price_info=values[3], reason=values[5], estimated_amount=values[7],
               generation=source["generation"]+1, pricing="normal",
               poster=source.get("poster") or conn and usage_posting.Poster(conn))
    with localcontext() as ctx:
        ctx.prec = 72
        evidence = token_usage.parse(values[0])
        pieces = usage_finance._verified_parts(row, evidence)
        receipt = (usage_costs.needs_requests(evidence), json.dumps(usage_finance._summary(pieces)))
        postings = list(usage_finance.posting_values(task, part, previous, pieces, posted_at)) if previous else []
        if not row["amount"] and not row["tokens"]:
            row["pricing"] = source["pricing"]
        if compact:
            row["evidence"] = compact[0]
        internal = (row["day"], row["adapter"], internal_settlement.task_delta(evidence, pieces, previous))
        return _publishable(row), receipt, postings, internal


def publish(conn, task, part, plan):
    lines, receipt, postings, internal = plan
    if not conn.execute(PUBLISH, lines).rowcount:
        # A newer counter repair must never receive stale finance lines.
        raise sqlite3.IntegrityError("stale usage generation")
    conn.execute("INSERT OR REPLACE INTO usage_receipt_status VALUES(?,?,?,?)", (task, part, *receipt))
    ids = usage_finance.post(conn, postings)
    if internal:
        internal_settlement.post_task(conn, task, part, *internal, ids)


def reclassify(conn, task, part, sql, args, reason, *, idle_evidence=None):
    """Price validation and idle-lease reviews can change a reason without a new charge."""
    if not hasattr(conn, "reader") or conn.in_transaction:
        # The application writer has synchronous triggers. A task being
        # recovered for the first time is already in _publish_task's batch.
        return conn.execute(sql, args).rowcount
    row = read(conn, task, part, live=True)
    if not row or not row["present"]:
        return 0
    generation = row["generation"]
    row["generation"] += 1
    if idle_evidence is not None:
        row.update(evidence=idle_evidence, incomplete=0, reason=reason, price_info=None, pricing="unexecuted")
    elif row["amount"] is None:
        row.update(incomplete=1, reason=reason)
    elif row["incomplete"]:
        row["reason"] = reason
    with localcontext() as ctx:
        ctx.prec = 72
        data = token_usage.parse(row["evidence"])
        parts = usage_finance._verified_parts(dict(row, pricing="normal"), data)
        needs = usage_costs.needs_requests(data) if isinstance(data.get("entries"), list) else 0
        plan = (_publishable(row), (needs, json.dumps(usage_finance._summary(parts))), (), None)
    with conn.transaction():
        if not conn.execute("SELECT 1 FROM usage_ledger WHERE task_id=? AND part=? AND generation=?",
                            (task, part, generation)).fetchone() or not conn.execute(sql, args).rowcount:
            return 0
        publish(conn, task, part, plan)
        return 1
