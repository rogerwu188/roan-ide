"""Event-loop stall watchdog: a daemon thread that notices when the event loop stops ticking.

Beat uses this single clock for admission, diagnostics and publishing leases to the isolated heartbeat.
The diagnostic thread checks how long ago the worker's event loop ran its callback.
After STALL_SECONDS it writes the thread's stack (sys._current_frames) to the log, at most once per STACK_EVERY seconds, and when the loop ticks again it logs how long the stall was.
The longest stall of the last hour travels with the heartbeat as loop_stall_max_s (old servers ignore it).
"""
import sys
import threading
import time
import traceback
from collections import deque

TICK_SECONDS = 0.25
CHECK_SECONDS = 1.0
STALL_SECONDS = 5.0
STACK_EVERY = 60.0
HOUR = 3600.0


class LoopWatchdog:
    def __init__(self, log, loop=None, *, stall_seconds=STALL_SECONDS, check_seconds=CHECK_SECONDS,
                 stack_every=STACK_EVERY, hour=HOUR, tick_seconds=TICK_SECONDS):
        self.log = log
        self.loop = loop
        self.stall_seconds = stall_seconds
        self.check_seconds = check_seconds
        self.stack_every = stack_every
        self.hour = hour
        self.tick_seconds = tick_seconds
        self.last_tick = time.monotonic()
        self.stalls: deque = deque()        # (ended_at, seconds) of the stalls that ended
        self._stack_at = float("-inf")
        self._stop = threading.Event()
        self._thread = None
        self._handle = None
        self.main_thread = threading.main_thread().ident

    def start(self):
        if self.loop is None:
            import asyncio
            self.loop = asyncio.get_running_loop()
        self.main_thread = threading.get_ident()
        self.last_tick = time.monotonic()
        self.tick()
        self._thread = threading.Thread(target=self._run, name="loop-watchdog", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                handle.cancel()
            except Exception:
                pass

    def _arm(self):
        if self._stop.is_set():
            return
        try:
            self._handle = self.loop.call_later(self.tick_seconds, self.tick)
        except RuntimeError:                # loop closed
            return

    def tick(self):
        # Only the loop updates the timestamp and the history. A gap still counts if the
        # diagnostic thread was also suspended or could not acquire the GIL.
        now = time.monotonic()
        duration = now - self.last_tick
        self.last_tick = now
        self._arm()
        if duration >= self.stall_seconds:
            self.stalls.append((now, duration))
            self._prune(now)
            self.log(f"event loop resumed after {duration:.1f}s")

    def _prune(self, now):
        while self.stalls and now - self.stalls[0][0] > self.hour:
            self.stalls.popleft()

    def max_stall(self) -> float:
        """Longest stall that ended in the last hour; an ongoing stall counts as long as it has lasted."""
        now = time.monotonic()
        self._prune(now)
        best = max((d for _, d in self.stalls), default=0.0)
        if now - self.last_tick >= self.stall_seconds:
            best = max(best, now - self.last_tick)
        return best

    def _run(self):
        while not self._stop.wait(self.check_seconds):
            now = time.monotonic()
            gap = now - self.last_tick
            if gap < self.stall_seconds:
                continue
            if now - self._stack_at < self.stack_every:
                continue
            self._stack_at = now
            frame = sys._current_frames().get(self.main_thread)
            # Locations only. Never read source from a stalled drive or log arguments and literals.
            stack = "\n".join(reversed([
                f"  {f.f_code.co_filename}:{line} in {f.f_code.co_name}"
                for f, line in traceback.walk_stack(frame)
            ])) if frame is not None else "(no frame)"
            del frame
            self.log(f"event loop stalled for {gap:.1f}s; main thread stack:\n{stack.rstrip()}")
