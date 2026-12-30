"""2026-12-24 audit, category 7: hashing the rescue bundle (up to 200 MiB) used to run inside the coroutine
on the event loop, holding heartbeats up for a second or more. It now runs in a thread."""
import asyncio
import hashlib
import time

import httpx

from worker import rescue_bundle


def test_upload_hashes_off_the_event_loop(tmp_path, monkeypatch):
    bundle = tmp_path / "x.bundle"
    bundle.write_bytes(b"x" * (2 << 20))
    real = hashlib.sha256

    class Slow:
        def __init__(self):
            self.h = real()

        def update(self, block):
            time.sleep(0.15)
            self.h.update(block)

        def hexdigest(self):
            return self.h.hexdigest()

    monkeypatch.setattr(rescue_bundle.hashlib, "sha256", Slow)
    seen = {}

    async def post(path, body):
        seen["path"], seen["body"] = path, body
        return httpx.Response(201, json={"status": "ready", "size": body["size"], "sha256": body["sha256"]},
                              request=httpx.Request("POST", "http://127.0.0.1/x"))

    async def run():
        ticks = 0
        stop = False

        async def ticker():
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.02)

        task = asyncio.create_task(ticker())
        await rescue_bundle.upload(post, "w", "t_1", bundle, "b.bundle")
        stop = True
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return ticks

    ticks = asyncio.run(run())
    assert seen["path"] == "/w/tasks/t_1/rescue"
    assert seen["body"]["size"] == 2 << 20
    assert ticks >= 5          # the event loop kept running while the bundle was hashed
