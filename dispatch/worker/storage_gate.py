"""One answer per worker to "does the attachment storage work?", shared by every upload it makes.

The first upload that finds the storage gone closes the gate: the other files, and the other tasks, do not wait for
it again but go to the background retry. That one tries again after 30 seconds, doubling up to an hour, one attempt
for the whole worker. A single delivered file opens the gate."""
import threading
import time

DOWN = "附件存储连接异常"
FIRST, LONGEST = 30, 3600


class Gate:
    def __init__(self):
        self.lock = threading.Lock()
        self.failures, self.until, self.proven = 0, 0.0, False

    def failed(self):
        with self.lock:
            now = time.monotonic()
            self.proven = False
            if self.failures and now < self.until:
                return   # uploads that were already under way: the same outage, not another attempt
            self.failures += 1
            self.until = now + min(LONGEST, FIRST * 2 ** min(7, self.failures - 1))

    def ok(self):
        with self.lock:
            self.failures, self.until, self.proven = 0, 0.0, True

    def blocked(self):
        with self.lock:
            return bool(self.failures) and time.monotonic() < self.until


def of(worker) -> Gate:
    return worker.__dict__.setdefault("_storage_gate", Gate())
