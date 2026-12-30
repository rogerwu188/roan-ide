"""One at a time, first come first served, for a question that every worker asks and none is in a hurry about.

Whoever waits is only a future on the event loop, never a thread. Whoever waited WAIT_S is told LATER; its place is
kept (since), so when it asks again it goes before all that came after its first question: nobody is left out.
"""
import asyncio
import heapq
import itertools
import time

WAIT_S = 15.0       # a worker gives up reading after 40 s; the answer itself has to fit in as well
KEEP_S = 7200.0     # an older worker comes back only after its usual 30 minutes
LATER = object()


class Turns:
    def __init__(self, wait=WAIT_S, keep=KEEP_S):
        self.wait, self.keep = wait, keep
        self.busy = False
        self.queue = []
        self.since = {}
        self.order = itertools.count()

    async def run(self, key, work):
        at = time.monotonic()
        since = self.since.setdefault(key, at)
        if self.busy:
            turn = asyncio.get_running_loop().create_future()
            heapq.heappush(self.queue, (since, next(self.order), turn))
            try:
                await asyncio.wait({turn}, timeout=self.wait)
            except asyncio.CancelledError:
                if not turn.cancel():
                    self._next()    # it was given the turn in this very moment
                raise
            if turn.cancel():
                self.since = {k: v for k, v in self.since.items() if at - v < self.keep}
                return LATER
        self.busy = True
        self.since.pop(key, None)
        try:
            job = asyncio.get_running_loop().run_in_executor(None, work)
        except BaseException:
            self._next()
            raise
        # The turn ends with the work, even when the caller is gone before that.
        job.add_done_callback(lambda _: self._next())
        return await asyncio.shield(job)

    def _next(self):
        while self.queue:
            turn = heapq.heappop(self.queue)[2]
            if not turn.done():
                turn.set_result(None)
                return
        self.busy = False
