"""Site-local machine identity. Pool membership and public/private scheduling never grant file access."""
import uuid

from fastapi import HTTPException

from common import config, dedicated as labels
from server import console_batch, onboard

SCHEMA = """
CREATE TABLE IF NOT EXISTS machine_type_sites(site TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS machine_type_keys(
 site TEXT, ref TEXT, machine TEXT NOT NULL, kind TEXT NOT NULL, locked INTEGER NOT NULL,
 PRIMARY KEY(site,ref));
CREATE INDEX IF NOT EXISTS machine_type_group ON machine_type_keys(site,machine);
CREATE TABLE IF NOT EXISTS dedicated_notices(
 site TEXT, host TEXT, identity TEXT, PRIMARY KEY(site,host,identity));
"""


def site():
    if onboard.primary_site():
        return "primary"
    names = {v.strip().lower() for v in config.get("AGENT_RUNTIME_PUBLIC_HOST").split(",") if v.strip()}
    return "mirror:" + ",".join(sorted(names))


def ready(db):
    key = site()
    if getattr(db, "machine_type_site", None) != key or not db.one(
            "SELECT 1 FROM machine_type_sites WHERE site=?", key):
        return False
    if key == "primary":
        return db.one("""SELECT count(*) n FROM machine_type_keys WHERE site=? AND kind=? AND locked=1
                         AND ref IN (?,?,?,?)""", key, labels.SHARED, *protected_keys())["n"] == 4
    return True


def protected_keys():
    return {ref for n, host in labels.PRIMARY_SHARED.items() for ref in ("h:" + host, "n:" + str(n))}


def clear_commands(db, machine):
    db.run("""DELETE FROM dedicated_cleanup WHERE site=? AND 'h:'||host IN
              (SELECT ref FROM machine_type_keys WHERE site=? AND machine=?)""", site(), site(), machine)


def _identify(db, host, num, worker, alias, device):
    """Resolve aliases without recording them. Shared development takes precedence."""
    key = site()
    refs = {"h:" + host}
    if alias:
        refs.add("h:" + alias)
    if num is not None:
        refs.add("n:" + str(num))
    if worker:
        refs.add("w:" + worker)
    if device:
        refs.add("d:" + device)
    rows = db.all("SELECT * FROM machine_type_keys WHERE site=? AND ref IN (" +
                  ",".join("?" for _ in refs) + ")", key, *refs)
    locked = (key == "primary" and bool(refs & protected_keys())) or any(r["locked"] for r in rows)
    shared = locked or any(r["kind"] != labels.DEDICATED for r in rows)
    kind = labels.SHARED if shared else labels.DEDICATED
    return refs, rows, kind, locked


def preview(db, worker, device):
    """Only report the worker's type. Do not bind a new name/device, issue a lease or acknowledge a scan."""
    row = db.one("""SELECT w.host,m.num FROM workers w LEFT JOIN machines m ON w.host=m.host
                    WHERE w.id=?""", worker)
    if not row or not ready(db) or not lookup(db, row["host"]):
        return {}
    _, _, kind, _ = _identify(db, row["host"], row["num"], worker, None, device)
    return {"machine_type": kind}


def _bind(db, host, num=None, worker=None, alias=None, device=None):
    key = site()
    refs, rows, kind, locked = _identify(db, host, num, worker, alias, device)
    ids = {r["machine"] for r in rows}
    ident = min(ids) if ids else uuid.uuid4().hex
    if len(ids) > 1 or any(r["kind"] != kind or bool(r["locked"]) != locked for r in rows):
        for old in ids:
            clear_commands(db, old)
            db.run("UPDATE machine_type_keys SET machine=?,kind=?,locked=? WHERE site=? AND machine=?",
                   ident, kind, int(locked), key, old)
    for ref in refs - {r["ref"] for r in rows}:
        db.run("INSERT INTO machine_type_keys VALUES(?,?,?,?,?)", key, ref, ident, kind, int(locked))
    return kind


def initialize(db):
    db.machine_type_site = None
    db.conn.executescript(SCHEMA)
    key = site()
    with db.conn.transaction():
        first = not db.one("SELECT 1 FROM machine_type_sites LIMIT 1")
        known = db.one("SELECT 1 FROM machine_type_sites WHERE site=?", key)
        if key == "primary":
            for num, host in labels.PRIMARY_SHARED.items():
                _bind(db, host, num)
        # Do not import another site's machines from a copied database.
        if first:
            # Only the inventory and resumable commands changed protocol. Keep past receipts.
            old_site = (config.get("AGENT_RUNTIME_PUBLIC_HOST") or "").strip().lower()
            db.run("UPDATE dedicated_history SET site=? WHERE site=?", key, old_site)
            db.run("DELETE FROM dedicated_cleanup WHERE site=?", old_site)
            for row in db.all("SELECT host,num FROM machines WHERE host IS NOT NULL"):
                _bind(db, row["host"], row["num"])
            for row in db.all("""SELECT m.host,m.worker_id,t.bound_host FROM worker_meta m
                                 LEFT JOIN worker_tokens t USING(worker_id) WHERE m.host IS NOT NULL
                                 UNION SELECT host,id,NULL FROM workers WHERE host IS NOT NULL"""):
                _bind(db, row["host"], worker=row["worker_id"], alias=row["bound_host"])
        if not known:
            db.run("DELETE FROM dedicated_cleanup WHERE site=?", key)
            db.run("INSERT INTO machine_type_sites VALUES(?)", key)
    db.machine_type_site = key


def bind(db, host, *, worker=None, alias=None, device=None):
    if not ready(db):
        return
    with db.conn.transaction():
        num = (db.one("SELECT num FROM machines WHERE host=?", host) or {}).get("num")
        return _bind(db, host, num, worker, alias, device)


def lookup(db, host):
    key = site()
    if getattr(db, "machine_type_site", None) != key:
        return
    batch = console_batch.current()
    if batch:
        return batch.get(("cleanup_types", key), lambda: {r["ref"][2:]: r for r in db.all(
            "SELECT * FROM machine_type_keys WHERE site=? AND ref LIKE 'h:%'", key)}).get(host)
    return db.one("SELECT * FROM machine_type_keys WHERE site=? AND ref=?", key, "h:" + host)


def check_site(db, host):
    if not lookup(db, host) and db.one("SELECT 1 FROM machine_type_keys WHERE ref=? AND site!=?",
                                       "h:" + host, site()):
        raise HTTPException(404, "未知机器")


def kind(db, host):
    return (lookup(db, host) or {}).get("kind", labels.SHARED)


def switch(db, host, enabled):
    row = lookup(db, host)
    if not ready(db) or not row:
        raise HTTPException(409, "机器类型尚未就绪")
    if row["locked"] and enabled:
        raise HTTPException(409, "主站保护的共享开发机不能改为专用机器")
    target = labels.DEDICATED if enabled else labels.SHARED
    if row["kind"] != target:
        clear_commands(db, row["machine"])
        db.run("UPDATE machine_type_keys SET kind=? WHERE site=? AND machine=?", target, site(), row["machine"])
