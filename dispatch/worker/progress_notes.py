"""Explicit executor notes over a lease-local FIFO. No log parsing or replay."""
import asyncio
import os
import secrets
import stat
import time
from contextlib import suppress

from common import progress_notes as policy


class Channel:
    def __init__(self, directory, post, tid, owner, proof):
        self.post = post
        self.path = f"/w/tasks/{tid}/progress"
        self.owner = dict(owner, progress_proof=proof)
        self.tag = secrets.token_hex(16)
        self.next_send = 0
        self.sent = []
        self.pending = b""
        self.name = ".progress-" + secrets.token_hex(12)
        self.directory = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            os.mkfifo(self.name, 0o600, dir_fd=self.directory)
            self.fd = os.open(self.name, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=self.directory)
            if not stat.S_ISFIFO(os.fstat(self.fd).st_mode):
                os.close(self.fd)
                raise OSError("invalid progress pipe")
        except OSError:
            os.close(self.directory)
            raise
        self.env = {"AR_PROGRESS_PIPE": str(directory / self.name), "AR_PROGRESS_TAG": self.tag}

    def close(self):
        with suppress(OSError):
            os.unlink(self.name, dir_fd=self.directory)
        os.close(self.fd)
        os.close(self.directory)

    async def drain(self):
        # One bounded read per poll. Only complete frames with this run's local
        # tag are eligible. Overflow discards the entire line through newline.
        try:
            chunk = os.read(self.fd, 4096)
        except OSError:
            return
        *lines, tail = (self.pending + chunk).split(b"\n")
        self.pending = tail if len(tail) <= 256 else b"!"
        if time.monotonic() < self.next_send:
            return
        for line in reversed(lines):
            if len(line) > 256 or not line.startswith(self.tag.encode() + b" "):
                continue
            text = line[len(self.tag)+1:].decode("utf8", "replace")
            if not policy.valid(text) or text in self.sent:
                continue
            self.next_send = time.monotonic() + policy.INTERVAL
            try:
                response = await asyncio.wait_for(self.post(self.path, dict(self.owner, text=text)), 1)
                if response.status_code == 200:
                    self.sent = (self.sent + [text])[-policy.LIMIT:]
            except Exception:
                pass  # Best effort only. Never cancel, retry or log request content.
            return

    async def poll(self):
        while True:
            await asyncio.sleep(0.5)
            await self.drain()
