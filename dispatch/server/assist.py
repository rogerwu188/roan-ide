"""Member conversations. The model is text-only. Only this module holds scheduler capabilities."""
import asyncio
import json
import logging
import re
import secrets
import time
from typing import Optional

from fastapi import Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StrictBool

from server import site_reset
from server import assist_model as model, assist_search, openai_entry as entry, progress_notes

SCHEMA = """
CREATE TABLE IF NOT EXISTS assist_conversations(
 id TEXT PRIMARY KEY, member TEXT NOT NULL, email TEXT NOT NULL, project TEXT NOT NULL,
 title TEXT NOT NULL, updated_at TEXT NOT NULL, last_task TEXT);
CREATE INDEX IF NOT EXISTS assist_owner ON assist_conversations(member,project,updated_at);
CREATE TABLE IF NOT EXISTS assist_events(
 id INTEGER PRIMARY KEY AUTOINCREMENT, cid TEXT NOT NULL, turn TEXT NOT NULL,
 kind TEXT NOT NULL, data TEXT NOT NULL, at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS assist_history ON assist_events(cid,id);
CREATE TABLE IF NOT EXISTS assist_watch(
 cid TEXT NOT NULL, tid TEXT NOT NULL, english INTEGER NOT NULL, PRIMARY KEY(cid,tid));
"""
KEY = "assist.enabled"
s = None
producers = {}
background = set()
log = logging.getLogger(__name__)


class Ask(BaseModel):
    project: str = Field(min_length=1, max_length=128)
    conversation_id: Optional[str] = None
    text: str = Field(min_length=1, max_length=32000)
    attachments: list[str] = Field(default_factory=list, max_length=20)


class Switch(BaseModel):
    enabled: StrictBool


def enabled(db):
    return bool(db.one("SELECT 1 FROM meta WHERE key=? AND value='1'", KEY))


def require(condition, status=404, code="NOT_FOUND"):
    if not condition:
        raise HTTPException(status, {"error_code": code})


def owner(user, project):
    require(enabled(s.db), 404, "ASSIST_DISABLED")
    s.project_allowed(user, project)
    s.project_open(project)
    member = s.member_instance(user["email"])
    require(member, 403, "SESSION_REQUIRED")
    return member


def conversation(cid, user, *, write=False):
    c = s.db.one("SELECT * FROM assist_conversations WHERE id=?", cid)
    require(c)
    member = owner(user, c["project"])
    require(c["member"] == member or (not write and user["role"] == "admin"))
    return c


def emit(cid, turn, kind, **data):
    s.db.run("INSERT INTO assist_events(cid,turn,kind,data,at) VALUES(?,?,?,?,?)",
             cid, turn, kind, json.dumps(data, ensure_ascii=False), s.now())
    if signal := producers.get(cid):
        signal.set()


def history(cid, after=0, turn=None):
    with site_reset.display(s.db):
        rows = s.db.all("SELECT * FROM assist_events WHERE cid=? AND id>?" +
                        (" AND turn=?" if turn else "") + " ORDER BY id", cid, after, *([turn] if turn else []))
    return [dict(id=r["id"], event=r["kind"], turn_id=r["turn"], at=r["at"], **json.loads(r["data"])) for r in rows]


def own_task(c, tid):
    # Project-wide read access through /v1/tasks alone is insufficient, even for a project lead.
    t = s.db.one("""SELECT * FROM tasks WHERE id=? AND project=? AND submitter_email=?
                    AND submitter_member_id=? AND kind IN ('run','media') AND internal_job IS NULL""",
                 tid, c["project"], c["email"], c["member"])
    require(t)
    return t


class Permit:
    """An in-process, one-call bearer. Never serialized into prompts, leases, URLs or history."""
    def __init__(self, c, action):
        self.token = secrets.token_urlsafe(32)
        self.until = time.monotonic() + 30
        self.scope = (c["member"], c["project"], c["id"], action)

    def use(self, token, c, action):
        require(self.token and secrets.compare_digest(self.token, token) and time.monotonic() < self.until
                and self.scope == (c["member"], c["project"], c["id"], action), 403, "INVALID_GRANT")
        self.token = None


def invoke(permit, token, c, user, action, *, tid=None, body=None, user_text=None):
    permit.use(token, c, action)
    require(user["via"] == "session" and c["email"] == user["email"]
            and owner(user, c["project"]) == c["member"])
    if action == "search":
        return assist_search.run(body)
    if action == "list":
        with site_reset.display(s.db):
            return s.db.all("""SELECT id,title,status FROM tasks WHERE project=? AND submitter_email=?
                               AND submitter_member_id=? AND kind IN ('run','media') AND internal_job IS NULL
                               ORDER BY created_at DESC,rowid DESC LIMIT 10""",
                            c["project"], c["email"], c["member"])
    if action in ("status", "result", "outputs"):
        return own_task(c, tid)
    require(action in ("submit", "continue"), 403, "UNKNOWN_TOOL")
    require(isinstance(body, dict) and set(body) == {"prompt", "title", "attachments", "idempotency_key"},
            403, "INVALID_TOOL_ARGUMENTS")
    order = s.TaskIn(project=c["project"], continue_from=tid if action == "continue" else None,
                     append_if_active=action == "continue", when_busy="wait", **body)
    if action == "continue":
        own_task(c, tid)
    else:
        # A quoted old request or a model's plan must never select a paid image/video route.
        require(user_text, 403, "INVALID_TOOL_ARGUMENTS")
        original = s.TaskIn(prompt=user_text, attachments=body["attachments"])
        requested = s.order_type(original, None, None)
        inferred = s.order_type(order, None, None)
        if requested != inferred and {requested, inferred}.intersection(("design", "video")):
            # Do not require a commit simply because the classifier defaulted to "coding".
            order = order.model_copy(update={"task_type": requested, "require_changes": False})
    return s.op_submit(order, user | {"assistant": True})


def tool(c, user, action, **kw):
    grant = Permit(c, action)
    return invoke(grant, grant.token, c, user, action, **kw)


def task_line(t, en):
    status = t["status"]
    state = status if en else {"queued": "排队中", "leased": "准备中", "running": "运行中",
                              "succeeded": "已完成", "failed": "失败", "cancelled": "已取消"}.get(status, status)
    return f'{t["title"]} · {t["id"]} · {state}'


def task_answer(t, en, action="result"):
    text = task_line(t, en)
    if t["status"] not in s.TERMINAL:
        notes = progress_notes.recent(s.db, t["id"])
        if notes:
            text += "\n" + notes[-1]["text"]
    if summary := model.result_excerpt(t):
        text += "\n" + summary
    outputs = s._output_views_batch([t], s.now())[t["id"]][0]
    files = [{"name": f["name"], "url": f["download_path"]} for f in outputs if f.get("download_path")]
    if action == "outputs":
        if files:
            text = (f"Downloads for task {t['id']}" if en else f"任务 {t['id']} 的文件已可下载。")
        else:
            text += "\n" + ("No downloads are ready." if en else "暂无可下载的文件。")
    return dict(text=text, attachments=files)


def reconcile(cid):
    if not s.db.one("SELECT 1 FROM assist_watch WHERE cid=?", cid):
        return
    with s.db.conn.transaction():
        c = s.db.one("SELECT * FROM assist_conversations WHERE id=?", cid)
        for w in s.db.all("""SELECT w.* FROM assist_watch w JOIN tasks t ON t.id=w.tid
                             WHERE w.cid=? AND t.status IN ('succeeded','failed','cancelled')""", cid):
            t = own_task(c, w["tid"])
            turn = secrets.token_hex(12)
            emit(cid, turn, "delta", **task_answer(t, w["english"]), task_id=t["id"])
            emit(cid, turn, "done")
            s.db.run("DELETE FROM assist_watch WHERE cid=? AND tid=?", cid, t["id"])
            s.db.run("UPDATE assist_conversations SET updated_at=? WHERE id=?", s.now(), cid)


async def answer(request, c, user, ask, turn, en):
    cid = c["id"]
    title, started, failed = None, None, False

    def send(kind, **data):
        emit(cid, turn, kind, **data)

    def say(zh, english):
        return english if en else zh

    def start(label):
        nonlocal title, started
        title, started = label, time.monotonic()
        send("step", title=title, status="running", elapsed_ms=0)

    def caller():
        # The model may have taken time. Recheck login, role, membership generation and project assignment.
        current = s.session_user(request)
        require(current and current["email"] == user["email"] and owner(current, c["project"]) == c["member"])
        return current

    text = ask.text.strip()
    ref = re.search(r"(?<![a-zA-Z0-9_])t_[a-zA-Z0-9_-]+", text)
    tid = ref[0] if ref else c["last_task"]
    action = model.intent(text)
    if ask.attachments and action == "auto":
        action = "submit"
    decision = model.Decision(action)
    try:
        if action == "hello":
            send("delta", text=say("可查询任务进度、下载文件或提交任务。",
                                   "Check task progress, download files or submit a task."))
            return
        if action == "search":
            start(say("联网搜索", "Search the web"))
            links = await tool(c, caller(), "search", body=text)
            require(links, 503, "SEARCH_UNAVAILABLE")
            send("delta", text=say("搜索结果", "Search results"), sources=links)
            return
        if ref:
            tool(c, caller(), "status", tid=tid)
        if action in ("auto", "answer"):
            task = tool(c, caller(), "status", tid=tid) if tid else None
            data = model.context(s, c, turn, ask, action, task)
            decision = await model.decide(s, c, data, send)
            action = decision.action
            if action == "answer":
                return
        if action in ("submit", "continue"):
            follow = action == "continue"
            if follow and not tid:
                recent = tool(c, caller(), "list")
                require(recent)
                tid = next((t["id"] for t in recent if t["status"] not in s.TERMINAL), recent[0]["id"])
            parent = tool(c, caller(), "status", tid=tid) if follow else None
            label = decision.title or re.split(r"[，。！？\n]", text, maxsplit=1)[0][:72].rstrip(".") or text[:72]
            if follow:
                lead = say(f"将沿用「{parent['title']}」的任务上下文。",
                           f"Continuing with the context of “{parent['title']}”.")
            else:
                lead = say(f"即将向算力池提交「{label}」，完成后在此显示结果。",
                           f"Submitting “{label}” to the pool. Results will appear here.")
            send("delta", text=lead)
            start(say("继续前序任务", "Continue the previous task") if follow else say("提交任务", "Submit task"))
            data = model.context(s, c, turn, ask, "brief", parent)
            if not decision.spec and not follow:
                try:
                    decision = await model.decide(s, c, data, send)
                except entry.Refuse:
                    # Explicit work can still be submitted if the lightweight lane has no provider.
                    decision = model.Decision(action)
            spec = model.brief(data, decision, en)
            if follow and len(spec) > s.task_append.MAX_PROMPT and len(text) <= s.task_append.MAX_PROMPT:
                spec = text  # preserve append eligibility and never truncate user requirements
            with s.db.conn.transaction():
                who = caller() | {"_safety": user["_safety"]}
                s.claim_draft(ask.attachments, who, workbench=True)
                body = dict(prompt=spec, title=decision.title or label, attachments=ask.attachments,
                            idempotency_key="assist-" + turn)
                t = tool(c, who, action, tid=tid, body=body, user_text=text)
                own_task(c, t["id"])
                s.entry_access.submitted(t)
                s.db.run("UPDATE assist_conversations SET last_task=? WHERE id=?", t["id"], cid)
                s.db.run("INSERT OR REPLACE INTO assist_watch VALUES(?,?,?)", cid, t["id"], int(en))
                send("task", task_id=t["id"], title=t["title"], appended=bool(t.get("appended")))
                sent = say("已追加到 ", "Appended to ") if t.get("appended") else say("已提交任务 ", "Task submitted ")
                send("delta", text=sent + t["id"])
            return
        start(say("查询任务", "Check my tasks"))
        if action == "list" or not tid:
            recent = tool(c, caller(), "list")
            if not recent:
                send("delta", text=say("当前项目暂无任务。", "You have no tasks in this project."))
                return
            if action == "list":
                send("delta", text="\n".join(task_line(t, en) for t in recent))
                return
            tid = recent[0]["id"]
        t = tool(c, caller(), action, tid=tid)
        send("delta", **task_answer(t, en, action))
        s.db.run("UPDATE assist_conversations SET last_task=? WHERE id=?", tid, cid)
    except Exception as exc:
        failed = True
        code = "ASSIST_FAILED"
        if isinstance(exc, entry.SafetyRefused):
            s.entry_access.error(exc.refusal.code)
            send("error", code=exc.refusal.code, message=exc.refusal.member_message())
            return
        if isinstance(exc, HTTPException) and isinstance(exc.detail, dict):
            code = exc.detail.get("error_code", code)
        elif isinstance(exc, entry.Refuse):
            code = exc.code
        else:
            log.exception("assist turn failed")
        if code in s.member_quota.DENIALS:
            send("error", code=code, message=str(exc) if isinstance(exc, entry.Refuse) else exc.detail["error_msg"])
            return
        message = {"NOT_FOUND": say("未找到匹配的任务。", "Task not found."),
                   "SEARCH_UNAVAILABLE": say("暂无可用的搜索结果。", "No search results are available right now."),
                   "no_available_route": say("暂无可用模型，请稍后重试。", "No model is available right now.")}
        send("error", code=code, message=message.get(code, say("助手请求失败，请稍后重试。",
                                                               "The assistant could not complete this request.")))
    finally:
        if title:
            send("step", title=title, status="failed" if failed else "done",
                 elapsed_ms=round((time.monotonic()-started)*1000))
        send("done")


def stream(cid, turn, after):
    async def events():
        cursor = after
        while True:
            signal = producers.get(cid)
            if signal:
                signal.clear()
            for event in history(cid, cursor, turn):
                cursor = event["id"]
                payload = json.dumps(dict(conversation_id=cid, **event), ensure_ascii=False)
                yield f"id: {cursor}\nevent: {event['event']}\ndata: {payload}\n\n"
                if event["event"] == "done":
                    return
            if not signal or s.shutting_down():
                return
            try:
                await asyncio.wait_for(signal.wait(), 12)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
    return StreamingResponse(events(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Conversation-Id": cid, "X-Turn-Id": turn,
        "X-Assist-Cursor": str(after)})


def sweep():
    """Finish watched tasks even when the tab is closed. Also called on reads for immediate delivery."""
    if not enabled(s.db):
        return
    rows = s.db.all("""SELECT DISTINCT w.cid FROM assist_watch w JOIN tasks t ON t.id=w.tid
                       JOIN assist_conversations c ON c.id=w.cid
                       WHERE t.status IN ('succeeded','failed','cancelled') AND t.project=c.project
                       AND t.submitter_member_id=c.member AND t.submitter_email=c.email LIMIT 32""")
    for row in rows:
        if row["cid"] not in producers:
            reconcile(row["cid"])


def mount(scheduler):
    global s
    s = scheduler

    async def logged_in(request: Request, user=Depends(s.web_member)):
        require(not request.headers.get("x-api-key"), 403, "SESSION_REQUIRED")
        return user

    @s.app.get("/v1/settings/assist", dependencies=[Depends(s.admin_auth)])
    async def settings():
        return {"enabled": enabled(s.db)}

    @s.app.put("/v1/settings/assist", dependencies=[Depends(s.admin_auth)])
    async def change(body: Switch):
        s.db.run("INSERT OR REPLACE INTO meta VALUES(?,?)", KEY, str(int(body.enabled)))
        return await settings()

    @s.app.post("/v1/assist")
    async def ask(body: Ask, request: Request, user=Depends(logged_in)):
        require(body.text.strip(), 400, "EMPTY_TEXT")
        project = s.project_key(body.project)
        member = owner(user, project)
        if denied := await s.safety_policy.task(s, user, body.text):
            return denied
        cid = body.conversation_id or secrets.token_hex(16)
        turn = secrets.token_hex(12)
        with s.db.conn.transaction():
            if s.db.quota_enabled:
                s.require_settlement_balance(s.db)
                s.member_quota.require(s.db, member)
            s.claim_draft(body.attachments, user, workbench=True)
            if not body.conversation_id:
                title = re.split(r"[，。！？\n]", body.text.strip(), maxsplit=1)[0][:64] or body.text[:64]
                s.db.run("INSERT INTO assist_conversations VALUES(?,?,?,?,?,?,NULL)",
                         cid, member, user["email"], project, title, s.now())
            c = conversation(cid, user, write=True)
            require(c["project"] == project)
            require(cid not in producers, 409, "TURN_BUSY")
            reconcile(cid)
            s.db.run("UPDATE assist_conversations SET updated_at=? WHERE id=?", s.now(), cid)
            emit(cid, turn, "user", text=body.text, attachments=body.attachments)
            after = s.db.one("SELECT max(id) AS n FROM assist_events WHERE cid=?", cid)["n"]
        en = not re.search(r"[\u3400-\u9fff]", body.text)
        producers[cid] = asyncio.Event()
        job = asyncio.create_task(answer(request, c, user, body, turn, en))
        background.add(job)

        def finished(task):
            background.discard(task)
            producers.pop(cid).set()

        job.add_done_callback(finished)
        return stream(cid, turn, after)

    @s.app.get("/v1/assist/conversations")
    async def conversations(project: Optional[str] = None, user=Depends(logged_in), email: Optional[str] = None):
        require(enabled(s.db), 404, "ASSIST_DISABLED")
        project = s.project_key(project)
        member = owner(user, project) if project else s.member_instance(user["email"])
        projects = [project] if project else s.allowed_projects(user)
        if email and email != user["email"]:
            require(user["role"] == "admin", 403, "ADMIN_ONLY")
            member = s.member_instance(email)
        where = " AND project IN (" + ",".join("?" * len(projects)) + ")" if projects is not None else ""
        with site_reset.display(s.db):
            return {"conversations": s.db.all(f"""SELECT id,project,title,updated_at FROM assist_conversations
                WHERE member=? {where} AND project IN (SELECT name FROM projects WHERE archived_at IS NULL)
                ORDER BY updated_at DESC,rowid DESC LIMIT 100""", member, *(projects or []))}

    @s.app.get("/v1/assist/{cid}")
    async def get(cid: str, request: Request, after: int = 0, turn_id: str = "", user=Depends(logged_in)):
        with site_reset.display(s.db):
            c = conversation(cid, user)
            if turn_id:
                require(s.db.one("SELECT 1 FROM assist_events WHERE cid=? AND turn=?", cid, turn_id))
                last = request.headers.get("last-event-id", "")
                return stream(cid, turn_id, max(after, int(last) if last.isdigit() else 0))
        if cid not in producers:
            reconcile(cid)
        return dict(id=cid, project=c["project"], title=c["title"], events=history(cid, after), busy=cid in producers)
