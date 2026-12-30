"""Real sockets. Trace only schedules a deadline at a reproducible asyncio checkpoint."""
import asyncio
import time
from contextlib import asynccontextmanager

import httpx
import pytest

from worker.network import Client


@asynccontextmanager
async def origin():
    connected = set()
    seen = asyncio.Event()

    async def handle(reader, writer):
        connected.add(writer)
        try:
            first = await reader.read(1)
            if first == b"\x16":  # TLS ClientHello
                await reader.read(4)
            elif first:
                request = await reader.readuntil(b"\r\n\r\n")
                path = request.split()[1]
                if path != b"/stall":
                    data = b'{"ok":true}' if path.endswith(b"/healthz") else b"{}"
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(data) +
                                 (b"{" if path == b"/half" else data))
                    await writer.drain()
                    if path != b"/half":
                        return
            seen.set()
            await reader.read()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            connected.discard(writer)
            writer.close()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        try:
            yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", seen, connected
        finally:
            for writer in connected:
                writer.close()


def options(limit=3):
    return dict(trust_env=False, timeout=httpx.Timeout(2, pool=.05),
                limits=httpx.Limits(max_connections=limit))


async def interrupt(client, url, seen):
    for path in ("/stall", "/half", "/tls"):
        seen.clear()
        target = url.replace("http:", "https:") if path == "/tls" else url
        job = asyncio.create_task(client.get(target + path))
        await asyncio.wait_for(seen.wait(), 2)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(job, .005)


async def at_close(client, url):
    caller = asyncio.current_task()

    async def trace(event, info):
        if event == "http11.response_closed.started":
            asyncio.get_running_loop().call_soon(caller.cancel)

    with pytest.raises(asyncio.CancelledError):
        await client.get(url, extensions={"trace": trace})


def test_reproduce_pool_timeout():
    async def run():
        async with origin() as (url, seen, _), httpx.AsyncClient(**options()) as client:
            pool = client._transport._pool
            await interrupt(client, url, seen)
            assert not pool.connections and not pool._requests
            for _ in range(3):
                await asyncio.create_task(at_close(client, url))
            assert len(pool._requests) == len(pool.connections) == 3
            assert all("ACTIVE" in c.info() for c in pool.connections)
            with pytest.raises(httpx.PoolTimeout):
                await client.get(url)
    asyncio.run(run())


def test_cancel_cleanup():
    async def run():
        async with origin() as (url, seen, connected), Client(**options()) as client:
            pool = client._transport._pool
            await interrupt(client, url, seen)
            await asyncio.sleep(.01)
            assert not connected  # cancelled TLS must close TCP without relying on cyclic GC
            for _ in range(12):
                await asyncio.create_task(at_close(client, url))
                assert not pool._requests and all(c.is_idle() for c in pool.connections)
            assert (await client.get(url)).json() == {}
    asyncio.run(run())


def test_stalled_loop_expires_all_requests_together():
    async def run():
        async with origin() as (url, seen, connected), Client(**options(16)) as client:
            jobs = [asyncio.create_task(asyncio.wait_for(client.get(url + "/half"), .25))
                    for _ in range(16)]
            await asyncio.wait_for(seen.wait(), 2)
            await asyncio.sleep(.02)
            assert len(connected) == 16
            time.sleep(.30)  # compressed synchronous disk stall, across all 16 deadlines
            failures = await asyncio.gather(*jobs, return_exceptions=True)
            assert all(isinstance(e, asyncio.TimeoutError) for e in failures)
            pool = client._transport._pool
            assert not pool.connections and not pool._requests
            assert (await client.get(url)).is_success
    asyncio.run(run())


def test_reports_cannot_starve_control(monkeypatch):
    from worker import network
    monkeypatch.setattr(network, "REPORT_LIMIT", 2)

    async def run():
        async with origin() as (url, seen, connected):
            channels = network.Channels({})
            try:
                assert channels.control._transport._pool._max_connections == network.CONTROL_LIMIT
                assert channels.reports._transport._pool._max_connections == 2
                jobs = [asyncio.create_task(channels.post(url + "/stall", json={})) for _ in range(2)]
                await asyncio.wait_for(seen.wait(), 2)
                for path in ("/w/tasks/1/events", "/w/tasks/1/attachments", "/w/tasks/1/complete"):
                    with pytest.raises(httpx.PoolTimeout):
                        await channels.post(url + path, json={}, timeout=.05)
                for path in ("/w/heartbeat", "/w/tasks/1/renew", "/w/renew-probe", "/w/lease"):
                    assert (await channels.post(url + path, json={})).is_success
                assert len(connected) == 2
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
            finally:
                await channels.aclose()
    asyncio.run(run())


def test_rebuild_after_continuous_failure_only(monkeypatch):
    from types import SimpleNamespace
    from worker import network
    now = [0]
    monkeypatch.setattr(network, "monotonic", lambda: now[0])

    async def run():
        channels = network.Channels({"User-Agent": "worker"})
        control, reports = channels.control, channels.reports
        probes, beats, logs = [], [], []
        release = asyncio.Event()
        close = control.aclose

        async def slow_close():
            await release.wait()
            await close()

        async def probe(url):
            probes.append(now[0])
            return now[0] >= 130

        async def broken(*args, **kwargs):
            raise httpx.PoolTimeout("test")

        async def beat(path, body):
            assert path == "/w/heartbeat" and body["network_rebuilds"] == 1
            beats.append(now[0])
            return await channels.post(url + path, json=body)

        async with origin() as (url, _, _):
            worker = SimpleNamespace(url=url, worker_id="w", retrying={}, stopping=False, post=beat)
            monkeypatch.setattr(control, "aclose", slow_close)
            monkeypatch.setattr(channels, "reachable", probe)
            good = control.post
            for tick in (0, 59, 60, 61, 120, 121, 126, 130, 145):
                now[0] = tick
                if tick == 60:
                    monkeypatch.setattr(control, "post", good)
                    await channels.post(url + "/w/lease", json={})
                elif tick < 145:
                    monkeypatch.setattr(control, "post", broken)
                    with pytest.raises(httpx.PoolTimeout):
                        await channels.post(url + "/w/heartbeat", json={})
                await asyncio.wait_for(channels.repair(worker, logs.append), 10)
            assert probes == [121, 126, 130] and beats == [130]
            assert channels.control is not control and channels.reports is reports
            assert not control.is_closed and logs == ["网络连接已自动重建 1 次"]
            release.set()
            await channels.aclose()
            assert control.is_closed
    asyncio.run(run())


def test_fresh_probe_and_racing_success(monkeypatch):
    from types import SimpleNamespace
    from worker import network

    async def run():
        channels = network.Channels({"User-Agent": "worker"})
        async def fresh(limit, request):
            assert limit == 1 and request.url.path == "/healthz"
            assert "authorization" not in request.headers
            channels.failed_since = None
            return httpx.Response(200, json={"ok": True})

        monkeypatch.setattr(network, "client", lambda n, headers: Client(
            transport=httpx.MockTransport(lambda req: fresh(n, req)), headers=headers))
        channels.failed_since = -100
        await channels.repair(SimpleNamespace(url="https://example.test"), print)
        assert channels.rebuilds == 0 and channels.failed_since is None
        await channels.aclose()
    asyncio.run(run())


def test_half_hour_cancellation_storm():
    """120 compressed 15s slots. Cancel where the unprotected client leaks."""
    from worker import network

    async def run():
        channels = network.Channels({"User-Agent": "test"})
        reports = channels.reports._transport._pool
        control = channels.control._transport._pool
        cancelled = beats = renewals = high_water = 0
        try:
            async with origin() as (url, seen, connected):
                for slot in range(120):
                    count = 5000 * (slot + 1) // 120 - cancelled
                    storm = [asyncio.create_task(at_close(channels.reports, url)) for _ in range(count)]
                    beat = asyncio.create_task(channels.post(url + "/w/heartbeat", json={}))
                    if slot % 2 == 0:
                        assert (await channels.post(url + "/w/tasks/t/renew", json={})).is_success
                        renewals += 1
                    assert (await asyncio.wait_for(beat, 10)).is_success
                    beats += 1
                    await asyncio.gather(*storm)
                    cancelled += count
                    assert not connected
                    for pool in (reports, control):
                        assert not pool._requests and all(c.is_idle() for c in pool.connections)
                        assert len(pool.connections) <= 8
                    high_water = max(high_water, len(reports.connections))
                assert (cancelled, beats, renewals) == (5000, 120, 60)
                assert channels.failed_since is None and not channels.rebuilds
                print(f"cancelled={cancelled}, heartbeats={beats}, renewals={renewals}, "
                      f"peak post-batch connections={high_water}, active=0")
        finally:
            await channels.aclose()

    asyncio.run(run())


def test_watch_replaces_exhausted_live_pool(monkeypatch):
    """Run the watchdog against the original leak with real TCP probe and heartbeat."""
    from types import SimpleNamespace
    from worker import network
    monkeypatch.setattr(network, "PROBE_SECONDS", .5)

    async def run():
        async with origin() as (url, _, _):
            channels = network.Channels({"User-Agent": "worker"})
            await channels.control.aclose()
            old = channels.control = httpx.AsyncClient(**options())
            for _ in range(3):
                await asyncio.create_task(at_close(old, url))
            url += "/scheduler"
            with pytest.raises(httpx.PoolTimeout):
                await channels.post(url + "/w/heartbeat", json={})
            channels.failed_since -= 60
            logs = []
            recovered = asyncio.Event()

            async def post(path, body):
                assert path == "/w/heartbeat" and body["network_rebuilds"] == 1
                reply = await channels.post(url + path, json=body)
                if reply.status_code == 200:
                    recovered.set()
                return reply

            worker = SimpleNamespace(url=url, worker_id="w", retrying={}, stopping=False, post=post)
            watch = asyncio.create_task(channels.watch(worker, logs.append))
            try:
                await asyncio.wait_for(recovered.wait(), 10)
                assert channels.failed_since is None and logs == ["网络连接已自动重建 1 次"]
                assert (await channels.post(url + "/w/lease", json={})).is_success
            finally:
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)
                await channels.aclose()
            assert old.is_closed and not old._transport._pool.connections
    asyncio.run(run())


def test_full_report_pool_is_replaced_without_cutting_uploads(monkeypatch):
    """Heartbeats must not hide a machine whose results can no longer leave it."""
    from types import SimpleNamespace
    from worker import network
    monkeypatch.setattr(network, "PROBE_SECONDS", .05)

    async def run():
        async with origin() as (url, seen, connected):
            channels = network.Channels({"User-Agent": "worker"})
            await channels.reports.aclose()
            old = channels.reports = httpx.AsyncClient(**options())
            for _ in range(2):
                await asyncio.create_task(at_close(old, url))
            upload = asyncio.create_task(channels.post(url + "/stall", json={}, timeout=30))
            await asyncio.wait_for(seen.wait(), 2)
            with pytest.raises(httpx.PoolTimeout):
                await channels.post(url + "/w/tasks/1/complete", json={})
            first = channels.full_since
            with pytest.raises(httpx.PoolTimeout):
                await channels.post(url + "/w/tasks/1/events", json={})
            assert first is not None and channels.full_since == first
            assert (await channels.post(url + "/w/heartbeat", json={})).is_success
            assert channels.full_since == first and channels.failed_since is None

            logs = []
            worker = SimpleNamespace(url=url, worker_id="w", retrying={}, stopping=False)
            watch = asyncio.create_task(channels.watch(worker, logs.append))
            try:
                await asyncio.sleep(.2)
                assert channels.reports is old and not logs  # less than a minute
                channels.full_since -= 60
                for _ in range(100):
                    if channels.reports is not old:
                        break
                    await asyncio.sleep(.02)
                assert (await channels.post(url + "/w/tasks/1/complete", json={})).is_success
                assert channels.rebuilds == 1 and len(logs) == 1 and channels.full_since is None
                assert not upload.done() and not old.is_closed  # still sending on the old pool

                channels.full_since = time.monotonic() - 60
                await asyncio.sleep(.2)
                assert channels.rebuilds == 1  # one draining pool at most
            finally:
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)
                await asyncio.wait_for(channels.aclose(), 3)  # shutdown never waits for the drain
                await asyncio.gather(upload, return_exceptions=True)
            assert old.is_closed
    asyncio.run(run())
