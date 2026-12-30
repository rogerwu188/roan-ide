"""Gemini setup follows the worker enrollment. Dispatch follows project and pool access."""
import json

from fastapi import HTTPException

from common.executors import AGY_INSTALL, AGY_LOGIN
from server import console_batch

FEATURE = "gemini_site_v1"
SCHEMA = """
CREATE TABLE IF NOT EXISTS gemini_site(
 worker_id TEXT PRIMARY KEY, member_id TEXT NOT NULL, enrollment INTEGER NOT NULL, enrolled_at TEXT,
 enabled INTEGER NOT NULL, at TEXT NOT NULL);
"""


def setting(s, w):
    """Changing a machine assignment does not disconnect an account or undo a switch-off."""
    batch = console_batch.current()
    row = batch.row("gemini_site", w["id"]) if batch else s.source_policy.fact(
        s.db, "gemini_site", w["id"], lambda: {r["worker_id"]: r for r in s.db.all("SELECT * FROM gemini_site")},
        lambda: s.db.one("SELECT * FROM gemini_site WHERE worker_id=?", w["id"]))
    if not row or not s.gemini_owned(w):
        return None
    token = s.gemini_enrollment(w["id"])
    if not token or (token["rowid"], token["created_at"]) != (row["enrollment"], row["enrolled_at"]):
        return None
    return {"enabled": bool(row["enabled"]), "at": row["at"]}


def _probe(w) -> dict:
    try:
        found = json.loads(w.get("gemini_probe") or "{}")
    except (TypeError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def allows(s, w) -> bool:
    """Off in the page stops it at once, before the machine hears of it. A machine that runs it only because the page
    said so needs that answer to be valid still."""
    said = setting(s, w)
    if said:
        return said["enabled"]
    return _probe(w).get("via") != "site"


def reply(s, w) -> dict:
    """For the register / heartbeat reply. Always there for a worker that knows it: null = its own settings count."""
    if not s.has_feature(w, FEATURE):
        return {}
    said = setting(s, w)
    return {"gemini": {"enabled": said["enabled"], "model": s.task_models.default_model(s, "gemini")
                       if said["enabled"] else None} if said else None}


def view(s, w) -> dict:
    """For the owner's own page only."""
    said, probe = setting(s, w), _probe(w)
    return {"supported": s.has_feature(w, FEATURE), "enabled": said["enabled"] if said else None,
            "at": said["at"] if said else None, "own_settings": not said and "gemini" in s.adapters_of(w),
            "model": s.task_models.default_model(s, "gemini"), "models": probe.get("models") or [],
            "install": AGY_INSTALL, "login": AGY_LOGIN}


def switch(s, w, user, enabled: bool) -> dict:
    if user.get("via") != "session":
        raise HTTPException(403, {"error_code": "OWNER_ONLY", "error_msg": "请使用本人账号登录网页后操作。"})
    owner = w.get("owner_email")
    member = s.member_instance(owner) if owner else None
    if not member or s.pool_actor(user) != owner or w.get("owner_member_id") != member:
        raise HTTPException(403, {"error_code": "OWNER_ONLY", "error_msg": "仅机器归属人可确认。"})
    if enabled:
        if refused := s.gemini_entry_status(w, user):
            raise HTTPException(403, {"error_code": "GEMINI_" + refused["code"].upper(), "error_msg": refused["text"]})
        if not s.has_feature(w, FEATURE):
            raise HTTPException(409, {"error_code": "WORKER_TOO_OLD", "error_msg": "请升级执行端后在网页中启用。"})
    elif not s.gemini_owned(w):
        raise HTTPException(403, {"error_code": "GEMINI_NO_ENROLLMENT"})
    previous = setting(s, w)
    if previous and bool(previous["enabled"]) == enabled:
        return view(s, w)  # A repeated confirmation must not re-bind or repeat a paid check.
    if not enabled:
        # Only an explicit disconnect by the owner ends this account's evidence.
        # Reconnecting starts unverified, never green.
        s.db.run("UPDATE workers SET gemini_call=NULL WHERE id=?", w["id"])
        s.db.run("UPDATE account_checks SET current=0 WHERE worker_id=? AND adapter='gemini' AND current=1",
                 w["id"])
    token = s.gemini_enrollment(w["id"])
    s.db.run("INSERT OR REPLACE INTO gemini_site VALUES(?,?,?,?,?,?)", w["id"], member, token["rowid"],
             token["created_at"], int(enabled), s.now())
    if enabled:
        s.account_checks.enqueue(s, w, "gemini", waiting=True)
    s.db.conn.after_commit(s.db.pages.clear)
    s.db.lease_wakeup.notify()
    return view(s, w)
