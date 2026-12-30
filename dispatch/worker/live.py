"""Best-effort snapshots. Independent of the durable event queue and its retry/usage protocol."""
import asyncio
import json
import time

from adapters.base import scrub
from worker import task_append

FEATURE = "live_v1"
INTERVAL = .4
POLL = 2
TTL = 5


class Draft:
    """One active assistant message. IDs are unique across leases and turns on the same lease."""
    def __init__(self, lease, private, changed):
        self.lease, self.private, self.changed = lease, private, changed
        self.addition = None
        self.sequence = 0
        self.last = float("-inf")
        self.reset()

    def reset(self):
        self.key = None
        self.text = ""
        self.sanitize = None
        self.sent = None
        self.withheld = False

    def append(self, key, delta, sanitize=None):
        if not isinstance(delta, str) or not delta:
            return
        if self.key != key or not self.text:
            self.reset()
            self.sequence += 1
            self.key = key
        if self.withheld:
            return
        text = self.text + delta
        if self.addition and task_append.hidden(text):
            # Decide before rolling the 8k window. Never expose a receipt tail
            # after its opening brace or an instruction echo scrolls out.
            self.withheld = len(text) > 8000 or text.lstrip().startswith(("{", "```", task_append.INTRO))
            self.text = text[:8000]
            return
        self.text = text[-8000:]
        self.sanitize = sanitize
        self.changed()

    @property
    def message_id(self):
        return f"{self.lease}.{self.sequence}"

    def finish(self, key, payload):
        if self.text and (self.key is None or key is None or key == self.key):
            payload["message_id"] = self.message_id
            self.reset()

    def frame(self, tid, ticket, now):
        if not ticket or not self.text or now < self.last + INTERVAL:
            return
        state = (ticket, self.sequence, self.text)
        if state == self.sent:
            return
        self.last = now
        self.sent = state
        text = self.sanitize(self.text) if self.sanitize else self.text
        text = scrub(text, self.private())[-8000:]
        if self.addition:
            if self.withheld or task_append.hidden(self.text):
                return
            text = task_append.redact_text(text)
        if text:
            return dict(task_id=tid, ticket=ticket, message_id=self.message_id, text=text, **(self.addition or {}))


class Publisher:
    def __init__(self):
        self.tasks = {}
        self.watch = {}
        self.changed = asyncio.Event()
        self.updated = float("-inf")
        self.enabled = False
        self.streaming = None

    def note(self, reply, started):
        # Use the request start, so even a delayed response cannot extend interest past five seconds.
        if started < self.updated or not isinstance(reply, dict):
            return
        watched = reply.get("live_tasks")
        self.updated = started
        self.enabled = isinstance(watched, dict)
        self.watch = watched if self.enabled else {}
        self.changed.set()

    def start(self, tid, lease, private):
        draft = Draft(lease, private, lambda: tid in self.watch and self.changed.set())
        self.tasks[tid] = draft
        self.changed.set()
        return draft

    def frames(self, now):
        if now >= self.updated + TTL:
            return []
        frames = []
        for tid, ticket in self.watch.items():
            draft = self.tasks.get(tid)
            if draft and (frame := draft.frame(tid, ticket, now)):
                frames.append(frame)
                if len(frames) == 100:
                    break
        return frames

    async def heartbeat(self, worker, frames, started):
        """Idle workers long-poll. During a burst, reuse one HTTP request for up to 4 seconds.
        Fall back to ordinary POSTs if a proxy buffers or refuses chunked requests."""
        wid = worker.worker_id
        streaming = bool(frames and self.streaming is not False)
        last = started

        async def batches():
            nonlocal last
            batch = frames
            while batch:
                last = time.monotonic()
                yield json.dumps({"worker_id": wid, "frames": batch}, ensure_ascii=False).encode() + b"\n"
                if last - started >= (3.9 if self.streaming else .3):
                    return
                await asyncio.sleep(INTERVAL)
                batch = self.frames(time.monotonic())

        try:
            if streaming:
                # Each frame is already scrubbed at the point of collection.
                call = worker.post("/w/live", None, content=batches(), headers={"Content-Type": "application/x-ndjson"},
                                   timeout=2)
            else:
                body = {"worker_id": wid}
                if frames:
                    body["frames"] = frames
                elif not self.watch:
                    body["wait"] = True
                call = worker.post("/w/live", body, timeout=30)
            response = await asyncio.wait_for(call, 7 if frames else 31)
            if response.status_code == 200:
                reply = response.json()
                held = reply.get("held", 0)
                if streaming and last - started >= .3:
                    self.streaming = held >= .2
                # Only discount time the server itself spent waiting for viewers or reading the body.
                self.note(reply, min(time.monotonic(), started + held))
                if link := getattr(worker, "uplink", None):
                    link.watching(reply)      # somebody has just opened an order: its output comes every second
            elif response.status_code in (401, 404):
                self.note({}, started)
            elif streaming:
                self.streaming = False
        except Exception:
            if streaming:
                self.streaming = False
            raise

    async def run(self, worker):
        # One independent sender for the whole worker. Never await HTTP in an output pump.
        poll_at = 0
        while True:
            self.changed.clear()
            if not self.tasks or not self.enabled:
                poll_at = 0
                await self.changed.wait()
                continue
            now = time.monotonic()
            try:
                frames = self.frames(now)
                if frames or now >= poll_at:
                    await self.heartbeat(worker, frames, now)
                    poll_at = time.monotonic() + (POLL if self.watch else 0)
                    continue
                wake = poll_at
                if now < self.updated + TTL:
                    for tid, ticket in self.watch.items():
                        d = self.tasks.get(tid)
                        if d and d.text and (ticket, d.sequence, d.text) != d.sent:
                            wake = min(wake, d.last + INTERVAL)
                try:
                    await asyncio.wait_for(self.changed.wait(), max(0, wake - now))
                except asyncio.TimeoutError:
                    pass
            except Exception:
                # Neither error bodies nor the discarded draft belong in the logs or retry queue.
                await asyncio.sleep(POLL)
