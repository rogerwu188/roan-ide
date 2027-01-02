"""answer one chat request with a CLI that has no tools at all (server/openai_entry.py).

A separate, light lane beside the ordinary orders: its own long poll (/w/openai/lease), no repository, no
checkout, no session, no task row. The prompt comes from outside, so nothing here reads common/trust.py: a
machine or project that is 放权 changes nothing for these requests.

How each CLI is locked (all layers apply to every request):
  claude  --tools "" (no built-in tool), --strict-mcp-config with an empty list, --safe-mode (no hooks, plugins,
          skills, CLAUDE.md), --permission-mode dontAsk. Its own init event must then say tools=[] and
          mcp_servers=[] before one character of the answer is passed on.
  codex   `codex exec` prints no increments, so `codex app-server` (stdio) is used: read-only sandbox, approval
          never, environments=[] (no shell / apply_patch / view_image), every tool feature off, each configured MCP
          server disabled by name, and a model catalog whose tool fields are blanked (newer models take exec and
          spawn_agent from the catalog, whatever the features say). Before this machine offers codex, probe_codex()
          runs the same command against a loopback stand-in for the model and reads which tools were really sent.
Whatever cannot be shown to be locked is not offered; an unexpected tool, MCP server, instruction file or item
ends that process at once (code "unsafe").

The process runs in a new empty temporary directory, deleted afterwards."""
import asyncio
import contextlib
import fcntl
import json
import os
import shutil
import signal
import tempfile
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional

from adapters.base import agent_env
from common import config, content_block, executor_limits, machine, shield, trial_isolation
from common.entry_output import GPTText, OutputConflict
from common.entry_prompt import BASE_PROMPT, VERBOSITY, split_messages
from worker import children, probe

ADAPTERS = {"claude_code": "AGENT_RUNTIME_CLAUDE_BIN", "codex": "AGENT_RUNTIME_CODEX_BIN"}
TMP_PREFIX = "ar-openai-entry-"
STALE_TMP_S = 3600
LINE_LIMIT = 16 * 1024 * 1024
POLL_WAIT_S = 25
OLD_SERVER_RETRY_S = 600      # the server has no such route
UNSAFE_RETRY_S = 600          # an executor that could not be shown to be locked is checked again this often
MAX_PARTS = 1000              # pieces of a tool answer in one report
IDLE_BEAT_S = 2.0             # an empty report while nothing is printed: how a cancelled request is noticed
REPORT_LEASE_S = 10.0         # leave time for CLI teardown before the server considers the worker lost at 15s
FIRST_EVENT_S = 20.0         # no model event, even if the CLI is chatty
EVENT_IDLE_S = 300.0         # neither CLI guarantees regular events during extended thinking
CLAUDE_FLAGS = ("--tools", "--strict-mcp-config", "--mcp-config", "--safe-mode", "--setting-sources",
                "--include-partial-messages", "--no-session-persistence", "--disable-slash-commands")
CODEX_OFF = ("shell_tool", "unified_exec", "view_image", "apps", "plugins", "remote_plugin", "multi_agent",
             "browser_use", "computer_use", "in_app_browser", "image_generation", "hooks", "goals", "tool_suggest",
             "sleep_tool", "memories", "shell_snapshot", "code_mode_host")
# Only lets the model put a question to a person: there is nobody, and it touches no file, command or network.
CODEX_HARMLESS_TOOLS = frozenset({"request_user_input"})
CODEX_ITEMS = frozenset({"userMessage", "agentMessage", "reasoning", "plan"})

Emit = Callable[[str], Awaitable[None]]


class EntryError(Exception):
    """code: quota | auth | unsafe | failed | silent | safety_provider. Only the code and, for a provider block, a closed
    category leave the worker."""
    def __init__(self, code: str, detail: str = "", *, category=None):
        super().__init__(detail or code)
        self.code, self.category = code, category


def classify(text: str) -> str:
    if content_block.provider_category(text, error=True):
        return "safety_provider"
    low = (text or "").lower()
    if executor_limits.QUOTA.search(text or "") or "usagelimitexceeded" in low:
        return "quota"
    if any(s in low for s in ("not logged in", "please run /login", "unauthorized", "authentication", "401")):
        return "auth"
    return "failed"


def cli_error(value):
    text = value if isinstance(value, str) else json.dumps(value)
    code = classify(text)
    if code == "safety_provider":
        return EntryError(code, category=content_block.provider_category(value, error=True))
    return EntryError(code, text[:300])


# ------------------------------------------------------------------ one CLI process

class Activity:
    """One turn's clock, independent of both text output and HTTP reports."""

    def __init__(self, first_s=None):
        self.first_s = first_s
        self.start()

    def start(self):
        self.last = time.monotonic()
        self.seen = False
        self.max_gap = 0.0
        self.usage = {}
        self.model = None
        self.stopped = None

    def event(self):
        now = time.monotonic()
        self.max_gap = max(self.max_gap, now - self.last)
        self.last = now
        self.seen = True

    def silent_s(self):
        return (self.stopped or time.monotonic()) - self.last

    async def watch(self, answer):
        # Recheck the clock on expiry. No timer/task per delta, and even a blocked
        # handshake or stdin write is bounded. Unwind the process before retrying.
        work = asyncio.create_task(answer)
        try:
            while not work.done():
                left = (EVENT_IDLE_S if self.seen else self.first_s or FIRST_EVENT_S) - self.silent_s()
                if left <= 0:
                    raise EntryError("silent")
                await asyncio.wait([work], timeout=left)
            return work.result()
        finally:
            self.stopped = time.monotonic()
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)


@contextlib.contextmanager
def scratch():
    """<tmp>/run is the empty working directory; what the CLI is started with lies beside it, not inside."""
    root = Path(tempfile.mkdtemp(prefix=TMP_PREFIX))   # 0700
    try:
        (root / "run").mkdir()
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def sweep_stale(now: Optional[float] = None) -> None:
    """Directories a killed worker left behind."""
    for p in Path(tempfile.gettempdir()).glob(TMP_PREFIX + "*"):
        with contextlib.suppress(OSError):
            st = p.lstat()
            if st.st_uid == os.getuid() and (now or time.time()) - st.st_mtime > STALE_TMP_S and not p.is_symlink():
                shutil.rmtree(p, ignore_errors=True)


@contextlib.asynccontextmanager
async def process(argv: list, cwd: Path, *, env=None, trial=None):
    """The CLI in its own process group; that group, and only that one, is ended on the way out."""
    options = dict(start_new_session=True, limit=LINE_LIMIT, stdin=asyncio.subprocess.PIPE,
                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    if trial:
        from worker.trial_sandbox import Launch
        launch = Launch(trial, "", cwd.parent)
        launch.extra_env = env or {}
        proc = await launch.spawn(argv, cwd, **options)
    else:
        proc = await asyncio.create_subprocess_exec(*argv, cwd=str(cwd), env=agent_env(env), **options)
    shield.order(proc.pid)
    tail = bytearray()

    async def drain():
        while chunk := await proc.stderr.read(4096):
            tail.extend(chunk)
            del tail[:-4000]

    pump = asyncio.create_task(drain())
    proc.err_text = lambda: tail.decode(errors="replace")
    try:
        yield proc
    finally:
        for sig, wait in ((signal.SIGTERM, 1.0), (signal.SIGKILL, 5.0)):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, sig)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), wait)
                break
        with contextlib.suppress(ProcessLookupError, PermissionError):   # children that outlived the leader
            os.killpg(proc.pid, signal.SIGKILL)
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
        if release := getattr(proc, "trial_release", None):
            await release
        children.release(proc)


async def json_lines(proc):
    async for raw in proc.stdout:
        with contextlib.suppress(ValueError):
            obj = json.loads(raw)
            if isinstance(obj, dict):
                yield obj


# ------------------------------------------------------------------ claude

def claude_timeouts(first_s=None):
    # API_TIMEOUT_MS bounds headers, not the stream. Avoid replaying a broken stream as a second request.
    first, idle = str(int((first_s or FIRST_EVENT_S) * 1000)), str(int(EVENT_IDLE_S * 1000))
    # Without tools the CLI still reads a file named as @path in a prompt, and adds it to the request.
    return {"CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
            "API_TIMEOUT_MS": first, "CLAUDE_STREAM_FIRST_BYTE_TIMEOUT_MS": first,
            "CLAUDE_STREAM_IDLE_TIMEOUT_MS": idle, "CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS": idle,
            "CLAUDE_CODE_MAX_RETRIES": "0", "CLAUDE_CODE_RETRY_WATCHDOG": "0",
            "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK": "1"}


def claude_args(binary: str, model: Optional[str], system_file: str) -> list:
    return [binary, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--safe-mode",
            # user settings only: where a machine's own account / relay is configured. Safe mode keeps hooks,
            # plugins and MCP servers in them off, and with no tools their permission rules grant nothing.
            "--setting-sources", "user", "--disable-slash-commands", "--no-session-persistence",
            "--permission-mode", "dontAsk", "--system-prompt-file", system_file,
            *(["--model", model] if model else [])]


def inline_images(messages: list) -> list:
    # The server has already downloaded and validated remote inputs. The CLI gets no URL or local path.
    images = [image for m in messages for image in m.get("images", [])]
    for image in images:
        if (image.get("type") != "base64" or image.get("media_type") not in
                ("image/jpeg", "image/png", "image/webp", "image/gif") or not isinstance(image.get("data"), str)):
            raise EntryError("unsafe", "invalid inline image")
    return images


def claude_input(prompt: str, images: list) -> bytes:
    if not images:
        return prompt.encode()
    content = [{"type": "image", "source": image} for image in images]
    content.append({"type": "text", "text": prompt})
    return (json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n").encode()


async def run_claude(binary: str, model: Optional[str], messages: list, emit: Emit, *, activity=None, trial=None) -> dict:
    system, prompt = split_messages(messages)
    images = inline_images(messages)
    with scratch() as root:
        sysfile = root / "system.txt"
        sysfile.write_text(system, encoding="utf-8")
        args = claude_args(binary, model, str(sysfile))
        if images:
            args += ["--input-format", "stream-json"]
        async with process(args, root / "run", env=claude_timeouts(), trial=trial) as proc:
            if activity:
                activity.start()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                proc.stdin.write(claude_input(prompt, images))
                await proc.stdin.drain()
                proc.stdin.close()
            return await claude_reply(proc, emit, activity=activity)


async def claude_reply(proc, emit, locked=False, activity=None):
    sent = False
    counters = {}
    async for obj in json_lines(proc):
        kind = obj.get("type")
        event = obj.get("event") if kind == "stream_event" else obj
        if category := content_block.provider_category(event):
            raise EntryError("safety_provider", category=category)
        if kind == "system" and obj.get("subtype") == "init":
            if obj.get("tools") != [] or obj.get("mcp_servers") != []:
                raise EntryError("unsafe", "claude init lists tools or MCP servers")
            if activity:
                activity.model = obj.get("model")
            locked = True
        elif kind == "stream_event":
            event = obj.get("event") or {}
            block, delta = event.get("content_block") or {}, event.get("delta") or {}
            if "tool" in str(block.get("type") or ""):
                raise EntryError("unsafe", "claude started a tool")
            if activity and (event.get("type") in ("message_start", "message_delta", "message_stop",
                                                  "content_block_start", "content_block_stop")
                             or delta.get("type") in ("text_delta", "thinking_delta", "signature_delta")):
                activity.event()
                # message_delta updates only some cumulative counters, usually output_tokens.
                if update := (event.get("message") or event).get("usage"):
                    counters.update(update)
                    activity.usage = claude_usage(counters)
            if delta.get("type") == "text_delta" and delta.get("text"):
                if not locked:
                    raise EntryError("unsafe", "claude answered before its init event")
                sent = True
                await emit(delta["text"])
        elif kind == "assistant" and activity and not obj.get("error"):
            message = obj.get("message") or {}
            if message.get("content") and message.get("model") != "<synthetic>":
                activity.event()
                activity.model = message.get("model") or activity.model
                counters.update(message.get("usage") or {})
                activity.usage = claude_usage(counters)
        elif kind == "result":
            text = str(obj.get("result") or "")
            usage = claude_usage(obj.get("usage"))
            if activity and usage:
                activity.usage = usage
            if obj.get("is_error") or obj.get("subtype") not in (None, "success"):
                if category := content_block.provider_category(obj.get("errors"), error=True):
                    raise EntryError("safety_provider", category=category)
                raise cli_error(text)
            if not locked:
                raise EntryError("unsafe", "claude finished without its init event")
            if activity:
                activity.event()
            if text and not sent:
                await emit(text)
            return usage
    raise cli_error(proc.err_text())


def claude_usage(u) -> dict:
    u = u if isinstance(u, dict) else {}
    n = lambda k: u[k] if type(u.get(k)) is int and u[k] >= 0 else None   # noqa: E731
    inp, out = n("input_tokens"), n("output_tokens")
    if inp is None or out is None:
        return {}
    read, write = n("cache_read_input_tokens") or 0, n("cache_creation_input_tokens") or 0
    totals = {"input": inp + read + write, "output": out, "cache_read": read, "cache_write": write}
    split = u.get("cache_creation")
    if isinstance(split, dict):
        short, long = (split.get(k, 0) for k in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"))
        if type(short) is int and type(long) is int and min(short, long) >= 0 and short + long == write:
            totals["cache_write_1h"] = long
    return totals


# ------------------------------------------------------------------ codex

def locked_catalog(raw: dict) -> dict:
    """The CLI's own model catalog with everything that hands a model a tool blanked."""
    models = []
    for m in raw.get("models") or []:
        m = dict(m)
        m.update(shell_type="disabled", apply_patch_tool_type=None, tool_mode="direct", multi_agent_version="disabled",
                 experimental_supported_tools=[], supports_search_tool=False, input_modalities=["text", "image"],
                 include_skills_usage_instructions=False, include_plugin_usage_instructions=False,
                 include_apps_usage_instructions=False)
        models.append(m)
    return {"models": models}


def codex_args(binary: str, catalog_file: str, extra: tuple = ()) -> list:
    # Keep the sandbox and tool checks. This is a chat, so don't prepend the machine's skills, local
    # environment or instructions for using development tools to the chat instructions.
    return [binary, "app-server", "--stdio",
            "-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
            "-c", "project_doc_max_bytes=0", "-c", "notify=[]",
            "-c", "model_verbosity=" + json.dumps(VERBOSITY), "-c", 'developer_instructions=""',
            "-c", "skills.include_instructions=false", "-c", "include_environment_context=false",
            "-c", "include_permissions_instructions=false", "-c", "include_collaboration_mode_instructions=false",
            "-c", "include_apps_instructions=false",
            "-c", "model_catalog_json=" + json.dumps(catalog_file),
            *(x for f in CODEX_OFF for x in ("--disable", f)), *extra]


def codex_thread(cwd: str, model: Optional[str], system: str, mcp_names: list) -> dict:
    return {"cwd": cwd, "sandbox": "read-only", "approvalPolicy": "never", "ephemeral": True, "environments": [],
            "baseInstructions": system, **({"model": model} if model else {}),
            "config": {"mcp_servers": {n: {"enabled": False} for n in mcp_names}}}


class AgentText:
    """Only agentMessage text from the ephemeral thread and its one turn."""
    def __init__(self, thread, items=CODEX_ITEMS):
        self.items = items
        self.thread, self.turn = thread, None
        self.order = {}
        self.hidden = set()
        self.text = GPTText("\n\n")

    def position(self, key):
        if not isinstance(key, str) or not key or key in self.hidden:
            raise OutputConflict
        return self.order.setdefault(key, len(self.order)), 0

    def agent(self, item, *, started=False):
        if item.get("type") not in self.items:
            raise EntryError("unsafe")
        if item["type"] == "agentMessage":
            if not started and item.get("status", "completed") != "completed":
                raise OutputConflict
            return True
        if key := item.get("id"):
            if key in self.order:
                raise OutputConflict
            self.hidden.add(key)
        return False

    def read(self, method, p):
        turn = p.get("turn") or {}
        if p.get("threadId", self.thread) != self.thread:
            raise OutputConflict
        for tid in (p.get("turnId"), turn.get("id")):
            if tid is not None:
                if self.turn is not None and tid != self.turn:
                    raise OutputConflict
                self.turn = tid
        if method == "item/agentMessage/delta":
            return self.text.write(self.position(p.get("itemId")), p.get("delta"))
        if method in ("item/started", "item/completed"):
            item = p["item"]
            if self.agent(item, started=method == "item/started"):
                if p.get("itemId", item.get("id")) != item.get("id"):
                    raise OutputConflict
                pos = self.position(item.get("id"))
                if method == "item/completed" and "text" in item:
                    return self.text.write(pos, item["text"], full=True)
        if method == "turn/completed":
            if turn.get("status") != "completed" or turn.get("error"):
                raise cli_error(turn.get("error"))
            if turn.get("items"):
                return self.text.finish((self.position(item.get("id")), item.get("text"))
                                        for item in turn["items"] if self.agent(item))


class Codex:
    """One `codex app-server` over stdio: a handful of JSON-RPC calls, strict about anything it did not expect."""
    ITEMS = CODEX_ITEMS

    def __init__(self, proc):
        self.proc, self.n, self.lines = proc, 0, json_lines(proc)
        self.provider = None

    async def send(self, **msg) -> None:
        try:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode())
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            raise cli_error(self.proc.err_text()) from None

    async def next(self) -> dict:
        async for obj in self.lines:
            method = obj.get("method") or ""
            if method and "id" in obj:   # the server side asks us something: an approval, a tool call, a question
                await self.asked(obj)
                continue
            if method.startswith("mcpServer/startupStatus"):
                raise EntryError("unsafe", "codex started an MCP server")
            if "error" in obj and "id" in obj:
                raise cli_error(obj["error"])
            if method == "error":
                params = obj.get("params") or {}
                fault = cli_error(params.get("error"))
                if not params.get("willRetry") or fault.category:
                    raise fault
            if method in ("item/started", "item/completed"):
                kind = ((obj.get("params") or {}).get("item") or {}).get("type")
                if kind not in self.ITEMS:
                    raise EntryError("unsafe", f"codex item {kind}")
            return obj
        raise cli_error(self.proc.err_text())

    async def asked(self, obj) -> None:
        raise EntryError("unsafe", "codex asked for " + obj["method"])

    async def call(self, method: str, params: dict) -> dict:
        self.n += 1
        await self.send(id=self.n, method=method, params=params)
        while True:
            obj = await self.next()
            if obj.get("id") == self.n:
                return obj.get("result") or {}

    async def open(self) -> list:
        """Handshake; returns the names of every MCP server any config layer defines."""
        await self.call("initialize", {"clientInfo": {"name": "agent-runtime", "version": "1"},
                                       "capabilities": {"experimentalApi": True}})
        await self.send(method="initialized")
        got = await self.call("config/read", {"includeLayers": False})
        if not isinstance(got.get("config"), dict):
            raise EntryError("unsafe", "codex config unreadable")
        cfg = got["config"]
        provider = cfg.get("model_provider")
        # Built-in IDs are reserved. Only providers defined by the operator can be tuned.
        if provider and provider in (cfg.get("model_providers") or {}):
            self.provider = provider
        return list(cfg.get("mcp_servers") or {})

    async def thread(self, cwd: str, model: Optional[str], system: str, mcp_names: list, activity=None, **more) -> str:
        """A new thread that was shown to be locked. Returns its id."""
        params = codex_thread(cwd, model, system, mcp_names) | more
        # The tool probe supplies its entire temporary provider on the command line.
        # A per-thread partial override there would be parsed before that definition.
        if activity and self.provider:
            params["config"]["model_providers"] = {self.provider: {
                "stream_idle_timeout_ms": int(EVENT_IDLE_S * 1000), "stream_max_retries": 0, "request_max_retries": 0}}
        started = await self.call("thread/start", params)
        box = started.get("sandbox") or {}
        if box.get("type") != "readOnly" or box.get("networkAccess") or started.get("approvalPolicy") != "never" \
                or (started.get("thread") or {}).get("environments") != []:
            raise EntryError("unsafe", "codex did not take the sandbox settings")
        if started.get("instructionSources") != []:   # e.g. ~/.codex/AGENTS.md: the owner's text, not the caller's
            raise EntryError("unsafe", "codex loaded an instruction file")
        if activity:
            activity.start()   # initialize, config/read and thread/start replies precede this turn
            activity.model = started.get("model")
        return started["thread"]["id"]

    async def turn(self, cwd: str, model: Optional[str], system: str, prompt: str, mcp_names: list, emit: Emit,
                   images=(), effort=None, activity=None) -> dict:
        thread = await self.thread(cwd, model, system, mcp_names, activity)
        await self.call_turn(thread, prompt, images, effort)
        usage, output = {}, AgentText(thread)
        while True:
            obj = await self.next()
            method, p = obj.get("method"), obj.get("params") or {}
            item = p.get("item") or {}
            # thread/started, turn/started and both userMessage notifications precede the upstream POST.
            if activity and (method in ("item/reasoning/summaryPartAdded", "item/reasoning/summaryTextDelta",
                                        "item/reasoning/textDelta", "item/agentMessage/delta", "item/plan/delta")
                             or method in ("item/started", "item/completed")
                             and item.get("type") in ("reasoning", "agentMessage", "plan")):
                activity.event()
            try:
                # The turn/start reply can follow the first item notifications.
                text = output.read(method, (obj.get("result") or {}) if obj.get("id") == self.n else p)
            except OutputConflict:
                raise EntryError("failed") from None
            if text:
                await emit(text)
            if method == "thread/tokenUsage/updated":
                total = (p.get("tokenUsage") or {}).get("total") or {}
                if type(total.get("inputTokens")) is int and type(total.get("outputTokens")) is int:
                    usage = {"input": total["inputTokens"], "output": total["outputTokens"]}
                    reasoning = total.get("reasoningOutputTokens")
                    if type(reasoning) is int and 0 <= reasoning <= usage["output"]:
                        usage["reasoning"] = reasoning
                    if type(total.get("cachedInputTokens")) is int:
                        usage["cache_read"] = total["cachedInputTokens"]
                    short, long = total.get("cacheWrite30mTokens", 0), total.get("cacheWrite12hTokens", 0)
                    if type(short) is int and type(long) is int and min(short, long) >= 0 and short + long:
                        usage.update(cache_write=short + long, cache_write_12h=long)
                    if activity:
                        activity.event()
                        activity.usage = usage
            elif method == "turn/completed":
                return usage

    async def call_turn(self, thread: str, prompt: str, images=(), effort=None) -> None:
        # The reply to turn/start may come after the first notifications: do not wait for it.
        await self.ask(thread, [*(("image", i) for i in images), ("text", prompt)], effort)

    async def ask(self, thread, blocks, effort=None) -> None:
        self.n += 1
        content = [{"type": "text", "text": value} if kind == "text" else
                   {"type": "image", "url": f"data:{value['media_type']};base64,{value['data']}"} for kind, value in blocks]
        await self.send(id=self.n, method="turn/start", params={
            "threadId": thread, "input": content,
            "effort": effort or config.get("AGENT_RUNTIME_OPENAI_ENTRY_CODEX_EFFORT") or "medium"})


async def run_codex(binary: str, model: Optional[str], messages: list, emit: Emit, catalog: dict, effort=None,
                    *, activity=None, trial=None) -> dict:
    system, prompt = split_messages(messages)
    with scratch() as root:
        cat = root / "models.json"
        cat.write_text(json.dumps(catalog), encoding="utf-8")
        run = root / "run"
        async with process(codex_args(binary, str(cat)), run, trial=trial) as proc:
            cli = Codex(proc)
            return await cli.turn(str(run), model, system, prompt, await cli.open(), emit, inline_images(messages),
                                  effort, activity)


# ------------------------------------------------------------------ is this machine's CLI really locked?

def tool_names(body: dict) -> list:
    """Every tool in a request to the model: the top-level list and the lists inside input items."""
    out = []

    def walk(tools):
        for t in tools or []:
            if isinstance(t, dict) and isinstance(t.get("tools"), list):
                walk(t["tools"])
            else:
                out.append((t.get("name") or t.get("type") or "?") if isinstance(t, dict) else "?")
    walk(body.get("tools"))
    for item in body.get("input") or []:
        if isinstance(item, dict):
            walk(item.get("tools"))
    return out


async def _stand_in(seen: list, reader, writer) -> None:
    """The model's side of one request: note what was sent, answer "ok"."""
    try:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        length = next((int(h.split(":", 1)[1]) for h in head.split("\r\n") if h.lower().startswith("content-length:")), 0)
        raw = await reader.readexactly(length)
        if not head.startswith("POST"):
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        else:
            seen.append(json.loads(raw))
            msg = {"type": "message", "role": "assistant", "id": "m", "content": [{"type": "output_text", "text": "ok"}]}
            usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
            events = [{"type": "response.created", "response": {"id": "r"}},
                      {"type": "response.output_item.done", "output_index": 0, "item": msg},
                      {"type": "response.completed", "response": {"id": "r", "usage": usage}}]
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n" + b"".join(
                f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events))
        await writer.drain()
    except (ValueError, OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        seen.append(None)   # an unreadable request proves nothing: the check fails
    finally:
        writer.close()


async def codex_catalog(binary: str) -> dict:
    with scratch() as root:
        async with process([binary, "debug", "models"], root / "run") as proc:
            proc.stdin.close()
            raw = json.loads(await proc.stdout.read())
    return raw


async def probe_codex(binary: str, *, only=None) -> dict:
    """{"models": [...], "catalog": {...}} once every offered model was seen to get no usable tool. No account is
    used: the CLI talks to a stand-in on 127.0.0.1, without credentials."""
    raw = await codex_catalog(binary)
    catalog = locked_catalog(raw)
    models = [m["slug"] for m in raw["models"] if m.get("visibility") == "list"]
    if only:
        if only not in models:
            raise EntryError("model")
        models = [only]
    if not models:
        raise EntryError("failed", "codex lists no models")
    seen: list = []

    async def quiet(_text):
        pass

    server = await asyncio.start_server(lambda r, w: _stand_in(seen, r, w), "127.0.0.1", 0, limit=LINE_LIMIT)
    try:
        port = server.sockets[0].getsockname()[1]
        extra = ("-c", 'model_provider="ar_probe"', "-c",
                 f'model_providers.ar_probe={{name="ar_probe",base_url="http://127.0.0.1:{port}/v1",'
                 'wire_api="responses",requires_openai_auth=false,stream_max_retries=0,request_max_retries=0}')
        with scratch() as root:
            cat = root / "models.json"
            cat.write_text(json.dumps(catalog), encoding="utf-8")
            async with process(codex_args(binary, str(cat), extra), root / "run") as proc:
                cli = Codex(proc)
                names = await cli.open()
                for model in models:
                    before = len(seen)
                    await cli.turn(str(root / "run"), model, BASE_PROMPT, "hi", names, quiet)
                    got = seen[before:]
                    if not got or any(b is None or b.get("model") != model for b in got):
                        raise EntryError("unsafe", f"no readable request for {model}")
                    if extra_tools := {t for b in got for t in tool_names(b)} - (set() if only else CODEX_HARMLESS_TOOLS):
                        raise EntryError("unsafe", f"{model} still gets {sorted(extra_tools)}")
    finally:
        server.close()
    return {"models": models, "catalog": catalog}


async def probe_claude(binary: str) -> dict:
    """The switches must exist in this version. That they worked is read from each request's init event."""
    with scratch() as root:
        async with process([binary, "--help"], root / "run") as proc:
            proc.stdin.close()
            text = (await proc.stdout.read()).decode(errors="replace")
    if missing := [f for f in CLAUDE_FLAGS if f not in text]:
        raise EntryError("unsafe", "claude has no " + ", ".join(missing))
    return {"models": None}


def signature(binary: str) -> Optional[tuple]:
    try:
        real = os.path.realpath(binary)
        st = os.stat(real)
        return real, st.st_mtime_ns, st.st_size
    except OSError:
        return None


def room(worker, memory=None) -> int:
    """How many idle processes this host can afford now. None at all as soon as memory is short."""
    info = memory or getattr(worker, "mem", {})
    if (info.get("level", "ok") != "ok" or getattr(worker, "mem", {}).get("level", "ok") != "ok"
            or getattr(getattr(worker, "mem_gate", None), "high", False)):
        return 0
    return 2 if (info.get("total_mb") or 0) <= 8192 else 4


def held(worker) -> bool:
    """Upgrade, handover or maintenance: nothing new is started beside the orders."""
    control = getattr(worker, "control", None)
    return bool((control and (control.yielding or not control.active or getattr(control, "multi", False)
                              and control.lagging()))
                or getattr(worker, "applying_upgrade", False) or getattr(worker, "upgraded", False)
                or getattr(worker, "maintenance", False)
                or ((beat := getattr(worker, "beat", None)) and beat.held()))


class WarmProcess:
    """One locked CLI in an empty directory. No session id, token or pathname comes from a client."""
    def __init__(self, key):
        self.key = key
        self.stack = contextlib.AsyncExitStack()
        self.proc = None
        self.locked = False
        self.last_used = 0.0
        self.reservation = None

    def reserve(self, directory, limit):
        """Workers and overlapping generations on one host share the existing state directory."""
        if not directory:  # standalone CLI / test, single pool
            return True
        for index in range(limit):
            try:
                handle = (directory / f"assist-{index}.lock").open("a")
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    handle.close()
                    continue
            except OSError:
                return False
            self.reservation = handle
            return True
        return False

    def release(self):
        if self.reservation:
            self.reservation.close()
            self.reservation = None

    async def start(self, binary, catalog):
        _, adapter, _, system, _, _ = self.key
        root = self.stack.enter_context(scratch())
        self.cwd = root / "run"
        if adapter == "codex":
            cat = root / "models.json"
            cat.write_text(json.dumps(catalog), encoding="utf-8")
            args = codex_args(binary, str(cat))
        else:
            path = root / "system.txt"
            path.write_text(system, encoding="utf-8")
            args = claude_args(binary, self.key[2], str(path)) + ["--input-format", "stream-json"]
        env = claude_timeouts() if adapter == "claude_code" else None
        self.proc = await self.stack.enter_async_context(process(args, self.cwd, env=env))
        if adapter == "codex":
            self.cli = Codex(self.proc)
            self.names = await self.cli.open()

    async def turn(self, prompt, emit, activity=None):
        _, adapter, model, system, _, effort = self.key
        if adapter == "codex":
            # The process stays warm. A fresh ephemeral thread gets the server's bounded transcript,
            # a new lock check, and per-turn (not cumulative) metering.
            return await self.cli.turn(str(self.cwd), model, system, prompt, self.names, emit, effort=effort,
                                       activity=activity)
        line = {"type": "user", "message": {"role": "user", "content": prompt}}
        if activity:
            activity.start()
        self.proc.stdin.write((json.dumps(line) + "\n").encode())
        await self.proc.stdin.drain()
        usage = await claude_reply(self.proc, emit, self.locked, activity)
        self.locked = True
        return usage

    async def close(self):
        # Let an idle CLI leave on EOF before the process context cleans up its own group.
        try:
            if self.proc and self.proc.returncode is None:
                self.proc.stdin.close()
                with contextlib.suppress(asyncio.TimeoutError, BrokenPipeError, ConnectionResetError):
                    await asyncio.wait_for(self.proc.wait(), 1.5)
        finally:
            self.release()
            await self.stack.aclose()


class WarmPool:
    """Idle processes only. A checked-out process cannot be evicted or concurrently reused."""
    TTL = 600

    def __init__(self, worker):
        self.worker = worker
        self.idle = {}
        self.memory = None
        self.lock = asyncio.Lock()
        self.timer = None
        self.closed = False

    def capacity(self):
        return 0 if self.closed else room(self.worker, self.memory)

    async def trim(self, *, clear=False):
        async with self.lock:
            await self._trim(0 if clear else self.capacity())

    async def _trim(self, limit):
        cutoff = time.monotonic() - self.TTL
        for key, slot in list(self.idle.items()):
            if slot.last_used <= cutoff or slot.proc.returncode is not None or len(self.idle) > limit:
                self.idle.pop(key)
                await slot.close()
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.idle:
            oldest = next(iter(self.idle.values()))
            loop = asyncio.get_running_loop()
            delay = max(.01, oldest.last_used + self.TTL - time.monotonic())
            self.timer = loop.call_later(delay, lambda: loop.create_task(self.trim()))

    async def answer(self, req, binary, state, emit, *, activity=None, fresh=False):
        system, prompt = split_messages(req["messages"])
        key = (req["assist"], req["adapter"], req.get("model"), system, state.get("sig"), req.get("effort"))
        async with self.lock:
            await self._trim(self.capacity())
            slot = None if fresh else self.idle.pop(key, None)
            if slot:
                slot.release()
        try:
            if slot is None:
                slot = WarmProcess(key)
                await slot.start(binary, state.get("catalog"))
            usage = await slot.turn(prompt, emit, activity)
            async with self.lock:
                limit = self.capacity()
                if key not in self.idle and limit and slot.proc.returncode is None:
                    await self._trim(limit - 1)
                    if slot.reserve(getattr(self.worker, "state_dir", None), limit):
                        slot.last_used = time.monotonic()
                        self.idle[key] = slot
                        slot = None
                        await self._trim(self.capacity())
            return usage
        finally:
            if slot is not None:
                await slot.close()


class Lane:
    """The worker's side: which executors are open, the long poll, the requests in progress."""

    def __init__(self, worker, log):
        self.worker, self.log = worker, log
        self.state: dict = {}     # adapter -> {"sig", "at", "ok", "models", "catalog"}
        self.jobs: set = set()
        self.warm = WarmPool(worker)
        self.waiting = entry_tools.Waiting(self)     # sessions whose tool calls are with the caller
        self.trying: Optional[asyncio.Task] = None   # the check of the tools
        self.poll_done = asyncio.Event()
        self.poll_done.set()

    @property
    def polling(self) -> bool:
        return not self.poll_done.is_set()

    def binary(self, adapter: str) -> str:
        return config.get(ADAPTERS[adapter])

    def names(self) -> list:
        names = [a for a in ADAPTERS if a in (self.worker.adapters or [])]
        if machine.is_cloud_host(getattr(self.worker, "host", None)):
            names = [a for a in names if probe.cloud_report_ready(self.worker, a)]
        return names

    def stale(self, adapter: str) -> bool:
        s = self.state.get(adapter)
        return (not s or s["sig"] != signature(self.binary(adapter))
                or (not s["ok"] and time.monotonic() - s["at"] > UNSAFE_RETRY_S))

    async def check(self) -> None:
        for a in self.names():
            if not self.stale(a):
                continue
            s = {"sig": signature(self.binary(a)), "ok": False, "at": time.monotonic()}
            try:
                probe = probe_codex if a == "codex" else probe_claude
                s.update(await asyncio.wait_for(probe(self.binary(a)), 120), ok=True)
                self.log(f"openai entry: {a} open (no tools, verified)")
                self.try_tools(a, s)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log(f"openai entry: {a} stays closed ({type(e).__name__}: {str(e)[:200]})")
            s["at"] = time.monotonic()
            self.state[a] = s

    def try_tools(self, adapter: str, state: dict) -> None:
        """Beside the lane: chats without tools do not wait for this."""
        before = self.trying

        async def work():
            if before:
                await asyncio.gather(before, return_exceptions=True)
            state["tools"] = await entry_tools.check(adapter, self.binary(adapter), state, self.log)
        self.trying = asyncio.create_task(work())

    def open(self) -> dict:
        return {a: self.state[a].get("models") for a in self.names() if (self.state.get(a) or {}).get("ok")}

    def relays(self) -> list:
        """The executors that were shown to hand on a caller's tools, and only those."""
        return [a for a in self.open() if self.state[a].get("tools")]

    def held(self) -> bool:
        return held(self.worker)

    async def loop(self) -> None:
        if config.get("AGENT_RUNTIME_OPENAI_ENTRY") == "0":
            return
        await asyncio.to_thread(sweep_stale)
        wait, enabled = 0.0, False
        try:
            while True:
                if wait:
                    await asyncio.sleep(wait)
                if self.held():
                    await self.warm.trim(clear=True)
                    await self.waiting.trim(clear=True)
                    wait = 5.0
                    continue
                try:
                    asked = time.monotonic()
                    if enabled:   # nobody has an entry key: no process is started for this lane at all
                        await self.check()
                    if self.held():  # the probe may have overlapped an upgrade
                        continue
                    self.poll_done.clear()
                    r = await self.worker.post("/w/openai/lease", {
                        "worker_id": self.worker.worker_id, "checked": enabled, "images": True, "adapters": self.open(),
                        "tools": self.relays(),
                        "assist": True, "trial_isolation": getattr(self.worker, "trial_ready", False),
                        "warm": [k[0] for k in self.warm.idle]},
                        timeout=POLL_WAIT_S + 15)
                    if r.status_code == 404:
                        wait = OLD_SERVER_RETRY_S if r.json().get("error_code") != "UNKNOWN_WORKER" else 15.0
                        continue
                    r.raise_for_status()
                    data, wait = r.json(), 0.0
                except Exception as e:
                    wait = min(60.0, max(2.0, wait * 2))
                    if wait == 2.0:
                        self.log(f"openai entry: poll failed ({type(e).__name__})")
                    continue
                finally:
                    self.poll_done.set()
                await self.warm.trim(clear=not data.get("assist_enabled"))
                await self.waiting.trim()
                changed, enabled = enabled != bool(data.get("enabled")), bool(data.get("enabled"))
                if not data.get("request") and not changed and time.monotonic() - asked < 1:
                    wait = 1.0    # a server that does not hold the poll open must not be asked in a tight loop
                if data.get("request"):
                    job = asyncio.create_task(self.run(data["request"]))
                    self.jobs.add(job)
                    job.add_done_callback(self.jobs.discard)
                    if control := getattr(self.worker, "control", None):
                        job.add_done_callback(lambda _: control.update())
                    if wake := getattr(self.worker, "wake_if_idle", None):
                        job.add_done_callback(lambda _: wake())
        finally:
            self.warm.closed = True
            pending = [*self.jobs, *([self.trying] if self.trying else ())]
            for j in pending:
                j.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await self.warm.trim(clear=True)
            await self.waiting.close()

    async def run(self, req: dict) -> None:
        report = Report(self.worker, req["id"], restart=req.get("restart", False), tools="tools" in req)
        sender = asyncio.create_task(report.loop())
        work = asyncio.create_task(self.answer(req, report))
        try:
            await asyncio.wait([sender, work], return_when=asyncio.FIRST_COMPLETED)
            if not work.done():        # the server no longer wants it (caller gone, timed out) or is unreachable
                return
            try:
                report.finish(usage=work.result())
            except EntryError as e:
                self.log(f"openai entry {req['id']}: {e.code}")  # CLI errors can include caller content
                if e.code == "unsafe" and req["adapter"] in self.state:
                    self.state[req["adapter"]].update(ok=False, at=time.monotonic())
                report.finish(error=e.code, category=e.category)
            except Exception as e:
                self.log(f"openai entry {req['id']}: {type(e).__name__}")
                report.finish(error="failed")
            await sender
        finally:
            for t in (work, sender):
                t.cancel()
            await asyncio.gather(work, sender, return_exceptions=True)   # the CLI and its directory are gone after this

    async def answer(self, req: dict, report: "Report") -> dict:
        await report.accepted.wait()  # an expired, unacknowledged hand-over must not start a CLI
        for fresh in (False, True):
            report.activity.start()
            try:
                return await report.activity.watch(self.attempt(req, report, fresh))
            except EntryError as e:
                # For external requests the server owns the one retry, even when the only
                # possible destination is a new process here. The old CLI has already exited.
                if not req.get("assist") or e.code != "silent" or fresh or report.activity.seen:
                    raise
                self.log(f"openai entry {req['id']}: no first event, restarting CLI")

    async def attempt(self, req: dict, report: "Report", fresh: bool) -> dict:
        a = req["adapter"]
        s = self.state.get(a) or {}
        if a not in ADAPTERS or not s.get("ok"):
            raise EntryError("unsafe", "executor not open")
        if machine.is_cloud_host(getattr(self.worker, "host", None)) and not await probe.cloud_ready(self.worker, a):
            raise EntryError("auth", "No active local subscription login")
        trial = req if req.get(trial_isolation.FEATURE) else None
        if trial:
            from worker import trial_sandbox
            if not await asyncio.to_thread(trial_sandbox.ready):
                self.worker.trial_ready = False
                raise EntryError(trial_isolation.UNAVAILABLE)
        if "tools" in req:
            return await entry_tools.answer(self.waiting, req, self.binary(a), s, report, trial)
        if req.get("assist") and not trial:
            return await self.warm.answer(req, self.binary(a), s, report.text, activity=report.activity, fresh=fresh)
        if a == "codex":
            return await run_codex(self.binary(a), req.get("model"), req["messages"], report.text, s["catalog"],
                                   req.get("effort"), activity=report.activity, trial=trial)
        return await run_claude(self.binary(a), req.get("model"), req["messages"], report.text, activity=report.activity, trial=trial)


class Report:
    """Sends what was printed as it comes: whatever piled up during one POST goes with the next."""

    def __init__(self, worker, rid: str, *, restart=False, tools=False):
        self.worker, self.rid = worker, rid
        self.restart = restart
        self.activity = Activity(entry_tools.FIRST_S if tools else None)
        self.parts = [] if tools else None      # of an answer with tools: text, calls and their arguments in order
        self.more = {}                          # what the last report says beside the usage
        self.buf, self.seq, self.end = [], 0, None
        self.accepted = asyncio.Event()
        self.wake = asyncio.Event()

    async def text(self, t: str) -> None:
        self.buf.append(t)
        self.wake.set()

    async def part(self, kind: str, value) -> None:
        if self.parts and kind != "call" and kind in self.parts[-1]:
            self.parts[-1][kind] += value
        else:
            self.parts.append({kind: value})
        self.wake.set()

    def finish(self, usage: Optional[dict] = None, error: Optional[str] = None, category=None) -> None:
        self.end = {"done": True, "usage": usage or self.activity.usage or None, "error": error,
                    **({} if error else self.more)}
        if category:
            self.end["category"] = category
        self.wake.set()

    async def loop(self) -> None:
        previous = time.monotonic()
        while True:
            end, text = self.end, "".join(self.buf)
            self.buf.clear()
            self.wake.clear()
            self.seq += 1
            quiet = self.activity.silent_s()
            body = {"seq": self.seq, "text": text, "model_seen": self.activity.seen,
                    "cli_silent_s": round(quiet, 3), "max_event_gap_ms": round(max(quiet, self.activity.max_gap) * 1000),
                    **(end or {})}
            if self.parts:
                body["parts"], self.parts = self.parts[:MAX_PARTS], self.parts[MAX_PARTS:]
                if self.parts:      # the rest, and the end, with the next report
                    for k in end or ():
                        body.pop(k)
                    end = None
                    self.wake.set()
            if self.restart:
                body["restart"] = True
            if not end and self.activity.usage:
                body["usage"] = self.activity.usage
            # Bound *all* retries from the last confirmed send, even if a POST or its reply is lost.
            sent = time.monotonic()
            try:
                if not await asyncio.wait_for(self.post(body), previous + REPORT_LEASE_S - sent) or end:
                    return
            except asyncio.TimeoutError:
                return
            previous = sent
            self.accepted.set()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.wake.wait(), IDLE_BEAT_S)

    async def post(self, body: dict) -> bool:
        """False: stop. A repeated seq is ignored by the server, so a retry never doubles text."""
        for pause in (0.2, 1.0, None):
            try:
                r = await self.worker.post(f"/w/openai/{self.rid}/events",
                                           {"worker_id": self.worker.worker_id, **body}, timeout=10)
                if r.status_code < 500:
                    return r.status_code == 200 and not r.json().get("cancel")
            except Exception:
                pass
            if pause is None:
                return False
            await asyncio.sleep(pause)
        return False


from worker import entry_tools  # noqa: E402  (it builds on this module)
