"""Which station still holds the session that made a caller's tool calls (worker/entry_tools.py `Waiting`).

Memory only, and only to save work: with no entry here, or none left on the station, the next request is answered
from the full history it brings. An entry has a fingerprint of the history, never the history."""
import hashlib
import json
import time

from common.entry_tools import BILLING

TTL_S = 590         # the station forgets after 600
MOST = 4000


def split(messages):
    """(how many messages came before the calls, the calls' ids, where their results start); None without results."""
    end = len(messages)
    while end and messages[end - 1]["role"] != "assistant":
        end -= 1
    start, ids = end, []
    while start and messages[start - 1]["role"] == "assistant":
        start -= 1
        ids += [c["id"] for c in messages[start].get("tool_calls", ())]
    if ids and end < len(messages) and messages[end]["role"] == "tool":
        return start, frozenset(ids), end


def fingerprint(messages, tools, effort):
    """Another history, tool list, choice or effort is another session."""
    h = hashlib.sha256()
    rows = [dict(m, content=BILLING.sub("", m["content"])) if m["role"] == "system" else m for m in messages]
    for part in (rows, list(tools.items.values()), tools.choice, tools.parallel is not False, effort):
        h.update(json.dumps(part, sort_keys=True, default=str).encode(errors="surrogatepass") + b"\0")
    return h.digest()


class Session:
    def __init__(self, job, ids, print_):
        self.id, self.ids, self.print = job.id, ids, print_
        self.key = job.entry_key["id"]
        self.place = job.worker_id, job.adapter, job.model, job.access_account
        self.at = time.monotonic()


class Sessions:
    def __init__(self):
        self.held = {}      # the request that made the calls -> Session

    def clear(self):
        self.held.clear()

    def add(self, job, ids):
        now = time.monotonic()
        for rid in [r for r, x in self.held.items() if now - x.at > TTL_S]:
            del self.held[rid]
        while len(self.held) >= MOST:
            del self.held[next(iter(self.held))]
        self.held[job.id] = Session(job, frozenset(ids), fingerprint(job.messages, job.tools, job.effort))

    def find(self, job):
        """(Session, the index of the first result) for a request that answers exactly the calls of one session."""
        if not (cut := split(job.messages)):
            return None
        start, ids, results = cut
        mine = [x for x in self.held.values() if x.ids == ids and x.key == job.entry_key["id"]
                and time.monotonic() - x.at <= TTL_S]
        if mine:
            seen = fingerprint(job.messages[:start], job.tools, job.effort)
            return next(((x, results) for x in reversed(mine) if x.print == seen), None)

    def use(self, found, place):
        """The lease's `resume`, once: a repeated request starts over from its history."""
        x, results = found
        if x.place == place and self.held.pop(x.id, None):
            return {"session": x.id, "from": results}
