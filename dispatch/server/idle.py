"""an earlier change (2026-12-18): no-progress stops, server side (no web framework here, so it is tested on its own).

- A task stopped for NO_PROGRESS and run again waits twice as long before the next NO_PROGRESS: the limit is
  the task's own (or the default) doubled for every earlier NO_PROGRESS stop, capped at
  AGENT_RUNTIME_IDLE_TIMEOUT_MAX (default 3600 s; a task whose own limit is already higher keeps its own).
- The worker sends the process it saw working last (name, command line already cut and redacted) in the
  result; it goes into the stop record, cut again, with no other field.
"""
import json
from typing import Optional

from common import config

IDLE_TIMEOUT_MAX_DEFAULT = 3600


def idle_max() -> int:
    try:
        return max(0, int(config.get("AGENT_RUNTIME_IDLE_TIMEOUT_MAX") or IDLE_TIMEOUT_MAX_DEFAULT))
    except ValueError:
        return IDLE_TIMEOUT_MAX_DEFAULT


def _stops(stops) -> list:
    if isinstance(stops, str):
        try:
            stops = json.loads(stops) if stops else []
        except ValueError:
            return []
    return stops if isinstance(stops, list) else []


def no_progress_stops(stops) -> int:
    return sum(1 for s in _stops(stops) if isinstance(s, dict) and s.get("reason") == "NO_PROGRESS")


def idle_limit(base: int, stops, cap: Optional[int] = None) -> int:
    """The no-progress limit for the next attempt; 0 stays 0 (no limit)."""
    if not base:
        return 0
    n = no_progress_stops(stops)
    if not n:
        return base
    cap = max(base, idle_max() if cap is None else cap)
    return min(cap, base << min(n, 32))


def last_process(result) -> Optional[dict]:
    """{name, cmdline[, pid, cpu_s]} from a worker's result (JSON text or dict), else None."""
    try:
        data = json.loads(result) if isinstance(result, str) else result
        lp = data.get("last_process") if isinstance(data, dict) else None
    except ValueError:
        return None
    if not isinstance(lp, dict) or not lp.get("name"):
        return None
    out = {"name": str(lp["name"])[:64], "cmdline": str(lp.get("cmdline") or "")[:200]}
    for k in ("pid", "cpu_s"):
        if isinstance(lp.get(k), (int, float)) and not isinstance(lp.get(k), bool):
            out[k] = lp[k]
    return out
