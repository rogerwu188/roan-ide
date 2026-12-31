"""The browser's decision on a merge_queue delivery. No second queue.

The same delivery, links and job drive every view. Decisions, connector claims and
worker grants share the scheduler's immediate transaction. Only the optional
read-only Git preview runs outside that transaction.
"""
import json
import re
from typing import Literal

from fastapi import Depends, HTTPException
from pydantic import BaseModel

from server import merge_execution as jobs, merge_fix, merge_queue as queue, merge_resume as again
from server import project_repositories, project_roles, site_reset

s = None


class Decision(BaseModel):
    action: Literal["merge", "publish", "return", "retry", "renew", "close"]
    expected_commit: str
    note: str = ""
    attempt_id: str = ""


def member(user):
    if not user or user.get("via") != "session" or not user.get("email"):
        return None
    actor = s.db.one("SELECT email,role,instance_id,name FROM members WHERE project=? AND email=?",
                     s.project(), user["email"])
    if actor and actor["role"] != "admin":
        actor["projects"] = set(s.member_projects(actor["email"]))
    return actor


def eligible(person, row):
    if not person:
        return False
    if person["role"] == "admin":
        return True
    email = person["email"]
    return (row["lead"] == email and row["author"] != email and email not in row["senders"]
            and (row["project"] in person["projects"] if "projects" in person
                 else project_roles.project_member(email, row["project"])))


def records(where, *args):
    """Read the latest delivery, including earlier automatic returns still needing a decision."""
    rows = s.db.all(f"""SELECT m.*,p.email lead,n.status notice_status,n.target handler,
                       {again.AUTOMATING} automating,{again.HANDOFF} handoff,
                       COALESCE(m.submitter_email,d.submitter_email,k.owner_email) author,
                       EXISTS(SELECT 1 FROM merge_releases r WHERE r.line_id=m.line_id
                         AND r.merged_commit=m.merged_commit AND r.state='checking') checking,
                       j.job_id,j.claimed,j.confirmed,j.release,j.failure,j.stage,j.tries,j.release_started,j.release_task,
                       t.error_msg job_error,t.status job_status
                       FROM merge_requests m JOIN projects a ON a.name=m.project AND a.archived_at IS NULL
                       JOIN tasks d ON d.id=m.task_id AND COALESCE(d.project,'default')=m.project
                       LEFT JOIN client_keys k ON k.id=d.client_key_id
                       LEFT JOIN project_leads p ON p.project=m.project
                       LEFT JOIN tasks n ON n.id=m.notice_id
                       LEFT JOIN merge_jobs j ON j.line_id=m.line_id AND j.source=m.commit_sha
                       LEFT JOIN tasks t ON t.id=j.job_id WHERE {where}""", *args)
    by_line = {m["line_id"]: m for m in rows}
    if not rows:
        return by_line
    for m in rows:
        # Where the push is the release, agreeing to merge is agreeing to release.
        m.update(senders=set(), tickets=[], asked_at=None, requested=bool(s.merge_auto.url_for(m)), since=None)
    for link in s.db.all("""SELECT l.*,i.submitter,i.created_at,COALESCE(i.submitter_email,k.owner_email) sender
                 FROM merge_inbox_links l JOIN tasks i ON i.id=l.ticket_id
                 LEFT JOIN client_keys k ON k.id=i.client_key_id
                 WHERE l.line_id IN (SELECT value FROM json_each(?)) AND i.status!='cancelled'
                 AND l.outcome_state IS NOT 'replied' ORDER BY l.outcome IS NOT NULL,i.created_at""", json.dumps(list(by_line))):
        m = by_line[link["line_id"]]
        if (link["requested_commit"] != m["commit_sha"] or
                link["resolved_task"] and link["resolved_task"] != m["task_id"]):
            continue
        if link["outcome"] is not None and (m["state"] == "pending" or m.get("renewed")):
            continue
        if link["outcome"] is None and pool_return(m):
            m["renewed"] = True
        m["tickets"].append(link["ticket_id"])
        m["senders"].add(link["sender"])
        if link["submitter"]:
            m["submitter"] = link["submitter"]
        m["requested"] |= bool(link["release_requested"])
        m["since"] = m["since"] or link["requested_at"] or link["created_at"]
        m["asked_at"] = max(m["asked_at"] or "", link["requested_at"] or link["created_at"])
    return by_line


def pool_return(m):
    return m["state"] == "returned" and m["resolved_by"] == "算力池" and not m["approval_action"]


def automatic_return(m):
    """The pool gave it back and a decision can still help. Where the code has to change it is the submitter's turn,
    until somebody asks for that very commit again."""
    return pool_return(m) and (m["return_cause"] not in jobs.RETURNS or bool(m.get("renewed")))


def again_possible(m):
    """Returned by the pool for a reason that new code does not cure. The lead can send the same commit off again."""
    return phase(m) == "returned" and automatic_return(m)


def waits(m):
    """This one is in the approver's list 「待处理」: the only definition, for every page and every count."""
    stage = phase(m)
    return stage in ("failed", "release_failed") or stage == "pending" and bool(
        m["tickets"] or m["review_required"] or m["handoff"] or m["asked_before"])


def phase(m):
    if m["published"]:
        return "published"
    if m["state"] == "merged":
        if m["awaiting_release"]:
            if m["failure"]:
                return "release_failed"
            return "releasing" if m["release_task"] or m["checking"] else "waiting"
        return "merged"
    if pool_return(m) and m.get("renewed"):     # somebody asked for that very commit again
        return "pending"
    if m["expired_at"]:
        return "expired"
    if m["state"] != "pending":
        return m["state"]
    if m["fix_task"]:
        return "repair"
    if m["failure"]:
        return "failed"
    if m["release_started"]:
        return "releasing"
    if m["tries"] and not m["claimed"]:
        return "retrying"
    if m["automating"] and (not m["claimed"] or m["job_status"] == "queued"):
        return "queued"
    if m["claimed"] or m["forwarded_at"] and m["notice_status"] == "running":
        return "conflict" if m["stage"] == "conflict" else "merging"
    return "approved" if m["confirmed"] else "pending"


def summary(m, person):
    stage = phase(m)
    allowed = eligible(person, m)
    retry = stage in ("failed", "release_failed")
    return dict(task_id=m["task_id"], commit_sha=m["commit_sha"], phase=stage, can_view=allowed,
                automating=bool(m["automating"]),
                can_approve=allowed and stage == "pending", can_retry=allowed and retry,
                # A returned one is no request waiting for approval. It can be tried again, or its result filled in.
                can_renew=allowed and (stage == "expired" or again_possible(m)),
                can_backfill=allowed and stage == "returned",
                # what stands beside the button: this commit has failed before, how often and why
                fail_kind=(m["fail_kind"] or "other").split(":")[0] if m["fail_count"] else None,
                fail_count=m["fail_count"], tries=m["tries"] or 0,
                attempt_id=m["release_task"] or m["job_id"], approved_by=m["approved_by"],
                approved_at=m["approved_at"], release_requested=m["requested"],
                publish=bool(m["release"]) if m["job_id"] else m["requested"],
                reason=m["failure"] or (
                    s.project_board.scrub(m["job_error"] or m["note"]) if automatic_return(m) else
                    m["note"] if stage in ("expired", "returned") else m["previous_reason"] if stage == "pending" and m["fail_count"] else None))


def queue_positions(rows):
    """Count work ahead for the same project and repository, including the release holding the queue.
    Order waiting jobs like lease_queue(). Never expose the other tasks' identities."""
    queued = [m for m in rows if phase(m) == "queued"]
    if not queued:
        return {}
    counts, positions = {}, {}
    for key, line in s.merge_auto.line_up(m["project"] for m in queued).items():
        positions |= {r["line_id"]: i for i, r in enumerate(line)}
        counts[key] = len(line)
    return {m["line_id"]: positions.get(m["line_id"], counts.get((m["project"], m["repo"]), 0)) for m in queued}


def annotate(tasks, user):
    """Attach only the action and progress to task rows. No reports in the feed."""
    if not tasks or not (person := member(user)):
        return
    ids = json.dumps([t["id"] for t in tasks])
    by_line = records("""m.line_id IN (
                         SELECT line_id FROM merge_request_tasks WHERE task_id IN (SELECT value FROM json_each(?))
                         UNION SELECT line_id FROM merge_inbox_links WHERE ticket_id IN (SELECT value FROM json_each(?)))""",
                      ids, ids)
    views = {}
    positions = queue_positions(by_line.values())
    for m in by_line.values():
        item = summary(m, person)
        if m["line_id"] in positions:
            item["ahead"] = positions[m["line_id"]]
        if not (item["automating"] or item["can_approve"] or item["can_retry"] or item["can_renew"]
                or m["approval_action"] or m["tickets"]):
            continue
        for tid in [*m["tickets"], m["task_id"]]:
            views.setdefault(tid, []).append(item)
    for t in tasks:
        if items := views.get(t["id"]):
            t["merge_reviews"] = sorted(items, key=lambda i: not (i["can_approve"] or i["can_retry"]))


PROGRESS = ("approved", "queued", "retrying", "merging", "conflict", "repair", "releasing")


def pending(user, activity=None, expired=None, returned=None):
    """What waits for this person's decision. activity: gets what they agreed to and what runs by itself. expired: gets
    what nobody handled in time. returned: gets what was sent back. Neither of the two waits for a decision."""
    person = member(user)
    if not person:
        return []
    rows = records("""m.line_id IN (SELECT line_id FROM merge_requests WHERE state='pending'
                       UNION SELECT line_id FROM merge_requests WHERE state='returned' AND resolved_by='算力池'
                       UNION SELECT line_id FROM merge_requests WHERE awaiting_release=1
                       UNION SELECT line_id FROM (SELECT line_id FROM merge_requests WHERE expired_at IS NOT NULL
                                                  ORDER BY expired_at DESC LIMIT ?)
                       UNION SELECT line_id FROM (SELECT x.line_id FROM merge_requests x
                                                  JOIN projects a ON a.name=x.project AND a.archived_at IS NULL
                                                  LEFT JOIN project_leads l ON l.project=x.project
                                                  WHERE x.state='returned' AND (? OR l.email=?)
                                                  ORDER BY x.resolved_at DESC LIMIT ?))
                       AND (? OR p.email=?)""", s.merge_expire.SHOWN if expired is not None else 0,
                   person["role"] == "admin", person["email"], s.merge_expire.SHOWN if returned is not None else 0,
                   person["role"] == "admin", person["email"])
    result = []
    reminded = again.waiting_lines(person) if person["role"] == "admin" else ()
    leads = s.project_roles.current_leads()
    positions = queue_positions(rows.values()) if activity is not None else {}
    for m in rows.values():
        item = summary(m, person)
        if m["project"] not in leads:
            item["reason"] = again.without_lead(m["project"], item["reason"] or m["submitter"])
        if activity is not None and item["can_view"] and (item["automating"] or item["phase"] in PROGRESS and m["job_id"]):
            activity.append(dict(id=m["task_id"], project=m["project"], title=m["title"], status="succeeded",
                                 commit_sha=m["commit_sha"], since=m["approved_at"] or m["finished_at"],
                                 finished_at=m["finished_at"], created_at=m["finished_at"],
                                 merge_reviews=[dict(phase=item["phase"], automating=item["automating"],
                                                     tries=item["tries"], ahead=positions.get(m["line_id"]))]))
        full = item | dict(project=m["project"], title=m["title"], submitter=m["submitter"],
                           since=m["since"] or m["finished_at"], ticket_ids=m["tickets"], expired_at=m["expired_at"],
                           returned_at=m["resolved_at"] if item["phase"] == "returned" else None)
        if item["can_retry"] or item["can_approve"] and (waits(m) or m["line_id"] in reminded):
            result.append(full)
        elif item["can_backfill"]:
            if returned is not None:
                returned.append(full)
        elif item["can_renew"] and expired is not None:
            expired.append(full)
    return sorted(result, key=lambda r: r["since"] or "")


def get(user, tid):
    person = member(user)
    if not person:
        raise HTTPException(403, {"error_code": "SESSION_REQUIRED"})
    row = s.db.one("SELECT line_id FROM merge_request_tasks WHERE task_id=?", tid)
    m = row and records("m.line_id=?", row["line_id"]).get(row["line_id"])
    if not m or not site_reset.visible_time(s.db, s.get_task(m["task_id"])["created_at"]):
        raise HTTPException(404, {"error_code": "MERGE_REQUEST_NOT_FOUND"})
    if not eligible(person, m):
        raise HTTPException(403, {"error_code": "MERGE_APPROVER_REQUIRED", "error_msg": "无权审批此请求"})
    return m, person


def handled(m):
    who = (m.get("approved_by") or m.get("resolved_by") or
           (m.get("handler") if m.get("notice_status") == "running" else None) or "算力池")
    raise HTTPException(409, {"error_code": "MERGE_HANDLED", "handled_by": who, "error_msg": f"已由{who}处理"})


def restore(m):
    """Reopen a pool refusal or an expired request in place, without issuing a fresh AI command or reviving other deliveries."""
    s.db.run("""UPDATE merge_requests SET state='pending',resolved_by=NULL,resolved_at=NULL,previous_reason=note,
                note=NULL,note_en=NULL,return_cause=NULL,expired_at=NULL WHERE line_id=?""", m["line_id"])
    m.update(state="pending", note=None, expired_at=None)
    if m.get("renewed"):
        return
    for row in s.db.all("""UPDATE merge_inbox_links SET outcome=NULL,outcome_state=NULL,resolved_task=NULL,
                          outcome_note=NULL,outcome_note_en=NULL WHERE line_id=? AND requested_commit=?
                          AND resolved_task=? AND outcome_state IN ('returned','expired') RETURNING ticket_id""",
                        m["line_id"], m["commit_sha"], m["task_id"]):
        s.db.run("""UPDATE tasks SET status='queued',result=NULL,started_at=NULL,finished_at=NULL
                    WHERE id=? AND kind='inbox' AND status='succeeded'""", row["ticket_id"])


def already(user, tid, body):
    """Before anything is started: is this very delivery in main by now? Outside any transaction, it may ask git."""
    if body.action in ("return", "close"):
        return None
    m, _ = get(user, tid)
    if (tid != m["task_id"] or body.expected_commit != m["commit_sha"]
            or phase(m) not in ("pending", "failed", "expired") and not again_possible(m)):
        return None
    fresh = m["main_checked_at"] and m["main_checked_at"] > s.now(-s.merge_look.FRESH_S)
    if fresh or not s.merge_look.now(m, s.merge_look.AGREE_S)["merged"]:
        return None
    m, _ = get(user, tid)
    return {"ok": True, "merged": True, "merged_commit": m["merged_commit"], "merged_at": m["merged_at"] or m["resolved_at"]}


def decide(user, tid, body, ticket=None):
    with s.db.conn.transaction():
        m, person = get(user, tid)
        if tid != m["task_id"] or body.expected_commit != m["commit_sha"]:
            raise HTTPException(409, {"error_code": "STALE_MERGE", "error_msg": "有新提交，请重新确认"})
        if ticket and ticket not in m["tickets"]:
            raise HTTPException(409, {"error_code": "STALE_MERGE"})
        retry = body.action == "retry"
        if retry:
            if phase(m) not in ("failed", "release_failed") or body.attempt_id != (m["release_task"] or m["job_id"]):
                handled(m)
        elif not (phase(m) == ("expired" if body.action in ("renew", "close") else "pending")
                  or body.action in ("renew", "merge", "publish") and again_possible(m)):
            handled(m)
        if body.action == "publish" and not m["requested"]:
            raise HTTPException(409, {"error_code": "RELEASE_NOT_REQUESTED", "error_msg": "此请求未要求发布"})
        ts, name = s.now(), person["name"] or person["email"].split("@")[0]
        note = body.note.strip()[:queue.NOTE_MAX]
        if body.action == "return" and not note:
            raise HTTPException(400, {"error_code": "NOTE_REQUIRED", "error_msg": "请填写退回原因"})
        if body.action == "close":
            s.merge_expire.close(m, name, ts)
            again.close_notices(m["line_id"], ts)
            s.db.event(tid, "merge_decision", dict(member_id=person["instance_id"], by=name, at=ts, action="close",
                                                   source=m["commit_sha"], note=None))
            return {"ok": True}
        prior = automatic_return(m)
        if body.action == "renew":     # agreeing anew, to what was asked for then
            prior = bool(m["job_id"])
            body = body.model_copy(update={"action": "publish" if m["requested"] else "merge"})
            restore(m)
        elif prior:
            restore(m)
        if not retry:
            s.db.run("""UPDATE merge_requests SET approved_by=?,approved_at=?,approval_action=?,
                        notice_client_id=NULL,forwarded_at=NULL,updated_at=? WHERE line_id=?""",
                     name, ts, body.action, ts, m["line_id"])
        s.db.event(tid, "merge_retry" if retry else "merge_decision",
                   dict(member_id=person["instance_id"], by=name, at=ts, action=body.action,
                        source=m["commit_sha"], note=note if body.action == "return" else None))
        if m["notice_id"]:
            queue.withdraw_notice(m["notice_id"], ts)
        again.close_notices(m["line_id"], ts)
        if body.action == "return":
            if not prior:
                jobs.cancel_waiting(m, ts)
            queue.settle(m, "returned", note, None, False, name, ts)
            for email in m["senders"] | {m["submitter_email"]}:
                if dest := again.person(m["project"], email):
                    again.notify(m["line_id"], m["project"], dest, "returned",
                                 again.heading(m, "已退回", "Returned"), (note, note), ts, push=True)
            return {"ok": True}
        source = s.get_task(tid)
        if (source["repo"] != m["repo"] or not s.task_append.still_authorized(s, source)
                or not queue.source_matches(m, body.expected_commit)):
            raise HTTPException(409, {"error_code": "COMMIT_CHANGED", "error_msg": "交付或权限已变更"})
        project_repositories.require(s.db, m["project"], m["repo"])
        if m["state"] == "merged":
            jid = jobs.retry_release(m)
        else:
            release = bool(m["release"]) if retry else body.action == "publish"
            release = release or bool(s.merge_auto.url_for(m))
            jid = jobs.dispatch(m, release, confirmed=True, restart=retry or prior)
        return {"ok": True, "job_id": jid}


def recover(ticket, release=None, *, historical=False):
    """Old queued messages can postdate an automatic return. Bind only an exact, authorized reference.
    Never start execution, reassign the connector or revive a human return during backfill."""
    if (ticket["status"] != "queued" or ticket.get("dispatch_parent")
            or not (ticket.get("submitter_email") or ticket.get("client_key_id"))):
        return
    text = (ticket["title"] or "") + "\n" + (ticket["prompt"] or "")
    if not re.search(r"请合并|请求合并|\bmerge\b", text, re.I):  # i18n-skip
        return
    if release is None:
        release = bool(queue.RELEASE.search(text) and not queue.NO_RELEASE.search(text))
    for ref in list(dict.fromkeys(queue.REFERENCE.findall(text)))[:64]:
        m = s.db.one("""SELECT * FROM merge_requests WHERE project=? AND (task_id=? OR branch=?)
                        AND state IN ('pending','returned')""", s.task_project(ticket), ref, ref)
        if (not m or m["state"] == "returned" and not automatic_return(m)
                or m["finished_at"] and m["finished_at"] > ticket["created_at"]):
            continue
        source = s.db.one("SELECT * FROM tasks WHERE id=?", m["task_id"])
        if not source or not site_reset.visible_time(s.db, source["created_at"]) or not again.allowed(ticket, source, release):
            continue
        s.db.run("""INSERT INTO merge_inbox_links(ticket_id,line_id,release_requested,requested_commit,requested_at)
                    VALUES(?,?,?,?,?) ON CONFLICT(ticket_id,line_id) DO UPDATE SET requested_commit=excluded.requested_commit
                    WHERE requested_commit IS NULL AND outcome IS NULL""",
                 ticket["id"], m["line_id"], release, m["commit_sha"], ticket["created_at"])
        # An upgrade must not start a ten-minute fallback for a message nobody previously authorized.
        if historical and m["state"] == "pending" and not m["forwarded_at"] and not jobs.job(m):
            s.db.run("UPDATE merge_requests SET review_required=1 WHERE line_id=?", m["line_id"])


def backfill():
    key = "merge-web-approval-v1"
    last = int((s.db.one("SELECT value FROM meta WHERE key=?", key) or {}).get("value", 0))
    while last >= 0 and not s.shutting_down():
        page = s.db.all("""SELECT rowid AS cursor,id FROM tasks WHERE rowid>? AND kind='inbox' AND status='queued'
                           AND (client_key_id IS NOT NULL OR submitter_email IS NOT NULL)
                           AND NOT EXISTS(SELECT 1 FROM merge_inbox_links WHERE ticket_id=tasks.id
                                          AND requested_commit IS NOT NULL) ORDER BY rowid LIMIT 64""", last)
        with s.db.conn.transaction():
            for row in page:
                if t := s.db.one("SELECT * FROM tasks WHERE id=?", row["id"]):
                    recover(t, historical=True)
            last = page[-1]["cursor"] if page else -1
            s.db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", key, str(last))


def mount(scheduler):
    global s
    s = scheduler

    @s.app.get("/v1/me/merge-approvals")
    def approvals(include_activity: bool = False, user=Depends(s.web_member)):
        with site_reset.display(s.db):
            if not include_activity:
                return {"items": pending(user)}
            activity, expired, returned = [], [], []
            items = pending(user, activity, expired, returned)
            return {"items": items, "activity": sorted(activity, key=lambda r: r["since"] or "", reverse=True)[:50],
                    "expired": sorted(expired, key=lambda r: r["expired_at"], reverse=True),
                    "returned": sorted(returned, key=lambda r: r["returned_at"] or "", reverse=True)[:s.merge_expire.SHOWN]}

    @s.app.get("/v1/merge-requests/{task_id}/approval")
    def detail(task_id: str, user=Depends(s.web_member)):
        m, person = get(user, task_id)
        source = s.get_task(m["task_id"])
        report = queue._result(source).get("final_text") or ""
        return s.project_board.scrub(summary(m, person) | dict(
            title=m["title"], submitter=m["submitter"], project=m["project"], report=report,
            main=jobs.main_branch(m["project"]), merged_commit=m["merged_commit"], merged_at=m["merged_at"] or m["resolved_at"],
            tests=json.loads(m["tests"]) if m["tests"] else None,
            previous=m["note"] or m["previous_reason"], failed_tests=merge_fix.failed_tests(m), new_commits=bool(m["new_commits"]),
            handled_by=m["approved_by"] or m["resolved_by"] or m["handler"],
            automatic=bool(jobs.policy(m["project"])["release_steps"])))

    @s.app.get("/v1/merge-requests/{task_id}/conflicts")
    def conflicts(task_id: str, user=Depends(s.web_member)):
        m, _ = get(user, task_id)
        project_repositories.require(s.db, m["project"], m["repo"])
        found = s.merge_look.now(m, s.merge_look.OPEN_S, preview=True)
        return {"status": "merged"} if found["merged"] else found["preview"] or {"status": "unknown"}

    @s.app.post("/v1/merge-requests/{task_id}/approval")
    def approve(task_id: str, body: Decision, user=Depends(s.web_member)):
        return already(user, task_id, body) or decide(user, task_id, body)
