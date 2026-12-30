"""Worker-side ownership of the isolated heartbeat and the event-loop admission guard."""
import asyncio
import json
import os
from pathlib import Path
import sys
import time
import urllib.request
from urllib.parse import urlsplit

from worker.loop_watchdog import LoopWatchdog

PIPE_SECONDS = 5
TICK = 0.5
PAUSE = 15
RECOVER = 60
QUIET = 2
REASON = "机器反应慢，先不接新单，恢复后自动接"


def route(url):
    # Resolve once per child, on the worker side. This also keeps proxy
    # credentials out of its environment and urllib.request out of its RSS.
    import certifi
    file = os.environ.get("SSL_CERT_FILE")
    directory = os.environ.get("SSL_CERT_DIR") if not file else None
    site = urlsplit(url)
    proxies = urllib.request.getproxies()
    proxy = proxies.get(site.scheme) or proxies.get("all")
    if proxy and urllib.request.proxy_bypass(site.netloc):
        proxy = None
    return dict(cafile=file or (None if directory else certifi.where()), capath=directory, proxy=proxy)


class Beat(LoopWatchdog):
    def __init__(self, worker, log=lambda text: None):
        super().__init__(log, tick_seconds=TICK)
        self.worker = worker
        self.leases = {}
        self.last_ok = self.last_tick = self.quiet_since = time.monotonic()
        self.peer = self.proc = None
        self.sent = False
        self.paused = self.dirty = False
        self.next_snapshot = self.last_tick
        self.active = None

    def success(self, response):
        self.last_ok = time.monotonic()
        try:
            stream = response.extensions["network_stream"]
            self.peer = stream.get_extra_info("server_addr")[0]
        except Exception:
            pass
        self.publish()

    def lease(self, tid, owner=None):
        if owner is None:
            self.leases.pop(tid, None)
        else:
            self.leases[tid] = owner
        self.publish()

    def publish(self):
        """Never await a pipe write in a heartbeat, lease or completion path."""
        try:
            w, p = self.worker, self.proc
            if not w.worker_id or not p or p.returncode is not None:
                return
            if p.stdin.transport.get_write_buffer_size():
                self.dirty = True
                return  # coalesce snapshots when the reader falls behind
            now = time.monotonic()
            active = not w.control or w.control.active
            line = dict(url=w.url, worker_id=w.worker_id, retrying=self.leases,
                        age_s=now - self.last_ok, at=now, active=active, retry_failed=bool(w.retrying),
                        generation=getattr(w, "code_generation", None), peer=self.peer)
            if not self.sent:
                line.update(self.route)
                line["token"] = w.headers["Authorization"].removeprefix("Bearer ")
            p.stdin.write(json.dumps(line).encode() + b"\n")
            self.sent, self.active, self.dirty = True, active, False
        except Exception:
            pass

    def held(self):
        # Also check at poll entry: the lease coroutine can resume before
        # an overdue timer. A single >=15s pause latches until a full quiet
        # minute, so old samples in the two-minute window cannot retrigger it.
        now = time.monotonic()
        gap = now - self.last_tick
        if gap >= QUIET:
            self.quiet_since = now
        paused = gap >= PAUSE or (self.paused and now - self.quiet_since < RECOVER)
        if paused != self.paused:
            self.paused = paused
            self.worker.admission_changed.set()
            if paused:
                self.worker.stop_polling()
        return paused

    def tick(self):
        self.held()  # compare with the previous tick before advancing the shared clock
        super().tick()
        w = self.worker
        if self.last_tick >= self.next_snapshot:
            self.next_snapshot = self.last_tick + PIPE_SECONDS
            self.publish()
        elif self.dirty or self.active != (not w.control or w.control.active):
            self.publish()

    async def watch(self):
        delay = 1
        while True:
            started = time.monotonic()
            try:
                self.route = await asyncio.to_thread(route, self.worker.url)
                self.proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-I", "-S", str(Path(__file__).with_name("beat.py").resolve()),
                    env={}, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL)
                self.sent = False
                self.publish()
                await self.proc.wait()
            except Exception:
                pass
            finally:
                if p := self.proc:
                    self.proc = None
                    p.stdin.close()
                    try:
                        await asyncio.wait_for(p.wait(), 1)
                    except asyncio.TimeoutError:
                        if p.returncode is None:
                            try:
                                p.kill()
                            except ProcessLookupError:
                                pass
                            await p.wait()
            if time.monotonic() - started >= 60:
                delay = 1
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)

    async def __aenter__(self):
        self.start()
        self.watcher = asyncio.create_task(self.watch())
        return self

    async def __aexit__(self, *args):
        self.stop()
        self.watcher.cancel()
        await asyncio.gather(self.watcher, return_exceptions=True)
