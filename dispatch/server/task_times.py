"""Receipt times for the current lease. Classify only the incoming batch, never replay event history."""
import re
from datetime import datetime

from server import task_append

FIELDS = ("last_heartbeat_at", "last_agent_output_at", "last_commit_at", "last_artifact_at")
RESET = ", ".join(f"{name}=NULL" for name in (*FIELDS, "last_lease_renew_at"))

_KEEPALIVE = re.compile(r"[:\s]*(?:ping|pong|heart[ _-]?beat|keep[ _-]?alive|lease[ _-]?(?:renewed|extended)|心跳|保活)[.!…]*",
                       re.I)


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and not _KEEPALIVE.fullmatch(value.strip())


def _block(block, *, projected=False):
    if not isinstance(block, dict):
        return False
    kind = block.get("type")
    # Older workers omit commands and tool result IDs. A tagged step
    # still proves activity even when only its category survives.
    if projected and kind in ("command_execution", "file_change", "web_search", "mcp_tool_call", "tool_result"):
        return True
    if kind in ("text", "agent_message", "reasoning"):
        return _text(block.get("text"))
    if kind == "thinking":
        return _text(block.get("thinking"))
    if kind == "tool_result":
        return _text(block.get("tool_use_id"))
    if kind in ("tool_use", "server_tool_use", "tool_call", "mcp_tool_call", "dynamic_tool_call"):
        return _text(block.get("name")) or _text(block.get("tool"))
    if kind == "command_execution":
        return _text(block.get("command")) or _text(block.get("aggregated_output"))
    if kind == "file_change":
        return isinstance(block.get("changes"), list) and bool(block["changes"])
    return kind == "web_search" and _text(block.get("query"))


def agent_output(event):
    """CliAdapter sends plain lines as {text: ...}, JSONL as objects (Claude and both Codex formats)."""
    kind, p = event.get("kind"), event.get("payload")
    if kind in ("tool_use", "tool_call", "tool_result") and isinstance(p, dict):
        return _block({**p, "type": kind})
    if kind != "stdout":
        return False
    if not isinstance(p, dict):
        return _text(p)
    typ = p.get("type")
    projected = bool(task_append.output_sequence(p))
    if typ in ("assistant", "user"):
        message = p.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            return any(_block(b, projected=projected) for b in content if isinstance(b, dict)
                       and (typ == "assistant" or b.get("type") == "tool_result"))
        return typ == "assistant" and _text(content)
    if typ == "result":
        return _text(p.get("result")) and not p.get("is_error")
    if typ in ("item.started", "item.updated", "item.completed"):
        return _block(p.get("item"), projected=projected)
    msg = p.get("msg")
    if isinstance(msg, dict):
        mt = msg.get("type")
        if mt in ("agent_message", "agent_reasoning"):
            return _text(msg.get("message")) or _text(msg.get("text"))
        if mt == "task_complete":
            return _text(msg.get("last_agent_message"))
        return mt in ("exec_command_begin", "exec_command_end", "mcp_tool_call_begin",
                      "mcp_tool_call_end") and _text(msg.get("call_id"))
    return _block(p) if typ else _text(p.get("text"))


def commit(event):
    # The watchdog observed HEAD change, or prep.push confirmed a new commit.
    # A bare result.commit_sha may just be the checked-out base.
    p = event.get("payload")
    if not isinstance(p, dict):
        return False
    kind = event.get("kind")
    return (kind == "commit" or (kind == "push" and p.get("pushed") is True)) and _sha(p.get("commit_sha"))


def _sha(value):
    return isinstance(value, str) and bool(value.strip("0")) and bool(re.fullmatch(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", value))


def changed_head(result):
    # A short run can finish before the watchdog's second sample.
    base, head = result.get("base_commit"), result.get("commit_sha")
    return _sha(base) and _sha(head) and len(base) == len(head) and base.lower() != head.lower()


def reply(event):
    """A message for the sender, not a command, tool response, or thinking token."""
    if event.get("kind") != "stdout":
        return False
    p = event.get("payload")
    if not isinstance(p, dict):
        return _text(p)
    if task_append.output_sequence(p) is not None:
        return False
    kind = p.get("type")
    if kind == "assistant" and isinstance(p.get("message"), dict):
        content = p["message"].get("content")
        return _text(content) or (isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "text" and _text(b.get("text")) for b in content))
    if kind == "result":
        return not p.get("is_error") and _text(p.get("result"))
    if kind in ("item.started", "item.updated", "item.completed"):
        p = p.get("item")
        return isinstance(p, dict) and p.get("type") == "agent_message" and _text(p.get("text"))
    if isinstance(p.get("msg"), dict):
        msg = p["msg"]
        return msg.get("type") in ("agent_message", "task_complete") and any(
            _text(msg.get(k)) for k in ("text", "message", "last_agent_message"))
    return kind in (None, "text", "agent_message") and _text(p.get("text"))


def record(db, task, events, at):
    if (task.get("lease_expires_at") or "") <= at:
        return
    first = at if not task.get("first_reply_at") and any(map(reply, events)) else None
    timing = next((e["payload"] for e in events if e.get("kind") == "prep_timing"
                   and isinstance(e.get("payload"), dict) and e["payload"].get("launched") is True), None)
    if first or timing:
        db.run("""UPDATE tasks SET first_reply_at=coalesce(first_reply_at, ?),
               executor_launched_at=coalesce(executor_launched_at, ?) WHERE id=? AND leased_at=?""",
               first, at if timing else None, task["id"], task["leased_at"])
    return timing


def timestamp(value):
    """Parse a UTC timestamp on Python 3.10 as well as newer runtimes."""
    return datetime.fromisoformat(value[:-1] + "+00:00" if isinstance(value, str) and value.endswith("Z") else value)


def seconds(start, end):
    if start and end:
        try:
            elapsed = (timestamp(end) - timestamp(start)).total_seconds()
            if elapsed >= 0:
                return elapsed
        except (ValueError, TypeError, OverflowError):
            pass
    return None


def claimed(t):
    # started_at has historically been populated once, in the first lease transaction.
    return t.get("first_lease_at") or t.get("started_at") or t.get("leased_at")


def timeline(db, task, timing):
    first, done = claimed(task), task.get("finished_at")
    launched = task.get("executor_launched_at")
    response = task.get("first_reply_at")
    if not task.get("first_lease_at") and first:
        # Only legacy detail needs to inspect history. Never substitute last output for first reply.
        import json
        if not launched:
            event = db.one("""SELECT ts FROM events WHERE task_id=? AND kind='prep_timing'
                           AND json_valid(payload) AND json_extract(payload,'$.launched')=1
                           ORDER BY id LIMIT 1""", task["id"])
            launched = (event or {}).get("ts")
        if not response:
            event = db.one("""SELECT ts FROM events WHERE task_id=? AND kind='stdout'
                AND json_valid(payload) AND (json_extract(payload,'$.type') IN ('assistant','result','agent_message','text')
                OR json_extract(payload,'$.item.type')='agent_message' OR json_extract(payload,'$.msg.type')='agent_message'
                OR json_extract(payload,'$.type') IS NULL) ORDER BY id LIMIT 1""", task["id"])
            if event:
                # Bound reads even for old, long conversations.
                for row in db.all("""SELECT ts,payload FROM events WHERE task_id=? AND kind='stdout' AND ts>=?
                                   AND json_valid(payload) ORDER BY id LIMIT 128""", task["id"], event["ts"]):
                    if reply({"kind":"stdout", "payload":json.loads(row["payload"])}):
                        response = row["ts"]
                        break
    prep = launch = None
    if timing and timing.get("launched") is True:
        total = timing.get("total_ms")
        start = timing.get("steps_ms", {}).get("启动执行器")
        if type(total) is int and type(start) is int and 0 <= start <= total <= 86400000:
            prep, launch = (total-start)/1000, start/1000
    queued = task["created_at"]
    if task.get("route_fallback") == "codex":
        # Only time spent in the worker queue counts towards first acceptance.
        job = db.one("SELECT updated_at FROM media_jobs WHERE task_id=? AND phase='done'", task["id"])
        if job:
            queued = job["updated_at"]
    return dict(dispatched_at=queued, accepted_at=first, launched_at=launched,
                replied_at=response, finished_at=done, accept_s=seconds(queued, first),
                prepare_s=prep, launch_s=launch, first_reply_s=seconds(launched or first, response),
                finish_s=seconds(response, done), total_s=seconds(task["created_at"], done))
