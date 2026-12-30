"""Threads for the worker's blocking calls. A disk, a Git command or an external volume that never answers keeps its
thread for good (a system call in the kernel cannot be interrupted). What must go on meanwhile never waits for such a
thread: heartbeats, renewals, name lookups, the way out.

asyncio's own pool has min(32, CPUs + 4) threads, 8 on a 4-core machine, for everything: checkouts, samples, cleanup and
also the DNS lookup of every new connection. Eight stuck calls stopped all of it, and Python waits for them at exit."""
import asyncio
import errno
import os
import socket
import threading
import time
from collections import deque
from concurrent import futures

from common import machine

WORK = 256          # at once; a thread exists only while it is needed
NAMES = 32          # name lookups end by themselves, after the resolver's own limits
CONTROL = 16
IDLE_S = 30         # a thread without work goes
EXIT_S = 5          # the way out waits this long for calls in progress
READING_S = 3       # a heartbeat waits this long for one reading of this machine
KEEP_S = 60         # and otherwise sends the last one, up to this age
LOOK_S = 0.2        # a look at the disk from the event loop itself


class Threads(futures.ThreadPoolExecutor):
    """A ThreadPoolExecutor whose threads leave when idle and never hold up the end of the process."""

    def __init__(self, limit, name):
        super().__init__(max_workers=limit, thread_name_prefix=name)
        self.name, self.jobs, self.free = name, deque(), 0
        self.changed = threading.Condition()

    def submit(self, fn, /, *args, **kwargs):
        future = futures.Future()
        job = (future, fn, args, kwargs)
        with self.changed:
            if self._shutdown:
                raise RuntimeError("cannot schedule new futures after shutdown")
            self.jobs.append(job)
            if self.free >= len(self.jobs):
                self.changed.notify()
            elif len(self._threads) < self._max_workers:
                thread = threading.Thread(target=self._work, name=self.name, daemon=True)
                self._threads.add(thread)
                try:
                    thread.start()
                except RuntimeError:          # no more threads on this machine: one of ours takes it later
                    self._threads.discard(thread)
                    if not self._threads:
                        self.jobs.remove(job)
                        raise
        return future

    def _work(self):
        while True:
            with self.changed:
                if not self.jobs:
                    self.free += 1
                    self.changed.wait_for(lambda: self.jobs or self._shutdown, IDLE_S)
                    self.free -= 1
                if not self.jobs:
                    self._threads.discard(threading.current_thread())
                    return
                future, fn, args, kwargs = self.jobs.popleft()
            if future.set_running_or_notify_cancel():
                try:
                    result = fn(*args, **kwargs)
                except BaseException as exc:
                    future.set_exception(exc)
                    exc = None
                else:
                    future.set_result(result)
                    result = None
            future = fn = args = kwargs = None      # nothing of a finished call is kept while waiting for the next

    def shutdown(self, wait=True, *, cancel_futures=False):
        with self.changed:
            self._shutdown = True
            dropped = list(self.jobs) if cancel_futures else []
            if cancel_futures:
                self.jobs.clear()
            self.changed.notify_all()
            running = list(self._threads)
        for job in dropped:
            job[0].cancel()
        until = time.monotonic() + EXIT_S
        for thread in running if wait else ():
            if thread is not threading.current_thread():
                thread.join(max(0, until - time.monotonic()))


control = Threads(CONTROL, "control")


def install(loop):
    """For the loop of a worker process: enough threads for the blocking calls, and name lookups in threads of their own."""
    names = Threads(NAMES, "names")

    async def getaddrinfo(host, port, *, family=0, type=0, proto=0, flags=0):
        return await loop.run_in_executor(names, socket.getaddrinfo, host, port, family, type, proto, flags)

    loop.set_default_executor(Threads(WORK, "work"))
    loop.getaddrinfo = getaddrinfo


class Reading:
    """One kind of reading a heartbeat carries. At most one thread is ever inside it: when it does not come back, the
    last value is used for a while, then TimeoutError, and no further thread is spent on it."""

    def __init__(self):
        self.job = self.value = None
        self.at = float("-inf")

    async def get(self, fn, *args, wait=None):
        if self.job is None or self.job.done():
            self.job = asyncio.get_running_loop().run_in_executor(control, fn, *args)
            self.job.add_done_callback(self._done)
        job = self.job
        await asyncio.wait({job}, timeout=READING_S if wait is None else wait)
        if job.done():
            return job.result()
        if time.monotonic() - self.at < KEEP_S:
            return self.value
        raise asyncio.TimeoutError(getattr(fn, "__name__", "reading"))

    def _done(self, job):
        if not job.cancelled() and job.exception() is None:
            self.value, self.at = job.result(), time.monotonic()


_looks: dict = {}       # path -> the call that did not come back in time


def disk_usage(path):
    """machine.disk_usage for the event loop: a volume that does not answer costs it LOOK_S once, then nothing."""
    key = os.fspath(path)
    job = _looks.get(key)
    if job is not None and job.done():
        del _looks[key]
        job = None
    if job is None:
        job = control.submit(machine.disk_usage, path)
        try:
            return job.result(LOOK_S)
        except futures.TimeoutError:
            _looks[key] = job
    raise OSError(errno.ETIMEDOUT, "the volume does not answer")


def leave(seconds, code=0):
    """The worker is done. Whatever still hangs (a call on a dead disk, a task waiting for it) ends with the process."""
    def end():
        time.sleep(seconds)
        try:
            os.write(1, f"stopped with calls that did not come back after {seconds} s\n".encode())
        finally:
            os._exit(code)

    threading.Thread(target=end, name="leave", daemon=True).start()
