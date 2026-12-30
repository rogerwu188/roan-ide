"""Per-executor startup evidence. A slow turn after the first byte never counts."""
import os
import time

from common.executors import startup_blocked
from worker import mempressure, resguard


def silent_seconds(adapter):
    proc = getattr(adapter, "proc", None)
    started = getattr(adapter, "started_monotonic", None)
    if started is None or proc is None or proc.returncode is not None or getattr(adapter, "output_seen", False):
        return 0
    return max(0, int(time.monotonic() - started))


def pressure(worker):
    if (getattr(worker, "mem", {}).get("level") in (mempressure.TIGHT, mempressure.CRITICAL)
            or {resguard.LOW_MEM, resguard.SWAP_FULL}.intersection(getattr(worker, "guard_codes", ()))):
        return True
    try:
        if os.getloadavg()[0] >= (os.cpu_count() or 1):
            return True
    except (AttributeError, OSError):
        pass
    # The optional memory guard may be disabled. Read pressure without activating it.
    return mempressure.read_level()["level"] != mempressure.OK


def observe(worker, name, result, busy):
    """Return the evidence for this probe. Recovery needs an actual answer."""
    blocked = worker.__dict__.setdefault("startup_blocked", set())
    streaks = worker.__dict__.setdefault("startup_timeouts", {})
    timeout = result["health"] == "timeout"
    if timeout and busy:
        result = {"health": "timeout", "resource_pressure": True, "health_reason": "机器繁忙或内存紧张，自检超时"}
        timeout = False
    streaks[name] = min(2, streaks.get(name, 0) + 1) if timeout else 0
    if timeout:
        silent = max((silent_seconds(a) for a in worker.live_adapters.values()
                      if getattr(a, "name", None) == name), default=0)
        result = dict(result, timeout_streak=streaks[name], startup_silent_s=silent)
        if startup_blocked(streaks[name], silent):
            blocked.add(name)
    elif result["health"] in ("ok", "auth", "quota", "missing", "model"):
        blocked.discard(name)
    return result
