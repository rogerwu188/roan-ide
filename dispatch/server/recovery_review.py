"""Reconcile task recovery notices in the existing per-machine confirmation list."""
import json
import time
import uuid

from common import recovery_review as review


def _load(db, host):
    row = db.one("SELECT report FROM machine_cleanup WHERE host=?", host)
    return json.loads(row["report"] or "{}") if row else {}


def _details(row):
    """What newer workers add for the page. Anything malformed is left out, the row itself stays."""
    out = {}
    files = row.get("files")
    if isinstance(files, list) and 0 < len(files) <= review.FILES and all(
            isinstance(f, list) and len(f) == 2 and isinstance(f[0], str) and 0 < len(f[0]) <= review.NAME
            and type(f[1]) is int and 0 <= f[1] < 2**53 for f in files):
        out["files"] = files
    for key in ("total", "next_retry"):
        if type(row.get(key)) is int and 0 < row[key] < 2**53:
            out[key] = row[key]
    if row.get("final") is True:
        out["final"] = True
    return out


def rows_of(report):
    deep = (report or {}).get("deep")
    rows = deep.get("needs_confirm") if isinstance(deep, dict) else None
    return rows if isinstance(rows, list) else []


def snapshot(db, host, worker_id, report):
    """One pending entry per task on each worker. Other workers can share the same host."""
    if not report:
        return
    tag = review.station(worker_id)
    old = _load(db, host)
    outstanding = {}
    counts = dict(old.get("recovery_counts") or {})
    count = (report.get("deep") or {}).get("uploading") if isinstance(report.get("deep"), dict) else None
    if type(count) is int and 0 <= count <= 100000:
        if count:
            counts[tag] = count
        else:
            counts.pop(tag, None)
    for row in rows_of(old):
        if m := review.ENTRY.fullmatch(row["path"]):
            outstanding[m[1], m[2]] = row
    previous = set(outstanding)
    if isinstance(report.get("deep"), dict) and isinstance(report["deep"].get("needs_confirm"), list):
        outstanding = {k: v for k, v in outstanding.items() if k[0] != tag}
        for row in rows_of(report):
            if not isinstance(row, dict) or row.get("kind") != review.KIND:
                continue
            path = row.get("path")
            m = review.ENTRY.fullmatch(path) if isinstance(path, str) else None
            if (not m or m[1] != tag or not isinstance(row.get("action"), str)
                    or not 0 < len(row["action"]) <= review.LIMIT
                    or any(type(row.get(k)) is not int or not 0 <= row[k] < 2**63 for k in ("mtime", "bytes"))):
                continue
            item = {k: row[k] for k in ("path", "kind", "action", "bytes", "mtime")}
            if type(row.get("count")) is int and 0 < row["count"] < 2**53:
                item["count"] = row["count"]
            item |= _details(row)
            outstanding[tag, m[2]] = item
    if outstanding or previous or counts or old.get("recovery_counts"):
        # Only upgraded workers send the automatic queue size. Do not alert on legacy first failures.
        new = sorted(tid for station, tid in outstanding.keys() - previous if station == tag and type(count) is int)
        return [outstanding[k] for k in sorted(outstanding)], counts, new


def sync(db, host, state, machine, app):
    # A background rescue can finish between timed reports with identical timestamps.
    if state is None:
        return
    items, counts, new = state
    current = _load(db, host)
    existing = rows_of(current)
    rows = items + [row for row in existing if not review.ENTRY.fullmatch(row["path"])]
    if rows == existing and counts == current.get("recovery_counts", {}):
        return
    if not current:
        free = (machine or {}).get("disk_free_mb")
        current = dict(at=int(time.time()), removed=0, freed_bytes=0,
                       free_bytes=free << 20 if type(free) is int and free >= 0 else 0)
    deep = current.setdefault("deep", dict(measured=[], auto_freed=[]))
    deep.setdefault("id", uuid.uuid4().hex)
    deep["needs_confirm"] = rows
    deep["uploading"] = sum(counts.values())
    current["recovery_counts"] = counts
    if new:
        # The operations receipt is scoped to the admin, never to a new task owner or a personal inbox.
        owner = app.receipts.owner_of({"submitter": app.ADMIN_SUBMITTER})
        app.receipts.insert(db, owner, app.now(), "machine:" + host, "旧任务文件待保存", "recovery_failed",
                            dict(host=host, tasks=new, message="旧任务的文件还没保存到云端，仍留在这台终端上。系统会自动重试，不影响接单。终端池里列出了文件和原因。"))
    if items:
        current.pop("review_done", None)
    db.run("""INSERT INTO machine_cleanup(host,report) VALUES(?,?)
              ON CONFLICT(host) DO UPDATE SET report=excluded.report""", host, json.dumps(current))
    db.conn.after_commit(db.pages.clear)


def named(app, cleanup):
    """The cleanup report of one terminal with the task behind each entry, as far as this reader may see it:
    its title and state, and whether it went on to another terminal."""
    db, rows = app.db, rows_of(cleanup)
    found = {row["path"]: m for row in rows if (m := review.ENTRY.fullmatch(row["path"]))}
    if not found:
        return cleanup
    ids, tasks, allow = sorted({m[2] for m in found.values()}), {}, app.allowed_projects()
    for i in range(0, len(ids), 250):
        batch = ids[i:i + 250]
        marks = ",".join("?" for _ in batch)
        for t in db.all(f"SELECT id,title,status,project,worker_id FROM tasks WHERE id IN ({marks})", *batch):
            if allow is None or app.task_project(t) in allow:
                tasks[t["id"]] = t
        if allow is None:
            for t in db.all(f"SELECT task_id FROM task_deletions WHERE task_id IN ({marks})", *batch):
                tasks.setdefault(t["task_id"], None)

    def view(row):
        m = found.get(row["path"])
        if not m or m[2] not in tasks:
            return row
        t = tasks[m[2]]
        return dict(row, task=dict(deleted=True) if t is None else dict(
            title=t["title"], status=t["status"],
            moved=bool(t["worker_id"] and review.station(t["worker_id"]) != m[1])))
    return dict(cleanup, deep=dict(cleanup["deep"], needs_confirm=[view(row) for row in rows]))


def visible(db, host, rows, projects):
    """Ownership comes only from scheduler records. Never trust a worker-supplied project."""
    if not projects:
        return []
    wanted = {m[2]: (m[1], row) for row in rows if (m := review.ENTRY.fullmatch(row["path"]))}
    if not wanted:
        return []
    result = []
    ids = list(wanted)
    for i in range(0, len(ids), 250):
        batch = ids[i:i + 250]
        for t in db.all(f"""SELECT id,project,worker_id FROM tasks WHERE worker_host=?
                            AND kind='run' AND status IN ('succeeded','failed','cancelled')
                            AND id IN ({','.join('?' for _ in batch)})""", host, *batch):
            tag, row = wanted[t["id"]]
            if (t["project"] or "default") in projects and t["worker_id"] and review.station(t["worker_id"]) == tag:
                result.append(row)
    return result


def owner_view(db, worker, projects):
    cleanup = worker.get("machine", {}).get("cleanup") or {}
    rows = visible(db, worker["host"], rows_of(cleanup), projects)
    if rows:
        return {"deep": {"id": cleanup["deep"]["id"], "needs_confirm": rows}}
