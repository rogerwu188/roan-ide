"""PIN-RELEASE: background patrol that lets a pinned coding order move on.

Wakes on admission changes and every 15 s while candidates exist. It never runs on the lease path.
Strict pins (default for everything except coding orders with a repository, or pin_strict=true)
are never released here. A released pin keeps the original machine (pin_original), the OS family
of that machine (pin_os) and, when another machine takes the order, says so in the timeline.
"""
import asyncio
import json
import re

INTERVAL = 15
OFFLINE_WAIT = 120          # offline longer than 2 minutes
BUSY_WAIT = 120             # pinned machine full and the order waited longer than 2 minutes
RAN_PUBLISHED_WAIT = 120    # ran there, has a published checkpoint / delivery branch: 2 minutes
RAN_NO_SAVE_WAIT = 600      # ran there without any savepoint: 10 minutes
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def strict_default(task: dict) -> bool:
    """Explicit pin_strict wins. Otherwise coding orders with a repository are lenient; others strict."""
    explicit = task.get("pin_strict")
    if explicit is not None:
        return bool(explicit)
    return not (task.get("task_type") == "coding" and (task.get("repo") or "").strip())


def _stops(task: dict) -> list:
    try:
        value = json.loads(task.get("stops") or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def has_savepoint(s, task: dict) -> bool:
    """A pushed checkpoint in stops, or a delivery branch that already exists."""
    for stop in reversed(_stops(task)):
        if not isinstance(stop, dict) or stop.get("published") is not True:
            continue
        sha = stop.get("commit_sha")
        if isinstance(sha, str) and SHA_RE.fullmatch(sha):
            return True
        if stop.get("published_branch"):
            return True
    try:
        if s.continuation.published(s, task):
            return True
    except Exception:
        pass
    for row in s.db.all("""SELECT payload FROM events WHERE task_id=? AND kind='push'
                           ORDER BY id DESC LIMIT 5""", task["id"]):
        try:
            data = json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        push = data.get("push") if isinstance(data.get("push"), dict) else data
        if (isinstance(push, dict) and push.get("pushed") is True and not push.get("error")
                and not push.get("skipped") and isinstance(push.get("branch"), str)
                and s.code_delivery.allowed(task, push["branch"])):
            return True
    return False


def ran_on_pin(task: dict, pin: str) -> bool:
    if task.get("first_lease_at"):
        return True
    return any(isinstance(stop, dict) and stop.get("worker_id") == pin for stop in _stops(task))


def _worker(s, wid: str):
    return s.db.one("""SELECT w.*, (SELECT os FROM machine_info WHERE host=w.host) AS machine_os
                       FROM workers w WHERE w.id=?""", wid)


def _host(s, wid: str):
    row = s.db.one("SELECT host FROM workers WHERE id=?", wid) or s.db.one(
        "SELECT host FROM worker_meta WHERE worker_id=?", wid)
    return row["host"] if row else None


def machine_os(s, wid: str, cache: dict = None):
    host = _host(s, wid)
    if not host:
        return None
    if cache is not None and host in cache:
        return cache[host]
    row = s.db.one("SELECT os FROM machine_info WHERE host=?", host)
    value = s.os_family(row["os"] if row else None)
    if cache is not None:
        cache[host] = value
    return value


def offline_seconds(s, wid: str, cache: dict = None):
    """Seconds the pinned machine has been offline, None while it is usable."""
    w = _worker(s, wid)
    if w and s.worker_online(w) and w.get("status") != "offline" and s.worker_token_kind(wid) != "revoked":
        return None
    if not w and s.worker_usable(wid):
        return None
    if w:
        last = w.get("last_heartbeat_at") or w.get("offline_at")
    else:
        last = None
    if not last:
        host = _host(s, wid)
        row = s.db.one("SELECT reported_at FROM machine_info WHERE host=?", host) if host else None
        last = row["reported_at"] if row else None
    if not last:
        return float("inf")
    return s.wait_s(last) or 0


def can_take(s, task: dict, w: dict) -> bool:
    if not w or w.get("maintenance_at") or w.get("status") == "offline":
        return False
    if not s.worker_online(w) or s.worker_token_kind(w["id"]) == "revoked":
        return False
    if s.pool_policy(w["host"])["state"] in ("offline", "removed"):
        return False
    if not s.worker_room(w) or not s.mem_ok(w, task):
        return False
    if s.repo_denied(task, w):
        return False
    if not s.eligible(task, w):
        return False
    return bool(s.pick_adapter(task, w, s.session_row(task)))


def alternative(s, task: dict, pinned: str, pinned_os, online: list) -> dict:
    """Another online machine of the same OS that passes every existing claim check and has a free slot."""
    relaxed = {**task, "pin_worker": None, "pin_os": None}
    for w in online:
        if w["id"] == pinned:
            continue
        if pinned_os and s.worker_os(w) != pinned_os:
            continue
        if can_take(s, relaxed, w):
            return w
    return None


def _name(s, wid: str) -> str:
    label = (s.worker_labels().get(wid) or "").split("机")[0]
    return label if "#" in label else (s.machine_label(wid) if wid else "机器")


def message(s, wid: str, reason: str, minutes: int) -> str:
    who = _name(s, wid)
    if reason == "offline":
        return f"指定机器 {who} 已离线 {minutes} 分钟，已切换至任意机器"
    return f"指定机器 {who} 工位已满，等待 {minutes} 分钟后已切换至任意机器"


def candidates(s) -> list:
    return s.db.all("""SELECT * FROM tasks WHERE kind='run' AND status='queued' AND pin_worker IS NOT NULL
                       AND COALESCE(pin_source,'user')!='system'
                       AND COALESCE(pin_strict, CASE WHEN task_type='coding' AND repo IS NOT NULL
                                                     AND TRIM(repo)!='' THEN 0 ELSE 1 END)=0""")


def check(s, rows=None) -> list:
    """One round. Returns the ids released (used by tests and diagnostics)."""
    from server import lease_pins

    if s.own_dispatch.active(s.db):
        return []
    if rows is None:
        rows = candidates(s)
    if not rows:
        return []
    released = []
    online = None
    os_cache = {}
    for t in rows:
        pin = t["pin_worker"]
        if not lease_pins.movable(s, t):
            continue
        ran = ran_on_pin(t, pin)
        save = has_savepoint(s, t)
        threshold = (RAN_PUBLISHED_WAIT if save else RAN_NO_SAVE_WAIT) if ran else BUSY_WAIT
        wait_age = s.wait_s(t.get("queued_at") or t["created_at"]) or 0
        off = offline_seconds(s, pin, os_cache)
        # A task that already ran on the pinned machine measures its wait since it was queued again:
        # 2 minutes with a published savepoint, 10 minutes without one. A fresh coding order also
        # moves when the pinned machine itself has been offline for more than 2 minutes.
        if ran and wait_age < threshold:
            continue
        if off is not None:
            if not ran and off < threshold:
                continue
            reason, minutes = "offline", max(1, int(off // 60))
        else:
            w = _worker(s, pin)
            if can_take(s, t, w) or wait_age < threshold:
                continue
            reason, minutes = "busy", max(1, int(wait_age // 60))
        pinned_os = machine_os(s, pin, os_cache)
        if online is None:
            online = s.online_executors()
        alt = alternative(s, t, pin, pinned_os, online)
        if not alt:
            continue
        note = message(s, pin, reason, minutes)
        with s.db.conn.transaction():
            fresh = s.db.one("SELECT * FROM tasks WHERE id=?", t["id"])
            if (not fresh or fresh["status"] != "queued" or fresh["kind"] != "run"
                    or fresh["pin_worker"] != pin):
                continue
            if not lease_pins.release(s, fresh, True, note=note):
                continue
            s.receipts.write(s.db, fresh, s.now(), "pin_released", {
                "message": note, "from_worker": pin, "from_label": s.machine_label(pin),
                "reason": reason, "waited_s": minutes * 60, "to_worker": "待分配"})
        released.append(t["id"])
    return released


def _patrol(s):
    rows = candidates(s)
    if not rows:
        return 60
    check(s, rows)
    return INTERVAL


async def loop(s):
    wake = s.db.lease_wakeup
    while True:
        generation = wake.snapshot()
        try:
            delay = await asyncio.to_thread(_patrol, s)
        except Exception as exc:
            print(f"pin release: {type(exc).__name__}", flush=True)
            delay = INTERVAL
        await wake.wait(generation, delay)
