"""The timer's backup of this site (deploy/cloud/cloudctl.py timed_backup): the administrators are told once when one
takes more than five minutes, a copy that is still being made included, and once more when one is quick again. The same
for the daily full check of the database: once when it finds damage, once when it passes again.

The backup is a job of its own and only leaves a note beside the database. Whether it is still running shows in its
lock: a mirror site does not see the processes of its host. What was told is kept in the database, so a restart
neither forgets it nor says it twice. A site without that job has no note, and nothing happens."""
import asyncio
import fcntl
import json
import os
import time
from pathlib import Path

from server import i18n, mailer

INTERVAL, SLOW_S = 60, 300
KEY = SENDER = "backup-watch"
STATUS, LOCK = ".backup-status.json", ".backup.lock"      # cloudctl.BACKUP_STATUS, BACKUP_LOCK


def _running(path) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def look(directory: Path, now: float) -> dict:
    """slow: the seconds of a backup that took or is taking too long, 0 after a quick one, None when not known.
    damaged: what the last full check said, None before the first."""
    try:
        note = json.loads((directory / STATUS).read_text())
    except (OSError, ValueError):
        note = None
    if not isinstance(note, dict):
        return {"slow": None, "damaged": None}
    slow = None
    if _number(note.get("finished")) and _number(note.get("seconds")) is not None:
        slow = note["seconds"] if note["seconds"] > SLOW_S else 0
    started = _number(note.get("started"))
    if started and _running(directory / LOCK):
        so_far = now - started
        slow = so_far if so_far > SLOW_S else slow
    return {"slow": slow, "damaged": {"failed": True, "ok": False}.get(note.get("full")),
            "seconds": _number(note.get("seconds")), "finished": _number(note.get("finished")) or 0}


def _tell(s, title, text, *values) -> None:
    for m in s.db.all("SELECT instance_id,email FROM members WHERE project=? AND role='admin'", s.project()):
        lang = s.mail_language(m["email"] or "")
        tid = s.receipts.system_ticket(s.db, s.now(), s.project(), m["instance_id"], i18n.tr(lang, title),
                                       i18n.tr(lang, text, *values), SENDER)
        s.personal_inbox.address(s.get_task(tid), system=True, push=True)


def observe(s) -> None:
    seen = look(Path(s.db.path).parent, time.time())
    row = s.db.one("SELECT value FROM meta WHERE key=?", KEY)
    before = json.loads(row["value"]) if row else {}
    now = time.time()
    if before.get("slow") and seen["slow"] == 0 and seen["finished"] <= before["since"]:
        seen["slow"] = None     # the one that was slow never got to its end: the last good one is older and says nothing
    after = {"slow": before.get("slow", False) if seen["slow"] is None else seen["slow"] > 0,
             "damaged": before.get("damaged", False) if seen["damaged"] is None else seen["damaged"]}
    if after == {"slow": before.get("slow", False), "damaged": before.get("damaged", False)}:
        return
    site = mailer.site() or s.project()
    with s.db.conn.transaction():
        since = before.get("since", 0) if before.get("slow") else now
        s.db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", KEY, json.dumps(after | {"since": since}))
        if after["slow"] and not before.get("slow"):
            _tell(s, "定时备份用时过长", "站点 {0} 的定时备份已用时 {1} 分钟，超过 5 分钟。网站可能变慢，请检查服务器硬盘。恢复后会再通知一次。",
                  site, f"{seen['slow'] / 60:.1f}")
        elif before.get("slow") and not after["slow"]:
            _tell(s, "定时备份已恢复正常", "站点 {0} 的定时备份已恢复正常，最近一次用时 {1} 秒，无需处理。",
                  site, round(seen["seconds"]))
        if after["damaged"] and not before.get("damaged"):
            _tell(s, "数据库完整检查未通过", "站点 {0} 的数据库每日完整检查未通过，请尽快处理。检查通过之前，新的备份不会替换已有的备份。", site)
        elif before.get("damaged") and not after["damaged"]:
            _tell(s, "数据库完整检查已通过", "站点 {0} 的数据库完整检查已通过，定时备份已恢复，无需处理。", site)


async def loop(s) -> None:
    while True:
        await asyncio.sleep(INTERVAL)
        try:
            await asyncio.to_thread(observe, s)
        except Exception as exc:        # the next look is a minute away
            print(f"backup watch failed: {type(exc).__name__}", flush=True)
