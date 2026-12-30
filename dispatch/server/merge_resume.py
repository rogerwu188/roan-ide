"""A returned merge request continues by itself once its dispatcher delivers the fix, and nobody waits in silence.

Resuming repeats the original request under the requester's current rights. It never carries over a manager's
confirmation, another person's request, or permission that has since been taken away.
"""
import json
import re

from server import continuation, merge_execution as jobs, merge_queue as queue

MAX_RETURNS = 3        # consecutive returns of one line, then a person takes over
OVERDUE_S = 1800
REQUEST = "merge-resume"
NOTICE = "merge-notice"
ADMIN_NOTICE = "merge-notice-admin"   # the same notice, sent to an administrator because the project has no lead
SCHEMA = """
CREATE TABLE IF NOT EXISTS merge_notices(
 ticket_id TEXT PRIMARY KEY, line_id TEXT NOT NULL, kind TEXT NOT NULL, title_en TEXT NOT NULL, prompt_en TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS merge_notices_line ON merge_notices(line_id);
"""
ORIGINAL = "\n原请求：\n"

# A lead's note is free text. "请补测试" asks for new tests, it does not report a failed one.
_BAD = r"(?:不通过|未通过|没通过|不过|没过|未过|失败|报错)"
FAILED = re.compile(rf"(?<!没有)(?<!无)(?<!不存在)冲突|新增失败|测试[^。；;\n]{{0,20}}{_BAD}|{_BAD}[^。；;\n]{{0,12}}测试"
                    r"|(?<!no )(?<!without )\b(?:merge )?conflicts?\b|\btests?\b[^.;\n]{0,40}\bfail|\bfail\w*\b[^.;\n]{0,40}\btests?\b",
                    re.I)

s = None


def cause_of(note):
    return "tests" if FAILED.search(note or "") else "other"


def is_admin_member(email):
    return bool(email and s.db.one("SELECT 1 FROM members WHERE project=? AND email=? AND role='admin'",
                                   s.project(), email))


def same_person(a, b):
    """The same membership instance, whichever of their tools sent it. A re-added email is someone else."""
    if a.get("submitter_member_id") or b.get("submitter_member_id"):
        return a.get("submitter_member_id") == b.get("submitter_member_id")
    if a.get("submitter_email") or b.get("submitter_email"):
        return False
    if a.get("client_key_id") or b.get("client_key_id"):
        return a.get("client_key_id") == b.get("client_key_id")
    return bool(continuation.admin_run(s, a) and continuation.admin_run(s, b))


def allowed(ticket, delivery, release):
    """Would this requester's own message be accepted right now, for this delivery?"""
    project = s.task_project(delivery)
    if s.task_project(ticket) != project or not s.db.one(
            "SELECT 1 FROM projects WHERE name=? AND archived_at IS NULL", project):
        return False
    email = ticket.get("submitter_email")
    if not email and not ticket.get("client_key_id"):
        return True   # only the site key can link a message without a member or a key
    if not continuation.authorized(s, ticket):
        return False
    lead = is_admin_member(email) or bool(email) and email == queue.lead_email(project)
    if not lead and not same_person(ticket, delivery):
        return False
    return lead or not release or jobs.policy(project)["allow_member_release"]


def plan(old, t):
    """The request to repeat for new delivery t, or None. Call before the line moves on to t."""
    if (old["state"] != "returned" or old["project"] != s.task_project(t) or old["repo"] != t["repo"]
            or (old["return_cause"] or cause_of(old["note"])) not in ("tests", "conflict")):
        return None
    before = s.db.one("SELECT * FROM tasks WHERE id=?", old["task_id"])
    if not before or not same_person(before, t) or not s.task_append.still_authorized(s, t):
        return None
    best = None
    for link in s.db.all("""SELECT * FROM merge_inbox_links WHERE line_id=? AND resolved_task=? AND requested_commit=?
                            AND outcome_state='returned' ORDER BY rowid""",
                         old["line_id"], old["task_id"], old["commit_sha"]):
        ticket = s.db.one("SELECT * FROM tasks WHERE id=? AND kind='inbox' AND status!='cancelled'", link["ticket_id"])
        release = bool(link["release_requested"])
        if ticket and allowed(ticket, t, release) and (not best or release and not best["release"]):
            best = {"ticket": ticket, "release": release}
    return best and best | {"reason": old["note"] or "", "limit": old["returns"] >= MAX_RETURNS}


def request(line, t, commit, plan, ts):
    """A new message from the same requester, for the new commit only."""
    source = plan["ticket"]
    text = source["prompt"].split(ORIGINAL, 1)[-1] if source["created_by"] == REQUEST else source["prompt"]
    action = "合并并发布" if plan["release"] else "合并"
    title, title_en = heading(t, "修复已提交，正在重新合并", "Fixed and resubmitted, merging again")
    tid = s.receipts.system_ticket(s.db, ts, s.task_project(t), source["target"], title,
                                   f"修复已提交，已按原请求（{action}）重新申请处理任务 {t['id']}。"
                                   f"\n新提交：{commit}{ORIGINAL}{text[:4000]}", REQUEST)
    s.db.run("""UPDATE tasks SET submitter=?,submitter_email=?,submitter_member_id=?,client_key_id=?
                WHERE id=?""", *(source[k] for k in ("submitter", "submitter_email", "submitter_member_id",
                                                      "client_key_id")), tid)
    s.db.run("""INSERT INTO merge_inbox_links(ticket_id,line_id,release_requested,requested_commit,requested_at)
                VALUES(?,?,?,?,?)""", tid, line, plan["release"], commit, ts)
    s.db.run("INSERT INTO merge_notices VALUES(?,?,?,?,?)", tid, line, "request", title_en,
             f"Fixed and resubmitted. The original request ({'merge and release' if plan['release'] else 'merge'}) "
             f"was repeated for {t['id']}.\nNew commit: {commit}\nOriginal request:\n{text[:4000]}")
    s.db.event(t["id"], "merge_resumed", {"ticket_id": tid, "from_ticket": source["id"], "release": plan["release"]})


def resume(line, t, commit, plan, ts):
    """Repeat the request once and route it like any other. A refusal leaves an ordinary pending record."""
    if plan and plan["limit"]:
        queue.refresh_notice(line, ts, new_delivery=True)
        handoff(line, t, ts, f"已连续退回 {MAX_RETURNS} 次，不再自动重新合并",
                f"Returned {MAX_RETURNS} times in a row. Automatic merging has stopped")
        return
    if not plan:
        queue.refresh_notice(line, ts, new_delivery=True)
        return
    s.db.run("SAVEPOINT merge_resume")
    try:
        request(line, t, commit, plan, ts)
        queue.refresh_notice(line, ts, new_delivery=True, announce=False)
        tell_resumed(line, t, commit, plan, ts)
    except Exception as exc:
        s.db.run("ROLLBACK TO merge_resume")
        s.db.run("RELEASE merge_resume")
        print(f"merge_resume: {t['id']}: {type(exc).__name__}", flush=True)
        queue.refresh_notice(line, ts, new_delivery=True)
        handoff(line, t, ts, "修复已提交，自动合并失败",
                "Fixed and resubmitted, but the merge could not restart automatically")
    else:
        s.db.run("RELEASE merge_resume")


# ---- messages ----------------------------------------------------------------------------------------------

def heading(t, zh, en):
    name = t.get("title") or t.get("task_id") or t["id"]
    return f"{zh} · {name}", f"{en} · {name}"


def person(project, email):
    return email and s.personal_inbox.recipient(s.db, s.project(), project, email)


def notify(line, project, member, kind, title, prompt, ts, push=False, sender=NOTICE, system=True):
    """One workbench notice in both languages. It closes itself when the line has a result."""
    tid = s.receipts.system_ticket(s.db, ts, project, member["instance_id"], title[0], prompt[0], sender)
    s.db.run("INSERT INTO merge_notices VALUES(?,?,?,?,?)", tid, line, kind, title[1], prompt[1])
    s.personal_inbox.address(s.get_task(tid), system=system, push=push)
    return tid


def open_notice(line, kind, member):
    row = s.db.one("""SELECT t.id FROM merge_notices n JOIN tasks t ON t.id=n.ticket_id
                      JOIN inbox_delivery d ON d.ticket_id=t.id WHERE n.line_id=? AND n.kind=? AND d.member_id=?
                      AND t.status IN ('queued','running')""", line, kind, member["instance_id"])
    return row and row["id"]


def without_lead(project, what):
    """what, plus why an administrator hears of it."""
    name = s.project_label(project)
    return f"{what} · {name} · 该项目未设负责人" if what else f"{name} · 该项目未设负责人"


def alert(m, kind, message, ts, title, prompt, *, lead_notice=True, push=True, skip=(), system=True, **data):
    """Every reminder about request m for whoever answers for the project's merges goes out here: an event for their
    tools and a workbench notice. project_roles.merge_recipients says who that is.

    A lead gets what a lead always got (lead_notice=False: the event only). Administrators in a lead's place get
    each reminder once until it is handled, with the project's name and why it came to them. Nothing is taken back
    when a lead is named later: close_notices ends all of them together.
    skip: member ids that have it in their inbox already, in other words. Their tools still hear it.
    -> {member id: open notice or None} of everybody it is for."""
    project = m["project"]
    people, vacant = s.project_roles.merge_recipients(project)
    told, what, what_text = {}, message, prompt[0]
    if vacant:
        name, message = s.project_label(project), without_lead(project, what)
        prompt = (f"{name} · 该项目未设负责人。\n{what_text}", f"{name} · This project has no lead.\n{prompt[1]}")
    for member in people:
        mid = member["instance_id"]
        told[mid] = open_notice(m["line_id"], kind, member)
        if vacant and told[mid]:
            continue
        facts = {"project": project, "display_name": s.db.project_display(project), "task_id": m["task_id"],
                 "submitter": m["submitter"], "by_lead": not vacant and m["submitter_email"] == member["email"],
                 "commit_sha": m["commit_sha"], "message": message} | data
        for key in s.db.all("SELECT id FROM client_keys WHERE owner_email=? AND revoked_at IS NULL ORDER BY id",
                            member["email"]):
            s.receipts.insert(s.db, "key:" + key["id"], ts, m["task_id"], m["title"], "merge_pending", facts)
        if not told[mid] and mid not in skip and (vacant or lead_notice):
            told[mid] = notify(m["line_id"], project, member, kind, title, prompt, ts, push=push,
                               sender=ADMIN_NOTICE if vacant else NOTICE, system=system)
    return told


def lead_decides(m):
    """The lead may approve request m. Nobody is reminded to approve an order of their own."""
    lead = s.project_roles.current_leads(m["project"]).get(m["project"])
    review = lead and s.merge_approval.records("m.line_id=?", m["line_id"]).get(m["line_id"])
    return bool(review and s.merge_approval.eligible(lead, review))


def handled(ticket, ts):
    """An administrator answered such a reminder: the other administrators' copies of it are done too."""
    for row in s.db.all("""SELECT t.id,t.status FROM merge_notices mine JOIN merge_notices n
                           ON n.line_id=mine.line_id AND n.kind=mine.kind JOIN tasks t ON t.id=n.ticket_id
                           WHERE mine.ticket_id=? AND ?=? AND t.created_by=? AND t.status IN ('queued','running')""",
                        ticket["id"], ticket["created_by"], ADMIN_NOTICE, ADMIN_NOTICE):
        s.finish_inbox(row, "其他管理员已处理，提醒已关闭", ts, via="merge_notice")


def waiting_lines(member):
    """Requests this administrator was reminded of in a lead's place, still open."""
    return {r["line_id"] for r in s.db.all(
        """SELECT DISTINCT n.line_id FROM inbox_delivery d JOIN tasks t ON t.id=d.ticket_id
           JOIN merge_notices n ON n.ticket_id=t.id
           WHERE d.member_id=? AND t.created_by=? AND t.status IN ('queued','running')""",
        member["instance_id"], ADMIN_NOTICE)}


def tell_resumed(line, t, commit, plan, ts):
    m = s.db.one("SELECT * FROM merge_requests WHERE line_id=?", line)
    project, mode = m["project"], jobs.policy(m["project"])["mode"]
    vacant = s.project_roles.merge_recipients(project)[1]
    message = "修复已提交，正在重新合并"
    route = {"auto": ("算力池将自动合并。", "The compute pool will merge it."),
             "lead_ai": ("已转交负责人的 AI 处理。", "It was sent to the project lead’s AI."),
             "confirm": ("等待负责人在「发给我的」中确认。", "It is waiting for the project lead to confirm under Sent to me.")}[mode]
    if vacant and mode != "auto":
        route = ("已通知管理员处理。", "The administrators were told.")
    zh = (f"{m['task_id']} 已提交修复，正在按原请求重新{'合并并发布' if plan['release'] else '合并'}。{route[0]}"
          f"\n上次退回原因：{plan['reason'][:500]}\n新提交：{commit}")
    en = (f"{m['task_id']} was fixed and resubmitted. The original request to "
          f"{'merge and release' if plan['release'] else 'merge'} is running again. {route[1]}"
          f"\nReturned because: {plan['reason'][:500]}\nNew commit: {commit}")
    title = heading(t, message, "Fixed and resubmitted, merging again")
    s.receipts.write(s.db, t, ts, "merge_resumed", {"message": message, "branch": m["branch"], "commit_sha": commit})
    if mode == "auto":
        return  # progress belongs on the task, not in anybody's inbox
    approver = person(project, jobs.approver(project))
    # in confirm mode the request itself is already in the approver's inbox under the same title
    told = alert(m, "resumed", message, ts, title, (zh, en), push=vacant, resumed=True,
                 skip={approver["instance_id"]} if mode == "confirm" and approver else ())
    sender = person(project, m["submitter_email"])
    if sender and sender["instance_id"] not in told:
        notify(line, project, sender, "resumed", title, (zh, en), ts)


def handoff(line, t, ts, zh, en):
    m = s.db.one("SELECT * FROM merge_requests WHERE line_id=?", line)
    vacant = s.project_roles.merge_recipients(m["project"])[1]
    alert(m, "handoff", zh if vacant else zh + "，请负责人处理", ts, heading(t, zh, en),
          (f"{m['task_id']} 有新提交。{zh}。请合并、退回或联系提交人。\n新提交：{m['commit_sha']}",
           f"{m['task_id']} has a new commit. {en}. Review it, then merge, return it, "
           f"or talk to the sender.\nNew commit: {m['commit_sha']}"), handoff=True)
    s.receipts.write(s.db, t, ts, "merge_handoff", {"message": f"{zh}，已通知管理员处理" if vacant else f"{zh}，已通知负责人处理",
                                                    "branch": m["branch"], "commit_sha": m["commit_sha"]})


def close_notices(line, ts, kind=None):
    for row in s.db.all("""SELECT t.id,t.status FROM merge_notices n JOIN tasks t ON t.id=n.ticket_id
                           WHERE n.line_id=? AND n.kind!='request' AND n.kind=COALESCE(?,n.kind)
                           AND t.status IN ('queued','running')""", line, kind):
        s.finish_inbox(row, "合并请求已更新，提醒已关闭", ts, via="merge_notice")
        s.personal_inbox.silence(row["id"])


# ---- explicit requests without a result ----------------------------------------------------------------------

# Only an open message for the current commit counts. An ordinary pending record has none.
ASKED = """SELECT 1 FROM merge_inbox_links l JOIN tasks i ON i.id=l.ticket_id WHERE l.line_id=m.line_id
           AND l.outcome IS NULL AND l.requested_commit=m.commit_sha AND i.status IN ('queued','running')"""
# A person can also request an automatic merge explicitly. Such requests have a job but no auto_state.
# Only the job for this delivery counts. A failed attempt or a required decision always wins.
HANDOFF = """EXISTS(SELECT 1 FROM merge_notices h JOIN tasks ht ON ht.id=h.ticket_id
                    WHERE h.line_id=m.line_id AND h.kind='handoff' AND ht.status IN ('queued','running'))"""
AUTOMATING = f"""(m.state='pending' AND EXISTS(SELECT 1 FROM merge_policy mp WHERE mp.project=m.project AND mp.mode='auto')
                AND (m.approval_action IS NOT NULL OR (NOT m.review_required AND m.auto_state IS NOT 'review'))
                AND ((COALESCE(m.auto_state,'') IN ('sent','due') AND NOT {HANDOFF})
                     OR m.fix_task IS NOT NULL OR EXISTS(
                     SELECT 1 FROM merge_jobs aj WHERE aj.line_id=m.line_id AND aj.source=m.commit_sha))
                AND NOT EXISTS(SELECT 1 FROM merge_jobs aj WHERE aj.line_id=m.line_id AND aj.source=m.commit_sha
                               AND aj.failure IS NOT NULL))"""
OVERDUE = f"""(m.state='pending' AND m.fix_task IS NULL AND m.approval_action IS NULL AND NOT {AUTOMATING}
              AND NOT EXISTS(SELECT 1 FROM merge_jobs j WHERE j.line_id=m.line_id AND j.source=m.commit_sha
                             AND (j.claimed IS NOT NULL OR j.confirmed OR j.tries>0))
              AND NOT EXISTS(SELECT 1 FROM tasks n WHERE n.id=m.notice_id AND n.status='running')
              AND EXISTS({ASKED} AND COALESCE(l.requested_at,i.created_at)<=?))"""


def retire_automatic():
    """One upgrade pass, also before the first outbound digest. Preserve both notices and their history."""
    key = "automatic-merge-reminders-v1"
    if s.db.one("SELECT 1 FROM meta WHERE key=?", key):
        return
    with s.db.conn.transaction():
        if not s.db.run("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", key, s.now()).rowcount:
            return
        for m in s.db.all(f"""SELECT m.line_id FROM merge_requests m INDEXED BY merge_requests_pending WHERE {AUTOMATING}
                              AND EXISTS(SELECT 1 FROM merge_notices n JOIN tasks t ON t.id=n.ticket_id
                                         WHERE n.line_id=m.line_id AND n.kind='overdue'
                                         AND t.status IN ('queued','running'))"""):
            close_notices(m["line_id"], s.now(), "overdue")
            s.db.run("UPDATE merge_inbox_links SET reminded_at=NULL WHERE line_id=? AND outcome IS NULL", m["line_id"])


def cutoff():
    return s.now(-OVERDUE_S)


def remind_returns():  # i18n-skip
    """A new, unanswered ticket can arrive after the pool has already closed the original request."""
    rows = s.db.all("""SELECT DISTINCT m.rowid AS id FROM merge_inbox_links l INDEXED BY merge_links_open
                       JOIN merge_requests m ON m.line_id=l.line_id AND m.commit_sha=l.requested_commit
                       JOIN tasks i ON i.id=l.ticket_id WHERE l.outcome IS NULL AND m.state='returned'
                       AND m.resolved_by='算力池' AND m.approval_action IS NULL AND i.status='queued'
                       AND l.reminded_at IS NULL AND COALESCE(l.requested_at,i.created_at)<=?""", cutoff())
    if rows:
        with s.db.conn.transaction():
            remind(json.dumps([r["id"] for r in rows]), returned=True)


def remind(ids, returned=False):
    """Inside the reaper's transaction. One reminder per wait, however often the reaper runs."""
    due = OVERDUE
    if returned:
        due = (  # i18n-skip
            f"""m.state='returned' AND m.resolved_by='算力池' AND m.approval_action IS NULL AND
                EXISTS({ASKED} AND COALESCE(l.requested_at,i.created_at)<=?)""")
    for m in s.db.all(f"""SELECT m.* FROM merge_requests m WHERE m.rowid IN (SELECT value FROM json_each(?)) AND {due}
                          AND NOT EXISTS({ASKED} AND l.reminded_at IS NOT NULL)""", ids, cutoff()):
        ts = s.now()
        s.db.run("""UPDATE merge_inbox_links SET reminded_at=? WHERE line_id=? AND outcome IS NULL
                    AND requested_commit=?""", ts, m["line_id"], m["commit_sha"])
        if (not s.merge_approval.records("m.line_id=?", m["line_id"])
                or not s.project_roles.merge_recipients(m["project"])[1] and not lead_decides(m)):
            continue
        alert(m, "overdue", "合并请求已等待超过 30 分钟，请处理。", ts,
              heading(m, "合并请求已等待超过 30 分钟", "Merge request has had no result for 30 minutes"),
              (f"{m['submitter'] or '提交人'} 请求合并 {m['task_id']}，已等待超过 30 分钟。请在工作台的「待处理」中查看。",
               f"{m['submitter'] or 'The sender'} asked to merge {m['task_id']}. There has been no result for "
               "30 minutes. Open Needs attention in your workbench."), overdue=True)


def annotate(projects, email):
    """Overdue requests for the board's own lead, or for an administrator where a project has no lead."""
    if not email or not projects:
        return
    admin, leads = is_admin_member(email), s.project_roles.current_leads()
    mine = [p for p in projects if (leads[p["name"]]["email"] == email if p["name"] in leads else admin)]
    if not mine:
        return
    rows = {}
    for m in s.db.all(f"""SELECT m.project,m.task_id,m.title,m.submitter,(SELECT MIN(COALESCE(l.requested_at,i.created_at))
                          FROM merge_inbox_links l JOIN tasks i ON i.id=l.ticket_id WHERE l.line_id=m.line_id
                          AND l.outcome IS NULL AND l.requested_commit=m.commit_sha
                          AND i.status IN ('queued','running')) since
                          FROM merge_requests m WHERE m.project IN ({','.join('?' * len(mine))}) AND {OVERDUE}
                          ORDER BY since""", *(p["name"] for p in mine), cutoff()):
        name = m.pop("project")
        rows.setdefault(name, []).append(m | {"confirm": jobs.policy(name)["mode"] == "confirm"})
    for p in mine:
        if p["name"] in rows:
            p["merge_overdue"] = rows[p["name"]]


def mount(scheduler):
    global s
    s = scheduler
