"""Why the previous worker process ended (2026-12-18, 示例工位: systemd counted 33 automatic restarts).

The unit runs with Restart=always, so systemd's restart counter (NRestarts) also counts every graceful exit the
worker makes to load new code (idle upgrade), and every stop. It cannot tell those from a crash. The worker
therefore notes its own way out, and the next start tells the server which kind of restart it was:

  upgrade  the worker stopped itself to run new code (normal)
  stop     SIGTERM / SIGINT (systemctl stop / restart, launchd unload, Ctrl-C) (normal)
  crash    an exception ended the worker (the error type and a short message are kept), or the previous process
           left no note at all (kill -9, OOM kill, power loss, the interpreter died)
  first    no earlier run of this worker on this machine is known

Files (in the worker's state directory, one pair per worker name): run-<name>.json while it runs,
exit-<name>.json once it has ended. Nothing in them is secret (no command lines, no environment).
"""
import json
import os
import re
import time
from pathlib import Path
from typing import Optional

UPGRADE, STOP, CRASH, FIRST = "upgrade", "stop", "crash", "first"
REASONS = (UPGRADE, STOP, CRASH, FIRST)
ERROR_MAX = 200


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name or "worker")[:64]


def _paths(state_dir: Path, name: str) -> tuple:
    n = _safe(name)
    return Path(state_dir) / f"run-{n}.json", Path(state_dir) / f"exit-{n}.json"


def _load(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def _iso(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else time.time()))


def started(state_dir: Path, name: str) -> dict:
    """At start: -> {"reason", "exit_at", "error"} for the previous run, and mark this run as running."""
    run_file, exit_file = _paths(state_dir, name)
    note, running = _load(exit_file), _load(run_file)
    if note and note.get("reason") in (UPGRADE, STOP, CRASH):
        out = {"reason": note["reason"], "exit_at": note.get("at"), "error": note.get("error")}
    elif running is not None or run_file.exists():
        # The previous process was running and left no way-out note: it was killed or died.
        out = {"reason": CRASH, "exit_at": None, "error": "no exit note (killed or died)"}
    else:
        out = {"reason": FIRST, "exit_at": None, "error": None}
    try:
        exit_file.unlink(missing_ok=True)
        _write(run_file, {"pid": os.getpid(), "at": _iso()})
    except OSError:
        pass
    return out


def ended(state_dir: Path, name: str, reason: str, error: Optional[BaseException] = None) -> None:
    """On the way out: note why (never raises)."""
    run_file, exit_file = _paths(state_dir, name)
    data = {"reason": reason if reason in (UPGRADE, STOP, CRASH) else CRASH, "at": _iso(), "pid": os.getpid()}
    if error is not None:
        data["error"] = f"{type(error).__name__}: {str(error)[:ERROR_MAX]}"[:ERROR_MAX]
    try:
        _write(exit_file, data)
        run_file.unlink(missing_ok=True)
    except OSError:
        pass
