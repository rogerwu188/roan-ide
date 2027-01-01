"""项目页. One read-only answer about one project: who sent what lately, what is running and queued,
what waits to be merged, and what ended last.

Who sees what (project_roles.py decides, nothing new here):
  管理员 / 该项目负责人   everything
  项目成员              the summary and their own orders in full; another person's order only as title, 派单人,
                       status and times; 待合并 only as the merge state of their own orders
  anyone else          the existing 403 PROJECT_FORBIDDEN
Orders are run / media tasks; inbox tickets are messages between sessions and are not counted. Free text is
scrubbed (scrub()): no email, key or connect code leaves here, people are shown by name and member id.
"""
import json
import re
from typing import Optional

from fastapi import Depends, HTTPException

from server import site_reset
from server import fail_reasons, merge_queue, project_roles

WINDOWS = {"24h": 86400, "3d": 3 * 86400, "7d": 7 * 86400}
RECENT_PER_PERSON = 20
FINISHED_MAX = 50
ACTIVE_MAX = 200
MERGE_MAX = 50
REASON_MAX = 80
NO_CHANGES = fail_reasons.NO_CHANGES   # the executor usually stopped for a decision: neutral, never 失败
ACTIVE = ("queued", "leased", "running")
OUTCOME = {"queued": ("queued", "排队中"), "leased": ("running", "准备中"), "running": ("running", "运行中"),
           "succeeded": ("succeeded", "已完成"), "failed": ("failed", "失败"), "cancelled": ("cancelled", "已取消")}
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_SECRET = re.compile(r"\b(?:(?:ark|ecc|eci|enr|wkt|trial)_[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}"
                     r"|github_pat_[A-Za-z0-9_]{16,}|AKIA[0-9A-Z]{16}|AIza[A-Za-z0-9_-]{30,})|(?<=://)[^/\s@]+(?=@)")

s = None   # server.app, set by mount()


def scrub(value):
    """Titles, notes and receipts are written by people and executors: take out emails, keys and codes."""
    if isinstance(value, str):
        return _EMAIL.sub("（邮箱已隐藏）", _SECRET.sub("（密钥已隐藏）", value))
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    return value


# ---- rows --------------------------------------------------------------------------------------------------

# one person per group: the member instance that sent it (itself or through its key), else the sender's name
WHO = """COALESCE(submitter_member_id, (SELECT k.owner_member_id FROM client_keys k WHERE k.id=tasks.client_key_id),
         'name:' || COALESCE(submitter, created_by, ''))"""
KINDS = "kind IN ('run','media')"


def mine_sql(user: Optional[dict]) -> tuple:
    """The caller's own orders: the same rule as 我的单 (app.member_tasks_sql); a key nobody owns: its own."""
    email = project_roles.caller_email(user)
    if email:
        return s.member_tasks_sql(email)
    if (user or {}).get("client_id"):
        return "(client_key_id IS NOT NULL AND client_key_id=?)", [user["client_id"]]
    return "0", []


class Board:
    def __init__(self, user, name, full):
        self.user, self.name, self.full = user, name, full
        self.scope, self.args = s.p_sql([name]) + " AND " + KINDS, [name]
        visible, args = s.ide_remote.list_filter(s, user, summaries=True)
        self.scope += " AND " + visible
        self.args += args
        self.people = {r["instance_id"]: r["name"] or r["email"].split("@")[0] for r in s.db.all(
            "SELECT instance_id, name, email FROM members WHERE project=? AND instance_id IS NOT NULL", s.project())}
        mine, margs = mine_sql(user)
        content, params = s.ide_remote.content_filter(s, user)
        self.cols = (f"({content}) IS NOT TRUE ide_redacted, id, title, status, error_code, created_at, leased_at, started_at, finished_at, submitter, "
                     f"created_by, rowid rid, {WHO} who, ({mine}) mine")
        self.cargs = params + margs

    def person(self, who: str, name: Optional[str]) -> dict:
        known = self.people.get(who)
        return {"member_id": who if known else None, "name": known or name or "未知"}

    def row(self, t: dict, reasons: Optional[dict] = None) -> dict:
        """What everyone in the project may see of an order; `reasons` adds why it ended to the ones shown in full."""
        state, text = OUTCOME.get(t["status"], (t["status"], t["status"]))
        if t["status"] == "failed" and t["error_code"] == NO_CHANGES:
            state, text = "no_changes", "未交付改动"
        out = {"id": t["id"], "title": t["title"] or t["id"],
               "dispatcher": self.person(t["who"], t["submitter"] or t["created_by"]), "mine": bool(t["mine"]),
               "state": state, "state_text": text, "created_at": t["created_at"], "started_at": t["started_at"],
               "finished_at": t["finished_at"]}
        if t["ide_redacted"]:
            out.update(title=s.ide_remote.TITLE, redacted=True, mine=False)
        elif reasons and t["id"] in reasons:
            out["reason"] = reasons[t["id"]]
        return out

    def reasons(self, rows: list) -> dict:
        """One line per failed order the caller may see in full: the receipt's first line, else the code in words."""
        ids = list({t["id"] for t in rows if t["status"] == "failed" and not t["ide_redacted"]
                    and (self.full or t["mine"])})
        out = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for t in s.db.all(f"SELECT id, error_code, error_msg, result FROM tasks WHERE id IN ({','.join('?' * len(chunk))})",
                              *chunk):
                out[t["id"]] = reason(t)
        return out

    def active(self) -> list:
        """Running first (newest start first), then the queue in the order it was sent. Machine, output time and
        the queue's reason come from the existing task list."""
        facts = {t["id"]: t for t in s.db.all(
            f"SELECT {self.cols} FROM tasks WHERE {self.scope} AND status IN ('queued','leased','running')",
            *self.cargs, *self.args)}
        listed = [t for kind in s.OUTPUT_KINDS for t in s.op_list_tasks(
            status=",".join(ACTIVE), kind=kind, project=self.name, limit=500)["tasks"] if t["id"] in facts]
        out = []
        for t in listed:
            fact = facts[t["id"]] | {"status": t["status"]}
            row = self.row(fact) | {k: t.get(k) for k in ("last_output_at", "finishing", "agent_done_at")}
            if row["finishing"] and not (self.full or fact["mine"]):
                row["finishing"] = {**row["finishing"], "file": None}
            queued = t["status"] == "queued"
            if not queued:
                row["started_at"] = t.get("started_at") or t.get("leased_at")
                row["running_s"] = s.wait_s(row["started_at"])
            if self.full or fact["mine"]:
                row["machine"] = t.get("worker_label") or (t.get("pin_label") if queued else None)
                if queued:
                    row["queue_reason"] = t.get("queue_reason")
                    row["queue_reason_text"] = (t.get("wait_reason_text") or t.get("queue_reason_text")
                                                or "等待执行器接收任务")
                    if not t.get("wait_reason_text"):
                        for key in ("queue_reason_text_en", "queue_mem_resume_at"):
                            if key in t:
                                row[key] = t[key]
            out.append(row)
        running = sorted((r for r in out if r["state"] == "running"), key=lambda r: r["started_at"] or "", reverse=True)
        queue = sorted((r for r in out if r["state"] != "running"), key=lambda r: r["created_at"] or "")
        return (running + queue)[:ACTIVE_MAX]

    def members(self, window: str) -> list:
        """One line per person who sent something in the window or has an order running or queued now. sent and the
        ended counts are of the orders sent in the window; running and queued are what is there now."""
        since = s.now(-WINDOWS[window])
        groups = s.db.all(f"""SELECT who, MAX(name) name, SUM(new) sent, SUM(new AND status='succeeded') succeeded,
              SUM(new AND status='failed' AND error_code IS NOT ?) failed,
              SUM(new AND status='failed' AND error_code IS ?) no_changes,
              SUM(new AND status='cancelled') cancelled, SUM(status IN ('leased','running')) running,
              SUM(status='queued') queued
            FROM (SELECT {WHO} who, COALESCE(submitter, created_by) name, status, error_code, created_at>=? new
                  FROM tasks WHERE {self.scope} AND (created_at>=? OR status IN ('queued','leased','running')))
            GROUP BY who""", NO_CHANGES, NO_CHANGES, since, *self.args, since)
        if not groups:
            return []
        recent = {}
        rows = s.db.all(f"""SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY who ORDER BY created_at DESC, rid DESC) n
                              FROM (SELECT {self.cols} FROM tasks WHERE {self.scope}))
                            WHERE n<=? ORDER BY n""", *self.cargs, *self.args, RECENT_PER_PERSON)
        shown = {g["who"] for g in groups}
        rows = [t for t in rows if t["who"] in shown]
        reasons = self.reasons(rows)
        for t in rows:
            recent.setdefault(t["who"], []).append(self.row(t, reasons))
        out = []
        for g in groups:
            last = recent.get(g["who"]) or []
            out.append({"dispatcher": self.person(g["who"], g["name"]),
                        **{k: g[k] or 0 for k in ("sent", "succeeded", "failed", "no_changes", "cancelled",
                                                  "running", "queued")},
                        "latest": {k: last[0][k] for k in ("id", "title", "created_at", "redacted") if k in last[0]} if last else None,
                        "recent": last})
        out.sort(key=lambda m: (m["latest"] or {}).get("created_at") or "", reverse=True)
        return out

    def finished(self) -> list:
        rows = s.db.all(f"""SELECT {self.cols} FROM tasks WHERE {self.scope}
                            AND status IN ('succeeded','failed','cancelled')
                            ORDER BY finished_at DESC, rowid DESC LIMIT ?""", *self.cargs, *self.args, FINISHED_MAX)
        reasons = self.reasons(rows)
        return [self.row(t, reasons) for t in rows]

    def merge(self) -> dict:
        """The existing 待合并 rows: pending ones for the lead and admins (they resolve them); for a member, the
        merge state of their own orders, newest first."""
        if self.full:
            got = merge_queue.op_list(self.user, self.name, "pending", MERGE_MAX)
            items = got["items"]
        else:
            got = merge_queue.op_list(self.user, self.name, "all", 500, mine=True)
            items = got["items"][::-1][:MERGE_MAX]
        return {"can_resolve": self.full, "count": got["count"], "items": self.repos(items)}

    def returned(self) -> dict:
        """Sent back, latest first. Not among the pending ones and not in their number. A member finds the own ones
        in merge()."""
        if not self.full:
            return {"count": 0, "items": []}
        got = merge_queue.op_list(self.user, self.name, "returned", MERGE_MAX)
        return {"count": got["count"], "items": self.repos(got["items"])}

    @staticmethod
    def repos(items: list) -> list:
        return [i | {"repo": s.repo_display(i["repo"]) if i.get("repo") else None} for i in items]

    def counts(self) -> dict:
        r = s.db.one(f"""SELECT SUM(status IN ('leased','running')) running, SUM(status='queued') queued FROM tasks
                         WHERE {self.scope} AND status IN ('queued','leased','running')""", *self.args)
        pending = s.db.one("SELECT count(*) n FROM merge_requests WHERE project=? AND state='pending'", self.name)["n"]
        return {"running": r["running"] or 0, "queued": r["queued"] or 0, "merge_pending": pending}


def reason(t: dict) -> str:
    try:
        text = (json.loads(t["result"] or "{}") or {}).get("final_text")
    except (TypeError, ValueError, AttributeError):
        text = None
    for line in (text if isinstance(text, str) else "").splitlines():
        line = re.sub(r"^[#>*\-\s]+|[*`]+", "", scrub(line)).strip()   # the page shows plain text
        if line:
            return line[:REASON_MAX]
    code, msg = t["error_code"] or "", (t["error_msg"] or "").strip()
    known = fail_reasons.text(code, t.get("adapter")) or s.STOP_CODES.get(code)
    if not known and re.search(r"[一-鿿]", msg):   # the server's own message, already in words   # i18n-skip
        known = scrub(msg.splitlines()[0])
    return (known or ("执行失败（" + code + "）" if code else "执行失败，未记录原因"))[:REASON_MAX]


# ---- the operation (HTTP and MCP share it) -----------------------------------------------------------------

def op_board(user: Optional[dict], project: Optional[str], window: Optional[str] = "24h") -> dict:
    name = s.project_key(project) or ""
    p = s.project_get(name)
    s.project_allowed(user, name)   # not in the project: 403 PROJECT_FORBIDDEN
    window = window or "24h"
    if window not in WINDOWS:
        raise HTTPException(400, {"error_code": "BAD_WINDOW", "error_msg": "window: 24h | 3d | 7d"})
    full = not s.trial_caller(user) and (project_roles.is_admin(s, user) or project_roles.is_lead(user, name))
    team = project_roles.op_members(user, name)
    code = s.code_defaults_view(p)
    repo = s.repo_display(code["repo"]) if code["repo"] else None
    with site_reset.display(s.db):
        board = Board(user, name, full)
        body = scrub({
            **s.project_approvals.access(p, user), **s.project_repositories.view(s, name, user),
            "display_name": s.project_label(name), "lead": team["lead"], "lead_missing": team["lead_missing"],
            "member_count": len(team["members"]),
            "code_defaults": {"repo": repo, "base_ref": code["base_ref"], "push": code["push"],
                              "summary": " · ".join(["仓库 " + (repo or "未设"), "分支 " + (code["base_ref"] or "仓库默认分支"),
                                                     "自动推送" if code["push"] else "不自动推送"])},
            "counts": board.counts(), "active": board.active(), "members": board.members(window),
            "merge": board.merge(), "returned": board.returned(), "finished": board.finished()})
    return {"project": name, "view": "full" if full else "member", "window": window, "generated_at": s.now()} | body


def mount(scheduler) -> None:
    global s
    s = scheduler

    @s.app.get("/v1/projects/{name}/board")
    def http_board(name: str, window: str = "24h", user: dict = Depends(s.api_auth)):
        return op_board(user, name, window)
