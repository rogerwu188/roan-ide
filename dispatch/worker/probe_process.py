"""Bounded probes. Only groups created here can be signalled, never a task's process."""
import asyncio
import json
import os
import signal
import sys
from pathlib import Path

from worker import children
from worker.procstate import group_alive as _alive

# A blocked filesystem syscall can outlive SIGKILL. Never replace a probe while its
# group still exists (including a CLI child whose wrapper has already exited).
_groups = {}


def _kill_owned(proc):
    if proc.returncode is not None:
        try:
            os.getpgid(proc.pid)
            return  # PID reused
        except ProcessLookupError:
            pass  # the group can outlive the leader
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


async def run(key, module, args, timeout):
    """Child emits JSON lines containing progress markers, then one final result.
    None means another probe owns this slot. A skipped test isn't a second timeout."""
    if key in _groups:
        prior = _groups[key]
        if prior is None or prior.returncode is None or _alive(prior.pid):
            return None
    _groups[key] = None
    proc = None
    state = {}
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-m", module, *args, cwd=Path(__file__).absolute().parent.parent,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True, limit=4 << 20)
        _groups[key] = proc

        async def collect():
            async for line in proc.stdout:
                state.update(json.loads(line))
            if await proc.wait() != 0 or "result" not in state:
                raise RuntimeError("probe failed")
            return state["result"]

        try:
            return await asyncio.wait_for(collect(), timeout)
        except asyncio.TimeoutError:
            return {"health": "timeout", "health_reason": f"{timeout:g} 秒无响应",
                    "output_seen": bool(state.get("output_seen")), "volume": state.get("volume")}
    finally:
        if proc is None:
            _groups.pop(key, None)
        else:
            # A pipe inherited by a descendant can keep wait() blocked after
            # the leader exits. Never wait indefinitely, even during shutdown.
            if proc.returncode is None or _alive(proc.pid):
                _kill_owned(proc)
                try:
                    await asyncio.wait_for(proc.wait(), 0.3)
                except asyncio.TimeoutError:
                    pass
            if proc.returncode is not None:
                children.release(proc)
                if not _alive(proc.pid):
                    _groups.pop(key, None)
