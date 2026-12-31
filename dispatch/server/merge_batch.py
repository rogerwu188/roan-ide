"""Several waiting merges of one repository go out as one candidate, and its tests run on free slots at the same time.

The first merge order in line leads. In the transaction that leases it, the orders waiting behind it (same repository,
main branch and release steps) join its batch: they stay queued, are never leased themselves, and end with the leader's
report, each with its own result. A leader that is gone frees its members, they are ordinary waiting orders again.

Test orders (JOB) only read: their worker rebuilds the leader's candidate, compares the tree and reports what failed.
Nothing here grants a push. That stays with merge_execution.authorize(), which checks every member again.
"""
import json
import re
from typing import Literal, Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field

from common import merge_tests
from server import merge_execution as jobs, merge_fix, merge_queue as queue

FEATURE = "merge_batch_v1"
ELSEWHERE = "merge_elsewhere_v1"
JOB = "merge_test"
LIMIT = 8            # orders in one candidate
PARTS = 4            # test orders at the same time
PICKUP_S = 12       # a spare slot that went away before it could claim a second copy
DISK_ROOM_MB = 15 * 1024    # a merge goes first to machines with this much free disk
DISK_MIN_MB = 5 * 1024      # and never to one with less than this
PER_PART = 20        # fewer tests than this are not worth another slot
OID = re.compile("[0-9a-f]{40}")
SCHEMA = """
CREATE TABLE IF NOT EXISTS merge_tests(
 task_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, leased_at TEXT NOT NULL, spec TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS merge_tests_job ON merge_tests(job_id);
CREATE TABLE IF NOT EXISTS merge_baselines(
 project TEXT NOT NULL, repo TEXT NOT NULL, commit_sha TEXT NOT NULL, test TEXT NOT NULL, failed INTEGER NOT NULL,
 at TEXT NOT NULL, PRIMARY KEY(project,repo,commit_sha,test));
"""

s = None


class Part(BaseModel):
    jobs: list[str] = Field(min_length=1, max_length=LIMIT)    # whose changes, in the order they are merged
    tree: str = Field(pattern="^[0-9a-f]{40}$")
    tests: dict[str, int] = Field(min_length=1, max_length=400)     # file -> number of tests in it
    compare: bool = True        # failures are compared with main


class Checks(BaseModel):
    action: Literal["known", "start", "status", "withdraw", "landed", "elsewhere"]
    base: str = Field(pattern="^[0-9a-f]{40}$")
    main: str = Field("", max_length=200)
    parts: list[Part] = Field(default_factory=list, max_length=LIMIT)
    watch: list[str] = Field(default_factory=list, max_length=LIMIT)  # original shares of this round
    split: bool = False         # one part: divide its files
    system: str = Field("", max_length=20)      # elsewhere: where these cases could not start
    cases: list[str] = Field(default_factory=list, max_length=200)
    landed: dict[str, dict] = Field(default_factory=dict, max_length=LIMIT)      # job -> how its commit came into main
    failed: list[str] = Field(default_factory=list, max_length=500)
    passed: list[str] = Field(default_factory=list, max_length=500)


# ---- the batch ----------------------------------------------------------------------------------------------------

def alive(tid):
    return bool(tid and s.db.one("SELECT 1 FROM tasks WHERE id=? AND status IN ('leased','running')", tid))


def members(tid):
    return s.db.all("SELECT * FROM merge_jobs WHERE batch=? ORDER BY rowid", tid)


def free(tid):
    """The leader is gone. Whoever has no result waits like before. An order whose push may have arrived stays
    claimed: the next worker first looks whether it is in main."""
    s.db.run("""UPDATE merge_jobs SET claimed=CASE WHEN push_sha IS NULL AND prior_sha IS NULL THEN NULL ELSE claimed END,
                batch=NULL,stage=NULL WHERE batch=?""", tid)
    end_tests(tid)


def joined(t):
    """This queued order is merged by another one right now."""
    row = s.db.one("SELECT batch FROM merge_jobs WHERE job_id=?", t["id"])
    if not row or not row["batch"]:
        return False
    if alive(row["batch"]):
        return True
    free(row["batch"])
    return False


def gather(t, worker, m):
    """The orders that go out together with t, t included, in the order the queue has them."""
    if not s.has_feature(worker or {}, FEATURE) or not (s.merge_auto.automatic(m) or s.merge_auto.url_for(m)):
        return []
    found = [(t, m)]
    for q in s.db.all(f"""SELECT t.* FROM merge_jobs j JOIN tasks t ON t.id=j.job_id
                         JOIN merge_requests m ON m.line_id=j.line_id AND m.commit_sha=j.source
                         WHERE m.project=? AND m.repo=? AND m.state='pending' AND m.fix_task IS NULL AND j.failure IS NULL
                         AND j.claimed IS NULL AND j.batch IS NULL AND j.steps=? AND j.release=? AND t.status='queued'
                         AND t.id!=? AND NOT {s.merge_retry.HOSTS.format('j.')}
                         ORDER BY t.priority,t.created_at,t.rowid""",
                      m["project"], m["repo"], m["steps"], m["release"], t["id"], worker["host"]):
        if s.own_dispatch.active(s.db) and s.own_dispatch.terminal(s.db, q) != worker["host"]:
            continue
        if len(found) >= LIMIT:
            break
        try:
            other = jobs.active(q)
        except HTTPException:
            other = None
        if (other and other["main"] == m["main"] and not jobs.taken(other)
                and not s.merge_auto.open_turn(other["line_id"])):
            found.append((q, other))
    rank = {r["id"]: i for i, r in enumerate(s.db.all(
        "SELECT id FROM tasks WHERE id IN (SELECT value FROM json_each(?)) ORDER BY priority,created_at,rowid",
        json.dumps([q["id"] for q, _ in found])))}
    return sorted(found, key=lambda x: rank[x[0]["id"]])


def claim(t, group):
    ts = s.now()
    for q, m in group:
        if q["id"] != t["id"]:
            s.db.run("UPDATE merge_jobs SET claimed=?,auto_fix=1,stage='merging',rounds=1,batch=? WHERE job_id=?",
                     ts, t["id"], q["id"])
            if m["notice_id"]:
                queue.withdraw_notice(m["notice_id"], ts)
            s.db.event(q["id"], "merge_joined", {"job_id": t["id"]})
    return [{"job": q["id"], "task": m["task_id"], "branch": m["branch"], "commit_sha": m["source"],
             "title": (s.get_task(m["task_id"])["title"] or "")[:200], "message": s.merge_auto.release_message(m)}
            for q, m in group]


def rows(t, ids):
    """The live requests behind these jobs of t's batch. -> ([request], [jobs that must not be merged any more])"""
    good, drop = [], []
    for jid in dict.fromkeys(ids):
        job = s.db.one("SELECT batch,release_started FROM merge_jobs WHERE job_id=?", jid)
        q = s.db.one("SELECT * FROM tasks WHERE id=?", jid)
        ours = job and q and (jid == t["id"] or job["batch"] == t["id"] and q["status"] == "queued")
        try:
            m = jobs.active(q) if ours else None
        except HTTPException:
            m = None
        if m and m["claimed"]:
            good.append(m | {"job_id": jid})
        else:
            drop.append(jid)
    return good, drop


def authorize(t, action, sha, replaces, commits):
    """The same rules as for one order, for each of them. commits: job -> the merge commit that brings it in."""
    good, drop = rows(t, commits)
    if not OID.fullmatch(sha) or not all(OID.fullmatch(c) for c in commits.values()) or not good:
        raise HTTPException(409, {"error_code": "MERGE_GRANT_EXPIRED"})
    if drop:
        if action == "push":
            return {"ok": False, "drop": drop}      # nothing granted: the worker makes the candidate again without them
        raise HTTPException(409, {"error_code": "MERGE_GRANT_EXPIRED"})
    ids = [m["job_id"] for m in good]
    marks = ",".join("?" * len(ids))
    if action == "push" and all(m["push_sha"] in (None, replaces) and not m["release_started"] for m in good):
        s.db.run("UPDATE merge_jobs SET push_sha=NULL WHERE batch=? AND push_sha=?", t["id"], replaces)
        for m in good:
            s.db.run("UPDATE merge_jobs SET push_sha=?,own_sha=? WHERE job_id=?", sha, commits[m["job_id"]], m["job_id"])
        return {"ok": True}
    steps = good[0]["steps"]
    if (action == "release" and steps and jobs.policy(t["project"])["release_steps"] == steps
            and all(m["push_sha"] == sha and m["steps"] == steps and not m["release_started"] for m in good)):
        s.db.run(f"UPDATE merge_jobs SET release_started=? WHERE job_id IN ({marks})", s.now(), *ids)
        end_tests(t["id"])      # the push has arrived: no share can change the verdict any more
        return {"ok": True, "steps": steps}
    raise HTTPException(409, {"error_code": "MERGE_GRANT_EXPIRED"})


SHARED = ("merge_push", "test_evidence", "merge_baseline", "verified_release", "release_error", "merge_rounds", "merge_env")


def finish(t):
    """Each order of the batch gets its own result. Those the leader says nothing about wait again."""
    result = queue._result(t)
    if result.get("merge_errors"):
        result = {**result, "merge_errors": errors(t, result["merge_errors"], result)}
    env = result["merge_env"] = environment(t, result)
    told = result.get("merge_batch")
    told = {x["job"]: x for x in told if isinstance(x, dict) and isinstance(x.get("job"), str)} if isinstance(told, list) else {}
    mine = [t["id"], *(j["job_id"] for j in members(t["id"]))]
    for jid in mine:
        x = told.get(jid)
        q = s.get_task(jid)
        if jid != t["id"]:
            if not x or q["status"] != "queued":
                continue
            q = close(q, x, t["id"])
        jobs.finish_one(q, own(result, dict(x, errors=errors(t, x.get("errors"), result))) if x else result)
    free(t["id"])
    if env:
        merge_fix.environment(env, mine)


def environment(t, result):
    """Tests that could not start on one system and passed on another, as far as the report says so properly."""
    env = result.get("merge_env")
    if (not isinstance(env, dict) or not isinstance(env.get("tests"), list) or not env["tests"]
            or not all(isinstance(n, str) and n for n in env["tests"])
            or not {str(env.get("system")), str(env.get("passed_on"))} <= set(merge_tests.SYSTEMS)):
        return None
    return {k: env[k] for k in ("system", "passed_on")} | {
        "job": str(env.get("job") or ""), "tests": [merge_fix.scrub(n, 400) for n in env["tests"][:200]],
        "errors": errors(t, env.get("errors"), result)}


def own(result, x):
    if x.get("state") == "merged":
        return {k: result[k] for k in SHARED if k in result}
    if x.get("state") == "found":
        return {"merge_found": x.get("found")}
    return {"merge_cause": x.get("cause"), "merge_reason": str(x.get("reason") or "")[:600],
            "merge_error": str(x.get("reason") or "")[:600], "final_text": str(x.get("text") or "")[:3000],
            "merge_errors": x.get("errors")}


def landed(m, sha, leader):
    """A push whose confirmation was lost turned out to be in main. It brought in everything it contained at once, so
    the other orders of that push are done as well, without a turn of their own."""
    for r in s.db.all("""SELECT j.job_id FROM merge_jobs j JOIN merge_requests m ON m.line_id=j.line_id AND m.commit_sha=j.source
                         JOIN tasks t ON t.id=j.job_id WHERE m.project=? AND m.repo=? AND m.state='pending'
                         AND m.fix_task IS NULL AND j.failure IS NULL AND t.status='queued' AND j.release_started IS NULL
                         AND ? IN (j.push_sha,j.prior_sha)""", m["project"], m["repo"], sha):
        q = s.get_task(r["job_id"])
        if q["status"] == "queued":
            q = close(q, {"state": "found"}, leader)
            other = s.db.one("""SELECT m.*,j.main FROM merge_jobs j JOIN merge_requests m ON m.line_id=j.line_id
                                WHERE j.job_id=?""", q["id"])
            jobs.finish_one(q, {"merge_found": {"commit": sha, "how": "ancestor", "source": other["commit_sha"],
                                                "main": other["main"]}})


def leave(t, found):
    """Commits that came into main by another way while this batch was tested. Its members are closed as merged now, the
    leader's own request with its order. The candidate is made anew without them, so all its test orders end."""
    ours, gone, closed = {t["id"], *(j["job_id"] for j in members(t["id"]))}, False, []
    for jid, facts in found.items():
        m = jid in ours and s.db.one("""SELECT m.* FROM merge_jobs j JOIN merge_requests m ON m.line_id=j.line_id
                                        AND m.commit_sha=j.source WHERE j.job_id=?""", jid)
        if not m or facts.get("how") != "ancestor" or not s.merge_landed.reported(m, {"merge_found": facts}):
            continue
        gone = True
        if jid == t["id"]:
            continue
        q = s.get_task(jid)
        if q["status"] == "queued" and m["state"] == "pending":
            jobs.finish_one(close(q, {"state": "found", "found": facts}, t["id"]), {"merge_found": facts})
        if s.get_task(jid)["status"] == "succeeded":
            closed.append(jid)
    if gone:
        end_tests(t["id"], racing=True)
    return {"closed": closed}


def close(q, x, leader):
    ok, ts = x.get("state") in ("merged", "found"), s.now()
    text = f"已和 {leader} 一起合并。" if ok else str(x.get("reason") or "未通过合并或测试校验")[:600]
    if x.get("found"):
        text = "这次改动已经在主分支里，没有再合并。"
    s.db.run("""UPDATE tasks SET status=?,finished_at=?,error_code=?,error_msg=?,result=? WHERE id=? AND status='queued'""",
             "succeeded" if ok else "failed", ts, None if ok else "MERGE_REJECTED", None if ok else text,
             json.dumps({"final_text": text, "merged_by": leader}, ensure_ascii=False), q["id"])
    s.db.event(q["id"], "succeeded" if ok else "failed", {"error_code": None if ok else "MERGE_REJECTED", "job_id": leader})
    s.receipts.finished(s.db, q["id"], ts)
    return s.get_task(q["id"])


def moves(t, code):
    """A merge order whose machine was lost or broke off goes on elsewhere. Not once a release has begun: nobody knows
    how far that came. The next worker first looks whether the push arrived."""
    if t.get("internal_job") != "merge" or code not in ("LEASE_EXPIRED", "NO_PROGRESS", "RUN_TIMEOUT", "WORKER_ERROR",
                                                       "MEM_PRESSURE", "AGENT_SIGTERM"):
        return False
    row = s.db.one("""SELECT j.release_started,j.tries FROM merge_jobs j JOIN merge_requests m ON m.line_id=j.line_id
                      AND m.commit_sha=j.source WHERE j.job_id=? AND m.state='pending'""", t["id"])
    return bool(row and not row["release_started"] and row["tries"] < s.merge_retry.MAX)


def moved(t):
    """After it went back to the queue."""
    free(t["id"])
    s.db.run("UPDATE merge_jobs SET tries=tries+1 WHERE job_id=?", t["id"])
    s.db.run("UPDATE merge_jobs SET claimed=NULL,stage=NULL WHERE job_id=? AND push_sha IS NULL AND prior_sha IS NULL", t["id"])


# ---- tests on other slots --------------------------------------------------------------------------------------------

def known(t, base):
    out = {"failed": [], "passed": []}
    for r in s.db.all("""SELECT test,failed FROM merge_baselines WHERE project=? AND repo=? AND commit_sha=?
                         ORDER BY test LIMIT 1000""", t["project"], s.normalize_repo(t["repo"]), base):
        out["failed" if r["failed"] else "passed"].append(r["test"])
    return out


def remember(t, base, failed, passed):
    """What was seen on this very commit of main. It never changes, so nobody runs it again."""
    if not OID.fullmatch(str(base)):
        return
    for names, bad in ((failed, 1), (passed, 0)):
        for name in names if isinstance(names, list) else []:
            if isinstance(name, str) and 0 < len(name) <= 400:
                s.db.run("INSERT OR IGNORE INTO merge_baselines VALUES(?,?,?,?,?,?)", t["project"],
                         s.normalize_repo(t["repo"]), base, name, bad, s.now())
    s.db.run("DELETE FROM merge_baselines WHERE at<?", s.now(-30 * 86400))


def ready(worker):
    """Rechecked at lease time too. A free slot alone says nothing about memory or a stalled worker."""
    if (not s.has_feature(worker, FEATURE) or not s.has_feature(worker, jobs.FEATURE)
            or worker.get("maintenance_at") or worker.get("status") == "offline" or not s.worker_room(worker)):
        return False
    room = s.host_mem_room(worker["host"])
    return not room or (not room["mem_pressure_high"] and room["mem_available_mb"] >= s.slotmod.MEM_IDLE_MIN_MB
                        and s.mem_fits(room, {"task_type": "coding"}, "standard"))


def disk_room(host, fresh=False):
    """Free disk from the heartbeat, up to what is enough. A machine that reports none counts as having enough."""
    free = s.fixed_admission.disk_free_mib(s, host, fresh)
    return DISK_ROOM_MB if free is None else min(free, DISK_ROOM_MB)


def by_system(task):
    """Merges, their checks and repairs that the system ordered itself, and nobody tied to one machine."""
    return (task.get("created_by") in ("merge-pool", "merge-fix") and not task.get("pin_worker")
            and "_own_host" not in task)


def disk_rank(task, host):
    """To compare machines for this order. The same for every machine when a person sent it."""
    return disk_room(host) if by_system(task) else DISK_ROOM_MB


def disk_low(task, host, fresh=False):
    return by_system(task) and task.get("status") == "queued" and disk_room(host, fresh) < DISK_MIN_MB


def any_disk(task):
    """For the question whether a machine is left at all: one that is only short of disk now is waited for."""
    return dict(task, created_by=None)


def eligible(task, worker):
    if not ready(worker):
        return False
    row = s.db.one("SELECT json_extract(spec,'$.system') system FROM merge_tests WHERE task_id=?", task["id"])
    if row and row["system"] and not other_system(worker, row["system"]):
        return False
    # A second copy on the slow host would compete with the very work it is meant to help.
    return not s.db.one("SELECT 1 FROM merge_tests WHERE task_id=? AND json_extract(spec,'$.avoid')=?",
                        task["id"], worker["host"])


def other_system(worker, system):
    """Able to run single cases again that broke on that system."""
    return s.has_feature(worker, ELSEWHERE) and s.worker_os(worker) in merge_tests.SYSTEMS and s.worker_os(worker) != system


def elsewhere(t, body):
    """These cases could not start on one system. One order for an idle machine with another, or none."""
    good, drop = rows(t, body.parts[0].jobs) if body.parts and body.cases else ([], [])
    hosts = helpers(t, system=body.system) if good and not drop and body.system in merge_tests.SYSTEMS else ()
    if not hosts:
        return {"parts": []}
    part = body.parts[0]
    found = next(s.worker_os(w) for w in s.online_executors() if w["host"] in hosts and other_system(w, body.system))
    spec = dict(base=body.base, main=body.main, tree=part.tree, tests=sorted(part.tests), compare=False,
                members=[{"branch": m["branch"], "commit_sha": m["source"]} for m in good],
                known={"failed": [], "passed": []}, system=body.system, previous=merge_tests.once_more(body.cases, body.system))
    tid = order(t, spec)
    if not tid:
        return {"parts": []}
    s.db.run("UPDATE tasks SET pin_os=? WHERE id=?", found, tid)
    return {"parts": [{"id": tid, "jobs": part.jobs, "tests": spec["tests"], "tree": part.tree, "compare": False}],
            "system": found}


def helpers(t, avoid=None, system=None):
    """Those with enough disk. If there is none, only the one with the most, unless that is too little as well."""
    rooms = {w["host"]: disk_room(w["host"]) for w in s.online_executors()
             if w["host"] not in (t.get("worker_host"), avoid) and ready(w) and not s.repo_denied(t, w)
             and (system is None or other_system(w, system))}
    most = max(rooms.values(), default=0)
    if most < DISK_MIN_MB:
        return set()
    best = [host for host, room in rooms.items() if room == most]
    return set(best if most == DISK_ROOM_MB else best[:1])


def divide(tests, slots=None):
    """Even shares by number of tests, the largest files first. A small set stays in one piece."""
    n = max(1, min(PARTS, slots or PARTS, len(tests), -(-sum(max(1, v) for v in tests.values()) // PER_PART)))
    shares = [{} for _ in range(n)]
    for name, size in sorted(tests.items(), key=lambda x: (-x[1], x[0])):
        min(shares, key=lambda part: sum(max(1, v) for v in part.values()))[name] = size
    return shares


def checks(t, body):
    remember(t, body.base, body.failed, body.passed)
    if body.action == "known":
        return known(t, body.base)
    if body.action == "start":
        return start(t, body)
    if body.action == "elsewhere":
        return elsewhere(t, body)
    if body.action == "landed":
        return leave(t, body.landed)
    rows = {r["id"]: r for r in s.db.all("""SELECT t.*,x.spec FROM merge_tests x JOIN tasks t ON t.id=x.task_id
                WHERE x.job_id=? AND x.leased_at=? ORDER BY x.rowid""", t["id"], t["leased_at"])}
    for r in rows.values():
        r["spec"] = json.loads(r["spec"])
        result = queue._result(r)
        r["part"] = result.get("merge_part") if r["status"] == "succeeded" else None
        if isinstance(r["part"], dict) and r["part"].get("errors"):
            r["part"] = dict(r["part"], errors=errors(r, r["part"]["errors"], result))
        if (r["status"] == "failed" and r["error_code"] == "MERGE_REJECTED" and result.get("merge_cause") == "tests"
                and str(result.get("merge_reason")).startswith(merge_tests.undefined(""))):
            # A newer checker may spot a name the leader missed. Never turn that into an ordinary lost share.
            r["part"] = dict(tree=r["spec"]["tree"], complete=False, problem=result["merge_reason"],
                             passed=0, new=[], open=[], missing=r["spec"]["tests"])
    # Only peers from this invocation of start(), never earlier trees, retries or the copies themselves.
    peers = [r for tid, r in rows.items() if tid in body.watch and not r["spec"].get("original")]
    times = [duration(r) for r in peers if not r["spec"].get("backup") and decided(r)]
    limit = max(merge_tests.SLOW_S, 3 * sum(times) / len(times)) if times else None
    out = []
    for r in peers if body.watch else rows.values():
        if body.action == "withdraw" and r["status"] == "queued" and withdraw_test(r["id"]):
            r["status"] = "cancelled"
        spec = r["spec"]
        if (limit is not None and r["status"] in ("leased", "running") and not spec.get("backup")
                and duration(r) > limit):
            # checks() and leasing share a write transaction: a retry cannot create a third copy.
            copy = None
            if helpers(t, r["worker_host"]):
                copy = order(t, dict(spec, original=r["id"], avoid=r["worker_host"]))
            spec["backup"] = copy or "local"
            s.db.run("UPDATE merge_tests SET spec=? WHERE task_id=?", json.dumps(spec), r["id"])
            if copy:
                rows[copy] = dict(id=copy, status="queued", created_at=s.now(), part=None, spec=spec)
        out.append(verdict(r, rows.get(spec.get("backup"))))
    return {"parts": out}


def duration(r):
    return s.task_times.seconds(r["leased_at"] or r["created_at"], r["finished_at"] or s.now()) or 0


def decided(r):
    return merge_tests.decisive(r["part"], r["spec"].get("tree"))


def verdict(r, copy):
    """Keep the original id. A complete failure wins just as a complete pass does."""
    done = [row for row in (r, copy) if row and decided(row)]
    if done:
        first = min(done, key=lambda row: row["finished_at"])
        if copy and copy["status"] == "queued":
            withdraw_test(copy["id"])
        return dict(id=r["id"], status=first["status"], part=first["part"])
    if copy and (copy["status"] in ("leased", "running")
                 or copy["status"] == "queued" and s.wait_s(copy["created_at"]) < PICKUP_S):
        return dict(id=r["id"], status="running", part=None, race=True)
    if copy and copy["status"] == "queued":
        withdraw_test(copy["id"])
    if r["spec"].get("backup") and r["status"] in ("leased", "running"):
        return dict(id=r["id"], status="local", part=None)
    return dict(id=r["id"], status=r["status"], part=r["part"])


def start(t, body):
    """One order for each share but the first, which the leader runs itself. A share nobody can take is the leader's."""
    parts = [p.model_dump() for p in body.parts]
    slots = 1 + len(helpers(t))
    if body.split and len(parts) == 1:
        parts = [dict(parts[0], tests=share) for share in divide(parts[0]["tests"], slots)]
    seen, out = known(t, body.base), []
    for p in parts:
        good, drop = rows(t, p["jobs"])
        if drop:
            return {"drop": drop}
        p["members"] = [{"branch": m["branch"], "commit_sha": m["source"]} for m in good]
    for i, p in enumerate(parts):
        spec = dict(base=body.base, main=body.main, tree=p["tree"], members=p["members"], tests=sorted(p["tests"]),
                    known=seen if p["compare"] else {"failed": [], "passed": []}, compare=p["compare"])
        out.append({"id": order(t, spec) if 0 < i < slots else None, "jobs": p["jobs"], "tests": spec["tests"], "tree": p["tree"],
                    "compare": p["compare"]})
    return {"parts": out, "known": seen}


def order(t, spec):
    s.db.run("SAVEPOINT merge_test")
    try:
        work, _ = s.create_task(s.TaskIn(
            project=t["project"], repo=t["repo"], base_ref=t["base_ref"], task_type="coding", require_changes=False,
            push=False, no_auto_retry=True, max_attempts=1, created_by="merge-pool", priority=t["priority"],
            title="合并检查 · " + t["title"].removeprefix("合并 · "), prompt=prompt(spec)))
        s.db.run("UPDATE tasks SET internal_job=? WHERE id=?", JOB, work["id"])
        s.db.run("INSERT INTO merge_tests VALUES(?,?,?,?)", work["id"], t["id"], t["leased_at"],
                 json.dumps(spec, ensure_ascii=False))
        return work["id"]
    except Exception as exc:
        s.db.run("ROLLBACK TO merge_test")
        print(f"merge_batch: {t['id']}: {type(exc).__name__}", flush=True)
    finally:
        s.db.run("RELEASE merge_test")


def prompt(spec):   # i18n-skip: for the AI, not a page
    return merge_tests.prompt(spec["tests"], spec["base"], spec["known"], spec["compare"], left=spec.get("previous"))


def withdraw_test(tid):
    """While testing, the leader can take back only a share that nobody has started."""
    return _withdraw("status='queued' AND id IN (SELECT task_id FROM merge_tests WHERE task_id=?)", tid)


def end_tests(tid, racing=False):
    """Leave racing checks to finish naturally, unless told otherwise. Their late results cannot affect the verdict or
    baseline."""
    _withdraw(f"""status IN ('queued','leased','running')
                 AND id IN (SELECT x.task_id FROM merge_tests x JOIN tasks t ON t.id=x.task_id
                            WHERE x.job_id=? AND ({int(racing)} OR t.status='queued' OR
                            (json_extract(x.spec,'$.backup') IS NULL AND json_extract(x.spec,'$.original') IS NULL)))""", tid)


def _withdraw(condition, tid):
    ts = s.now()
    rows = s.db.run(f"""UPDATE tasks SET status='cancelled',finished_at=?,error_code='MERGE_WITHDRAWN',
                        lease_expires_at=NULL WHERE internal_job=? AND {condition} RETURNING id,worker_id""",
                    ts, JOB, tid).fetchall()
    for r in rows:
        s.db.event(r["id"], "cancelled", {"reason": "MERGE_WITHDRAWN", "worker_id": r["worker_id"]})
        s.task_append.close_task(s, r["id"], "这项合并检查已不再需要", ts)
        s.receipts.finished(s.db, r["id"], ts)
    return bool(rows)


def contract(t):
    """For the worker that takes a test order. None: its merge has ended or began anew."""
    row = s.db.one("""SELECT x.spec FROM merge_tests x JOIN tasks j ON j.id=x.job_id AND j.leased_at=x.leased_at
                      WHERE x.task_id=? AND j.status IN ('leased','running')""", t["id"])
    return row and json.loads(row["spec"])


def errors(t, found, result):
    """What failed tests said, and on which machine. Those of another slot already carry its name."""
    env = result.get("test_env")
    here = {"machine": s.machine_label(t["worker_id"]) if t.get("worker_id") else None,
            "python": env.get("python") if isinstance(env, dict) else None}
    found = [x if x.get("machine") else {**here, **{k: v for k, v in x.items() if v}}
             for x in found if isinstance(x, dict)] if isinstance(found, list) else []
    return s.project_board.scrub(merge_tests.cleaned(found))


def tested(t):
    """A share is done. What it saw on main counts for every later one."""
    part = queue._result(t).get("merge_part")
    row = s.db.one("SELECT spec FROM merge_tests WHERE task_id=?", t["id"])
    if t["status"] == "succeeded" and isinstance(part, dict) and row:
        spec = json.loads(row["spec"])
        if not spec.get("backup") and not spec.get("original"):
            remember(t, spec["base"], part.get("main_failed"), part.get("main_passed"))


def mount(scheduler):
    global s
    s = scheduler
