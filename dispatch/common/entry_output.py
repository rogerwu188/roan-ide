"""Per-response text for the two GPT sources of the public chat entry."""
from collections import defaultdict


class OutputConflict(ValueError):
    """Already streamed text cannot be changed, moved or attributed to another item."""


class _Chunks(list):
    def suffix(self, text):
        prefix = "".join(self)
        if not text.startswith(prefix):
            raise OutputConflict
        return text[len(prefix):]


class GPTText:
    def __init__(self, separator="", *, prefix=_Chunks):
        self.separator = separator
        self.sent = defaultdict(prefix)
        self.closed = set()
        self.last = None

    def write(self, position, text, *, full=False):
        """Position is (message order, content index). Check the prefix only at a snapshot."""
        if not isinstance(text, str):
            raise OutputConflict
        if full:
            if position in self.sent:
                text = self.sent[position].suffix(text)
            self.closed.add(position)
        elif position in self.closed:
            raise OutputConflict
        if not text:
            return ""
        if self.last is not None and position < self.last:
            raise OutputConflict   # a suffix here would have to precede text already on the wire
        self.sent[position].append(text)
        separate = self.last is not None and self.last[0] != position[0]
        self.last = position
        return (self.separator if separate else "") + text

    def finish(self, parts, *, message=None):
        """A complete item or response must account for all its delivered parts in order."""
        tail = []
        order = []
        for position, text in parts:
            tail.append(self.write(position, text, full=True))
            if text:
                order.append(position)
        if order != [p for p in self.sent if message is None or p[0] == message]:
            raise OutputConflict
        return "".join(tail)
