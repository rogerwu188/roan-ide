"""A live, site-local cleanup lease and individual decisions for files needing review."""
import hashlib
import json
import re
import uuid

from fastapi import HTTPException
from pydantic import BaseModel, StrictBool

from common import dedicated as labels
from server import machine_types, receipts
from server.machine_types import site

TOKEN = re.compile("[a-f0-9]{32}")


class Setting(BaseModel):
    enabled: StrictBool


class Review(BaseModel):
    id: str
    path: str = ""
    confirm: str = ""
    as_output: StrictBool | None = None


def lookup(db, host):
    return db.one("SELECT * FROM dedicated_cleanup WHERE host=? AND site=?", host, site())


def view(db, host):
    row = lookup(db, host)
    history = [dict(at=r["at"], rows=json.loads(r["items"])) for r in db.all(
        "SELECT at,items FROM dedicated_history WHERE host=? AND site=? ORDER BY at DESC,rowid DESC LIMIT 5",
        host, site())]
    machine = machine_types.lookup(db, host)
    enabled = bool(machine and machine["kind"] == labels.DEDICATED and machine_types.ready(db))
    return dict(enabled=enabled, machine_type=labels.DEDICATED if enabled else labels.SHARED,
                locked=bool(machine and machine["locked"]), history=history,
                report=json.loads(row["report"] or "null") if enabled and row else None,
                pending=bool(enabled and row and row["pending"]))


def switch(db, host, enabled, actor, now):
    with db.conn.transaction():
        machine_types.switch(db, host, enabled)
        if enabled and not lookup(db, host):
            db.run("""INSERT INTO dedicated_cleanup(host,site,epoch,actor,updated,approved)
                      VALUES(?,?,?,?,?,'[]')""", host, site(), uuid.uuid4().hex, actor, now)
        return view(db, host)


def review(db, host, body, actor, now):
    with db.conn.transaction():
        row = lookup(db, host)
        scan = json.loads(row["report"] or "{}") if row else {}
        if (not machine_types.ready(db) or machine_types.kind(db, host) != labels.DEDICATED
                or not row or row["pending"] or body.id != scan.get("id")):
            raise HTTPException(409, "路径不匹配或排查结果已更新")
        items = [r for r in scan["needs_confirm"]
                 if r["mode"] == "once" and r["path"] == body.path == body.confirm]
        if not items:
            raise HTTPException(409, "路径不匹配或排查结果已更新")
        command = dict(id=body.id, paths=[r["path"] for r in items])
        if body.path and items[0]["action"] == labels.DECIDE:
            if body.as_output is None:
                raise HTTPException(409, "路径不匹配或排查结果已更新")
            command["as_output"] = body.as_output
        elif body.as_output:
            raise HTTPException(409, "路径不匹配或排查结果已更新")
        db.run("UPDATE dedicated_cleanup SET pending=?,actor=?,updated=? WHERE epoch=?",
               json.dumps(command), actor, now, row["epoch"])
        return view(db, host)


def sanitize(raw, clean_deep):
    scan = clean_deep(raw)
    if not scan or "id" not in scan:
        return
    if raw.get("partial") is True:
        scan["partial"] = True
    # A partial or truncated inventory must not authorize unseen items.
    for key in ("needs_confirm", "auto_freed", "measured"):
        rows = raw.get(key, [])
        if not isinstance(rows, list) or len(rows) > labels.LIMIT or len(rows) != len(scan[key]):
            return
        by_path = {r["path"]: r for r in rows}
        if len(by_path) != len(rows):
            return
        for item in scan[key]:
            row = by_path[item["path"]]
            if key == "needs_confirm":
                if (row.get("mode") not in ("once", "auto")
                        or not all(k in item for k in ("kind", "action", "mtime", "bytes"))
                        or not TOKEN.fullmatch(str(row.get("group", "")))):
                    return
                item.update(mode=row["mode"], group=row["group"])
                if row["mode"] == "once" and item["action"] == labels.DECIDE:
                    item["can_save"] = True
                if item["action"] == labels.DIRECT:
                    if (row["mode"] != "once" or item["kind"] not in labels.CLOUD
                            or item.get("status") not in labels.UPLOAD_ERRORS):
                        return
                    item["upload_failed"] = True
            if TOKEN.fullmatch(str(row.get("receipt", ""))):
                item["receipt"] = row["receipt"]
                if row.get("branch") == f"ar/dedicated-{row['receipt']}-rescue":
                    item["branch"] = row["branch"]
    return scan


def notify_failures(db, host, previous, scan, admin, now):
    """Use the machine dispatcher receipt channel, never the unrelated tenants on this host."""
    def failures(report):
        for key in ("needs_confirm", "measured"):
            for item in report.get(key, []):
                if item.get("upload_failed") or (item.get("kind") == labels.CODE
                                                 and item.get("status") in labels.UPLOAD_ERRORS):
                    yield {k: item[k] for k in ("path", "bytes", "mtime", "status") if k in item}

    known = {item["path"]: item for item in failures(previous)}
    fresh = [item for item in failures(scan) if item != known.get(item["path"])]
    if fresh:
        title = "专用机器上传失败"
        message = f"{host} 有 {len(fresh)} 个文件未能保存到云端，已保留。请管理员在专用机器清单中逐项处理。"
        receipts.insert(db, receipts.owner_of({"submitter": admin}), now(), "machine:" + host,
                        title, "machine_upload_failed", dict(host=host, message=message, items=fresh))


def notify_unknown(db, host, scan, admin, now):
    fresh = []
    for r in scan["needs_confirm"]:
        if r["kind"] not in (labels.UNKNOWN, labels.AMBIGUOUS):
            continue
        identity = hashlib.sha256(json.dumps([r["path"], r["bytes"], r["mtime"]]).encode()).hexdigest()
        if db.run("INSERT OR IGNORE INTO dedicated_notices VALUES(?,?,?)", site(), host, identity).rowcount:
            fresh.append({k: r[k] for k in ("path", "bytes", "mtime", "kind")})
    if fresh:
        receipts.insert(db, receipts.owner_of({"submitter": admin}), now(), "machine:" + host,
                        "专用机器有用途不明的文件", "machine_cleanup_unknown",
                        dict(host=host, items=fresh,
                             message=f"{host} 有 {len(fresh)} 个项目无法判断用途，已保留。请管理员查看机器清单。"))


def heartbeat(db, host, worker, raw, limit, clean_deep, admin, now):
    # Older workers and unfinished migrations cannot obtain a lease, even from an old opt-in row.
    if (not isinstance(raw, dict) or type(raw.get("protocol")) is not int or raw["protocol"] != labels.PROTOCOL
            or not isinstance(raw.get("device"), str) or not re.fullmatch("[0-9a-f]{64}", raw["device"])
            or not machine_types.ready(db) or not machine_types.lookup(db, host)):
        return {}
    with db.conn.transaction():
        kind = machine_types.bind(db, host, worker=worker, device=raw["device"])
        if kind != labels.DEDICATED:
            return {"machine_type": labels.SHARED}
        row = lookup(db, host)
        if row and row["worker"] not in (None, worker):
            other = db.one("SELECT status FROM workers WHERE id=?", row["worker"])
            if other and other["status"] != "offline":
                return {}
            db.run("DELETE FROM dedicated_cleanup WHERE epoch=?", row["epoch"])
            row = None
        if not row:
            db.run("""INSERT INTO dedicated_cleanup(host,site,epoch,actor,updated,approved,worker)
                      VALUES(?,?,?,?,?,'[]',?)""", host, site(), uuid.uuid4().hex, "automatic", now(), worker)
            row = lookup(db, host)
        if not row["worker"]:
            db.run("UPDATE dedicated_cleanup SET worker=? WHERE epoch=?", worker, row["epoch"])
        scan = json.loads(row["report"] or "{}")
        pending = json.loads(row["pending"] or "{}")
        if (raw.get("epoch") == row["epoch"] and raw.get("previous") == scan.get("id")
                and isinstance(raw.get("report"), dict) and (new := sanitize(raw["report"], clean_deep))
                and new["id"] != scan.get("id")):
            notify_failures(db, host, scan, new, admin, now)
            notify_unknown(db, host, new, admin, now)
            items = new["auto_freed"] + new["measured"] + new["needs_confirm"]
            db.run("""INSERT OR IGNORE INTO dedicated_history(host,site,scan,at,actor,items)
                      VALUES(?,?,?,?,?,?)""", host, site(), new["id"], new.get("at"),
                   row["actor"] if pending else "automatic", json.dumps(items))
            db.run("UPDATE dedicated_cleanup SET report=?,pending=NULL WHERE epoch=?",
                   json.dumps(new), row["epoch"])
            scan, pending = new, {}
        return {"machine_type": labels.DEDICATED, "dedicated": dict(
            protocol=labels.PROTOCOL, machine_type=labels.DEDICATED, primary=site() == "primary",
            worker=worker, device=raw["device"], epoch=row["epoch"], current=scan.get("id"),
            review=pending, line=int(min(limit(host), 1 << 33) * (1 << 30)))}
