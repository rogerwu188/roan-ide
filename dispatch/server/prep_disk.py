"""Checkout space is a preference. Only a failed preparation rules out a host for this order."""
import json
import re

from server import parsed, preflight

CODE = "PREP_DISK_FULL"
# Older workers pass Git / OS errors through with the failing operation's code.
_DISK_CODES = {CODE, "ENOSPC", "EDQUOT", "PREP_ENOSPC", "PREP_EDQUOT", "DISK_FULL",
               "DISK_QUOTA_EXCEEDED", "ATTACHMENT_DISK_FULL"}
_DISK = re.compile(r"\b(?:PREP_DISK_FULL|ENOSPC|EDQUOT|no space left on device|disk quota exceeded|errno 28)\b"
                   r"|磁盘(?:空间或配额不足|空间不足|配额不足|配额已用完|已满|写满)|超出磁盘配额|设备上没有空间", re.I)


def tried(task, host):
    stops = task.get("stops")
    if not stops or isinstance(stops, str) and CODE not in stops:
        return False
    if isinstance(stops, str):
        stops = parsed.shared(stops)
    return any(isinstance(x, dict) and x.get("reason") == CODE and x.get("host") == host for x in stops)


def before_launch(s, t, body):
    code = body.error_code or ""
    if code not in _DISK_CODES:
        if code not in ("", "WORKER_ERROR", "WORKTREE_FAILED", "BASE_REF_NOT_FOUND") and not code.startswith(
                ("PREP_", "REPO_", "CHECKOUT_", "ATTACHMENT_")):
            return False
        if not _DISK.search(body.error_msg or ""):
            return False
    return preflight.unstarted(s, t, body)


class _Exhausted(Exception):
    pass


def retry(s, task, body):
    """Called inside /complete. Return None for ordinary terminal settlement."""
    if s.own_dispatch.active(s.db) and not task.get("no_auto_retry"):
        return s.redispatch(task, CODE, s.own_dispatch.text("own_disk"), host=task["worker_host"])
    pin = task["pin_worker"]
    if pin and (task.get("pin_strict") or task.get("pin_source") != "system" and s.pin_release.strict_default(task)):
        return None
    if s.continuation.local_only(s, task):
        return None
    if task.get("internal_job") in ("merge", "merge_release"):
        return None     # counted and moved by merge_retry.py, so that an approver reads one number
    host = task.get("worker_host") or (s.accounting_host(body.worker_id) or {}).get("host")
    if not host:
        return None
    who = s.machine_label(body.worker_id)
    try:
        # Project the real queued row: session ownership, slot counts, automatic
        # adapters and inherited pins can all change on return. An exhausted
        # order publishes no intermediate retry or receipt.
        with s.db.conn.savepoint():
            result = s.redispatch(task, CODE, f"{who} 磁盘空间不足，等待改派", host=host)
            queued = s.get_task(task["id"])
            with s.heavy_poll_scope(fresh=True):
                candidate = s.merge_batch.any_disk(s.continuation.project(s, queued))
                if not any(s.pin_release.can_take(s, candidate, w) for w in s.online_executors()
                           if not tried(candidate, w["host"])):
                    raise _Exhausted
            return result
    except _Exhausted:
        labels = [x["worker_label"] for x in s._json_list(task["stops"])
                  if isinstance(x, dict) and x.get("reason") == CODE]
        machines = "、".join([*labels, who])
        body.error_code = CODE
        body.error_msg = f"所有可用机器的磁盘空间均不足，已尝试 {machines}"
        return None


def moved(source, label, worker):
    dest = label.split("机")[0] if label and "#" in label else worker
    return f"{source} 磁盘空间不足，已改由 {dest} 执行"


def annotate(task):
    stops = task["stops"]
    if not stops:
        return
    for i in reversed(range(len(stops))):
        stop = stops[i]
        if isinstance(stop, dict) and stop.get("reason") == CODE:
            dest = stops[i + 1] if i + 1 < len(stops) else task
            if isinstance(dest, dict) and dest.get("worker_id"):
                task["machine_change_note"] = moved(stop["worker_label"], dest.get("worker_label"), dest["worker_id"])
            return


def _sizes(s, project):
    # Existing workers report up to ten directory sizes per project. A finished
    # directory can include build outputs, so use the smallest matching sample
    # and never turn the estimate into a hard reservation.
    rows = s.db.all("""SELECT t.repo,t.checkout_paths,t.checkout_only,
                              min(json_extract(d.value,'$.bytes')) AS size
                       FROM storage_latest m CROSS JOIN json_each(m.report, ?) d
                       CROSS JOIN tasks t ON t.id=json_extract(d.value,'$.name') AND t.worker_host=m.host
                       WHERE m.sampled_at>=? AND t.status='succeeded' AND t.repo IS NOT NULL
                         AND COALESCE(t.project,'default')=? AND json_extract(d.value,'$.bytes')>0
                       GROUP BY t.repo,t.checkout_paths,t.checkout_only""",
                    f'$."{project}".top', s.now(-7 * 86400), project)
    return {(r["repo"], r["checkout_paths"], r["checkout_only"]): r["size"] for r in rows}


def estimate(s, task):
    repo = task.get("repo") or ""
    if not repo or repo.startswith(("/", "~", "file:")) or task.get("pin_worker") or task.get("_holder"):
        return None
    project = s.task_project(task)
    sizes = s.poll_read("checkout_sizes", project, lambda: _sizes(s, project))
    # Cold start, in MiB: restricted tree, default sparse tree, or extra paths.
    default = 64 if task.get("checkout_only") else 512 if task.get("checkout_paths") else 256
    paths, only = (task.get(k) for k in ("checkout_paths", "checkout_only"))
    if isinstance(paths, list):
        paths = json.dumps(paths)
    if isinstance(only, list):
        only = json.dumps(only)
    return sizes.get((repo, paths, only), default << 20)


def _free(s, host):
    return s.poll_read("checkout_free", host, lambda: s.fixed_admission.disk_free_mib(s, host, False))


def short(s, host, need):
    return need is not None and (free := _free(s, host)) is not None and (free << 20) < need


def prefer_handoff(s, transfer):
    wid = transfer["_origin"]
    if not transfer.get("repo") or not any(k != wid and n for k, n in s.polling.copy().items()):
        return False
    owner = s.poll_read("checkout_owner", wid, lambda: s.accounting_host(wid))
    if not owner or _free(s, owner["host"]) is None:
        return False
    need = estimate(s, transfer)
    full, room = short(s, owner["host"], need), s.merge_batch.disk_rank(transfer, owner["host"])
    if not full and room >= s.merge_batch.DISK_ROOM_MB:
        return False
    return any(w["host"] != owner["host"] and s.idle_polls(w["id"]) and not short(s, w["host"], need)
               and (full or s.merge_batch.disk_rank(transfer, w["host"]) > room)
               and s.pin_release.can_take(s, transfer, w) and s.available_poller(w, transfer)
               for w in s.lease_inventory())
