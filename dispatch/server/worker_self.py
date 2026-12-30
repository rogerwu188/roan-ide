"""What each worker process takes (heartbeat `self`, worker/selfstat.py) and how long its program last stood still
(`loop_stall_max_s`, the worst of the last hour): the last report, and the highest value of each of the last 24 hours.
Kept in memory and written when something has changed or after ten minutes."""
import json
from datetime import datetime, timedelta, timezone

from server import console_batch

SCHEMA = """CREATE TABLE IF NOT EXISTS worker_self(
  worker_id TEXT PRIMARY KEY, report TEXT NOT NULL, hours TEXT NOT NULL, reported_at TEXT NOT NULL);"""
# A change of more than a tenth is written, but not one of a few handles back and forth.
FIELDS = {"rss_mb": 5, "fds": 5, "sockets": 5, "close_wait": 2, "tasks": 10, "threads": 5, "stall_s": 5}
STALL_LOG_S = 30        # every order of the machine waited that long: worth a line in the log
WRITE_SECONDS = 600
HOURS = 24


def clean(value):
    if not isinstance(value, dict):
        return None
    out = {k: v if type(v := value.get(k)) is int and 0 <= v < 1 << 31 else None for k in (*FIELDS, "age_s")}
    return out if any(v is not None for v in out.values()) else None


def _changed(old, new):
    if (new["age_s"] or 0) < (old["age_s"] or 0):
        return True         # another process
    for key, least in FIELDS.items():
        a, b = old.get(key), new.get(key)
        if (a is None) != (b is None) or a is not None and abs(a - b) >= least and abs(a - b) * 10 > a:
            return True
    return False


def _at(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


class Reports:
    def __init__(self):
        self.seen = {}      # worker id -> {report, hours, at, saved, saved_at}

    def _get(self, db, wid):
        # Only heartbeats publish to seen. An old SQLite snapshot must never put a removed worker back.
        entry = self.seen.get(wid)
        if entry is not None:
            return entry
        batch = console_batch.current()
        row = batch.row("worker_self", wid) if batch else db.one("SELECT * FROM worker_self WHERE worker_id=?", wid)
        if row:
            report = json.loads(row["report"])
            return dict(report=report, hours=json.loads(row["hours"]), at=row["reported_at"],
                        saved=report, saved_at=row["reported_at"])

    def note(self, db, wid, value, now, stall=None):
        report = clean(value)
        if not report:
            return
        report["stall_s"] = int(stall) if type(stall) in (int, float) and 0 <= stall < 1 << 31 else None
        entry = self._get(db, wid) or dict(hours={}, saved=None, saved_at=now)
        hour, oldest = now[:13], (_at(now) - timedelta(hours=HOURS - 1)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H")
        hours = {h: v for h, v in entry["hours"].items() if h >= oldest}
        most = hours.get(hour, {})
        if (report["stall_s"] or 0) >= max(STALL_LOG_S, 1 + ((entry.get("report") or {}).get("stall_s") or 0)):
            print(f"WORKER_STALL worker={wid} seconds={report['stall_s']}", flush=True)
        hours[hour] = {k: max((v for v in (most.get(k), report[k]) if v is not None), default=None) for k in FIELDS}
        # Publish a whole report so a page cannot mix hours and timestamps from two beats.
        entry = dict(entry, report=report, hours=hours, at=now)
        if (entry["saved"] is None or _changed(entry["saved"], report)
                or (_at(now) - _at(entry["saved_at"])).total_seconds() >= WRITE_SECONDS):
            db.run("""INSERT INTO worker_self(worker_id, report, hours, reported_at) VALUES(?,?,?,?)
                      ON CONFLICT(worker_id) DO UPDATE SET report=excluded.report, hours=excluded.hours,
                      reported_at=excluded.reported_at""", wid, json.dumps(report), json.dumps(hours), now)
            entry.update(saved=report, saved_at=now)
        self.seen[wid] = entry

    def view(self, db, wid):
        """{rss_mb, ..., age_s, at, hours: [{hour, rss_mb, ...}]}, oldest hour first. None: an older worker."""
        entry = self._get(db, wid)
        return entry and {**entry["report"], "at": entry["at"],
                          "hours": [{"hour": h + ":00:00Z", **v} for h, v in sorted(entry["hours"].items())]}

    def drop(self, db, wid):
        self.seen.pop(wid, None)
        db.run("DELETE FROM worker_self WHERE worker_id=?", wid)
