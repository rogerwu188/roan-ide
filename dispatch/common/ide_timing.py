"""Where the wait for the first word of an IDE turn goes. One line per turn on the worker and one on the site: numbers,
the conversation's number and the adapter only. Never text, a tool, a file name or an account."""
import time


class Trace:
    def __init__(self, side, tid, adapter, kind, start=None):
        self.side, self.tid, self.adapter, self.kind = side, tid, adapter, kind
        self.start = time.monotonic() if start is None else start
        self.marks = {}
        self.done = False

    def mark(self, name):
        """Milliseconds since the start. The first time counts."""
        self.marks.setdefault(name, round((time.monotonic() - self.start) * 1000))

    def report(self):
        if self.done:
            return
        self.done = True
        try:
            print(f"ide_timing {self.side} id={self.tid} adapter={self.adapter} kind={self.kind} "
                  + " ".join(f"{k}={v}" for k, v in self.marks.items()), flush=True)
        except (OSError, ValueError):    # a full disk under the log never ends a conversation
            pass


def progress(obj):
    """"thinking" or "word" when this CLI message carries the first visible sign of the model, else None."""
    if obj.get("type") == "stream_event":
        delta = (obj.get("event") or {}).get("delta") or {}
        return "word" if delta.get("text") else "thinking" if delta.get("type") == "thinking_delta" else None
    if obj.get("type") == "assistant":
        parts = (obj.get("message") or {}).get("content")
        return "word" if isinstance(parts, list) and any(
            isinstance(p, dict) and p.get("type") == "text" and p.get("text") for p in parts) else None
    method, params = obj.get("method"), obj.get("params") or {}
    if method == "item/agentMessage/delta":
        return "word" if params.get("delta") else None
    if method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
        return "thinking"
    if method in ("item/started", "item/completed"):
        item = params.get("item") or {}
        if item.get("type") == "reasoning":
            return "thinking"
        return "word" if item.get("type") == "agentMessage" and item.get("text") else None
    return None
