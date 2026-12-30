"""Hosted storage is the original S3 ("origin") or R2 ("cloud"). A self-managed installation writes
to its own disk ("local") by default or to its own S3 ("origin").

New files go to R2 as soon as the primary site has one that passed its test, unless an administrator of the primary
site chose the original storage (choose()); the choice counts for every site at once. Every row that names an object also
says which storage holds it, so files written before the switch are read, and deleted when they expire, where they
are. Only the primary site holds a key. A mirror site's rows always say "origin", which there means "through the main
site": the main site's own ledger knows the storage.

AGENT_RUNTIME_ATTACHMENT_STORE=origin (server environment, for an emergency) forces the original storage whatever was
chosen. Either way what is already in R2 stays readable."""
import copy
import json
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from common import config
from common.object_store import S3, StorageError
from server.local_store import LOCAL

ORIGIN, CLOUD = "origin", "cloud"
SWITCH = "AGENT_RUNTIME_ATTACHMENT_STORE"
DOWN, RESTART = "ORIGIN_UNREACHABLE", "UPLOAD_RESTART"
DOWN_TEXT = "原存储暂时连不上"
RESTART_TEXT = "附件存储已切换，请重新上传此文件"
PENDING_TEXT = "附件存储配置未同步，附件暂不可用"
STATE = "storage-origin"        # meta: {"down": the original storage did not answer, "extra": [origins], "main_down": bool}
CHOICE = "attachment-store"     # meta: "origin" when chosen on the settings page; no row: R2
LATER = 600                     # seconds between two tries to delete from a storage that does not answer
SITE = re.compile(r"https?://[A-Za-z0-9.\-\[\]:]{1,250}")
# Objects that are no longer anyone's file: deleted, or an upload that began again on the other storage.
SCHEMA = """
CREATE TABLE IF NOT EXISTS storage_leftovers(
 store TEXT NOT NULL, key TEXT NOT NULL, upload TEXT NOT NULL DEFAULT '', object INTEGER NOT NULL DEFAULT 1,
 due TEXT NOT NULL, PRIMARY KEY(store,key,upload)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS storage_leftovers_due ON storage_leftovers(due);
CREATE TABLE IF NOT EXISTS relay_snapshots(
 mirror TEXT, id TEXT, store TEXT NOT NULL, PRIMARY KEY(mirror,id)) WITHOUT ROWID;
"""
COLUMN = [("store", "TEXT NOT NULL DEFAULT 'origin'")]
TABLES = ("attachments", "relay_objects", "work_snapshots", "task_file_cleanup", "rescue_files")


def place(client) -> str:
    return getattr(client, "place", ORIGIN)


def home(row) -> str:
    return row.get("store") or ORIGIN


def control(db):
    found = getattr(db, "cloud", None)
    return found if found is not None and (found.primary or config.self_managed()) else None


def pending(db):
    if config.self_managed():
        return False
    found = control(db)
    return bool(getattr(found, "r2_pending", False) and found.refresh_r2())


def cloud(db) -> S3:
    """The client for files that are in R2, whatever new files use."""
    if pending(db):
        raise StorageError("STORAGE_CONFIG", PENDING_TEXT)
    found = control(db)
    store = found and found.store
    if not store:
        raise StorageError("STORAGE_CONFIG", "附件存储配置不可用，请联系管理员")
    kept = getattr(found, "attachments", None)
    if not kept or kept[0] is not store:
        client = store.client()
        client.timeout, client.place = 30, CLOUD
        kept = found.attachments = (store, client)
    return kept[1]


def forced() -> bool:
    return config.get(SWITCH).strip().lower() == ORIGIN


def destination(db):
    if config.self_managed():
        selected = config.get(SWITCH).strip().lower() or LOCAL
        if selected in ("s3", ORIGIN):
            return ORIGIN
        if selected != LOCAL:
            raise StorageError("STORAGE_CONFIG")
        return LOCAL
    return CLOUD if writes_cloud(db) else ORIGIN


def writes_cloud(db) -> bool:
    if config.self_managed():
        return False
    if pending(db):
        raise StorageError("STORAGE_CONFIG", PENDING_TEXT)
    if forced():
        return False
    found = control(db)
    if not found or db.one("SELECT 1 FROM meta WHERE key=? AND value=?", CHOICE, ORIGIN):
        return False
    if found.store_error:       # the file is there but cannot be used: never fall back to the other storage unsaid
        raise StorageError("STORAGE_CONFIG", "附件存储配置不可用，请联系管理员")
    return bool(found.store and found.store.tested_at)


def choice(db) -> dict:
    """For the settings page of the primary site. available: there is an R2 to choose between."""
    if config.self_managed():
        # The customer's cloud space is separate from the configured attachment destination.
        try:
            store = destination(db)
        except StorageError:
            store = None
        return {"store": store, "forced": True, "available": False}
    found = control(db)
    try:
        now = destination(db)
    except StorageError:
        now = CLOUD
    return {"store": now, "forced": forced(), "available": bool(found and (found.store or found.store_error))}


def choose(db, where) -> None:
    """The caller has tested the storage. Files stay where they are; unfinished uploads begin again."""
    if where == ORIGIN:
        db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", CHOICE, ORIGIN)
    else:
        db.run("DELETE FROM meta WHERE key=?", CHOICE)


def probe_origin(app):
    """Write, read and delete one small object on the original storage. The reason it cannot be used, or None."""
    try:
        client = app.storage_at(ORIGIN)
        if not isinstance(client, S3):
            raise StorageError("STORAGE_CONFIG")
    except (HTTPException, StorageError):
        return "原存储的访问凭据不可用，没有切换"
    client = copy.copy(client)
    client.timeout = 10
    c = app.storage_conf()
    key, data = f"{c['prefix']}/{c['project']}/storage-check/{secrets.token_hex(16)}", secrets.token_bytes(64)
    problem = "原存储写入测试失败，没有切换"
    try:
        client.request("PUT", key, body=data, content_type="application/octet-stream")
        problem = "原存储读取测试失败，没有切换"
        r = client.request("GET", key)
        if r.status_code != 200 or r.content != data:
            raise StorageError("STORAGE_INVALID_RESPONSE")
        problem = "原存储删除测试失败，没有切换"
        client.delete(key)
        if client.request("GET", key).status_code != 404:
            raise StorageError("STORAGE_INVALID_RESPONSE")
    except StorageError as exc:
        leave(app, ORIGIN, key)     # it may be there all the same
        return "原存储连不上，没有切换" if exc.code == "STORAGE_UNREACHABLE" else problem
    return None


def of(app, row):
    """The client that reaches this row's object (a mirror site: the relay)."""
    from server import attachment_relay
    want = row if isinstance(row, str) else home(row)
    if config.self_managed():
        return app.storage_at(want)
    try:
        client = app.storage()
    except HTTPException:
        try:
            current = CLOUD if writes_cloud(app.db) else ORIGIN
        except StorageError:
            current = CLOUD
        if want == current:
            raise
        client = None           # only the other storage is unusable
    if client is None or (not isinstance(client, attachment_relay.Client) and place(client) != want):
        return app.storage_at(want)
    return client


def error():
    return HTTPException(503, {"error_code": DOWN, "error_msg": DOWN_TEXT})


def restart_error():
    return HTTPException(409, {"error_code": RESTART, "error_msg": RESTART_TEXT})


def said(exc):
    """The answer for the caller when a failure is about the original storage or a moved upload; else None."""
    why = getattr(exc, "stage", None) or getattr(exc, "code", None)
    return error() if why in ("ORIGIN", DOWN) else restart_error() if why in ("RESTART", RESTART) else None


# ---- uploads by a page, which the storage has to allow for the site's address (CORS)

CORS_TEXT = "附件存储尚未允许网页直接上传，请联系管理员设置跨域规则"
CORS_ALLOWED, CORS_REFUSED = 300, 60        # seconds one answer is used
_cors, _cors_lock = {}, threading.Lock()


def _page_allowed(url, origin):
    """One preflight, as a browser would send it. None: no usable answer. Nothing on the storage is changed."""
    try:
        r = httpx.options(url, timeout=5, follow_redirects=False, trust_env=False, headers={
            "Origin": origin, "Access-Control-Request-Method": "PUT", "Access-Control-Request-Headers": "content-type"})
    except (httpx.HTTPError, httpx.InvalidURL):
        return None
    if r.status_code >= 500 or r.status_code == 429:
        return None
    said = {name: {v.strip().lower() for v in r.headers.get("access-control-allow-" + name, "").split(",")}
            for name in ("origin", "methods", "headers")}
    return (r.is_success and bool(said["origin"] & {"*", origin.lower()}) and bool(said["methods"] & {"*", "put"})
            and bool(said["headers"] & {"*", "content-type"}))


def page_of(request):
    """The address of this site's own page when a browser sent the request; else None (IDE, command line, MCP)."""
    origin = request.headers.get("origin", "")
    own = origin and SITE.fullmatch(origin) and urlsplit(origin).netloc.lower() == request.headers.get("host", "").lower()
    return origin if own else None


def check_page(app, page, a, made) -> dict:
    """The new upload `made` (row `a`) unless a browser could not send it: then it is taken back, with the reason."""
    if home(a) == LOCAL:
        return made
    plan = made["upload"]
    url = plan.get("url") or app.part_urls(a, [1])["urls"]["1"]
    u = urlsplit(url)
    store = f"{u.scheme}://{u.netloc}"
    if store == app.storage_origin():       # the original storage works as it always did
        return made
    with _cors_lock:
        known = _cors.get((store, page))
        if not known or known[1] <= time.monotonic():
            allowed = _page_allowed(url, page)
            known = allowed, time.monotonic() + (CORS_ALLOWED if allowed else CORS_REFUSED)
            if len(_cors) > 100:
                _cors.clear()
            _cors[store, page] = known
    if known[0] is False:
        app.drop_attachment(a)
        raise HTTPException(409, {"error_code": "UPLOAD_CORS", "error_msg": CORS_TEXT})
    return made


# ---- the original storage, once new files go elsewhere

def state(db) -> dict:
    row = db.one("SELECT value FROM meta WHERE key=?", STATE)
    return json.loads(row["value"]) if row else {}


def note(db, **values) -> None:
    before = state(db)
    after = {k: v for k, v in (before | values).items() if v}
    if after == before:
        return
    if after:
        db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", STATE, json.dumps(after))
    else:
        db.run("DELETE FROM meta WHERE key=?", STATE)


def down(db) -> bool:
    return bool(state(db).get("down"))


def unreachable(app, row) -> bool:
    """This object is on the original storage, which is no longer written to and did not answer."""
    return home(row) == ORIGIN and down(app.db)


def lost(app, row) -> bool:
    """unreachable(), and for a mirror site what the main site says of this file."""
    from server import attachment_relay
    if unreachable(app, row):
        return True
    if not state(app.db).get("main_down"):
        return False
    try:
        client = app.storage()
        if isinstance(client, attachment_relay.Client):
            client.call("view", row)
    except HTTPException:
        pass
    except StorageError as exc:
        return "ORIGIN" in (getattr(exc, "stage", None), exc.code)
    return False


def used(db, store) -> bool:
    """Is any object still there, or any deletion still owed?"""
    return any(db.one(f"SELECT 1 FROM {table} WHERE store=? AND {live} LIMIT 1", store) for table, live in (
        ("attachments", "status!='deleted'"), ("relay_objects", "state!='deleted'"), ("work_snapshots", "1"),
        ("task_file_cleanup", "1"), ("rescue_files", "1"), ("relay_snapshots", "1"), ("storage_leftovers", "1")))


def origins(app) -> list:
    """Every storage address this site's links may point to."""
    found = [app.storage_origin()]
    if config.self_managed():
        from server import local_store
        try:
            found.append(local_store.origin())
        except StorageError:
            pass
    if app.db is not None:  # The public admin page can be served without starting the database.
        found.extend(state(app.db).get("extra", []))
        store = getattr(control(app.db), "store", None)
        if store:
            found.append(store.origin)
    return [o for o in dict.fromkeys(found) if isinstance(o, str) and SITE.fullmatch(o)]


# ---- deleting without waiting for a storage nobody writes to any more

def leave(app, store, key, upload=None, *, only_upload=False) -> None:
    app.db.run("""INSERT INTO storage_leftovers(store,key,upload,object,due) VALUES(?,?,?,?,?)
                  ON CONFLICT(store,key,upload) DO UPDATE SET object=max(object,excluded.object)""",
               store, key, upload or "", int(not only_upload), app.now())


def reuse(db, store, key) -> None:
    """The key is about to be written on this storage again: an older deletion must not take the new object."""
    db.run("DELETE FROM storage_leftovers WHERE store=? AND key=? AND upload=''", store, key)
    db.run("UPDATE storage_leftovers SET object=0 WHERE store=? AND key=?", store, key)


def sweep(app) -> None:
    db, prefix = app.db, app.storage_conf()["prefix"] + "/"
    skip = down(db)
    for row in db.all("SELECT * FROM storage_leftovers WHERE due<=? ORDER BY due LIMIT 50", app.now()):
        where = row["store"], row["key"], row["upload"]
        done = False
        if not (skip and row["store"] == ORIGIN):
            try:
                if not row["key"].startswith(prefix) or ".." in row["key"].split("/"):
                    raise StorageError("STORAGE_SCOPE")
                client = app.storage_at(row["store"])
                if row["upload"]:
                    client.abort_multipart(row["key"], row["upload"])
                current = db.one("SELECT object FROM storage_leftovers WHERE store=? AND key=? AND upload=?", *where)
                if current and current["object"]:
                    client.delete(row["key"])
                done = True
            except (HTTPException, StorageError) as exc:
                skip = skip or (row["store"] == ORIGIN and getattr(exc, "code", "") == "STORAGE_UNREACHABLE")
        if done:
            db.run("DELETE FROM storage_leftovers WHERE store=? AND key=? AND upload=?", *where)
        else:
            db.run("UPDATE storage_leftovers SET due=? WHERE store=? AND key=? AND upload=?", app.now(LATER), *where)


def begin_again(app, client, key, mime, multipart):
    """An upload that was not finished starts again on `client`; its parts on the other storage are never used."""
    reuse(app.db, place(client), key)
    return client.start_multipart(key, mime) if multipart else None


def restart(app, client, row, mime) -> dict:
    """begin_again() for a row of `attachments`; the row as it is now."""
    db, key = app.db, row["key"]
    fresh = begin_again(app, client, key, mime, bool(row["upload_id"]))
    with db.conn.transaction():
        changed = db.run("""UPDATE attachments SET store=?,upload_id=? WHERE id=? AND status='uploading' AND store=?
                            AND upload_id IS ?""", place(client), fresh, row["id"], home(row), row["upload_id"]).rowcount
        if changed:
            db.run("UPDATE kept_transfers SET parts='{}' WHERE aid=?", row["id"])
            leave(app, home(row), key, row["upload_id"])
        elif fresh:
            leave(app, place(client), key, fresh, only_upload=True)
    if not changed:             # another request moved or finished it first
        raise restart_error()
    return row | {"store": place(client), "upload_id": fresh, "parts": "{}"}
