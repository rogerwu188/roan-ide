"""Per-installation trial policy. Only the mirror owns the grants and the seat count."""
import json
import re
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

SCHEMA = """
CREATE TABLE IF NOT EXISTS site_auto_open(
    owner TEXT PRIMARY KEY, revision INTEGER NOT NULL, policy TEXT NOT NULL,
    ack INTEGER, opened INTEGER NOT NULL DEFAULT 0, paused INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS site_trial_review(
    owner TEXT PRIMARY KEY, required INTEGER NOT NULL, waiting INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS trial_review(
    owner TEXT PRIMARY KEY, required INTEGER NOT NULL DEFAULT 0, last_notice TEXT);
CREATE TABLE IF NOT EXISTS trial_policy(
    owner TEXT PRIMARY KEY, revision INTEGER NOT NULL, policy TEXT NOT NULL, activated INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS trial_grants(
    owner TEXT NOT NULL, address TEXT NOT NULL, member_id TEXT NOT NULL UNIQUE,
    opened_at TEXT NOT NULL, expires_at TEXT, PRIMARY KEY(owner,address));
"""


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool
    amount_usd: str = "50.00"
    seats: StrictInt = Field(default=100, ge=1, le=1000000)
    days: StrictInt | None = Field(default=14, ge=1, le=36500)

    @field_validator("amount_usd")
    @classmethod
    def precise(cls, value):
        if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", value) or not 0 < Decimal(value) <= 1000000:
            raise ValueError("Invalid trial quota")
        return format(Decimal(value), ".2f")


def primary(db, key):
    row = db.one("SELECT * FROM site_auto_open WHERE owner=?", key)
    if not row:
        return dict(**Policy(enabled=True).model_dump(), revision=0, opened=0, synced=True, paused=False)
    review = db.one("SELECT required,waiting FROM site_trial_review WHERE owner=?", key)
    data = dict(**json.loads(row["policy"]), revision=row["revision"], opened=row["opened"],
                synced=row["ack"] == row["revision"], paused=bool(row["paused"]))
    if review:
        data.update(approval_required=bool(review["required"]), waiting=review["waiting"])
    return data


def save(db, key, policy):
    db.run("""INSERT INTO site_auto_open(owner,revision,policy) VALUES(?,1,?)
              ON CONFLICT(owner) DO UPDATE SET revision=revision+1,policy=excluded.policy,paused=0""",
           key, policy.model_dump_json())


def exchange(db, key, report):
    if report:
        revision, opened, paused = (report[k] for k in ("revision", "opened", "paused"))
        if not (type(revision) is int and type(opened) is int and 0 <= opened <= 1000000 and type(paused) is bool):
            raise ValueError()
        if revision == 0:
            db.run("INSERT OR IGNORE INTO site_auto_open(owner,revision,policy) VALUES(?,0,?)",
                   key, Policy(enabled=True).model_dump_json())
        if "approval_required" in report:
            required, waiting = report["approval_required"], report.get("waiting")
            if type(required) is not bool or type(waiting) is not int or not 0 <= waiting < 2**63:
                raise ValueError()
            db.run("""INSERT INTO site_trial_review SELECT owner,?,? FROM site_auto_open WHERE owner=? AND revision=?
                      ON CONFLICT(owner) DO UPDATE SET required=excluded.required,waiting=excluded.waiting
                      WHERE required!=excluded.required OR waiting!=excluded.waiting""", required, waiting, key, revision)
        db.run("""UPDATE site_auto_open SET ack=?,opened=?,paused=? WHERE owner=? AND revision=?
                  AND (ack IS NOT ? OR opened!=? OR paused!=?)""",
               revision, opened, paused, key, revision, revision, opened, paused)
    row = primary(db, key)
    return {k: row[k] for k in (*Policy.model_fields, "revision")}


def receive(s, key, incoming):
    """Inside Mirror.apply's transaction. Replaying a policy must never undo a local suspension."""
    db = s.db
    revision = incoming["revision"]
    if type(revision) is not int or revision < 0:
        raise ValueError()
    previous = db.one("SELECT * FROM trial_policy WHERE owner=?", key)
    if revision == 0 and not incoming["enabled"]:
        return
    if previous and previous["revision"] >= revision:
        if not previous["activated"] and s.trial_campaign():
            activate(s, key)
        return
    policy = Policy.model_validate({k: incoming[k] for k in Policy.model_fields})
    db.run("INSERT OR REPLACE INTO trial_policy VALUES(?,?,?,?)",
           key, revision, policy.model_dump_json(), bool(previous and previous["activated"]))
    # Default policies must not change quotas at sites that have never offered trials.
    if (revision and policy.enabled) or s.trial_campaign():
        activate(s, key)
    return True


def activate(s, key):
    """Initialize quota accounting once, also for a site's first manually approved grant."""
    from server import member_quota
    if s.db.run("UPDATE trial_policy SET activated=1 WHERE owner=? AND activated=0", key).rowcount:
        if not member_quota.settings(s.db)["enabled"]:
            member_quota.enable_for_trials(s)


def waiting(db, campaign):
    if not campaign:
        return 0
    return db.one("""SELECT count(*) n FROM trial_registrations
                     WHERE campaign_id=? AND member_id IS NULL AND review!='rejected'""", campaign["id"])["n"]


def required(db):
    row = db.one("SELECT required FROM trial_review WHERE owner=?", db.mirror_models.key)
    return bool(row and row["required"])


def count(db, key):
    return db.one("SELECT COUNT(*) n FROM trial_grants WHERE owner=?", key)["n"]


def remaining(db, settings):
    return max(0, settings["seats"] - count(db, db.mirror_models.key))


def report(db, key, campaign=None):
    from server import member_quota
    row = db.one("SELECT * FROM trial_policy WHERE owner=?", key)
    if row:
        review = db.one("SELECT required FROM trial_review WHERE owner=?", key)
        return dict(revision=row["revision"], opened=count(db, key),
                    approval_required=bool(review and review["required"]), waiting=waiting(db, campaign),
                    paused=bool(row["activated"] and not member_quota.settings(db)["enabled"]))


def policy(db):
    key = getattr(getattr(db, "mirror_models", None), "key", None)
    if key:
        row = db.one("SELECT policy FROM trial_policy WHERE owner=?", key)
        if row:
            return json.loads(row["policy"])


def local(db):
    settings = policy(db)
    if settings and settings["enabled"] and not required(db):
        return settings


def offer(db, public, *, approved=False):
    """Public, read-only description, without site identifiers or sync metadata."""
    from server import member_quota
    settings = policy(db) if approved else local(db)
    if (settings and public and db.quota_enabled and member_quota.settings(db)["enabled"]
            and remaining(db, settings)):
        return dict(amount_usd=settings["amount_usd"], days=settings["days"])


def address(email):
    # For grant deduplication only. Authentication and OTP binding always use the verified address.
    local_part, _, domain = email.lower().partition("@")
    local_part = local_part.partition("+")[0]
    if domain in ("gmail.com", "googlemail.com"):
        local_part, domain = local_part.replace(".", ""), "gmail.com"
    return local_part + "@" + domain


def existing(db, project):
    return {address(row["email"]) for row in db.all("""SELECT email FROM members WHERE project=?
                UNION ALL SELECT email FROM trial_removed WHERE project=?""", project, project)}


def known(db, project, email, *, removed=False):
    table = "trial_removed" if removed else "members"
    target = address(email)
    return any(address(r["email"]) == target for r in db.all(f"SELECT email FROM {table} WHERE project=?", project))


def trial_member(db, member_id):
    """A grant follows one membership instance, including when quotas or signup are off.

    Removing and formally inviting the same address creates a different instance.
    Keep removed instances restricted for any already queued work.
    """
    if not member_id:
        return False
    from server import source_policy
    sql = """SELECT g.member_id FROM trial_grants g LEFT JOIN members m ON m.instance_id=g.member_id
             WHERE (m.role IS NULL OR m.role!='admin')"""
    if db.conn.in_transaction:
        return bool(db.one(sql + " AND g.member_id=?", member_id))
    return bool(source_policy.fact(db, "trial_grants", member_id,
                lambda: {row["member_id"]: True for row in db.all(sql)},
                lambda: db.one(sql + " AND g.member_id=?", member_id)))


def trial_task(s, task):
    from server import own_dispatch
    if task.get("internal_job") and trial_member(s.db, own_dispatch.member(s.db, task)):
        return True
    if task.get("submitter_member_id"):
        return trial_member(s.db, task["submitter_member_id"])
    if task.get("client_key_id") or "submitter_member_id" not in task:
        return trial_member(s.db, own_dispatch.member(s.db, task))
    return False


def blocked(s, task, worker):
    from common import trial_isolation as boundary
    if "_checkout_poll" in worker and boundary.FEATURE not in worker["_checkout_poll"]:
        return True
    stops = task.get("stops") or []
    # A transient probe failure must not strand a queued task after the host recovers.
    if not s.has_feature(worker, boundary.FEATURE):
        return True
    if not stops:
        return False
    since = s.now(-300)
    return any(
        isinstance(stop, dict) and stop.get("reason") == boundary.UNAVAILABLE and stop.get("host") == worker["host"]
        and (stop.get("at") or "") >= since for stop in (s._json_list(stops) if isinstance(stops, str) else stops))


def alert(s):
    """One private, outstanding notification per admin. Never expose station diagnostics to a trial."""
    from server import upgrade_alert
    with s.db.conn.transaction():
        for row in upgrade_alert.admins(s):
            mid = row["instance_id"]
            if not s.db.one("""SELECT 1 FROM tasks WHERE kind='inbox' AND target=? AND created_by='trial-isolation'
                              AND status IN ('queued','running')""", mid):
                token = s.CUR_USER.set(None)
                try:
                    upgrade_alert.send(s, mid, "试用任务暂无可用的隔离环境",
                                       "请检查可用机器的执行环境。隔离检查通过后，试用任务才能运行。",
                                       sender="trial-isolation")
                finally:
                    s.CUR_USER.reset(token)


def sweep(s):
    rows = s.db.all("""SELECT t.* FROM tasks t JOIN trial_grants g ON t.submitter_member_id=g.member_id
                      WHERE t.kind='run' AND t.status='queued'""")
    if rows:
        views = s.queue_view.views(s, rows, summary=True)
        if any(v.get("queue_reason") == "trial_unavailable" for v in views.values()):
            alert(s)
