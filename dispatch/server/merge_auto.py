"""A coding order goes on by itself: merged, released, checked online, answered in the same conversation.

Only for projects whose merge policy is `auto`, and only for orders on the project's default repository. The order's
delivery files the same request a person would send (merge_inbox_links), so claims, grants, tests and repairs stay with
merge_queue, merge_execution and merge_fix. Nothing here pushes or deploys.

A project that is released by the push itself (a branch watcher) names an address that tells which commit is online.
Such a merge counts as published only when that address reports the merged commit or a later one that contains it.
This site's own release records and the history its release brought along (releases.py) answer that first, git only
where they cannot: the scheduler often has no access to a private repository. While nobody can tell, the merge is still
being checked and says why, and the merges after it go on. Only a version that certainly lacks the commit is reported
as not released.
"""
import asyncio
import json
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from server import i18n, inbox_base, merge_execution as jobs, merge_queue as queue, merge_resume as again
from server import code_delivery, continuation, project_repositories, release_notes, releases, verification

SENDER = "merge-auto"
WAIT = (60, 3600, 14400)      # shortest, default and longest wait for the online version, in seconds
INTERVAL, LATE_EVERY, LATE_S, OLD_EVERY = 15, 300, 86400, 3600
OID = re.compile("[0-9a-f]{40}")
SCHEMA = """
CREATE TABLE IF NOT EXISTS merge_releases(
 line_id TEXT NOT NULL, task_id TEXT NOT NULL, source TEXT NOT NULL, project TEXT NOT NULL, repo TEXT NOT NULL,
 merged_commit TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('checking','published','unconfirmed')),
 until TEXT NOT NULL, first_online TEXT, online TEXT, version TEXT, problem TEXT, problem_en TEXT,
 created_at TEXT NOT NULL, checked_at TEXT, confirmed_at TEXT, PRIMARY KEY(line_id, merged_commit));
CREATE INDEX IF NOT EXISTS merge_releases_open ON merge_releases(project, state) WHERE state='checking';
CREATE INDEX IF NOT EXISTS merge_releases_task ON merge_releases(task_id);
"""

s = None


# ---- settings ------------------------------------------------------------------------------------------------

def check_url(value, resolve=False):
    """A public https address without credentials. -> the address, or '' when none is set."""
    value = (value or "").strip()
    if not value:
        return ""
    bad = HTTPException(400, {"error_code": "BAD_CHECK_URL", "error_msg": "发布确认地址须为公网 https 地址"})
    try:
        u = urlsplit(value)
        if (u.scheme != "https" or not u.hostname or u.username or u.password or u.port not in (None, 443)
                or u.fragment or re.search(r"[\s\x00-\x1f]", value)):
            raise bad
        project_repositories.check_host(u.hostname, resolve)
    except (ValueError, HTTPException):
        raise bad from None
    return value


def default_repo(project, repo):
    p = s.db.one("SELECT * FROM projects WHERE name=? AND archived_at IS NULL", project)
    name = p and s.effective_default_repo(p)
    return bool(name and repo and s.normalize_repo(name) == s.normalize_repo(repo))


def url_for(m):
    """Set only where the push to main is the release: the address belongs to the project's default repository."""
    url = jobs.policy(m["project"])["release_check_url"]
    return url if url and default_repo(m["project"], m["repo"]) else ""


def automatic(m):
    return jobs.policy(m["project"])["mode"] == "auto" and default_repo(m["project"], m["repo"])


# ---- which orders ----------------------------------------------------------------------------------------------

def manager(t):
    """The dispatcher is an administrator or the project's lead right now."""
    if continuation.admin_run(s, t):
        return True
    email = queue.dispatcher_email(t)
    return bool(email) and (again.is_admin_member(email) or email == queue.lead_email(s.task_project(t)))


def eligible(t, d):
    """A coding order that started on the main branch of the default repository, or on a commit that was released
    from it, and changed the program."""
    m = {"project": s.task_project(t), "repo": t["repo"]}
    if (not automatic(m) or t.get("internal_job") or t.get("dispatch_parent")
            or t.get("task_type") not in (None, "", "coding") or d["result"].get("paper_only") is True):
        return False
    main = jobs.main_branch(m["project"])
    started = inbox_base.declared(s, t)
    if (started not in ("", main) and not (main is None and started in ("main", "master"))
            and not (code_delivery.fixed_base(started) and releases.first(s.db, started.lower()))):
        return False     # another branch would bring along work nobody asked to merge
    return d["branch"] != (main or "main") and s.task_append.still_authorized(s, t)


# Quoted text and code are data. "不要" and the like count only when they are about merging or releasing itself.
_QUOTED = re.compile(r"```.*?```|`[^`\n]*`|「[^」]*」|『[^』]*』|“[^”]*”|\"[^\"\n]*\"", re.S)
_DO = r"(?:(?:发布|上线|部署|发版)(?!按钮|页|记录|说明|流程|功能|状态|脚本|时|日期|列表|步骤|环境|失败|后|前|中|版)|合并(?=$|[\s，。；、！,.;!）)]|到|进|吧|或|和|并|与|及))"
_SELF = re.compile(r"自己|自行|擅自|手动|影响|破坏|中断|等待|忘|\b(?:your|break|affect|change|touch|block)", re.I)
HOLD = re.compile(rf"(?:(?<!要)不要|不用|不需要|无需|禁止|暂缓|暂停|先别|(?<![特分级类区])别|勿|先不|暂不|暂时不)(?P<gap>[^，。；！？,.;!?\n]{{0,8}}?){_DO}"
                  rf"|(?<![能会得可发上部合])不{_DO}"
                  r"|(?:等|待)我[^。；\n]{0,12}(?:确认|同意|看过|检查|通知)[^。；\n]{0,8}(?:再|后)"
                  r"|\bwait for my (?:confirmation|approval|go ahead)\b"
                  r"|\b(?:do not|don['’]?t|never|without|no need to|hold off on|not yet)\s+"
                  r"(?!pass\s+(?:do not|don['’]?t)\b)(?P<gap2>(?:\w+\s+){0,3}?)"
                  r"(?:releas\w*|deploy\w*|publish\w*|merg(?:e|ing))\b(?!\s+conflict)", re.I)
PLAN = re.compile(r"(?:只|仅|先)\s*(?:看|要|出|给|写|做|讨论|提供)[^，。；\n]{0,8}(?:方案|计划|思路|设计稿)"
                  r"|(?:不要|别|先不|不用)\s*(?:改|动|写)\s*(?:任何)?\s*代码"
                  r"|\b(?:plan|proposal|design) only\b|\bonly (?:a |the )?(?:plan|proposal)\b", re.I)
GO = re.compile(r"(?:可以|现在|请|直接|确认|同意)\s*(?:合并并)?(?:发布|上线|部署|合并)|(?:发布|上线|合并)吧", re.I)
RESUME = re.compile(rf"(?<![不未])(?:{GO.pattern}|完成后自动合并并发布|(?:现在|可以|请|同意)自动合并)"
                    r"|\b(?:please|go ahead and|you (?:can|may) now) (?:merge|release|publish|deploy)\b", re.I)
MERGE_ONLY = re.compile(r"(?:只|仅)\s*合并|\bmerge only\b|\bonly merge\b", re.I)

# Match the condition next to each instruction, never a keyword anywhere in the order.
# In particular "失败不发布，先不要合并" still contains an unconditional stop.
_SENTENCE = re.compile(r"(?:[^。；！？.;!?\n]|\.(?!\s|$))+")
_BAD = (r"(?:(?:没(?:有)?|未|不)通过|没过|未过|失败|有(?:冲突|问题)|"
        r"(?:没(?:有)?|未)修好|(?:如果|若|要是)不行)")
_IF_BAD = (r"\b(?:if|when|in case(?: of)?|on)\s+(?![^,，]{0,64}\b(?:no|without)\b)[^,，]{0,80}?"
           r"\b(?:fail(?:s|ed|ing|ures?)?|conflicts?|issues?|problems?|errors?|broken|"
           r"(?:not|\w+n['’]t)\s+(?:pass|work|fixed|resolved|working))\b")
_BEFORE = re.compile(
    rf"{_BAD}了?(?:时|的话|的情况下)?\s*[,，:：]?\s*(?:就|则|请|也|务必|千万|先)*\s*$"
    rf"|(?:{_IF_BAD}|\btests? fail)\s*[:,]?\s*(?:then\s+)?(?:please\s+)?$", re.I)
_AFTER = re.compile(
    r"^\s+(?:(?!(?:but|not|never|even|don['’]?t)\b)[\w/-]+\s+){0,10}?"
    rf"(?:{_IF_BAD}|unless [^,，]{{0,48}}\bpass(?:es|ed)?\b)", re.I)
_NEGATED = re.compile(r"(?:无论|不管|不论|即使|哪怕|没有(?!通过|修好)|并无|未发现|解决了|修复了|\beven if\b|\bno\b|\bwithout\b)"
                      r"[^,，]{0,64}[,，]?\s*(?:也|都|请|先)?\s*$", re.I)
_INCOMPLETE = re.compile(
    r"(?<!没)(?<!没有)(?<!未)(?<!不再)(?:卡住|受阻|被阻塞|阻塞中|遇到阻塞|卡在)(?!的|问题)"
    r"|(?<!没有)(?<!无)(?:未|没(?:有)?|无法|不能|未能)(?:全部|完全)?(?:完成|做完|修好|继续|解决)"
    r"|(?<![没所])(?:有|存在)(?:冲突|问题)(?!的)|(?:冲突|问题)(?:尚|仍)?未解决"
    rf"|(?:测试|检查|验证)(?:仍然?|还|都)?{_BAD}(?!\s*[:：]?\s*0\b|的|提示)"
    r"|\b(?:incomplete|unfinished|not (?:yet )?(?:completed?|done|finished|fixed)|"
    r"(?:cannot|can['’]t|unable to|could not|couldn['’]t) (?:finish|complete|continue|proceed|fix)|"
    r"(?:did not|didn['’]t) (?:finish|complete)|(?<!no )(?:unresolved |there (?:is|are) (?:still )?(?:a )?)(?:merge )?conflicts?|"
    r"(?<!no )(?<!0 )(?:tests?|checks?) (?:failed|are failing|did not pass|didn['’]t pass)|[1-9]\d* failed)\b"
    r"|(?<!not )(?<!no )(?<!0 )(?<!longer )\b(?:blocked|stuck)\b", re.I)


def completed(t):
    """Only a successful delivery without evidence of failure can dismiss a condition."""
    result = queue._result(t)
    report = result.get("final_text")
    return (t["status"] == "succeeded" and not verification.from_result(result)["failed"]
            and not (isinstance(report, str) and _INCOMPLETE.search(_QUOTED.sub(" ", report))))


def instructions(text, plans):
    """Yield the matching sentence and whether this particular instruction depends on failure."""
    for match in _SENTENCE.finditer(text):
        sentence = match[0]
        for rule in (HOLD, PLAN) if plans else (HOLD,):
            for hit in rule.finditer(sentence):
                if rule is HOLD and _SELF.search(hit["gap"] or hit["gap2"] or ""):
                    continue
                before = sentence[max(0, hit.start() - 128):hit.start()]
                after = sentence[hit.end():hit.end() + 128]
                conditional = (_BEFORE.search(before) and not _NEGATED.search(before)) or _AFTER.match(after)
                yield (before + hit[0] + after).strip(), bool(conditional)


def holds(text, clean=False):
    return any(not (conditional and clean) for _, conditional in instructions(text, plans=False))


def said(t):
    """Keep the original order together, then each addition separately, oldest first."""
    title, prompt = t.get("title") or "", t.get("prompt") or ""
    # A default title can cut off the condition at the end of the first line.
    parts = [prompt if title == s.default_title(prompt) else title + "\n" + prompt]
    parts += [r["prompt"] or "" for r in s.db.all("SELECT prompt FROM task_additions WHERE task_id=? ORDER BY seq", t["id"])]
    return [_QUOTED.sub(" ", part) for part in parts]


def turns(line):
    """Every order of this conversation, oldest first. The pool's own repairs are not something a person said."""
    return s.db.all("""WITH RECURSIVE x(id) AS (SELECT ? UNION SELECT t.id FROM tasks t JOIN x ON t.continued_from=x.id)
                       SELECT t.* FROM tasks t JOIN x ON x.id=t.id WHERE COALESCE(t.kind,'run')='run'
                       AND NOT EXISTS(SELECT 1 FROM merge_fixes f WHERE f.task_id=t.id)
                       ORDER BY t.created_at,t.rowid""", line)


def open_turn(line, but=None):
    return any(t["status"] not in s.TERMINAL and t["id"] != but for t in turns(line))


def held(rows, source):
    """The instruction still in force. An addition is always from the original dispatcher."""
    lifted, newest, clean = [], True, None
    for t in reversed(rows):
        if t["status"] == "cancelled":
            continue
        plans = newest
        if t["id"] == source["id"]:
            newest = False       # a plan asked for before the delivery has been carried out since
        if any(again.same_person(x, t) or manager(x) for x in lifted):
            continue
        for text in reversed(said(t)):
            for reason, conditional in instructions(text, plans):
                if conditional and clean is None:
                    clean = completed(source)
                if not (conditional and clean):
                    return s.project_board.scrub(reason)
            if RESUME.search(text):
                lifted.append(t)
                break
    return None


# ---- the request ------------------------------------------------------------------------------------------------

def note_state(line, state, note=None, release=None, sentence=None):
    s.db.run("""UPDATE merge_requests SET auto_state=?,auto_note=?,auto_release=COALESCE(?,auto_release),
                hold_sentence=? WHERE line_id=?""", state, note, release, sentence, line)


def mark(line, t, d, ts, sent=False):
    """A new delivery is on record. sent: an earlier request already goes on with it."""
    if not eligible(t, d):
        return
    note_state(line, "sent" if sent else "due")
    if not sent:
        consider(line, ts)


def blocks_resume(t, d):
    """The fix of a returned request goes on by itself, unless this very turn says to wait."""
    return eligible(t, d) and bool(held([t], t))


def on_turn_end(tid, ts):
    """Any turn of a conversation ended. Never raises into the completion."""
    try:
        t = s.db.one("SELECT * FROM tasks WHERE id=?", tid)
        if t and t.get("repo") and (m := s.db.one("SELECT auto_state FROM merge_requests WHERE line_id=?",
                                                  line := queue.line_of(t))) and m["auto_state"]:
            consider(line, ts)
    except Exception as exc:
        print(f"merge_auto: {tid}: {type(exc).__name__}", flush=True)


def _decision(line):
    """File the request once the conversation has come to rest. Later turns can still stop or resume it."""
    m = s.db.one("SELECT * FROM merge_requests WHERE line_id=? AND state='pending'", line)
    if (not m or m["auto_state"] not in ("due", "held", "sent") or m["fix_task"] or m["approval_action"]
            or not automatic(m) or jobs.taken(m) or (jobs.job(m) or {}).get("confirmed")):
        return
    rows = turns(line)
    if any(t["status"] not in s.TERMINAL for t in rows):
        return
    last = next((t for t in reversed(rows) if t["status"] != "cancelled"), None)
    source = s.db.one("SELECT * FROM tasks WHERE id=?", m["task_id"])
    if not last or not source or not s.task_append.still_authorized(s, source):
        return
    # "可以发布了" changes no file: such a turn ends without a delivery, not without an answer.
    broken = last["status"] == "failed" and last["error_code"] != "DELIVERY_NO_CHANGES"
    sentence = held(rows, source)
    why = "failed" if broken else "said" if sentence else None
    if why or m["auto_state"] != "sent":
        return m, source, last, why, sentence


def consider(line, ts):
    decision = _decision(line)
    if not decision:
        return
    m, source, last, why, sentence = decision
    if why:
        if m["auto_state"] == "held" and m["auto_note"] == why and m["hold_sentence"] == sentence:
            return
        if m["auto_state"] == "sent":
            withdraw(m, ts)
        note_state(line, "held", why, sentence=sentence)
        notify_hold(m, source, why, sentence, ts)
        return
    if m["auto_state"] == "held":
        again.close_notices(line, ts, "held")
    release = manager(source) and not any(MERGE_ONLY.search(part) for part in said(last))
    try:
        with s.db.conn.savepoint():
            file(m, source, release, ts)
            note_state(line, "sent", None, release)
            queue.refresh_notice(line, ts, announce=False)
    except Exception as exc:
        detail = exc.detail if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) else {}
        if detail.get("error_code") in s.settlement_admission.WAIT_TEXT:
            note_state(line, "due")       # the balance. The next sweep asks again
            return
        print(f"merge_auto: {m['task_id']}: {type(exc).__name__} {detail.get('error_code') or ''}", flush=True)
        note_state(line, "held", "error")
        again.handoff(line, source, ts, "自动合并无法启动", "Automatic merge could not start")


def hold_info(m):
    if m["state"] == "pending" and m["auto_state"] == "held" and m["hold_sentence"]:
        return {"hold_sentence": m["hold_sentence"]}
    return {}


def notify_hold(m, t, why, sentence, ts):
    """One reminder for this delivery, addressed only to its dispatcher."""
    line, project = m["line_id"], m["project"]
    if m["auto_state"] == "held":
        again.close_notices(line, ts, "held")
    message = (f"以下要求暂停了合并\n「{sentence}」", f"This instruction paused the merge\n“{sentence}”") if sentence else HELD[why]
    facts = {"message": message[0], "message_en": message[1], "commit_sha": m["commit_sha"], "hold_sentence": sentence}
    if manager(t) or jobs.policy(project)["allow_member_release"]:
        facts["request_merge_release"] = dict(task_id=t["id"], expected_commit=m["commit_sha"], target=SENDER)
    s.receipts.write(s.db, t, ts, "merge_held", facts)
    member = again.person(project, queue.dispatcher_email(t))
    if member and member["instance_id"] == t.get("submitter_member_id"):
        # Digest titles can leave the site. Keep the instruction in the inbox body only.
        title = again.heading({"task_id": t["id"]}, "合并已暂停", "Merge paused")
        again.notify(line, project, member, "held", title, message, ts, push=True)


def file(m, t, release, ts):
    """The dispatcher's own request, for this commit only, in their name and with their present rights."""
    project = m["project"]
    who = again.person(project, queue.dispatcher_email(t)) or again.person(project, jobs.approver(project))
    zh, en = ("合并并发布", "Merge and release") if release else ("合并", "Merge")
    title, title_en = again.heading(t, zh, en)
    tid = s.receipts.system_ticket(s.db, ts, project, who["instance_id"] if who else SENDER, title,
                                   f"系统自动请求{zh} {t['id']}。提交：{m['commit_sha']}", SENDER)
    s.db.run("UPDATE tasks SET submitter=?,submitter_email=?,submitter_member_id=?,client_key_id=? WHERE id=?",
             *(t[k] for k in ("submitter", "submitter_email", "submitter_member_id", "client_key_id")), tid)
    s.db.run("""INSERT INTO merge_inbox_links(ticket_id,line_id,release_requested,requested_commit,requested_at)
                VALUES(?,?,?,?,?)""", tid, m["line_id"], release, m["commit_sha"], ts)
    s.db.run("INSERT INTO merge_notices VALUES(?,?,?,?,?)", tid, m["line_id"], "request", title_en,
             f"{en} requested automatically for {t['id']}. Commit: {m['commit_sha']}")
    s.db.event(t["id"], "merge_requested", {"ticket_id": tid, "release": bool(release), "automatic": True})


def withdraw(m, ts):
    """Take back the automatic request only. A person's own message for the same delivery stays open."""
    mine = s.db.all("""UPDATE merge_inbox_links SET outcome='已撤回',outcome_state='replied',resolved_task=?
                       WHERE line_id=? AND outcome IS NULL AND ticket_id IN (SELECT id FROM tasks WHERE created_by=?)
                       RETURNING ticket_id""", m["task_id"], m["line_id"], SENDER)
    if not mine:
        return
    for link in mine:
        if s.db.run("""UPDATE tasks SET status='cancelled',finished_at=?,error_code='MERGE_WITHDRAWN'
                       WHERE id=? AND status IN ('queued','running')""", ts, link["ticket_id"]).rowcount:
            s.db.event(link["ticket_id"], "cancelled", {"reason": "MERGE_WITHDRAWN"})
            s.receipts.finished(s.db, link["ticket_id"], ts)
    if not jobs.taken(m) and not (jobs.job(m) or {}).get("confirmed"):
        jobs.cancel_waiting(m, ts)
        queue.refresh_notice(m["line_id"], ts)     # whatever a person asked for goes on


def route(m, requests, ts):
    """Mode auto: hand the open requests to the pool. Where the push is the release, someone must have asked for one."""
    release = any(r["release_requested"] for r in requests)
    if m["auto_state"] == "held":
        # A person's explicit request goes on under its own authority, like any other inbox request.
        again.close_notices(m["line_id"], ts, "held")
        note_state(m["line_id"], None)
    if release or not url_for(m):
        return jobs.dispatch(m, release)
    jobs.cancel_waiting(m, ts)
    s.db.run("UPDATE merge_requests SET review_required=1,auto_state='review' WHERE line_id=?", m["line_id"])
    again.alert(m, "review", "有新的合并请求", ts, again.heading(m, "待确认发布", "Release needs approval"),
                (f"{m['submitter'] or '成员'} 的 {m['task_id']} 已完成。合并后会直接发布，请在工作台的「待处理」中审批。",
                 f"{m['task_id']} by {m['submitter'] or 'a member'} is ready. Merging releases it right away. "
                 "Approve it under Needs attention in your workbench."),
                lead_notice=again.lead_decides(m), new_commits=bool(m["new_commits"]))


def approved_by_request(m, requests):
    """A later message that may ask for the release answers the open question by itself."""
    if m["auto_state"] != "review" or not any(r["release_requested"] for r in requests):
        return False
    s.db.run("UPDATE merge_requests SET review_required=0,auto_state='sent' WHERE line_id=?", m["line_id"])
    return True


def sweep():
    """Requests that had to wait: a turn that ended without a report, or a short balance."""
    for row in s.db.all("""SELECT line_id FROM merge_requests INDEXED BY merge_requests_pending
                           WHERE state='pending' AND auto_state IN ('due','sent')"""):
        if s.shutting_down():
            return
        # Most sent rows are waiting for their merge. Only lock to apply a
        # possible transition, and repeat the decision under the writer.
        if _decision(row["line_id"]):
            with s.db.conn.transaction():
                consider(row["line_id"], s.now())


# ---- one at a time -----------------------------------------------------------------------------------------------

# A release on its way online. One that takes too long or cannot be checked holds up nobody: the next merge starts on
# the newest main and compares main once more before its push (worker/merge_job.py).
HOLDS = "state='checking' AND until>? AND problem IS NULL"


def _repository_gate(m, exclude):
    """Shared across queued orders only. A claim always reads its own fresh gate."""
    if not automatic(m) and not url_for(m):
        return False, False, None
    release = s.db.one(f"""SELECT until FROM merge_releases WHERE project=? AND repo=? AND {HOLDS}
                           ORDER BY until DESC LIMIT 1""", m["project"], m["repo"], s.now())
    if release:
        return True, True, release["until"]
    active = s.db.one("""SELECT 1 FROM merge_jobs j JOIN merge_requests x ON x.line_id=j.line_id
                         JOIN tasks w ON w.id=j.job_id OR w.id=j.release_task
                         WHERE x.project=? AND x.repo=? AND w.id!=? AND w.status IN ('leased','running')""",
                      m["project"], m["repo"], exclude)
    return True, bool(active), None


def must_wait(t, m):
    serial, busy, _ = _repository_gate(m, t["id"])
    return busy or (serial and open_turn(m["line_id"]))


def waiting_jobs(ids):
    """Read-only prefilter before ranking or offering a merge. Never grants a claim."""
    gates, waiting, expiry = {}, set(), None
    for m in s.db.all("""SELECT m.project,m.repo,m.line_id,j.job_id,j.batch FROM merge_jobs j
                         JOIN merge_requests m ON m.line_id=j.line_id AND m.commit_sha=j.source
                         WHERE j.job_id IN (SELECT value FROM json_each(?)) AND m.state='pending'""",
                      json.dumps(ids)):
        if m["batch"] and s.merge_batch.alive(m["batch"]):
            waiting.add(m["job_id"])
            continue
        key = m["project"], m["repo"]
        if key not in gates:
            gates[key] = _repository_gate(m, m["job_id"])
        serial, busy, until = gates[key]
        if busy or (serial and open_turn(m["line_id"])):
            waiting.add(m["job_id"])
            if until and (not expiry or until < expiry):
                expiry = until
    return waiting, expiry


def line_up(projects):
    """(project, repo) -> the merges and releases under way or waiting, in the order the pool takes them.
    The first one holds up the rest. The same order as lease_queue()."""
    names, out = json.dumps(sorted(set(projects))), {}
    for r in s.db.all(f"""SELECT r.project,r.repo,r.line_id,COALESCE(j.job_id,r.task_id) id,'releasing' status
                         FROM (SELECT * FROM merge_releases WHERE {HOLDS}) r LEFT JOIN merge_jobs j ON j.line_id=r.line_id AND j.source=r.source
                         WHERE r.project IN (SELECT value FROM json_each(?))
                         ORDER BY r.created_at""", s.now(), names):
        out.setdefault((r["project"], r["repo"]), []).append(r)
    for r in s.db.all("""SELECT m.project,m.repo,m.line_id,t.id,t.status FROM merge_requests m
                         JOIN merge_jobs j ON j.line_id=m.line_id AND j.source=m.commit_sha
                         JOIN tasks t ON t.id=CASE WHEN m.awaiting_release THEN j.release_task ELSE j.job_id END
                         WHERE m.project IN (SELECT value FROM json_each(?)) AND (m.state='pending' OR m.awaiting_release=1)
                         AND j.failure IS NULL AND m.fix_task IS NULL AND t.status IN ('queued','leased','running')
                         ORDER BY t.status='queued' AND j.batch IS NULL,t.status='queued',t.priority,t.created_at,t.rowid""", names):
        out.setdefault((r["project"], r["repo"]), []).append(r)
    return out


def waits(ids):
    """Queued merge orders that wait for another merge, not for a slot: id -> what is ahead and the text for people.
    Every place that names a queue reason asks here, so they all say the same."""
    rows = s.db.all("""SELECT m.*,j.job_id,j.batch FROM merge_jobs j JOIN merge_requests m
                       ON m.line_id=j.line_id AND m.commit_sha=j.source
                       WHERE j.job_id IN (SELECT value FROM json_each(?))""", json.dumps(list(ids)))
    rows = [m for m in rows if must_wait({"id": m["job_id"]}, m)]
    if not rows:
        return {}
    lines, out = line_up(m["project"] for m in rows), {}
    for m in rows:
        line = lines.get((m["project"], m["repo"]), [])
        before = next((line[:i] for i, r in enumerate(line) if r["id"] == m["job_id"]), line)
        if m["batch"] and s.merge_batch.alive(m["batch"]):
            n, first = 0, m["batch"]
            text = "正在和前面的任务一起合并", "Being merged together with the order ahead"
        elif before or not open_turn(m["line_id"]):
            n, first = max(1, len(before)), before[0]["id"] if before else None
            text = f"等前面的任务合并完，前面还有 {n} 个", f"Waiting for the merges ahead to finish, {n} ahead"
        else:     # the conversation goes on: the merge starts from what it delivers
            n, first = 0, next((t["id"] for t in turns(m["line_id"]) if t["status"] not in s.TERMINAL), None)
            text = "等同一对话的后续修改完成后再合并", "Waiting for the next change in the same conversation before merging"
        out[m["job_id"]] = dict(ahead=n, current_task_id=first, text=text[0], text_en=text[1])
    return out


def waiting(project):
    return list(waits(r["id"] for r in s.db.all("""SELECT t.id FROM merge_jobs j JOIN merge_requests m ON m.line_id=j.line_id
                        JOIN tasks t ON t.id=j.job_id WHERE m.project=? AND t.status='queued'""", project)))


# ---- release notes ------------------------------------------------------------------------------------------------

def release_message(m):
    """The merge commit's message: a title, an empty line, then what changed as a list."""
    done = {r["task_id"] for r in s.db.all("SELECT task_id FROM merge_releases WHERE line_id=?", m["line_id"])}
    parts = []
    for t in turns(m["line_id"]):
        if t["id"] in done:
            parts = []                    # already released, only what came after is new
        elif t["status"] == "succeeded" and s.db.one("SELECT 1 FROM merge_request_tasks WHERE task_id=?", t["id"]):
            parts.append(t)
    parts = parts or [s.db.one("SELECT * FROM tasks WHERE id=?", m["task_id"])]
    return release_notes.message(str(s.project_board.scrub(queue._result(t).get("final_text") or "")) for t in parts)


# ---- what is online ------------------------------------------------------------------------------------------------

def watch(m, commit, ts):
    """Start (or start again) to look for this merge online."""
    wait = jobs.policy(m["project"])["release_wait_s"]
    s.db.run("""INSERT INTO merge_releases(line_id,task_id,source,project,repo,merged_commit,state,until,created_at)
                VALUES(?,?,?,?,?,?,'checking',?,?) ON CONFLICT(line_id,merged_commit) DO UPDATE SET state='checking',
                until=excluded.until,first_online=NULL,online=NULL,problem=NULL,problem_en=NULL,checked_at=NULL,
                created_at=excluded.created_at WHERE state!='published'""",
             m["line_id"], m["task_id"], m["commit_sha"], m["project"], m["repo"], commit, s.now(wait), ts)
    s.db.conn.after_commit(s.db.release_wakeup.notify)


def landed(m, commit, published, waiting):
    """settle()'s question for a merge: -> (published, waiting, whether to look online).
    Where an address is set, nobody's word makes it published, only the address does."""
    if not commit or not OID.fullmatch(commit) or not url_for(m):
        return published, waiting, False
    known = release_of(m["line_id"], commit)
    if known and known["state"] == "published":
        return True, False, False
    if published or not jobs.policy(m["project"])["release_steps"]:
        return False, True, True
    return published, waiting, False      # the steps did not finish. That failure is shown as it is


def release_of(line, commit):
    return commit and s.db.one("SELECT * FROM merge_releases WHERE line_id=? AND merged_commit=?", line, commit)


class Unreadable(ValueError):
    """why: the reason in Chinese and English, with nothing private in it."""

    def __init__(self, zh, en):
        super().__init__(en)
        self.why = zh, en


def fetch(url):
    """-> (commit, version) that the address reports, or Unreadable."""
    try:
        check_url(url, resolve=True)
    except (HTTPException, OSError, ValueError):
        raise Unreadable("地址无法解析或不是公网地址", "it does not resolve to a public address") from None
    try:
        with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
            with client.stream("GET", url, headers={"accept": "application/json", "cache-control": "no-cache"}) as r:
                if r.status_code != 200:
                    raise Unreadable(f"地址返回状态码 {r.status_code}", f"it answers with status {r.status_code}")
                body = b""
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > 65536:
                        raise ValueError("size")
        data = json.loads(body)
    except Unreadable:
        raise
    except (httpx.HTTPError, OSError):
        raise Unreadable("地址连接失败或超时", "the connection failed or timed out") from None
    except ValueError:
        raise Unreadable(*NO_COMMIT) from None
    commit = str(data.get("commit") or "").lower() if isinstance(data, dict) else ""
    if not OID.fullmatch(commit):
        raise Unreadable(*NO_COMMIT)
    version = str(data.get("version") or "")
    return commit, version if re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._+-]{0,31}", version) else ""


_contains: dict = {}     # (repo, online, merged) -> bool. History never changes, only certain answers are kept
_git_failed: dict = {}   # repo -> the reason that was logged last, so that a lasting one is not repeated every pass


def contains(r, online):
    """Is the merged commit of record r part of what is online? -> (answer, None), or (None, why nobody can tell now)"""
    merged = r["merged_commit"]
    if releases.includes(s.db, online, merged):
        return True, None
    # A merge that went online inside a later release has no record of its own.
    known = releases.contains(releases.history(s.selected_release_root()), online, merged)
    if known is not None:
        return known, None
    # The pool made this merge after it took the order. What was released before that cannot have it.
    job = s.db.one("SELECT claimed FROM merge_jobs WHERE line_id=? AND push_sha=?", r["line_id"], merged)
    before = releases.first(s.db, online)
    if job and before and s.utc_provably_before(before["released_at"], job["claimed"]):
        return False, None
    return by_git(r["repo"], online, merged)


def git_reason(step, why):
    if why.startswith(("no access", "repository not found")):
        return ("调度中心没有读取仓库的权限，发布记录里也查不到这个提交",
                "the scheduler has no access to the repository, and the release records do not show this commit")
    if why.startswith(("network", "timeout")):
        return "调度中心连接仓库失败或超时", "the connection to the repository failed or timed out"
    if why.startswith("commit not on the remote"):
        return "仓库里找不到线上版本或合并提交", "the repository does not have the online version or the merge commit"
    if why.startswith("disk"):
        return "调度中心磁盘空间不足", "the scheduler is out of disk space"
    return f"读取仓库历史出错（git {step}，{why}）", f"reading the repository history failed (git {step}, {why})"


def by_git(repo, online, merged):
    key = (repo, online, merged)
    if key not in _contains:
        from server import merge_reconcile as remote
        why = []
        with tempfile.TemporaryDirectory(prefix="release-check-") as tmp:
            root = Path(tmp)
            step, answer = "init", remote.git(root, "init", "--bare", "--quiet", "--template=", why=why)
            if answer is not None:
                step, answer = "fetch", remote.git(root, "fetch", "--no-tags", "--no-recurse-submodules", "--filter=tree:0",
                                                   remote.remote(repo), online, merged, network=True, why=why)
            if answer is not None:      # exit 1: no common history, which is an answer too
                step, answer = "merge-base", remote.git(root, "merge-base", online, merged, include_conflicts=True, why=why)
        if answer is None:
            why = why[0] if why else "unknown"
            reason = f"git {step} failed: {why}"
            if _git_failed.get(repo) != reason:
                _git_failed[repo] = reason
                print("release check:", reason, flush=True)
            return None, git_reason(step, why)
        _git_failed.pop(repo, None)
        if len(_contains) > 1000:
            _contains.clear()
        _contains[key] = answer.strip() == merged
    return _contains[key], None


GONE = "未设置发布确认地址", "No address to confirm the release"
NO_COMMIT = "地址没有给出完整的提交号", "it does not report a full commit number"
UNREADABLE = "发布确认地址无法读取", "The release address cannot be read"
UNCHANGED = "线上版本没有变化", "The online version has not changed"
OTHER = "线上版本不包含这次提交", "The online version does not contain this commit"
UNKNOWN = "暂时无法核对线上版本", "The online version could not be compared"


UNSURE = GONE[0], UNREADABLE[0], UNKNOWN[0]      # says nothing about the release
NOT_CONFIRMED = "已合并，发布未确认"


def unsure(problem):
    return bool(problem) and problem.startswith(UNSURE)


def because(what, why):
    """The problem of a check, with the exact reason when there is one."""
    return (f"{what[0]}：{why[0]}", f"{what[1]}: {why[1]}") if why else what


def look():
    """One pass. Requests go out before the writer is taken, and a restart simply goes on.
    After the wait an open question is asked less often, but until it has an answer. That includes the records that
    were once reported as not confirmed without one."""
    from server import merge_reconcile
    merge_reconcile.from_release(s)
    open_problem = " OR ".join(["problem LIKE ?"] * len(UNSURE))
    rows = s.db.all(f"""SELECT * FROM merge_releases WHERE state='checking' AND (until>? OR problem IS NULL)
                        OR (state='checking' OR {open_problem} OR until>?)
                        AND state!='published' AND COALESCE(checked_at,'')<CASE WHEN until>? THEN ? ELSE ? END
                        ORDER BY created_at""",
                    s.now(), *(x + "%" for x in UNSURE), s.now(-LATE_S), s.now(-LATE_S), s.now(-LATE_EVERY), s.now(-OLD_EVERY))
    seen = {}
    for r in rows:
        if s.shutting_down():
            return
        url = url_for(r)
        if url and url not in seen:
            try:
                seen[url] = fetch(url), None
            except ValueError as exc:
                seen[url] = None, getattr(exc, "why", None)
        online, why = seen.get(url, (None, None))
        hit, why = contains(r, online[0]) if online else (None, why)
        with s.db.conn.transaction():
            now = release_of(r["line_id"], r["merged_commit"])
            if not now or now["state"] == "published" or now["created_at"] != r["created_at"]:
                continue
            ts = s.now()
            first = now["first_online"] or (online and online[0])
            s.db.run("""UPDATE merge_releases SET checked_at=?,first_online=?,online=COALESCE(?,online)
                        WHERE line_id=? AND merged_commit=?""", ts, first, online and online[0], r["line_id"], r["merged_commit"])
            if hit:
                confirm(now, online[1], ts)
            elif now["state"] == "unconfirmed" and not unsure(now["problem"]):
                continue          # that was certain, and nothing newer is online
            elif hit is None:
                checking(now, GONE if not url else because(UNKNOWN if online else UNREADABLE, why), ts)
            elif now["until"] <= ts:
                retract(now, ts)
                unconfirmed(now, UNCHANGED if online[0] == first else OTHER, ts)
            else:
                checking(now, (None, None), ts)
    return bool(rows)


def checking(r, why, ts):
    """Still open. why: what keeps us from telling, or nothing when it is simply not online yet."""
    if r["state"] == "checking" and (r["problem"], r["problem_en"]) == why:
        return
    retract(r, ts)
    s.db.run("UPDATE merge_releases SET state='checking',problem=?,problem_en=? WHERE line_id=? AND merged_commit=?",
             *why, r["line_id"], r["merged_commit"])


def retract(r, ts):
    """An earlier "not confirmed" no longer holds: its reason goes, and its notice is closed."""
    if r["state"] != "unconfirmed":
        return
    s.db.run("UPDATE merge_jobs SET failure=NULL WHERE line_id=? AND source=? AND failure LIKE ?",
             r["line_id"], r["source"], NOT_CONFIRMED + "%")
    s.db.run("UPDATE merge_requests SET previous_reason=NULL WHERE line_id=? AND previous_reason LIKE ?",
             r["line_id"], NOT_CONFIRMED + "%")
    again.close_notices(r["line_id"], ts, kind="unconfirmed")


def confirm(r, version, ts):
    retract(r, ts)
    s.db.run("""UPDATE merge_releases SET state='published',version=?,confirmed_at=?,problem=NULL,problem_en=NULL
                WHERE line_id=? AND merged_commit=?""", version or None, ts, r["line_id"], r["merged_commit"])
    s.db.event(r["task_id"], "release_confirmed", {"merged_commit": r["merged_commit"], "version": version})
    m = s.db.one("SELECT * FROM merge_requests WHERE line_id=?", r["line_id"])
    if m and m["state"] == "merged" and m["merged_commit"] == r["merged_commit"]:
        s.db.run("UPDATE merge_jobs SET failure=NULL WHERE line_id=? AND source=?", m["line_id"], m["commit_sha"])
        queue.settle(m, "merged", m["note"], m["merged_commit"], True, "系统核对", ts, followup=True, note_en=m["note_en"])
    elif m:      # the conversation went on meanwhile: only the messages of that delivery learn the result
        queue.close_tickets(dict(m, task_id=r["task_id"], state="merged", published=1, awaiting_release=0, note=None,
                                 note_en=None, merged_commit=r["merged_commit"], notice_id=None), ts, followup=True)


def unconfirmed(r, why, ts):
    s.db.run("UPDATE merge_releases SET state='unconfirmed',problem=?,problem_en=? WHERE line_id=? AND merged_commit=?",
             *why, r["line_id"], r["merged_commit"])
    s.db.event(r["task_id"], "release_unconfirmed", {"merged_commit": r["merged_commit"], "reason": why[0]})
    m = s.db.one("SELECT * FROM merge_requests WHERE line_id=?", r["line_id"])
    if m and m["state"] == "merged" and m["merged_commit"] == r["merged_commit"]:
        jobs.failed(m, f"已合并，发布未确认：{why[0]}", notify=False)
        tell(m, "unconfirmed", ("已合并，发布未确认", "Merged, release not confirmed"), why, ts)


def tell(m, kind, title, why, ts, **how):
    """Send the reason only to the people responsible for the next step: the lead, or the administrators."""
    again.alert(m, kind, title[0], ts, again.heading(m, *title), why, **how)


def returned(m, note, note_en, ts):
    """All repairs are used up, or the merge cannot go on."""
    stuck = (note or "").startswith("测试没有跑完")      # merge_fix.sentence(): the lead goes on from here
    if m["return_cause"] in jobs.RETURNS and not stuck:       # the submitter has to change the code. Nobody else is asked to act
        people, vacant = s.project_roles.merge_recipients(m["project"])
        if member := again.person(m["project"], m["submitter_email"]):
            again.notify(m["line_id"], m["project"], member, "returned", again.heading(m, "未能合并，需要修改", "Not merged, changes needed"),
                         (note or "", note_en or note or ""), ts, push=True)
        if vacant or any(p["email"] == m["submitter_email"] for p in people):
            return
        tell(m, "returned", ("合并失败，已退回提交人", "Merge failed, returned to the submitter"),
             (note or "", note_en or note or ""), ts, lead_notice=False)
        return
    title = ("测试没有跑完，请处理", "The tests did not finish, please handle it") if stuck else ("合并失败", "Merge failed")
    tell(m, "returned", title, (note or "", note_en or note or ""), ts,
         lead_notice=stuck or bool(m["auto_state"]) or jobs.policy(m["project"])["mode"] == "auto")


async def loop(scheduler):
    wake = scheduler.db.release_wakeup
    while True:
        generation = wake.snapshot()
        delay = INTERVAL
        try:
            if not await asyncio.to_thread(look):
                delay = 60
        except Exception as exc:
            print("release check:", type(exc).__name__, flush=True)
        await wake.wait(generation, delay)


# ---- what people read ------------------------------------------------------------------------------------------------

HELD = {"said": ("按要求未合并", "Not merged, as requested"),
        "failed": ("未合并：最后一轮未完成", "Not merged: the last turn did not finish"),
        "error": ("未合并：自动合并无法启动，已通知负责人", "Not merged: could not start automatically, the project lead was told")}
WORDS = {"due": ("等待合并", "Waiting to merge"), "sent": ("排队合并", "Queued to merge"),
         "review": ("待负责人确认发布", "Waiting for the project lead to approve the release")}


def verifying(problem, problem_en):
    """Merged, and nobody can tell yet whether it is online: with the reason, without repeating that it is unclear."""
    zh, en = problem.split("：", 1)[-1], (problem_en or problem).split(": ", 1)[-1]
    return f"发布核对中：{zh}", f"Checking the release: {en}"


def published_words(version):
    return ("已发布 " + version, "Released " + version) if version else ("已发布", "Released")


def release_words(r):
    """Where one merge stands on its way online."""
    if r["state"] == "published":
        return published_words(r["version"])
    if r["state"] == "checking":
        return verifying(r["problem"], r["problem_en"]) if r["problem"] else ("发布中", "Releasing")
    return f"已合并，发布未确认：{r['problem']}", f"Merged, release not confirmed: {r['problem_en']}"


def releases_of(rows):
    """(line, merged commit) -> its release record, and task -> the last one of that very turn."""
    lines = json.dumps(list({r["line_id"] for r in rows}))
    found = s.db.all("""SELECT * FROM merge_releases WHERE line_id IN (SELECT value FROM json_each(?))
                        ORDER BY created_at""", lines)
    return {(r["line_id"], r["merged_commit"]): r for r in found}, {r["task_id"]: r for r in found}


def words(m, release=None):
    """-> (texts, whether that is the end of it) for a request that goes on by itself, or None."""
    if release and m["state"] == "merged":
        return release_words(release), release["state"] != "checking"
    if not m["auto_state"]:
        return None
    if m["state"] == "pending":
        if m["auto_state"] == "held":
            return HELD.get(m["auto_note"], HELD["error"]), True
        if m["auto_state"] == "sent":
            line = [r["line_id"] for r in line_up([m["project"]]).get((m["project"], m["repo"]), [])]
            if m["line_id"] in line and (n := line.index(m["line_id"])):
                return (f"排队合并，前面还有 {n} 个", f"Queued to merge, {n} ahead"), False
        return WORDS[m["auto_state"]], m["auto_state"] == "review"
    if m["state"] == "returned":
        en = m["note_en"] or m["note"]
        return ((f"未发布：{m['note']}", f"Not released: {en}") if m["auto_release"]
                else (f"未合并：{m['note']}", f"Not merged: {en}")), True
    return None


def close_text(view, result, lang):
    """The result under the executor's own answer, made when it is read. The stored answer never changes."""
    merge = view or {}
    if not merge.get("settled") or not isinstance(result, dict) or not isinstance(result.get("final_text"), str):
        return result
    text = i18n.say(lang, merge["state_text"], merge["state_text_en"])
    return result | {"final_text": result["final_text"].rstrip() + "\n\n" + i18n.tr(lang, "合并和发布：") + text}


def brief(t):   # i18n-skip: for the executor
    if t.get("internal_job") == "merge":
        return ("合并成功时，" + release_notes.ASK +
                "这段放在末尾的测试对照结果和 MERGE_READY 之前，保留规定的结尾格式。\n\n")
    if (t.get("internal_job") or not t.get("repo") or not t.get("push") or t.get("task_type") not in (None, "", "coding")
            or not automatic({"project": s.task_project(t), "repo": t["repo"]})):
        return ""
    return ("【合并和发布】合并和发布由系统自动完成，不要让用户转交，也不要自己合并或发布。改好、测过、提交即可。"
            "最终回复用中文先写一句改了什么，再逐条写用户能看到的变化。\n" + release_notes.ASK + "\n\n")


def mount(scheduler):
    global s
    s = scheduler
