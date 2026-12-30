"""The red line triggers alerts. The larger target only guides a sweep in progress."""
from pathlib import PurePosixPath

from common import config

GB = 1 << 30
RED_LINE = config.DISK_DEFAULT_GIB * GB
MIN_FREE = 20 * GB
PERCENT = 15


def below_red_line(free):
    return free < RED_LINE


def target(total):
    return max(MIN_FREE, (total * PERCENT + 99) // 100)


def update(report, total, free):
    goal = target(total)
    reached = next((s["level"] for s in report["stages"] if s["free_bytes"] >= goal), None)
    report.update(total_bytes=total, free_bytes=free, target_bytes=goal, goal_met=free >= goal,
                  reached_level=reached, below_red_line=below_red_line(free))
    deep = report.get("deep")
    if not deep or not deep.get("id"):
        return
    deep.update(total_bytes=total, free_bytes=free)
    rows = deep["needs_confirm"]
    rows.sort(key=lambda r: -(r.get("bytes") or 0))
    # A listed file inside a listed directory is not additional space. Snapshot size is unknown.
    sizes = {PurePosixPath(r["path"]): r["bytes"] for r in rows
             if r.get("bytes") and r["path"] != "/" and not r.get("other_volume") and not r.get("inspect_only")}
    estimated = sum(n for p, n in sizes.items() if not any(parent in sizes for parent in p.parents))
    report["estimated_free_bytes"] = min(total, free + estimated)
