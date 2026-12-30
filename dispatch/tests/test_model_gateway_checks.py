"""How often a relayed stream asks whether its order still holds the lease, and how soon it ends when it does not."""
import asyncio
import json
import time

import httpx
import pytest

from server import model_gateway as gateway

MODEL = "claude-opus-5-5"


class Lease:
    def __init__(self):
        self.live, self.checks = True, 0

    def __call__(self):
        self.checks += 1
        return self.live


class Seen:
    done, kind, hold = False, "claude", None

    def __init__(self):
        self.frames, self.end = 0, None

    def observe(self, data, single=False):
        self.frames += 1

    def finish(self, fault=None, *, disconnected=False):
        self.done, self.end = True, (fault, disconnected)


class Closed:
    closed = 0

    async def aclose(self):
        self.closed += 1


def frame(kind="content_block_delta"):
    data = dict(type=kind)
    return f"data: {json.dumps(data)}\n\n".encode(), data


def stream(frames, lease, **kw):
    seen, upstream, client = Seen(), Closed(), Closed()
    return gateway._Stream(client, upstream, frames, frame("message_start"), seen, lease, **kw), seen, upstream


async def drain(response):
    out = []
    async for x in response.body_iterator:
        out.append((time.perf_counter(), x))
    return out


def test_many_frames_cost_one_check_a_second():
    async def upstream():
        for _ in range(500):
            await asyncio.sleep(0.004)
            yield frame()
        yield frame("message_stop")

    async def run():
        lease = Lease()
        response, seen, _ = stream(upstream(), lease)
        start = time.perf_counter()
        out = await drain(response)
        took = time.perf_counter() - start
        assert len(out) == 502 and seen.frames == 502
        # one before the first frame, one a second, one for the frame that settles the bill, one to close
        assert lease.checks <= took + 4
        await asyncio.sleep(1.2)
        assert lease.checks <= took + 4   # nothing keeps asking after the end
    asyncio.run(run())


@pytest.mark.parametrize("silent", [False, True])
def test_a_lost_lease_ends_the_stream_within_the_second(silent):
    stopped = []

    async def upstream():
        try:
            yield frame()
            while True:
                await asyncio.sleep(60 if silent else 0.01)
                yield frame()
        finally:
            stopped.append(True)

    async def run():
        lease = Lease()
        response, seen, up = stream(upstream(), lease)
        reading = asyncio.create_task(drain(response))
        await asyncio.sleep(0.3)
        lease.live, start = False, time.perf_counter()
        out = await asyncio.wait_for(reading, 5)
        assert time.perf_counter() - start < gateway.CHECK_SECONDS + 0.8   # the margin is this machine's, not ours
        assert out[-1][0] - start <= gateway.CHECK_SECONDS + 0.5
        assert not seen.done   # an order that lost its lease is not billed or blamed by this stream
        await response.aclose()
        assert stopped and up.closed
    asyncio.run(run())


def test_the_settling_frame_never_counts_for_a_lost_lease():
    async def run():
        lease = Lease()

        async def upstream():
            yield frame()
            lease.live = False
            yield frame("message_stop")

        response, seen, _ = stream(upstream(), lease)
        assert len(await drain(response)) == 2
        assert seen.frames == 2 and not seen.done
    asyncio.run(run())


def test_a_reader_that_leaves_and_an_upstream_that_times_out_keep_their_meaning():
    async def run():
        async def endless():
            while True:
                await asyncio.sleep(0.01)
                yield frame()

        response, seen, _ = stream(endless(), Lease())
        it = response.body_iterator
        await anext(it)
        await anext(it)
        await response.aclose()
        assert seen.end == (None, True)

        async def broken():
            yield frame()
            raise httpx.ReadTimeout("synthetic")

        response, seen, _ = stream(broken(), Lease())
        assert len(await drain(response)) == 2
        assert seen.end == ("api_temporary", False)

        async def cancelled():
            await asyncio.sleep(60)
            yield frame()

        response, seen, _ = stream(cancelled(), Lease())
        reading = asyncio.create_task(drain(response))
        await asyncio.sleep(0.2)
        reading.cancel()   # the server stops: a cancellation stays one
        with pytest.raises(asyncio.CancelledError):
            await reading
    asyncio.run(run())


def test_a_direct_answer_is_still_checked_at_every_frame():
    async def run():
        lease = Lease()

        async def upstream():
            yield frame()
            lease.live = False
            yield frame()

        response, _, _ = stream(upstream(), lease, every_frame=True)
        assert len(await drain(response)) == 2
    asyncio.run(run())


def test_shutdown_does_not_bill_a_simultaneously_revoked_lease():
    async def run():
        lease = Lease()
        stopping = asyncio.Event()

        async def upstream():
            yield frame()
            lease.live = False
            stopping.set()
            raise gateway._Stopping

        response, seen, upstream_handle = stream(upstream(), lease, stopping=stopping.is_set)
        try:
            assert len(await asyncio.wait_for(drain(response), 2)) == 2
        finally:
            await response.aclose()
        assert upstream_handle.closed and not seen.done

    asyncio.run(run())
