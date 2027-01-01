"""Outbound-only, ephemeral terminals. One connection independent of leasing."""
import asyncio
import base64
import contextlib
import json
import os
import struct
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from common import web_terminal as wire
from worker import terminal_login


def enabled():
    return sys.platform in ("linux", "darwin") and os.environ.get("AGENT_RUNTIME_WEB_TERMINAL") != "0"


def shell_env():
    import pwd
    # Don't pass the worker token, API keys, service settings or dispatch environment.
    env = {k: v for k, v in os.environ.items() if k in (
        "HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_CTYPE", "LC_ALL", "TMPDIR", "SHELL",
        "XDG_RUNTIME_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME")}
    user = pwd.getpwuid(os.getuid())
    env.setdefault("HOME", user.pw_dir)
    env.setdefault("SHELL", user.pw_shell or "/bin/sh")
    env.update(USER=user.pw_name, LOGNAME=user.pw_name, TERM="xterm-256color", HISTFILE=os.devnull)
    if "UTF" not in (env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG", "")).upper():
        env.pop("LC_ALL", None)
        env["LC_CTYPE"] = "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"
    return env


def resize(fd, cols, rows):
    import fcntl
    import termios
    size = struct.pack("HHHH", min(500, max(2, int(rows))), min(1000, max(2, int(cols))), 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, size)


def spawn(mode):
    import pty
    import subprocess
    env = shell_env()
    master, slave = pty.openpty()
    read, control = os.pipe()
    try:
        resize(slave, 100, 30)
        os.set_blocking(master, False)
        child = subprocess.Popen(
            [sys.executable, "-I", str(Path(__file__).with_name("terminal_child.py")), str(read), mode],
            pass_fds=(read,), stdin=slave, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=env["HOME"], env=env, start_new_session=True)
        return master, control, child
    except BaseException:
        os.close(control)
        os.close(master)
        raise
    finally:
        os.close(read)
        os.close(slave)


async def available(fd, writing=False):
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    (loop.add_writer if writing else loop.add_reader)(fd, ready.set)
    try:
        await ready.wait()
    finally:
        (loop.remove_writer if writing else loop.remove_reader)(fd)


async def post(socket, **frame):
    await asyncio.wait_for(socket.send(json.dumps(frame)), 5)


class Terminal:
    def __init__(self, sid, key, mode):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), base64.b64decode(key, validate=True))
        private = ec.generate_private_key(ec.SECP256R1())
        shared = private.exchange(ec.ECDH(), peer)
        self.box = AESGCM(HKDF(algorithm=hashes.SHA256(), length=32, salt=sid.encode(),
                               info=b"web_terminal_v1").derive(shared))
        self.public = base64.b64encode(private.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)).decode()
        self.sid, self.peer, self.mode = sid, key, mode
        self.socket = None
        self.detached = self.last_input = time.monotonic()
        self.received = self.sent = 0
        self.pending = {}
        self.wake = asyncio.Event()
        self.fd, self.control, self.child = spawn(mode)
        self.task = asyncio.create_task(self.run())

    def detach(self):
        self.socket = None
        self.detached = self.detached or time.monotonic()

    async def attach(self, socket):
        self.detach()
        await post(socket, op="ready", id=self.sid, key=self.public)
        for frame in list(self.pending.values()):
            await post(socket, **frame)
        self.detached = 0
        self.socket = socket
        self.wake.set()

    async def receive(self, f):
        n = f["n"]
        if f["op"] == "ack":
            self.pending = {k: v for k, v in self.pending.items() if k > n}
            self.wake.set()
            return
        if n <= self.received:
            return
        raw = self.box.decrypt(struct.pack(">IQ", 0, n), base64.b64decode(f["data"], validate=True), None)
        self.received = n
        if raw[:1] == b"R":
            resize(self.fd, *struct.unpack(">HH", raw[1:]))
        elif raw[:1] == b"I" and raw[1:]:
            self.last_input = time.monotonic()
            data = raw[1:]
            while data:
                try:
                    data = data[os.write(self.fd, data):]
                except BlockingIOError:
                    await available(self.fd, True)

    async def output(self):
        while True:
            await available(self.fd)
            while not self.socket or len(self.pending) >= 32:
                self.wake.clear()
                await self.wake.wait()
            try:
                data = os.read(self.fd, 16384)
            except BlockingIOError:
                continue
            if not data:
                return
            self.sent += 1
            sealed = self.box.encrypt(struct.pack(">IQ", 1, self.sent), data, None)
            frame = dict(id=self.sid, op="data", n=self.sent, data=base64.b64encode(sealed).decode())
            self.pending[self.sent] = frame
            socket = self.socket
            try:
                await post(socket, **frame)
            except Exception:
                if self.socket is socket:
                    self.detach()

    async def run(self):
        output = asyncio.create_task(self.output())
        try:
            while not output.done():
                now = time.monotonic()
                if (now - self.last_input >= wire.IDLE or self.detached and now - self.detached >= wire.GRACE
                        or self.child.poll() is not None):
                    break
                await asyncio.wait([output], timeout=.5)
        finally:
            output.cancel()
            os.close(self.control)
            await asyncio.gather(output, return_exceptions=True)
            os.close(self.fd)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.child.wait, 4)


class Station:
    def __init__(self):
        self.windows = {}
        self.recheck = asyncio.Event()
        self.changed = set()
        self.socket = None

    async def handle(self, socket, frame):
        op = frame["op"]
        if op == "sync":
            for sid, term in self.windows.items():
                if sid not in frame["ids"]:
                    term.task.cancel()
            return
        sid = frame["id"]
        term = self.windows.get(sid)
        try:
            if op == "open" and not term and len(self.windows) < wire.LIMIT and enabled():
                mode = frame.get("mode", "shell")
                if mode not in wire.MODES:
                    raise ValueError
                term = self.windows[sid] = Terminal(sid, frame["key"], mode)
                term.task.add_done_callback(lambda task: asyncio.create_task(self.finished(sid)))
            if op in ("open", "resume"):
                if not term or term.peer != frame["key"]:
                    return await post(socket, op="ended", id=sid)
                await term.attach(socket)
            elif term and op == "detach":
                term.detach()
            elif term and op == "close":
                term.task.cancel()
            elif term and term.socket is socket and op in ("data", "ack"):
                await asyncio.wait_for(term.receive(frame), 5)
        except Exception:
            if term:
                term.task.cancel()
            else:
                await post(socket, op="ended", id=sid)

    async def finished(self, sid):
        mode = self.windows.pop(sid).mode
        if mode != "shell":
            self.changed.add(mode)
            self.recheck.set()
        if self.socket:
            with contextlib.suppress(Exception):
                await post(self.socket, op="ended", id=sid)

    async def accounts(self, worker):
        # The official status commands don't run inference. Refresh immediately
        # after a login and periodically for changes outside this window.
        while True:
            self.recheck.clear()
            names = wire.MODES[1:]
            values = await asyncio.gather(*(asyncio.to_thread(terminal_login.signed_in, name, shell_env())
                                            for name in names))
            if self.socket and not self.recheck.is_set():
                report = dict(zip(names, values))
                with contextlib.suppress(Exception):
                    await post(self.socket, op="accounts", **report)
                signed = {name for name in self.changed if report.get(name)}
                self.changed.clear()
                if signed:
                    with contextlib.suppress(Exception):
                        await worker.terminal_installed(signed)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.recheck.wait(), 300)

    async def run(self, worker):
        from websockets.asyncio.client import connect

        class Direct(connect):
            def process_redirect(self, exc):
                return exc  # never forward a worker bearer across sites

        base, wid = worker.url, worker.worker_id
        if urlsplit(base).scheme != "https" and urlsplit(base).hostname not in ("127.0.0.1", "localhost", "::1"):
            return
        delay = 1
        checks = asyncio.create_task(self.accounts(worker))
        try:
            while enabled() and (base, wid) == (worker.url, worker.worker_id):
                try:
                    async with Direct("ws" + base[4:] + wire.WORKER, compression=None, max_size=wire.MAX_FRAME,
                                      additional_headers={"Authorization": worker.headers["Authorization"]},
                                      open_timeout=5, close_timeout=1, ping_interval=10, ping_timeout=10) as socket:
                        self.socket = socket
                        await post(socket, worker_id=wid)
                        self.recheck.set()
                        async for raw in socket:
                            if (base, wid) != (worker.url, worker.worker_id) or not enabled():
                                return
                            await self.handle(socket, json.loads(raw))
                            delay = 1
                except Exception:
                    pass  # only ciphertext on the wire, no error or payload logging
                finally:
                    self.socket = None
                    for term in self.windows.values():
                        term.detach()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15)
        finally:
            tasks = [checks, *(term.task for term in self.windows.values())]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
