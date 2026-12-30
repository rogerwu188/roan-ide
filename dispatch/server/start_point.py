"""Where a continuation's code starts: the commit its parent delivered.

Without an explicit base_ref the start is the nearest delivered commit up the continue_from chain, settled in the
lease transaction (a parent may still be running when the continuation is submitted) and sent as the lease's
base_ref. So it holds for every worker, machine and executor. tasks.base_ref keeps the declared base. The start is
in start_from (the order that delivered it) and start_commit. An explicit base_ref is never touched.

`python -m server.start_point --db FILE` lists recent continuations that did not start there. Read only."""
import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from server import base_refs, code_delivery, continuation, inbox_base

UNAVAILABLE = "PARENT_COMMIT_UNAVAILABLE"
EVENT = "start_mismatch"


def delivered(s, t):
    """{branch, commit_sha} an ended order really pushed, or None."""
    if t["status"] not in ("succeeded", "failed") or not t.get("repo") or not t.get("push"):
        return None
    r = continuation.result(t)
    push = r.get("push")
    if (t["status"] == "succeeded" and (t.get("error_code") or "").startswith("DELIVERY_")
            or r.get("task_id", t["id"]) != t["id"] or r.get("repo", t["repo"]) != t["repo"]
            or isinstance(push, dict) and (push.get("skipped") or push.get("lease_lost") or push.get("checkpoint"))):
        return None
    # A success was settled by the same check when it completed.
    late = continuation.round_published(s, t)
    if t["status"] == "failed" and code_delivery.required(t) and code_delivery.failure(s, t, r):
        return late
    ref = continuation.published(s, t) or late
    cp = continuation.checkpoint(s._json_list(t.get("stops")))
    if (not ref and t["status"] == "succeeded" and cp and cp["published"]
            and cp["commit_sha"] == r.get("commit_sha") == r.get("base_commit")):
        # Pushed before an interruption (limit_checkpoint matched the push event), nothing to add afterwards.
        ref = {"branch": cp.get("published_branch"), "commit_sha": cp["commit_sha"]}
    if not ref:   # a named session pushes ar/<project>-<session>
        push, sha = r.get("push"), r.get("commit_sha")
        if (isinstance(push, dict) and code_delivery.allowed(t, push.get("branch"))
                and code_delivery.valid_push(push, push["branch"], sha)):
            ref = {"branch": push["branch"], "commit_sha": sha}
    if ref and code_delivery.fixed_base(ref["commit_sha"]):
        # A final receipt must not contradict the worker's push events for that lease.
        # Published checkpoints and round branches have separate receipts.
        if not late and not (cp and cp["published"] and cp["commit_sha"] == ref["commit_sha"]):
            for event in code_delivery.lease_events(s, t, "push"):
                if (event.get("lease_lost") or event.get("checkpoint")
                        or not code_delivery.valid_push(event, ref["branch"], ref["commit_sha"])):
                    return None
        return {"branch": ref["branch"], "commit_sha": ref["commit_sha"].lower()}
    return None


def inherits(t):
    return bool((t.get("kind") or "run") == "run" and t.get("continued_from") and t.get("repo")
                and t.get("base_ref_from") != "explicit" and not t.get("branch_repair")
                and not t.get("parallel_with"))


def nearest(s, t):
    """{task, commit, branch} of the closest delivery up the chain, within the same project and repository."""
    cursor, seen = t.get("continued_from"), {t["id"]}
    while cursor and cursor not in seen:
        seen.add(cursor)
        p = s.db.one("SELECT * FROM tasks WHERE id=?", cursor)
        if (not p or s.task_project(p) != s.task_project(t) or (p.get("repo") or "") != (t.get("repo") or "")):
            return None
        if not t.get("psession") and (continuation.identity(t) != continuation.identity(p)
                or t.get("submitter_member_id") != p.get("submitter_member_id")):
            return None
        if (ref := delivered(s, p)) and inbox_base.has_code(s, p, ref["commit_sha"]):
            return {"task": p["id"], "commit": ref["commit_sha"], "branch": ref["branch"]}
        cursor = p.get("continued_from")
    return None


def settle(s, t):
    """In the lease transaction: the start of this order, kept for its retries. None: its own base_ref."""
    if not inherits(t):
        return None
    if t.get("start_commit"):
        start = {"task": t["start_from"], "commit": t["start_commit"]}
    else:
        found = nearest(s, t)
        if not found:
            return None
        start = {"task": found["task"], "commit": found["commit"]}
    s.db.run("UPDATE tasks SET start_from=?, start_commit=?, start_warning=NULL WHERE id=?",
             start["task"], start["commit"], t["id"])
    return start


def note(t, start):
    text = f"从父任务 {start['task']} 的提交 {start['commit'][:10]} 开始"
    if start["task"] != t.get("continued_from"):
        text += f"（直接父任务 {t['continued_from']} 未交付代码）"
    return text


def annotate(s, t):
    """start_note in the task detail. A queued order shows it once its parent has ended."""
    if t.get("start_commit"):
        t["start_note"] = note(t, {"task": t["start_from"], "commit": t["start_commit"]})
    elif t.get("status") == "queued" and inherits(t):
        p = s.db.one("SELECT status FROM tasks WHERE id=?", t["continued_from"])
        if p and p["status"] in s.TERMINAL and (start := nearest(s, t)):
            t["start_note"] = note(t, start)


def descends(s, t, commit, start):
    """Do the receipts show that commit was made on top of start? Only recorded base -> head steps count."""
    bases = {}

    def step(head, base):
        if code_delivery.fixed_base(head) and code_delivery.fixed_base(base) and head.lower() != base.lower():
            bases.setdefault(head.lower(), set()).add(base.lower())

    rows = s.db.all("SELECT id,result,stops FROM tasks WHERE id=? OR (session_key=? AND kind='run')",
                    t["id"], t.get("session_key"))
    for row in rows:
        r = continuation.result(row)
        step(r.get("commit_sha"), r.get("base_commit"))
        for stop in s._json_list(row["stops"]):
            if isinstance(stop, dict) and stop.get("commit_sha"):
                step(stop["commit_sha"], stop.get("base_commit"))
                for e in s.db.all("SELECT payload FROM events WHERE task_id=? AND kind='started'", row["id"]):
                    repo = continuation.result({"result": e["payload"]}).get("repo")
                    if isinstance(repo, dict):
                        step(stop["commit_sha"], repo.get("commit"))
    todo, seen = [commit.lower()], set()
    while todo:
        sha = todo.pop()
        if sha == start.lower():
            return True
        if sha not in seen:
            seen.add(sha)
            todo.extend(bases.get(sha, ()))
    return False


def on_started(s, t, events, ts):
    """A worker without its own check may have started somewhere else: say so. The run is not stopped."""
    start = t.get("start_commit")
    if not start:
        return
    for e in events:
        if e.get("kind") != "started":
            continue
        payload = e.get("payload") if isinstance(e.get("payload"), dict) else {}
        repo = payload.get("repo") if isinstance(payload.get("repo"), dict) else {}
        head, check = repo.get("commit"), payload.get("start_check")
        if code_delivery.fixed_base(head) and (
                head.lower() == start or check == {"commit": start, "contained": True}
                or descends(s, t, head, start)):
            continue
        actual = f"实际检出 {head[:10]}" if isinstance(head, str) and head else "未上报检出的提交"
        text = f"工位{actual}，无法确认是否包含父任务 {t['start_from']} 的提交 {start[:10]}。请核对任务结果。"
        if s.db.one("""SELECT 1 FROM events WHERE task_id=? AND kind=? AND id >
                       (SELECT max(id) FROM events WHERE task_id=? AND kind='leased')""", t["id"], EVENT, t["id"]):
            continue
        s.db.run("UPDATE tasks SET start_warning=? WHERE id=?", text, t["id"])
        s.db.event(t["id"], EVENT, {"text": text, "parent": t["start_from"], "expected": start, "actual": head})
        s.receipts.write(s.db, t, ts, EVENT, {"message": text, "parent": t["start_from"], "expected": start,
                                              "actual": head, "worker": t["worker_id"]})


def unavailable(s, t, code, message):
    """A checkout that could not get the parent's commit, in the words of this rule. Works for older workers."""
    cp = continuation.checkpoint(s._json_list(t.get("stops")))
    if code != "BASE_REF_NOT_FOUND" or not t.get("start_commit") or (cp and cp["published"]):
        return code, message
    return UNAVAILABLE, (f"无法获取父任务 {t['start_from']} 的提交 {t['start_commit']}，任务未从旧起点启动。"
                         f"{message or ''}")[:2000]


# ---- read-only check of past continuations

def contains(mirror, commit, head):
    """True / False from a local repository, None when it cannot tell (an object missing, shallow history)."""
    if commit == head:
        return True
    for sha in (commit, head):
        if (base_refs._git(mirror, "cat-file", "-t", sha) or "").strip() != "commit":
            return None
    if base_refs._git(mirror, "merge-base", "--is-ancestor", commit, head) is not None:
        return True
    shallow = (base_refs._git(mirror, "rev-parse", "--is-shallow-repository") or "").strip()
    # _git has no exit code. A failed walk must not read as "not contained".
    if shallow != "false" or base_refs._git(mirror, "rev-list", "--count", commit, head) is None:
        return None
    return False


def audit(s, since, mirror=None):
    """Continuations leased since `since` whose start is not shown to contain the parent's delivery. Only SELECTs.
    verdict: missing (it does not) | unknown (the records cannot tell; `why` names what is absent)."""
    out = []
    for t in s.db.all("""SELECT * FROM tasks WHERE kind='run' AND continued_from IS NOT NULL AND repo IS NOT NULL
                         AND coalesce(leased_at,started_at)>=? ORDER BY created_at,rowid""", since):
        if t.get("parallel_with"):  # a later parent delivery was never part of this checkout
            continue
        found = nearest(s, t)
        if not found:
            continue
        want, r = found["commit"], continuation.result(t)
        starts = [continuation.result({"result": e["payload"]}) for e in s.db.all(
            "SELECT payload FROM events WHERE task_id=? AND kind='started' ORDER BY id", t["id"])]
        heads = [e["repo"].get("commit") if isinstance(e.get("repo"), dict) else None for e in starts]
        heads = heads or ([r["base_commit"]] if r.get("base_commit") else [])
        verdict, why, actual = "ok", None, None
        if not heads:
            verdict, why = "unknown", "缺少开始回执和 base_commit"
        for head, event in zip(heads, starts or [{}]):
            if not code_delivery.fixed_base(head):
                state, reason = "unknown", "开始回执未记录检出的提交"
            elif (head.lower() == want or event.get("start_check") == {"commit": want, "contained": True}
                    or descends(s, t, head, want)):
                continue
            else:
                known = contains(mirror, want, head.lower()) if mirror else None
                if known:
                    continue
                # An ancestor of the delivery other than itself cannot contain it.
                if known is False or descends(s, t, want, head):
                    state, reason = "missing", None
                else:
                    state, reason = "unknown", "回执未记录与父任务提交的先后关系，请使用完整仓库历史核对。"
            if verdict != "missing":
                verdict, why, actual = state, reason, head
        if verdict == "ok":
            continue
        head = r.get("commit_sha")
        out.append({"task": t["id"], "parent": t["continued_from"], "status": t["status"], "verdict": verdict,
                    "why": why, "delivered_by": found["task"], "parent_commit": want, "start": actual,
                    "base_ref": t["base_ref"], "explicit_base": t.get("base_ref_from") == "explicit",
                    "commit": head, "worker_id": t["worker_id"], "leased_at": t["leased_at"],
                    # Its delivery may still have the parent's work, e.g. merged by the executor itself.
                    "commit_contains_parent": (contains(mirror, want, head.lower()) if mirror and
                                               code_delivery.fixed_base(head) else None)})
    return out


def reader(path):
    """What the check needs of the server, on a connection that cannot write. server.app is not imported: it
    would migrate the database."""
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=1")

    def rows(sql, *args):
        return [dict(r) for r in conn.execute(sql, args)]

    def json_list(text):
        try:
            value = json.loads(text) if text else []
        except ValueError:
            return []
        return value if isinstance(value, list) else []

    return SimpleNamespace(
        db=SimpleNamespace(all=rows, one=lambda sql, *args: next(iter(rows(sql, *args)), None), conn=conn),
        _json_list=json_list, normalize_repo=lambda repo: repo, task_project=lambda t: t.get("project") or "default", code_delivery=code_delivery,
        TERMINAL=("succeeded", "failed", "cancelled"))


def main(argv=None):
    p = argparse.ArgumentParser(description="列出起点未包含父任务交付提交的后续任务（只读）")
    p.add_argument("--db", required=True)
    p.add_argument("--days", type=float, default=3)
    p.add_argument("--mirror", help="用于核对提交顺序的本地完整仓库历史（可选）")
    args = p.parse_args(argv)
    since = (datetime.now(timezone.utc) - timedelta(days=args.days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    s = reader(args.db)
    try:
        found = audit(s, since, Path(args.mirror) if args.mirror else None)
    finally:
        s.db.conn.close()
    for row in found:
        print(json.dumps(row, ensure_ascii=False))
    print(f"{len(found)} 张续单需要核对", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
