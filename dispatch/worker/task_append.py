"""Lease-local serial append v1/v2. Only seal grants work to the serial resume loop."""
import asyncio
import hashlib
import json
import re
import tempfile
import time
from pathlib import Path

from adapters.evidence import command_fields, public_event, tool_blocks
from common.tool_preview import identifier, redact_text
from common import claude_reporting, codex_reporting
from worker import attachments

FEATURE = "task_append_v1"
FEATURE_V2 = "task_append_v2"
POLL_SECONDS = 2        # without a watch: an older server, or the watch is failing
SAFETY_SECONDS = 60     # with one
WATCH_PATH = "/w/append-watch"
WATCH_HOLD = 20         # the server answers sooner when there is something to fetch
WATCH_REPLY = 5         # on top of the hold
WATCH_GAP = 1           # between two requests, whatever the answers are
WATCH_RETRY = 5
WATCH_UNSUPPORTED = 60
WATCH_TASKS = 256
UNAVAILABLE = "原轮未成功或无法确认原会话，未执行追加"
INTERRUPTED = "执行中断或租约已失效，无法确认追加结果"


def download(files, workdir):
    """Use a fresh input directory per addition, even when filenames repeat across turns."""
    target = Path(workdir) / attachments.IN_DIR
    if target.is_symlink():
        raise attachments.AttachmentError("ATTACHMENT_DOWNLOAD", "unsafe attachment directory")
    target.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=workdir) as staging:
        got = attachments.download_inputs(files, Path(staging))
        dest = Path(tempfile.mkdtemp(prefix="append-", dir=target))
        for item in got:
            local = dest / item["name"]
            (Path(staging) / item["path"]).replace(local)
            item["path"] = str(local.relative_to(workdir))
        return got


# A seal from a server that filters both history and live frames grants this
# particular addition a display sequence. Never infer support from live_v1.
OUTPUT = "append_output_v1"
INTRO = "这是同一任务的一条追加指令。"


def hidden(text):
    # Hold an object from its first brace, even before a key or complete
    # codepoint arrives. Only answer() may release a validated receipt.
    start = text.lstrip("\ufeff \r\n\t")
    return (not start or start.startswith(("{", "```")) or "```".startswith(start) or INTRO.startswith(start)
            or INTRO in text or '"reply":' in text or '"state":' in text)


def narration(text):
    if isinstance(text, str) and not hidden(text):
        return dict(type="item.completed", item=dict(type="agent_message", text=redact_text(text)))


def tool_name(value):
    if isinstance(value, str) and re.fullmatch(r"[\w.:-]{1,128}", value):
        return redact_text(value)
    return "tool"


def progress_event(payload, *, root=None, private=(), scope=None):
    """Only assistant speech and tool steps. Never copy a prompt, diagnostics,
    raw arguments/results, replay, or an executor's result envelope."""
    kind = payload.get("type")
    if payload.get("isReplay") or kind in ("result", "gemini.result", "turn.completed", "response.completed"):
        return
    if kind in ("assistant", "user"):
        msg = payload.get("message")
        if not isinstance(msg, dict) or msg.get("role", kind) != kind:
            return
        blocks = msg.get("content")
        if isinstance(blocks, str):
            blocks = [{"type": "text", "text": blocks}]
        if not isinstance(blocks, list):
            return
        text = "".join(b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text"
                       and isinstance(b.get("text"), str))
        speech = redact_text(text) if not hidden(text) else None
        clean = []
        for b in tool_blocks(blocks, root=root, private=private, scope=scope):
            if not isinstance(b, dict):
                continue
            typ = b.get("type")
            if kind == "assistant" and typ == "text":
                if speech:
                    clean.append(dict(type="text", text=speech))
                    speech = None
            elif kind == "assistant" and typ in ("tool_use", "server_tool_use"):
                clean.append(dict(b, type="tool_use"))
            elif kind == "user" and typ == "tool_result":
                clean.append(b)
        if clean:
            return dict(type=kind, message=dict(content=clean))
    elif kind in ("item.started", "item.updated", "item.completed"):
        item = payload.get("item")
        if not isinstance(item, dict):
            return
        typ = item.get("type")
        if typ in ("agent_message", "assistant_message") and kind == "item.completed":
            return narration(item.get("text"))
        if typ in ("command_execution", "web_search", "file_change", "mcp_tool_call",
                   "dynamic_tool_call", "collab_tool_call", "tool_call"):
            safe = dict(type=typ if typ in ("command_execution", "web_search", "file_change") else "mcp_tool_call")
            if typ == "command_execution":
                safe = command_fields(item, private=private, scope=scope)
            elif typ == "file_change":
                changes = item.get("changes")
                if isinstance(changes, list):
                    safe["changes"] = [{"kind": tool_name(c.get("kind"))} for c in changes if isinstance(c, dict)]
            elif safe["type"] == "mcp_tool_call":
                safe["tool"] = tool_name(item.get("tool") or item.get("name"))
            if item.get("status") == "failed":
                safe["status"] = "failed"
            return dict(type=kind, item=safe)
    elif kind == "gemini.step":
        if payload.get("step_type") == "agent_response" and payload.get("state") == "DONE":
            return narration(payload.get("text_delta"))
        if payload.get("step_type") == "tool":
            done = payload.get("state") == "DONE"
            safe = dict(type="mcp_tool_call", tool=tool_name(payload.get("tool_name")),
                        status="failed" if payload.get("tool_error") else "completed" if done else "in_progress")
            if text := public_event(payload, private=private).get("command"):
                safe["command"] = text
            return dict(type="item.completed" if done else "item.started", item=safe)
    elif isinstance(payload.get("msg"), dict):
        msg = payload["msg"]
        if msg.get("type") == "agent_message":
            return narration(msg.get("message") or msg.get("text"))
        if msg.get("type") in ("exec_command_begin", "exec_command_end", "mcp_tool_call_begin", "mcp_tool_call_end"):
            safe = dict(type="mcp_tool_call")
            if msg["type"].startswith("exec"):
                safe = command_fields(dict(msg, type="command_execution", id=msg.get("call_id")),
                                      private=private, scope=scope)
            return dict(type="item.completed" if msg["type"].endswith("_end") else "item.started", item=safe)
    elif kind in ("text", "agent_message"):
        return narration(payload.get("text"))


def local_progress(event):
    """Only fixed tool categories during local turns. Even speech or a tool label can be a filename."""
    if not event:
        return None
    if "message" in event:
        blocks = [b for b in event["message"]["content"] if b["type"] != "text"]
        if not blocks:
            return None
        for block in blocks:
            if "name" in block:
                block["name"] = "tool"
                for field in ("command", "path", "pattern"):
                    block.pop(field, None)
        event["message"]["content"] = blocks
    else:
        item = event["item"]
        if item["type"] == "agent_message":
            return None
        item.pop("changes", None)
        item.pop("command", None)
        if "tool" in item:
            item["tool"] = "tool"
    return event


def output(name, payload, number, tag, *, local=False, root=None, private=()):
    """Keep the existing per-lease meter numbering independent of display order."""
    counted = meter(name, payload, number)
    if not tag or not isinstance(payload, dict):
        return counted
    event = progress_event(payload, root=root, private=private, scope=tag["append_id"])
    if local:
        event = local_progress(event)
    if not event:
        return dict(counted, append_meter=True) if counted else None
    if counted:  # Claude's assistant record also carries cache/model evidence.
        event["message"].update(counted["message"])
    mid = payload.get("message_id")
    if isinstance(mid, str) and re.fullmatch(r"[0-9]{1,24}\.[0-9]{1,24}", mid):
        event["message_id"] = mid
    item = payload.get("item") or payload.get("msg")
    key = item.get("id", item.get("call_id")) if isinstance(item, dict) else payload.get("step_index")
    if event.get("item", {}).get("type") != "agent_message":
        linked = identifier(key, tag["append_id"])
        if linked is not None:
            event["id"] = linked
    return event


def public_output(event, tag):
    """output() already projected the fields and scoped every pair to this addition."""
    return event | tag


def instruction(item):
    return (INTRO + '沿用原工作区和全部限制，不重复原任务，不广播指令。'
            '仅处理本条，最终只返回一个 JSON 对象，原样带回 id。成功格式 '
            '{"id":原编号,"state":"done","reply":"本条独立结果","reason":""}。'
            '失败或未完成用 state="failed" 并填写简短 reason。reply 最多16000字符。\n'
            + ("附件已下载并校验，attachments 中的 path 相对于当前工作目录。\n" if item.get("attachments") else "")
            + json.dumps(item, ensure_ascii=False))


def failed(reason):
    return dict(state="failed", reply="", reason=reason)


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def answer(key, raw):
    try:
        obj = json.loads(raw, object_pairs_hook=unique)
        if (isinstance(obj, dict) and type(obj.get("id")) is type(key) and obj["id"] == key
                and not obj.keys() - {"id", "state", "reply", "reason"}):
            reply, reason = obj.get("reply", ""), obj.get("reason", "")
            if isinstance(reply, str) and isinstance(reason, str) and len(reply) <= 16000:
                (reply + reason).encode()
                if obj.get("state") == "done" and reply.strip() and not reason.strip():
                    return dict(state="done", reply=reply, reason="")
                if obj.get("state") == "failed":
                    return dict(state="failed", reply=reply, reason=reason.strip()[:160] or "追加未完成")
    except (ValueError, TypeError, RecursionError):
        pass
    return failed("追加结果缺失、超长或编号格式不符，无法确认")


def accumulate(original, turn):
    for key in ("num_turns", "duration_ms"):
        if type(turn.get(key)) is int and type(original.get(key, 0)) is int:
            original[key] = original.get(key, 0) + turn[key]
    evidence = turn.get("test_evidence")
    if not isinstance(evidence, dict) or evidence.get("version") != 1:
        return
    before = original.get("test_evidence", {"version": 1})
    if not isinstance(before, dict) or before.get("version") != 1:
        return
    merged = dict(before)
    for key in ("passed", "failed", "blocked"):
        value = evidence.get(key)
        if isinstance(value, list) and isinstance(before.get(key, []), list):
            merged[key] = before.get(key, []) + value
        elif type(value) is int and value >= 0 and type(before.get(key, 0)) is int:
            merged[key] = before.get(key, 0) + value
        else:
            return
    names = [n for source in (before, evidence) if isinstance(source.get("not_run"), list) for n in source["not_run"]]
    if names:
        merged["not_run"] = list(dict.fromkeys(names))
    original["test_evidence"] = merged


def meter(name, payload, number):
    """Never forward transcript, tool calls, diagnostics or free-form progress."""
    if not isinstance(payload, dict):
        return
    kind = payload.get("type")
    if name == "codex":
        if kind in ("turn.completed", "response.completed"):
            return codex_reporting.minimize(payload)
        if kind in ("thread.started", "turn.started") and codex_reporting.metadata(payload):
            return {"type": kind, **codex_reporting.fields(payload)}
    if name == "gemini" and kind == "turn.completed" and isinstance(payload.get("usage"), dict):
        return dict(type=kind, turn_id=f"append-{number}", usage={
            k: v for k, v in payload["usage"].items()
            if k in ("input_tokens", "output_tokens", "cached_input_tokens", "thinking_tokens") and type(v) is int})
    if name == "claude_code" and kind == "assistant":
        message = payload.get("message")
        if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
            return
        model = codex_reporting.fields(message).get("model")
        if not model:
            return
        # Preserve cache TTL attribution and message deduplication without content.
        safe = {"model": model}
        key = message.get("id")
        counts = claude_reporting.report(dict(type="result", usage=message.get("usage")))
        if counts and isinstance(key, str) and 0 < len(key) <= 128:
            safe.update(id=hashlib.sha256(key.encode("utf8", "replace")).hexdigest(), usage=counts["usage"])
        return dict(type=kind, message=safe)
    if name == "claude_code" and kind == "result":
        return claude_reporting.report(payload)
    if ((name == "gemini" and kind == "gemini.init")
            or (name == "claude_code" and kind == "system" and payload.get("subtype") == "init")):
        if model := codex_reporting.fields(payload).get("model"):
            return dict(type=kind, model=model, subtype="init")


def add_report(total, report):
    """Claude completion backup only. Server uses it if no result event arrived."""
    if not report:
        return total
    if not total:
        return report
    for field in ("usage", "modelUsage"):
        merge_counts(total[field], report[field])
    return total


def merge_counts(total, extra):
    for key, value in extra.items():
        old = total.get(key, 0)
        if isinstance(value, dict) and (key not in total or isinstance(old, dict)):
            merge_counts(total.setdefault(key, {}), value)
        else:
            total[key] = old + value if type(old) is int and type(value) is int else None


class Watch:
    """One held request for all running orders of this worker: the server names those with something to fetch, and
    only their inboxes poll. It never carries content or grants anything. While it does not work (`ok` is False),
    every inbox polls by itself as before."""

    def __init__(self, post):
        self.post = post
        self.inboxes = {}
        self.changed = asyncio.Event()
        self.task = None
        self.ok = False
        self.retry_at = 0.0

    def join(self, inbox):
        if len(self.inboxes) >= WATCH_TASKS:
            return False
        self.inboxes[inbox.tid] = inbox
        self.changed.set()
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run())
        return True

    def leave(self, inbox):
        if self.inboxes.get(inbox.tid) is inbox:
            del self.inboxes[inbox.tid]
        if not self.inboxes:
            self.ok = False
            if self.task:
                self.task.cancel()
                self.task = None

    async def ask(self, wait):
        """-> ids to poll; None: the list of orders changed meanwhile. Raises when there is no usable answer."""
        self.changed.clear()
        owner = next(iter(self.inboxes.values())).owner
        body = dict(worker_id=owner["worker_id"], wait=wait, tasks=[
            dict(id=tid, attempt=i.owner["attempt"], leased_at=i.owner["leased_at"])
            for tid, i in self.inboxes.items()])
        jobs = [asyncio.create_task(self.post(WATCH_PATH, body)), asyncio.create_task(self.changed.wait())]
        try:
            await asyncio.wait(jobs, timeout=wait + WATCH_REPLY, return_when=asyncio.FIRST_COMPLETED)
            if jobs[0].done():
                response = jobs[0].result()
                if 400 <= response.status_code < 500 and response.status_code not in (408, 429):
                    self.retry_at = time.monotonic() + WATCH_UNSUPPORTED
                ids = response.json()["tasks"] if response.status_code == 200 else None
                if not isinstance(ids, list):
                    raise ValueError("no watch")
                return ids
            if jobs[1].done():
                return None
            raise TimeoutError
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)

    async def run(self):
        while self.inboxes:
            await asyncio.sleep(max(0, self.retry_at - time.monotonic()))
            started = time.monotonic()
            try:
                # The first question is not held: only its answer shows that this server can be relied on.
                ids = await self.ask(WATCH_HOLD if self.ok else 0)
                if ids is not None:
                    self.ok = True
                    told = [i for tid, i in self.inboxes.items() if tid in ids]
                    for inbox in told:
                        inbox.polled.clear()
                        inbox.wake.set()
                    if told:        # asking again before they fetched would name them again
                        waits = [asyncio.create_task(i.polled.wait()) for i in told]
                        try:
                            await asyncio.wait(waits, timeout=POLL_SECONDS)
                        finally:
                            for job in waits:
                                job.cancel()
            except Exception:
                self.ok = False
                self.retry_at = max(self.retry_at, time.monotonic() + WATCH_RETRY)
                for inbox in self.inboxes.values():
                    inbox.wake.set()
            await asyncio.sleep(max(0, started + WATCH_GAP - time.monotonic()))


class Inbox:
    def __init__(self, post, tid, owner, stopped, workdir=None, watch=None):
        self.tid, self.watch = tid, watch
        self.wake = asyncio.Event()     # poll now, or end
        self.polled = asyncio.Event()
        self.refused = False
        self.workdir = workdir  # present only on negotiated v2 leases
        self.post, self.path, self.owner = post, f"/w/tasks/{tid}/append", owner
        self.stopped = stopped
        self.end = asyncio.Event()
        self.receiver = None
        self.known = {}
        self.manifests = {}
        self.sent = set()
        self.claude_report = None
        self.output_tag = None
        self.opened = False
        self.lost = False

    async def request(self, action, **fields):
        # Repeat only idempotent lookups or the identical receipt, never execution.
        async def send():
            return await asyncio.wait_for(self.post(
                self.path, {**self.owner, "action": action, **fields}), 5)

        retry = attachments.UploadRetry()
        self.refused = False

        for _ in range(2 if action in ("reply", "seal") else 1):
            try:
                response = await retry.call(send, stopped=self.stopped)
                if 400 <= response.status_code < 500:
                    self.refused = True
                    self.lost = response.status_code in (401, 403, 409, 410)
                    return
                if 200 <= response.status_code < 300:
                    data = response.json()
                    if isinstance(data, dict) and (action != "reply" or data.get("ok") is True):
                        return data
            except Exception:
                pass  # No transport text in logs. Completion reconciles unreachable receipts.

    def remember(self, data):
        items = data.get("items") if data else None
        if not isinstance(items, list) or len(items) > 8:
            return False
        for item in items:
            if not isinstance(item, dict):
                return False
            key, prompt = item.get("id"), item.get("prompt")
            if (type(key) not in (str, int) or not str(key).strip() or not isinstance(prompt, str)
                    or (key in self.known and self.known[key] != prompt)
                    or (key not in self.known and len(self.known) >= 32)):
                return False
            files = item.get("attachments", [])
            if not isinstance(files, list) or (files and self.workdir is None):
                return False
            try:
                manifest = [(f["id"], f["name"], f["size"], f["sha256"]) for f in files]
            except (KeyError, TypeError):
                return False
            if key in self.manifests and manifest != self.manifests[key]:
                return False
            self.manifests[key] = manifest
            self.known[key] = prompt
        return True

    async def receive(self):
        data = await self.request("open")
        self.opened = bool(data and data.get("open") is True)
        watch = None
        try:
            while self.opened and not self.stopped() and not self.lost:
                self.wake.clear()
                data = await self.request("poll")
                self.polled.set()
                if self.end.is_set() or self.refused:
                    return
                # Without any answer (connection lost) keep asking: the lease may well outlive the outage.
                if data is not None and (not self.remember(data) or data.get("open") is not True):
                    return
                if watch is None and self.watch and self.watch.join(self):
                    watch = self.watch
                await self.pause(watch if data is not None else None)
        finally:
            self.polled.set()
            if watch:
                watch.leave(self)

    async def pause(self, watch):
        """Until the end, a hint or the next regular poll. The local stop signal is still looked at every 2 s."""
        started = time.monotonic()
        while not self.end.is_set() and not self.stopped():
            try:
                await asyncio.wait_for(self.wake.wait(), POLL_SECONDS)
                return
            except asyncio.TimeoutError:
                if not (watch and watch.ok) or time.monotonic() - started >= SAFETY_SECONDS:
                    return

    async def drain(self, resume=None):
        if not self.receiver:
            return
        self.end.set()
        self.wake.set()
        await self.receiver
        self.receiver = None
        # A v2 server takes unanswered claims to a retry or private continuation. Do not
        # overwrite these messages with synthetic failures on shutdown or failed startup.
        if not self.opened or (self.workdir is not None and (not resume or self.stopped())):
            return
        while not self.lost:
            data = await self.request("seal")
            if not self.remember(data):
                break
            if data.get("open") is False and not data["items"] and self.known.keys() <= self.sent:
                return
            if data.get("open") is not True:
                break
            # Re-confirm ownership before each write. A repeated acknowledged
            # id or empty open batch cannot be interpreted as a successful seal.
            current = next((i for i in data["items"] if i["id"] not in self.sent), None)
            if not current:
                break
            key, prompt = current["id"], current["prompt"]
            result = failed(INTERRUPTED if self.stopped() else UNAVAILABLE)
            if not prompt.strip() or len(prompt) > 8000:
                result = failed("追加指令为空或超长")
            elif resume and not self.stopped():
                try:
                    item = dict(id=key, prompt=prompt)
                    if files := current.get("attachments"):
                        if any(not f.get("url") for f in files):
                            return  # no signed input, leave it available for recovery
                        item["attachments"] = await asyncio.to_thread(download, files, self.workdir)
                        # A large download can span a revocation or lease change.
                        fresh = await self.request("seal")
                        if (self.stopped() or not self.remember(fresh) or fresh.get("open") is not True
                                or not any(i["id"] == key for i in fresh["items"])):
                            return
                    numbers = data.get(OUTPUT)
                    seq = numbers.get(key) if isinstance(numbers, dict) else None
                    self.output_tag = dict(append=seq, append_id=key) if type(seq) is int and seq > 0 else None
                    result = await resume(instruction(item), key, len(self.sent) + 1)
                except attachments.AttachmentError:
                    result = failed("追加附件下载或校验失败，未执行")
                except Exception:
                    if self.workdir is not None:
                        return
                    result = failed(INTERRUPTED)
                    resume = None
            if self.workdir is not None and (self.stopped() or result is None):
                return
            if self.stopped():
                result = failed(INTERRUPTED)
            self.sent.add(key)
            ack = await self.request("reply", id=key, **result)
            if not ack or ack.get("ok") is not True:
                break
        if self.workdir is not None:
            return
        # No executions from stale local data. Best-effort negative receipts
        # for received items when seal or a previous reply was inconclusive.
        for key in self.known.keys() - self.sent:
            if self.lost:
                break
            if not await self.request("reply", id=key, **failed(INTERRUPTED)):
                break
