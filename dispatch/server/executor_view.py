"""Detail-only projection. Never reconstruct output from saved stdout, stderr or free text."""
import json
import re
from collections import OrderedDict, deque
from datetime import datetime
from threading import Lock

from common import progress_notes
from server import task_append

LIMIT = 80
MAX_BYTES = 12 * 1024
MAX_PROCESSES = 32
STAMP = "%Y-%m-%dT%H:%M:%S.%fZ"
TOOLS = {"Bash": "命令", "Read": "读取", "Write": "写入", "Edit": "编辑",
         "Glob": "查找文件", "Grep": "搜索", "WebSearch": "网页搜索", "WebFetch": "网页读取"}
ITEMS = {"command_execution": "命令", "file_change": "文件变更", "web_search": "网页搜索",
         "mcp_tool_call": "工具调用"}
LABELS = {"started": "执行器启动", "result": "工具返回", "error": "工具报错"}
LABELS.update({name + phase: name + phase for name in set(TOOLS.values()) | set(ITEMS.values())
               for phase in ("开始", "结束", "失败")})


def allowed(task, user):
    # get_task already applied project scope. Shared keys, worker and inbox identities
    # do not identify a person. Never match a display name or an unowned key.
    if not user or task["kind"] != "run" or task["status"] == "queued":
        return False
    via = user.get("via")
    if via in ("session", "key") and user.get("role") == "admin":
        return True
    email = None
    if via == "session":
        email = user.get("email")
    elif via == "client" and user.get("kind") == "submitter":
        email = user.get("agent_owner") or user.get("key_owner")
    return bool(email and email == task.get("submitter_email"))


# Only the entire tool result may be a summary. Never search a log for a line
# that looks safe (e.g. a continuation of a signed URL or credential).
_COUNT = r"(?:0|[1-9][0-9]{0,3}) (?:passed|failed|skipped|xfailed|xpassed|deselected|errors?|warnings?)"
_SUMMARY = re.compile(rf"({_COUNT}(?:, {_COUNT}){{0,7}})(?: in [0-9]{{1,5}}(?:\.[0-9]{{1,3}})?s)?")


def summary(value):
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
        value = value[0].get("text") if value[0].get("type") == "text" else None
    if not isinstance(value, str) or len(value) > 256:
        return None
    value = value.removesuffix("\n")
    if value.startswith("===") and value.endswith("==="):
        value = value.strip("= ")
    match = _SUMMARY.fullmatch(value)
    if match:
        return match[1]


def actions(kind, payload):
    if kind == "started":
        yield "started"
    if kind != "stdout" or not isinstance(payload, dict):
        return
    typ = payload.get("type")
    item = payload.get("item")
    if typ in ("item.started", "item.completed") and isinstance(item, dict):
        key = item.get("type")
        if isinstance(key, str) and key in ITEMS:
            phase = "开始" if typ == "item.started" else "结束"
            failed = item.get("status") == "failed"
            if key == "command_execution" and typ == "item.completed":
                code = item.get("exit_code")
                failed |= type(code) is int and code != 0
            yield ITEMS[key] + ("失败" if failed else phase)
            if key == "command_execution" and typ == "item.completed":
                if counts := summary(item.get("aggregated_output")):
                    yield counts
    msg = payload.get("message")
    if typ in ("assistant", "user") and isinstance(msg, dict) and isinstance(msg.get("content"), list):
        for block in msg["content"]:
            if not isinstance(block, dict):
                continue
            key = block.get("name")
            if typ == "assistant" and block.get("type") == "tool_use" and isinstance(key, str) and key in TOOLS:
                yield TOOLS[key] + "开始"
            if typ == "user" and block.get("type") == "tool_result":
                yield "error" if block.get("is_error") is True else "result"
                if counts := summary(block.get("content")):
                    yield counts


def status(kind, payload):
    """Pack all safe actions into the existing event write, newest 80 per message."""
    labels = deque(actions(kind, payload), maxlen=LIMIT)
    if labels:
        return json.dumps(list(labels), ensure_ascii=False, separators=(",", ":"))


def unpack(value):
    if not isinstance(value, str) or len(value) > 16384:
        return
    if value in LABELS:  # original single-action records
        yield LABELS[value]
        return
    try:
        labels = json.loads(value)
    except (ValueError, RecursionError):
        return
    if isinstance(labels, list):
        for label in labels[-LIMIT:]:
            if isinstance(label, str):
                if label in LABELS:
                    yield LABELS[label]
                elif summary(label) == label:
                    yield label


def valid_stamp(value):
    if not isinstance(value, str) or len(value) != 27:
        return False
    try:
        return datetime.strptime(value, STAMP).strftime(STAMP) == value
    except ValueError:
        return False


def clean_sample(value, leased, now):
    if not isinstance(value, dict):
        return None
    fields = {"sampled_at", "processes"}
    numbered = "cpu_basis" in value
    if numbered:
        if value["cpu_basis"] not in ("short_window", "macos_ps"):
            return None
        fields.add("cpu_basis")
    if set(value) != fields:
        return None
    at, rows = value["sampled_at"], value["processes"]
    if not valid_stamp(at) or not leased or not leased <= at <= now() or at < now(-75):
        return None
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_PROCESSES:
        return None
    seen = set()
    keys = {"name", "cpu_percent", "number"} if numbered else {"name", "cpu_percent"}
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) != keys:
            return None
        if numbered:
            number = row["number"]
            if (type(number) is not int or not 0 <= number <= 99999
                    or (i == 0) != (number == 0) or number in seen):
                return None
            seen.add(number)
        cpu = row["cpu_percent"]
        if row["name"] != ("executor" if i == 0 else "child"):
            return None
        if type(cpu) not in (float, int) or not 0 <= cpu <= 100000 or round(cpu, 1) != cpu:
            return None
    return value


class Samples:
    """Latest only, local to this server. A restart or eviction means no sample."""
    def __init__(self):
        self.rows = OrderedDict()
        self.lock = Lock()

    def put(self, key, sample):
        with self.lock:
            self.rows[key] = sample
            self.rows.move_to_end(key)
            if len(self.rows) > 1024:
                self.rows.popitem(last=False)

    def get(self, key):
        with self.lock:
            return self.rows.get(key)


def matching_generation(db, task, body):
    """Identity only. An expired match can request renewal, never supply evidence."""
    if (type(body.executor_lease) is not int or body.attempt != task["attempt"]
            or not body.leased_at or body.leased_at != task["leased_at"]):
        return None
    row = db.one("SELECT executor_lease FROM task_progress WHERE task_id=?", task["id"])
    if row and row["executor_lease"] == body.executor_lease:
        return body.executor_lease


def generation(db, task, body, now):
    if (task["lease_expires_at"] or "") > now():
        return matching_generation(db, task, body)


def detail(db, task, now, *, allow_append=False, append_only=False):
    row = db.one("SELECT executor_lease,executor_notes FROM task_progress WHERE task_id=?", task["id"])
    if not row or not (lease := row["executor_lease"]):
        return {}
    lines = deque(maxlen=LIMIT)
    # A shared submitter key can read its own additions. Do not extend that
    # permission to the main tool log, notes or process samples.
    scope = "append_seq > 0" if append_only else task_append.event_filter(allow_append)
    rows = db.all(f"""SELECT ts, tool_status, append_seq FROM events WHERE task_id=? AND executor_lease=?
                      AND tool_status IS NOT NULL AND {scope}
                      ORDER BY id DESC LIMIT ?""", task["id"], lease, LIMIT)
    for event in reversed(rows):
        if valid_stamp(event["ts"]):
            tag = {"append": event["append_seq"]} if event["append_seq"] else {}
            lines.extend({"at": event["ts"], "text": text, **tag} for text in unpack(event["tool_status"]))
    merged = list(lines)
    if append_only and not lines:
        return {}
    notes = [] if append_only else json.loads(row["executor_notes"] or "[]")
    for at, text in notes:
        if valid_stamp(at) and progress_notes.valid(text):
            merged.append({"at": at, "text": text})
    lines = sorted(merged, key=lambda line: line["at"])[-LIMIT:]
    view = {"output": lines}
    if not append_only and task["status"] == "running" and (task["lease_expires_at"] or "") > now():
        sample = db.executor_samples.get((task["id"], lease))
        if clean_sample(sample, task["leased_at"], now):
            view.update(sample)
    size = len(json.dumps(view).encode())
    while lines and size > MAX_BYTES:
        size -= len(json.dumps(lines.pop(0)).encode()) + (2 if lines else 0)
    return {"executor": view}
