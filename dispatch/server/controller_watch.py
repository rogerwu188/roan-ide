"""Idle project controllers. One durable warning, then one fenced dispatch per idle period."""
import asyncio
import json
import logging

from fastapi import HTTPException

from server import automations, controller, controller_brief as brief, i18n, project_roles, settlement_admission

LOG = logging.getLogger(__name__)
GRACE = 5
MAX_START_FAILURES = 1 + 3  # the original task, then at most three replacements
DUE = f"""SELECT project FROM project_controllers
         WHERE enabled=1 AND auto_owner IS NOT NULL AND holder IS NOT NULL AND pending_task IS NULL
         AND startup_failures < {MAX_START_FAILURES}
         AND ((warned_at IS NULL AND deadline<=?) OR deadline<=?) ORDER BY deadline"""
MODELS = {"claude_code": "Claude", "codex": "GPT", "gemini": "Gemini"}


def remind(s, row, now, exhausted=False):
    project = row["project"]
    target = json.loads(row["holder"])["member"]["member_id"]
    if not s.personal_inbox.recipient(s.db, s.project(), project, target):
        target = row["auto_owner"]
    if not row["warned_at"]:
        message = ("主控额度已用完，正在安排其他 AI 接手。" if exhausted
                   else "主控已超时。请在 5 分钟内报到，否则将由其他 AI 接手。")
        ticket = s.receipts.system_ticket(s.db, now, project, target, "主控需要报到", message, "site-reminder")
        s.personal_inbox.address(s.get_task(ticket), system=True, push=True)
    # A timeout always has a full grace period, including after a restart.
    # Confirmed exhaustion cannot be remedied by checking in again.
    s.db.run("UPDATE project_controllers SET warned_at=coalesce(warned_at,?),deadline=? WHERE project=?",
             now, now if exhausted else controller.deadline(s, now, GRACE), project)


def order(s, tid):
    """Keep the project's allowed sources and live limits. Only this task uses the handover order."""
    task = s.get_task(tid)
    items = json.loads(task["policy_items"])
    priority = list(MODELS)
    items.sort(key=lambda x: priority.index(x["adapter"]) if x["account_type"] == "subscription" else len(priority))
    plan = json.loads(task["policy_plan"]) if task["policy_plan"] else None
    if plan:
        first = ["sub:" + a for a in priority]
        plan["sources"].sort(key=lambda x: first.index(x["id"]) if x["id"] in first else len(first))
        if plan["mode"] == "ratio":
            for source in plan["sources"]:
                if not source["weight"]:
                    source["enabled"] = False
        plan.update(mode="order", prefer=None)
    s.db.run("""UPDATE tasks SET controller_job=1,policy_items=?,policy_plan=? WHERE id=?""",
             brief.encode(items), brief.encode(plan) if plan else None, tid)


def inspect(s, project, reviewed=None):
    with s.db.conn.transaction():
        if not automations.writable(s):
            return
        row = s.db.one("SELECT * FROM project_controllers WHERE project=?", project)
        now = s.now()
        if (not row or not row["enabled"] or not row["holder"] or not row["auto_owner"]
                or row["pending_task"] or row["startup_failures"] >= MAX_START_FAILURES):
            return
        email = project_roles.lead_email(s.db, project)
        if row["auto_owner"] != s.member_instance(email):
            return
        user = dict(via="session", email=email, role="member", name=s.member_display_name(email),
                    projects=[project], connector_projects=[project], _controller_job=True)
        controller.authorize(s, user, project)
        if not row["warned_at"]:
            if row["deadline"] <= controller.deadline(s, now, GRACE):
                remind(s, row, now)
            return
        if row["deadline"] > now:
            return
        lang = s.mail_language(email)
        title = i18n.tr(lang, "接手项目主控")
        prompt = i18n.tr(lang, "先读项目档案和在办单。继续巡检、派单、合并和发布。把进展写入档案。") + " " + i18n.tr(
            lang, "不能花钱、停机、删除、改密钥或改权限。请把这些事项记入等负责人处理。")
        review = (row["sequence"], row["warned_at"], row["auto_owner"], prompt)
        if reviewed is None:
            return review, user
        if review != reviewed:
            return
        token = s.CUR_USER.set(user)
        try:
            task = s.TaskIn(project=project, title=title, prompt=prompt, task_type="other",
                            allow_dispatch_tools=True, require_changes=False)
            tid = s.op_submit(task, user)["id"]
            order(s, tid)
            s.db.run("UPDATE project_controllers SET pending_task=? WHERE project=?", tid, project)
        finally:
            s.CUR_USER.reset(token)


async def sweep(s):
    if not automations.writable(s):
        return
    due = await asyncio.to_thread(s.db.conn.try_select, DUE, s.now(GRACE * 60), s.now())
    for row in due or ():
        try:
            checked = await asyncio.to_thread(inspect, s, row["project"])
            if checked:
                review, user = checked
                await settlement_admission.before_submission(s.db)
                if not await s.safety_policy.task(s, user, review[-1]):
                    await asyncio.to_thread(inspect, s, row["project"], review)
        except HTTPException as exc:
            LOG.info("Controller admission refused (%s)", exc.status_code)
        except Exception as exc:
            LOG.warning("Controller watch: %s", type(exc).__name__)


async def loop(s):
    while not s.shutting_down():
        try:
            await sweep(s)
        except Exception as exc:
            LOG.warning("Controller sweep: %s", type(exc).__name__)
        await asyncio.sleep(15)


def wanted(s, task):
    """Check the exact issued task. A delayed lease cannot claim a later expiry."""
    row = s.db.one("SELECT * FROM project_controllers WHERE project=?", s.task_project(task))
    return bool(row and row["enabled"] and row["auto_owner"] and row["holder"]
                and row["auto_owner"] == task["submitter_member_id"] == s.member_instance(
                    project_roles.lead_email(s.db, row["project"]))
                and (row["pending_task"] == task["id"] or (
                    not row["pending_task"] and row["pool_task"] == task["id"])))


def begin(s, user, task):
    """Called inside the grant transaction, after verification of the running lease and live lead."""
    project, now = s.task_project(task), s.now()
    member = controller.authorize(s, user, project)
    seat, bound = controller.current(s, project, now)
    if not wanted(s, task):
        raise brief.error(409, "CONTROLLER_STALE", current=seat)
    if bound == controller.connection(s, user):
        packet = controller.packet(s, user, project, member, seat["state"], now)
    else:
        # A worker retry of this same task has a fresh lease. Fence the former lease too.
        if not seat["pending_task"]:
            seat["state"] = "expired"
        body = dict(client_type="pool", model=MODELS[task["adapter"]], session_id=task["id"],
                    expected_sequence=seat["sequence"])
        packet = controller.take(s, user, seat, member, body, now)
        controller.audit(s, project, member["member_id"], user, packet["sequence"], "take_controller", "ok")
    packet.update(controller.actions.action(s, user, project, member["member_id"], dict(
        action="list_tasks", arguments={"status": "queued,leased,running", "limit": 50})))
    return brief.mirror_view(packet) if s.mirror_models.is_mirror(s.db) else packet


def held(s, task):
    """Only events from the current controller lease count. A child's receipt is not its parent's."""
    return s.db.one("""SELECT * FROM project_controllers WHERE project=? AND auto_owner IS NOT NULL
                     AND pool_task=? AND pool_lease=(SELECT max(id) FROM events WHERE task_id=? AND kind='leased')""",
                    s.task_project(task), task["id"], task["id"])


def receipt(s, task):
    if task.get("allow_dispatch_tools") and held(s, task):
        now = s.now()
        seat, _ = controller.current(s, s.task_project(task), now)
        if seat["auto_takeover"] and seat["state"] == "active":
            controller.activity(s, seat, now)


def failed(s, task):
    """Only final failures, inside the same transaction as the terminal task update.

    The worker may fail on either side of the grant. Ignore a superseded task and
    never charge a lease retry, a child, or a failure after the AI began work.
    """
    if not task.get("controller_job") or not wanted(s, task):
        return
    project = s.task_project(task)
    row = s.db.one("SELECT * FROM project_controllers WHERE project=?", project)
    if row["pending_task"] != task["id"] and not held(s, task):
        return
    responded = task.get("first_reply_at") or (row["pool_task"] == task["id"] and s.db.one(
        """SELECT 1 FROM controller_audit WHERE project=? AND sequence=? AND connection=?
           AND result='ok' AND operation!='take_controller' LIMIT 1""",
        project, row["sequence"], row["connection"]))
    count = 0 if responded else row["startup_failures"] + 1
    now = s.now()
    # Forget the failed binding, retaining return_to for the original controller.
    # Before a grant, clearing pending_task allows the expired seat to be retried.
    s.db.run("""UPDATE project_controllers SET startup_failures=?,pending_task=NULL,pool_task=NULL,
             pool_lease=NULL,deadline=CASE WHEN ? THEN min(deadline,?) ELSE deadline END WHERE project=?""",
             count, count >= MAX_START_FAILURES, now, project)
    if count == MAX_START_FAILURES:
        ticket = s.receipts.system_ticket(s.db, now, project, row["auto_owner"], "主控自动接手已暂停",
            "接手任务连续启动失败，已自动补派 3 次。请检查工位并手动接手项目，接手成功后将恢复自动接手。", "site-reminder")
        s.personal_inbox.address(s.get_task(ticket), system=True, push=True)


def exhausted(s, task, *, requeued=False):
    """Called with a validated worker report in its transaction. Never act on another task's quota."""
    if not task.get("allow_dispatch_tools") or (task.get("lease_expires_at") or "") <= s.now():
        return
    row = held(s, task)
    if not row or row["pending_task"] or row["auto_owner"] != s.member_instance(
            project_roles.lead_email(s.db, row["project"])):
        return
    remind(s, row, s.now(), exhausted=True)
    if requeued and task.get("controller_job"):
        # The scheduler is already moving this handover to another account.
        s.db.run("UPDATE project_controllers SET pending_task=? WHERE project=?", task["id"], row["project"])
