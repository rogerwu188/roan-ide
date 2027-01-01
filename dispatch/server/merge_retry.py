"""A merge that failed because of the machine says nothing about the delivery: it is tried again on another one.

A full disk, a lost or restarted terminal, a time limit or a broken network. Such an attempt costs no approval and
nobody is asked to agree again. After MAX more attempts, or when no other machine has room, the request comes back to
the approver with the reason and the number of attempts. Never after a release has begun: nobody knows how far it came.
"""
import re

from fastapi import HTTPException

from server import merge_batch, merge_execution as jobs, prep_disk

MAX = 3        # attempts after the first one
OFFLINE = {"LEASE_EXPIRED", "WORKER_STOPPING", "WORKER_UPGRADE", "AGENT_SIGTERM", "MEM_PRESSURE", "WORKER_ERROR"}
TIMEOUT = {"RUN_TIMEOUT", "NO_PROGRESS", "PREP_TIMEOUT"}
NETWORK = {"REPO_FETCH_FAILED", "REPO_UNREACHABLE", "REPO_CHECKOUT_FAILED"}
_NETWORK = re.compile(r"网络(?:连接)?(?:中断|错误|异常|不通|超时)|could not resolve host|connection (?:reset|refused|timed out)"  # i18n-skip
                      r"|network is unreachable|unable to access .{0,200}(?:timed out|resolve|connect)"
                      r"|early EOF|the remote end hung up", re.I)
_CODE = re.compile(r"\b([A-Z][A-Z_]{4,})\b")
WORDS = {"disk": ("磁盘空间不足", "The disk of the terminal was full"),
         "offline": ("终端离线或中断", "The terminal went offline or was interrupted"),
         "timeout": ("运行超时", "The merge ran out of time"),
         "network": ("网络中断", "The network connection was lost")}
HOSTS = "instr(char(10)||COALESCE({}avoid_host,'')||char(10),char(10)||?||char(10))"     # one host per line

s = None


def kind(t, result=None):
    """disk | offline | timeout | network, or None: the merge itself was refused, or a person stopped it."""
    if t["status"] != "failed":
        return None
    result, code, text = result or {}, t["error_code"] or "", t["error_msg"] or ""
    refused = code == "MERGE_REJECTED"
    if refused:        # the merge was tried. Only a full disk is certain not to be about the code
        if result.get("merge_cause") in ("tests", "conflict", "commit", "grant"):
            return None
        text = " ".join(str(result.get(k) or "") for k in ("merge_reason", "merge_error")) or text
    if code == "NEEDS_CONFIRM":      # the order's own code is inside the message
        code = next((c for c in _CODE.findall(text) if c in OFFLINE | TIMEOUT | NETWORK | prep_disk._DISK_CODES), "")
    if code in prep_disk._DISK_CODES or prep_disk._DISK.search(text):
        return "disk"
    if refused:
        return None
    for name, codes in (("offline", OFFLINE), ("timeout", TIMEOUT), ("network", NETWORK)):
        if code in codes:
            return name
    return "network" if _NETWORK.search(text) else None


def host_of(t):
    return t["worker_host"] or (s.db.one("SELECT host FROM workers WHERE id=?", t["worker_id"]) or {}).get("host")


def avoided(row):
    return [h for h in (row.get("avoid_host") or "").split("\n") if h]


def room(m, column, work, why):
    """Is there a machine left for this order? Where only the network or a restart was in the way, the same one will do."""
    left = [w for w in s.online_executors() if s.has_feature(w, jobs.FEATURE)]
    if any(s.eligible(merge_batch.any_disk(work), w) for w in left):
        return True
    if why == "disk":
        return False
    s.db.run(f"UPDATE merge_jobs SET avoid_host=NULL WHERE {column}=?", work["id"])
    return True


class _NoRoom(Exception):
    pass


def again(m, t, result=None):
    """The merge order t of request m broke off. -> None: not because of the machine. True: it runs again.
    A dict: it does not, and this is what the approver reads."""
    why, j = kind(t, result), jobs.job(m)
    if not why or not j or j["job_id"] != t["id"] or j["release_started"]:
        return None
    if j["tries"] < MAX:
        hosts = list(dict.fromkeys([*avoided(j), host_of(t)]))
        try:
            with s.db.conn.savepoint():
                jid = jobs.dispatch(m, bool(j["release"]), elsewhere=[h for h in hosts if h])
                if not room(m, "job_id", s.get_task(jid), why):
                    raise _NoRoom
                s.db.event(m["task_id"], "merge_moved", {"job_id": jid, "reason": why, "try": j["tries"] + 1})
            return True
        except _NoRoom:
            pass
        except HTTPException as exc:
            print(f"merge_retry: {m['task_id']}: {exc.status_code}", flush=True)
    return {"kind": why, "count": j["tries"] + 1}


def sentence(end, reason):
    zh, en = WORDS[end["kind"]]
    n = end["count"]
    return (f"{zh}，没有合并。系统已尝试 {n} 次。{reason}".strip(),
            f"{en}, nothing was merged. Attempts: {n}. {reason}".strip())


# A slow checkout can move only while the worker still owes us a launch request.
# Never infer this from "running" (set before preparation finishes) or from the
# absence of output (the executor may be live and its timing report in flight).
PREPARE_S = 10 * 60
START = "merge_start_v1"


def preparing(t):
    """Project the lease as available to another host, without releasing it."""
    return dict(t, _move_from=t["worker_host"], status="queued", adapter=None, policy_selected=None, policy_attempts=None,
                worker_id=None, lease_expires_at=None, last_heartbeat_at=None, last_lease_renew_at=None,
                stage=None, last_output_at=None, source_id=None, source_name=None, source_why=None)


def slow():
    """Only leases negotiated with a worker that checks before launch. A poll that
    cannot take the order leaves it with its owner, even after the deadline."""
    return [dict(id=t["id"], project=t["project"], priority=t["priority"], created_at=t["created_at"],
                 queued_at=t["queued_at"], pin_worker=None, pin_source=None, prefer_worker=None, pin_os=t["pin_os"],
                 internal_job="merge", private_ok=False, _move=preparing(t)) for t in s.db.all(f"""
        SELECT tasks.*, 0 AS local_snapshot FROM tasks INDEXED BY preparing_merges
        WHERE internal_job='merge' AND status IN ('leased','running') AND merge_preparing IS NOT NULL
        AND leased_at<=? AND pin_worker IS NULL AND adapter_auto=1 AND NOT ({s.lease_evidence.STARTED})
        ORDER BY priority,created_at,rowid""", s.now(-PREPARE_S))]


def candidates(queue, moves):
    return sorted([*moves, *queue], key=lambda t: (t["priority"], t["created_at"])) if moves else queue


def can_move(t, offer, host):
    """Recheck under the same writer lock as the launch grant and the replacement lease."""
    return (t["status"] in s.ACTIVE and t["internal_job"] == "merge" and t["merge_preparing"] == offer["merge_preparing"]
            and t["leased_at"] == offer["leased_at"] and t["leased_at"] <= s.now(-PREPARE_S)
            and t["worker_host"] != host and not s.own_dispatch.active(s.db)
            and s.db.one("""SELECT 1 FROM merge_jobs WHERE job_id=? AND claimed IS NOT NULL AND batch IS NULL
                            AND push_sha IS NULL AND release_started IS NULL""", t["id"]))


def move(t, worker):
    message = f"{s.machine_label(t['worker_id'])} 领单 10 分钟仍在准备代码，已改由 {s.machine_label(worker)} 接收"
    s.redispatch(t, "MERGE_PREP_SLOW", message, host=t["worker_host"], unstarted_lease=t["merge_preparing"])
    return s.get_task(t["id"])


def start(t, lease):
    """Exactly one of launch and transfer may consume this lease's permission."""
    if not lease or not s.db.run("UPDATE tasks SET merge_preparing=NULL WHERE id=? AND merge_preparing=?",
                                 t["id"], lease).rowcount:
        raise HTTPException(409, {"error_code": "INVALID_MERGE_LEASE"})
    return {"ok": True, "lease": lease}


def mount(scheduler):
    global s
    s = scheduler
