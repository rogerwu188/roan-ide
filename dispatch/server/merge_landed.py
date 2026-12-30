"""A delivery that is in the main branch already: somebody merged it by hand. The request is closed as merged.

Reported by the worker (before the executor starts, before a push, before a return) or found by the patrol
(merge_reconcile.py), which also corrects requests returned earlier. Do not push again. An approved release
can continue from the recorded merge. For other requests, only check what is online.
"""
import re

from server import merge_execution as jobs, merge_queue as queue, merge_resume as again

NOTES = {"ancestor": ("已由负责人合并", "Merged by the project lead"),
         "content": ("内容已在主分支", "The changes are already in main"),
         "pool": ("算力池已合并", "Merged by the compute pool")}
SCHEMA = """
CREATE TABLE IF NOT EXISTS merge_checks(
 task_id TEXT PRIMARY KEY, line_id TEXT NOT NULL, source TEXT NOT NULL, commit_sha TEXT NOT NULL);
"""
JOB = "merge_check"
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")

s = None


def reported(m, result):
    """The worker's finding for this request, or None."""
    found = result.get("merge_found")
    if (not isinstance(found, dict) or found.get("how") not in ("ancestor", "content")
            or found.get("source") != m["commit_sha"] or not re.fullmatch("[0-9a-f]{40}", str(found.get("commit")))):
        return None
    main = jobs.main_branch(m["project"])
    return found if not main or found.get("main") == main else None


def when(found):
    """The time of that commit as the worker read it, or None."""
    at = found.get("merged_at")
    return at if isinstance(at, str) and TIME.fullmatch(at) else None


def record(m, commit, how, ts, at=None):
    """Close request m as merged. One that was returned or had expired is corrected, and its requesters are told
    once. at: when the commit on main was made, where that is known."""
    job = jobs.job(m)
    ours = job and next((sha for sha in (job["push_sha"], job["prior_sha"]) if sha and commit in (sha, job["own_sha"])), None)
    if ours:     # our own push, whose confirmation was lost. What goes online is the tip of that push
        how, commit = "pool", ours
    elif job and not job["claimed"] and not job["confirmed"]:
        jobs.cancel_waiting(m, ts)
    late = job and job["failure"] and not ours       # it failed, and somebody merged it by hand
    if job and job["failure"]:
        s.db.run("UPDATE merge_jobs SET failure=NULL WHERE job_id=?", job["job_id"])
    back = m["state"] == "returned" or bool(m["expired_at"])
    links = s.db.all("""SELECT * FROM merge_inbox_links WHERE line_id=? AND requested_commit=? AND
                        (outcome IS NULL OR ? AND outcome_state IN ('returned','expired') AND resolved_task=?)""",
                     m["line_id"], m["commit_sha"], back, m["task_id"])
    approved = job and (job["confirmed"] or ours)
    release = bool(job["release"]) if approved else any(x["release_requested"] for x in links)
    zh, en = NOTES[how]
    queue.settle(m, "merged", zh, commit, False, "系统核对", ts, note_en=en, waiting=release, corrected=back,
                 merged_at=at)
    if back:
        tell(m, links, commit, (zh, en), release, ts)
    elif not ours:
        tell_submitter(m, links, commit, (zh, en), ts)
    if release and approved:
        if not job["steps"]:
            if not late and not s.merge_auto.url_for(m):
                jobs.handoff(m, commit)
        else:
            try:
                with s.db.conn.savepoint():
                    jobs.retry_release(dict(m, merged_commit=commit))
            except Exception:
                jobs.failed(m, "已合并，发布任务创建失败")
    elif release:
        check(m, commit)
    if ours:
        s.merge_batch.landed(m, ours, job["job_id"])


def senders(m, links):
    people = {}
    for link in links:
        ticket = s.db.one("SELECT submitter_email FROM tasks WHERE id=?", link["ticket_id"])
        if ticket and (member := again.person(m["project"], ticket["submitter_email"])):
            people[member["instance_id"]] = member
    return people


def tell_submitter(m, links, commit, note, ts):
    """Whoever asked for the merge has the answer in that very message. Otherwise nobody told the submitter."""
    member = again.person(m["project"], m["submitter_email"])
    if member and member["instance_id"] not in senders(m, links):
        again.notify(m["line_id"], m["project"], member, "merged", again.heading(m, "已合并", "Merged"),
                     (f"{m['task_id']} 的代码已在主分支。{note[0]}。\n主分支提交：{commit}",
                      f"{m['task_id']} is in the main branch. {note[1]}.\nCommit on main: {commit}"), ts)


def tell(m, links, commit, note, release, ts):
    people = senders(m, links)
    if m["expired_at"] and (member := again.person(m["project"], m["submitter_email"])):
        people[member["instance_id"]] = member
    was = ("已过期", "expired") if m["expired_at"] else ("已退回", "returned")
    title = again.heading(m, "更正：已合并", f"Correction: merged, not {was[1]}")
    zh = f"{m['task_id']} 已从「{was[0]}」更正为「已合并」。{note[0]}。\n主分支提交：{commit}"
    en = (f"{m['task_id']} was shown as {was[1]}. It is in the main branch. {note[1]}. "
          f"Nothing to change or resend.\nCommit on main: {commit}")
    if release:
        zh, en = zh + "\n发布状态：待发布", en + "\nRelease: waiting."
    for member in people.values():
        again.notify(m["line_id"], m["project"], member, "corrected", title, (zh, en), ts)
    s.db.event(m["task_id"], "merge_corrected", {"merged_commit": commit, "note": note[0]})


def check(m, commit):
    """One order that only looks. Without release steps there is no way to know: a person reports the release."""
    steps = jobs.policy(m["project"])["release_steps"]
    if not steps or s.db.one("SELECT 1 FROM merge_checks WHERE line_id=? AND commit_sha=?", m["line_id"], commit):
        return
    s.db.run("SAVEPOINT merge_check")
    try:
        work, _ = s.create_task(s.TaskIn(
            project=m["project"], repo=m["repo"], base_ref=jobs.main_branch(m["project"]), task_type="coding",
            require_changes=False, push=False, no_auto_retry=True, max_attempts=1, created_by="merge-pool",
            title="核对线上版本 · " + m["task_id"],
            prompt=f"只核对，不发布。主分支提交 {commit} 已由别人合并，可能也已经发布。"   # i18n-skip
                   "下面是本项目的发布步骤，只从中找出怎么查线上实际版本，用只读的办法查出线上版本的完整提交号。"
                   "不要执行其中任何发布、部署、重启、迁移或修改的步骤，不要改代码，不要推送。\n"
                   f"线上版本就是这个提交，或 git merge-base --is-ancestor {commit} <线上提交号> 成立，才在最后单独一行写 "
                   f"VERIFIED {commit}。不包含或查不出来时说明原因，不写这一行。勿输出凭证。\n发布步骤（只作参考）：\n" + steps))
        s.db.run("UPDATE tasks SET internal_job=? WHERE id=?", JOB, work["id"])
        s.db.run("INSERT INTO merge_checks VALUES(?,?,?,?)", work["id"], m["line_id"], m["commit_sha"], commit)
    except Exception as exc:
        s.db.run("ROLLBACK TO merge_check")
        print(f"merge_landed: {m['task_id']}: {type(exc).__name__}", flush=True)
    finally:
        s.db.run("RELEASE merge_check")


def checked(t):
    """The check order ended. Only a confirmed version changes anything."""
    m = s.db.one("""SELECT m.*,c.commit_sha checked FROM merge_checks c JOIN merge_requests m ON m.line_id=c.line_id
                    AND m.commit_sha=c.source AND m.merged_commit=c.commit_sha
                    WHERE c.task_id=? AND m.state='merged' AND m.published=0 AND m.awaiting_release=1""", t["id"])
    text = queue._result(t).get("final_text") or ""
    if m and t["status"] == "succeeded" and text.rstrip().split("\n")[-1].strip() == "VERIFIED " + m["checked"]:
        queue.settle(m, "merged", m["note"], m["merged_commit"], True, "系统核对", s.now(), followup=True,
                     note_en=m["note_en"])


def mount(scheduler):
    global s
    s = scheduler
