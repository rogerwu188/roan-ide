"""Monitor upgrade regressions without changing admission, startup checks or upgrades.

An idle probe or real work can settle a pending timeout. Keep a permanent key
for each confirmed failure and track its open tickets separately for each recipient.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone

from common.executors import WAIT_TIMEOUT
from server import i18n, personal_inbox, receipts, startup, worker_admission

SENDER = "upgrade-monitor"
AGAIN = 2                    # distinct idle timeouts
WINDOW_S = 24 * 3600         # later than this, the upgrade is no longer the likely cause
PENDING = "待复查"
IDLE_TIMEOUT = "终端空闲时连续两次自检超时"
FALSE_ALARM = "误报。自检等待结果超时，未确认执行器异常。"
CLEANUP_KEY = "upgrade-wait-timeouts-v1"
BUSY = "机器繁忙或内存紧张，自检超时"   # the worker's own words: the machine was too busy to answer in time
LINES = 20
KEEP_S = 90 * 86400
RETRY_S = 600
SAME_S = 3600                # the same number from the same site: its answer was lost on the way

SCHEMA = """
CREATE TABLE IF NOT EXISTS upgrade_checks(
 worker_id TEXT, adapter TEXT, version TEXT, previous TEXT, changed_at TEXT, state TEXT,
 errors INTEGER NOT NULL DEFAULT 0, seen TEXT, PRIMARY KEY(worker_id,adapter));
CREATE TABLE IF NOT EXISTS upgrade_findings(
 id INTEGER PRIMARY KEY, version TEXT NOT NULL, cause TEXT NOT NULL, host TEXT NOT NULL, worker_id TEXT NOT NULL,
 adapter TEXT NOT NULL, previous TEXT NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
 UNIQUE(version,cause,host,adapter));
CREATE INDEX IF NOT EXISTS upgrade_executor ON upgrade_findings(host,adapter);
CREATE TABLE IF NOT EXISTS upgrade_alerted(
 host TEXT, adapter TEXT, version TEXT, PRIMARY KEY(host,adapter,version));
CREATE TABLE IF NOT EXISTS upgrade_notice_items(
 finding INTEGER, ticket TEXT, PRIMARY KEY(finding,ticket));
CREATE INDEX IF NOT EXISTS upgrade_ticket ON upgrade_notice_items(ticket);
CREATE TABLE IF NOT EXISTS upgrade_notices(
 version TEXT, cause TEXT, member TEXT, ticket TEXT NOT NULL, PRIMARY KEY(version,cause,member));
CREATE TABLE IF NOT EXISTS upgrade_sites(
 site TEXT PRIMARY KEY, name TEXT NOT NULL, terminals INTEGER NOT NULL, at TEXT NOT NULL);
"""

VERSION = "COALESCE(NULLIF({0}release_version,''),substr({0}code_sha,1,8))"


def init(db):
    """Remember what works now, so that the first upgrade after this table was made is compared with something."""
    if not db.one("SELECT 1 FROM meta WHERE key=?", CLEANUP_KEY):
        migrate_notices(db)
    if db.one("SELECT 1 FROM upgrade_checks LIMIT 1"):
        return
    version = VERSION.format("w.")
    db.run(f"""INSERT OR IGNORE INTO upgrade_checks(worker_id,adapter,version,state,errors)
               SELECT w.id,a.adapter,{version},CASE WHEN a.health='ok' THEN 'ok' ELSE 'bad' END,0
               FROM workers w JOIN adapter_usage a ON a.host=w.host
               WHERE a.health IS NOT NULL AND a.health NOT IN ('quota','auth') AND a.adapter!='gemini'""")
    db.run(f"""INSERT OR IGNORE INTO upgrade_checks(worker_id,adapter,version,state,errors)
               SELECT w.id,'gemini',{version},'ok',0 FROM workers w
               WHERE json_valid(w.gemini_probe) AND json_extract(w.gemini_probe,'$.health')='ok'""")


# ---- what a check says
def verdict(row):
    """Keep a slow response separate from a program that actually failed."""
    health = row.get("health")
    if health == "ok":
        return "ok"
    if health == "quota" or row.get("model_limited"):
        return None
    if health in ("timeout", startup.FAULT) or row.get("health_reason") in (WAIT_TIMEOUT, BUSY):
        return "timeout"
    if health in ("auth", "missing", "model", "error"):
        return "bad"


def idle(s, w):
    budget = worker_admission.budget(w, 1, 0, s.now)
    return not (budget.paused or budget.load or w.get("old_running") or s.host_running(w["host"]))


def recheck(s, worker_id):
    """A hint to wake the normal probe early. Older workers still report their periodic probes."""
    try:
        rows = s.db.all(f"""SELECT c.adapter,w.host,w.admission,w.old_running,w.slow
                            FROM upgrade_checks c JOIN workers w ON w.id=c.worker_id
                            WHERE c.worker_id=? AND c.state='pending' AND c.version={VERSION.format('w.')}""", worker_id)
        if rows and idle(s, rows[0]):
            return {"upgrade_recheck": [r["adapter"] for r in rows]}
    except Exception as exc:
        print("upgrade recheck failed:", type(exc).__name__, flush=True)
    return {}


def older(version, previous):
    """A terminal put back to an earlier version was not upgraded. Versions that are not numbers are not compared."""
    if not all(re.fullmatch(r"\d+(\.\d+)+", v) for v in (version, previous)):
        return False
    return [int(n) for n in version.split(".")] < [int(n) for n in previous.split(".")]


_PATH = re.compile(r"""(?<![\w.])(?:~|\.{1,2}|[A-Za-z]:)?[/\\][^\s:,;'"，；：。]+""")
_FILE = re.compile(r"[\w.-]*\w\.(?:json|toml|ya?ml|py|js|ts|sh|env|lock|sqlite|db|log|txt|exe|sock|pem|key)\b", re.I)


def one_line(reason):
    return _FILE.sub("…", _PATH.sub("…", " ".join((reason or "").split())))[:120]


def cause_of(reason):
    return re.sub(r"\d+", "#", reason).lower()


def observe(s, worker_id, adapters, *, succeeded=None):
    """Optional even inside a heartbeat or a task completion transaction."""
    try:
        with s.db.conn.transaction(), s.db.conn.savepoint():
            w = s.db.one(f"""SELECT id,host,gemini_probe,admission,old_running,slow,{VERSION.format('')} AS version
                             FROM workers WHERE id=?""", worker_id)
            if not w:
                return
            if w["version"]:
                # Start the window at registration, even if a task finishes before the first probe.
                s.db.run("""UPDATE upgrade_checks SET previous=version,changed_at=?,version=?,errors=0,
                            state=CASE WHEN state='pending' THEN 'ok' ELSE state END
                            WHERE worker_id=? AND version IS NOT ?""", s.now(), w["version"], worker_id, w["version"])
            if succeeded:
                # A terminal can have several workers serving the same executor.
                s.db.run("""UPDATE upgrade_checks SET previous=NULL,state='ok',errors=0
                            WHERE worker_id IN (SELECT id FROM workers WHERE host=? AND id!=?)
                            AND version=? AND adapter=? AND state='pending'""",
                         w["host"], worker_id, w["version"], succeeded)
                _observe(s, w, succeeded, None)
            elif isinstance(adapters, dict):
                for adapter, report in list(adapters.items())[:8]:
                    if (adapter in s.ADAPTER_NAMES and isinstance(report, dict)
                            and isinstance(report.get("health"), str) and report["health"] in s.PROBE_HEALTH):
                        _observe(s, w, adapter, report)
    except Exception as exc:
        print("upgrade check notice failed:", type(exc).__name__, flush=True)


def _observe(s, w, adapter, report):
    db = s.db
    worker_id = w["id"]
    old = db.one("SELECT * FROM upgrade_checks WHERE worker_id=? AND adapter=?", worker_id, adapter)
    c = dict(old or dict(version=w["version"], previous=None, changed_at=None, state=None, errors=0, seen=None))
    if report is None:  # real work on this executor, including while a check was outstanding
        said = "ok"
    else:
        if adapter == "gemini":
            row = json.loads(w["gemini_probe"] or "{}")
        else:
            row = db.one("SELECT * FROM adapter_usage WHERE host=? AND adapter=?", w["host"], adapter) or {}
        stamp = str(row.get("probe_started") or row.get("health_at") or "")
        if not stamp or stamp == c["seen"]:
            return
        if row.get("probe_started") and row["probe_started"] != startup.probe_time(report.get("probed_at"), s.now):
            return  # a delayed probe rejected by apply_usage_report
        c["seen"] = stamp
        said = verdict(row)
        if c["previous"] and c["changed_at"] and (row.get("task_ok_at") or "") >= c["changed_at"]:
            said = "ok"
            report = None

    eligible = (c["state"] in ("ok", "pending") and c["previous"]
                and (c["state"] == "pending" or c["changed_at"] >= s.now(-WINDOW_S))
                and not older(c["version"], c["previous"]))
    found = False
    if said == "ok":
        if report is None or c["state"] == "pending":
            c["previous"] = None  # settled for this version, even if a slower probe comes in later
        c.update(state="ok", errors=0)
        recover(s, w["host"], adapter)
    elif said == "timeout" and eligible:
        count = c["errors"] if c["state"] == "pending" else 0
        quiet = (row.get("health_reason") != BUSY and not report.get("resource_pressure")
                 and report.get("probe_idle", True) is True and idle(s, w))
        c.update(state="pending", errors=count + 1 if quiet else 0)
        found = c["errors"] >= AGAIN
    elif said == "bad":
        found = eligible
        c.update(state="bad", errors=0)
    else:
        c["errors"] = 0
        if c["state"] == "pending":
            # A quota response breaks the streak. Do not wake probes every heartbeat during a quota pause.
            c["state"] = "ok"
    if found:
        c["state"] = "bad"
    if c != old:
        db.run("""INSERT OR REPLACE INTO upgrade_checks(worker_id,adapter,version,previous,changed_at,state,errors,seen)
                  VALUES(?,?,?,?,?,?,?,?)""", worker_id, adapter,
               *(c[k] for k in ("version", "previous", "changed_at", "state", "errors", "seen")))
    if found and db.run("INSERT OR IGNORE INTO upgrade_alerted VALUES(?,?,?)",
                        w["host"], adapter, c["version"]).rowcount:
        reason = IDLE_TIMEOUT if said == "timeout" else one_line(row.get("health_reason")) or s.HEALTH[row["health"]]
        # Keep only the key once the detail has aged out and there is no outstanding notice to recover.
        db.run("""DELETE FROM upgrade_findings WHERE at<? AND NOT EXISTS (
                  SELECT 1 FROM upgrade_notice_items WHERE finding=upgrade_findings.id)""", s.now(-KEEP_S))
        cur = db.run("""INSERT INTO upgrade_findings(version,cause,host,worker_id,adapter,previous,reason,at)
                        VALUES(?,?,?,?,?,?,?,?)""", c["version"], cause_of(reason), w["host"], worker_id,
                     adapter, c["previous"], reason, s.now())
        tell(s, db.one("SELECT * FROM upgrade_findings WHERE id=?", cur.lastrowid))


# ---- the notices
def admins(s):
    return s.db.all("""SELECT instance_id,email FROM members WHERE project=? AND role='admin'
                       AND instance_id IS NOT NULL""", s.project())


def language(s, member):
    return i18n.known(s.mail_language(member["email"])) or "zh"


def send(s, member, title, text, ts=None, sender=SENDER, project=None):
    ticket = s.receipts.system_ticket(s.db, ts or s.now(), project or s.project(), member, title, text, sender)
    s.personal_inbox.address(s.get_task(ticket), system=True, push=True)
    return ticket


def recipients(s, worker_id):
    # Bind the registered owner to this membership, never a recycled email address.
    yield from admins(s)
    owner = s.db.one("""SELECT m.instance_id,m.email FROM workers w JOIN members m ON m.instance_id=w.owner_member_id
                        WHERE w.id=? AND m.project=? AND m.role!='admin'""", worker_id, s.project())
    if owner:
        # Personal delivery requires a project the recipient can open.
        projects = s.member_projects(owner["email"])
        yield dict(owner, project=projects[0] if projects else s.project())


def message(s, rows, lang):
    version = rows[0]["version"]
    terminals = len({r["host"] for r in rows})
    title = i18n.tr(lang, "{0} 台终端升级到 {1} 后异常", terminals, version)
    lines = [i18n.tr(lang, "{0} 的 {1} 升级后异常，版本从 {2} 变为 {3}。原因：{4}", s.machine_label(r["worker_id"]),
                     s.ADAPTER_NAMES[r["adapter"]], r["previous"], version, i18n.say(lang, r["reason"], r["reason"]))
             for r in rows[:LINES]]
    if len(rows) > LINES:
        lines.append(i18n.tr(lang, "另有 {0} 项未列出。", len(rows) - LINES))
    lines.append(i18n.tr(lang, "此通知不影响接单，也不会触发重启或回退。"))
    return title, "\n".join(lines)


def items(db, ticket):
    return db.all("""SELECT f.* FROM upgrade_notice_items i JOIN upgrade_findings f ON f.id=i.finding
                     WHERE i.ticket=? ORDER BY f.id""", ticket)


def tell(s, finding):
    db = s.db
    for m in recipients(s, finding["worker_id"]):
        key = (finding["version"], finding["cause"], m["instance_id"])
        sent = db.one("""SELECT n.ticket FROM upgrade_notices n JOIN tasks t ON t.id=n.ticket
                         WHERE n.version=? AND n.cause=? AND n.member=? AND t.status IN ('queued','running')
                         AND t.kind='inbox' AND t.created_by=? AND t.target=n.member""", *key, SENDER)
        rows = items(db, sent["ticket"]) if sent else []
        title, text = message(s, rows + [finding], language(s, m))
        if sent:
            ticket = sent["ticket"]
            db.run("UPDATE tasks SET title=?,prompt=? WHERE id=?", title, text, ticket)
        else:
            ticket = send(s, m["instance_id"], title, text, project=m.get("project"))
            db.run("INSERT OR REPLACE INTO upgrade_notices VALUES(?,?,?,?)", *key, ticket)
        db.run("INSERT INTO upgrade_notice_items VALUES(?,?)", finding["id"], ticket)


def close(db, tid, reason, ts):
    """Use the database being opened, even before the app's global database is bound."""
    t = db.one("""SELECT t.status,m.ui_lang,m.ui_lang_seen FROM tasks t LEFT JOIN members m ON m.instance_id=t.target
                  WHERE t.id=? AND t.kind='inbox' AND t.status IN ('queued','running') AND t.created_by=?
                  AND t.client_key_id IS NULL AND t.submitter_email IS NULL""", tid, SENDER)
    if not t:
        return False
    receipt = i18n.tr(i18n.known(t["ui_lang"] or t["ui_lang_seen"]), reason)
    db.run("""UPDATE tasks SET status='succeeded',result=?,finished_at=?,started_at=COALESCE(started_at,?)
              WHERE id=?""", json.dumps({"receipt": receipt, "by": SENDER}, ensure_ascii=False), ts, ts, tid)
    db.event(tid, "succeeded", {"via": SENDER, "from": t["status"], "receipt_chars": len(receipt)})
    receipts.finished(db, tid, ts)
    personal_inbox.silence(tid, db)
    return True


def recover(s, host, adapter):
    """A later version or a rollback can also prove recovery. Leave other terminals on a shared ticket."""
    db = s.db
    links = db.all("""SELECT i.finding,i.ticket FROM upgrade_findings f JOIN upgrade_notice_items i ON i.finding=f.id
                      WHERE f.host=? AND f.adapter=?""", host, adapter)
    if not links:
        return
    for fid in {r["finding"] for r in links}:
        db.run("DELETE FROM upgrade_notice_items WHERE finding=?", fid)
    for ticket in {r["ticket"] for r in links}:
        rows = items(db, ticket)
        if not rows:
            close(db, ticket, "已恢复", s.now())
        else:
            m = db.one("""SELECT m.email FROM tasks t JOIN members m ON t.target=m.instance_id
                          WHERE t.id=? AND t.kind='inbox' AND t.status IN ('queued','running')
                          AND t.created_by=? AND m.project=?""", ticket, SENDER, s.project())
            if m:
                db.run("UPDATE tasks SET title=?,prompt=? WHERE id=?", *message(s, rows, language(s, m)), ticket)


def migrate_notices(db):
    """The old monitor grouped tickets by the exact normalized reason, independently of the reader's language."""
    ts = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    cause = cause_of(WAIT_TIMEOUT)
    closed = 0
    for n in db.all("SELECT ticket FROM upgrade_notices WHERE cause=?", cause):
        closed += close(db, n["ticket"], FALSE_ALARM, ts)
    # The old wait verdict was not a real finding. It must not suppress a subsequent confirmed failure.
    db.run("""UPDATE upgrade_checks AS c SET state='pending',errors=0 WHERE state='bad' AND EXISTS (
              SELECT 1 FROM upgrade_findings f WHERE f.worker_id=c.worker_id AND f.version=c.version
              AND f.adapter=c.adapter AND f.cause=?)""", cause)
    db.run("""UPDATE upgrade_checks AS c SET state='ok',previous=NULL WHERE state='pending' AND EXISTS (
              SELECT 1 FROM workers w JOIN adapter_usage a ON a.host=w.host
              WHERE w.id=c.worker_id AND a.adapter=c.adapter AND a.task_ok_at>=c.changed_at)""")
    db.run("DELETE FROM upgrade_findings WHERE cause=?", cause)
    db.run("DELETE FROM upgrade_notices WHERE cause=?", cause)
    db.run("INSERT OR IGNORE INTO upgrade_alerted SELECT host,adapter,version FROM upgrade_findings")
    db.run("""INSERT OR IGNORE INTO upgrade_notice_items(finding,ticket)
              SELECT f.id,n.ticket FROM upgrade_notices n JOIN upgrade_findings f
              ON f.version=n.version AND f.cause=n.cause JOIN tasks t ON t.id=n.ticket
              WHERE t.kind='inbox' AND t.created_by=? AND t.status IN ('queued','running')""", SENDER)
    db.run("INSERT INTO meta(key,value) VALUES(?,?)", CLEANUP_KEY, str(closed))
    if closed:
        print(f"upgrade-monitor: closed {closed} false wait timeouts", flush=True)


# ---- a mirror tells the main site how many
def report(s):
    """Called about once a minute next to the plan. A main site from before this message refuses it: tried again later,
    and never a reason to call the connection lost."""
    from server import site_relay
    try:
        plan = s.db.plan
        if time.monotonic() < getattr(plan, "upgrade_retry", 0):
            return
        last = s.db.one("SELECT id,version FROM upgrade_findings WHERE sent=0 ORDER BY id DESC LIMIT 1")
        if not last:
            return
        n = s.db.one("SELECT COUNT(DISTINCT host) AS n FROM upgrade_findings WHERE version=? AND id<=?",
                     last["version"], last["id"])["n"]
        plan.upgrade_retry = time.monotonic() + RETRY_S
        site_relay._exchange(dict(op="site_health", terminals=n), 1024, 5)
        s.db.run("UPDATE upgrade_findings SET sent=1 WHERE id<=?", last["id"])
        plan.upgrade_retry = 0
    except Exception as exc:
        print("upgrade count not sent:", type(exc).__name__, flush=True)


def receive(s, site, message):
    """On the main site. The peer is already identified; the message holds a number and nothing else."""
    n = message.get("terminals")
    if set(message) != {"op", "terminals"} or type(n) is not int or not 0 < n < 10**6:
        raise ValueError("invalid count")
    with s.db.conn.transaction():
        ts = s.now()
        old = s.db.one("SELECT * FROM upgrade_sites WHERE site=?", site.instance)
        if old and old["terminals"] == n and old["at"] >= s.now(-SAME_S):
            return {"ok": True}
        s.db.run("INSERT OR REPLACE INTO upgrade_sites VALUES(?,?,?,?)", site.instance, site.name, n, ts)
        # The count is for statistics. Only the reporting site can address a terminal's issue.
    return {"ok": True}
