"""Spare CLI processes for new IDE conversations, started before anybody asks.

A spare has seen no user text and has made no model request. It serves one conversation and is never handed back.
Only what this worker's own IDE conversations used in the last RECENT_S is prepared, so an executor or account nobody
uses starts nothing. Conversations through the site's model gateway carry a token of their own and start cold."""
import asyncio
import contextlib
import fcntl
import functools
import hashlib
import json
import logging
import os
import signal
import time
from pathlib import Path

from adapters import model_gateway
from common import config, machine, trial_isolation
from worker import openai_entry as entry, probe

LIFE_S = 1800        # a spare nobody took is replaced after this
RECENT_S = 7200      # no new conversation of this kind for so long: no spare any more
PROOF_S = 6 * 3600   # how long a checked model catalog and tool list count; renewed at half of it
RETRY_S = 300
TICK_S = 20
LOG = logging.getLogger(__name__)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def content(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


@functools.lru_cache(maxsize=8)
def account(sig):
    """Where the login is in the system keychain, this file still says whose it is."""
    try:
        found = json.loads(Path(sig[0]).read_text(encoding="utf-8")).get("oauthAccount")
        return digest(found) if found else None
    except (OSError, ValueError, AttributeError):
        return None


def setup(adapter, env, gateway=False):
    """The installed CLI, its configuration and environment. A change of any of them makes a new value."""
    binary = entry.signature(config.get(entry.ADAPTERS[adapter]))
    if gateway:    # a fresh home and token for every lease; neither changes what the CLI offers the model
        return binary, "gateway", digest({k: v for k, v in env.items() if k not in ("CODEX_HOME", "sampleproject_MODEL_TOKEN")})
    home = Path(env.get("HOME") or Path.home())
    if adapter == "codex":
        home = Path(env.get("CODEX_HOME") or home / ".codex")
        files = [home / "config.toml", home / "managed_config.toml",
                 *(Path("/etc/codex") / n for n in ("config.toml", "managed_config.toml", "requirements.toml"))]
    else:
        files = [Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude") / "settings.json"]
    return binary, digest([content(f) for f in files]), digest(env)


def login(adapter, env):
    home = Path(env.get("HOME") or Path.home())
    if adapter == "codex":
        return content(Path(env.get("CODEX_HOME") or home / ".codex") / "auth.json")
    base = env.get("CLAUDE_CONFIG_DIR")
    state = entry.signature(str(Path(base or home) / ".claude.json"))
    return content(Path(base or home / ".claude") / ".credentials.json"), state and account(state)


def key_of(adapter, model, effort, servers=()):
    # A GPT process takes model and effort with the conversation; Claude takes them on its command line.
    return (adapter, None, None, ()) if adapter == "codex" else (adapter, model, effort, tuple(servers))


class Pool:
    def __init__(self, worker):
        self.worker = worker
        self.spares = {}     # key -> driver without a conversation
        self.wants = {}      # key -> {"model", "at" (wall clock)}
        self.retry = {}      # key -> monotonic
        self.catalogs = {}   # setup -> (monotonic, catalog)
        self.verified = {}   # (setup, catalog digest, model) -> monotonic
        self.appends = {}    # Claude binary -> takes the IDE's rules with the initialize message
        self.memory = None
        self.closed = False
        self.wake = asyncio.Event()
        self.keeper = None

    # ---- what is worth preparing

    def file(self):
        directory = getattr(self.worker, "state_dir", None)
        name = hashlib.sha256(str(getattr(self.worker, "name", "")).encode()).hexdigest()[:12]
        return Path(directory) / f"ide-warm-{name}.json" if directory else None

    def load(self):
        """After a restart: executor, model, effort, IDE tool server names and a time. Nothing of a conversation."""
        try:
            for row in json.loads(self.file().read_text(encoding="utf-8")):
                key = key_of(row["adapter"], row["model"], row["effort"], row["servers"])
                if key[0] in entry.ADAPTERS and row["at"] <= time.time():
                    self.wants[key] = dict(model=row["model"], at=row["at"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    def save(self):
        path = self.file()
        if not path:
            return
        rows = [dict(adapter=k[0], model=w["model"], effort=k[2], servers=list(k[3]), at=w["at"])
                for k, w in self.wants.items()]
        temp = path.with_suffix(".tmp")
        with contextlib.suppress(OSError):
            temp.write_text(json.dumps(rows), encoding="utf-8")
            os.replace(temp, path)

    def used(self, key, model):
        self.wants[key] = dict(model=model, at=time.time())
        self.retry.pop(key, None)
        self.save()

    def forget(self, adapter):
        """The account is out of quota or signed out: nothing is started for it until it is used again."""
        for key in [k for k in self.wants if k[0] == adapter]:
            del self.wants[key]
        self.save()
        self.kick()

    def wanted(self):
        now, adapters = time.time(), getattr(self.worker, "adapters", None)
        for key in [k for k, w in self.wants.items() if now - w["at"] > RECENT_S]:
            del self.wants[key]
        seen, ranked = {}, []
        cloud = machine.is_cloud_host(getattr(self.worker, "host", None))
        for key, want in sorted(self.wants.items(), key=lambda item: -item[1]["at"]):
            if cloud and not probe.cloud_report_ready(self.worker, key[0]):
                continue
            if adapters is None or key[0] in adapters:
                seen[key[0]] = seen.get(key[0], 0) + 1
                ranked.append((seen[key[0]], -want["at"], key))
        return [key for _, _, key in sorted(ranked)[:self.room()]]   # each executor's latest first

    def room(self):
        return 0 if self.closed or entry.held(self.worker) else entry.room(self.worker, self.memory)

    # ---- the spares

    def kick(self):
        if self.closed:
            return
        self.wake.set()
        if not self.keeper or self.keeper.done():
            self.keeper = asyncio.create_task(self.keep())

    async def keep(self):
        while not self.closed and (self.wants or self.spares):
            self.wake.clear()
            try:
                await self.fill()
            except Exception as exc:
                LOG.warning("IDE spare: %s", type(exc).__name__)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.wake.wait(), TICK_S)

    def usable(self, spare):
        return ((not spare.proc or spare.proc.returncode is None) and time.monotonic() - spare.born < LIFE_S
                and spare.stamp == self.stamp(spare.key[0]))

    def stamp(self, adapter):
        from worker.ide_live import environment
        env = environment(dict(adapter=adapter), None, self.worker.url)
        return setup(adapter, env), login(adapter, env)

    def reserve(self, limit):
        """All workers of a host share the state directory, so they share the limit too."""
        directory = getattr(self.worker, "state_dir", None)
        if not directory:
            return contextlib.nullcontext()
        for index in range(limit):
            try:
                handle = (Path(directory) / f"ide-warm-{index}.lock").open("a")
            except OSError:
                return None
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return handle
            except OSError:
                handle.close()
        return None

    async def fill(self):
        keys = self.wanted()
        for key, spare in list(self.spares.items()):
            if (key not in keys or not self.usable(spare)) and self.spares.get(key) is spare:
                del self.spares[key]
                await discard(spare)
        for key in keys:
            if key in self.spares or time.monotonic() < self.retry.get(key, 0) or key not in self.wanted():
                continue
            slot = self.reserve(self.room())
            if slot is None:
                return
            await self.prepare(key, slot)

    async def prepare(self, key, slot):
        from worker.ide_codex import Codex
        from worker.ide_live import Claude, FEATURE
        adapter, _, effort, servers = key
        spare = (Codex if adapter == "codex" else Claude)(
            dict(adapter=adapter, requested_model=self.wants[key]["model"], requested_effort=effort, **{FEATURE: {}}))
        spare.key, spare.slot, spare.born, spare.stamp = key, slot, time.monotonic(), self.stamp(adapter)
        spare.ready = asyncio.create_task(spare.prepare(self, servers))
        self.spares[key] = spare
        try:
            await asyncio.wait([spare.ready])
        finally:
            failed = not spare.ready.done() or spare.ready.cancelled() or spare.ready.exception()
            if failed and self.spares.get(key) is spare:
                del self.spares[key]
                self.retry[key] = time.monotonic() + RETRY_S
                if spare.ready.done() and not spare.ready.cancelled():
                    LOG.warning("IDE spare %s: %s", adapter, type(spare.ready.exception()).__name__)
                await discard(spare)

    async def take(self, task, key):
        """A process for this conversation, or None: start one now."""
        if self.closed or task.get(model_gateway.FEATURE) or task.get(trial_isolation.FEATURE):
            return None
        spare = self.spares.pop(key, None)
        if not spare:
            return None
        spare.slot.__exit__(None, None, None)
        try:
            # One that is still starting is ahead of a new one, unless it hasn't got as far as its process.
            if spare.proc or key[0] == "codex":
                await asyncio.wait([spare.ready])
                if not spare.ready.cancelled() and not spare.ready.exception() and self.usable(spare):
                    return spare
        except BaseException:
            await discard(spare)
            raise
        await discard(spare)
        return None

    async def clear(self):
        while self.spares:
            await discard(self.spares.popitem()[1])

    async def close(self):
        self.closed = True
        if self.keeper:
            self.keeper.cancel()
            await asyncio.gather(self.keeper, return_exceptions=True)
        await self.clear()


async def discard(spare):
    spare.ready.cancel()
    await asyncio.gather(spare.ready, return_exceptions=True)
    spare.slot.__exit__(None, None, None)
    try:
        await asyncio.wait_for(spare.close(), 5)
    except Exception:
        if spare.proc and spare.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(spare.proc.pid, signal.SIGKILL)     # its own process group, started by us
            await spare.proc.wait()


def pool(worker):
    found = getattr(worker, "ide_warm", None)
    if found is None:
        found = worker.ide_warm = Pool(worker)
    return found


def resume(worker):
    found = pool(worker)
    found.load()
    found.kick()


async def relieve(worker, info, clear):
    """Memory is needed for orders: the spares go first."""
    if found := getattr(worker, "ide_warm", None):
        found.memory = info
        if clear:
            await found.clear()


async def shutdown(worker):
    if found := getattr(worker, "ide_warm", None):
        await found.close()
