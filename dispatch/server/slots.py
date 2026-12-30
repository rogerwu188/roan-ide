"""工位 (slots). Pure rules, no database and no web framework, so they can be checked on their own.

- A slot is one place for one running order on one machine and one executor: every machine has
  SLOTS_DEFAULT per executor it has (an admin may change it per machine and executor). Claude Code and
  Codex are counted apart: an order takes a slot of the executor it runs on.
- The pool = the slots of every online machine's installed executors (an executor out of quota still
  counts, it just takes no new order).
- Every project has a reserve (保底, projects.reserved_slots, default 1). When a slot frees up, the orders
  of a project still under its reserve go first; then the others in queue order. Nothing running is ever
  stopped for it; above the reserve a project borrows whatever is free, without a cap.
"""
import hashlib
from typing import Iterable, Optional

from common import config

SLOTS_DEFAULT = 5          # per machine and executor
SLOTS_MAX = 50             # what an admin may set for one machine and executor
RESERVED_DEFAULT = 1       # a project's reserve unless an admin sets another
RESERVED_MAX = 999
# 补充2 第 4 条: the reserves the projects start with (set once, when the column is added)
INITIAL_RESERVED = {"roan": 18, "redalert": 10, "default": 7}
LONG_WAIT_S = 1800         # rule 7: an order waiting longer than this -> tell the admin
DISK_LOW_MB = config.DISK_DEFAULT_GIB * 1024
MEM_LOW_MB = 2 * 1024      # and less free memory than this
# a fixed colour per project (the same name always gets the same one); tell-apart colours, none of them grey
PALETTE = ("#4f46e5", "#0891b2", "#d97706", "#16a34a", "#db2777", "#7c3aed",
           "#0d9488", "#ea580c", "#2563eb", "#65a30d", "#c026d3", "#b45309")
OTHER_COLOR = "#a1a1aa"    # 项目负责人 view: a slot another project uses


def project_color(name: str) -> str:
    """The project's own colour: stable for its name (sha256, not Python's per-process hash)."""
    h = int(hashlib.sha256((name or "default").encode()).hexdigest()[:8], 16)
    return PALETTE[h % len(PALETTE)]


def under_reserve(project: str, running: dict, reserved: dict) -> bool:
    return running.get(project, 0) < reserved.get(project, RESERVED_DEFAULT)


def candidate_key(task: dict, running: dict, reserved: dict, default_project: str = "default") -> tuple:
    """The order queued tasks are offered to a free slot: a project still under its reserve first, then (as
    before an earlier change) priority and the time it was queued."""
    p = task.get("project") or default_project
    return (0 if under_reserve(p, running, reserved) else 1, task.get("priority") or 0, task.get("created_at") or "")


def order_candidates(tasks: Iterable[dict], running: dict, reserved: dict, default_project: str = "default") -> list:
    """running: project -> orders it runs now (every machine); reserved: project -> its reserve."""
    return sorted(tasks, key=lambda t: candidate_key(t, running, reserved, default_project))


def reserved_room(total: int, reserved_others: int) -> int:
    """How many reserve slots are still free to give one project."""
    return max(0, int(total) - int(reserved_others))


def check_reserved(value, total: int, reserved_others: int) -> Optional[dict]:
    """None when the new reserve fits; otherwise what the 409 says (with the room that is left)."""
    if value + reserved_others <= total:
        return None
    room = reserved_room(total, reserved_others)
    return {"error_code": "RESERVED_OVER_TOTAL", "available": room, "total": total, "reserved_others": reserved_others,
            "error_msg": f"预留工位总数不能超过 {total} 个。其他项目已预留 {reserved_others} 个，当前项目最多可预留 {room} 个。"}


def valid_count(value, top: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= top


def cells(slots: int, running: list, installed: bool, usable: bool, online: bool,
          unusable_why: Optional[str] = None) -> list:
    """The cells of one machine's one executor, as the 工位图 draws them. running: the orders on it now.
    busy (an order; may be more than slots: a slot count lowered under running orders, or an old worker
    that keeps its own concurrency) | idle (white) | na (hatched: not installed, or blocked) |
    off (the machine is offline: the whole row is grey). unusable_why: the blocked reason (旧调用不传: 额度用尽)."""
    out = [{"state": "busy", "task": t} for t in running]
    free = max(0, slots - len(running))
    state = "off" if not online else "na" if not installed or not usable else "idle"
    why = None if state in ("idle", "off") else ("未安装" if not installed else (unusable_why or "额度已用完"))
    out += [{"state": state, "why": why} for _ in range(free)]
    return out


def resource_warnings(mem_avail_mb: Optional[int], disk_free_mb: Optional[int],
                      disk_limit_mb: float = DISK_LOW_MB) -> list:
    """补充1 第 3 条: disk running low is shown amber; slots are never changed for it.
    memory is no longer a warning (it is only shown as a neutral free figure)."""
    w = []
    if isinstance(disk_free_mb, int) and disk_free_mb < disk_limit_mb:
        w.append("disk")
    return w


def in_pool(online: bool, state: str = "public") -> bool:
    """Only online public machines contribute capacity to project reserves."""
    return online and state == "public"


# ---- an earlier change (2026-12-15): memory counts when a machine takes an order. Before this only the slot count did, and
# 8 GB machines with 10 slots ran out of memory: the worker stalled, its lease lapsed (LEASE_EXPIRED) and the order
# started over elsewhere. A machine whose memory report is missing or stale is treated as before (slots only).
MEM_RESERVE_MB = 1536      # always left free on a machine (or MEM_RESERVE_PCT of it, whichever is larger)
MEM_RESERVE_PCT = 0.15
MEM_PER_TASK_MB = 512      # what one order is assumed to need while nothing better is known (a fresh Claude Code
                           # order measured 180-240 MB on 2026-12-15; heavy ones are caught by the worker's guard)
MEM_IDLE_MIN_MB = 1024     # a machine running nothing still takes one order unless it has less free than this
MEM_RAMP_S = 90            # an order younger than this has not grown yet: one MEM_PER_TASK_MB is held for it
MEM_REPORT_STALE_S = 120   # a memory report older than this is not used
# 2026-12-23 (示例工位, 7.5 GiB + 8 GiB swap: 7 orders, 443 MiB available, no heartbeat for an hour, then the OOM killer).
# A coding order's tests and type checks start minutes after the lease, so 90 s is too short for it: its estimate is
# held for 10 minutes, less what its process tree really uses. Only for a worker that reports that use; an order
# whose use is unknown keeps MEM_RAMP_S (else 5 settled orders on 示例工位 would again block 3.6 GB of free memory).
MEM_RAMP_CODING_S = 600
# Machines sold as 8 GB (Linux reports 7.5-7.8 GiB, a Mac exactly 8192 MiB).
MEM_SMALL_TOTAL_MB = 8192
# 2026-12-24 (Maintainer): these machines have swap and only 8 GB in all, so a coding order is refused only when less than
# 1 GiB is available (256 + 768). Below that light jobs still fit down to 768 MiB (256 + 512), which is also where
# worker/mempressure.py calls the machine critical: 示例工位 stopped answering for an hour at 443 MiB on 2026-12-23.
MEM_SMALL_MARGIN_MB = 256
# A coding order there: the CLI itself measured 110-190 MiB on 示例工位, the rest is for its tests.
MEM_SMALL_PER_ORDER_MB = 768
MEM_REQUEUE_MAX = 2        # MEM_PRESSURE stops that do not use up one of the order's attempts
# Stops that are not the order's fault re-queue it without using an attempt, but only this many times per
# reason: an agent that keeps getting SIGTERM (it kills its own process group, an OOM helper ends it on every
# machine) or a worker that keeps restarting must not hold an order in the queue forever. Past the limit the
# stop costs an attempt as usual, so max_attempts ends it.
FREE_REQUEUE_MAX = {"PROVIDER": 3, "CHANNEL_BUDGET": 20, "MEM_PRESSURE": MEM_REQUEUE_MAX, "AGENT_SIGTERM": 2, "WORKER_UPGRADE": 5, "WORKER_STOPPING": 5}


def free_requeue(code: str, stops: Iterable, limit: Optional[int] = None) -> bool:
    """True when this stop re-queues the order without using one of its attempts."""
    limit = FREE_REQUEUE_MAX.get(code, 0) if limit is None else limit
    return limit > 0 and sum(isinstance(s, dict) and s.get("reason") == code for s in stops) < limit


def mem_small(total_mb: Optional[int]) -> bool:
    return isinstance(total_mb, int) and 0 < total_mb <= MEM_SMALL_TOTAL_MB


def mem_hold_window(coding: bool, used_mb: Optional[int]) -> int:
    """Seconds from lease to expiry, shared by admission and its display estimate."""
    return MEM_RAMP_CODING_S if coding and used_mb is not None else MEM_RAMP_S


def mem_held(cost: int, age_s: Optional[float], coding: bool, used_mb: Optional[int]) -> int:
    """What is still held for a running order: its estimate less what it already uses (the machine's available figure
    shows that part), 0 once it uses more or is past its window. used_mb None: the worker does not say."""
    window = mem_hold_window(coding, used_mb)
    if age_s is None or age_s >= window:
        return 0
    return max(0, cost - (used_mb or 0))


def mem_reserve(total_mb: Optional[int]) -> int:
    """The memory kept free on a machine of this size."""
    if isinstance(total_mb, int) and total_mb > 0:
        return max(MEM_RESERVE_MB, int(total_mb * MEM_RESERVE_PCT))
    return MEM_RESERVE_MB


def mem_cap(total_mb: Optional[int]) -> Optional[int]:
    """How many orders a machine of this size runs at once at most (None: size not known, no cap). The slots an
    admin set still apply; the smaller of the two counts. 8 GB -> 13 (so the 10 default slots decide)."""
    if not isinstance(total_mb, int) or isinstance(total_mb, bool) or total_mb <= 0:
        return None
    return max(1, (total_mb - mem_reserve(total_mb)) // MEM_PER_TASK_MB)


def mem_admit(avail_mb: Optional[int], total_mb: Optional[int], fresh: bool, running: int,
              young: int = 0) -> tuple[bool, str]:
    """May this machine take one more order now, as far as memory goes? -> (yes, why not).
    - no fresh report: yes (as before memory counted)
    - running nothing: yes unless less than MEM_IDLE_MIN_MB is free
    - running something: the reserve, the new order and one MEM_PER_TASK_MB for each order that started less
      than MEM_RAMP_S ago (`young`: it has not grown yet, the free figure does not show it) must fit"""
    if not fresh or not isinstance(avail_mb, int) or isinstance(avail_mb, bool):
        return True, ""
    if running <= 0:
        if avail_mb < MEM_IDLE_MIN_MB:
            return False, f"only {avail_mb} MB free"
        return True, ""
    need = mem_reserve(total_mb) + MEM_PER_TASK_MB * (1 + max(0, young))
    if avail_mb < need:
        return False, f"{avail_mb} MB free, {need} MB needed"
    return True, ""
