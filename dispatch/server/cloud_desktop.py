"""Only the RustDesk endpoint and public key cross sites. Passwords stay at the owning site."""
import base64
import re
import secrets
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from common import config, machine
from server import audit_events, i18n, key_vault, own_terminal

SCHEMA = """
CREATE TABLE IF NOT EXISTS cloud_desktops (
 site TEXT NOT NULL, worker_id TEXT NOT NULL, generation TEXT NOT NULL, attempt TEXT NOT NULL,
 state TEXT NOT NULL, step TEXT, error TEXT, desktop_id TEXT, seen TEXT,
 reset INTEGER NOT NULL DEFAULT 0, nonce BLOB, cipher BLOB,
 PRIMARY KEY(site, worker_id));
"""
STEPS = ("check", "index", "desktop", "browser", "icons", "download", "checksum", "rustdesk", "session", "installed")
ERRORS = ("INVALID", "TIMEOUT", "COMMAND", "PERMISSION", "SERVICE", "DELIVERY", "INTERRUPTED", "SERVER_CONFIG",
          "OWNER", "RENDEZVOUS", "CHECKSUM", "DOWNLOAD", "DISK_FULL", "APT", "SYSTEMD")
PASSWORD = re.compile("[A-HJKMNP-Za-km-np-z2-9]{16}")
ID = re.compile("[0-9]{6,16}")
PATH = "/v1/workers/{worker_id}/desktop"


def mode():
    return config.get("ROAN_CLOUD_DESKTOP").strip().lower()


def enabled():
    return mode() in ("1", "true", "yes", "on", "manual")


def validated(opts):
    if not isinstance(opts, dict) or set(opts) != {"server", "key"}:
        return None
    host, key = opts["server"], opts["key"]
    if not isinstance(host, str) or not isinstance(key, str) or len(host) > 259:
        return None
    if host or key:
        if (not re.fullmatch(r"[a-zA-Z0-9._-]+(:[0-9]{1,5})?", host)
                or ":" in host and not 1 <= int(host.split(":")[1]) <= 65535
                or not re.fullmatch(r"[A-Za-z0-9+/]{43}=", key)
                or base64.b64encode(base64.b64decode(key)).decode() != key):
            return None
    return dict(server=host, key=key)


SERVER = "ROAN_RUSTDESK_SERVER"
KEY = "ROAN_RUSTDESK_KEY"


class Primary:
    """Reload the pair together outside heartbeat transactions. Never change process-wide settings."""
    def __init__(self, db):
        self.db = db
        self.stamp = self.override = None
        self.refresh()

    def read(self):
        if self.override is not None:
            return validated(self.override)
        if not config.explicit(SERVER):
            return None
        return validated(dict(server=config.get(SERVER).strip(), key=config.get(KEY).strip()))

    def refresh(self):
        try:
            stat = config.ENV_FILE.stat()
            stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            stamp = ()
        except OSError:
            return
        if stamp == self.stamp:
            return
        try:
            values = config.parse_env_file(config.ENV_FILE)
        except (OSError, UnicodeError):
            return
        # load_env also copied file values into os.environ at startup. Don't resurrect
        # a removed key from there or switch an installed fleet to public servers by accident.
        if self.override is not None or SERVER in values or KEY in values:
            self.override = dict(server=values.get(SERVER), key=values.get(KEY))
        self.stamp = stamp


def primary_settings(db):
    source = getattr(db, "desktop_primary", None)
    return source.read() if source is not None else None


def settings(s):
    if s.db.cloud.primary:
        return primary_settings(s.db)
    mirror = getattr(s.db, "mirror_models", None)
    if mirror and mirror.site == s.db.cloud.local:
        return mirror.desktop
    return None


def addresses(rid, server, key):
    # The ID field splits at ?key= literally. Dart's Uri.queryParameters URL-decodes the URI.
    target = rid + ("@" + server if server else "")
    return {"address": target + ("?key=" + key if key else ""),
            "url": "rustdesk://connect/" + target + ("?key=" + quote(key, safe="") if key else "")}


def site(s):
    return "cloud-desktop:" + s.agent_key_site()


def row(s, wid):
    return s.db.one("SELECT * FROM cloud_desktops WHERE site=? AND worker_id=?", site(s), wid)


def language(s, worker):
    # The console normally stores the language per member, not per host.
    if configured := i18n.known(config.get("ROAN_LANGUAGE")):
        return configured
    owner = (worker.get("owner_member_id") if own_terminal.mode(s.db) == "shared" else
             own_terminal.owner_of(s.db, worker["host"], for_dispatch=True))
    member = s.db.one("""SELECT ui_lang,ui_lang_seen FROM members WHERE project=?
                        AND (instance_id=? OR role='admin') AND (ui_lang IS NOT NULL OR ui_lang_seen IS NOT NULL)
                        ORDER BY instance_id=? DESC, created_at, email LIMIT 1""", s.project(), owner, owner) or {}
    return i18n.known(member.get("ui_lang") or member.get("ui_lang_seen")) or "zh"


def heartbeat(s, worker, report):
    if not enabled() or not isinstance(report, dict) or report.get("version") != 1:
        return {}
    wid = worker["id"]
    manual = report.get("manual") is True
    if not machine.is_cloud_host(worker["host"]) or (mode() == "manual" and not manual):
        return {}
    if not s.db.one("SELECT 1 FROM worker_tokens WHERE worker_id=? AND revoked_at IS NULL", wid):
        return {}
    current = row(s, wid)
    if not current:
        s.db.run("""INSERT OR IGNORE INTO cloud_desktops(site,worker_id,generation,attempt,state)
                    VALUES(?,?,?,?,'pending')""", site(s), wid, secrets.token_hex(16), secrets.token_hex(16))
        current = row(s, wid)
    if report.get("generation") == current["generation"] and report.get("attempt") == current["attempt"]:
        state = report.get("state")
        step = report.get("step") if report.get("step") in STEPS else None
        error = report.get("error") if report.get("error") in ERRORS else None
        rid = report.get("id")
        if not isinstance(rid, str) or not ID.fullmatch(rid):
            rid = None
        if state == "changed" or current["state"] == "changed":
            s.db.run("""UPDATE cloud_desktops SET state='changed', error=NULL, seen=?, nonce=NULL,
                     cipher=NULL,reset=0,desktop_id=coalesce(?,desktop_id) WHERE site=? AND worker_id=?""",
                     s.now(), rid, site(s), wid)
        elif state in ("installing", "failed", "ready"):
            if state == "ready" and (not current["cipher"] or not rid):
                state, error = "failed", "DELIVERY"
            if state == "failed" and error == "DELIVERY" and current["cipher"]:
                # A lost receipt after a successful single POST is confirmed by the next offer.
                state, error = current["state"], current["error"]
            s.db.run("""UPDATE cloud_desktops SET state=?,step=?,error=?,desktop_id=coalesce(?,desktop_id),
                        seen=? WHERE site=? AND worker_id=?""", state, step, error, rid, s.now(), site(s), wid)
        current = row(s, wid)
    opts = settings(s)
    if opts is None:
        return {}
    return {"desktop": dict(opts, language=language(s, worker), generation=current["generation"], attempt=current["attempt"],
                            changed=current["state"] == "changed", stored=bool(current["cipher"]),
                            reset=bool(current["reset"]))}


def visible_ids(s, user, wid=None):
    """Live site membership and an enrolled cloud machine. Never infer ownership from dispatch access."""
    if not enabled() or user.get("via") != "session" or not user.get("email"):
        return set()
    args = [site(s)]
    sql = """SELECT w.id,w.host,w.owner_email,w.owner_member_id FROM cloud_desktops d
             JOIN workers w ON w.id=d.worker_id WHERE d.site=?
             AND EXISTS (SELECT 1 FROM worker_tokens t WHERE t.worker_id=w.id AND t.revoked_at IS NULL)"""
    if wid is not None:
        sql += " AND w.id=?"
        args.append(wid)
    rows = [w for w in s.db.all(sql, *args) if machine.is_cloud_host(w["host"])]
    if user.get("role") == "admin":
        return {w["id"] for w in rows}
    mid = s.member_instance(user["email"])
    if not mid or not rows:
        return set()
    if own_terminal.mode(s.db) != "shared":
        host = own_terminal.terminal_of(s.db, mid, for_dispatch=True)
        return {w["id"] for w in rows if w["host"] == host}
    return {w["id"] for w in rows if w["owner_member_id"] == mid and w["owner_email"] == user["email"]}


def require(s, wid, user=None):
    if user is not None and wid not in visible_ids(s, user, wid):
        if user.get("role") != "admin" or user.get("via") != "session":
            raise HTTPException(403, {"error_code": "DESKTOP_FORBIDDEN"})
        raise HTTPException(404, {"error_code": "DESKTOP_UNAVAILABLE"})
    current = row(s, wid) if enabled() else None
    worker = s.db.one("SELECT host FROM workers WHERE id=?", wid) if current else None
    if not worker or not machine.is_cloud_host(worker["host"]):
        raise HTTPException(404, {"error_code": "DESKTOP_UNAVAILABLE"})
    return current


def available(s, current):
    return bool(current["cipher"] and current["state"] == "ready"
                and current["seen"] and current["seen"] >= s.now(-90) and settings(s) is not None)


def reveal(s, wid, user):
    with s.db.conn.transaction():
        current = require(s, wid, user)
        if not available(s, current):
            raise HTTPException(409, {"error_code": "DESKTOP_PASSWORD_UNAVAILABLE"})
        try:
            value = key_vault.decrypt(s.agent_key_db_path(), site(s), wid, current["generation"],
                                      key_vault.ALG, current["nonce"], current["cipher"])
        except key_vault.KeyVaultUnavailable:
            raise s.key_vault_error() from None
        audit_events.record(s.db, "desktop.password.show", wid)
    return value


def store(s, data):
    wid = data["worker_id"]
    rid, value = data.get("id"), data.get("password")
    if (not isinstance(rid, str) or not ID.fullmatch(rid) or not isinstance(value, str)
            or not PASSWORD.fullmatch(value) or not all(any(test(c) for c in value)
                                                        for test in (str.islower, str.isupper, str.isdigit))):
        raise HTTPException(422, {"error_code": "BAD_DESKTOP_INPUT"})
    with s.db.conn.transaction():
        current = require(s, wid)
        if (data.get("generation") != current["generation"] or data.get("attempt") != current["attempt"]
                or current["cipher"] or current["state"] == "changed" or settings(s) is None):
            raise HTTPException(409, {"error_code": "DESKTOP_STALE"})
        had = s.db.one("SELECT 1 FROM cloud_desktops WHERE site=? AND cipher IS NOT NULL LIMIT 1", site(s))
        try:
            nonce, cipher = key_vault.encrypt(s.agent_key_db_path(), site(s), wid, current["generation"],
                                              value, create=not had)
        except key_vault.KeyVaultUnavailable:
            raise s.key_vault_error() from None
        online = data.get("online") is True
        s.db.run("""UPDATE cloud_desktops SET nonce=?,cipher=?,desktop_id=?,state=?,
                    step='installed',error=?,seen=?,reset=0 WHERE site=? AND worker_id=?""",
                 nonce, cipher, rid, "ready" if online else "failed", None if online else "RENDEZVOUS",
                 s.now(), site(s), wid)
    return {"ok": True}


def router(s):
    routes = APIRouter()

    def admin(user=Depends(s.admin_auth)):
        if user.get("via") != "session" or not user.get("email"):
            raise HTTPException(403, {"error_code": "ADMIN_SESSION_REQUIRED"})
        return user

    @routes.post("/w/cloud-desktop/password", dependencies=[Depends(s.worker_auth)])
    async def receive(request: Request):
        if not getattr(request.state, "enrollment", None):
            raise HTTPException(403, {"error_code": "ENROLLMENT_REQUIRED"})
        # Read directly so validation errors cannot include the submitted body.
        return store(s, await request.json())

    @routes.get(PATH)
    def status(worker_id: str, user=Depends(s.api_auth)):
        current = require(s, worker_id, user)
        result = {k: current[k] for k in ("state", "step", "error", "seen")}
        result.update(id=current["desktop_id"], revision=current["generation"], has_password=available(s, current),
                      changed=current["state"] == "changed")
        if result["changed"]:
            result["message"] = "已在机器上改过"
        opts = settings(s)
        if opts is None:
            result.update(state="failed", error="SERVER_CONFIG", has_password=False)
        elif result["id"]:
            result.update(addresses(result["id"], **opts))
        return JSONResponse(result, headers=s.KEY_SECRET_HEADERS)

    @routes.post(PATH + "/show")
    def show(worker_id: str, user=Depends(s.api_auth)):
        value = reveal(s, worker_id, user)
        return JSONResponse({"password": value}, headers=s.KEY_SECRET_HEADERS)

    @routes.post(PATH + "/reset")
    def reset(worker_id: str, user=Depends(s.api_auth)):
        with s.db.conn.transaction():
            require(s, worker_id, user)
            revision = secrets.token_hex(16)
            s.db.run("""UPDATE cloud_desktops SET generation=?,nonce=NULL,cipher=NULL,reset=1,
                        state='resetting',error=NULL WHERE site=? AND worker_id=?""",
                     revision, site(s), worker_id)
            audit_events.record(s.db, "desktop.password.reset", worker_id)
        return {"state": "resetting", "revision": revision}

    @routes.post(PATH + "/retry")
    def retry(worker_id: str, user=Depends(admin)):
        with s.db.conn.transaction():
            current = require(s, worker_id, user)
            if current["state"] != "failed" or current["error"] == "DELIVERY":
                raise HTTPException(409, {"error_code": "DESKTOP_RETRY_UNAVAILABLE"})
            s.db.run("""UPDATE cloud_desktops SET attempt=?,state='pending',error=NULL
                        WHERE site=? AND worker_id=?""", secrets.token_hex(16), site(s), worker_id)
        return {"state": "pending"}

    return routes
