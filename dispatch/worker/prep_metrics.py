"""Numeric diagnostics for a slow local Git batch. Never collect argv, filenames, or object IDs."""
import os
import subprocess
import sys
import time
from pathlib import Path


def _sample(pid):
    proc = Path("/proc") / str(pid)
    sample = {}
    try:
        # stat's comm field can contain spaces and parentheses. The tail starts at field 3.
        fields = (proc / "stat").read_bytes().rsplit(b") ", 1)[1].split()
        ticks = os.sysconf("SC_CLK_TCK")
        sample["cpu_ms"] = (int(fields[11]) + int(fields[12])) * 1000 // ticks
        sample["major_faults"] = int(fields[9])
        if len(fields) > 39:
            sample["blkio_delay_ms"] = int(fields[39]) * 1000 // ticks
    except (OSError, ValueError, IndexError):
        pass
    try:
        for row in (proc / "io").read_bytes().splitlines():
            if row.startswith(b"read_bytes:"):
                sample["read_bytes"] = int(row.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return sample


def wait_batch(process, timeout, record):
    """Keep the original deadline. The last live sample is a lower bound, not a final reading."""
    start = time.monotonic()
    deadline = start + timeout
    try:
        if sys.platform != "linux":
            return process.wait(timeout=timeout)
        while True:
            left = deadline - time.monotonic()
            try:
                return process.wait(timeout=min(1, left))
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    raise
                sample = _sample(process.pid)
                if sample:
                    sample["at_ms"] = round((time.monotonic() - start) * 1000)
                    record["last_sample"] = sample
    finally:
        record["git_wait_ms"] = round((time.monotonic() - start) * 1000)
