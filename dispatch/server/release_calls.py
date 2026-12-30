"""Per-process public answer count and the private cloudctl release socket.

Only the site and cloudctl can open private/release.sock. The control replies
are two integers (active, oldest milliseconds). An open hold connection also
keeps *unstarted* HTTP connections alive across the single-writer restart.
"""
import asyncio
import os
import socket
import stat
import time
from contextlib import ExitStack
from urllib.parse import unquote

import h11
from uvicorn.protocols.http.h11_impl import H11Protocol


HOLD_S = 60
PREFIX_LIMIT = 512 << 10  # asyncio reads at most 256 KiB plus an incomplete header
MAX_FDS = 1 + PREFIX_LIMIT // 4096


class PublicCalls:
    def __init__(self):
        self.active = {}
        self.held = set()
        self.gate = None

    def start(self, scope):
        self.active[id(scope)] = time.monotonic()

    def finish(self, scope):
        self.active.pop(id(scope), None)

    def counts(self):
        oldest = next(iter(self.active.values()), None)
        return len(self.active), int((time.monotonic() - oldest) * 1000) if oldest is not None else 0

    def release(self):
        if self.gate is not None:
            asyncio.get_running_loop().remove_reader(self.gate)
            self.gate.close()
            self.gate = None
            for conn in list(self.held):
                conn.resume()

    async def command(self, control, server):
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        loop.add_reader(control, ready.set)
        try:
            await asyncio.wait_for(ready.wait(), 1)
        finally:
            loop.remove_reader(control)
        command, fds, flags, _ = socket.recv_fds(control, 16, MAX_FDS)
        try:
            if flags & socket.MSG_CTRUNC:
                return
            if command == b"resume" and len(fds) >= 2:
                await restore(fds, server)
            elif command not in (b"count", b"hold", b"claim") or fds:
                return
            count, age = self.counts()
            control.sendall(f"{count} {age}\n".encode())
            # The count and admission change run in one event-loop turn.
            if command == b"hold" or (command == b"claim" and not count):
                self.release()
                self.gate = control
                loop.add_reader(control, self.release)  # EOF if the publisher exits
        finally:
            for fd in fds:
                os.close(fd)

    async def serve(self, path, server):
        """One short local command per connection. Only a hold outlives its reply."""
        loop = asyncio.get_running_loop()
        with socket.socket(socket.AF_UNIX) as listener:
            if path.is_socket():
                path.unlink()
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen()
            listener.setblocking(False)
            try:
                while True:
                    control, _ = await loop.sock_accept(listener)
                    try:
                        control.setblocking(False)
                        await self.command(control, server)
                    except (OSError, ValueError, asyncio.TimeoutError):
                        pass
                    finally:
                        if control is not self.gate:
                            control.close()
            finally:
                self.release()
                path.unlink(missing_ok=True)


calls = PublicCalls()


def public_post(raw):
    """Peek only during a hold. Leave the original bytes in h11 until admission."""
    try:
        preview = h11.Connection(h11.SERVER)
        preview.receive_data(raw)
        request = preview.next_event()
        if not isinstance(request, h11.Request) or request.method != b"POST":
            return False
        path = unquote(request.target.partition(b"?")[0].decode("ascii"))
        if path == "/anthropic/v1/messages":
            # This alias also accepts ordinary task keys.
            headers = dict(request.headers)
            key = headers.get(b"x-api-key") or headers.get(b"authorization", b"").partition(b" ")[2]
            return key.strip().startswith(b"roan-oe-")
        return path == "/openai/v1/chat/completions"
    except (h11.ProtocolError, UnicodeError):
        return False


class ReleaseProtocol(H11Protocol):
    """Gate before ASGI dispatch, including on an existing keep-alive connection.

    No body, key quota, worker, or provider has been consumed. The next process
    can therefore accept the same connection without replaying any work.
    """
    def handle_events(self):
        if (calls.gate is not None and self.conn.their_state is h11.IDLE
                and public_post(self.conn.trailing_data[0])):
            self._unset_keepalive_if_required()
            self.flow.pause_reading()
            calls.held.add(self)
            self.timer = self.loop.call_later(HOLD_S, self.resume)
            return
        super().handle_events()

    def connection_lost(self, exc):
        if self in calls.held:
            calls.held.remove(self)
            self.timer.cancel()
        super().connection_lost(exc)

    def resume(self):
        calls.held.remove(self)
        self.timer.cancel()
        self.flow.resume_reading()
        super().handle_events()

    def shutdown(self):
        if self in calls.held:
            calls.held.remove(self)
            self.timer.cancel()
            raw = self.conn.trailing_data[0]
            # Queue only descriptors and a one-byte marker. A non-blocking
            # pipe holds the bytes already read, never a file or cloudctl.
            try:
                client = self.transport.get_extra_info("socket")
                fds = [client.fileno()]
                with ExitStack() as buffers:
                    while raw:
                        reader, writer = os.pipe()
                        buffers.callback(os.close, reader)
                        fds.append(reader)
                        try:
                            os.set_blocking(writer, False)
                            raw = raw[os.write(writer, raw):]
                        finally:
                            os.close(writer)
                    calls.gate.settimeout(.1)
                    socket.send_fds(calls.gate, [b"Q"], fds)
                    calls.gate.recv(1)  # cloudctl holds its own references now
            except OSError:
                # A lost publisher must never prevent the normal bounded stop.
                pass
            finally:
                self.transport.close()
            return
        super().shutdown()


class _ResumedProtocol(ReleaseProtocol):
    def connection_made(self, transport):
        super().connection_made(transport)
        # Feed the prefix before asyncio can read the rest of a large body.
        self.data_received(self.prefix)
        del self.prefix


async def restore(fds, server):
    """Only the healthy replacement (including rollback) gets the connection."""
    raw = bytearray()
    for fd in fds[1:]:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise ValueError
        os.set_blocking(fd, False)
        while block := os.read(fd, 65536):
            raw.extend(block)
            if len(raw) > PREFIX_LIMIT:
                raise ValueError
    if not raw:
        raise ValueError

    def protocol():
        conn = _ResumedProtocol(server.config, server.server_state, server.lifespan.state)
        conn.prefix = bytes(raw)
        return conn

    if not stat.S_ISSOCK(os.fstat(fds[0]).st_mode):
        raise ValueError
    client = socket.socket(fileno=fds.pop(0))
    try:
        client.set_inheritable(False)
        if client.family not in (socket.AF_INET, socket.AF_INET6) or client.getpeername()[0] not in ("127.0.0.1", "::1"):
            raise ValueError
        await asyncio.get_running_loop().connect_accepted_socket(protocol, client)
    except BaseException:
        client.close()
        raise
