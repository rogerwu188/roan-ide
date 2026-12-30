"""What this worker says about its running orders, in few requests (server/uplink.py is the other end).

Every order used to post its own output each second and renew its own lease every 30 seconds. Now one request carries the
new output of all of them, compressed, and the heartbeat renews them. Both only while the server names the feature in its
register / heartbeat reply (`uplink`) and the switch on this machine is not 0; otherwise the requests are the old ones.

A packet of output is numbered and kept until the server has answered. After a lost answer the same packet goes again and
the server recognises the number, so nothing is missing and nothing is there twice.

While nobody looks at an order (the server knows, and says so in its answers) its output waits up to 5 seconds or 256 KB.
The first output, the first answer and everything that is not plain output still go at once."""
import asyncio
import copy
import gzip
import json
import os
import time

from adapters.base import own_secrets, scrub
from common import codex_reporting, config
from worker import cloud_space, event_buffer, stall_signals

BATCH, RENEW, PACE = "event_batch_v1", "beat_renew_v1", "output_pace_v1"
SWITCHES = {BATCH: "AGENT_RUNTIME_EVENT_BATCH", RENEW: "AGENT_RUNTIME_BEAT_RENEW", PACE: "AGENT_RUNTIME_OUTPUT_PACE"}
PATH = "/w/events-batch"
GATHER_S = .03           # orders whose turn it is at the same moment share a request
PACKET = 256 << 10       # of one order in one request, about
PACKET_EVENTS = 1000
REQUEST = 512 << 10      # of all orders in one request, about: a backlog goes in many, with pauses between them
BUSY = 128 << 10         # a request larger than this is followed by a pause as long as it took
RETRY_MAX_S = 15
UNWATCHED_S = 5
FULL = 256 << 10         # an order with this much waiting sends whether its turn has come or not
# What may wait for the order's turn. Any other kind of event is news about the order itself.
PLAIN = {"stdout", "stderr", "mem", "prep_timing", "push_note", stall_signals.EVENT}
REFUSED_TRIES = 8        # a packet the server itself fails on (500, only this one) is given up in the end


def answers(payload):
    """Is this line something the agent says (not a tool, not a counter)?"""
    if not isinstance(payload, dict):
        return False
    item, msg, message = (payload.get(k) if isinstance(payload.get(k), dict) else {} for k in ("item", "msg", "message"))
    if payload.get("type") == "assistant":
        content = message.get("content")
        return isinstance(content, str) or isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "text" for b in content)
    return (item.get("type") in ("agent_message", "assistant_message") or msg.get("type") == "agent_message"
            or bool(payload.get("message_id")))


class Reply:
    """The part of an HTTP response that run_task reads."""
    def __init__(self, status, body=None, own=False):
        self.status_code, self.body, self.own = status, body, own

    def json(self):
        if self.body is None:
            raise ValueError
        return self.body


class Order:
    """One run of one order: its numbered packets and what the heartbeat said about its lease."""
    def __init__(self, link, tid, buf, renewal, renewed):
        self.link, self.tid, self.buf = link, tid, buf
        self.renewal, self.renewed = renewal, renewed       # () -> body for /renew; (body) after it was accepted
        self.stream, self.seq = os.urandom(12).hex(), 0
        self.held = None                                    # unanswered: whatever run_task needs to finish it
        self.fails = self.refused_tries = 0
        self.retry_at = 0.0
        self.wake = asyncio.Event()
        self.urgent = self.begun = self.answered = False
        self.confirmed = float("-inf")
        self.lost = False
        self.beat = asyncio.Event()
        link.orders[tid] = self

    def close(self):
        if self.link.orders.get(self.tid) is self:
            del self.link.orders[self.tid]

    # ---- output

    def note(self, kind, payload):
        """An event was put into the buffer."""
        if kind not in PLAIN:
            self.urgent = True
        elif kind == "stdout" and not self.answered:
            said = answers(payload)
            self.urgent = self.urgent or said or not self.begun
            self.begun, self.answered = True, said
        if self.urgent or self.buf.size >= FULL:
            self.wake.set()

    @property
    def waiting(self):
        return self.held is not None or bool(self.buf)

    def take(self, buf=None):
        """The next packet. Never more counters than the server can recognise when it gets them a second time."""
        buf = self.buf if buf is None else buf
        size = (PACKET, PACKET_EVENTS) if self.link.on(BATCH) else (event_buffer.BATCH, None)
        return buf.take(*size, codex_reporting.MAX_REPORT_ITEMS)

    def hold(self, packet, *context):
        """From now on this packet goes unchanged until it is answered."""
        if self.link.on(BATCH):
            self.seq += 1
            packet.update(uplink_stream=self.stream, uplink_seq=self.seq)
            self.held = (packet, *context)

    async def post(self, path, packet):
        if self.held and self.link.on(BATCH):
            reply = await self.link.send(self.tid, packet)
        else:
            reply = await self.link.worker.post(path, packet)
        self.own = getattr(reply, "own", True)
        return reply

    def keep(self, status=None):
        """After an attempt (None: no answer): does the held packet have to go again?"""
        if self.held is None:
            return False
        if status is not None and status < 500 and status not in (408, 429):
            return False
        if status == 500 and self.own:
            self.refused_tries += 1
            if self.refused_tries >= REFUSED_TRIES:
                return False
        self.fails += 1
        self.retry_at = time.monotonic() + min(RETRY_MAX_S, 2 ** (self.fails - 1))
        return True

    def settle(self):
        self.held = None
        self.fails = self.refused_tries = 0

    def unsent(self, delivery):
        """For the journal of a finished order: Codex counters as if everything still here had been sent and lost.
        Should this process end before the server is back, they are what the bill is made from."""
        if not delivery or not self.waiting:
            return delivery
        delivery = copy.deepcopy(delivery)
        if self.held and self.held[1]:
            delivery.remember(self.held[0]["usage_batch"], self.held[1])
        # The numbers the packets will really get: some of them may still arrive before this process ends, and the same
        # counters under another number would be billed twice.
        buf = copy.copy(self.buf)
        buf.rows = list(buf.rows)
        while buf.rows:
            if left := [e["payload"] for e in self.take(buf) if codex_reporting.is_meter_event(e)]:
                delivery.remember(delivery.next_batch(), left)
        return delivery

    async def pause(self):
        """Before the held packet goes again."""
        await asyncio.sleep(max(0, self.retry_at - time.monotonic()))

    async def tick(self, seconds):
        """Until this order's next turn. All orders of this worker have theirs at the same moment, to share a request."""
        link = self.link
        if not link.on(BATCH):
            return await asyncio.sleep(seconds)
        if self.held:
            return await self.pause()
        began = time.monotonic()
        while not self.urgent and self.buf.size < FULL:
            every = max(seconds, UNWATCHED_S) if link.on(PACE) and self.tid not in link.watched else seconds
            due = began + every - (began - link.start) % every
            if (left := due - time.monotonic()) <= 0:
                break
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), left)
            except asyncio.TimeoutError:
                pass
        self.urgent = False

    # ---- lease

    async def renewal_due(self, delay, every):
        """None: time for a renewal of its own, because no heartbeat has done it. 409: the order is lost."""
        if not self.link.on(RENEW):
            return await asyncio.sleep(delay)
        due = time.monotonic() + delay
        while not self.lost:
            due = max(due, self.confirmed + every)
            if (left := due - time.monotonic()) <= 0:
                return None
            self.beat.clear()
            try:
                await asyncio.wait_for(self.beat.wait(), left)
            except asyncio.TimeoutError:
                pass
        return 409


class Uplink:
    def __init__(self, worker):
        self.worker = worker
        self.features = frozenset()
        self.watched = frozenset()
        self.orders = {}
        self.start = time.monotonic()
        self.queue = []
        self.sender = None
        self.sending = set()
        self.slots = None

    def on(self, feature):
        return feature in self.features

    def note(self, reply):
        """A register or heartbeat reply. An older server names nothing."""
        if isinstance(reply, dict):
            named = reply.get("uplink")
            self.features = frozenset(f for f, name in SWITCHES.items() if config.get(name) != "0"
                                      and isinstance(named, list) and f in named)
            self.watching(reply)

    def watching(self, reply):
        """Any answer that says which orders somebody looks at."""
        if isinstance(reply, dict) and isinstance(reply.get("watched"), list):
            before, self.watched = self.watched, frozenset(t for t in reply["watched"] if isinstance(t, str))
            for tid in self.watched - before:
                if order := self.orders.get(tid):
                    order.wake.set()          # what has waited until now goes at once

    # ---- output of all orders

    async def send(self, tid, packet):
        done = asyncio.get_running_loop().create_future()
        self.queue.append((tid, packet, done))
        if self.sender is None or self.sender.done():
            self.sender = asyncio.create_task(self._send())
        return await done

    async def _send(self):
        if self.slots is None:
            self.slots = asyncio.Semaphore(2)     # one request without an answer does not hold up the others
        while self.queue:
            await asyncio.sleep(GATHER_S)
            await self.slots.acquire()
            parts, size = [], 0
            while self.queue:
                tid, packet, done = self.queue[0]
                text = "" if done.done() else await self._text({"task_id": tid, **packet})
                if parts and size + len(text) > REQUEST:
                    break
                del self.queue[0]
                if text:                          # else: the order has ended meanwhile
                    parts.append((tid, packet, done, text))
                    size += len(text)
            job = asyncio.create_task(self._request(parts, size))
            self.sending.add(job)
            job.add_done_callback(self.sending.discard)

    @staticmethod
    async def _text(value):
        text = json.dumps(value, ensure_ascii=False)
        secrets = own_secrets()
        if any(s in text for s in secrets):       # masked already by its order; nothing leaves without this look
            text = json.dumps(scrub(value, secrets), ensure_ascii=False)
        return text

    async def _request(self, parts, size):
        began = time.monotonic()
        try:
            if parts:
                await self._exchange(parts)
        except asyncio.CancelledError:
            for *_, done, _ in parts:
                done.cancel()
            raise
        except Exception as exc:
            for *_, done, _ in parts:
                if not done.done():
                    done.set_exception(exc)
        finally:
            try:
                if size > BUSY:                   # the server gets as much time for everybody else
                    await asyncio.sleep(min(2, time.monotonic() - began))
            finally:
                self.slots.release()

    async def _exchange(self, parts):
        body = (f'{{"worker_id":{json.dumps(self.worker.worker_id)},"tasks":['
                + ",".join(text for *_, text in parts) + "]}").encode("utf-8", "replace")
        packed = await asyncio.to_thread(gzip.compress, body, 1) if len(body) > 64 << 10 else gzip.compress(body, 1)
        r = await self.worker.post(PATH, None, content=packed, headers={
            "Content-Type": "application/json", "Content-Encoding": "gzip"})
        if r.status_code == 200:
            reply = r.json()
            self.watching(reply)
            results = reply["results"]
            if len(results) != len(parts):
                raise ValueError("event batch: answers do not match")
            for (*_, done, _), result in zip(parts, results):
                if not done.done():
                    done.set_result(Reply(result["status"], result["body"], own=True))
            return
        if r.status_code > 500 or r.status_code in (408, 429):
            for *_, done, _ in parts:
                if not done.done():
                    done.set_result(Reply(r.status_code))
            return
        # Not taken as a batch: switched off, an older server again, this machine was removed, a fault. One by one the server
        # says what is true for each order; the numbers go along.
        if r.status_code in (404, 405, 415):
            self.features -= {BATCH}
        for tid, packet, done, _ in parts:
            if done.done():
                continue
            try:
                reply = await self.worker.post(f"/w/tasks/{tid}/events", packet)
            except Exception as exc:
                if not done.done():
                    done.set_exception(exc)
            else:
                if not done.done():
                    done.set_result(reply)

    # ---- renewal of all orders

    def leases(self):
        """[(order, its renewal)] for the next heartbeat."""
        return [(order, order.renewal()) for order in self.orders.values()] if self.on(RENEW) else []

    def answered(self, asked, reply, started):
        said = reply.get("leases") if isinstance(reply, dict) else None
        for order, body in asked if isinstance(said, dict) else ():
            status = said.get(order.tid)
            if status == 200:
                order.confirmed = started
                order.renewed(body)
            elif status == 409:
                order.lost = True
            order.beat.set()


async def beat(worker, body):
    """POST one heartbeat; with the running orders in it when this server renews them that way."""
    link = getattr(worker, "uplink", None)
    asked = link.leases() if link else []
    if asked:
        body["leases"] = {order.tid: renewal for order, renewal in asked}
    started = time.monotonic()
    response = await cloud_space.control_post(worker, "/w/heartbeat", body)
    if link and response.status_code == 200 and response.content:
        reply = response.json()
        link.note(reply)
        link.answered(asked, reply, started)
    return response
