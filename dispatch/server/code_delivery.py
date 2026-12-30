"""Managed code delivery, evaluated inside the lease/completion transaction."""
from common import push_policy
from server import continuation, fail_reasons, task_times


def required(t):
    # NULL belongs to the pre-policy generation. Never change its execution contract.
    return bool(t.get("repo") and t.get("push") and t.get("require_changes"))


def development(t):
    # Historical coding is relevant only to a new caller asking for its delivery.
    return required(t) or bool(t.get("require_changes") is None and t.get("repo") and t.get("push")
                               and t.get("task_type_from") == "given" and t.get("task_type") == "coding")


def fixed_base(value):
    return task_times._sha(value) and len(value) == 40


def repair(t):
    return (required(t) and t.get("continued_from") and t.get("require_parent_delivery") == 0
            and fixed_base(t.get("base_ref")) and not t.get("start_commit")
            # An inherited base replaced at parallel release is not an explicit repair base.
            and (not t.get("parallel_with") or t.get("parallel_base") == t["base_ref"]))


def parent(s, t):
    if t.get("continued_from"):
        p = s.db.one("SELECT * FROM tasks WHERE id=?", t["continued_from"])
        if (p and p["repo"] == t["repo"] and p["session_key"] == t["session_key"]
                and s.task_project(p) == s.task_project(t)):
            return p


def blocked(s, t):
    if not t.get("continued_from") or t.get("parallel_with"):   # started beside its parent: never waits for it again
        return False
    depends = t.get("require_parent_delivery")
    if depends == 0 or (depends is None and not required(t)):
        return False
    p = parent(s, t)
    if not p:
        return True
    if depends is None and not required(p):
        return False
    if p["status"] in s.TERMINAL and not continuation._explicit_delivery(s, t, p):
        return False
    return (p["status"] != "succeeded" or not p["repo"] or not p["push"]
            or failure(s, p | {"require_changes": 1}, continuation.result(p)) is not None)


def can_pass_blocked(s, row):
    """Read-only exception to FIFO. Re-evaluated under the lease write lock."""
    if not row.get("branch_repair") or row.get("status") != "queued":
        return False
    t = row if "require_parent_delivery" in row else s.db.one("SELECT * FROM tasks WHERE id=?", row["id"])
    if (not t or t["kind"] != "run" or not required(t) or t.get("require_parent_delivery") != 0
            or not t.get("continued_from") or t.get("base_ref") != "ar-release"
            or not continuation.authorized(s, t)):
        return False
    earlier = s.db.all("""SELECT * FROM tasks WHERE session_key=? AND id!=? AND
        (status IN ('leased','running') OR (status='queued' AND
         (created_at,rowid)<(SELECT created_at,rowid FROM tasks WHERE id=?)))""",
        t["session_key"], t["id"], t["id"])
    for waiting in earlier:
        if (waiting["status"] != "queued" or waiting["kind"] != "run"
                or not continuation.same_scope(s, t, waiting) or not blocked(s, waiting)
                or continuation.checkpoint(s._json_list(waiting["stops"]))):
            return False
        source = parent(s, waiting)
        if (not source or source["status"] not in s.TERMINAL
                or not continuation.same_scope(s, t, source)):
            return False
    return bool(earlier)


def inherited(s, t):
    p = parent(s, t)
    if p and p["status"] == "queued" and t.get("branch_repair"):
        # A parked dependency has no checkout. Keep the actual source out of new delivery.
        source = parent(s, p)
        if source and continuation.same_scope(s, t, source):
            p = source
    if p:
        r = continuation.result(p)
        if "base_commit" not in r:
            repo = (lease_events(s, p, "started") or [{}])[-1].get("repo")
            if isinstance(repo, dict):
                r["base_commit"] = repo.get("commit")
        for field in ("commit_sha", "base_commit"):
            if task_times._sha(r.get(field)):
                yield r[field].lower()
        if ref := continuation.published(s, p):
            yield ref["commit_sha"].lower()


def lease_events(s, t, kind):
    rows = s.db.all("""SELECT payload FROM events WHERE task_id=? AND kind=?
                      AND id > (SELECT max(id) FROM events WHERE task_id=? AND kind='leased')
                      ORDER BY id""", t["id"], kind, t["id"])
    return [continuation.result({"result": row["payload"]}) for row in rows]


def work_branch(t):
    return f"ar/{t['project'] or 'default'}-{t['id']}"


def clean_start(t, event, worker, ref, base):
    repo = event.get("repo")
    return (isinstance(repo, dict) and repo.get("base_ref") == ref and repo.get("commit") == base
            and event.get("branch") == work_branch(t) and event.get("worker_id") == worker
            and not event.get("resumed") and fixed_base(base))


def current_start(s, t, starts, base, cp):
    lease = s.db.one("""SELECT payload FROM events WHERE task_id=? AND kind='leased'
                        ORDER BY id DESC LIMIT 1""", t["id"])
    data = continuation.result({"result": lease["payload"]}) if lease else {}
    if (not starts or data.get("worker_id") != t["worker_id"] or data.get("attempt") != t["attempt"]
            or data.get("leased_at") != t["leased_at"]):
        return False
    ref = t["base_ref"]
    if cp:
        if cp["commit_sha"] != base or not verified_checkpoint(s, t, cp):
            return False
        ref = base
    return all(clean_start(t, entry, t["worker_id"], ref, base) for entry in starts)


def branches(t, *, checkpoint=False):
    if t["push"] != "1":
        return {t["push"]}
    if t.get("branch_repair"):
        return {work_branch(t)}
    subdir = f"ar/{t['project'] or 'default'}-{t['psession'] or t['id']}"
    if checkpoint and t["project"]:
        return {subdir}
    return {"ar/" + t["id"], subdir}


def follows(t, name, base):
    """`name` is `base`, or where the worker went on when the history of a generated branch was rewritten (-2 ...)."""
    return name == base or (t["push"] == "1" and push_policy.numbered(name, base))


def allowed(t, name, *, checkpoint=False):
    return isinstance(name, str) and any(follows(t, name, base) for base in branches(t, checkpoint=checkpoint))


def valid_push(proof, branch, head):
    return (isinstance(proof, dict) and proof.get("pushed") is True and not proof.get("error")
            and not proof.get("skipped") and proof.get("branch") == branch and proof.get("commit_sha") == head)


def record_checkpoint(db, t, stop, data):
    # Store only identifiers and facts, never arbitrary worker payloads.
    lease = db.one("SELECT id FROM events WHERE task_id=? AND kind='leased' ORDER BY id DESC LIMIT 1", t["id"])
    head = stop["commit_sha"]
    stop["code_changed"] = (data.get("code_changed") is True and task_times.changed_head(data)
                            and data.get("commit_sha") == head and data.get("task_id", t["id"]) == t["id"]
                            and data.get("repo", t["repo"]) == t["repo"])
    if lease and stop["code_changed"]:
        stop.update(source_lease=lease["id"], base_commit=data["base_commit"])
        proof = data.get("push")
        if stop["published"] and isinstance(proof, dict):
            branch = proof.get("branch")
            if (allowed(t, branch, checkpoint=True) and valid_push(proof, branch, head)
                    and (t["push"] != "1" or data.get("branch", branch) == branch)):
                stop["published_branch"] = branch


def checkpoint_events(db, tid, lease):
    """Only evidence from the original lease, bounded by the next one."""
    rows = db.all("""SELECT id,kind,payload FROM events WHERE task_id=? AND id>=?
                       AND id < (SELECT min(id) FROM events WHERE task_id=? AND kind='leased' AND id>?)
                       AND kind IN ('leased','started','push') ORDER BY +id""", tid, lease, tid, lease)
    if not rows or rows[0]["id"] != lease or rows[0]["kind"] != "leased":
        return []
    return rows


def verified_checkpoint(s, t, cp):
    """Recheck the original worker's lease, bounded by the next lease, never the retry's events."""
    lease, branch = cp.get("source_lease"), cp.get("published_branch")
    if type(lease) is not int or not 0 < lease < 2**63:
        return False
    if cp["published"] and cp.get("base_commit") == cp["commit_sha"]:
        # The retry owns the push proof. Only an earlier, independently verified local
        # checkpoint from this holder can establish that the code actually changed.
        prior = continuation.checkpoint([stop for stop in s._json_list(t.get("stops"))
                                         if isinstance(stop, dict) and type(stop.get("source_lease")) is int
                                         and stop["source_lease"] < lease])
        if (not prior or prior["published"] or prior["worker_id"] != cp["worker_id"]
                or prior["commit_sha"] != cp["commit_sha"] or not verified_checkpoint(s, t, prior)):
            return False
    elif (cp.get("code_changed") is not True or not task_times.changed_head(cp)
          or (repair(t) and cp["base_commit"].lower() != t["base_ref"].lower())):
        return False
    if cp["published"] and not allowed(t, branch, checkpoint=True):
        return False
    rows = checkpoint_events(s.db, t["id"], lease)
    started = pushed = False
    for row in rows:
        data = continuation.result({"result": row["payload"]})
        if row["kind"] == "leased":
            if data.get("worker_id") != cp["worker_id"]:
                return False
        elif row["kind"] == "started":
            repo = data.get("repo")
            if t.get("branch_repair") and not clean_start(t, data, cp["worker_id"], t["base_ref"], cp["base_commit"]):
                return False
            if (not isinstance(repo, dict) or repo.get("commit") != cp["base_commit"]
                    or data.get("worker_id", cp["worker_id"]) != cp["worker_id"]
                    or (cp["published"] and t["push"] == "1" and not follows(t, branch, data.get("branch")))):
                return False
            started = True
        elif cp["published"]:
            if not started or not valid_push(data, branch, cp["commit_sha"]):
                return False
            pushed = True
    return started and (pushed or not cp["published"])


def state(s, t):
    """`delivery`: was the code delivered. Only the push and the commit count, never the output files.
    delivered | missing (it was due, or its push went wrong) | None (no code was due, or the order has not ended)."""
    if (t.get("kind") or "run") != "run" or t["status"] not in ("succeeded", "failed") or not t.get("repo") or not t.get("push"):
        return None
    r = continuation.result(t)
    if required(t):
        return "missing" if failure(s, t, r) else "delivered"
    if continuation.published(s, t):
        return "delivered"
    push = r.get("push")
    return "missing" if isinstance(push, dict) and push.get("error") else None


def annotate(s, tasks):
    """`delivery` on list rows, which carry neither the result nor all delivery fields."""
    ended = [t["id"] for t in tasks if t.get("kind") == "run" and t.get("status") in ("succeeded", "failed")]
    if not ended:
        return
    marks = ",".join("?" for _ in ended)
    states, open_rows = {}, []
    for t in s.db.all(f"SELECT id,status,error_code,repo,push,require_changes FROM tasks WHERE id IN ({marks})", *ended):
        if not t["repo"] or not t["push"]:
            continue
        if required(t) and t["status"] == "succeeded":   # settled by failure() when it completed
            states[t["id"]] = "delivered"
        elif required(t) and (t["error_code"] or "").startswith("DELIVERY_"):
            states[t["id"]] = "missing"
        else:
            open_rows.append(t["id"])
    if open_rows:
        marks = ",".join("?" for _ in open_rows)
        for t in s.db.all(f"SELECT * FROM tasks WHERE id IN ({marks})", *open_rows):
            states[t["id"]] = state(s, t)
    for t in tasks:
        if states.get(t["id"]):
            t["delivery"] = states[t["id"]]


def failure(s, t, r):
    if not required(t):
        return
    missing = ("DELIVERY_EVIDENCE_MISSING", "未交付：缺少可核对的起点、提交或推送证据")
    unchanged = ("DELIVERY_NO_CHANGES", "未交付：相对任务起点无新的代码变更提交")
    failed = ("DELIVERY_PUSH_FAILED", "未交付：推送失败或分支、提交与回执不符")
    if cause := fail_reasons.push_cause(r):
        failed = (failed[0], "未交付：推送失败，" + fail_reasons.PUSH_CAUSES[cause][0])
    starts = lease_events(s, t, "started")
    started = starts[-1] if starts else {}
    repo = started.get("repo")
    start = repo.get("commit") if isinstance(repo, dict) else None
    base, head = r.get("base_commit", start), r.get("commit_sha")
    if (not task_times._sha(base) or not task_times._sha(head) or len(base) != len(head)
            or start and start != base or r.get("task_id", t["id"]) != t["id"]
            or r.get("repo", t["repo"]) != t["repo"]):
        return missing
    for entry in starts:
        checkout = entry.get("repo")
        if isinstance(checkout, dict) and checkout.get("commit", base) != base:
            return missing
    old = set(inherited(s, t))
    if task_times._sha(t["base_ref"]):
        old.add(t["base_ref"].lower())
    if t.get("start_commit"):
        old.add(t["start_commit"])
    if head.lower() in old:
        return unchanged
    cp = continuation.checkpoint(s._json_list(t.get("stops")))
    if t.get("branch_repair") and (r.get("base_commit") != base or not follows(t, r.get("branch"), work_branch(t))
                                   or not current_start(s, t, starts, base, cp)):
        return missing
    if repair(t) and base.lower() != t["base_ref"].lower() and not (
            cp and cp["commit_sha"] == base and verified_checkpoint(s, t, cp)):
        return missing
    events = lease_events(s, t, "push")
    push = r.get("push", events[-1] if events else None)
    if isinstance(push, dict) and push.get("checkpoint"):
        return missing
    if head.lower() == base.lower():
        if not cp or cp["commit_sha"] != head:
            return unchanged
        if r.get("base_commit") != base or not verified_checkpoint(s, t, cp):
            return missing
        if cp["published"]:
            branch = cp["published_branch"]
            if t["push"] == "1" and (r.get("branch", branch) != branch or any(
                    not follows(t, branch, x.get("branch", branch)) for x in starts)):
                return failed
            proofs = events + ([r["push"]] if "push" in r else [])
            for proof in proofs:
                if not isinstance(proof, dict) or proof.get("pushed") != proofs[0].get("pushed"):
                    return failed
                if valid_push(proof, branch, head):
                    continue
                if (proof.get("pushed") is not False
                        or proof.get("branch") != branch or proof.get("reason") != "no new commits"
                        or proof.get("error") or proof.get("skipped") or proof.get("commit_sha", head) != head):
                    return failed
            return
    elif "code_changed" in r and r["code_changed"] is not True:
        return unchanged if r["code_changed"] is False else missing
    if t.get("branch_repair") and (r.get("code_changed") is not True and base != head
                                   or not events or "push" not in r):
        return missing
    if not isinstance(push, dict) or not push:
        return missing
    branch = push.get("branch")
    if (not allowed(t, branch) or not valid_push(push, branch, head)
            or any(not valid_push(event, branch, head) for event in events)
            or (t["push"] == "1" and (r.get("branch", branch) != branch or any(
                not follows(t, branch, x.get("branch", branch)) for x in starts)))):
        return failed
