"""Worker HTTP. Keep raw asyncio cancellation out of httpcore's cleanup sections."""
import asyncio
from contextlib import asynccontextmanager
from time import monotonic

import anyio
import httpx


class Client(httpx.AsyncClient):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # httpcore 1.0.9 can assign a fresh CONNECTING placeholder to
        # a sleeping waiter. Cancellation before that waiter resumes removes
        # the request but never even enters AsyncHTTPConnection._connect.
        # Queue outside the pool. Worker requests are fully buffered.
        limit = kwargs.get("limits", httpx.Limits(max_connections=100)).max_connections
        self.slots = asyncio.BoundedSemaphore(limit) if limit is not None else None

    async def send(self, request, **kwargs):
        if self.slots is None:
            return await self._send_buffered(request, **kwargs)
        timeout = request.extensions.get("timeout", {}).get("pool", self.timeout.pool)
        try:
            with anyio.fail_after(timeout):
                await self.slots.acquire()
        except TimeoutError:
            raise httpx.PoolTimeout("worker connection limit", request=request) from None
        held = True

        def free():
            nonlocal held
            if held:
                held = False
                self.slots.release()

        try:
            response = await self._send_buffered(request, **kwargs)
            if kwargs.get("stream") and not response.is_closed:
                # A streamed body still occupies its connection: the slot goes with it, or the next request
                # would queue inside the pool after all.
                close = response.aclose

                async def aclose():
                    try:
                        await close()
                    finally:
                        free()

                response.aclose = aclose
                return response
        except BaseException:
            free()
            raise
        free()
        return response

    async def _send_buffered(self, request, **kwargs):
        # httpcore shields returning the connection with an AnyIO CancelScope.
        # A raw Task.cancel() (also used by wait_for) bypasses that shield.
        # Translate it at the boundary, including during a second cancellation.
        scope = anyio.CancelScope()
        send = super().send

        # httpcore 1.0.9 AnyIOStream.start_tls catches Exception, which
        # excludes CancelledError. Before the handshake finishes there is no
        # HTTP connection for pool.aclose() to close. Keep the raw stream
        # via the trace extension just until the handshake settles.
        previous = request.extensions.get("trace")
        tcp = None

        async def trace(event, info):
            nonlocal tcp
            if event == "connection.connect_tcp.complete":
                tcp = info["return_value"]
            elif event.endswith(".start_tls.failed") and tcp is not None:
                if isinstance(info["exception"], asyncio.CancelledError):
                    with anyio.CancelScope(shield=True):
                        await tcp.aclose()
                tcp = None
            elif event.endswith(".start_tls.complete"):
                tcp = None
            if previous:
                await previous(event, info)

        async def run():
            request.extensions["trace"] = trace
            try:
                with scope:
                    return await send(request, **kwargs)
            finally:
                if previous is None:
                    request.extensions.pop("trace", None)
                else:
                    request.extensions["trace"] = previous

        job = asyncio.create_task(run())
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            scope.cancel()
            while not job.done():
                try:
                    await asyncio.shield(job)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not job.cancelled():
                job.exception()
            raise


# Per worker. Output metadata, events, results and downloads share no slots
# with heartbeats, renewals and the lease long poll.
CONTROL_LIMIT = 16
REPORT_LIMIT = 64
FAILURE_SECONDS = 60
PROBE_SECONDS = 5
DRAIN_SECONDS = 600


def client(limit, headers):
    return Client(headers=headers, timeout=httpx.Timeout(15, read=40, pool=5),
                  limits=httpx.Limits(max_connections=limit, max_keepalive_connections=min(8, limit)))


def critical(path):
    return (path in ("/w/register", "/w/heartbeat", "/w/lease", "/w/renew-probe")
            or path.startswith("/w/tasks/") and path.endswith("/renew"))


class Channels:
    def __init__(self, headers):
        self.headers = headers
        self.control = client(CONTROL_LIMIT, headers)
        self.reports = client(REPORT_LIMIT, headers)
        self.failed_since = None
        self.full_since = None
        self.rebuilds = 0
        self.closing = set()
        self.draining = None
        self.ending = asyncio.Event()

    def retire(self, old, delay=0):
        """Close a replaced pool: at once, or after its uploads had time to finish."""
        async def close():
            try:
                await asyncio.wait_for(self.ending.wait(), delay)
            except asyncio.TimeoutError:
                pass
            await old.aclose()

        job = asyncio.create_task(close())
        self.closing.add(job)
        job.add_done_callback(self.closing.discard)
        job.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        return job

    async def report(self, method, url, **kwargs):
        channel = self.reports
        try:
            reply = await getattr(channel, method)(url, **kwargs)
        except httpx.PoolTimeout:
            if channel is self.reports and self.full_since is None:
                self.full_since = monotonic()
            raise
        if channel is self.reports:
            self.full_since = None
        return reply

    def replace_reports(self, worker, log):
        """Heartbeats alone would keep a machine online while no result can leave it."""
        since = self.full_since
        if (since is None or monotonic() - since < FAILURE_SECONDS or worker.stopping
                or self.draining and not self.draining.done()):
            return
        self.draining = self.retire(self.reports, DRAIN_SECONDS)
        self.reports = client(REPORT_LIMIT, self.headers)
        self.full_since = None
        self.rebuilds += 1
        log(f"上报连接已自动重建，累计重建 {self.rebuilds} 次")

    async def post(self, url, *, json, **kwargs):
        path = httpx.URL(url).path
        # The configured scheduler URL can include a reverse-proxy prefix.
        if "/w/" in path:
            path = path[path.rindex("/w/"):]
        if path == "/w/offline":
            # Shutdown must work even if both long-lived pools are exhausted.
            async with client(1, self.headers) as final:
                return await final.post(url, json=json, **kwargs)
        if not critical(path):
            return await self.report("post", url, json=json, **kwargs)
        channel = self.control
        try:
            response = await channel.post(url, json=json, headers=self.headers, **kwargs)
        except (httpx.TransportError, asyncio.TimeoutError, asyncio.CancelledError) as exc:
            # Polls are deliberately cancelled for admission changes and upgrades.
            if (channel is self.control and self.failed_since is None and
                    (not isinstance(exc, asyncio.CancelledError) or path == "/w/heartbeat")):
                self.failed_since = monotonic()
            raise
        # Even an HTTP rejection proves the pool could establish a connection.
        if channel is self.control:
            self.failed_since = None
        return response

    async def reachable(self, url):
        # No bearer token, cookies or pooled connections on the probe.
        async with client(1, {"User-Agent": self.headers["User-Agent"]}) as probe:
            reply = await probe.get(url + "/healthz", timeout=4)
            return reply.status_code == 200 and reply.json().get("ok") is True

    async def repair(self, worker, log):
        since = self.failed_since
        if since is None or monotonic() - since < FAILURE_SECONDS:
            return
        old = self.control
        if not await asyncio.wait_for(self.reachable(worker.url), PROBE_SECONDS):
            return
        if old is not self.control or self.failed_since != since or worker.stopping:
            return  # a concurrent reply or upgrade superseded the probe
        self.control = client(CONTROL_LIMIT, self.headers)
        self.failed_since = None
        self.rebuilds += 1
        self.retire(old)
        log(f"网络连接已自动重建 {self.rebuilds} 次")
        # Do not wait for the normal 15s tick, machine readings, or the old pool.
        await asyncio.wait_for(worker.post("/w/heartbeat", {
            "worker_id": worker.worker_id, "retrying": worker.retrying.copy(),
            "network_rebuilds": self.rebuilds}), 9)

    async def watch(self, worker, log):
        while True:
            await asyncio.sleep(PROBE_SECONDS)
            self.replace_reports(worker, log)
            try:
                await self.repair(worker, log)
            except Exception:
                # Offline, malformed health response or a failed first heartbeat.
                # Probe again only if the failure streak is still current.
                continue

    async def get(self, url, **kwargs):
        return await self.report("get", url, **kwargs)

    @asynccontextmanager
    async def stream(self, method, url, **kwargs):
        """Streaming responses share the bounded report pool and its drain on replacement."""
        channel = self.reports
        try:
            async with channel.stream(method, url, **kwargs) as response:
                if channel is self.reports:
                    self.full_since = None
                yield response
        except httpx.PoolTimeout:
            if channel is self.reports and self.full_since is None:
                self.full_since = monotonic()
            raise

    async def upload(self, url, source, size, timeout=30):
        """Presigned object PUT on the bounded report pool; never send worker credentials."""
        channel = self.reports

        async def body():
            remaining = size
            while remaining > 0:
                data = await asyncio.to_thread(source.read, min(512 << 10, remaining))
                if not data:
                    raise httpx.ReadError("snapshot upload source shrank")
                remaining -= len(data)
                yield data

        request = channel.build_request("PUT", url, content=body(),
                                        headers={"Content-Length": str(size)}, timeout=timeout)
        try:
            del request.headers["authorization"]
        except KeyError:
            pass
        try:
            response = await channel.send(request)
        except httpx.PoolTimeout:
            if channel is self.reports and self.full_since is None:
                self.full_since = monotonic()
            raise
        if channel is self.reports:
            self.full_since = None
        return response

    async def aclose(self):
        self.ending.set()
        await asyncio.gather(self.control.aclose(), self.reports.aclose(), *self.closing, return_exceptions=True)
