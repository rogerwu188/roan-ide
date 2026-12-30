"""Which code holds the server's event loop. Terminals asking for work, heartbeats and pages all wait for it.
One line in the log for each time it stood still for STALL_S or longer. It names places in the code, never contents."""
import asyncio
import sys
import threading
import time
from pathlib import Path
from typing import Optional

STALL_S = 0.5
TICK_S = 0.1
QUIET_S = 10.0      # at most one line in this time; the next one says how many were left out
ROOT = str(Path(__file__).resolve().parent.parent) + "/"


def places(frame, most=6) -> str:
    """Innermost first, only this program's own files: server/app.py:12:lease < server/app.py:7:route"""
    out = []
    while frame is not None and len(out) < most:
        name = frame.f_code.co_filename
        if name.startswith(ROOT) and "/site-packages/" not in name:
            out.append(f"{name[len(ROOT):]}:{frame.f_lineno}:{frame.f_code.co_name}")
        frame = frame.f_back
    return " < ".join(out) or "outside this program"


class LoopWatch:
    def __init__(self, log=None, stall=STALL_S, tick=TICK_S, quiet=QUIET_S):
        self.log = log or (lambda text: print(text, flush=True))
        self.stall, self.tick, self.quiet = stall, tick, quiet
        self.last = self.seen = 0.0
        self.where: Optional[str] = None
        self.said, self.left_out, self.handle = float("-inf"), 0, None
        self.stopped = threading.Event()

    def start(self):
        self.loop, self.ident = asyncio.get_running_loop(), threading.get_ident()
        self.last = time.monotonic()
        self._tick()
        threading.Thread(target=self._look, name="loop-watch", daemon=True).start()
        return self

    def stop(self):
        self.stopped.set()
        if self.handle:
            self.handle.cancel()

    def _tick(self):
        now = time.monotonic()
        gap, self.last = now - self.last, now
        where, self.where = self.where, None
        if gap >= self.stall:
            if now - self.said >= self.quiet:
                more = f" left_out={self.left_out}" if self.left_out else ""
                self.said, self.left_out = now, 0
                self.log(f"LOOP_STALL seconds={gap:.2f}{more} at={where or 'unknown'}")
            else:
                self.left_out += 1
        if not self.stopped.is_set():
            self.handle = self.loop.call_later(self.tick, self._tick)

    def _look(self):
        while not self.stopped.wait(self.tick):
            last = self.last
            if time.monotonic() - last >= self.stall and self.seen != last:
                self.seen = last
                self.where = places(sys._current_frames().get(self.ident))
