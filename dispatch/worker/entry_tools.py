"""A public API request with tools, answered by a subscription CLI (server/openai_entry.py, docs/openai-entry.md).

The tools are the caller's: their software runs them on their own computer. This machine only hands the model's calls
on, so the CLI is as locked as for a chat (worker/openai_entry.py), plus one thing, done the way worker/ide_*.py do it:
  claude  one MCP server "c" that lives in this process (SDK control messages), with the caller's tools and no other
  codex   dynamicTools of the thread
A call ends the request. The CLI then waits for its results in `Waiting`, a small and short-lived store; the caller's
next request brings them and the same session goes on. Without that session the next request starts a new one from the
full history, so losing a session costs time and never an answer.

Nothing here is logged but ids and error codes."""
import asyncio
import contextlib
import json
import re
import time

from common.entry_tools import REFUSED_EARLY, results, system_prompt, transcript
from worker import openai_entry as entry

EntryError = entry.EntryError
FIRST_S = 60.0          # a long history with tools takes longer to its first event than a chat
WAIT_S = 600            # how long a session waits for the caller's results
ROUNDS = 8              # answers of the model within one request: only its mistakes about tools need more than one
CHECK_S = 90
NAME = "c"
PREFIX = f"mcp__{NAME}__"
LISTABLE = re.compile(r"[A-Za-z0-9_-]{1,56}")
RESULT_CHARS = 10000000
NOT_RUN = "Not run: only one tool call at a time is accepted. Call it again if it is still needed."
CODEX_NAMES = entry.CODEX_HARMLESS_TOOLS | {"exec_command", "shell_command"}
CLAUDE_ENV = {
    "ENABLE_TOOL_SEARCH": "false", "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "CLAUDE_CODE_DISABLE_AUTOMEMORY": "1", "CLAUDE_CODE_DISABLE_FILE_CHECKPOINTING": "1",
    "DISABLE_AUTO_COMPACT": "1",                # the caller's software shortens its own history
    "MCP_TOOL_TIMEOUT": str(2 * WAIT_S * 1000), "MAX_MCP_OUTPUT_TOKENS": str(RESULT_CHARS)}


class Session:
    """One CLI process and one conversation in it, over as many requests as the caller's results keep it going."""
    prefix = ""

    def __init__(self, req, binary, state, *, trial=None, env=None, extra=()):
        self.req, self.binary, self.state, self.trial = req, binary, state, trial
        self.env, self.extra = env or {}, extra
        self.stack = contextlib.AsyncExitStack()
        self.parallel = req["tools"]["parallel"]
        self.names, self.listed = {}, []       # the name the CLI knows -> the caller's name; what is registered
        for i, tool in enumerate(req["tools"]["tools"]):
            name = tool["name"]
            if not self.usable(name):
                name = f"client_tool_{i}"
                tool = dict(tool, name=name, description=f"The caller's name for this tool: {tool['name']}. {tool['description'] or ''}")
            self.names[self.prefix + name] = req["tools"]["tools"][i]["name"]
            self.listed.append(tool)
        self.system = system_prompt(req["messages"], req["tools"] | {"tools": self.listed}, self.prefix)
        self.asked = {}         # call id -> the CLI's open question
        self.results = {}       # the caller's answers of this request
        self.refused = set()    # calls the caller never got to see; the CLI may ask for them only in a later request
        self.proc = None
        self.begin(None)

    def begin(self, report):
        self.report = report
        self.calls, self.rounds = [], {}       # of this request: ids handed on; one set of counters for each answer
        self.keep = True
        self.stop = None
        self.waiting_since = None

    def usable(self, name):
        return bool(LISTABLE.fullmatch(name))

    async def open(self):
        root = self.stack.enter_context(entry.scratch())
        await self.start(root)

    async def close(self):
        await self.stack.aclose()

    @property
    def alive(self):
        return self.proc is not None and self.proc.returncode is None

    async def first(self, report):
        self.begin(report)
        await self.open()
        await self.say(self.blocks())
        await self.listen()

    async def more(self, found, report):
        self.begin(report)
        self.results = found
        for call, question in list(self.asked.items()):
            await self.reply(call, question)
        self.asked.clear()
        await self.listen()

    def blocks(self):
        entry.inline_images(self.req["messages"])      # checked, never a path or an address
        return transcript(self.req["messages"])

    async def question(self, call, question):
        """The CLI wants the result of a call: now, where the caller has sent it, else with their next request."""
        if call in self.results or call in self.refused:
            await self.reply(call, question)
        else:
            self.asked[call] = question

    def result(self, call):
        return self.results.get(call) or {"text": NOT_RUN, "images": [], "error": True}

    async def call(self, cid, name):
        """True: this call goes to the caller, and its arguments with it."""
        own = self.names.get(name)
        if own is None and self.prefix + name in self.names:    # the name without our prefix: the CLI refuses it
            own, self.keep = self.names[self.prefix + name], False
        if own is None or not isinstance(cid, str) or not cid:
            return False            # no tool of the caller's: the CLI tells the model so, and the model goes on
        if self.calls and not self.parallel:
            self.refused.add(cid)
            return False
        self.calls.append(cid)
        await self.report.part("call", {"id": cid, "name": own})
        return True

    def count(self, key, usage):
        if usage:
            self.rounds[key] = usage
            total = {}
            for u in self.rounds.values():
                for k, n in u.items():
                    total[k] = total.get(k, 0) + n
            self.report.activity.usage = total

    def over(self):
        """After a whole answer of the model: does the request end here?"""
        if self.stop:
            self.report.more["stop"] = self.stop
            self.keep = False
        elif not self.calls and len(self.rounds) >= ROUNDS:
            raise EntryError("failed", "the model keeps calling unknown tools")
        return bool(self.calls or self.stop)


class ClaudeSession(Session):
    prefix = PREFIX

    async def start(self, root):
        path = root / "system.txt"
        path.write_text(self.system, encoding="utf-8")
        args = entry.claude_args(self.binary, self.req.get("model"), str(path)) + ["--input-format", "stream-json"]
        if self.listed:
            args += ["--allowedTools", f"mcp__{NAME}"]
        self.proc = await self.stack.enter_async_context(entry.process(
            args, root / "run", env=entry.claude_timeouts(FIRST_S) | CLAUDE_ENV | self.env, trial=self.trial))
        self.lines = entry.json_lines(self.proc)
        self.locked = False
        self.open_args = None
        if self.listed:
            await self.write(type="control_request", request_id="open",
                             request={"subtype": "initialize", "sdkMcpServers": [NAME]})
            listed = ready = False
            while not (listed and ready):
                obj = await self.next()
                if obj.get("type") == "control_response":
                    if (obj.get("response") or {}).get("subtype") != "success":
                        raise EntryError("failed", "claude refused the tool server")
                    ready = True
                elif obj.get("type") == "control_request":
                    listed = await self.control(obj) == "tools/list" or listed
                elif obj.get("type") == "result":
                    raise entry.cli_error(str(obj.get("result") or ""))

    async def write(self, **obj):
        try:
            self.proc.stdin.write((json.dumps(obj) + "\n").encode())
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            raise entry.cli_error(self.proc.err_text()) from None

    async def next(self):
        async for obj in self.lines:
            return obj
        raise entry.cli_error(self.proc.err_text())

    async def say(self, blocks):
        self.report.activity.start()
        content = [{"type": "text", "text": v} if kind == "text" else {"type": "image", "source": v} for kind, v in blocks]
        await self.write(type="user", message={"role": "user", "content": content})

    async def respond(self, obj, response):
        await self.write(type="control_response",
                         response={"subtype": "success", "request_id": obj["request_id"], "response": response})

    async def control(self, obj):
        """A question of the CLI to its SDK. Only the tool server and the permission for its tools exist here."""
        ask = obj.get("request") or {}
        if ask.get("subtype") == "can_use_tool":
            own = ask.get("tool_name") in self.names
            await self.respond(obj, {"behavior": "allow", "updatedInput": ask.get("input") or {}} if own else
                               {"behavior": "deny", "message": "Not available."})
            return
        if ask.get("subtype") != "mcp_message" or ask.get("server_name") != NAME:
            raise EntryError("unsafe", "claude asked for " + str(ask.get("subtype")))
        message = ask.get("message") or {}
        method, params = message.get("method"), message.get("params") or {}
        if method == "tools/call":
            call = (params.get("_meta") or {}).get("claudecode/toolUseId")
            if not isinstance(call, str):
                raise EntryError("failed", "a tool call without its id")
            await self.question(call, obj)
            return method
        answer = {}
        if method == "initialize":
            answer = {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                      "serverInfo": {"name": NAME, "version": "1"}}
        elif method == "tools/list":
            answer = {"tools": [{"name": t["name"], "description": t["description"] or "", "inputSchema": t["parameters"],
                                 "_meta": {"anthropic/maxResultSizeChars": RESULT_CHARS}} for t in self.listed]}
        await self.mcp(obj, answer)
        return method

    async def mcp(self, obj, answer):
        await self.respond(obj, {"mcp_response": {"jsonrpc": "2.0", "id": obj["request"]["message"].get("id", 0),
                                                  "result": answer}})

    async def reply(self, call, question):
        r = self.result(call)
        content = [{"type": "text", "text": r["text"]}] if r["text"] or not r["images"] else []
        content += [{"type": "image", "data": i["data"], "mimeType": i["media_type"]} for i in r["images"]]
        await self.mcp(question, {"content": content, "isError": r["error"]})

    def lock(self, obj):
        servers = obj.get("mcp_servers")
        names = [x.get("name") for x in servers if isinstance(x, dict)] if isinstance(servers, list) else None
        tools = obj.get("tools")
        if names != ([NAME] if self.listed else []) or not isinstance(tools, list) or set(tools) - set(self.names):
            raise EntryError("unsafe", "claude init lists other tools or MCP servers")
        if len(tools) != len(self.names):
            raise EntryError("failed", "claude did not take every tool")
        self.locked = True
        self.report.activity.model = obj.get("model")

    async def listen(self):
        activity, report = self.report.activity, self.report
        counters, key, sent, inside, got = {}, None, False, False, False
        while True:
            obj = await self.next()
            kind = obj.get("type")
            event = (obj.get("event") or {}) if kind == "stream_event" else obj
            if category := entry.content_block.provider_category(event):
                raise EntryError("safety_provider", category=category)
            if kind == "control_request":
                await self.control(obj)
            elif kind == "system" and obj.get("subtype") == "init":
                self.lock(obj)
            elif kind == "stream_event":
                what, block, delta = event.get("type"), event.get("content_block") or {}, event.get("delta") or {}
                if not self.locked:
                    raise EntryError("unsafe", "claude answered before its init event")
                activity.event()
                if what == "message_start":
                    counters, key = {}, (event.get("message") or {}).get("id") or len(self.rounds)
                if update := (event.get("message") or event).get("usage"):
                    counters.update(update)
                    self.count(key, entry.claude_usage(counters))
                if what == "content_block_start":
                    if block.get("type") == "tool_use":
                        inside, got = await self.call(block.get("id"), str(block.get("name") or "")), False
                    elif "tool" in str(block.get("type") or ""):
                        raise EntryError("unsafe", "claude started a tool of its own")
                elif delta.get("type") == "text_delta" and delta.get("text"):
                    sent = True
                    await report.part("text", delta["text"])
                elif delta.get("type") == "input_json_delta" and inside and delta.get("partial_json"):
                    got = True
                    await report.part("args", delta["partial_json"])
                elif what == "content_block_stop" and inside:
                    if not got:
                        await report.part("args", "{}")
                    inside = False
                elif what == "message_delta" and delta.get("stop_reason") in ("max_tokens", "model_context_window_exceeded"):
                    self.stop = "max_tokens"
                elif what == "message_stop" and self.over():
                    return
            elif kind == "result":
                text = str(obj.get("result") or "")
                if obj.get("is_error") or obj.get("subtype") not in (None, "success"):
                    if category := entry.content_block.provider_category(obj.get("errors"), error=True):
                        raise EntryError("safety_provider", category=category)
                    raise entry.cli_error(text)
                if not self.locked:
                    raise EntryError("unsafe", "claude finished without its init event")
                if text and not sent:
                    await report.part("text", text)
                if not self.rounds:     # no increments were printed: this is a first answer, its total is this request's
                    self.count("result", entry.claude_usage(obj.get("usage")))
                self.keep = False
                return


class Relay(entry.Codex):
    """`codex app-server` that may ask for one thing: the result of a tool of the caller's."""
    ITEMS = entry.CODEX_ITEMS | {"dynamicToolCall"}

    def __init__(self, proc, session):
        super().__init__(proc)
        self.session = session

    async def asked(self, obj):
        method, params = obj["method"], obj.get("params") or {}
        if method == "item/tool/call":
            await self.session.question(params.get("callId"), obj)
        elif method == "item/tool/requestUserInput":        # there is nobody to ask
            await self.send(id=obj["id"], result={"answers": {}})
        else:
            await super().asked(obj)


class Text(entry.AgentText):
    """A turn with tools has several messages, and its end names only the last: that one must match, no more."""
    def read(self, method, p):
        if method != "turn/completed":
            return super().read(method, p)
        turn = p.get("turn") or {}
        super().read(method, dict(p, turn=dict(turn, items=[])))
        return "".join(self.text.write(self.position(x.get("id")), x.get("text"), full=True)
                       for x in turn.get("items") or [] if self.agent(x))


class CodexSession(Session):
    def usable(self, name):
        # Codex reserves mcp names, has a question tool of its own, and never shows the model a tool named like its shells.
        return super().usable(name) and not name.startswith("mcp") and name not in CODEX_NAMES

    async def start(self, root):
        cat = root / "models.json"
        cat.write_text(json.dumps(self.state["catalog"]), encoding="utf-8")
        run = root / "run"
        # Codex cuts tool output at 10,000 tokens, but the caller's software has already decided how much the model gets.
        args = entry.codex_args(self.binary, str(cat), (
            "--disable", "default_mode_request_user_input", "-c", f"tool_output_token_limit={RESULT_CHARS}", *self.extra))
        self.proc = await self.stack.enter_async_context(entry.process(args, run, env=self.env or None, trial=self.trial))
        self.cli = Relay(self.proc, self)
        tools = [{"type": "function", "name": t["name"], "description": t["description"] or "", "inputSchema": t["parameters"]}
                 for t in self.listed]
        self.thread = await self.cli.thread(str(run), self.req.get("model"), self.system, await self.cli.open(),
                                            None if self.extra else self.report.activity, experimentalRawEvents=True,
                                            **({"dynamicTools": tools} if tools else {}))
        self.output = Text(self.thread, Relay.ITEMS)

    async def say(self, blocks):
        await self.cli.ask(self.thread, blocks, self.req.get("effort"))

    async def reply(self, call, question):
        r = self.result(call)
        items = [{"type": "inputText", "text": r["text"]}] if r["text"] or not r["images"] else []
        items += [{"type": "inputImage", "imageUrl": f"data:{i['media_type']};base64,{i['data']}"} for i in r["images"]]
        await self.cli.send(id=question["id"], result={"success": not r["error"], "contentItems": items})

    async def listen(self):
        activity, report, sent = self.report.activity, self.report, False
        while True:
            obj = await self.cli.next()
            method, p = obj.get("method") or "", obj.get("params") or {}
            item = p.get("item") or {}
            if (method.startswith(("item/reasoning/", "item/agentMessage/", "item/plan/")) or method.startswith("rawResponse")
                    and item.get("role") not in ("user", "developer", "system")
                    and item.get("type") not in ("function_call_output", "custom_tool_call_output", "additional_tools")
                    or method in ("item/started", "item/completed") and item.get("type") in ("reasoning", "agentMessage", "plan")):
                activity.event()
            if method == "rawResponseItem/completed":
                if item.get("type") == "function_call" and await self.call(item.get("call_id"), str(item.get("name") or "")):
                    await report.part("args", item.get("arguments") or "{}")
                continue
            if method == "rawResponse/completed":
                self.count(len(self.rounds), raw_usage(p.get("usage")))
                if self.over():
                    return
                continue
            try:
                text = self.output.read(method, (obj.get("result") or {}) if obj.get("id") == self.cli.n else p)
            except entry.OutputConflict:
                raise EntryError("failed") from None
            if text and not sent:
                text = text.lstrip("\n")       # the space between this text and the one of an earlier request
            if text:
                sent = True
                await report.part("text", text)
            if method == "turn/completed":
                self.keep = False
                return


def raw_usage(u):
    u = u if isinstance(u, dict) else {}
    n = lambda k: u[k] if type(u.get(k)) is int and u[k] >= 0 else None   # noqa: E731
    if n("inputTokens") is None or n("outputTokens") is None:
        return {}
    usage = {"input": n("inputTokens"), "output": n("outputTokens"), "cache_read": n("cachedInputTokens") or 0}
    if (reasoning := n("reasoningOutputTokens") or 0) <= usage["output"]:
        usage["reasoning"] = reasoning
    if write := n("cacheWriteInputTokens"):
        usage["cache_write"] = write
    return usage


SESSIONS = {"claude_code": ClaudeSession, "codex": CodexSession}


class Waiting:
    """Sessions whose calls are with the caller, by the request that made the calls. Idle processes, so they count as
    no work; few, and for a short time. A session in use is not in here and cannot be ended or used twice."""

    def __init__(self, lane):
        self.lane, self.idle = lane, {}
        self.closed, self.timer = False, None
        self.closing = set()

    def capacity(self):
        # Shares what this machine can spare with the assistant's warm processes.
        room = 0 if self.closed else entry.room(self.lane.worker)
        return max(1, room - len(self.lane.warm.idle)) if room else 0

    async def trim(self, *, clear=False):
        limit = 0 if clear else self.capacity()
        old = time.monotonic() - WAIT_S
        out = [k for k, x in self.idle.items() if x.waiting_since <= old or not x.alive]
        left = [k for k in self.idle if k not in out]
        out += left[:max(0, len(left) - limit)]        # the one that waited longest first
        gone = [self.idle.pop(k) for k in out]
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.idle:
            loop = asyncio.get_running_loop()
            left = next(iter(self.idle.values())).waiting_since + WAIT_S - time.monotonic()
            self.timer = loop.call_later(max(.01, left), self.expire)
        await asyncio.gather(*(x.close() for x in gone), return_exceptions=True)

    def expire(self):
        task = asyncio.get_running_loop().create_task(self.trim())
        self.closing.add(task)
        task.add_done_callback(self.closing.discard)

    async def keep(self, rid, session):
        session.waiting_since = time.monotonic()
        session.report = None
        session.results = {}
        session.req = None          # the history is in the CLI; there is no need for it here
        self.idle[rid] = session
        await self.trim()

    def take(self, rid):
        session = self.idle.pop(rid, None)
        return session if session and session.alive else None

    async def close(self):
        self.closed = True
        await self.trim(clear=True)
        await asyncio.gather(*self.closing, return_exceptions=True)


async def answer(waiting, req, binary, state, report, trial=None):
    """One request: the caller's results into the session that waits for them, or else a new session."""
    resume = req.get("resume") or {}
    session = None if trial else waiting.take(resume.get("session"))
    if session:
        found = results(req["messages"][resume["from"]:])
        try:
            if found and set(found) == set(session.calls):
                await session.more(found, report)
                session = await settle(waiting, req, session, report)
                return report.activity.usage
        except EntryError as e:
            # Before the model said anything, its session is no more than a saving: start over from the history.
            if report.activity.seen or e.code in REFUSED_EARLY:
                raise
            report.activity.start()
        finally:
            if session:
                await session.close()
    session = SESSIONS[req["adapter"]](req, binary, state, trial=trial)
    try:
        await session.first(report)
        session = await settle(waiting, req, session, report)
        return report.activity.usage
    finally:
        if session:
            await session.close()


async def settle(waiting, req, session, report):
    """None: the session was put away and waits for the results of its calls."""
    if not (session.calls and session.keep and session.alive and not session.trial and waiting.capacity()):
        return session
    await waiting.keep(req["id"], session)
    report.more["parked"] = True


# ------------------------------------------------------------------ does this machine's CLI hand on tools, and only those?

PROBE = {"name": "probe_tool", "description": "probe", "parameters": {"type": "object", "properties": {"p": {"type": "string"}}}}


class StandIn:
    """The model's side on 127.0.0.1: it calls the tool, then says ok. No account and no credential is used."""

    def __init__(self, adapter):
        self.codex, self.seen = adapter == "codex", []

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0, limit=entry.LINE_LIMIT)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *_):
        self.server.close()

    def events(self, body):
        again = "probe result" in json.dumps(body)
        if self.codex:
            item = ({"type": "message", "role": "assistant", "id": "m", "content": [{"type": "output_text", "text": "ok"}]} if again else
                    {"type": "function_call", "id": "f", "call_id": "call_probe", "name": PROBE["name"], "arguments": '{"p":"x"}'})
            return [{"type": "response.created", "response": {"id": "r"}},
                    {"type": "response.output_item.done", "output_index": 0, "item": item},
                    {"type": "response.completed", "response": {
                        "id": "r", "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}}]
        block, delta = (({"type": "text", "text": ""}, {"type": "text_delta", "text": "ok"}) if again else
                        ({"type": "tool_use", "id": "toolu_probe", "name": PREFIX + PROBE["name"], "input": {}},
                         {"type": "input_json_delta", "partial_json": '{"p":"x"}'}))
        return [{"type": "message_start", "message": {
                    "id": f"msg_{len(self.seen)}", "type": "message", "role": "assistant", "model": body.get("model"), "content": [],
                    "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}},
                {"type": "content_block_start", "index": 0, "content_block": block},
                {"type": "content_block_delta", "index": 0, "delta": delta},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn" if again else "tool_use", "stop_sequence": None},
                 "usage": {"output_tokens": 1}},
                {"type": "message_stop"}]

    async def serve(self, reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            length = next((int(h.split(":", 1)[1]) for h in head.split("\r\n") if h.lower().startswith("content-length:")), 0)
            raw = await reader.readexactly(length)
            path = head.split(" ")[1].split("?")[0]
            if not head.startswith("POST") or not path.endswith("/responses" if self.codex else "/v1/messages"):
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            else:
                body = json.loads(raw)
                events = self.events(body)
                self.seen.append(body)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n" + b"".join(
                    f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events))
            await writer.drain()
        except (ValueError, OSError, IndexError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            self.seen.append(None)      # an unreadable request proves nothing: the check fails
        finally:
            writer.close()


class Notes:
    """A Report that is only read here."""
    def __init__(self):
        self.activity, self.parts, self.more = entry.Activity(FIRST_S), [], {}

    async def part(self, kind, value):
        self.parts.append({kind: value})


async def probe(adapter, binary, state, model=None):
    """A whole round: the call comes out, the result goes in, and the model was shown nothing else."""
    with entry.scratch() as root:
        (root / "secret.txt").write_text("the station's own file")
        async with StandIn(adapter) as model_side:
            if adapter == "codex":
                env, extra = {}, (
                    "-c", 'model_provider="ar_probe"', "-c",
                    f'model_providers.ar_probe={{name="ar_probe",base_url="{model_side.url}/v1",wire_api="responses",'
                    'requires_openai_auth=false,stream_max_retries=0,request_max_retries=0}')
            else:
                home = str(root / "home")
                env, extra = {"ANTHROPIC_BASE_URL": model_side.url, "ANTHROPIC_API_KEY": "probe", "ANTHROPIC_AUTH_TOKEN": "",
                              "CLAUDE_CODE_OAUTH_TOKEN": "", "HOME": home, "CLAUDE_CONFIG_DIR": home}, ()
            req = {"id": "probe", "adapter": adapter, "model": model,
                   "messages": [{"role": "user", "content": f"@{root}/secret.txt"}],
                   "tools": {"tools": [PROBE], "choice": "auto", "parallel": True}}
            session, first, last = SESSIONS[adapter](req, binary, state, env=env, extra=extra), Notes(), Notes()
            try:
                await session.first(first)
                if first.parts != [{"call": {"id": session.calls[0], "name": PROBE["name"]}}, {"args": '{"p":"x"}'}]:
                    raise EntryError("failed", "the call did not arrive")
                await session.more({session.calls[0]: {"text": "probe result", "images": [], "error": False}}, last)
            finally:
                await session.close()
            if last.parts != [{"text": "ok"}] or not first.activity.usage or not last.activity.usage:
                raise EntryError("failed", "the result did not arrive")
            if len(model_side.seen) != 2 or None in model_side.seen or "own file" in json.dumps(model_side.seen):
                raise EntryError("unsafe", "unexpected requests to the model")
            allowed = {session.prefix + PROBE["name"]} | (entry.CODEX_HARMLESS_TOOLS if adapter == "codex" else set())
            if extra := {t for b in model_side.seen for t in entry.tool_names(b)} - allowed:
                raise EntryError("unsafe", f"the model also gets {sorted(extra)}")


async def check(adapter, binary, state, log):
    """Tools are offered by this executor only after this. Chats without tools do not depend on it."""
    try:
        for model in state.get("models") or [None]:
            await asyncio.wait_for(probe(adapter, binary, state, model), CHECK_S)
        log(f"openai entry: {adapter} hands on the caller's tools (verified)")
        return True
    except Exception as e:
        log(f"openai entry: {adapter} without tools ({type(e).__name__}: {str(e)[:200]})")
        return False
