"""Is the attachment storage reachable? One plain request every 30 seconds: no key, no signature, no object.

Gone for 3 minutes: the console says so and the administrators of the deployment that owns the storage are told once;
back again (two good answers in a row): the note goes away and they are told once more. A mirror site that uses the main
site's storage only asks the main site for yes or no; a mirror with a storage of its own watches that one. The state is
kept in the database, so a restart neither forgets an outage nor announces it again.

Watched is the storage new files are written to. Once that is R2, the original one is looked at as well, for as long as
files are left in it, so that they are called unreachable instead of being given links that open nothing.

Also here: a queued order whose input files can never arrive fails with the reason instead of waiting for ever."""
import asyncio
import json
import threading
import time

import httpx

from server import attach, attachment_relay, attachment_store, local_store

INTERVAL, DOWN_AFTER, GAP = 30, 180, 600
PATIENCE, FRESH = 10, 10
HOLD_GRACE = 300
KEY = "storage-health"
SENDER = "storage-health"
CODE = "STORAGE_UNREACHABLE"
TEXT = "附件存储连接异常，请稍后重试"
MOVED = "新附件和成果已改用新的存储，未传完的成果正在自动上传。原存储暂时连不上，之前的附件暂时打不开。"
GONE = {"ATTACHMENT_MISSING": "任务附件已缺失或被删除，请重新上传附件后提交任务。",
        "ATTACHMENT_NOT_READY": "任务附件未上传完成，请重新上传附件后提交任务。",
        "ATTACHMENT_EXPIRED": "任务附件已过期，请重新上传附件后提交任务。"}


class Health:
    def __init__(self):
        self.lock = threading.Lock()
        self.bad, self.good, self.at = False, 0, None   # the last answer, good ones in a row, when (monotonic)
        self.asked = None                               # when a mirror last asked for the address of the links
        self.main_pending = False
        self.held = {}                                  # queued order -> (its hold, since when)


def of(s) -> Health:
    return s.db.__dict__.setdefault("storage_health", Health())


def reachable(origin) -> bool:
    """Any answer below 500 is a storage that works, a refusal included."""
    try:
        with httpx.stream("GET", origin + "/", timeout=PATIENCE, follow_redirects=False) as r:
            return r.status_code < 500
    except httpx.HTTPError:
        return False


def state(s) -> dict:
    row = s.db.one("SELECT value FROM meta WHERE key=?", KEY)
    return json.loads(row["value"]) if row else {}


def _keep(s, value) -> None:
    if value:
        s.db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", KEY, json.dumps(value))
    else:
        s.db.run("DELETE FROM meta WHERE key=?", KEY)


def down(s) -> bool:
    """Network failures have a grace period. A known missing configuration does not."""
    return pending(s) or bool(state(s).get("shown"))


def pending(s):
    return attachment_store.pending(s.db) or of(s).main_pending


def _ask_main(s=None):
    try:
        answer = attachment_relay.exchange({"op": "health"})
        if s:
            of(s).main_pending = answer.get("config_pending") is True
        if s and isinstance(answer.get("origins"), list):
            attachment_store.note(s.db, extra=answer["origins"][:4], main_down=bool(answer.get("origin_down")))
        return bool(answer.get("down")), bool(answer.get("failing"))
    except (attach.StorageError, AttributeError):
        return False, False     # the main site is restarting, or older than this question: nothing is claimed


def answer(s) -> dict:
    """What a mirror site on this storage is told. The address is for its content policy alone, never for a page."""
    if pending(s):
        return {"down": True, "failing": True, "config_pending": True}
    store = getattr(attachment_store.control(s.db), "store", None)
    return {"down": down(s), "failing": of(s).bad} | (
        {"origins": [store.origin], "origin_down": attachment_store.down(s.db)} if store else {})


def learn(s) -> None:
    """A mirror site: ask the main site which address links have, at most every 10 seconds."""
    health = of(s)
    if health.asked is not None and time.monotonic() - health.asked < FRESH:
        return
    try:
        relayed = isinstance(s.storage(), attachment_relay.Client)
    except s.HTTPException:
        return
    if relayed:
        health.asked = time.monotonic()
        _ask_main(s)


def observe_origin(s) -> None:
    """Can files that stayed on the original storage be opened?"""
    try:
        client = s.storage()
    except s.HTTPException:
        return
    if isinstance(client, attachment_relay.Client):
        return      # the main site knows
    old = attachment_store.place(client) == attachment_store.CLOUD and attachment_store.used(s.db, attachment_store.ORIGIN)
    attachment_store.note(s.db, down=bool(old and not reachable(s.storage_origin())))


def observe(s) -> None:
    """One look. Does nothing where no storage is set up."""
    health = of(s)
    with health.lock:
        try:
            client = s.storage()
        except s.HTTPException:
            return
        if isinstance(client, attachment_relay.Client):
            shown, health.bad = _ask_main(s)
            health.at = time.monotonic()
            if shown != down(s):
                _keep(s, {"shown": True} if shown else None)
            return
        if isinstance(client, local_store.Local):
            ok = True  # opening the directory and the signing key succeeded; capacity is a separate warning
        elif isinstance(client, attach.S3):
            ok = reachable(client.origin)
        else:
            return
        health.bad, health.at = not ok, time.monotonic()
        health.good = health.good + 1 if ok else 0
        now, before = time.time(), state(s)
        if ok:
            if before and health.good >= 2:
                with s.db.conn.transaction():
                    _keep(s, None)
                    if before.get("told"):
                        _tell(s, "附件存储已恢复", MOVED if attachment_store.down(s.db) else
                              "附件存储已恢复连接，未传完的成果正在自动上传，无需处理。")
            return
        if not before or not before.get("shown") and now - before["seen"] > GAP:
            before = {"since": now}     # nobody looked for a while: not known to be the same outage
        after = before | {"seen": now}
        with s.db.conn.transaction():
            if not after.get("shown") and now - after["since"] >= DOWN_AFTER:
                after["shown"] = True
                if not s.storage_conf()["project"].startswith("pool-"):     # a mirror's outage is the main site's news
                    after["told"] = True
                    _tell(s, "附件存储连接异常", "附件存储已超过 3 分钟无法连接。任务照常执行，成果恢复后自动上传。"
                                                 "请检查存储服务和网络。")
            _keep(s, after)


def changed(s) -> None:
    """New files go to another storage, which has just passed a test: that is one good answer."""
    health = of(s)
    with health.lock:
        health.bad, health.good = False, 1
    try:
        observe_origin(s)
        observe(s)
    except Exception as exc:        # the switch is made; the next look is 30 seconds away
        print(f"storage health after a switch failed: {type(exc).__name__}", flush=True)


def _tell(s, title, text) -> None:
    for m in s.db.all("SELECT instance_id FROM members WHERE project=? AND role='admin'", s.project()):
        tid = s.receipts.system_ticket(s.db, s.now(), s.project(), m["instance_id"], title, text, SENDER)
        s.personal_inbox.address(s.get_task(tid), system=True, push=True)


def failing(s) -> bool:
    """For an upload about to begin. After a failed look, looks again (at most every 10 seconds, one at a time)."""
    health = of(s)
    if not health.bad:
        return False
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        if time.monotonic() - health.at >= FRESH:
            observe(s)
    return health.bad


def refuse(s) -> None:
    if pending(s):
        raise s.HTTPException(503, {"error_code": "STORAGE_CONFIG", "error_msg": attachment_store.PENDING_TEXT})
    if failing(s):
        raise s.HTTPException(503, {"error_code": CODE, "error_msg": TEXT})


def relay_error(s):
    """The main site did not carry out an attachment request: is its storage the reason?"""
    if _ask_main()[1]:
        return s.HTTPException(503, {"error_code": CODE, "error_msg": TEXT})
    return s.HTTPException(503, {"error_code": "STORAGE_NOT_READY"})


def _missing(s, t):
    """Why this order's files cannot be handed out, when waiting does not help."""
    hold = s.input_hold(t)
    if hold:
        code = hold["error_code"]   # any other hold is an older record to look into, or files on their way
        return (code, GONE[code]) if code in GONE else None
    if not s.chosen_inputs(t["id"]):
        return None
    for a in s.task_attachments(t["id"], s.LEASE_URL_TTL, "input"):
        if not a.get("url"):
            if a.get("storage_error") == attachment_store.DOWN:
                return attachment_store.DOWN, "原存储暂时连不上，无法读取任务附件，请重新上传附件后提交任务。"
            if attachment_relay.away(s):
                return None     # the main site is on the other server or restarting: wait, and count from its return
            return CODE, "附件存储连接异常，无法读取任务附件，请稍后重试。"
    return None


def release_held(s) -> None:
    """Orders that have been waiting 5 minutes for files that are gone, or that cannot be signed, fail."""
    health, now, held = of(s), time.monotonic(), {}
    for t in s.db.all("SELECT * FROM tasks WHERE status='queued' AND kind='run'"
                      " AND EXISTS (SELECT 1 FROM meta WHERE key IN ('wb-sel:'||tasks.id, ?||tasks.id))", s.CONV_IN):
        problem = _missing(s, t)
        if not problem:
            continue
        code, since = health.held.get(t["id"], (None, now))
        held[t["id"]] = (problem[0], since if code == problem[0] else now)
        if now - held[t["id"]][1] >= HOLD_GRACE:
            with s.db.conn.transaction():
                current = s.get_task(t["id"])
                if current["status"] == "queued" and _missing(s, current):
                    s.fail_queued(current, *problem)
            del held[t["id"]]
    health.held = held


async def loop(s) -> None:
    while True:
        for look in (observe_origin, observe, release_held):
            try:
                await asyncio.to_thread(look, s)
            except Exception as exc:
                print(f"storage health {look.__name__} failed: {type(exc).__name__}", flush=True)
        await asyncio.sleep(INTERVAL)
