"""Events of one order that wait to be sent. While the server cannot be reached an executor goes on writing: without a
limit the worker's memory grows with it, and the first request afterwards carries everything in one piece, which holds
the event loop (and with it every heartbeat) for seconds."""
import time

from common import codex_reporting

LIMIT = 24 << 20      # kept for one order, about
BATCH = 1 << 20       # in one request, about; at least one event
EVENT = 2 << 20       # a longer event gets its long strings cut
STRING = 64 << 10
METERS = codex_reporting.MAX_REPORT_BYTES - 1024      # token counters in one request, as the server measures them


def weight(value) -> int:
    """About how much text is in it, without writing it out."""
    size, stack = 0, [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            size += len(v)
        elif isinstance(v, dict):
            size += 8 * len(v)
            stack.extend(v.keys())
            stack.extend(v.values())
        elif isinstance(v, (list, tuple)):
            size += 4 * len(v)
            stack.extend(v)
        else:
            size += 8
    return size


def shortened(value):
    if isinstance(value, str) and len(value) > STRING:
        return value[:STRING] + f"…[略去 {len(value) - STRING} 字]"
    if isinstance(value, dict):
        return {k: shortened(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [shortened(v) for v in value]
    return value


ALIVE_S = 20          # one sign of life in this time says enough


class SignsOfLife:
    """Claude Code writes a line for every 50 tokens it thinks and every few seconds a tool runs: nine of ten events of
    an order. All they say is that it is alive, so the server gets one of each kind now and then, not every one."""
    def __init__(self):
        self.last = {}

    def skip(self, payload) -> bool:
        kind = payload.get("type") if isinstance(payload, dict) else None
        if kind == "system":
            kind = payload.get("subtype")
        if kind not in ("thinking_tokens", "tool_progress"):
            return False
        now = time.monotonic()
        if now - self.last.get(kind, float("-inf")) < ALIVE_S:
            return True
        self.last[kind] = now
        return False


class Events:
    def __init__(self):
        self.rows, self.size, self.dropped = [], 0, 0     # rows: (event, weight), oldest first

    def __len__(self):
        return len(self.rows)

    def append(self, event):
        size = weight(event)
        if size > EVENT and not codex_reporting.is_meter_event(event):
            event = shortened(event)
            size = weight(event)
        self.rows.append((event, size))
        self.size += size
        self._fit()

    def take(self, limit=BATCH, count=None, meters=None) -> list:
        """The oldest ones, as many as go into one request. meters: no more than this many with token counters, and those
        within what the server can recognise when it gets them a second time."""
        n = size = metered = weighs = 0
        for event, more in self.rows:
            counts = meters is not None and codex_reporting.is_meter_event(event)
            adds = codex_reporting.meter_size(event["payload"]) if counts else 0
            if n and (size + more > limit or n == count or counts and (
                    metered == meters or weighs + adds > METERS)):
                break
            n, size, metered, weighs = n + 1, size + more, metered + counts, weighs + adds
        out = [event for event, _ in self.rows[:n]]
        del self.rows[:n]
        self.size -= size
        if self.dropped:
            out.insert(0, {"kind": "stderr", "payload": {
                "type": "output_truncated", "dropped": self.dropped,
                "text": f"[主站连不上期间输出太多，略过了较早的 {self.dropped} 条]"}})
            self.dropped = 0
        return out

    def put_back(self, events):
        # Our own notice travels first. Rebuild it on retry, including any newer losses.
        if events and events[0]["kind"] == "stderr":
            notice = events[0].get("payload")
            if (isinstance(notice, dict) and notice.get("type") == "output_truncated"
                    and isinstance(notice.get("dropped"), int) and notice["dropped"] > 0):
                self.dropped += notice["dropped"]
                events = events[1:]
        rows = [(e, weight(e)) for e in events]
        self.rows[:0] = rows
        self.size += sum(size for _, size in rows)
        self._fit()

    def _fit(self):
        """Over the limit the executor's older output goes. What is counted, commits and progress always stay."""
        if self.size <= LIMIT:
            return
        excess, kept = self.size - LIMIT * 3 // 4, []
        for event, size in self.rows:
            if excess > 0 and event["kind"] in ("stdout", "stderr") and not codex_reporting.is_meter_event(event):
                excess -= size
                self.size -= size
                self.dropped += 1
            else:
                kept.append((event, size))
        self.rows = kept
