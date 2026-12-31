"""can the terminals read a project's repository, who has to do what when they cannot, and checking again.

A terminal uses its own GitHub login. This module asks every online terminal for one read-only look at a repository
(git ls-remote, worker/repo_check.py) when the repository is linked, when somebody presses 「重新检查」 and every
RETRY_S while the last answer was not a yes. A yes is kept until a task is refused or somebody asks again.

repo_checks holds the last answer per terminal; repo_denials stays the one table the dispatcher reads, so neither
submitting nor leasing an order ever waits for a check. Terminals collect their checks with a long poll
(/w/repo-checks), which is what makes the answer arrive in seconds instead of at the next heartbeat.
Only a GitHub user name is ever accepted from a terminal: never a token, an e-mail address or git's own output."""
import asyncio
import re
import uuid

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field

from server import project_repositories as repositories
from server.lease_wakeup import LeaseWakeup

FEATURE = "repo_check"
RETRY_S = 300          # a failed check is made again after this long
RESEND_S = 60          # a check handed to a terminal that never answered is handed out again
SILENT_S = 30          # after this long without an answer the page stops saying 正在检查
DENIAL_S = 86400
POLL_S = 25
RESCAN_S = 5
BATCH = 10
STATUSES = ("ok", "denied", "error")
STEPS = ("login", "invite", "accept")
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
MANUAL = "1.5"
DENIED = "终端无仓库访问权限"
CODES = ("REPO_AUTH", "REPO_ACCESS_DENIED")

SCHEMA = """
CREATE TABLE IF NOT EXISTS repo_checks(
  worker_id TEXT NOT NULL, repo_key TEXT NOT NULL, repo TEXT NOT NULL,
  status TEXT, step TEXT, login TEXT, requested_at TEXT, checked_at TEXT, next_at TEXT, ticket TEXT,
  PRIMARY KEY(worker_id, repo_key));
CREATE INDEX IF NOT EXISTS repo_checks_due ON repo_checks(worker_id, next_at) WHERE next_at IS NOT NULL;
"""
LINKED = """(SELECT repo_key FROM project_repos UNION SELECT repo_key FROM project_repo_grants)"""

wake = LeaseWakeup()   # its own bell: a check never wakes the lease polls


def key_of(raw):
    try:
        return repositories.identity(raw)
    except HTTPException:
        return None   # a legacy address nobody can be asked about


def web_slug(raw):
    """owner/name as it was typed, for a repository on github.com; None for any other host."""
    key = key_of(raw)
    if not key or "://" in key:
        return None
    return "/".join(re.split(r"[/:]", raw.strip().removesuffix("/"))[-2:]).removesuffix(".git")


# ---- asking the terminals

def ask(s, raw, *, again=False, worker_id=None):
    """Queue one check per online terminal. again: also those that said yes, and forget the recorded refusals."""
    key = key_of(raw)
    if not key:
        return
    with s.db.conn.transaction():
        if again:
            s.db.run("DELETE FROM repo_denials WHERE repo=? AND (? IS NULL OR worker_id=?)",
                     s.normalize_repo(raw), worker_id, worker_id)
        for w in s.online_executors():
            if not s.has_feature(w, FEATURE) or worker_id not in (None, w["id"]):
                continue
            s.db.run("""INSERT INTO repo_checks(worker_id,repo_key,repo,requested_at,next_at) VALUES(?,?,?,?,?)
                        ON CONFLICT(worker_id,repo_key) DO UPDATE SET repo=excluded.repo,
                          requested_at=excluded.requested_at, next_at=excluded.next_at, ticket=NULL
                        WHERE ? OR repo_checks.status IS NOT 'ok'""", w["id"], key, raw, s.now(), s.now(), again)
    if again:
        s.db.lease_wakeup.notify()
    s.db.conn.wake(wake.notify)


def forget(s, raw):
    """The repository left a project: stop checking it once no project has it."""
    key = key_of(raw)
    if key and not s.db.one(f"SELECT 1 FROM {LINKED} WHERE repo_key=?", key):
        s.db.run("DELETE FROM repo_checks WHERE repo_key=?", key)


def registered(s, wid):
    """A terminal started again (its refusals were just cleared): look again now where it was not a yes."""
    s.db.run("UPDATE repo_checks SET next_at=? WHERE worker_id=? AND status IS NOT 'ok'", s.now(), wid)


def refused(s, wid, raw):
    """A task was refused by the repository on this terminal (its denial is already recorded)."""
    key = key_of(raw)
    if not key:
        return
    known = last_login(s, wid)
    # Look at once only when the account to invite is not known yet. Otherwise wait the usual time: a repository
    # that can be read but still refuses tasks must not be cleared and refused over and over.
    s.db.run("""INSERT INTO repo_checks(worker_id,repo_key,repo,status,login,checked_at,next_at)
                VALUES(?,?,?,'denied',?,?,?) ON CONFLICT(worker_id,repo_key) DO UPDATE SET status='denied',
                checked_at=excluded.checked_at, next_at=excluded.next_at, requested_at=NULL, ticket=NULL""",
             wid, key, raw, known, s.now(), s.now(RETRY_S if known else 0))
    s.db.conn.wake(wake.notify)


def last_login(s, wid):
    row = s.db.one("""SELECT login FROM repo_checks WHERE worker_id=? AND login IS NOT NULL
                      ORDER BY checked_at DESC LIMIT 1""", wid)
    return row and row["login"]


def adopt(s, wid):
    """Rows this terminal lacks: refusals recorded before checks existed, and repositories that were linked while
    it was away."""
    linked = None
    for d in s.db.all("SELECT repo,expires_at FROM repo_denials WHERE worker_id=? AND expires_at>?", wid, s.now()):
        if s.db.one("SELECT 1 FROM repo_checks WHERE worker_id=? AND repo_key=?", wid, d["repo"]):
            continue
        if linked is None:
            linked = s.db.all("SELECT repo FROM project_repos UNION SELECT repo FROM project_repo_grants")
        for r in linked:
            if s.normalize_repo(r["repo"]) == d["repo"] and (key := key_of(r["repo"])):
                s.db.run("""INSERT OR IGNORE INTO repo_checks(worker_id,repo_key,repo,status,next_at)
                            VALUES(?,?,?,'denied',?)""", wid, key, r["repo"], s.now())
    s.db.run(f"""INSERT OR IGNORE INTO repo_checks(worker_id,repo_key,repo,next_at)
                 SELECT ?,repo_key,min(repo),? FROM repo_checks c WHERE repo_key IN {LINKED} AND NOT EXISTS
                   (SELECT 1 FROM repo_checks mine WHERE mine.worker_id=? AND mine.repo_key=c.repo_key)
                 GROUP BY repo_key""", wid, s.now(), wid)


def take(s, wid):
    out = []
    if not s.db.one("SELECT 1 FROM repo_checks WHERE worker_id=? AND next_at<=? LIMIT 1", wid, s.now()):
        return out
    with s.db.conn.transaction():
        for row in s.db.all("""SELECT repo_key,repo FROM repo_checks WHERE worker_id=? AND next_at<=?
                               ORDER BY requested_at IS NULL, next_at LIMIT ?""", wid, s.now(), BATCH):
            ticket = uuid.uuid4().hex
            s.db.run("UPDATE repo_checks SET ticket=?,next_at=? WHERE worker_id=? AND repo_key=?",
                     ticket, s.now(RESEND_S), wid, row["repo_key"])
            out.append({"ticket": ticket, "repo": row["repo"]})
    return out


def answer(s, wid, ticket, status, step=None, login=None):
    """One terminal's answer. An answer to a check that was asked again meanwhile is dropped."""
    step = step if step in STEPS else None
    login = login if isinstance(login, str) and LOGIN.fullmatch(login) else None
    with s.db.conn.transaction():
        row = s.db.one("SELECT * FROM repo_checks WHERE worker_id=? AND ticket=?", wid, ticket)
        if not row or status not in STATUSES:
            return False
        denial = s.normalize_repo(row["repo"])
        if status == "error" and s.db.one("SELECT 1 FROM repo_denials WHERE worker_id=? AND repo=? AND expires_at>?",
                                          wid, denial, s.now()):
            status, step, login = "denied", row["step"], row["login"]   # no answer from GitHub changes nothing
        elif status == "ok":
            s.db.run("DELETE FROM repo_denials WHERE worker_id=? AND repo=?", wid, denial)
        elif status == "denied":
            s.db.run("INSERT OR REPLACE INTO repo_denials VALUES(?,?,?)", wid, denial, s.now(DENIAL_S))
        s.db.run("""UPDATE repo_checks SET status=?,step=?,login=COALESCE(?,CASE WHEN ?='login' THEN NULL ELSE login END),
                    requested_at=NULL,checked_at=?,next_at=?,ticket=NULL WHERE worker_id=? AND repo_key=?""",
                 status, step, login, step, s.now(), None if status == "ok" else s.now(RETRY_S), wid, row["repo_key"])
    if status == "ok":
        s.db.lease_wakeup.notify()
    elif status == "denied":
        end_waiting(s, denial)
    return True


# ---- orders

def denied_somewhere(s, raw):
    return bool(raw and s.db.one("SELECT 1 FROM repo_denials WHERE repo=? AND expires_at>? LIMIT 1",
                                 s.normalize_repo(raw), s.now()))


def end_if_nobody(s, t):
    """Fail a queued order at once when every terminal that could take it is refused by its repository."""
    if t["kind"] != "run" or t["status"] != "queued" or not denied_somewhere(s, t.get("repo")):
        return False
    routed = s.continuation.project(s, t)
    if routed.get("_holder"):
        return False   # only that terminal has the unpublished work: it waits there for the permission
    if not t.get("psession"):   # an ordinary order may leave a named or previous terminal
        routed = dict(routed, pin_worker=None, session_key=None)
    could = [w for w in s.online_executors()
             if s.has_executor(routed, [w], ignore_quota=True, ignore_repo=True, ignore_pauses=True)]
    if not could or not all(s.repo_denied(t, w) for w in could):
        return False
    fail(s, t, could)
    return True


def end_waiting(s, denial):
    for t in s.db.all("""SELECT * FROM tasks WHERE status='queued' AND kind='run' AND repo IS NOT NULL
                         AND continued_from IS NULL"""):
        if s.normalize_repo(t["repo"]) == denial:
            end_if_nobody(s, t)


def fail(s, t, workers):
    tried = [r["worker_id"] for r in s._json_list(t.get("stops")) if r["reason"] == "REPO_AUTH"]
    names = "、".join(dict.fromkeys(map(s.machine_label, [*tried, *(w["id"] for w in workers)])))
    s.fail_queued(t, "REPO_AUTH", f"{DENIED}（已尝试：{names}）。" + steps_text(view(s, t["repo"])))


def for_task(s, t, reason=None):
    """The `repo_access` field of an order that did not start, or waits, because of its repository."""
    if not t.get("repo"):
        return None
    if t["status"] == "failed" and t.get("error_code") in CODES or t["status"] == "queued" and reason == "REPO_AUTH":
        return view(s, t["repo"])
    return None


# ---- what people read

def label(s, host):
    num = s.machine_row(host)["num"]
    return (f"{num} 号机", f"Machine {num}") if num is not None else ("未编号终端", "Unnumbered terminal")


def view(s, raw, private=False):
    """One repository over all shared terminals (private: an admin's view of the private ones too). Numbers and GitHub user names only: no host names."""
    slug, key, stamp = web_slug(raw), key_of(raw), s.now()
    rows = {r["worker_id"]: r for r in s.db.all("SELECT * FROM repo_checks WHERE repo_key=?", key or "")}
    denied = {r["worker_id"] for r in s.db.all("SELECT worker_id FROM repo_denials WHERE repo=? AND expires_at>?",
                                               s.normalize_repo(raw), stamp)}
    hosts = {}
    for w in s.online_executors():
        if s.pool_policy(w["host"])["state"] not in (("public", "private") if private else ("public",)):
            continue
        row = rows.get(w["id"]) or {}
        if row.get("requested_at"):
            state = "checking" if row["requested_at"] > s.now(-SILENT_S) else "silent"
        elif w["id"] in denied or row.get("status") == "denied":
            state = "denied"
        elif row.get("status"):
            state = row["status"]
        else:
            state = "unchecked" if s.has_feature(w, FEATURE) else "outdated"
        hosts.setdefault(w["host"], []).append((state, w["id"], row))
    # several workers of one machine share its login: the least good answer speaks for the machine
    order = ("checking", "denied", "silent", "error", "outdated", "unchecked", "ok")
    machines = []
    for host, found in hosts.items():
        state, wid, row = min(found, key=lambda f: order.index(f[0]))
        zh, en = label(s, host)
        step = row.get("step") if state == "denied" else None
        machines.append({"label": zh, "label_en": en, "num": s.machine_row(host)["num"], "state": state, "step": step,
                         "login": (row.get("login") or last_login(s, wid)) if state == "denied" and step != "login"
                         else None})
    machines.sort(key=lambda m: (m["num"] is None, m["num"] or 0))
    count = {state: sum(m["state"] == state for m in machines) for state in order}
    accounts = {}
    for m in machines:
        if m["state"] == "denied" and m["login"]:
            group = accounts.setdefault(m["login"].lower(), {"login": m["login"], "machines": [], "machines_en": [],
                                                             "accept": True})
            group["machines"].append(m["label"])
            group["machines_en"].append(m["label_en"])
            group["accept"] = group["accept"] and m["step"] == "accept"
    if count["checking"]:
        state = "checking"
    elif count["denied"]:
        state = "partial" if count["ok"] else "denied"
    elif count["ok"]:
        state = "ok"
    elif not machines:
        state = "offline"
    else:
        state = "error" if count["error"] or count["silent"] else "unchecked"
    return {"repo": raw, "slug": slug, "state": state, "total": len(machines), "ok": count["ok"],
            "denied": count["denied"], "checking": count["checking"], "outdated": count["outdated"],
            "machines": machines, "accounts": list(accounts.values()),
            "settings_url": f"https://github.com/{slug}/settings/access" if slug else None, "manual": MANUAL,
            "checked_at": max((r["checked_at"] for r in rows.values() if r["checked_at"]), default=None)}


def steps_text(v):
    """The three steps in one line, for connectors, notifications and the order's own error text."""
    missing = [m["label"] for m in v["machines"] if m["state"] == "denied" and m["step"] == "login"]
    login = f"{'、'.join(missing)}尚未登录 GitHub，请按使用手册 {MANUAL} 登录。" if missing else ""
    if not v["settings_url"]:
        return login + "请在仓库平台授予终端账号写入权限，然后选择「重新检查」。"
    who = "、".join(f"{a['login']}（{'、'.join(a['machines'])}）" for a in v["accounts"]) or "终端登录的 GitHub 用户名"
    return (login + f"打开 {v['settings_url']}，选择 Add people，添加账号 {who} 并授予 Write 权限。"
            "对方接受邀请后请选择「重新检查」。")


# ---- routes

class PollIn(BaseModel):
    worker_id: str
    wait: float = Field(POLL_S, ge=0, le=POLL_S)


class AnswerIn(BaseModel):
    worker_id: str
    ticket: str = Field(max_length=64)
    status: str = Field(max_length=16)
    step: str | None = Field(None, max_length=16)
    login: str | None = Field(None, max_length=64)


class RecheckIn(BaseModel):
    repo: str = Field(max_length=2048)
    project: str | None = Field(None, max_length=200)


def mount(s):
    def allowed(user, project, repo):
        """The repository as this caller may ask about it: one of the project's own, or any for an admin."""
        key = repositories.identity(repo)
        if project:
            name = s.project_key(project)
            s.project_allowed(user, name)
            known = repositories.confirmed(s.db, s.project_get(name)["name"])
            if key not in known:
                raise HTTPException(404, {"error_code": "REPO_NOT_ASSOCIATED", "error_msg": "该仓库未关联当前项目"})
            return known[key]
        if not s._admin_role(user):
            raise HTTPException(403, {"error_code": "ADMIN_ONLY", "error_msg": "仅管理员可操作"})
        # The 工位图 names a refusal by its short record (owner/name, any host): find the address it stands for.
        rows = s.db.all("SELECT DISTINCT repo_key,repo FROM repo_checks ORDER BY repo_key=? DESC", key)
        return next((r["repo"] for r in rows if key in (r["repo_key"], s.normalize_repo(r["repo"]))), repo)

    @s.app.get("/v1/repo-access")
    async def read(repo: str, project: str | None = None, user: dict = Depends(s.api_auth)):
        return view(s, allowed(user, project, repo), private=not project)

    @s.app.post("/v1/repo-access/recheck")
    async def recheck(body: RecheckIn, user: dict = Depends(s.manager_auth)):
        """「重新检查」: 管理员, or the 负责人 of the project the repository belongs to."""
        raw = allowed(user, body.project, body.repo)
        ask(s, raw, again=True)
        return view(s, raw, private=not body.project)

    @s.app.post("/w/repo-checks", dependencies=[Depends(s.worker_auth)])
    async def poll(body: PollIn, request: Request):
        s.require_worker(body.worker_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + body.wait
        adopt(s, body.worker_id)
        while True:
            seen, scanned = wake.snapshot(), loop.time()
            if s.shutting_down() or await request.is_disconnected():
                return {"checks": []}
            checks, looks = take(s, body.worker_id), s.merge_look.take(body.worker_id)
            mail = s.letters.take(body.worker_id)
            if checks or looks or mail or loop.time() >= deadline:
                return {"checks": checks, **({"looks": looks} if looks else {}),
                        **({"letters": mail} if mail else {})}
            while (wake.snapshot() == seen and not s.shutting_down()
                   and loop.time() < min(deadline, scanned + RESCAN_S)):
                await wake.wait(seen, max(0.01, min(1, deadline - loop.time())))

    @s.app.post("/w/repo-checks/answer", dependencies=[Depends(s.worker_auth)])
    async def answered(body: AnswerIn):
        s.require_worker(body.worker_id)
        return {"ok": answer(s, body.worker_id, body.ticket, body.status, body.step, body.login)}
