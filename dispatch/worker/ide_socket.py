"""WebSocket fast path. A missing upgrade or a broken connection falls back to the durable HTTP cursors."""
import asyncio
import contextlib
import json
from urllib.parse import urlencode

from common.ide_live import LIMIT


async def connect(relay):
    if not getattr(relay.worker, "headers", {}).get("Authorization"):
        return None
    try:
        from websockets.asyncio.client import connect as Client

        class Direct(Client):
            def process_redirect(self, exc):
                return exc  # never forward the worker bearer to another host

        url = "ws" + relay.url[len("http"):] + "?" + urlencode(dict(relay.owner, last_seq=relay.cursor))
        connection = await Direct(url, additional_headers={"Authorization": relay.worker.headers["Authorization"]},
                                  max_size=LIMIT * 2, open_timeout=4, close_timeout=2,
                                  ping_interval=20, ping_timeout=20, compression=None)
        return Socket(connection)
    except Exception:
        return None


class Socket:
    def __init__(self, connection):
        self.connection = connection
        self.frames = asyncio.Queue(64)
        self.confirmed = asyncio.Event()
        self.ack = 0
        self.reader = asyncio.create_task(self.pump())

    async def pump(self):
        try:
            async for raw in self.connection:
                frame = json.loads(raw)
                if frame["ack"] > self.ack:
                    self.ack = frame["ack"]
                    self.confirmed.set()
                if frame["seq"]:
                    await self.frames.put(frame)
        except Exception:
            pass
        finally:
            self.confirmed.set()
            with contextlib.suppress(asyncio.QueueFull):
                self.frames.put_nowait(None)

    async def send(self, frame):
        await self.connection.send(json.dumps(frame, ensure_ascii=False))
        while self.ack < frame["seq"]:
            self.confirmed.clear()
            if self.reader.done():
                raise ConnectionError()
            await asyncio.wait_for(self.confirmed.wait(), 20)
        return {"ack": self.ack}

    async def receive(self):
        if self.reader.done():
            raise ConnectionError()
        try:
            frame = await asyncio.wait_for(self.frames.get(), 20)
        except asyncio.TimeoutError:
            return {"frames": [], "ack": self.ack}
        if not frame:
            raise ConnectionError()
        return {"frames": [frame], "ack": self.ack}

    async def close(self):
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
        with contextlib.suppress(Exception):
            await self.connection.close()
