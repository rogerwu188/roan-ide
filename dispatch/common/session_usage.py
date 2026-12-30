"""usage_backfill_v1: models and token counts of one finished run, read from the executor's own local session record.

Worker side only. The server names the run (task, part, executor lease), its native session id and the time
window of that lease; this module reads the session and its verified subagents and returns model names and integer counters,
nothing else. Prompts, replies, tool output, paths, accounts and keys never leave this module.

  codex        $CODEX_HOME/sessions/YYYY/MM/DD/rollout-*-<thread id>.jsonl
               session_meta.payload.id must be the thread id; models: turn_context.payload.model inside the
               window; usage: event_msg/token_count info.last_token_usage inside the window, one per change
               of info.total_token_usage (a repeated token_count adds nothing).
  claude_code  $CLAUDE_CONFIG_DIR/projects/*/<session id>.jsonl (default ~/.claude)
               assistant lines with this sessionId inside the window; message.model and message.usage, the
               last line of each message.id only (streamed blocks repeat the same message).

A resumed or continued session shares the file: only records whose own timestamp lies inside the lease window
count. Anything that cannot be matched returns a status instead of numbers; the server keeps the gap.
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from common import codex_reporting, exec_model_report

FEATURE = "usage_backfill_v1"
MAX_BYTES = 256 * 1024 * 1024        # never read an unbounded file
MAX_MODELS = 6
STATUSES = ("ok", "no_session", "mismatch", "no_records", "bad_usage", "ambiguous_model")
_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{7,63}")


def _count(n) -> bool:
    return type(n) is int and 0 <= n < 2**60


def parse_time(value) -> Optional[datetime]:
    if not isinstance(value, str) or not 10 <= len(value) <= 40:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _lines(path: Path, *, codex=False, busy=None):
    out = []
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        with path.open("rb") as stream:
            for raw in stream:
                if stream.tell() > MAX_BYTES or (busy and busy()):
                    return None
                if codex and not any(tag in raw for tag in (
                        b"session_meta", b"turn_context", b"token_count", b"new_thread_id", b"receiver_thread_id")):
                    continue
                try:
                    obj = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(obj, dict):
                    continue
                if codex:
                    if (obj.get("type") in ("session_meta", "turn_context", "event_msg")
                            or obj.get("record_type") == "turn_context"):
                        out.append(obj)
                else:
                    # Retain no transcript content while joining subagent files.
                    msg = obj.get("message")
                    msg = msg if isinstance(msg, dict) else {}
                    out.append(dict(sessionId=obj.get("sessionId"), timestamp=obj.get("timestamp"), type=obj.get("type"),
                                    message={k: msg[k] for k in ("id", "model", "usage", "role") if k in msg}))
    except OSError:
        return None
    return out


def _inside(obj, since, until) -> Optional[bool]:
    stamp = parse_time(obj.get("timestamp"))
    if stamp is None:
        return None
    return since <= stamp <= until


# -- Codex ------------------------------------------------------------------------------------------

def find_codex(thread_id, home: Path) -> Optional[Path]:
    return exec_model_report.find_rollout(thread_id, home)


MAX_REQUESTS = 4096


def _codex_usage(u):
    counts = codex_reporting.counters(u)
    if not counts:
        return
    raw, out, read, half, long = counts
    total = u.get("total_tokens", raw + out)
    if _count(total) and total == raw + out:
        return [raw, out, read, half or 0, long or 0]


def _parent(meta):
    source = meta.get("source")
    agent = source.get("subagent") if isinstance(source, dict) else None
    spawn = agent.get("thread_spawn") if isinstance(agent, dict) else None
    return spawn.get("parent_thread_id") if isinstance(spawn, dict) else meta.get("parent_thread_id")


def _children(path, since, until, busy):
    """Index only session headers near this run. Never infer parentage from cwd or time."""
    children = {}
    if path.parent.parent.parent.parent.name != "sessions":
        return children
    root = path.parents[3]
    day = since.date() - timedelta(days=1)
    # The rollout directory uses local time. A resumed older child is also
    # discoverable by a parent-side collab event (checked against its header).
    while day <= until.date() + timedelta(days=1) and day <= since.date() + timedelta(days=32):
        for candidate in (root / day.strftime("%Y/%m/%d")).glob("rollout-*.jsonl"):
            if busy and busy():
                return {}
            try:
                if candidate.is_symlink() or candidate.stat().st_mtime < since.timestamp():
                    continue
                with candidate.open("rb") as stream:
                    header = json.loads(stream.readline(256 * 1024))
                if not isinstance(header, dict) or header.get("type") != "session_meta":
                    continue
                meta = header.get("payload")
                parent = _parent(meta) if isinstance(meta, dict) else None
                if isinstance(parent, str) and isinstance(meta.get("id"), str) and _SESSION.fullmatch(meta["id"]):
                    children.setdefault(parent, {})[meta["id"]] = candidate
            except (OSError, ValueError, RecursionError):
                continue
        day += timedelta(days=1)
    return children


def _bounds(lines, since, until, opened):
    """First day of *each thread* carries its two numeric checkpoints.
    No thread IDs leave the rollout reader. A truncated resume has no
    inferred zero and can only be reconciled against a saved predecessor.
    """
    baseline = [0] * 5 if opened and since <= opened <= until else None
    end = None
    for obj in lines:
        p = obj.get("payload")
        if obj.get("type") != "event_msg" or not isinstance(p, dict) or p.get("type") != "token_count":
            continue
        info = p.get("info")
        if not isinstance(info, dict) or info.get("total_token_usage") is None:
            continue
        stamp = parse_time(obj.get("timestamp"))
        if not stamp or stamp > until:
            continue
        total = _codex_usage(info["total_token_usage"])
        if stamp < since:
            baseline = total
        else:
            end = total
    return baseline, end


def _codex_calls(lines, since, until, *, child):
    previous = model = None
    seen = set()
    for obj in lines:
        inside = _inside(obj, since, until)
        if (ctx := exec_model_report.turn_context(obj)) is not None:
            if inside:
                model = ctx.get("model")
                if model and "/" in model:
                    raise ValueError
                yield model, None, None
            continue
        p = obj.get("payload")
        if obj.get("type") != "event_msg" or not isinstance(p, dict) or p.get("type") != "token_count":
            continue
        info = p.get("info")
        if not isinstance(info, dict):
            continue
        total = _codex_usage(info.get("total_token_usage"))
        before = previous
        if total is not None:
            previous = total
        if not inside or (total is not None and total == before):
            continue
        last = info.get("last_token_usage")
        counts = _codex_usage(last)
        if (counts is None and total and before and isinstance(last, dict)
                and "cached_input_tokens" not in last and "cached_tokens" not in last):
            delta = [a - b for a, b in zip(total, before)]
            if min(delta) >= 0 and _codex_usage(dict(last, cached_input_tokens=delta[2])) == delta:
                counts = delta
        if counts is not None and not any(counts):
            continue  # startup/rate-limit metadata, no billable call
        if counts is None or (child and not model):
            raise ArithmeticError
        # Replayed suffixes may repeat several events, not just the final
        # counters. Equal requests with different cumulative counters survive.
        key = (obj["timestamp"], tuple(total or ()), tuple(counts))
        if key in seen:
            continue
        seen.add(key)
        yield model, parse_time(obj["timestamp"]).date().isoformat(), counts


def codex_segment(path: Optional[Path], thread_id: str, since: datetime, until: datetime,
                  *, by_request=False, busy=None) -> dict:
    if path is None:
        return {"status": "no_session"}
    children = _children(path, since, until, busy) if by_request else {}
    queue, visited = [(path, thread_id, None)], set()
    models, rows, size = [], [], 0
    for file, thread, parent in queue:
        if thread in visited:
            continue
        visited.add(thread)
        lines = _lines(file, codex=True, busy=busy)
        if lines is None:
            return {"status": "no_session"}
        header = next((o for o in lines if o.get("type") == "session_meta"), {})
        meta = header.get("payload")
        if not isinstance(meta, dict) or meta.get("id") != thread or (parent and _parent(meta) != parent):
            return {"status": "mismatch"}
        # A fork may copy the parent's history, including this very lease.
        opened = parse_time(meta.get("timestamp")) or parse_time(header.get("timestamp"))
        start = max(since, opened) if parent and opened else since
        if parent and opened:
            # A fork can contain a copy of the parent's counters. They
            # predate the child's creation, so they cannot seed its delta
            # or suppress its first equal-sized request as a repeated event.
            lines = [o for o in lines if (parse_time(o.get("timestamp")) or opened) >= opened]
        if by_request:
            linked = children.get(thread, {})
            for obj in lines:
                event = obj.get("payload")
                if (obj.get("type") != "event_msg" or not isinstance(event, dict)
                        or not _inside(obj, start, until) or not str(event.get("type")).startswith("collab_")):
                    continue
                for key in ("new_thread_id", "receiver_thread_id"):
                    other = event.get(key)
                    if (isinstance(other, str) and other not in linked and other not in visited
                            and len(path.parents) >= 5 and (found := find_codex(other, path.parents[4]))):
                        linked[other] = found
            queue.extend((f, child, thread) for child, f in linked.items())
        first = len(rows)
        try:
            for model, day, counts in _codex_calls(lines, start, until, child=bool(parent)):
                if model and model not in models:
                    models.append(model)
                if not counts:
                    continue
                size += 1
                if by_request and size > MAX_REQUESTS:
                    return {"status": "bad_usage"}
                # Keep sequential groups so A/B/A and retry boundaries are reproducible.
                if (not rows or (by_request and len(rows) == first) or rows[-1]["day"] != day or (by_request and
                        (rows[-1].get("model") != model or bool(rows[-1].get("child")) != bool(parent)))):
                    row = dict(day=day, input_tokens=0, cached_input_tokens=0, output_tokens=0)
                    if by_request:
                        row.update(requests=[])
                        if model:
                            row["model"] = model
                        if parent:
                            row["child"] = True
                    rows.append(row)
                row = rows[-1]
                if by_request:
                    row["requests"].append(counts)
                for k, n in zip(("input_tokens", "output_tokens", "cached_input_tokens"), counts):
                    row[k] += n
        except ValueError:
            return {"status": "ambiguous_model"}
        except ArithmeticError:
            return {"status": "bad_usage"}
        if by_request and len(rows) > first:
            baseline, end = _bounds(lines, start, until, opened)
            if baseline is not None:
                rows[first]["baseline"] = baseline
            if end is not None:
                rows[first]["end_total"] = end
            if parent and (baseline is None or end is None):
                return {"status": "bad_usage"}
    if not rows and not models:
        return {"status": "no_records"}
    if len(models) > MAX_MODELS or (len(models) > 1 and any("model" not in r for r in rows) and by_request):
        return {"status": "ambiguous_model"}
    return {"status": "ok", "models": models, "days": rows}


def completion(adapter, leased_at, native=None, *, previous=()):
    """Read each distinct session once, after all resumes and appended turns."""
    thread = getattr(adapter, "session_id", None) or native
    since = parse_time(leased_at) or parse_time(getattr(adapter, "rollout_since", None))
    if not since or not (thread or previous):
        return
    env = getattr(adapter, "extra_env", None)
    until = datetime.now(timezone.utc)
    claude = getattr(adapter, "name", None) == "claude_code"

    def read(sid):
        if claude:
            return claude_segment(find_claude(sid, claude_home(env)), sid, since, until, by_request=True)
        return codex_segment(find_codex(sid, exec_model_report.codex_home(env)), sid, since, until, by_request=True)

    report = read(thread) if thread else {"status": "no_session"}
    for sid in previous:
        if sid == thread:
            continue
        earlier = read(sid)
        if earlier["status"] in ("no_session", "no_records"):
            continue
        if earlier["status"] != "ok":
            return earlier
        if report["status"] in ("no_session", "no_records"):
            report = earlier
            continue
        if report["status"] != "ok":
            return report
        if not claude:
            # Only the final thread's rollup is cumulative. The wire format
            # accounts for independent threads via their own checked bounds.
            for row in earlier["days"]:
                row["child"] = True
        report["days"].extend(earlier["days"])
        report["models"] = list(dict.fromkeys(report["models"] + earlier["models"]))
        if len(report["models"]) > MAX_MODELS:
            return {"status": "ambiguous_model"}
        if sum(len(row["requests"]) for row in report["days"]) > MAX_REQUESTS:
            return {"status": "bad_usage"}
    return report


# -- Claude Code ------------------------------------------------------------------------------------

def claude_gap(segment, reported):
    """Project only counters absent from Claude's per-process result deltas."""
    if not segment or segment.get("status") != "ok":
        return
    rows = segment["days"]
    total = dict(input_tokens=sum(r["input_tokens"] for r in rows),
                 output_tokens=sum(r["output_tokens"] for r in rows),
                 cache_read_input_tokens=sum(r["cache_read"] for r in rows),
                 cache_creation_input_tokens=sum(r["cache_write_5m"] + r["cache_write_1h"] for r in rows))
    previous = (reported or {}).get("usage", {})
    for key, count in total.items():
        seen = previous.get(key, 0)
        if key == "cache_creation_input_tokens" and key not in previous and "cache_creation" in previous:
            split = _claude_usage(previous)
            if not split:
                return
            seen = sum(split[3:])
        if not _count(count) or not _count(seen) or count < seen:
            return
        total[key] -= seen
    if any(total.values()):
        return dict(type="result", usage=total, modelUsage={})


def claude_home(env: Optional[dict] = None) -> Path:
    env = env or {}
    home = env.get("CLAUDE_CONFIG_DIR") or os.environ.get("CLAUDE_CONFIG_DIR")
    if home:
        return Path(home).expanduser()
    return Path(env.get("HOME") or Path.home()).expanduser() / ".claude"


def find_claude(session_id, home: Path) -> Optional[Path]:
    if not isinstance(session_id, str) or not _SESSION.fullmatch(session_id):
        return None
    try:
        found = [p for p in (home / "projects").glob(f"*/{session_id}.jsonl") if p.is_file()]
    except OSError:
        return None
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def _claude_usage(u):
    """input, output, cache read, 5m write, 1h write; None when the write duration is unknown."""
    if not isinstance(u, dict):
        return None
    raw, out, read, write = (u.get(k) for k in (
        "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    split = u.get("cache_creation")
    if ("cache_creation_input_tokens" not in u and isinstance(split, dict)
            and all(_count(split.get(k)) for k in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"))):
        write = split["ephemeral_5m_input_tokens"] + split["ephemeral_1h_input_tokens"]
    if not all(map(_count, (raw, out, read, write))):
        return None
    if split is None:
        return (raw, out, read, 0, 0) if write == 0 else None
    if not isinstance(split, dict):
        return None
    short, long = split.get("ephemeral_5m_input_tokens", 0), split.get("ephemeral_1h_input_tokens", 0)
    if not _count(short) or not _count(long) or short + long != write:
        return None
    return raw, out, read, short, long


def claude_segment(path: Optional[Path], session_id: str, since: datetime, until: datetime, *,
                   by_request=False, busy=None) -> dict:
    if path is None or not _SESSION.fullmatch(session_id):
        return {"status": "no_session"}
    lines = _lines(path, busy=busy)
    if lines is None:
        return {"status": "no_session"}
    own = [o for o in lines if o.get("sessionId") == session_id]
    if not own:
        return {"status": "mismatch"}
    if by_request:
        directory = path.parent / session_id / "subagents"
        for child in sorted(directory.glob("agent-*.jsonl")):
            if child.is_symlink():
                continue
            extra = _lines(child, busy=busy)
            if extra is None:
                return {"status": "no_session"}
            own.extend(dict(o, child=True) for o in extra if o.get("sessionId") == session_id)
    messages = {}   # One provider message across streamed blocks and repeated parent/child receipts.
    for obj in own:
        message = obj.get("message")
        if obj.get("type") != "assistant" or not isinstance(message, dict) or not _inside(obj, since, until):
            continue
        key, model = message.get("id"), message.get("model")
        if not isinstance(key, str) or not 0 < len(key) <= 128 or "usage" not in message:
            continue
        if model == "<synthetic>":
            continue   # a CLI-generated placeholder, never an API call
        if message.get("role", "assistant") != "assistant":
            continue
        stamp = parse_time(obj["timestamp"])
        prior = messages.get(key)
        if prior and prior[0] > stamp:
            continue
        messages[key] = (stamp, exec_model_report.clean_model(model), message.get("usage"),
                         bool(obj.get("child")) and (not prior or prior[3]))
    if not messages:
        return {"status": "no_records"}
    if by_request and len(messages) > MAX_REQUESTS:
        return {"status": "bad_usage"}
    days, models = {}, []
    for stamp, model, usage, child in messages.values():
        day = stamp.date().isoformat()
        counts = _claude_usage(usage)
        if model is None or "/" in model or counts is None:
            return {"status": "bad_usage" if model else "ambiguous_model"}
        if model not in models:
            models.append(model)
        row = days.setdefault((day, model, child), dict(day=day, model=model))
        for k, n in zip(("input_tokens", "output_tokens", "cache_read", "cache_write_5m", "cache_write_1h"), counts):
            row[k] = row.get(k, 0) + n
        if by_request:
            row.setdefault("requests", []).append(list(counts))
            if child:
                row["child"] = True
    if len(models) > MAX_MODELS:
        return {"status": "ambiguous_model"}
    return {"status": "ok", "models": models, "days": [days[key] for key in sorted(days)]}


# -- one candidate ----------------------------------------------------------------------------------

def scan(candidate: dict, *, codex_home: Path, claude_dir: Path, busy=None) -> Optional[dict]:
    """The report for one server candidate, or None when the candidate itself is malformed."""
    if not isinstance(candidate, dict):
        return None
    adapter, session = candidate.get("adapter"), candidate.get("session")
    since, until = parse_time(candidate.get("since")), parse_time(candidate.get("until"))
    ident = {k: candidate.get(k) for k in ("task_id", "part", "executor_lease")}
    if (adapter not in ("codex", "claude_code") or not isinstance(ident["task_id"], str)
            or type(ident["part"]) is not int or type(ident["executor_lease"]) is not int
            or since is None or until is None or since > until):
        return None
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        out = {"status": "no_session"}
    elif adapter == "codex":
        out = codex_segment(find_codex(session, codex_home), session, since, until, by_request=True, busy=busy)
    else:
        out = claude_segment(find_claude(session, claude_dir), session, since, until, by_request=True, busy=busy)
    return {**ident, "adapter": adapter, **out}
