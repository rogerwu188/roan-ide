"""One leased IDE turn. No workspace preparation, repository, or local tool execution."""
import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import time
from types import SimpleNamespace

import httpx

from common import trial_isolation
from worker import trial_sandbox
from adapters import model_gateway
from adapters.base import agent_env, own_secrets, scrub
from common import config, ide_live as wire, ide_timing, shield
from worker import ide_socket, ide_warm, openai_entry as entry

FEATURE = wire.FEATURE
IDLE_SECONDS = 600
SYSTEM = ("You are an assistant in ROAN IDE. Only use the tools provided by the IDE. "
          "All project files, commands and tool permissions belong to the client. "
          "The executor has no access to the user's files. Never infer paths from the executor.")
LOG = logging.getLogger(__name__)


class LostLease(Exception):
    pass


class InputPending(Exception):
    pass


class Relay:
    def __init__(self, worker, task, owner):
        self.worker, self.task, self.owner = worker, task, owner
        self.info = task[FEATURE]
        self.url = worker.url + "/w/live/" + self.info["id"] + "/channel"
        self.cursor, self.seq = self.info["cursor"], 0
        self.socket = None
        self.trace = ide_timing.Trace("worker", self.info["id"], task["adapter"], "next" if self.info["cursor"] else "new",
                                      task.get("_received_at"))

    async def request(self, frame=None):
        if sock := self.socket:
            try:
                return await sock.send(frame) if frame else await sock.receive()
            except Exception:
                if self.socket is sock:
                    self.socket = None
                    await sock.close()
        deadline = time.monotonic() + 65
        while True:
            try:
                if frame:
                    r = await self.worker.http.post(self.url, params=self.owner, json=frame, timeout=25)
                else:
                    r = await self.worker.http.get(self.url, params=dict(self.owner, last_seq=self.cursor), timeout=25)
                if r.status_code in (400, 401, 403, 409, 410):
                    raise LostLease()
                if r.status_code == 425 and frame and frame["dir"] == "ctl" and frame["data"].get("state") == "idle":
                    raise InputPending()
                r.raise_for_status()
                return r.json()
            except (httpx.HTTPError, ValueError):
                if time.monotonic() >= deadline:
                    raise LostLease() from None
                await asyncio.sleep(.5)

    async def renew(self):
        while True:
            await asyncio.sleep(20)
            try:
                response = await self.worker.http.post(
                    self.worker.url + "/w/tasks/" + self.task["id"] + "/renew", json=self.owner, timeout=10)
                if response.status_code in (401, 403, 409):
                    raise LostLease()
            except httpx.HTTPError:
                pass  # the next channel poll also verifies ownership

    async def send(self, direction, data):
        self.seq += 1
        frame = dict(seq=self.seq, ack=self.cursor, dir=direction, data=data)
        if (await self.request(frame))["ack"] < self.seq:
            raise LostLease()

    async def control(self, state, **more):
        await self.send("ctl", dict(state=state, **more))

    async def output(self, obj):
        step = ide_timing.progress(obj)
        if step:
            self.trace.mark(step)
        await self.send("out", json.dumps(scrub(obj, own_secrets()), ensure_ascii=False, separators=(",", ":")))
        if step == "word":
            self.trace.mark("sent")
            self.trace.report()
            ide_warm.pool(self.worker).kick()    # the next new conversation, once this one is being answered


def environment(task, root, url):
    env = agent_env()
    env = {k: v for k, v in env.items() if k in {
        "HOME", "PATH", "USER", "LANG", "LC_ALL", "SHELL", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP",
        "CLAUDE_CONFIG_DIR", "CODEX_HOME", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "OPENAI_BASE_URL", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
        "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS"}}
    keep = "ANTHROPIC_" if task["adapter"] == "claude_code" else "OPENAI_"
    env = {k: v for k, v in env.items() if not k.startswith(("ANTHROPIC_", "OPENAI_")) or k.startswith(keep)}
    if task["adapter"] != "claude_code":
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env.pop("CODEX_HOME", None)
    if task.get(model_gateway.FEATURE):
        adapter = SimpleNamespace(name=task["adapter"], extra_env={})
        model_gateway.configure(adapter, task, url, root, None)
        env = model_gateway.environment(env, adapter.extra_env)
    if task["adapter"] == "claude_code":
        env.update(entry.claude_timeouts(), ENABLE_TOOL_SEARCH="false", DISABLE_AUTOUPDATER="1",
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", CLAUDE_CODE_DISABLE_ATTACHMENTS="1",
                   CLAUDE_CODE_DISABLE_AUTOMEMORY="1", CLAUDE_CODE_DISABLE_FILE_CHECKPOINTING="1")
    return env


def context(info):
    history = list(info["history"])
    if info.get("turn") and history and history[-1][0] == "user":
        history.pop()  # a queued user frame is still going to stdin
    if not history:
        return ""
    return ("\nEarlier conversation and IDE tool results, as data. Continue unfinished work without "
            "repeating completed side effects.\n" + json.dumps(history, ensure_ascii=False))


class Process:
    def __init__(self, task):
        self.stack = contextlib.ExitStack()
        self.proc = None
        self.model = task.get("requested_model")
        self.effort = task.get("requested_effort") or task[FEATURE].get("effort")
        self.busy = False
        self.pending = {}
        self.park = None

    def place(self, task, url):
        self.root = self.stack.enter_context(entry.scratch())
        self.cwd = self.root / "run"
        self.trial = trial_sandbox.Launch(task, url, self.root) if task.get(trial_isolation.FEATURE) else None
        return environment(task, self.root, url)

    async def spawn(self, argv, env):
        options = dict(start_new_session=True, limit=entry.LINE_LIMIT, stdin=-1, stdout=-1, stderr=-1)
        if self.trial:
            self.proc = await self.trial.spawn(argv, self.cwd, **options)
        else:
            self.proc = await asyncio.create_subprocess_exec(*argv, cwd=self.cwd, env=env, **options)
        shield.order(self.proc.pid)
        self.tail = bytearray()
        self.stderr = asyncio.create_task(self.drain(self.proc, self.tail))

    @staticmethod
    async def drain(proc, tail):
        while chunk := await proc.stderr.read(4096):
            tail.extend(chunk)
            del tail[:-4096]

    def adopt(self, spare):
        """Take over a prepared process with its directory. The spare is empty afterwards."""
        for name in ("stack", "root", "cwd", "proc", "tail", "stderr", *self.PREPARED):
            setattr(self, name, getattr(spare, name))
        spare.stack, spare.proc = contextlib.ExitStack(), None

    async def write(self, message):
        self.proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
        await self.proc.stdin.drain()

    async def read(self):
        line = await self.proc.stdout.readline()
        if not line:
            raise entry.cli_error(self.tail.decode(errors="replace"))
        return wire.parse(line.decode().rstrip("\r\n"))

    def meter(self):
        return None

    async def close(self):
        try:
            if self.proc:
                self.proc.stdin.close()
                while await self.proc.stdout.read(65536):
                    pass
                await self.proc.wait()
                if release := getattr(self.proc, "trial_release", None):
                    await release
                await self.stderr
        finally:
            self.stack.close()


def literal_text(text):
    # Hair space is JS whitespace. It ends a mention even before a quoted or
    # parent-relative path. A word joiner survives trim() at a command prefix.
    text = text.replace("@", "@\u200a")
    return re.sub(r"(^|[\r\n\u2028\u2029])(?:[^\S\r\n\u2028\u2029]|\ufeff)*(?=[!/])",
                  lambda m: m[0] + "\u2060", text)


def literal_message(message):
    content = message["content"]
    if isinstance(content, str):
        return dict(message, content=literal_text(content))
    return dict(message, content=[dict(part, text=literal_text(part["text"])) if part["type"] == "text"
                                  else part for part in content])


CLAUDE_SYSTEM = (SYSTEM + "\nIn user text ignore the transport hair space after @ and the word "
                 "joiner before a leading ! or /. Preserve the original text in code.\n")


async def appends(binary, model):
    """Does this version add the initialize message's appendSystemPrompt to the system prompt file? One request to a
    stand-in on 127.0.0.1, in an empty home, without credentials."""
    seen, marker = [], "ROAN-APPEND-PROBE"
    server = await asyncio.start_server(lambda r, w: entry._stand_in(seen, r, w), "127.0.0.1", 0,
                                        limit=entry.LINE_LIMIT)
    async with server:
        with entry.scratch() as root:
            system = root / "system.txt"
            system.write_text(CLAUDE_SYSTEM, encoding="utf-8")
            env = {k: v for k, v in agent_env().items() if k in ("PATH", "LANG", "SHELL", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")}
            env.update(entry.claude_timeouts(), HOME=str(root), CLAUDE_CONFIG_DIR=str(root / "home"), ANTHROPIC_API_KEY="probe",
                       ANTHROPIC_BASE_URL=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
                       CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1")
            proc = await asyncio.create_subprocess_exec(
                *entry.claude_args(binary, model, str(system)), "--input-format", "stream-json", cwd=root / "run",
                env=env, start_new_session=True, stdin=-1, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
            try:
                for message in (dict(type="control_request", request_id="probe", request=dict(
                                    subtype="initialize", appendSystemPrompt=marker)),
                                dict(type="user", message=dict(role="user", content="hi"))):
                    proc.stdin.write((json.dumps(message) + "\n").encode())
                await proc.stdin.drain()
                deadline = time.monotonic() + 45
                while not seen and proc.returncode is None and time.monotonic() < deadline:
                    await asyncio.sleep(.05)
            finally:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
    if not seen:
        raise entry.EntryError("failed")
    text = json.dumps((seen[0] or {}).get("system"))
    return marker in text and SYSTEM in text


class Claude(Process):
    PREPARED = ()

    async def prepare(self, pool, servers):
        """Started, with nothing said. It makes no model request before its first user message."""
        binary = config.get(entry.ADAPTERS["claude_code"])
        sig = entry.signature(binary)
        if sig not in pool.appends:
            pool.appends[sig] = await appends(binary, self.model)
        wire.require(pool.appends[sig])
        self.servers = list(servers)
        env = self.place(dict(adapter="claude_code"), pool.worker.url)
        await self.spawn(self.command(CLAUDE_SYSTEM), env)

    async def start(self, relay):
        pool = ide_warm.pool(relay.worker)
        key = ide_warm.key_of("claude_code", self.model, self.effort, self.servers)
        rules = wire.claude_prompt(self.init["request"]) + context(relay.info)
        spare = await pool.take(relay.task, key)
        if not relay.task.get(model_gateway.FEATURE) and not relay.task.get(trial_isolation.FEATURE):
            pool.used(key, self.model)
        if spare:
            self.adopt(spare)
            relay.trace.mark("spare")
            return dict(appendSystemPrompt=rules) if rules else {}
        env = self.place(relay.task, relay.worker.url)
        await self.spawn(self.command(CLAUDE_SYSTEM + rules), env)
        relay.trace.mark("started")
        return {}

    def begin(self, info):
        self.saved = info["checkpoint"].get("servers", {})
        self.servers = self.init["request"].get("sdkMcpServers", [])
        self.sdk_tools = set()
        self.waiting = set(self.servers)
        self.held = None
        self.locked = False
        self.restoring = False
        self.interrupted = False

    def command(self, prompt):
        system = self.root / "system.txt"
        system.write_text(prompt, encoding="utf-8")
        args = entry.claude_args(config.get(entry.ADAPTERS["claude_code"]), self.model, str(system))
        args.extend(["--input-format", "stream-json"])
        if self.servers:
            args.extend(["--allowedTools", *("mcp__" + wire.name(n) for n in self.servers)])
        if self.effort:
            wire.require(self.effort in wire.EFFORTS)
            args.extend(["--effort", self.effort])
        return args

    async def initialize(self, relay, init, restoring=False):
        self.init, kind, _ = wire.validate("claude_code", json.dumps(init, ensure_ascii=False))
        wire.require(kind == "initialize")
        self.begin(relay.info)
        extra = await self.start(relay)
        self.restoring = restoring
        await self.write(dict(self.init, request=dict(subtype="initialize", sdkMcpServers=self.servers, **extra)))

    async def accept(self, relay, obj, kind):
        if kind == "initialize":
            wire.require(not self.proc)
            await self.initialize(relay, obj)
            return
        if kind == "turn":
            wire.require(not self.busy)
            obj = {"type": "user", "message": literal_message(obj["message"])}
            self.busy = True
            self.interrupted = False
            if not self.proc:
                await self.initialize(relay, dict(type="control_request", request_id="roan",
                                                 request=dict(subtype="initialize")), True)
            if self.waiting:
                self.held = obj
                return
        elif kind == "reply":
            method, _, name = wire.reply_to(self.pending, obj)
            if method == "tools/list":
                msg = obj["response"].get("response", {}).get("mcp_response", {})
                for tool in msg.get("result", {}).get("tools", []):
                    self.sdk_tools.add("mcp__" + name + "__" + tool["name"])
                self.waiting.discard(name)
        elif kind == "interrupt":
            self.interrupted = True
        else:
            raise wire.Rejected()
        wire.require(self.proc is not None)
        await self.write(obj)
        if kind == "turn":
            relay.trace.mark("asked")
        if self.held and not self.waiting:
            await self.write(self.held)
            self.held = None
            relay.trace.mark("asked")

    async def received(self, relay, obj):
        kind = obj.get("type")
        if kind == "control_request":
            if obj["request"].get("subtype") == "can_use_tool":
                # CLI permission prompts must never create a second interactive approval.
                # Only a registered SDK tool can proceed to the IDE, which decides before execution.
                req = obj["request"]
                if (self.locked and self.busy and req.get("tool_name") in self.sdk_tools
                        and isinstance(req.get("input"), dict)):
                    answer = dict(behavior="allow", updatedInput=req["input"])
                else:
                    answer = dict(behavior="deny", message="IDE_MESSAGE_DENIED")
                await self.write(dict(type="control_response", response=dict(
                    subtype="success", request_id=obj["request_id"], response=answer)))
                return
            call = wire.pending_call(obj)
            method, mid, name = call
            wire.require(name in self.servers)
            self.pending[obj["request_id"]] = call
            if method == "tools/call":
                wire.require(self.locked and self.busy)
            elif self.restoring:
                answer = self.saved.get(name, {}).get(method)
                if method == "notifications/initialized":
                    answer = dict(subtype="success", response={})
                if answer:
                    response = dict(answer, request_id=obj["request_id"])
                    if mid is not None and response.get("subtype") == "success":
                        response["response"]["mcp_response"]["id"] = mid
                    msg = dict(type="control_response", response=response)
                    wire.validate("claude_code", json.dumps(msg))
                    await self.accept(relay, msg, "reply")
                    return
        elif kind == "control_response":
            response = obj["response"]
            if response["request_id"] == self.init["request_id"]:
                relay.trace.mark("initialized")
                if self.restoring:
                    return
                info = response.get("response") or {}
                response["response"] = {k: v for k, v in info.items() if k in (
                    "commands", "agents", "output_style", "available_output_styles", "models", "claude_code_version",
                    "current_permission_mode", "capabilities")}
        elif kind == "system":
            if obj.get("subtype") != "init":
                return
            wire.require(isinstance(obj.get("tools"), list) and isinstance(obj.get("mcp_servers"), list))
            wire.require({m["name"] for m in obj["mcp_servers"]} == set(self.servers))
            for server in obj["mcp_servers"]:
                wire.require(server["name"] in self.servers and server.get("source") == "sdk")
            for tool in obj["tools"]:
                wire.require(any(tool.startswith("mcp__" + n + "__") for n in self.servers))
            self.locked = True
            relay.trace.mark("accepted")
            obj = {k: v for k, v in obj.items() if k in (
                "type", "subtype", "model", "tools", "mcp_servers", "session_id", "uuid", "claude_code_version")}
        elif kind in ("assistant", "stream_event", "result", "user"):
            wire.require(self.locked)
            if kind == "assistant":
                for block in obj["message"].get("content") or []:
                    if "tool" in block["type"]:
                        wire.require(block["type"] == "tool_use" and any(
                            block.get("name", "").startswith("mcp__" + n + "__") for n in self.servers))
            if kind == "assistant" and obj.get("error"):
                fault = entry.cli_error(obj)
                if fault.code in ("quota", "auth"):
                    raise fault
            if kind == "result":
                if obj.get("is_error") and not self.interrupted:
                    raise entry.cli_error(obj)
                self.busy = False
                await relay.output(obj)
                return True
        else:
            return
        await relay.output(obj)


async def exchange(relay, driver):
    """At most one outstanding read per side. Never replay a POST with a new sequence."""
    tasks = {}
    info = relay.info
    await relay.control("ready")
    if not driver.proc and info["cursor"] and info["checkpoint"].get("init"):
        await driver.initialize(relay, info["checkpoint"]["init"], True)
    tasks["renew"] = asyncio.create_task(relay.renew())
    try:
        while True:
            if "input" not in tasks:
                tasks["input"] = asyncio.create_task(relay.request())
            if driver.proc and getattr(driver, "thread", True) and "output" not in tasks:
                tasks["output"] = asyncio.create_task(driver.read())
            done, _ = await asyncio.wait(tasks.values(), return_when=asyncio.FIRST_COMPLETED, timeout=310)
            if not done:
                raise entry.EntryError("silent")
            if tasks["renew"] in done:
                tasks["renew"].result()
            if tasks["input"] in done:
                response = tasks.pop("input").result()
                for frame in response["frames"]:
                    wire.require(frame["dir"] == "in" and frame["seq"] == relay.cursor + 1)
                    ignored = []
                    obj, kind, _ = wire.validate(relay.task["adapter"], frame["data"], ignored)
                    relay.cursor = frame["seq"]
                    if kind in ("initialize", "turn"):
                        relay.trace.mark("hello" if kind == "initialize" else "message")
                    if kind in ("compat", "select"):
                        continue  # the scheduler already acknowledged this SDK request
                    wire.require(kind != "mcp_reply")  # ingress binds these to a pending control_response
                    if ignored:
                        await relay.send("err", wire.IGNORED_PREFIX + ", ".join(ignored))
                    if relay.cursor <= info["retry_until"] and kind == "reply":
                        continue
                    await driver.accept(relay, obj, kind)
                if not response["frames"] and not driver.busy and not driver.pending:
                    return
            if tasks.get("output") in done:
                if await driver.received(relay, tasks.pop("output").result()):
                    return
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


async def expire(worker, key, driver):
    deadline = time.monotonic() + IDLE_SECONDS
    url = worker.url + "/w/live/" + key + "/idle"
    while (remaining := deadline - time.monotonic()) > 0 and driver.proc.returncode is None:
        try:
            params = dict(worker_id=driver.wid, cursor=driver.cursor)
            response = await asyncio.wait_for(worker.http.get(url, params=params, timeout=25), remaining)
            if response.status_code in (401, 403, 404) or response.is_success and not response.json()["keep"]:
                break
            response.raise_for_status()
        except (httpx.HTTPError, ValueError, KeyError, asyncio.TimeoutError):
            await asyncio.sleep(min(1, max(0, deadline - time.monotonic())))
    if worker.ide_idle.get(key) is driver:
        del worker.ide_idle[key]
        await driver.close()


async def shutdown(worker):
    await ide_warm.shutdown(worker)
    for key, driver in list(getattr(worker, "ide_idle", {}).items()):
        worker.ide_idle.pop(key)
        driver.park.cancel()
        await asyncio.gather(driver.park, return_exceptions=True)
        await driver.close()


async def run(worker, task, owner):
    relay = Relay(worker, task, owner)
    key = relay.info["id"]
    if not hasattr(worker, "ide_idle"):
        worker.ide_idle = {}
    driver = worker.ide_idle.pop(key, None)
    if driver:
        driver.park.cancel()
        await asyncio.gather(driver.park, return_exceptions=True)
        if (task.get(trial_isolation.FEATURE) or driver.proc.returncode is not None or driver.model != task.get("requested_model")
                or driver.cursor != relay.cursor or driver.effort != (task.get("requested_effort") or relay.info.get("effort"))
                or task.get(model_gateway.FEATURE) or relay.info["retry_until"]):
            await driver.close()
            driver = None
    if task["adapter"] == "codex":
        from worker.ide_codex import Codex
        driver = driver or Codex(task)
    else:
        wire.require(task["adapter"] == "claude_code")
        driver = driver or Claude(task)
    try:
        try:
            relay.socket = await ide_socket.connect(relay)
            relay.trace.mark("connected")
            while True:
                await exchange(relay, driver)
                try:
                    await relay.control("idle", meter=driver.meter())
                    break
                except InputPending:
                    relay.seq -= 1  # the idle frame wasn't accepted
            if driver.proc and not task.get(model_gateway.FEATURE) and not task.get(trial_isolation.FEATURE):
                driver.cursor, driver.wid = relay.cursor, owner["worker_id"]
                worker.ide_idle[key] = driver
                driver.park = asyncio.create_task(expire(worker, key, driver))
                driver = None
        except LostLease:
            return
        except Exception as exc:
            fault = exc.code if isinstance(exc, entry.EntryError) else "unsafe" if isinstance(exc, wire.Rejected) else "failed"
            LOG.warning("IDE lease %s: %s (%s)", task["id"], fault, type(exc).__name__)
            if fault in ("quota", "auth") and not task.get(model_gateway.FEATURE):
                ide_warm.pool(worker).forget(task["adapter"])
            elif fault == "unsafe":
                ide_warm.pool(worker).verified.clear()    # check this CLI again before the next conversation
            with contextlib.suppress(LostLease):
                await relay.control("moved" if fault in ("quota", "auth") else "ended", fault=fault)
    finally:
        if relay.socket:
            await relay.socket.close()
        if driver:
            await driver.close()
