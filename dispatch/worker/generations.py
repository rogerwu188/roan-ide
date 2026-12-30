"""Where each generation of the worker keeps its own records, and how many there may be.

A generation is one worker process under the ar.py supervisor. Slot 0 is the original place (the state directory
itself), slot 1 its .handover/, slot n .handover-n/. A slot is taken by one live process at a time.
Its presence in a runtime also tells the supervisor that this version knows slots beyond 1.
"""
import re
from pathlib import Path

from common import config

CAP = 4           # 1 new + 3 old
MODULE = "worker/generations.py"
_NAME = re.compile(r"\.handover(?:-([1-9][0-9]*))?")


def cap():
    """Most generations at once (AGENT_RUNTIME_UPGRADE_GENERATIONS). Fewer than two could never upgrade a busy worker."""
    try:
        return max(2, int(config.get("AGENT_RUNTIME_UPGRADE_GENERATIONS") or CAP))
    except (TypeError, ValueError):
        return CAP


def directory(state_dir: Path, slot: int) -> Path:
    return state_dir if not slot else state_dir / (".handover" if slot == 1 else f".handover-{slot}")


def existing(state_dir: Path) -> list[int]:
    """Slot 0 and every other slot which has ever been used here."""
    found = {0}
    try:
        for path in state_dir.iterdir():
            m = _NAME.fullmatch(path.name)
            slot = int(m[1] or 1) if m else 0
            if slot and directory(state_dir, slot).name == path.name and path.is_dir():
                found.add(slot)
    except OSError:
        pass
    return sorted(found)
