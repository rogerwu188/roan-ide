"""A request nobody handled for a week leaves the approver's list. It is kept, with its branch, under 「已过期」.

Only what waits for a decision expires: a request being merged, repaired or released has somebody working on it. And
only after somebody looked for it in the main branch, because one that is in there is merged, not expired. The patrol
goes on looking at expired ones. 「重新合并」 is a new decision for the same commit, 「关闭」 only puts it away.
"""
import json

from server import merge_execution as jobs, merge_queue as queue, merge_resume as again

DAYS = 7
LOOK_S = 600        # the first look at main may need this long. After that a repository nobody can read is no excuse
SHOWN = 50
NOTE = f"超过 {DAYS} 天没有处理，代码也没有进入主分支"
NOTE_EN = f"Not handled for {DAYS} days, and the code is not in the main branch"
UNSEEN = "超过 7 天没有处理，主分支暂时无法核对"
UNSEEN_EN = "Not handled for 7 days. The main branch could not be checked"

s = None


def waiting_since(m):
    """The last time a person did something about it."""
    return max(filter(None, (m["finished_at"], m["asked_at"], m["approved_at"])))


def sweep():
    old = s.now(-DAYS * 86400)
    lines = [r["line_id"] for r in s.db.all("""SELECT line_id FROM merge_requests WHERE finished_at<? AND fix_task IS NULL
                AND (main_checked_at IS NOT NULL OR main_tried_at<?)
                AND (state='pending' OR state='returned' AND resolved_by='算力池')""", old, s.now(-LOOK_S))]
    for i in range(0, len(lines), 200):
        if s.shutting_down():
            return
        with s.db.conn.transaction():
            rows = s.merge_approval.records("m.line_id IN (SELECT value FROM json_each(?))", json.dumps(lines[i:i + 200]))
            for m in rows.values():
                if s.merge_approval.waits(m) and waiting_since(m) < old:
                    expire(m)


def expire(m):
    ts = s.now()
    zh, en = (NOTE, NOTE_EN) if m["main_checked_at"] else (UNSEEN, UNSEEN_EN)
    row = s.db.one("SELECT * FROM merge_requests WHERE line_id=?", m["line_id"])
    if row["notice_id"]:
        queue.withdraw_notice(row["notice_id"], ts)
    if (j := jobs.job(row)) and not j["claimed"]:
        jobs.cancel_waiting(row, ts)
    queue.settle(row, "void", zh, None, False, "系统", ts, note_en=en, expired=True)
    s.db.event(row["task_id"], "merge_expired", {"commit_sha": row["commit_sha"], "note": zh})
    if member := again.person(row["project"], row["submitter_email"]):
        again.notify(row["line_id"], row["project"], member, "expired", again.heading(row, "合并请求已过期", "Merge request expired"),
                     (f"{row['task_id']} {zh}，已移到「已过期」。代码分支仍保留：{row['branch']}。"
                      f"仍需要合并时，请重新发送「请合并 {row['task_id']}」。",
                      f"{row['task_id']}: {en}. It was moved to Expired. The branch is kept: {row['branch']}. "
                      f"If it is still needed, send “请合并 {row['task_id']}” again."), ts)


def reopen(row):
    """Somebody wants it after all. Its last result stays readable as the reason of the previous attempt."""
    s.db.run("""UPDATE merge_requests SET state='pending',expired_at=NULL,resolved_by=NULL,resolved_at=NULL,note=NULL,note_en=NULL,
                updated_at=? WHERE line_id=? AND expired_at IS NOT NULL""", s.now(), row["line_id"])
    again.close_notices(row["line_id"], s.now(), "expired")


def close(m, name, ts):
    """Put away for good. The branch and the order stay."""
    s.db.run("""UPDATE merge_requests SET expired_at=NULL,resolved_by=?,resolved_at=?,updated_at=?,note='已关闭，分支保留',
                note_en='Closed, the branch is kept' WHERE line_id=?""", name, ts, ts, m["line_id"])


def mount(scheduler):
    global s
    s = scheduler
