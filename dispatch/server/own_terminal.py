"""Mirror-local terminal ownership. No scheduler, quota or billing decisions live here.

A claim is per logical host, not per worker process. A member is always identified by
their membership instance. The older owner columns alone are never proof of a claim.
"""
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from common import config
from server import i18n, releases

# A site without an explicit selection stays shared.
ready = True

SCHEMA = """
CREATE TABLE IF NOT EXISTS own_terminal_claims(
    host TEXT PRIMARY KEY, member_id TEXT NOT NULL UNIQUE,
    releasing INTEGER NOT NULL DEFAULT 0, next_member_id TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS own_terminal_holds(
    host TEXT PRIMARY KEY, pool_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS own_terminal_audit(
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
    host TEXT, previous TEXT, value TEXT);
CREATE TABLE IF NOT EXISTS own_terminal_reminders(
    member_id TEXT PRIMARY KEY, sent_at TEXT NOT NULL, seen INTEGER NOT NULL DEFAULT 0);
CREATE TRIGGER IF NOT EXISTS own_terminal_removed AFTER DELETE ON members
BEGIN
    DELETE FROM own_terminal_claims WHERE member_id=OLD.instance_id;
    UPDATE own_terminal_claims SET next_member_id=NULL WHERE next_member_id=OLD.instance_id;
    DELETE FROM own_terminal_reminders WHERE member_id=OLD.instance_id;
END;
"""


def available(db):
    # Plan.start sets this only for a verified installation, never from a request header.
    site = getattr(getattr(db, "plan", None), "site", None)
    return bool(ready and (config.standalone() or (site and site.name != "main")))


def mode(db):
    if available(db):
        row = db.one("SELECT value FROM meta WHERE key='own_terminal_mode'")
        if row and row["value"] in ("preparing", "exclusive"):
            return row["value"]
    return "shared"


def terminal_of(db, member, *, for_dispatch=False):
    """Host for an instance id, current member email or member row. Use ids for stored orders.
    for_dispatch excludes a draining host immediately, without breaking an existing lease.
    """
    if not member or mode(db) == "shared":
        return None
    if isinstance(member, dict):
        member = member.get("instance_id") or member.get("member_id") or member.get("email")
    if member and "@" in member:
        from server import app
        row = db.one("""SELECT c.host,c.releasing FROM own_terminal_claims c
                        JOIN members m ON m.instance_id=c.member_id
                        WHERE m.project=? AND m.email=?""", app.project(), member)
    else:
        row = db.one("SELECT host,releasing FROM own_terminal_claims WHERE member_id=?", member)
    return row["host"] if _current(db, row, for_dispatch) else None


def owner_of(db, host, *, for_dispatch=False):
    """Return the claiming membership instance id, never a reusable address or display name."""
    if not host or mode(db) == "shared":
        return None
    row = db.one("SELECT host,member_id,releasing FROM own_terminal_claims WHERE host=?", host)
    return row["member_id"] if _current(db, row, for_dispatch) else None


def _current(db, row, for_dispatch):
    return row and (not row["releasing"] or (not for_dispatch and _busy(db, row["host"])))


def _busy(db, host):
    return db.one("""SELECT 1 FROM tasks t LEFT JOIN workers w ON w.id=t.worker_id
        WHERE t.kind='run' AND t.status IN ('leased','running')
        AND (t.worker_host=? OR w.host=?) LIMIT 1""", host, host)


def _audit(s, actor, action, host=None, previous=None, value=None):
    if action == "mode" or mode(s.db) == "exclusive":
        s.db.conn.after_commit(s.db.lease_wakeup.notify)
    s.db.run("""INSERT INTO own_terminal_audit(at,actor,action,host,previous,value)
                VALUES(?,?,?,?,?,?)""", s.now(), actor, action, host, previous, value)


def _fail(code, status=409):
    detail = {"error_code": code}
    if code == "TERMINAL_LIMIT":
        # The same capacity message is also returned to the command-line installer.
        detail["error_msg"] = {
            "zh": "终端数量已用完，请联系平台增加",  # i18n-skip
            "en": "All terminals are in use. Contact support to add more.",
            "ja": "端末数の上限に達しました。追加はサポートにお問い合わせください。",  # i18n-skip
            "ko": "사용 가능한 터미널이 없습니다. 플랫폼에 추가를 요청하세요.",
            "es": "Todos los terminales están en uso. Contacta con soporte para añadir más.",
        }[i18n.asked.get()]
    raise HTTPException(status, detail)


def _member(s, mid):
    row = s.db.one("SELECT email FROM members WHERE project=? AND instance_id=?", s.project(), mid)
    if not row:
        _fail("UNKNOWN_MEMBER", 404)
    return row["email"]


def _free(db, mid):
    if db.one("SELECT 1 FROM own_terminal_claims WHERE member_id=? OR next_member_id=?", mid, mid):
        _fail("ALREADY_CLAIMED")


def _capacity(db, host=None):
    from server import site_plan
    hosts = site_plan.terminals(db)
    limit = db.plan.limit
    if host is not None:
        if host not in hosts:
            _fail("UNKNOWN_MACHINE", 404)
        # Claiming an already admitted machine does not consume an extra seat.
        if host not in hosts[:limit]:
            _fail("TERMINAL_LIMIT")
    else:
        # Redeem and first register are separate HTTP requests. Count an in-flight
        # installation once, even if several processes subsequently join the host.
        reserved = {r["host"] for r in db.all("SELECT host FROM own_terminal_claims")}
        used = len(set(hosts) | reserved)
        if limit is not None and used >= limit:
            _fail("TERMINAL_LIMIT")


def _set_owner(s, host, mid):
    """Update every process together. Never transfer the rights of an enrollment token."""
    email = _member(s, mid) if mid else None
    s.db.run("""UPDATE workers SET owner_email=?,owner_member_id=? WHERE host=? AND
                (owner_email IS NOT ? OR owner_member_id IS NOT ?)""", email, mid, host, email, mid)
    s.db.conn.after_commit(s.db.pages.clear)


def _assign(s, host, mid, actor, previous=None):
    db = s.db
    if previous and not db.one("SELECT 1 FROM workers WHERE host=?", host):
        # Cancel an installation released between redemption and first register.
        # Registered machines keep their credentials, including while draining.
        db.run("""UPDATE worker_tokens SET revoked_at=? WHERE revoked_at IS NULL AND owner_member_id=?
                  AND worker_id IN (SELECT worker_id FROM worker_meta WHERE host=?)""", s.now(), previous, host)
    db.run("DELETE FROM own_terminal_claims WHERE host=?", host)
    if mid:
        db.run("INSERT INTO own_terminal_claims(host,member_id) VALUES(?,?)", host, mid)
        db.run("""UPDATE enroll_codes SET expires_at='' WHERE own_terminal=1 AND used_at IS NULL
                  AND owner_member_id=?""", mid)
        db.run("UPDATE own_terminal_reminders SET seen=1 WHERE member_id=?", mid)
        # Restore only our own automatic withdrawal of a public terminal, never
        # a private machine or an administrator's later pool decision.
        hold = db.one("""SELECT pool_id=(SELECT MAX(id) FROM pool_audit WHERE host=?) AS current
                         FROM own_terminal_holds WHERE host=?""", host, host)
        if hold:
            db.run("DELETE FROM own_terminal_holds WHERE host=?", host)
            if hold["current"]:
                s.record_pool(host, "public", [], actor)
    _set_owner(s, host, mid)
    _audit(s, actor, "assign" if mid else "release", host, previous, mid)


def remove_member(s, mid, actor):
    if not available(s.db):
        return
    s.db.run("""UPDATE enroll_codes SET expires_at='' WHERE own_terminal=1 AND used_at IS NULL
                AND owner_member_id=?""", mid)
    row = s.db.one("SELECT host FROM own_terminal_claims WHERE member_id=?", mid)
    if not row:
        return
    host = row["host"]
    _assign(s, host, None, actor, mid)
    if mode(s.db) == "shared" or not s.db.one("SELECT 1 FROM workers WHERE host=?", host):
        return
    # During preparation the ordinary shared pool is still in use. Withdraw the
    # whole host in the same transaction. Existing leases can renew and finish.
    policy = s.pool_policy(host)["state"]
    if policy in ("public", "private"):
        s.record_pool(host, "offline", [], actor)
        if policy == "public":
            s.db.run("""INSERT OR REPLACE INTO own_terminal_holds(host,pool_id)
                        SELECT host,id FROM pool_audit WHERE host=? ORDER BY id DESC LIMIT 1""", host)


def sweep(s):
    """Complete deferred releases after the last worker on a host finishes, also after restart."""
    db = s.db
    if not available(db) or not db.one("SELECT 1 FROM own_terminal_claims WHERE releasing=1 LIMIT 1"):
        return
    with db.conn.transaction():
        for row in db.all("SELECT * FROM own_terminal_claims WHERE releasing=1"):
            if not _busy(db, row["host"]):
                _assign(s, row["host"], row["next_member_id"], "system", row["member_id"])


def forget(db, host):
    """A removed machine must not pass its claim to a new machine with the same name."""
    if host and available(db):
        db.run("DELETE FROM own_terminal_claims WHERE host=?", host)
        db.run("DELETE FROM own_terminal_holds WHERE host=?", host)


def legacy_change(s, host, mid, actor):
    """Keep the original administrator control from bypassing a claim or a pending release."""
    if not available(s.db):
        return False
    row = s.db.one("SELECT member_id FROM own_terminal_claims WHERE host=?", host)
    if not row or row["member_id"] == mid:
        return False
    if mode(s.db) == "shared":
        forget(s.db, host)
        return False
    change_owner(s, host, mid, actor, expected=row["member_id"])
    return True


def change_owner(s, host, mid, actor, *, expected):
    """Called inside the writer transaction. Compare the owner's instance shown to the admin."""
    db = s.db
    if db.one("SELECT 1 FROM member_terminals WHERE host=?", host):
        _fail("UNKNOWN_MACHINE", 404)
    sweep(s)
    row = db.one("SELECT * FROM own_terminal_claims WHERE host=?", host)
    old = row and row["member_id"]
    if old != expected or (row and row["releasing"]):
        _fail("CLAIM_CHANGED")
    if mid:
        _member(s, mid)
        _capacity(db, host)
        _free(db, mid)
    elif not old:
        _fail("CLAIM_CHANGED")
    if old and _busy(db, host):
        db.run("UPDATE own_terminal_claims SET releasing=1,next_member_id=? WHERE host=?", mid, host)
        _audit(s, actor, "defer", host, old, mid)
        return {"releasing": True}
    _assign(s, host, mid, actor, old)
    return {"releasing": False}


def redeem(s, ec, host, wid):
    """Inside the original atomic code redemption, before replacing any credentials."""
    if not ec["own_terminal"]:
        return
    db, mid = s.db, ec["owner_member_id"]
    if mode(db) == "shared" or _member(s, mid) != ec["owner_email"]:
        _fail("PERSONAL_ENROLL_DISABLED", 403)
    # A member's installation code can only create a new terminal. It must never
    # replace an existing worker's token or join somebody else's pool machine.
    if (s.host_taken(host) or db.one("SELECT 1 FROM worker_meta WHERE worker_id=?", wid)
            or db.one("SELECT 1 FROM workers WHERE id=?", wid)
            or db.one("SELECT 1 FROM worker_tokens WHERE worker_id=?", wid)):
        _fail("HOST_TAKEN")
    sweep(s)
    _free(db, mid)
    _capacity(db)
    _assign(s, host, mid, mid)


def _inventory(s):
    db = s.db
    from server import site_plan
    hosts = site_plan.terminals(db)
    claims = {r["host"]: r for r in db.all("SELECT * FROM own_terminal_claims")}
    # Keep the host visible during the short interval before first registration.
    all_hosts = list(dict.fromkeys([*hosts, *claims]))
    admitted = set(all_hosts[:db.plan.limit])
    machines = {h: {"host": h, "online": False, "owners": set(), "allowed": h in admitted}
                for h in all_hosts}
    versions = {host: set() for host in machines} if config.self_managed() else {}
    for w in db.all("""SELECT host,owner_email,owner_member_id,status,last_heartbeat_at,release_version FROM workers w
            WHERE NOT EXISTS (SELECT 1 FROM worker_tokens WHERE worker_id=w.id)
               OR EXISTS (SELECT 1 FROM worker_tokens WHERE worker_id=w.id AND revoked_at IS NULL)"""):
        m = machines.get(w["host"])
        if m:
            if versions:
                versions[w["host"]].add(releases.display(w["release_version"]))
            m["online"] |= w["status"] != "offline" and s.worker_online(w)
            if w["owner_email"] or w["owner_member_id"]:
                m["owners"].add((w["owner_email"], w["owner_member_id"]))
    for host, m in machines.items():
        if versions:
            m["versions"] = sorted(versions[host]) or [releases.display(None)]
        c = claims.get(host, {})
        owners = m.pop("owners")
        m.update(member_id=c.get("member_id"), releasing=bool(c.get("releasing")),
                 next_member_id=c.get("next_member_id"),
                 original=next(iter(owners)) if len(owners) == 1 else None)
    return list(machines.values())


def _state(s, user, mid):
    db = s.db
    state = mode(db)
    if state == "shared":
        return {"mode": state}
    sweep(s)
    machines = _inventory(s)
    mine = next((m["host"] for m in machines if m["member_id"] == mid), None)
    notice = db.one("SELECT seen FROM own_terminal_reminders WHERE member_id=?", mid)
    result = dict(mode=state, host=mine, used=len(machines), limit=db.plan.limit,
                  reminder=bool(notice and not notice["seen"] and not mine))
    admin = user["role"] == "admin"
    pending = any(m["next_member_id"] == mid for m in machines)
    available_members = set()
    visible = []
    for m in machines:
        original = m.pop("original")
        owner = m["member_id"]
        if (admin and owner and m["allowed"] and m["online"] and not m["releasing"]
                and not db.plan.paused and s.pool_policy(m["host"])["state"] != "offline"):
            available_members.add(owner)
        m["can_claim"] = not owner and not mine and not pending and original == (user["email"], mid)
        if admin:
            m["owner_email"] = original[0] if original else None
            visible.append(m)
        elif owner == mid or m["can_claim"]:
            visible.append({k: m[k] for k in ("host", "online", "releasing", "can_claim", "allowed", "versions") if k in m})
    result["terminals"] = visible
    result["pending"] = pending
    if admin:
        members = db.all("""SELECT instance_id AS member_id,email,name FROM members
                            WHERE project=? ORDER BY email""", s.project())
        claimed = {m["member_id"] for m in machines if m["member_id"]}
        missing = [r["member_id"] for r in members if r["member_id"] not in claimed]
        queued = db.all("""SELECT COALESCE(NULLIF(t.submitter_member_id,''),k.owner_member_id) AS mid,
                                  COUNT(*) AS n FROM tasks t LEFT JOIN client_keys k ON k.id=t.client_key_id
                            WHERE t.kind='run' AND t.status='queued' GROUP BY 1""") if state == "preparing" else []
        result.update(members=members, missing=missing, claimed=len(claimed),
                      waiting=sum(r["n"] for r in queued if r["mid"] not in available_members),
                      reminded=bool(db.one("SELECT 1 FROM meta WHERE key='own_terminal_reminded'")))
    return result


class ModeIn(BaseModel):
    mode: Literal["shared", "preparing", "exclusive"]


class HostIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host: str = Field(min_length=1, max_length=64)


class OwnerIn(HostIn):
    member_id: Optional[str] = Field(..., min_length=1)
    expected: Optional[str] = Field(..., min_length=1)


def mount(s):
    path = "/v1/own-terminal"

    async def guard():
        if not available(s.db):
            raise HTTPException(404)

    def identity(request: Request, user, *, admin=False, active=True):
        mid = getattr(request.state, "access_member", None)
        current = s.db.one("""SELECT role FROM members WHERE instance_id=? AND project=? AND email=?""",
                           mid, s.project(), user["email"])
        if not current or (current["role"] == "admin") != (user["role"] == "admin"):
            _fail("SESSION_REQUIRED", 403)
        if admin:
            s.admin_auth(user)
        if active and mode(s.db) == "shared":
            raise HTTPException(404)
        return mid

    router = APIRouter(prefix=path, dependencies=[Depends(guard)], include_in_schema=False)

    @router.get("")
    async def read(request: Request, user=Depends(s.web_member)):
        mid = identity(request, user, active=False)
        return _state(s, user, mid)

    @router.put("/mode")
    async def switch(body: ModeIn, request: Request, user=Depends(s.web_member)):
        db = s.db
        with db.conn.transaction():
            mid = identity(request, user, admin=True, active=False)
            before = mode(db)
            if body.mode == before:
                return {"mode": before}
            if body.mode != "shared" and (before, body.mode) not in (
                    ("shared", "preparing"), ("preparing", "exclusive")):
                _fail("MODE_CHANGED")
            db.run("INSERT OR REPLACE INTO meta(key,value) VALUES('own_terminal_mode',?)", body.mode)
            if body.mode == "shared":
                db.run("DELETE FROM own_offline_wait WHERE notified=0")
                db.run("DELETE FROM meta WHERE key='own_terminal_reminded'")
                db.run("DELETE FROM own_terminal_reminders")
                db.run("UPDATE enroll_codes SET expires_at='' WHERE own_terminal=1 AND used_at IS NULL")
            _audit(s, mid, "mode", previous=before, value=body.mode)
            db.conn.after_commit(db.pages.clear)
        return {"mode": body.mode}

    @router.post("/enroll", status_code=201)
    async def enroll(request: Request, user=Depends(s.web_member)):
        db = s.db
        with db.conn.transaction():
            mid = identity(request, user)
            sweep(s)
            _free(db, mid)
            _capacity(db)
            code = await s.enroll_create(None, user)
            db.run("UPDATE enroll_codes SET own_terminal=1 WHERE code_hash=?", s.code_hash(code["code"]))
            return code

    @router.post("/claim")
    async def claim(body: HostIn, request: Request, user=Depends(s.web_member)):
        with s.db.conn.transaction():
            mid = identity(request, user)
            sweep(s)
            if not any(m["host"] == body.host and m["original"] == (user["email"], mid)
                       for m in _inventory(s)):
                _fail("NOT_TERMINAL_OWNER", 403)
            return change_owner(s, body.host, mid, mid, expected=None)

    @router.put("/owner")
    async def assign(body: OwnerIn, request: Request, user=Depends(s.web_member)):
        with s.db.conn.transaction():
            actor = identity(request, user, admin=True)
            return change_owner(s, body.host, body.member_id, actor, expected=body.expected)

    @router.post("/remind")
    async def remind(request: Request, user=Depends(s.web_member)):
        db = s.db
        with db.conn.transaction():
            actor = identity(request, user, admin=True)
            if mode(db) != "preparing" or not db.run(
                    "INSERT OR IGNORE INTO meta(key,value) VALUES('own_terminal_reminded',?)", s.now()).rowcount:
                _fail("MODE_CHANGED")
            sent = db.run("""INSERT INTO own_terminal_reminders(member_id,sent_at)
                SELECT instance_id,? FROM members m WHERE project=?
                AND NOT EXISTS(SELECT 1 FROM own_terminal_claims c WHERE c.member_id=m.instance_id)""",
                s.now(), s.project()).rowcount
            _audit(s, actor, "remind", value=str(sent))
            return {"sent": sent}

    @router.post("/dismiss")
    async def dismiss(request: Request, user=Depends(s.web_member)):
        mid = identity(request, user)
        s.db.run("UPDATE own_terminal_reminders SET seen=1 WHERE member_id=?", mid)
        return {"ok": True}

    s.app.include_router(router)
