"""Shared base for CLI agents that print one JSON object per stdout line.

Interface every adapter keeps: submit / status / result / cancel.
Native session ids are captured into `native_ids` and never put into events:
known id keys are dropped from each line, and the worker also scrubs any
remaining occurrence of a known id before events leave the machine.
"""
import asyncio
import json
import os
import re
import signal
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Awaitable, Callable, Optional

from adapters.evidence import Evidence
from adapters import model_gateway
from common import dispatch_tools, shield

Emit = Callable[[str, object], Awaitable[None]]

ID_KEYS = ("session_id", "thread_id", "conversation_id")
REDACTED = "[session]"
CREDENTIAL = "[credential]"   # where one of the worker's own credentials stood
PUSH_CREDENTIAL_VARS = ("GH_TOKEN", "GITHUB_TOKEN")   # same names as worker.git_safe
MAX_LINE = 16 * 1024 * 1024   # a longer line is skipped, what follows it is still read
READ_BYTES = 256 * 1024
DRAIN_QUIET_S = 5             # the run is over and nothing more came for this long: whoever still holds the pipe
DRAIN_S = 120                 # (a child in a session of its own) is not waited for; never longer than this
HOOK_S = 30                   # looking for the turn's leftover processes
GONE_S = 30                   # a killed process stuck in the kernel (a dead disk) is not waited for either


def scrub(value, ids):
    """Replace every occurrence of a known native id inside a JSON-able value."""
    ids = [i for i in ids if i]
    if not ids and dispatch_tools.PREFIX not in str(value):
        return value
    text = json.dumps(value, ensure_ascii=False)
    if dispatch_tools.PREFIX in text:
        text = dispatch_tools.TOKEN.sub(CREDENTIAL, text)
    elif not any(i in text for i in ids):
        return value
    own = own_secrets()
    for i in ids:
        text = text.replace(i, CREDENTIAL if i in own else REDACTED)
    return json.loads(text)


_scan_secrets = ContextVar("scan_secrets", default=None)


@contextmanager
def secret_scope():
    """Freeze the current process credentials only for this scan, never across config reloads."""
    if _scan_secrets.get() is not None:
        yield
        return
    values = frozenset(own_secrets())
    encoded = tuple(s.encode() for s in values)
    token = _scan_secrets.set((values, encoded, max([128, *map(len, encoded)])))
    try:
        yield
    finally:
        _scan_secrets.reset(token)


def scan_patterns():
    current = _scan_secrets.get()
    if current is not None:
        return current[1], current[2]
    values = tuple(s.encode() for s in own_secrets())
    return values, max([128, *map(len, values)])


def own_secrets() -> set | frozenset:
    """The worker's own credentials as this process holds them: masked in everything it sends."""
    if (current := _scan_secrets.get()) is not None:
        return current[0]
    return {v for k, v in os.environ.items()
            if k.startswith("AGENT_RUNTIME_") and re.search(r"TOKEN|KEY|SECRET|PASSWORD", k) and len(v) >= 8}


def agent_env(extra: Optional[dict] = None) -> dict:
    """The environment an agent (or a probe) runs with: the worker's, without the runtime's own settings.
    AGENT_RUNTIME_* is how the worker reaches the server (its token among them); a task has no use for any
    of it, and a task's shell could print it. The worker's push credentials (GH_TOKEN, GITHUB_TOKEN) are only
    ever handed to the worker's own push step, never to an executor."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_RUNTIME_")
           and k != "sampleproject_STATION"} | (extra or {})
    if os.environ.get("AGENT_RUNTIME_CLOUD_ID"):
        # Only model_gateway.environment may install a grant. Neither a probe nor a subscription
        # inherits an endpoint or a bearer, including those for the other executor.
        for key in ("sampleproject_MODEL_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
                    "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY"):
            env.pop(key, None)
    env.pop(dispatch_tools.TOKEN_ENV, None)
    for key in PUSH_CREDENTIAL_VARS:
        env.pop(key, None)
    return env


class CliAdapter:
    name = "base"
    env_defaults: dict = {}    # what this CLI is started with, unless the machine itself sets it

    def __init__(self, emit: Emit):
        self.evidence = Evidence()
        self.draft = None
        self.emit = emit
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.session_id: Optional[str] = None  # latest native session id
        self.native_ids: set = set()           # every native id seen (for scrubbing)
        self.cancelled = False
        self.started_monotonic = None
        self.output_seen = False
        self.new_tool = False
        self._group = None
        self._closing = asyncio.Lock()
        self.before_group_exit = self.on_group_exit = None
        self._pumps: list = []
        self._moved = 0             # chunks read and lines passed on: whether the pumps still get anywhere
        self.diagnostic = ""
        self.workdir: Optional[str] = None
        self.low_priority = False   # the worker sets it for an order on a repository (common/priority.py)

    # -- hooks
    def command(self, workdir: str, resume: Optional[str]) -> list[str]:
        raise NotImplementedError

    def on_json(self, obj: dict) -> None:
        """Inspect a parsed stdout line (capture session id / final text)."""

    def final_result(self) -> dict:
        raise NotImplementedError

    # -- interface
    async def submit(self, prompt: str, workdir: str, resume: Optional[str] = None) -> None:
        self.evidence = Evidence(resume)
        self.workdir = workdir
        if resume:
            self.native_ids.add(resume)
        env = agent_env(getattr(self, "extra_env", None))
        if getattr(self, "gateway_url", None):
            env = model_gateway.environment(env, self.extra_env)
        env = {**self.env_defaults, **env}
        if getattr(self, "dispatch_url", None):
            env[dispatch_tools.TOKEN_ENV] = self.dispatch_token
        command = await asyncio.to_thread(self.command, workdir, resume)   # writes files, may ask the CLI its version
        options = dict(stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                       stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=1024 * 1024)
        if scope := getattr(self, "trial_scope", None):
            from worker.trial_sandbox import Launch
            files = [getattr(self, field, None) for field in ("settings_file", "catalog_file")]
            launch = Launch(*scope, workdir)
            if getattr(self, "dispatch_url", None):
                launch.broker.dispatch = self.dispatch_token
            self.proc = await launch.spawn(command, workdir, files=files, **options)
        else:
            self.proc = await asyncio.create_subprocess_exec(*command, cwd=workdir, env=env, **options)
        self.started_monotonic = time.monotonic()
        shield.order(self.proc.pid, low=self.low_priority)
        self._group = self.proc.pid  # owned only after our start_new_session spawn
        self._pumps = [asyncio.create_task(self._pump_stdout()), asyncio.create_task(self._pump_stderr())]
        try:
            await self._input(prompt)
        except BaseException:
            await self.cancel()
            raise

    async def _input(self, prompt):
        self.proc.stdin.write(prompt.encode())
        await self.proc.stdin.drain()
        self.proc.stdin.close()

    def partial(self, obj):
        """Consume wire-only frames before evidence, diagnostics, metering or durable output."""
        return False

    def note_tool(self, obj):
        self.had_activity = True
        if not obj.get("isReplay") and not obj.get("is_replay"):
            self.new_tool = True

    def _set_session(self, sid: Optional[str]) -> None:
        if sid:
            self.session_id = sid
            self.native_ids.add(sid)

    async def _lines(self, stream):
        """The output's lines as they are. One longer than MAX_LINE is left out with a note: a reader that gives up
        leaves the executor waiting forever on a full pipe, and loses the answer that comes after it."""
        parts, size, skipped = [], 0, 0
        while chunk := await stream.read(READ_BYTES):
            self.output_seen = True      # even an incomplete line is proof the process responded
            self._moved += 1
            *whole, rest = chunk.split(b"\n")
            for piece in whole:
                if skipped or size + len(piece) > MAX_LINE:
                    yield self._too_long(skipped + size + len(piece))
                else:
                    yield self._mask_dispatch(b"".join((*parts, piece, b"\n")))
                parts, size, skipped = [], 0, 0
                self._moved += 1
            if skipped or size + len(rest) > MAX_LINE:
                parts, size, skipped = [], 0, skipped + size + len(rest)
            elif rest:
                parts.append(rest)
                size += len(rest)
        if skipped:
            yield self._too_long(skipped)
        elif parts:
            yield self._mask_dispatch(b"".join(parts))

    def _mask_dispatch(self, raw):
        # Before parsing, evidence collection, streaming, or diagnostics.
        token = getattr(self, "dispatch_token", None)
        return raw.replace(token.encode(), CREDENTIAL.encode()) if token else raw

    @staticmethod
    def _too_long(size):
        return f"[一行输出有 {size / (1 << 20):.0f} MiB，超过上限，已略过]\n".encode()

    async def _pump_stdout(self):
        async for raw in self._lines(self.proc.stdout):
            line = raw.decode(errors="replace").rstrip("\n")
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (ValueError, RecursionError):
                # An abrupt EOF halfway through a delta must not leak its prefix as a diagnostic.
                if any(tag in line for tag in ('"stream_event"', '"item/agentMessage/delta"', '"item.delta"',
                                               '"agent_message_delta"', '"agent_message_content_delta"',
                                               '"response.output_text.delta"')):
                    continue
                self.diagnostic = (self.diagnostic + "\n" + line[-4000:])[-4000:]
                await self.emit("stdout", {"text": line})
                continue
            await self._event(obj)

    async def _event(self, obj):
        if isinstance(obj, dict):
            if self.partial(obj):
                # Give an idle publisher a chance to deliver even a very short answer.
                if self.draft and self.draft.text:
                    await asyncio.sleep(0)
                return
            try:
                self.on_json(obj)
            except Exception as e:      # an event of a shape we do not know: the ones after it still count
                self.diagnostic = (self.diagnostic + f"\nunreadable event: {type(e).__name__}")[-4000:]
            obj = {k: v for k, v in obj.items() if k not in ID_KEYS}
        await self.emit("stdout", obj)

    async def _pump_stderr(self):
        async for raw in self._lines(self.proc.stderr):
            line = raw.decode(errors="replace").rstrip("\n")
            self.diagnostic = (self.diagnostic + "\n" + line[-4000:])[-4000:]
            await self.emit("stderr", {"text": line})

    async def _drained(self):
        """What the pipes still hold. A descendant that left the process group can keep them open for days: once
        nothing comes any more, the pumps end and the pipes are closed."""
        loop = asyncio.get_running_loop()
        until, quiet = loop.time() + DRAIN_S, 0
        pending = {p for p in self._pumps if not p.done()}
        while pending and quiet < 2 and loop.time() < until:
            before = self._moved
            _, pending = await asyncio.wait(pending, timeout=DRAIN_QUIET_S / 2)
            quiet = quiet + 1 if self._moved == before else 0
        for pump in pending:
            pump.cancel()
        await asyncio.gather(*self._pumps, return_exceptions=True)
        self.release()

    def release(self):
        """Give back the pipes of a run that is over (asyncio only does so once every holder has closed them)."""
        transport = getattr(self.proc, "_transport", None)
        if transport is not None and self._group is None:
            transport.close()

    def status(self) -> str:
        if not self.proc:
            return "pending"
        return "running" if self.proc.returncode is None else "exited"

    async def result(self) -> dict:
        """Wait for the process; return {ok, final_text, exit_code, native_session_id, ...}."""
        # asyncio's wait started before exit can also wait for EOF. A child which
        # inherited stdout must not prevent us from reaching process cleanup.
        wait = asyncio.create_task(self.proc.wait())
        killed = None
        try:
            while self.proc.returncode is None and not wait.done():
                await asyncio.wait([wait], timeout=0.25)
                if self._group is None and self.proc.returncode is None:   # cancelled, SIGKILL sent
                    killed = killed or time.monotonic()
                    if time.monotonic() - killed > GONE_S:
                        break
            await self.close_group()
            await self._drained()
        finally:
            wait.cancel()
            await self.close_group()
        if release := getattr(self.proc, "trial_release", None):
            await release
        res = await asyncio.to_thread(self.final_result)     # codex reads its rollout and last-message files
        res["ok"] = bool(res.get("ok")) and self.proc.returncode == 0 and not self.cancelled
        res["exit_code"] = self.proc.returncode
        res["native_session_id"] = self.session_id
        return res

    def _signal_group(self, sig):
        group = self._group
        if not group or group <= 1 or group == os.getpgrp() or group != self.proc.pid:
            return False
        try:
            if self.proc.returncode is not None:
                try:
                    os.getpgid(group)
                except ProcessLookupError:
                    pass  # the leader exited, its old group may still have children
                else:
                    return False  # PID already reused
            os.killpg(group, sig)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    async def close_group(self):
        """Release just this launch, even when its leader exited before cancellation."""
        async with self._closing:
            group = self._group
            if group is None:
                return
            await self._hook(HOOK_S / 6, self.before_group_exit)
            if self._signal_group(signal.SIGTERM):
                loop = asyncio.get_running_loop()
                deadline = loop.time() + (10 if self.proc.returncode is None else 0.5)
                while self._signal_group(0):
                    if self.proc.returncode is not None:
                        deadline = min(deadline, loop.time() + 0.5)
                    if loop.time() >= deadline:
                        self._signal_group(signal.SIGKILL)
                        break
                    await asyncio.sleep(0.05)
            self._group = None
            await self._hook(HOOK_S, self.on_group_exit, group)

    async def _hook(self, seconds, hook, *args):
        """The worker's look at the processes, before and after. When it hangs, the turn still ends."""
        if hook:
            try:
                await asyncio.wait_for(hook(*args), seconds)
            except Exception as e:      # asyncio.TimeoutError too
                self.diagnostic = (self.diagnostic + f"\nprocess check: {type(e).__name__}")[-4000:]

    async def cancel(self) -> None:
        self.cancelled = True
        await self.close_group()
