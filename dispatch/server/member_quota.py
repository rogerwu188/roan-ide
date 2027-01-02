"""Mirror-local member allowances. All changes share the submission writer lock."""
import json
import re
from datetime import timedelta, date
from decimal import Decimal, ROUND_HALF_UP, localcontext

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StrictBool, StrictInt, Field

from server import referral_wallet, auto_open, i18n, lease_evidence, mirror_models, member_usage, usage_display

EXHAUSTED = "MEMBER_QUOTA_EXHAUSTED"
EXPIRED = "TRIAL_EXPIRED"
DENIALS = (EXHAUSTED, EXPIRED)
WAIT = "member_quota"
SCHEMA = """
CREATE TABLE IF NOT EXISTS member_quota_settings(
    id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, default_usd TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS member_quota(
    member_id TEXT PRIMARY KEY, limit_usd TEXT, counted_from TEXT NOT NULL,
    used_usd TEXT NOT NULL DEFAULT '0') WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS member_quota_log(
    id INTEGER PRIMARY KEY, member_id TEXT NOT NULL, at TEXT NOT NULL, action TEXT NOT NULL,
    amount_usd TEXT, before_usd TEXT, after_usd TEXT, actor TEXT, note TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS member_quota_history ON member_quota_log(member_id,id DESC);
CREATE TABLE IF NOT EXISTS member_quota_invite(
    token_hash TEXT PRIMARY KEY REFERENCES invitations(token_hash) ON DELETE CASCADE, initial TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS member_quota_invite_deleted AFTER DELETE ON invitations
BEGIN DELETE FROM member_quota_invite WHERE token_hash=OLD.token_hash; END;
"""

WORDS = {
    "expired": ("试用已到期，请联系管理员", "Your trial has expired. Contact your administrator.",
                "체험 기간이 만료되었습니다. 관리자에게 문의하세요.", "Tu prueba ha caducado. Contacta con el administrador."),
    "system": ("系统", "System", "시스템", "Sistema"),
    "other": ("其他", "Other", "기타", "Otros"),
    "wait": ("等待额度", "Waiting for quota", "한도 충전 대기 중", "En espera de cuota"),
    "automation": ("额度已用完，本次未提交。", "Quota used up. This run was not submitted.",
                   "한도를 모두 사용하여 이번 작업을 제출하지 못했습니다.", "Cuota agotada. No se envió esta tarea."),
    "empty": ("额度已用完。总额度 ${}（官方计价），请联系管理员增加额度。",
              "Quota used up. Your total is ${} at official rates. Contact your administrator to increase it.",
              "한도를 모두 사용했습니다. 공식 요금 기준 총 한도는 ${}입니다. 관리자에게 한도 증액을 요청하세요.",
              "Has agotado tu cuota de ${} a tarifas oficiales. Pide al administrador que la aumente."),
    "changed": ("额度已变更，请刷新后重试。", "Quota changed. Refresh and try again.",
                "한도가 변경되었습니다. 새로 고침 후 다시 시도하세요.", "La cuota cambió. Actualiza y vuelve a intentarlo."),
    "set": ("请先设置总额度。", "Set a total quota first.", "먼저 총 한도를 설정하세요.", "Primero fija una cuota total."),
    "bad": ("请检查额度金额和操作。", "Check the quota amount and action.",
            "한도 금액과 작업을 확인하세요.", "Comprueba el importe y la operación."),
}


def word(key, lang=None):
    lang = lang or i18n.asked.get()
    text = WORDS[key][{"en": 1, "ko": 2, "es": 3}.get(lang, 0)]
    return i18n.tr(lang, text) if lang == "ja" else text   # the caller fills its placeholders


def bad(key="bad", status=400):
    raise HTTPException(status, dict(error_code="MEMBER_QUOTA_CHANGED" if status == 409 else "BAD_MEMBER_QUOTA",
                                     error_msg=word(key)))


def money(value):
    return format(Decimal(value).quantize(Decimal(".01"), rounding=ROUND_HALF_UP), "f")


def amount(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", raw) or Decimal(raw) > 1000000:
        bad()
    return money(raw)


def initial(db, raw):
    if raw is None or not mirror_models.is_mirror(db):
        return None
    return raw if raw == "unlimited" else amount(raw)


def settings(db):
    return db.one("SELECT enabled,default_usd FROM member_quota_settings WHERE id=1") or dict(
        enabled=False, default_usd="50.00")


def install(db):
    db.conn.executescript(SCHEMA + referral_wallet.SCHEMA)
    # Keep accounting active for previously granted trials when the general switch is off.
    db.quota_enabled = bool(mirror_models.is_mirror(db) and (
        settings(db)["enabled"] or db.one("SELECT 1 FROM trial_grants LIMIT 1")))
    from server import app
    db.quota_enabled |= bool(db.one("SELECT 1 FROM referral_wallet LIMIT 1") and
                             (mirror_models.is_mirror(db) or app.station_site()))
    member_usage.install(db)


def _log(db, mid, at, action, value, before, after, actor=None, note=""):
    db.run("""INSERT INTO member_quota_log(member_id,at,action,amount_usd,before_usd,after_usd,actor,note)
              VALUES(?,?,?,?,?,?,?,?)""", mid, at, action, value, before, after, actor, note)


def _grant(db, mid, at, limit, actor=None, *, existing=False):
    if db.run("INSERT OR IGNORE INTO member_quota(member_id,counted_from,limit_usd) VALUES(?,?,?)",
              mid, at, limit).rowcount:
        action = "keep_unlimited" if existing and limit is None else "grant"
        _log(db, mid, at, action, limit, None, limit, actor)


def joined(s, email, raw=None, actor=None):
    if not s.db.quota_enabled or not settings(s.db)["enabled"]:
        return
    row = s.db.one("SELECT instance_id,role FROM members WHERE project=? AND email=?", s.project(), email)
    limit = raw or ("unlimited" if row["role"] == "admin" else settings(s.db)["default_usd"])
    _grant(s.db, row["instance_id"], s.now(), None if limit == "unlimited" else limit, actor if raw else None)


def state(row):
    limit, used = row["limit_usd"], Decimal(row["used_usd"] or 0)
    remaining, status = None, "unlimited"
    if limit is not None:
        total = Decimal(limit)
        remaining = money(max(0, total - Decimal(money(used))))
        status = "exhausted" if used >= total else "low" if used >= total * Decimal(".8") else "ok"
    extra = {}
    if row.get("trial_id"):
        extra["trial_expires_at"] = row["expires_at"]
        if expired(row):
            status = "expired"
    return dict(unlimited=limit is None, limit_usd=limit, used_usd=money(used), remaining_usd=remaining, state=status, **extra)


def expired(row):
    from server import app
    return row["expires_at"] and row["expires_at"] <= app.now()


def exhausted(row):
    return row["limit_usd"] is not None and Decimal(row["used_usd"]) >= Decimal(row["limit_usd"])


def blocked(db, mid, *, tokens=True):
    """The locked decision. Bypass the candidate comparison's read memo."""
    if not mid or not getattr(db, "quota_enabled", False):
        return None
    if not db.conn.owned:
        with db.conn.transaction():
            return blocked(db, mid, tokens=tokens)
    # One indexed read on clean accounts. Recheck after publishing pending usage under the same lock.
    sql = """SELECT q.limit_usd,q.used_usd,g.expires_at,
            EXISTS(SELECT 1 FROM member_usage_dirty d WHERE d.member_id=q.member_id) dirty
            FROM member_quota q LEFT JOIN trial_grants g ON g.member_id=q.member_id WHERE q.member_id=?
            AND (g.member_id IS NOT NULL OR (SELECT enabled FROM member_quota_settings WHERE id=1))"""
    row = db.conn.execute(sql, (mid,)).fetchone()
    if row and row["dirty"]:
        member_usage.flush(db, mid)
        row = db.conn.execute(sql, (mid,)).fetchone()
    if not row:
        return None
    denial = EXPIRED if expired(row) else row["limit_usd"] if exhausted(row) else None
    if denial and tokens:
        from server import app
        if referral_wallet.balance(db, mid, app.now()):
            return None
    return denial


def require(db, mid, lang=None, *, run=None, tokens=True):
    if limit := blocked(db, mid, tokens=tokens):
        if run is not None:
            from server import app as s
            if (run.get("own_source") if run.get("status") in ("leased", "running")
                    else s.member_terminals.has_subscription(s, run)):
                return True
        if limit == EXPIRED:
            raise HTTPException(402, dict(error_code=EXPIRED, error_msg=word("expired", lang)))
        raise HTTPException(402, dict(error_code=EXHAUSTED, error_msg=word("empty", lang).format(limit)))


def restrict(db, tid):
    # A task admitted without platform credit must never fall back to a paid route.
    db.run("UPDATE tasks SET quota_own_only=1,subscription_only=1 WHERE id=?", tid)


def project(s, task):
    if (task.get("quota_own_only") or not getattr(s.db, "quota_enabled", False)
            or not task.get("submitter_member_id") or task.get("internal_job")
            or not s.member_terminals.hosts(s)):
        return task
    row = s.db.one("""SELECT q.limit_usd,q.used_usd,g.expires_at FROM member_quota q
                   LEFT JOIN trial_grants g ON g.member_id=q.member_id WHERE q.member_id=?
                   AND (g.member_id IS NOT NULL OR (SELECT enabled FROM member_quota_settings WHERE id=1))""",
                   task["submitter_member_id"])
    if (row and (expired(row) or (exhausted(row) and s.member_terminals.has_subscription(s, task)))
            and not referral_wallet.balance(s.db, task["submitter_member_id"], s.now())):
        return task | dict(quota_own_only=1, subscription_only=1)
    return task


def waiting_ids(db, queue):
    """Read-only batch for ranking and display. Claims always recheck under BEGIN IMMEDIATE."""
    if not getattr(db, "quota_enabled", False) or not queue:
        return set()
    ids = json.dumps([t["id"] for t in queue])
    candidates = db.all("""SELECT t.id,t.project,t.adapter,t.submitter_member_id,t.pin_worker,t.client_key_id,
        q.limit_usd,q.used_usd,g.expires_at FROM json_each(?) j
        CROSS JOIN tasks t ON t.id=j.value CROSS JOIN member_quota q ON q.member_id=t.submitter_member_id
        LEFT JOIN trial_grants g ON g.member_id=q.member_id
        WHERE t.kind='run' AND t.status='queued' AND t.internal_job IS NULL AND (q.limit_usd IS NOT NULL OR g.expires_at IS NOT NULL)
        AND (g.member_id IS NOT NULL OR (SELECT enabled FROM member_quota_settings WHERE id=1))""", ids)
    from server import app as s
    held = [t["id"] for t in candidates if (expired(t) or exhausted(t))
            and not referral_wallet.balance(db, t["submitter_member_id"], s.now())
            and not s.member_terminals.has_subscription(s, t)]
    if not held:
        return set()
    return {r["id"] for r in db.all(f"""SELECT id FROM tasks WHERE id IN (SELECT value FROM json_each(?))
        AND ((first_lease_at IS NULL AND started_at IS NULL AND leased_at IS NULL) OR NOT ({lease_evidence.STARTED}))""",
                                    json.dumps(held))}


def waiting_count(db, mid, row):
    if not expired(row) and not exhausted(row):
        return 0
    tasks = db.all("""SELECT id FROM tasks WHERE submitter_member_id=? AND status='queued' AND kind='run'""", mid)
    media = db.one("""SELECT COUNT(*) n FROM media_jobs j JOIN tasks t ON t.id=j.task_id
        WHERE j.phase='create' AND t.status='running' AND t.submitter_member_id=? AND j.reason=?""", mid, WAIT)
    return len(waiting_ids(db, tasks)) + media["n"]


def wake(s, mid=None):
    s.db.lease_wakeup.notify()
    where = " AND task_id IN (SELECT id FROM tasks WHERE submitter_member_id=?)" if mid else ""
    if s.db.run("""UPDATE media_jobs SET next_at=?,reason=NULL WHERE phase='create' AND reason=?""" + where,
                s.media.utc(), WAIT, *([mid] if mid else [])).rowcount:
        s.db.conn.after_commit(s.media.wake)


def _member(s, mid):
    row = s.db.one("""SELECT m.email,m.created_at,m.instance_id member_id,q.limit_usd,q.used_usd,q.counted_from,
        g.member_id trial_id,g.expires_at FROM members m LEFT JOIN member_quota q ON q.member_id=m.instance_id
        LEFT JOIN trial_grants g ON g.member_id=m.instance_id
        WHERE m.project=? AND m.instance_id=?""", s.project(), mid)
    if not row:
        raise HTTPException(404)
    return row


def _public(row):
    return dict(member_id=row["member_id"], email=row["email"], **state(row))


def _actor(user):
    return user.get("email") or user.get("name")


class Default(BaseModel):
    enabled: StrictBool
    default_usd: str
    apply_to_existing: StrictBool = False


class Extension(BaseModel):
    add_days: StrictInt | None = Field(ge=1, le=36500)
    expected_expires_at: str


class Change(BaseModel):
    action: str
    amount_usd: str | None = None
    note: str = Field(default="", max_length=2000)
    expected_limit_usd: str | None


def enable_for_trials(s):
    # Dormant limits from a previously disabled general plan must not suddenly block existing users.
    for row in s.db.all("""SELECT q.member_id,q.limit_usd FROM members m JOIN member_quota q
            ON m.instance_id=q.member_id LEFT JOIN trial_grants g ON g.member_id=q.member_id
            WHERE m.project=? AND q.limit_usd IS NOT NULL AND g.member_id IS NULL""", s.project()):
        s.db.run("UPDATE member_quota SET limit_usd=NULL WHERE member_id=?", row["member_id"])
        _log(s.db, row["member_id"], s.now(), "unlimited", None, row["limit_usd"], None)
    configure(s, Default(enabled=True, default_usd="unlimited"), None)


def configure(s, body, actor):
    db = s.db
    value = "unlimited" if body.default_usd == "unlimited" else amount(body.default_usd)
    if value == "unlimited" and body.apply_to_existing:
        bad()
    with db.conn.transaction():
        at = s.now()
        if body.enabled:
            for row in db.all("""SELECT m.instance_id,role,q.member_id,limit_usd FROM members m
                    LEFT JOIN member_quota q ON q.member_id=m.instance_id WHERE m.project=?""", s.project()):
                mid = row["instance_id"]
                apply = body.apply_to_existing and row["role"] != "admin"
                if not row["member_id"]:
                    _grant(db, mid, at, value if apply else None, actor, existing=True)
                elif apply:
                    db.run("UPDATE member_quota SET limit_usd=? WHERE member_id=?", value, mid)
                    _log(db, mid, at, "set", value, row["limit_usd"], value, actor)
        tracking = body.enabled or bool(db.one("SELECT 1 FROM trial_grants LIMIT 1")
                                        or db.one("SELECT 1 FROM referral_wallet LIMIT 1"))
        if body.enabled != bool(settings(db)["enabled"]):
            if body.enabled:
                member_usage.activate(db, at[:10])
            else:
                member_usage.flush(db)
                if not tracking:
                    member_usage.watch(db, False)
                else:
                    db.run("""DELETE FROM member_usage_preview
                              WHERE member_id NOT IN (SELECT member_id FROM trial_grants)
                                AND member_id NOT IN (SELECT member_id FROM referral_wallet)""")
            if mirror := mirror_models.current(db):
                db.conn.after_commit(mirror.dirty)
        db.run("INSERT OR REPLACE INTO member_quota_settings VALUES(1,?,?)", int(body.enabled), value)
        db.conn.after_commit(lambda: setattr(db, "quota_enabled", tracking))
        wake(s)
    return dict(enabled=body.enabled, default_usd=value)


def adjust(s, mid, body, actor):
    db = s.db
    with db.conn.transaction():
        member_usage.flush(db, mid)
        row = _member(s, mid)
        if not row["counted_from"]:
            bad()
        old = row["limit_usd"]
        expected = amount(body.expected_limit_usd) if body.expected_limit_usd is not None else None
        if expected != old:
            bad("changed", 409)
        action = body.action
        value = new = None
        if action in ("set", "add"):
            value = new = amount(body.amount_usd)
            if action == "add":
                if old is None:
                    bad("set")
                new = amount(money(Decimal(old) + Decimal(value)))
        elif action != "unlimited" or row["trial_id"]:
            bad()
        db.run("UPDATE member_quota SET limit_usd=? WHERE member_id=?", new, mid)
        _log(db, mid, s.now(), action, value, old, new, actor, body.note)
        wake(s, mid)
        return _public(row | {"limit_usd": new})


def mine(s, user, days, token_days=1, *, reader=None, check_dirty=False):
    db = s.db
    if days not in (7, 30) or token_days not in (0, 1, 7, 30):
        raise HTTPException(400, dict(error_code="BAD_DAYS"))
    if user.get("via") not in ("session", "client"):
        raise HTTPException(403)
    mid = s.member_instance(s.pool_actor(user))
    if not mid or (user.get("via") == "client" and not db.one(
            "SELECT 1 FROM client_keys WHERE id=? AND owner_member_id=?", user["client_id"], mid)):
        raise HTTPException(403)
    wallet = db.one("SELECT spent FROM referral_wallet WHERE member_id=?", mid)
    tracked = db.quota_enabled and (settings(db)["enabled"] or
                                    db.one("SELECT 1 FROM trial_grants WHERE member_id=?", mid))
    if not wallet and not tracked:
        return {"enabled": False}
    if db.conn.owned:
        member_usage.flush(db, mid)
    elif check_dirty and db.one("SELECT 1 FROM member_usage_dirty WHERE member_id=? LIMIT 1", mid):
        return None  # external repricing needs the writer before taking the snapshot
    row = _member(s, mid)
    today = date.fromisoformat(s.now()[:10])
    vendors = member_usage.VENDORS
    daily = {(today - timedelta(days=i)).isoformat(): dict(tasks=0, **dict.fromkeys(vendors, Decimal(0)))
             for i in range(days)}
    totals = dict.fromkeys(vendors, Decimal(0))
    with localcontext() as ctx:
        ctx.prec = 80
        for item in db.all("SELECT day,claude,gpt,other,tasks FROM member_usage WHERE member_id=? AND day IS NOT NULL", mid):
            bucket = daily.get(item["day"])
            if bucket:
                bucket["tasks"] += item["tasks"]
            for key in vendors:
                totals[key] += Decimal(item[key])
                if bucket:
                    bucket[key] += Decimal(item[key])
    labels = dict(claude="Claude", gpt="GPT", other=word("other"))
    display = usage_display.snapshot(reader or db.conn, today.isoformat(), token_days, member=mid)
    # Image and video charges share the allowance, but never become tokens.
    media = db.all("""SELECT u.other FROM member_usage u CROSS JOIN media_jobs j ON j.task_id=u.source
                      WHERE u.member_id=? AND u.day=? AND u.other!='0'""", mid, today.isoformat())
    if media:
        display["today"]["media_official"] = format(sum(Decimal(m["other"]) for m in media), "f")
    summary = state(row)
    if wallet:
        at = s.now()
        reward = referral_wallet.balance(db, mid, at)
        # Combine the original decimal balances before rounding for display.
        trial = (Decimal(0) if expired(row) or summary["unlimited"] else
                 max(Decimal(0), Decimal(row["limit_usd"]) - Decimal(row["used_usd"])))
        summary.update(used_usd=money(sum(totals.values())), trial_usd=money(trial), referral_usd=money(reward),
                       referral_debt_usd=money(referral_wallet.debt(db, mid)))
        if not summary["unlimited"]:
            summary["remaining_usd"] = money(trial + reward)
            if reward and summary["state"] in ("expired", "exhausted"):
                summary["state"] = "ok"
    return dict(enabled=True, price_basis="official", **summary, counted_from=row["counted_from"],
                token_display=display,
                by_vendor=[dict(vendor=k, label=labels[k], usd=money(totals[k])) for k in vendors
                           if k != "other" or totals[k]],
                days=[dict(day=day, tasks=d["tasks"], total=money(sum(d[k] for k in vendors)),
                           **{k: money(d[k]) for k in vendors}) for day, d in daily.items()], waiting_tasks=waiting_count(db, mid, row))


def routes(s):

    async def mirror():
        if not mirror_models.is_mirror(s.db):
            raise HTTPException(404)

    router = APIRouter(dependencies=[Depends(mirror)])

    @s.app.get("/v1/me/quota")
    def personal(days: int = 7, token_days: int = 1, user=Depends(s.api_auth)):
        if not mirror_models.is_mirror(s.db):
            raise HTTPException(404)
        db = s.db
        if not db.conn.display_since and (not db.path or db.path == ":memory:"):
            with db.conn.transaction():
                return mine(s, user, days, token_days)
        # Only unpublished external price changes need the writer. Reopen the
        # display snapshot afterwards so the same history window still applies.
        with db.conn.reading(display=True) as reader:
            result = mine(s, user, days, token_days, reader=reader, check_dirty=True)
            if result is not None:
                return result
        with db.conn.transaction():
            if mid := s.member_instance(s.pool_actor(user)):
                member_usage.flush(db, mid)
        with db.conn.reading(display=True) as reader:
            return mine(s, user, days, token_days, reader=reader)

    @router.get("/v1/member-quotas")
    def overview(user=Depends(s.admin_auth)):
        with s.db.conn.transaction():
            member_usage.flush(s.db)
            config = settings(s.db)
            members = s.db.all("""SELECT m.instance_id member_id,m.email,q.limit_usd,q.used_usd,
                 g.member_id trial_id,g.expires_at FROM members m
                 LEFT JOIN member_quota q ON m.instance_id=q.member_id
                 LEFT JOIN trial_grants g ON g.member_id=m.instance_id WHERE m.project=? ORDER BY m.email""", s.project())
            result = dict(available=True, enabled=bool(config["enabled"]), default_usd=config["default_usd"],
                          members=[_public(m) for m in members])
            if config["enabled"] and (policy := auto_open.policy(s.db)):
                result["auto_open"] = dict(amount_usd=policy["amount_usd"], days=policy["days"])
            return result

    @router.put("/v1/member-quotas/default")
    def default(body: Default, user=Depends(s.admin_auth)):
        return configure(s, body, _actor(user))

    @router.patch("/v1/member-quotas/{member_id}")
    def update(member_id: str, body: Change, user=Depends(s.admin_auth)):
        return adjust(s, member_id, body, _actor(user))

    @router.patch("/v1/member-quotas/{member_id}/expiry")
    def extend(member_id: str, body: Extension, user=Depends(s.admin_auth)):
        with s.db.conn.transaction():
            row = _member(s, member_id)
            if not row["trial_id"] or not row["expires_at"]:
                bad()
            if body.expected_expires_at != row["expires_at"]:
                bad("changed", 409)
            at, expires = s.now(), None
            if body.add_days:
                start = s.task_times.timestamp(max(at, row["expires_at"]))
                try:
                    expires = s.utc_text(start + timedelta(days=body.add_days))
                except OverflowError:
                    bad()
            s.db.run("UPDATE trial_grants SET expires_at=? WHERE member_id=?", expires, member_id)
            limit = row["limit_usd"]
            _log(s.db, member_id, at, "extend", None, limit, limit, _actor(user), expires or "")
            wake(s, member_id)
            return _public(row | {"expires_at": expires})

    @router.get("/v1/member-quotas/{member_id}/log")
    def log(member_id: str, user=Depends(s.admin_auth)):
        member = _member(s, member_id)
        # Older activations logged a batch of system grants at one timestamp.
        # A normal join can also be unlimited and system-issued, so require both
        # an earlier membership and another grant in that batch.
        return dict(entries=s.db.all("""SELECT at,
            CASE WHEN action='grant' AND actor IS NULL AND amount_usd IS NULL AND after_usd IS NULL
                 AND ar_utc_before(?,at) AND EXISTS (
                     SELECT 1 FROM member_quota_log peer WHERE peer.at=l.at AND peer.member_id<>l.member_id
                     AND peer.actor IS NULL AND peer.action='grant' AND peer.after_usd IS NULL)
                 THEN 'keep_unlimited' ELSE action END action,
            amount_usd,before_usd,after_usd,coalesce(actor,?) actor,note
            FROM member_quota_log l WHERE member_id=? ORDER BY id DESC""",
            member["created_at"], word("system"), member_id))

    s.app.include_router(router)
