"""Scoped first-lease latency, in seconds. A returned lease is not another submission."""
from datetime import timedelta, timezone
from math import ceil
from statistics import median

from server import task_times, queue_view


# Older waiting receipts used a separate vocabulary. Do not expose their
# free-form text (it can include private machine or account details).
HISTORICAL = {
    "low_memory": "memory_short", "heavy_limit": "heavy_cap_full",
    "quota": "adapter_quota_exhausted", "no_executor": "no_matching_executor",
    "queue": "queue", "pinned_worker_offline": "worker_offline",
}


def reason_for(t):
    if t["reason"]:
        return t["reason"]
    code = t["old_reason"] or ""
    if code == "queue":
        return "队列中有更早提交的任务"
    return queue_view.TEXT.get(HISTORICAL.get(code, code)) or "未记录当时的排队原因"


def window(rows):
    values = sorted(r["seconds"] for r in rows)
    slow = sorted((r for r in rows if r["seconds"] > 3), key=lambda r: -r["seconds"])
    return dict(count=len(values), median_s=median(values) if values else None,
                p90_s=values[ceil(.9 * len(values))-1] if values else None,
                max_s=values[-1] if values else None, over_3s=len(slow), slow=slow)


def report(s, only, midnight=None):
    at = task_times.timestamp(s.now())
    today = at.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        local = task_times.timestamp(midnight).astimezone(timezone.utc)
        if at - timedelta(hours=25) <= local <= at:
            today = local
    except (ValueError, TypeError, OverflowError):
        pass
    start = (today - timedelta(days=6)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    day = today.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    clause = s.p_sql(only) if only is not None else "1"
    # Equal waits keep the order they always had (that of the index this was read through before tasks_created).
    ties = "t.finished_at,t.rowid" if only and len(only) == 1 else "t.target,t.status,t.rowid"
    caller = s.CUR_USER.get() or s.mcp_app.CURRENT_USER.get() or {}
    visible, params = s.ide_remote.list_filter(s, caller, summaries=True)
    rows = s.db.all(f"""SELECT t.id,t.created_at,t.started_at,t.leased_at,t.first_lease_at,g.reason,
                        CASE WHEN t.route_fallback='codex' THEN
                            (SELECT updated_at FROM media_jobs WHERE task_id=t.id AND phase='done') END handed_off,
                        CASE WHEN g.reason IS NULL AND
                            (julianday(COALESCE(t.first_lease_at,t.started_at,t.leased_at))-
                              julianday(t.created_at))*86400 >= 2.999 THEN
                          (SELECT json_extract(payload,'$.reason') FROM receipts r WHERE r.task_id=t.id
                           AND r.type='waiting' AND r.ts<=COALESCE(t.first_lease_at,t.started_at,t.leased_at)
                           AND json_valid(payload) ORDER BY seq DESC LIMIT 1) END old_reason
                        FROM tasks t LEFT JOIN lease_watch g ON g.task_id=t.id
                          AND g.since<=COALESCE(t.first_lease_at,t.started_at,t.leased_at)
                        WHERE +kind='run' AND created_at>=? AND created_at<=? AND {clause} AND {visible}
                        ORDER BY {ties}""",
                    start, s.now(), *(only or []), *params)
    week, current = [], []
    for t in rows:
        seconds = task_times.seconds(t["handed_off"] or t["created_at"], task_times.claimed(t))
        if seconds is None:
            continue
        row = dict(id=t["id"], seconds=seconds, reason=reason_for(t))
        week.append(row)
        if t["created_at"] >= day:
            current.append(row)
    return {"today": window(current), "week": window(week)}
