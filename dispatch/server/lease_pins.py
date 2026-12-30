"""Only the server can mark inherited routing hints. Unknown legacy pins are explicit."""
import json

from fastapi import HTTPException

from server import pin_release

AFTER = 10
BUSY = {"pinned_worker_busy", "slots_full", "slots_paused", "local_limit", "local_memory",
        "memory_pressure", "memory_short", "worker_offline", "adapter_quota_exhausted",
        "no_matching_executor", "heavy_cap_full", "build_excluded", "build_disk_pending"}


def allowed(s, t, user):
    return s._admin_role(user) or (user and user.get("via") in ("session", "client")
                                   and s.task_append.visible(s, t, user))


def movable(s, t):
    return (t.get("kind") == "run" and t["status"] == "queued" and t.get("pin_worker")
            and not t.get("psession") and not s.continuation.local_only(s, t)
            and s.worker_policy(t["pin_worker"])["state"] != "private")


def pin_name(s, row, pin):
    label = (row.get("pin_label") or "").split("机")[0]
    return label if "#" in label else s.machine_label(pin)


def annotate(s, row, user):
    if s.own_dispatch.active(s.db):
        return
    if (not row.get("pin_worker") or row.get("queue_reason") not in BUSY
            or (row.get("queued_at") or row["created_at"]) > s.now(-AFTER)):
        return
    t = s.db.one("SELECT * FROM tasks WHERE id=?", row["id"])
    if not t or t["pin_source"] == "system" or not movable(s, t) or not allowed(s, t, user):
        return
    who = pin_name(s, row, t["pin_worker"])
    if pin_release.strict_default(t):
        row["pin_release"] = f"任务依赖 {who} 上的文件或软件，仅可在 {who} 运行。"
        row["pin_release_en"] = (f"This order needs files or software on {who}; "
                                 f"it can only run on {who}")
        return
    offline = pin_release.offline_seconds(s, t["pin_worker"]) is not None
    if offline:
        row["pin_release"] = f"{who} 离线，可切换至任意机器"
        row["pin_release_en"] = f"{who} is offline — click to allow any machine"
    else:
        row["pin_release"] = f"{who} 工位已满，可切换至任意机器"
        row["pin_release_en"] = f"{who} is full — click to allow any machine"


def release(s, t, automatic, *, note=None):
    if automatic and s.own_dispatch.active(s.db):
        return False
    keep = t.get("pin_source") != "system"
    pin = t["pin_worker"]
    os_name = pin_release.machine_os(s, pin) if keep else None
    changed = s.db.run("""UPDATE tasks SET pin_worker=NULL,
                       pin_original=COALESCE(pin_original, ?), pin_os=COALESCE(pin_os, ?),
                       pin_release_note=COALESCE(?, pin_release_note)
                       WHERE id=? AND status='queued' AND kind='run' AND pin_worker=? AND pin_source IS ?""",
                       pin if keep else None, os_name, note if keep else None,
                       t["id"], pin, t["pin_source"])
    if changed.rowcount:
        who = pin_release._name(s, pin)
        text = note if keep and note else (f"已解除对 {who} 的指定，可使用任意机器" if keep else None)
        payload = {"automatic": automatic, "from_worker": pin if keep else None,
                   "from_label": s.machine_label(pin) if keep else None}
        if text:
            payload["message"] = text
        s.db.event(t["id"], "pin_released", payload)
        s.db.lease_wakeup.notify()
    return bool(changed.rowcount)


DUE = """kind='run' AND status='queued' AND pin_source='system' AND pin_worker IS NOT NULL
         AND COALESCE(psession,'')='' AND COALESCE(workdir,'')=''
         AND (continued_from IS NOT NULL OR COALESCE(queued_at,created_at)<=?)"""


def has_candidate(s, wid, adapters):
    """Conservative prefilter. A continuation can change adapter during projection."""
    rows = s.db.all(f"""SELECT NULL AS id WHERE EXISTS(
                       SELECT 1 FROM tasks INDEXED BY queued_run_pins WHERE kind='run' AND status='queued'
                       AND (pin_worker IS NULL OR pin_worker=?)
                       AND (adapter IS NULL OR adapter='' OR continued_from IS NOT NULL OR session_key IS NOT NULL
                            OR adapter IN (SELECT value FROM json_each(?))))
                       UNION ALL SELECT id FROM tasks INDEXED BY queued_system_pins WHERE {DUE}""",
                    wid, json.dumps(adapters), s.now(-AFTER))
    if not rows:
        return False
    # Only actual expirations require a locked recheck. Don't fetch the due list twice.
    candidate = rows[0]["id"] is None
    return expire(s, rows[1:] if candidate else rows) or candidate


def expire(s, due=None):
    if s.own_dispatch.active(s.db):
        return False
    # Older workbench submissions copied the parent's public pin. Let the
    # continuation projection check the session and local state immediately.
    # Keep the ten-second timeout for ordinary system preferences.
    if due is None:
        due = s.db.all(f"SELECT id FROM tasks INDEXED BY queued_system_pins WHERE {DUE}", s.now(-AFTER))
    released = False
    for item in due:
        # An immovable private or local order can stay here for hours.
        candidate = s.db.one("SELECT * FROM tasks WHERE id=?", item["id"])
        if not candidate or not movable(s, candidate):
            continue
        with s.db.conn.transaction():
            t = s.db.one("SELECT * FROM tasks WHERE id=?", item["id"])
            if (t and t["pin_source"] == "system" and movable(s, t)
                    and (t["continued_from"] or (t["queued_at"] or t["created_at"]) <= s.now(-AFTER))):
                released |= release(s, t, True)
    return released


def act(s, tid, user, *, unpin):
    with s.db.conn.transaction():
        t = s.get_task(tid, user)
        if not allowed(s, t, user):
            raise HTTPException(403, {"error_code": "NOT_YOUR_TASK"})
        if t["kind"] != "run" or t["status"] != "queued":
            raise HTTPException(409, {"error_code": "INVALID_TRANSITION", "error_msg": "任务已退出队列。"})
        if unpin:
            if not movable(s, t) or not release(s, t, False):
                raise HTTPException(409, {"error_code": "PIN_REQUIRED", "error_msg": "当前任务不能解除机器限制"})
        else:
            s.db.lease_wakeup.notify()
    return {"id": tid, "ok": True}
