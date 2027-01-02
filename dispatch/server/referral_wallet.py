"""Member-local token lots. Persist exact official USD as decimal text, never SQLite REAL."""
import calendar
from datetime import datetime
from decimal import Decimal, localcontext

SCHEMA = """
CREATE TABLE IF NOT EXISTS referral_wallet(
    member_id TEXT PRIMARY KEY, debt TEXT NOT NULL DEFAULT '0', spent TEXT NOT NULL DEFAULT '0');
CREATE TABLE IF NOT EXISTS referral_lots(
    id TEXT PRIMARY KEY, member TEXT NOT NULL, purchase TEXT NOT NULL, available TEXT NOT NULL,
    expires TEXT NOT NULL, issued TEXT NOT NULL, expired TEXT NOT NULL DEFAULT '0', mail_due TEXT);
CREATE INDEX IF NOT EXISTS referral_lots_expiry ON referral_lots(member,expires);
CREATE TABLE IF NOT EXISTS referral_ledger(
    id INTEGER PRIMARY KEY, member TEXT NOT NULL, at TEXT NOT NULL, kind TEXT NOT NULL,
    usd TEXT NOT NULL, lot TEXT, source TEXT, event TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS referral_usage_source ON referral_ledger(member,source);
CREATE TABLE IF NOT EXISTS referral_sync(owner TEXT PRIMARY KEY, cursor INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS referral_ack(owner TEXT, seq INTEGER, at TEXT, PRIMARY KEY(owner,seq));
CREATE TABLE IF NOT EXISTS referral_consumption(month TEXT PRIMARY KEY, usd TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS referral_expire ON referral_lots(expires) WHERE available!='0';
CREATE INDEX IF NOT EXISTS referral_mail_due ON referral_lots(mail_due) WHERE mail_due IS NOT NULL;
"""


def later(at, months):
    dt = datetime.fromisoformat(at)
    year, month = divmod(dt.year * 12 + dt.month - 1 + months, 12)
    day = min(dt.day, calendar.monthrange(year, month + 1)[1])
    return dt.replace(year=year, month=month + 1, day=day).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def log(db, mid, at, kind, amount, lot=None, source=None, event=None):
    db.run("""INSERT INTO referral_ledger(member,at,kind,usd,lot,source,event)
              VALUES(?,?,?,?,?,?,?)""", mid, at, kind, str(amount), lot, source, event)
    if kind in ("spend", "restore"):
        row = db.one("SELECT usd FROM referral_consumption WHERE month=?", at[:7])
        used = Decimal(row["usd"]) if row else 0
        db.run("INSERT OR REPLACE INTO referral_consumption VALUES(?,?)", at[:7], format(used - amount, "f"))


def live(db, mid, at):
    return db.all("""SELECT * FROM referral_lots WHERE member=? AND expires>? AND available!='0'
                     ORDER BY expires,issued,id""", mid, at)


def expire(db, at):
    with db.conn.transaction():
        for lot in db.all("SELECT * FROM referral_lots WHERE expires<=? AND available!='0'", at):
            amount = Decimal(lot["available"])
            log(db, lot["member"], lot["expires"], "expire", -amount, lot["id"])
            db.run("UPDATE referral_lots SET available='0',expired=? WHERE id=?",
                   str(Decimal(lot["expired"]) + amount), lot["id"])


def balance(db, mid, at, until=None):
    return sum((Decimal(row["available"]) for row in live(db, mid, at)
                if (not until or row["expires"] <= until)), Decimal(0))


def debt(db, mid):
    row = db.one("SELECT debt FROM referral_wallet WHERE member_id=?", mid)
    return Decimal(row["debt"]) if row else Decimal(0)


def adjust(db, lot, change):
    left = Decimal(lot["available"]) + change
    assert left >= 0
    db.run("UPDATE referral_lots SET available=? WHERE id=?", str(left or 0), lot["id"])


def allocate(db, mid, source, change):
    """Return the signed amount paid by referral lots. Repricing unwinds the same source."""
    from server import app
    wallet = db.one("SELECT spent FROM referral_wallet WHERE member_id=?", mid)
    if not change or not wallet or db.one("SELECT 1 FROM tasks WHERE id=? AND kind='media'", source):
        return 0
    at = app.now()
    used = Decimal(0)
    if change > 0:
        quota = db.one("""SELECT q.*,g.expires_at FROM member_quota q LEFT JOIN trial_grants g
            USING(member_id) WHERE q.member_id=?""", mid)
        # Finite trial credit competes in the same expiry order. Unlimited quotas have no expiry.
        trial = (max(0, Decimal(quota["limit_usd"]) - Decimal(quota["used_usd"]))
                 if quota["limit_usd"] is not None and quota["expires_at"] and quota["expires_at"] > at else 0)
        for lot in live(db, mid, at):
            if trial and quota["expires_at"] <= lot["expires"]:
                change -= trial
                trial = 0
            if change <= used:
                break
            take = min(Decimal(lot["available"]), change - used)
            adjust(db, lot, -take)
            log(db, mid, at, "spend", -take, lot["id"], source)
            used += take
    else:
        batches = {}
        for row in db.all("""SELECT lot,usd FROM referral_ledger WHERE member=? AND source=?
                             AND kind IN ('spend','restore') ORDER BY id DESC""", mid, source):
            batches[row["lot"]] = batches.get(row["lot"], 0) - Decimal(row["usd"])
        for key, paid in batches.items():
            give = min(paid, used - change)
            if give:
                lot = db.one("SELECT * FROM referral_lots WHERE id=?", key)
                adjust(db, lot, give)
                log(db, mid, at, "restore", give, key, source)
                used -= give
        if used and (owed := debt(db, mid)):
            for lot in live(db, mid, at):
                offset = min(owed, Decimal(lot["available"]))
                if offset:
                    adjust(db, lot, -offset)
                    log(db, mid, at, "offset", -offset, lot["id"])
                    log(db, mid, at, "repay", offset, source=lot["id"])
                    owed -= offset
            db.run("UPDATE referral_wallet SET debt=? WHERE member_id=?", str(owed), mid)
    if used:
        db.run("UPDATE referral_wallet SET spent=? WHERE member_id=?", str(Decimal(wallet["spent"]) + used), mid)
    return used


