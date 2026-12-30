"""Startup faults are scoped to one (host, adapter). Never touch lease ownership."""
import re
from datetime import datetime

from common.executors import EXECUTOR_NAMES, STARTUP_LABEL, STARTUP_SILENCE_S, startup_blocked
from server import stall_watch

FAULT = "startup_timeout"


def label(num, adapter):
    prefix = f"{num}# " if num is not None else ""
    return f"{prefix}{EXECUTOR_NAMES.get(adapter, adapter)} {STARTUP_LABEL}"


def probe_time(stamp, now):
    if isinstance(stamp, str):
        try:
            at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if at.tzinfo and at <= datetime.fromisoformat(now(120).replace("Z", "+00:00")):
                return at.timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def probe_fields(previous, report, silent, now):
    """A worker may bundle both attempts. Older workers send only the last one.
    An ordinary error, an old task finishing or passage of time cannot certify recovery."""
    health = report["health"]
    old = previous.get("health")
    if old == FAULT and health in ("error", "timeout"):
        return FAULT
    if health != "timeout":
        return health
    count = report.get("timeout_streak")
    if type(count) is not int or count not in (1, 2):
        count = 2 if old == "timeout" and (previous.get("health_at") or "") >= now(-3600) else 1
    seconds = report.get("startup_silent_s")
    if type(seconds) is not int or seconds < 0:
        seconds = 0
    return FAULT if startup_blocked(count, max(seconds, silent)) else "timeout"


def note_launch(db, t, output, silent_s, now):
    """A renewal can arrive while the CLI is still blocking the prompt writer.
    Accept only this live lease and never move its launch before the lease."""
    if output is not True and not (type(silent_s) is int and STARTUP_SILENCE_S <= silent_s <= 86400):
        return
    if t["status"] != "running" or (t.get("lease_expires_at") or "") <= now():
        return
    row = stall_watch._row(db, t)
    if output is True:
        db.run("UPDATE stall_watch SET startup_output=1 WHERE task_id=?", t["id"])
    elif not row.get("launch_at") and not row.get("startup_output"):
        db.run("UPDATE stall_watch SET launch_at=? WHERE task_id=?", max(now(-silent_s), t["leased_at"]), t["id"])


def mark_silent(db, host, adapter, ts, cutoff):
    """Also cover already running leases, including the previous worker generation.
    prep_timing.launched is after submit, whereas started can precede lengthy preparation.
    Ignore heartbeat, prep, commit sampling and other worker events."""
    found = False
    for t in db.all("""SELECT id,attempt,leased_at FROM tasks WHERE status='running' AND kind='run'
                    AND adapter=? AND worker_id IN (SELECT id FROM workers WHERE host=?)
                    AND leased_at<=? AND lease_expires_at>? AND last_agent_output_at IS NULL""",
                    adapter, host, cutoff, ts):
        row = stall_watch._row(db, t)
        if row.get("startup_output"):
            continue
        if row.get("startup_at"):
            found = True
            continue
        launch = row.get("launch_at")
        if not launch:
            event = db.one("""SELECT ts FROM events WHERE task_id=? AND ts>=? AND kind='prep_timing'
                           AND json_extract(payload,'$.launched')=1 ORDER BY id LIMIT 1""", t["id"], t["leased_at"])
            launch = (event or {}).get("ts")
        if not launch or launch > cutoff:
            continue
        if db.one("""SELECT 1 FROM events WHERE task_id=? AND ts>=? AND kind IN ('stdout','stderr') LIMIT 1""",
                  t["id"], t["leased_at"]):
            continue
        found = True
        db.run("UPDATE stall_watch SET startup_at=? WHERE task_id=?", launch, t["id"])
    return STARTUP_SILENCE_S if found else 0


def sweep(db, now):
    """A lease may reach three minutes of silence between two probe reports."""
    rows = db.all("""SELECT a.host,a.adapter FROM adapter_usage a
                   WHERE a.health IN ('timeout','startup_timeout') AND a.health_at>=?
                   AND EXISTS (SELECT 1 FROM tasks t JOIN workers w ON w.id=t.worker_id
                               WHERE t.status='running' AND t.kind='run' AND w.host=a.host
                               AND t.adapter=a.adapter AND t.leased_at<=? AND t.lease_expires_at>?
                               AND t.last_agent_output_at IS NULL)""", now(-3600), now(-STARTUP_SILENCE_S), now())
    for row in rows:
        host, adapter = row["host"], row["adapter"]
        with db.conn.transaction():
            if mark_silent(db, host, adapter, now(), now(-STARTUP_SILENCE_S)):
                db.run("""UPDATE adapter_usage SET health=?,health_reason=? WHERE host=? AND adapter=?
                       AND health='timeout'""", FAULT, STARTUP_LABEL, host, adapter)


def volume_name(value):
    if isinstance(value, str) and re.fullmatch(r"[\w .()+-]{1,64}", value) and value.strip() not in ("", ".", ".."):
        return value.strip()
    return None


def disk_warning(volume, system):
    text = f"外接盘无响应：{volume}"
    if system == "macos":
        text += "。请在本机确认可移除宗卷的访问授权。"
    return text
