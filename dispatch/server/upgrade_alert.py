"""Tell the admins when an executor stops working after its terminal was upgraded.

One terminal's executor worked, the terminal runs another version since, and two checks in a row fail: that is one
finding. All findings of the same version with the same reason share one notice per admin; a further terminal is added
to its text. Findings are only told. Nothing here pauses, restarts, rolls back or changes what an executor may do.

A mirror's findings stay on the mirror. The main site hears one number: how many terminals.
"""
from __future__ import annotations

import json
import re
import time

from server import i18n

SENDER = "upgrade-monitor"
AGAIN = 2                    # failed checks in a row
WINDOW_S = 24 * 3600         # later than this, the upgrade is no longer the likely cause
NEUTRAL = {"quota", "auth"}  # says nothing about the version
BUSY = "机器繁忙或内存紧张，自检超时"   # the worker's own words: the machine was too busy to answer in time
LINES = 20
RETRY_S = 600
SAME_S = 3600                # the same number from the same site: its answer was lost on the way
KEEP_S = 90 * 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS upgrade_checks(
 worker_id TEXT, adapter TEXT, version TEXT, previous TEXT, changed_at TEXT, state TEXT,
 errors INTEGER NOT NULL DEFAULT 0, seen TEXT, PRIMARY KEY(worker_id,adapter));
CREATE TABLE IF NOT EXISTS upgrade_findings(
 id INTEGER PRIMARY KEY, version TEXT NOT NULL, cause TEXT NOT NULL, host TEXT NOT NULL, worker_id TEXT NOT NULL,
 adapter TEXT NOT NULL, previous TEXT NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
 UNIQUE(version,cause,host,adapter));
CREATE TABLE IF NOT EXISTS upgrade_notices(
 version TEXT, cause TEXT, member TEXT, ticket TEXT NOT NULL, PRIMARY KEY(version,cause,member));
CREATE TABLE IF NOT EXISTS upgrade_sites(
 site TEXT PRIMARY KEY, name TEXT NOT NULL, terminals INTEGER NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS upgrade_site_notices(member TEXT PRIMARY KEY, ticket TEXT NOT NULL, since TEXT NOT NULL);
"""

VERSION = "COALESCE(NULLIF({0}release_version,''),substr({0}code_sha,1,8))"


def init(db):
    """Remember what works now, so that the first upgrade after this table was made is compared with something."""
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
    """ok, bad, or None when the result says nothing about the version."""
    health = row.get("health")
    if health == "ok":
        return "ok"
    if not health or health in NEUTRAL or row.get("model_limited") or (row.get("health_reason") or "").startswith(BUSY):
        return None
    return "bad"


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


def observe(s, worker_id, adapters):
    """After a terminal's report was stored. Must never fail the register or heartbeat it came with."""
    try:
        if not isinstance(adapters, dict):
            return
        with s.db.conn.transaction():
            for adapter in list(adapters)[:8]:
                if isinstance(adapter, str) and adapter in s.ADAPTER_NAMES:
                    _observe(s, worker_id, adapter)
    except Exception as exc:
        print("upgrade check notice failed:", type(exc).__name__, flush=True)


def _observe(s, worker_id, adapter):
    db = s.db
    w = db.one(f"SELECT id,host,gemini_probe,{VERSION.format('')} AS version FROM workers WHERE id=?", worker_id)
    if not w:
        return
    if adapter == "gemini":
        row = json.loads(w["gemini_probe"] or "{}")
    else:
        row = db.one("SELECT * FROM adapter_usage WHERE host=? AND adapter=?", w["host"], adapter) or {}
    stamp = str(row.get("probe_started") or row.get("health_at") or "")
    if not stamp:
        return
    old = db.one("SELECT * FROM upgrade_checks WHERE worker_id=? AND adapter=?", worker_id, adapter)
    c = dict(old or dict(version=w["version"], previous=None, changed_at=None, state=None, errors=0, seen=None))
    if w["version"] and w["version"] != c["version"]:
        c.update(previous=c["version"], changed_at=s.now(), version=w["version"], errors=0)
    found = False
    if stamp != c["seen"]:          # a report may repeat the last check
        c["seen"] = stamp
        said = verdict(row)
        if said == "bad":
            c["errors"] += 1
            if c["errors"] >= AGAIN:
                found = (c["state"] == "ok" and c["previous"] and c["changed_at"] >= s.now(-WINDOW_S)
                         and not older(c["version"], c["previous"]))
                c["state"] = "bad"
        else:
            c["errors"] = 0
            c["state"] = said or c["state"]
    if c == old:
        return
    db.run("""INSERT OR REPLACE INTO upgrade_checks(worker_id,adapter,version,previous,changed_at,state,errors,seen)
              VALUES(?,?,?,?,?,?,?,?)""", worker_id, adapter,
           *(c[k] for k in ("version", "previous", "changed_at", "state", "errors", "seen")))
    if found:
        reason = one_line(row.get("health_reason")) or s.HEALTH.get(row["health"]) or s.HEALTH["error"]
        cause = cause_of(reason)
        db.run("DELETE FROM upgrade_findings WHERE at<?", s.now(-KEEP_S))
        if db.run("""INSERT OR IGNORE INTO upgrade_findings(version,cause,host,worker_id,adapter,previous,reason,at)
                     VALUES(?,?,?,?,?,?,?,?)""", c["version"], cause, w["host"], worker_id, adapter, c["previous"],
                  reason, s.now()).rowcount:
            tell(s, c["version"], cause)


# ---- the notices
def admins(s):
    return s.db.all("""SELECT instance_id,email FROM members WHERE project=? AND role='admin'
                       AND instance_id IS NOT NULL""", s.project())


def language(s, member):
    return i18n.known(s.mail_language(member["email"])) or "zh"


def send(s, member, title, text, ts=None, sender=SENDER):
    ticket = s.receipts.system_ticket(s.db, ts or s.now(), s.project(), member, title, text, sender)
    s.personal_inbox.address(s.get_task(ticket), system=True, push=True)
    return ticket


def tell(s, version, cause):
    rows = s.db.all("SELECT * FROM upgrade_findings WHERE version=? AND cause=? ORDER BY id", version, cause)
    terminals = len({r["host"] for r in rows})
    for m in admins(s):
        lang = language(s, m)
        title = i18n.tr(lang, "{0} 台终端升级到 {1} 后异常", terminals, version)
        lines = [i18n.tr(lang, "{0} 的 {1} 升级后异常，版本从 {2} 变为 {3}。原因：{4}", s.machine_label(r["worker_id"]),
                         s.ADAPTER_NAMES[r["adapter"]], r["previous"], version, i18n.say(lang, r["reason"], r["reason"]))
                 for r in rows[:LINES]]
        if len(rows) > LINES:
            lines.append(i18n.tr(lang, "另有 {0} 项未列出。", len(rows) - LINES))
        lines.append(i18n.tr(lang, "此通知不影响接单，也不会触发重启或回退。"))
        text = "\n".join(lines)
        sent = s.db.one("SELECT ticket FROM upgrade_notices WHERE version=? AND cause=? AND member=?",
                        version, cause, m["instance_id"])
        if sent:
            s.db.run("UPDATE tasks SET title=?, prompt=? WHERE id=?", title, text, sent["ticket"])
        else:
            s.db.run("INSERT INTO upgrade_notices VALUES(?,?,?,?)", version, cause, m["instance_id"],
                     send(s, m["instance_id"], title, text))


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
        for m in admins(s):
            member = m["instance_id"]
            lang = language(s, m)
            open_ = s.db.one("""SELECT n.ticket,n.since FROM upgrade_site_notices n JOIN tasks t ON t.id=n.ticket
                                WHERE n.member=? AND t.status='queued'""", member)
            since = open_["since"] if open_ else ts
            rows = s.db.all("SELECT name,terminals FROM upgrade_sites WHERE at>=? ORDER BY at,name", since)
            lines = [i18n.tr(lang, "{0} 站有 {1} 台终端升级后异常", r["name"], r["terminals"]) for r in rows]
            title = lines[0] if len(rows) == 1 else i18n.tr(lang, "{0} 个站点有终端升级后异常", len(rows))
            text = "\n".join(lines + [i18n.tr(lang, "详情已发给对应站点的管理员。")])
            if open_:
                s.db.run("UPDATE tasks SET title=?, prompt=? WHERE id=?", title, text, open_["ticket"])
            else:
                s.db.run("INSERT OR REPLACE INTO upgrade_site_notices VALUES(?,?,?)", member,
                         send(s, member, title, text, ts), ts)
    return {"ok": True}
