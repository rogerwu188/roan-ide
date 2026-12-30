"""Observe httpcore 1.0.9 at the ownership boundaries, using actual HTTP/1.1 sockets."""
import asyncio
import ssl
import subprocess
from contextlib import asynccontextmanager

import httpx
import pytest

from test_worker_network import options, origin
from worker.network import Client


def flags(conn):
    return conn.is_closed(), conn.has_expired(), conn.is_idle()


async def cancelled(task):
    with pytest.raises(asyncio.CancelledError):
        await task


async def until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0)
    await asyncio.wait_for(wait(), 4)


def test_raw_assigned_waiter_keeps_unopened_slot(monkeypatch):
    from httpcore._async.connection_pool import AsyncPoolRequest

    async def run():
        async with origin() as (url, seen, connected), httpx.AsyncClient(**options(1)) as client:
            pool = client._transport._pool
            first = asyncio.create_task(client.get(url + "/stall"))
            await seen.wait()
            waiter = asyncio.create_task(client.get(url))
            await until(lambda: len(pool._requests) == 2)
            assign = AsyncPoolRequest.assign_to_connection

            def interrupt(request, conn):
                assign(request, conn)
                waiter.cancel()  # awakened, but has not yet resumed wait_for_connection

            monkeypatch.setattr(AsyncPoolRequest, "assign_to_connection", interrupt)
            first.cancel()
            await cancelled(first)
            await cancelled(waiter)
            await until(lambda: not connected)
            shell, = pool.connections
            assert shell.info() == "CONNECTING" and not pool._requests
            assert shell._connection is None and flags(shell) == (False, False, False)
            with pytest.raises(httpx.PoolTimeout):
                await client.get(url)
    asyncio.run(run())


@pytest.mark.parametrize("phase", ["connecting", "headers", "body", "second_cancel"])
def test_raw_entered_request(phase):
    async def run():
        async with origin() as (url, seen, _), httpx.AsyncClient(**options(1)) as client:
            pool = client._transport._pool
            target = url + ("/half" if phase == "body" else "/stall")
            if phase == "connecting":
                target = url.replace("http:", "https:")
            async def trace(event, info):
                if phase == "second_cancel" and event == "http11.response_closed.started":
                    asyncio.get_running_loop().call_soon(job.cancel)
                if event == "http11.receive_response_body.started":
                    body_ready.set()

            body_ready = asyncio.Event()
            job = asyncio.create_task(client.get(target, extensions={"trace": trace}))
            await asyncio.wait_for((body_ready if phase == "body" else seen).wait(), 4)
            conn, = pool.connections
            job.cancel()
            await cancelled(job)
            assert not pool._requests
            if phase == "connecting":
                assert conn.info() == "CONNECTION FAILED" and flags(conn) == (True, True, True)
                assert not pool.connections
            elif phase == "second_cancel":
                assert "ACTIVE" in conn.info() and flags(conn) == (False, False, False)
                assert pool.connections == [conn]
            else:
                assert "CLOSED" in conn.info() and flags(conn) == (True, False, False)
                assert not pool.connections
    asyncio.run(run())


@asynccontextmanager
async def tls_origin(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-keyout", key, "-out", cert],
                   check=True, timeout=15, stderr=subprocess.PIPE)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    received = []

    async def handle(reader, writer):
        try:
            received.append(await reader.read(4096))
        except OSError:
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(handle, "127.0.0.1", 0, ssl=context) as server:
        yield f"https://127.0.0.1:{server.sockets[0].getsockname()[1]}", received


@pytest.mark.parametrize("factory", [httpx.AsyncClient, Client])
def test_cancel_after_handshake_before_headers(tmp_path, factory):
    async def run():
        async with tls_origin(tmp_path) as (url, received), factory(verify=False, **options(1)) as client:
            pool = client._transport._pool
            async def trace(event, info):
                if event == "connection.start_tls.complete":
                    asyncio.get_running_loop().call_soon(job.cancel)

            job = asyncio.create_task(client.get(url, extensions={"trace": trace}))
            await cancelled(job)
            assert not pool._requests
            if factory is httpx.AsyncClient:
                conn, = pool.connections
                assert "NEW" in conn.info() and "Request Count: 0" in conn.info()
                assert flags(conn) == (False, False, False)
                with pytest.raises(httpx.PoolTimeout):
                    await client.get(url)
                assert not received
            else:
                assert not pool.connections
    asyncio.run(run())


def test_cancel_slot_handoff_before_httpcore(monkeypatch):
    async def run():
        async with origin() as (url, seen, _), Client(**options(1)) as client:
            pool = client._transport._pool
            first = asyncio.create_task(client.get(url + "/stall"))
            await asyncio.wait_for(seen.wait(), 3)
            waiter = asyncio.create_task(client.get(url, timeout=3))
            await until(lambda: client.slots._waiters)
            assert len(pool._requests) == 1
            release = client.slots.release

            def interrupt():
                release()
                waiter.cancel()

            monkeypatch.setattr(client.slots, "release", interrupt)
            first.cancel()
            await cancelled(first)
            await cancelled(waiter)
            assert not pool.connections and not pool._requests
            assert (await client.get(url)).is_success
    asyncio.run(run())


def test_shutdown_with_both_channels_saturated(monkeypatch):
    from types import SimpleNamespace
    from worker import main, network

    monkeypatch.setattr(network, "CONTROL_LIMIT", 1)
    monkeypatch.setattr(network, "REPORT_LIMIT", 1)
    log = []
    monkeypatch.setattr(main, "log", log.append)

    async def run():
        async with origin() as (url, seen, connected):
            channels = network.Channels({"Authorization": "Bearer test-only"})
            worker = SimpleNamespace(http=channels, url=url, worker_id="w", background=[],
                                     live_adapters={}, running={})
            jobs = [asyncio.create_task(channel.get(url + "/stall"))
                    for channel in (channels.control, channels.reports)]
            try:
                await until(lambda: len(connected) == 2)
                assert all(c.slots.locked() for c in (channels.control, channels.reports))
                main_task = asyncio.create_task(asyncio.sleep(30))
                await asyncio.wait_for(main.Worker.shutdown(worker, main_task), 5)
                assert any("offline -> 200" in line for line in log)
                assert channels.control.is_closed and channels.reports.is_closed
            finally:
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
    asyncio.run(run())
