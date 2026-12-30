"""Project storage. One last good sample per host, UTC closing balances."""
from datetime import date, timedelta
import json
import re

from common.sessions import session_dir_name
from server import retention

SCHEMA = """
CREATE TABLE IF NOT EXISTS storage_latest(
 host TEXT PRIMARY KEY, status TEXT NOT NULL, sampled_at TEXT, report TEXT);
CREATE TABLE IF NOT EXISTS storage_daily(day TEXT PRIMARY KEY, totals TEXT NOT NULL);
"""
PUBLIC = ""  # not a valid project name


def count(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError
    return value


def directory(item):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", item["name"]):
        raise ValueError
    return dict(name=item["name"], bytes=count(item["bytes"]), modified=count(item["modified"]))


def normalize(db, report):
    groups = {PUBLIC: dict(bytes=count(report["shared"]), top=[])}
    # Keep host-wide counters with the public group, outside the project namespace.
    # Older workers and rows in storage_latest have no counters.
    if "total" in report or "done" in report:
        done, total = count(report["done"]), count(report["total"])
        if done > total:
            raise ValueError
        groups[PUBLIC]["progress"] = dict(done=done, total=total, skipped=count(report.get("skipped", 0)))
    for name, group in report["projects"].items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", name):
            continue
        groups[name] = dict(bytes=count(group["bytes"]), top=[directory(d) for d in group["top"][:10]])
    # Older workers used flat task ids and hashed session keys.
    sessions = None
    for item in report.get("legacy", []):
        d = directory(item)
        if re.fullmatch(r"t_[0-9a-f]{16}", d["name"]):
            task = db.one("SELECT project FROM tasks WHERE id=?", d["name"])
            name = (task["project"] or "default") if task else PUBLIC
        elif re.fullmatch(r"s_[0-9a-f]{16}", d["name"]):
            if sessions is None:
                sessions = {session_dir_name(r["session_key"]): r["project"] or "default"
                            for r in db.all("""SELECT session_key, project FROM tasks WHERE session_key IS NOT NULL
                                               GROUP BY session_key HAVING COUNT(DISTINCT COALESCE(project,'default'))=1""")}
            name = sessions.get(d["name"], PUBLIC)
        else:
            raise ValueError
        group = groups.setdefault(name, dict(bytes=0, top=[]))
        group["bytes"] += d["bytes"]
        if name != PUBLIC:
            group["top"] = sorted(group["top"] + [d], key=lambda x: -x["bytes"])[:10]
    return groups


def record(db, host, report, now):
    if not report:
        return
    status = report.get("status")
    if status == "ok":
        try:
            data = normalize(db, report)
        except (KeyError, TypeError, ValueError, AttributeError):
            status = "error"
        else:
            db.run("INSERT OR REPLACE INTO storage_latest VALUES(?,?,?,?)", host, status, now, json.dumps(data))
            return
    if status in ("timeout", "scanning", "error"):
        db.run("""INSERT INTO storage_latest(host,status) VALUES(?,?)
                  ON CONFLICT(host) DO UPDATE SET status=excluded.status""", host, status)


def current(db, only=None, machine=None, scanning=None):
    rows = {}

    def row(name):
        return rows.setdefault(name, dict(project=name or None, bytes=0, attachments=0, machines=[], top=[]))

    for p in db.all("SELECT name FROM projects"):
        if only is None or p["name"] in only:
            row(p["name"])
    if only is None:
        row(PUBLIC)
    # A ready draft has no task or project yet. Count it once under public until submission.
    for a in db.all("""SELECT CASE WHEN t.id IS NULL THEN '' ELSE COALESCE(t.project,'default') END AS project,
                              SUM(a.size) AS size
                       FROM attachments a LEFT JOIN tasks t ON t.id=a.task_id WHERE a.status='ready'
                       GROUP BY 1"""):
        if only is None or a["project"] in only:
            r = row(a["project"])
            r["attachments"] = a["size"]
            r["bytes"] += a["size"]
    for sample in db.all("SELECT * FROM storage_latest ORDER BY host"):
        groups = json.loads(sample["report"]) if sample["report"] else {PUBLIC: dict(bytes=0, top=[])}
        progress = groups.get(PUBLIC, {}).get("progress")
        # One host can contribute to many projects. Count it once, and only if visible.
        if scanning is not None and (only is None or any(name in only for name in groups)):
            if progress and progress["done"] < progress["total"]:
                scanning.append(progress)
            elif not sample["sampled_at"] and sample["status"] == "scanning":
                scanning.append({})
        info = None
        for name, group in groups.items():
            if only is not None and name not in only:
                continue
            r = row(name)
            r["bytes"] += group["bytes"]
            if machine:
                if info is None:
                    info = machine(sample["host"])
                reading = dict(machine=info, status=sample["status"], at=sample["sampled_at"],
                               bytes=group["bytes"] if sample["report"] else None)
                if name == PUBLIC and progress:
                    reading["progress"] = progress
                r["machines"].append(reading)
                r["top"].extend(d | {"machine": info["title"]} for d in group["top"])
    return rows


def snapshot(db, now):
    today = date.fromisoformat(now[:10])
    totals = {k: r["bytes"] for k, r in current(db).items()}
    sample = json.dumps(totals)
    if not db.one("SELECT 1 FROM storage_daily WHERE day=? AND totals=?", today.isoformat(), sample):
        db.run("INSERT OR REPLACE INTO storage_daily VALUES(?,?)", today.isoformat(), sample)
    # Today's provisional balance and the last 30 closed days.
    retention.prune(db, "storage_daily", "day<?", (today - timedelta(days=30)).isoformat())


def summary(db, now, only, machine):
    today = date.fromisoformat(now[:10])
    history = {(today - date.fromisoformat(s["day"])).days: json.loads(s["totals"])
               for s in db.all("SELECT * FROM storage_daily WHERE day<?", now[:10])}
    scanning = []
    rows = current(db, only, machine, scanning)
    for name, r in rows.items():
        r["top"] = sorted(r["top"], key=lambda d: -d["bytes"])[:10]
        for days in (1, 7, 30):
            r[f"delta_{days}d"] = r["bytes"] - history[days].get(name, 0) if days in history else None
        window = max((n for n in history if n <= 30), default=0)
        r["per_day"] = round((r["bytes"] - history[window].get(name, 0)) / window) if window else None
    result = {"projects": sorted(rows.values(), key=lambda r: (r["project"] is None, -r["bytes"])),
              "scanning": len(scanning)}
    if only is None and scanning and all(scanning):
        result["progress"] = {k: sum(p[k] for p in scanning) for k in ("done", "total")}
    return result
