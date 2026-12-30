"""执行模型: which model a run task really ran on, per lease, from the executor's own structured events.

Trusted sources (and nothing else):
  claude_code  {"type": "system", "subtype": "init", "model": ..}   the CLI's session start
               {"type": "assistant", "message": {"model": ..}}     each reply as the API returned it
               {"type": "result", "modelUsage": {<model>: ..}}     only when neither of the above was seen
  gemini       {"type": "gemini.init", "model": "gemini-..."} (normalized CLI init only)
  codex        {"msg": {"type": "session_configured", "model": ..}} (older codex JSONL)
               {"type": "thread.started" | "turn.started", "model": ..} (if a codex reports it there)
               turn.completed or response.completed metadata, live generation only (confirmation)
Only structured stdout of the task's own lease confirms execution. Free text, prompts, tool output,
quota probes and machine info are never read. Codex start fields are legacy names or intent only.
worker.launch is request evidence only and never enters the metering stream.

Stored in tasks.run_models (JSON list, one entry per lease that sent events):
  {"lease": <tasks.leased_at of that lease | "e<event id>" | "legacy">, "adapter": .., "worker_id": ..,
   "models": [..], "usage": [..]}
The API gets `exec_model` (see view): bounded metadata only, never the events themselves.

exec_model_v1 (common/exec_model_report.py): a worker with that feature also reports, per lease,
  entry["exec_report"] = {"requested": {"model", "reasoning_effort"}, "reported": {source, model, ..} | None,
                          "at": .., "executor_lease": ..}
requested None = the CLI's own config default. Claude's actual model is its system/init model, Codex's the
last turn_context of the session rollout. It is shown in exec_model (reported/requested/confirmation/
effort_state and `card`. For billing, usage_costs reads the stored entries, never the view: Codex keeps
  entry["rollout"] = {"executor_lease": .., "models": [every distinct rollout.turn_context model of that generation]}
and a model-less turn.completed of that same executor lease is priced with it only when there is exactly one.
Requested models (worker.launch, requested) are never billing evidence.
tasks.exec_model_v1 (set at lease) tells an old executor (卡片: 执行器版本过旧，升级后上报) from one that has
simply not reported yet (未上报).
"""
from common import codex_reporting, exec_model_report

import json
import re
from typing import Any, Optional

from server import console_batch

MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,79}")
GEMINI_MODEL = re.compile(r"gemini-[A-Za-z0-9][A-Za-z0-9._-]{0,72}")
MAX_MODELS = 6
MAX_ENTRIES = 20
SCAN_KINDS = ("leased", "requeued", "lease_returned")


def _ok(name: Any) -> Optional[str]:
    if isinstance(name, str) and MODEL_RE.fullmatch(name) and name != "<synthetic>":
        return name
    return None


def models_in(adapter: Optional[str], payload: Any) -> tuple[list, list]:
    """(models, usage-only models) a single stdout payload reports, by the executor's structured fields."""
    if not isinstance(payload, dict):
        return [], []
    t = payload.get("type")
    if adapter == "gemini":
        m = payload.get("model")
        if (t == "gemini.init" and payload.get("role") != "tool" and not payload.get("tool_call_id")
                and isinstance(m, str) and GEMINI_MODEL.fullmatch(m)):
            return [m], []
        return [], []
    if adapter == "claude_code":
        if t == "system" and payload.get("subtype") == "init":
            m = _ok(payload.get("model"))
            return ([m] if m else []), []
        if t == "assistant" and isinstance(payload.get("message"), dict):
            m = _ok(payload["message"].get("model"))
            return ([m] if m else []), []
        if t == "result" and isinstance(payload.get("modelUsage"), dict):
            return [], [m for m in map(_ok, payload["modelUsage"]) if m][:MAX_MODELS]
        return [], []
    if adapter == "codex":
        # Preserve legacy start-event names for old clients. Only live,
        # generation-bound completions can populate confirmed evidence.
        info = codex_reporting.metadata(payload)
        if info and info[0] != "reported" and (model := info[2].get("model")):
            return [model], []
    return [], []


def reported_events(raw: Any) -> list:
    """Optional /complete evidence for metered stdout lost in transport: the original structured
    payloads of reported metadata, validated with the same metadata rules as stdout.
    Request fields, config and free text are never accepted here."""
    if not isinstance(raw, list) or not 0 < len(raw) <= codex_reporting.MAX_RECOVERED:
        return []
    events = []
    positions = set()
    for payload in raw:
        if not (clean := codex_reporting.reported_payload(payload)):
            continue
        event = {"kind": "stdout", "payload": clean}
        if "usage_batch" in payload or "usage_index" in payload:
            seq, index = payload.get("usage_batch"), payload.get("usage_index")
            if not codex_reporting.valid_batch(seq) or type(index) is not int or not 0 <= index < 2**31:
                continue
            if (seq, index) in positions:
                return []  # conflicting claims for a single completion cannot be resolved
            positions.add((seq, index))
            event.update(usage_batch=seq, usage_index=index)
        events.append(event)
    return events


def _add(entry: dict, models: list, usage: list) -> bool:
    changed = False
    for key, names in (("models", models), ("usage", usage)):
        have = entry.setdefault(key, [])
        if not isinstance(have, list):
            have = entry[key] = []
        for m in names:
            if m not in have and len(have) < MAX_MODELS:
                have.append(m)
                changed = True
    return changed


def load(t: dict) -> Optional[list]:
    raw = t.get("run_models")
    if raw is None:
        return None
    try:
        v = json.loads(raw)
        return [e for e in v if isinstance(e, dict)] if isinstance(v, list) else []
    except (ValueError, TypeError, RecursionError):
        return []


def backfill(db, t: dict) -> list:
    """Rebuild from the events still stored (a task from before this field, or one in flight at upgrade)."""
    entries, cur, closed = [], None, False
    rows = db.all("""SELECT id, kind, payload, l.event_id FROM events e
                     LEFT JOIN token_leases l ON l.event_id=e.id WHERE task_id=? AND
                     (kind IN ('leased','requeued','lease_returned','succeeded','failed','cancelled')
                     OR (kind='stdout' AND payload LIKE '%"model%')) ORDER BY id""", t["id"])
    for r in rows:
        try:
            p = json.loads(r["payload"]) if r["payload"] else None
        except (ValueError, TypeError, RecursionError):
            p = None
        if r["kind"] in ("succeeded", "failed", "cancelled"):
            break
        if r["kind"] == "leased":
            p = p if isinstance(p, dict) else {}
            cur = {"lease": "e%d" % r["id"], "adapter": p.get("adapter") if isinstance(p.get("adapter"), str) else None,
                   "worker_id": p.get("worker_id") if isinstance(p.get("worker_id"), str) else None,
                   "models": [], "usage": []}
            entries.append(cur)
            closed = cur["adapter"] == "gemini" and r["event_id"] is None
        elif r["kind"] in ("requeued", "lease_returned"):
            closed = True
        elif cur is not None and not closed and (cur["adapter"] != "gemini" or cur["worker_id"]):
            _add(cur, *models_in(cur["adapter"], p))
    if cur is not None and not closed:   # the lease the task still holds (or finished on)
        cur["lease"] = t.get("leased_at") or "legacy"
    return entries[-MAX_ENTRIES:]


def ensure(db, t: dict) -> list:
    """The stored entries; built once from events if the task has none yet. Never for a task that never ran."""
    entries = load(t)
    if entries is not None:
        return entries
    if t.get("kind", "run") != "run" or not t.get("started_at"):
        return []
    entries = backfill(db, t)
    db.run("UPDATE tasks SET run_models=? WHERE id=? AND run_models IS NULL", json.dumps(entries), t["id"])
    t["run_models"] = json.dumps(entries)
    return entries


def machine_report(db, host):
    batch = console_batch.current()
    row = (batch.row("codex_confirmed", "codex:confirmed:" + host) if batch else
           db.one("SELECT value FROM meta WHERE key=?", "codex:confirmed:" + host))
    return json.loads(row["value"]) if row else {"state": "unreported"}


def _reported_seqs(entry: dict, evidence: list) -> list:
    """Batch sequence per reported fact (None when it did not come from a numbered batch)."""
    seqs = entry.get("reported_seq")
    if not isinstance(seqs, list) or len(seqs) != len(evidence):
        seqs = entry["reported_seq"] = [None] * len(evidence)
    return seqs


def _same_fact(left, right):
    return all(left.get(k) == right.get(k) for k in ("source", "model", "reasoning_effort"))


def _observe(db, entry, payload, generation, at, host, batch=None):
    info = codex_reporting.metadata(payload)
    if not info or not info[2]:
        return False
    stage, source, data = info
    evidence = entry.setdefault(stage, [])
    seqs = _reported_seqs(entry, evidence) if stage == "reported" else None
    fact = {"source": source, **data}
    index = len(evidence)
    if stage == "reported" and batch is not None:
        # Numbered transport order: a late lower batch goes before the higher
        # batches that arrived first, so it never becomes the latest fact.
        index = next((i for i, seq in enumerate(seqs) if seq is not None and seq > batch), len(evidence))
    # Equal observations on opposite sides of a gap must retain their positions.
    # A different observation may still arrive between them.
    if (index and _same_fact(evidence[index - 1], fact)
            and (seqs is None or batch is None or seqs[index - 1] == batch)):
        return False
    fact.update(at=at, executor_lease=generation)
    evidence.insert(index, fact)
    if seqs is not None:
        seqs.insert(index, batch)
    is_last = index == len(evidence) - 1
    if len(evidence) > MAX_MODELS:
        # Keep the worker's launch request even across many CLI turn.started records.
        drop = 1 if evidence[0].get("source") == "worker.launch" else 0
        del evidence[drop]
        if seqs is not None:
            del seqs[drop]
    if stage == "reported" and "model" in data:
        _add(entry, [data["model"]], [])
    if stage == "reported" and host:
        report = machine_report(db, host)
        if is_last:
            # Only the last fact in transport order is the machine's latest: a late
            # earlier batch must not move it back.
            report.update(state="reported" if "model" in fact else "unreported", latest=fact)
        if "model" in fact:
            report.setdefault("first_confirmed_at", at)
            if "reasoning_effort" in fact:
                report.setdefault("first_pair_confirmed_at", at)
                if fact["model"] == "gpt-6.3-astra" and fact["reasoning_effort"] == "ultra":
                    report.setdefault("first_target", fact)
        db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
               "codex:confirmed:" + host, json.dumps(report))
    return True


def _latest(entry):
    facts = entry.get("reported", [])
    return facts[-1] if facts else {}


def _codex_view(entry):
    # Keep partial observations in history without joining fields across turns.
    latest = _latest(entry)
    facts = entry.get("reported", [])
    reported = [f for i, f in enumerate(facts) if i == len(facts) - 1 or not _same_fact(f, facts[i + 1])]
    return {"confirmation": "reported" if "model" in latest else "unreported",
            "reasoning_effort": latest.get("reasoning_effort"),
            "effort_state": "reported" if "reasoning_effort" in latest else "unreported",
            "reported": reported, **{key: entry.get(key, []) for key in ("configured", "requested")}}


def by_batch(events: list, delivery) -> dict:
    """Group recovered reported envelopes by the numbered batch carrying the same observation."""
    last, batches = delivery or (0, {})
    known = [(seq, codex_reporting.reported_payload(item)) for seq, items in sorted(batches.items())
             for item in items]
    groups = {}
    for event in events:
        seq = event.get("usage_batch")
        if seq is None:
            seq = next((s for s, other in known if other == event["payload"]), None)
        elif seq > last:
            continue
        groups.setdefault(seq, []).append(event)
    return groups


def restore_effort(items: list, events: list) -> None:
    """A byte-limited replay may omit effort. Restore it only at the exact original position."""
    for event in events:
        index = event.get("usage_index")
        if index is None or index >= len(items):
            continue
        item = items[index]
        info = codex_reporting.metadata(item)
        _, source, data = codex_reporting.metadata(event["payload"])
        if (info and info[1] == source and info[2].get("model") == data.get("model")
                and "reasoning_effort" not in info[2] and "reasoning_effort" in data):
            item.get("response", item)["reasoning_effort"] = data["reasoning_effort"]


def on_events(db, t: dict, events: list, *, generation=None, at=None, host=None, request=None,
              batch=None) -> None:
    """Accept a worker request only with a current executor generation, never from stdout.
    batch is the numbered transport sequence of this packet (None when unnumbered)."""
    stdout = [e.get("payload") for e in events if e.get("kind") == "stdout"]
    launch = codex_reporting.launch_fields(request) if t.get("adapter") == "codex" and generation and at else {}
    if not (stdout or launch) or not t.get("leased_at"):
        return
    entries = ensure(db, t)
    entry = next((x for x in entries if x.get("lease") == t["leased_at"]
                  and x.get("adapter") == t.get("adapter") and x.get("worker_id") == t.get("worker_id")), None)
    # A free return can reuse worker, attempt and even the timestamp. Archive
    # the previous generation under its scheduler event ID, as in backfill.
    if entry and generation and t.get("adapter") == "codex":
        prior = next((fact.get("executor_lease") for stage in ("requested", "reported", "configured")
                      for fact in entry.get(stage, []) if type(fact.get("executor_lease")) is int), None)
        if not prior and type((entry.get("exec_report") or {}).get("executor_lease")) is int:
            prior = entry["exec_report"]["executor_lease"]
        if prior and prior != generation:
            entry["lease"] = f"e{prior}"
            entry = None
    changed = False
    if entry is None:
        entry = {"lease": t["leased_at"], "adapter": t.get("adapter"), "worker_id": t.get("worker_id"),
                 "models": [], "usage": []}
        entries.append(entry)
        changed = True
    if launch:
        # The same launch accompanies live packets and /complete. Retain its
        # original receipt time even if turn.started has since reported intent.
        requests = entry.setdefault("requested", [])
        if not any(r.get("source") == "worker.launch" for r in requests):
            requests.insert(0, dict(source="worker.launch", at=at, executor_lease=generation, **launch))
            del requests[MAX_MODELS:]
            changed = True
    # A fresh backfill may already include this batch. _add is idempotent.
    for p in stdout:
        if entry["adapter"] == "codex" and generation and at:
            changed = _observe(db, entry, p, generation, at, host, batch) or changed
            continue
        changed = _add(entry, *models_in(entry.get("adapter"), p)) or changed
    if changed:
        entries = entries[-MAX_ENTRIES:]
        db.run("UPDATE tasks SET run_models=? WHERE id=?", json.dumps(entries), t["id"])
        t["run_models"] = json.dumps(entries)


def on_exec_report(db, t: dict, report: dict, *, at, generation=None) -> None:
    """Store a validated exec_model_v1 report (exec_model_report.read) on the lease the task holds."""
    if not t.get("leased_at") or t.get("adapter") not in exec_model_report.ADAPTERS or not report:
        return
    entries = ensure(db, t)
    entry = next((x for x in entries if x.get("lease") == t["leased_at"]
                  and x.get("adapter") == t.get("adapter") and x.get("worker_id") == t.get("worker_id")), None)
    if entry and generation and t.get("adapter") == "codex":
        # Same archiving rule as on_events: a free return can reuse worker, attempt and timestamp.
        prior = next((fact.get("executor_lease") for stage in ("requested", "reported", "configured")
                      for fact in entry.get(stage, []) if type(fact.get("executor_lease")) is int), None)
        if not prior and type((entry.get("exec_report") or {}).get("executor_lease")) is int:
            prior = entry["exec_report"]["executor_lease"]
        if prior and prior != generation:
            entry["lease"] = f"e{prior}"
            entry = None
    if entry is None:
        entry = {"lease": t["leased_at"], "adapter": t.get("adapter"), "worker_id": t.get("worker_id"),
                 "models": [], "usage": []}
        entries.append(entry)
    fact = report["reported"] or {}
    rollout_changed = False
    if (entry["adapter"] == "codex" and type(generation) is int and fact.get("model")
            and fact.get("source") == exec_model_report.SOURCES["codex"]):
        # Every distinct turn_context model this executor generation reported, not just the latest:
        # usage_costs prices a model-less completion only when the lease saw exactly one.
        seen = entry.get("rollout") if isinstance(entry.get("rollout"), dict) else {}
        if seen.get("executor_lease") != generation or not isinstance(seen.get("models"), list):
            seen = {"executor_lease": generation, "models": []}
        if fact["model"] not in seen["models"]:
            # Past MAX_MODELS the list stays full: more than one model either way.
            seen["models"] = (seen["models"] + [fact["model"]])[:MAX_MODELS]
            entry["rollout"] = seen
            rollout_changed = True
    old = entry.get("exec_report") if isinstance(entry.get("exec_report"), dict) else {}
    if (old.get("requested") == report["requested"] and old.get("reported") == report["reported"]
            and not rollout_changed):
        return
    entry["exec_report"] = {"requested": report["requested"], "reported": report["reported"], "at": at}
    if generation:
        entry["exec_report"]["executor_lease"] = generation
    if entry["adapter"] == "claude_code" and fact.get("model"):
        _add(entry, [fact["model"]], [])   # the init model, also when its stdout line was lost
    entries = entries[-MAX_ENTRIES:]
    db.run("UPDATE tasks SET run_models=? WHERE id=?", json.dumps(entries), t["id"])
    t["run_models"] = json.dumps(entries)


def _exec_report(entry) -> Optional[dict]:
    r = entry.get("exec_report") if isinstance(entry, dict) else None
    return r if isinstance(r, dict) and isinstance(r.get("requested"), dict) else None


def _with_rollout(entry: dict) -> dict:
    """Codex: the rollout turn_context joins the reported facts the API shows, ordered by receipt time.
    A view-only copy; the stored entry (and every billing reader of it) is unchanged."""
    r = _exec_report(entry)
    if entry.get("adapter") != "codex" or not r or not isinstance(r.get("reported"), dict):
        return entry
    fact = {**r["reported"], "at": r.get("at")}
    if type(r.get("executor_lease")) is int:
        fact["executor_lease"] = r["executor_lease"]
    facts = [f for f in entry.get("reported", []) if isinstance(f, dict)]
    if fact in facts:   # already merged
        return entry
    facts.append(fact)
    facts.sort(key=lambda f: str(f.get("at") or ""))
    return {**entry, "reported": facts}


def _claude_view(entry: dict) -> dict:
    """The same verification fields Codex has, from the exec_model_v1 report (Claude has no effort in init)."""
    r = _exec_report(entry) or {}
    fact = r.get("reported") if isinstance(r.get("reported"), dict) else None
    reported = [{**fact, "at": r.get("at")}] if fact and fact.get("model") else []
    requested = ([{"source": "worker.launch", "at": r.get("at"),
                   **{k: v for k, v in r["requested"].items() if v is not None}}] if r else [])
    return {"confirmation": "reported" if reported else "unreported", "reasoning_effort": None,
            "effort_state": "unreported", "reported": reported, "configured": [], "requested": requested}


def card(state: str, adapter: Optional[str], entry: Optional[dict], capable: Optional[bool]) -> Optional[dict]:
    """任务卡片: 请求模型 / 请求推理强度 / 实际模型 / 实际推理强度, raw values plus the text to show.
    capable: whether the executor holding this lease has exec_model_v1 (False: an old executor)."""
    E = exec_model_report
    keys = ("requested_model", "requested_effort", "actual_model", "actual_effort")
    if state == "pending":
        return {"reporter": "pending", **dict.fromkeys(keys), "text": dict.fromkeys(keys, E.PENDING_TEXT)}
    if adapter not in E.ADAPTERS:
        return None
    entry = entry or {}
    r = _exec_report(entry)
    values = dict.fromkeys(keys)
    if r:
        values["requested_model"] = r["requested"].get("model")
        values["requested_effort"] = r["requested"].get("reasoning_effort")
    else:
        # An older Codex worker still sent its launch options; that is a real request, not a guess.
        launch = next((f for f in entry.get("requested", []) if isinstance(f, dict)
                       and f.get("source") == "worker.launch"), {})
        values["requested_model"] = launch.get("model")
        values["requested_effort"] = launch.get("reasoning_effort")
    fact = r.get("reported") if r and isinstance(r.get("reported"), dict) else {}
    if adapter == "codex":
        latest = _latest(_with_rollout(entry)) if (fact or entry.get("reported")) else {}
        values["actual_model"] = fact.get("model") or latest.get("model")
        values["actual_effort"] = fact.get("reasoning_effort") or latest.get("reasoning_effort")
    else:
        names = _names(entry)
        values["actual_model"] = fact.get("model") or (names[0] if names else None)
    missing = E.LEGACY_TEXT if not r and capable is False else E.UNREPORTED_TEXT
    text = {}
    for key in keys:
        if values[key]:
            text[key] = values[key]
        elif key.startswith("requested") and r:
            text[key] = E.DEFAULT_TEXT          # nothing passed: the CLI used its own config
        elif key == "actual_effort" and adapter == "claude_code":
            text[key] = E.NOT_PROVIDED_TEXT     # Claude's init carries no reasoning effort
        else:
            text[key] = missing
    reporter = "reported" if r else "legacy" if capable is False else "waiting"
    return {"reporter": reporter, **values, "text": text}


def _names(entry: dict) -> list:
    if entry.get("adapter") == "codex" and any(k in entry for k in ("reported", "configured", "requested")):
        return [model] if (model := _latest(entry).get("model")) else []
    if entry.get("adapter") == "gemini":
        names = entry.get("models")
        if not isinstance(names, list):
            return []
        return [m for m in names if isinstance(m, str) and GEMINI_MODEL.fullmatch(m)][:MAX_MODELS]
    return list(entry.get("models") or []) or list(entry.get("usage") or [])


def view(t: dict) -> Optional[dict]:
    """exec_model for the API. state: pending (待分配) | reported | unreported (未上报).
    current: the models of the lease the task holds or ended on; attempts: every recorded lease, oldest first.
    card: the four task-card fields (see card)."""
    if t.get("kind", "run") != "run":
        return None
    entries = [_with_rollout(e) for e in load(t) or []]
    attempts = [{"adapter": e.get("adapter"), "models": _names(e)} for e in entries]
    for attempt, entry in zip(attempts, entries):
        if entry.get("adapter") == "codex":
            attempt.update(_codex_view(entry))
        elif entry.get("adapter") == "claude_code" and _exec_report(entry):
            attempt.update(_claude_view(entry))   # only from an exec_model_v1 executor
    key = t.get("leased_at") or "legacy"
    current = None
    if t.get("worker_id") and t.get("status") != "queued":   # a requeue clears worker_id: nothing is current
        current = next((i for i, e in enumerate(entries) if e.get("lease") == key
                        and (not t.get("adapter") or e.get("adapter") == t["adapter"])
                        and (not e.get("worker_id") or e.get("worker_id") == t["worker_id"])), None)
    if t.get("status") == "queued":
        state, models = "pending", []
    else:
        models = attempts[current]["models"] if current is not None else []
        state = "reported" if models else "unreported"
    adapter = None if state == "pending" else attempts[current]["adapter"] if current is not None else t.get("adapter")
    entry = entries[current] if current is not None else {}
    extra = (_codex_view(entry) if adapter == "codex"
             else _claude_view(entry) if adapter == "claude_code" and _exec_report(entry) else {})
    # NULL: leased before exec_model_v1 existed, i.e. by an executor without it.
    return {**extra, "state": state, "models": models, "adapter": adapter,
            "current": current, "attempts": attempts,
            "card": card(state, adapter, entry, bool(t.get("exec_model_v1")))}
