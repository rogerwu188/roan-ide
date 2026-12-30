"""Run from repo root with python -m tests.audit_benchmark or PYTHONPATH=. python tests/audit_benchmark.py."""
import resource
import statistics
import tempfile
import time
from pathlib import Path

from common import audit_log
from server import app, audit


def run():
    with tempfile.TemporaryDirectory() as folder:
        db = app.DB(str(Path(folder) / "audit.db"))
        try:
            with db.conn.transaction():
                for n in range(100_000):
                    who = (f"member{n%100}@example.org", "member", "192.0.2.101", "ide")
                    audit_log.append(db.conn, "task.dispatch", f"t_{n:016x}", who=who,
                                     after={"dispatcher": who[0], "project": "demo", "terminal": "test:one",
                                            "account": "subscription", "branch": "ar/demo", "commit": "ad756b2",
                                            "start": "2026-12-27T10:04:00Z", "end": "2026-12-27T10:20:00Z"})
            for filters in ({}, {"actor": "member42@", "action": "task.dispatch"}, {"object": "no match"}):
                samples = []
                for _ in range(7):
                    start = time.perf_counter()
                    audit.listing(db, audit.filters(**filters))
                    samples.append(time.perf_counter() - start)
                print(filters, "median 50 rows ms", round(1000 * statistics.median(samples), 2), flush=True)
            for fmt in ("csv", "json"):
                start = time.perf_counter()
                size = sum(len(chunk) for chunk in audit.export(db, audit.filters(), fmt, 100001))
                print(fmt, "bytes", size, "seconds", round(time.perf_counter() - start, 3), flush=True)
            with db.conn.reading() as reader:
                start = time.perf_counter()
                assert audit_log.verify(reader)["checked"] == 100_000
                print("verify seconds", round(time.perf_counter() - start, 3))
            print("peak RSS KiB", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        finally:
            db.conn.close()


if __name__ == "__main__":
    run()
