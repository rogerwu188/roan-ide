"""Per-machine heavy-order limit: fixed adaptive rule from stable hardware totals (2026-12-19).

Only stable facts of a machine are read here: its total memory (`mem_total_mb`), the total capacity of the
disk holding the work directories (`disk_total_mb`), and its configured 工位 count (host-level slots, counted
once per host no matter how many worker processes run there). Current free memory / free disk, disk or
memory warnings, running orders and load are NEVER inputs: they must not change which orders a machine takes
or move anything.

Rule (fixed initial policy, explainable; NOT a claim of measured per-order cost):

    value = min( 8,                                      # ceiling on one machine
                 slot_total,                            # physical 工位 of the machine (union over its workers)
                 max(1, mem_total_mb  // 2560),         # one heavy place per 2.5 GiB (2560 MB) of total memory
                 max(1, disk_total_mb // 32768) )       # one heavy place per 32 GiB (32768 MB) of total disk

Tier rationale:
- The existing common machines (about 7.5-8 GiB memory, 116-233 GiB disk) default to 3 concurrent orders.
  2.5 GiB of total memory per heavy place gives those machines 3 places (7686 MB -> 3; 8192 MB -> 3), while the
  32 GiB disk tier gives 3-7 places so it does not push them to 1 (118554 MB -> 3; 233752 MB -> 7). The lower
  of the two bounds wins, so the common machines keep their default concurrency of 3 when they have 10 工位.
- Floor division (向下取整) and at least 1 place for any known non-zero hardware total: a smaller machine still
  gets one heavy place (unless its 工位 density is 0), and a larger machine grows in whole tiers only.
- Never more than the machine's configured 工位: a heavy order also takes a 工位, so a physical limit smaller
  than the hardware tiers wins. If an admin configured 0 工位 the result is 0.
- A ceiling of 8 keeps even very large machines conservative; an admin can still override any machine.
- These constants are an initial fixed policy chosen from the common machine shape; they are not measured
  per-order resource usage.

A machine that is missing either total (an older worker, an offline/unknown machine, a machine that never
reported hardware) does NOT get a new number: the caller falls back to the original effective default
(the global default in force before this rule, 3 unless configured). `auto_limit` returns None in that case.
Explicit settings (global manual or per-machine override, including 0) take priority in the caller.
"""
from typing import Optional

MEM_MB_PER_SLOT = 2560       # 2.5 GiB (2560 MB) of total memory per heavy place
DISK_MB_PER_SLOT = 32768     # 32 GiB (32768 MB) of total disk per heavy place
CEILING = 8                  # conservative ceiling for a single machine
RULE = ("min(8, 工位总数, max(1, 内存总量MB // 2560), max(1, 磁盘总容量MB // 32768))")
RULE_ZH = "根据终端的内存、磁盘总容量和工位数计算，最多 8 个。总容量未知时使用默认值。"


def valid_total(value) -> bool:
    """A positive integer MB total (bool is not a number here)."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def valid_slots(value) -> bool:
    """A known host 工位 count (0 is valid: the admin configured no slots)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def formula(rules):
    return (f"min({rules['ceiling']}, 工位总数, max(1, 内存总量MB // {rules['mem_mb_per_slot']}), "
            f"max(1, 磁盘总容量MB // {rules['disk_mb_per_slot']}))")


def auto_limit(mem_total_mb, disk_total_mb, slot_total, rules=None) -> Optional[dict]:
    """The fixed rule above, with its working shown; None when a stable input is missing."""
    if not (valid_total(mem_total_mb) and valid_total(disk_total_mb) and valid_slots(slot_total)):
        return None
    rules = rules or {"mem_mb_per_slot": MEM_MB_PER_SLOT, "disk_mb_per_slot": DISK_MB_PER_SLOT,
                      "ceiling": CEILING}
    ceiling = rules["ceiling"]
    mem_slots = max(1, mem_total_mb // rules["mem_mb_per_slot"])
    disk_slots = max(1, disk_total_mb // rules["disk_mb_per_slot"])
    bounds = {"工位": slot_total, "内存": mem_slots, "磁盘": disk_slots, "封顶": ceiling}
    limit_by = min(bounds, key=lambda key: bounds[key])
    value = min(ceiling, slot_total, mem_slots, disk_slots)
    return {"value": value, "rule": formula(rules), "limit_by": limit_by,
            "mem_total_mb": mem_total_mb, "disk_total_mb": disk_total_mb, "slot_total": slot_total,
            "mem_slots": mem_slots, "disk_slots": disk_slots, "ceiling": ceiling}
