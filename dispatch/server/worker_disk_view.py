"""Read-only checkout diagnostics for list_workers. Never used by lease selection."""
import sqlite3
import time
from datetime import datetime, timezone

from common import config
from server import continuation

SAMPLE = 16
READ_ERRORS = (sqlite3.Error, ValueError, TypeError, KeyError, OverflowError)


def _sample(s, caller, project):
    scope = s.scope_of(project)
    if not scope or len(scope) != 1:
        return []
    where, args = "", []
    if caller.get("client_id"):
        where, args = " AND client_key_id=?", [caller["client_id"]]
    elif s.assigned_user(caller):
        if not caller.get("email"):
            return []
        clause, args = s.member_tasks_sql(caller["email"])
        where = " AND " + clause
    paths = ", checkout_paths" if hasattr(s, "needs_paths") else ""
    rows = s.db.all(f"""SELECT id, kind, status, project, repo, push, adapter, session_key, psession,
                              pin_worker, pool_actor, stops, client_key_id{paths}
                       FROM tasks WHERE kind='run' AND status='queued'
                       AND repo IS NOT NULL AND repo!='' AND COALESCE(project,'default')=?"""
                    + where + " ORDER BY priority,created_at LIMIT ?", *scope, *args, SAMPLE)
    targets = []
    for row in rows:
        task = continuation.project(s, row)
        if task.get("_blocked") or not s.needs_prep(task):
            continue
        session = s.session_row(task) or {}
        if session.get("closed_at") or session.get("disabled_at"):
            continue
        targets.append((task, session.get("worker_id")))
    return targets


def _capacity(s, disk, w, at, snapshot):
    host = w["host"]
    if disk is None:
        # Before DISK-ADMIT is installed only the physical heartbeat is known.
        m = w["machine"]
        if not m.get("reported_at"):
            return {}
        seen = datetime.strptime(m["reported_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
        mb = m.get("disk_free_mb")
        if type(mb) is not int or mb < 0 or not 0 <= at - seen.timestamp() <= 180:
            return {}
        return {"free_bytes": mb << 20}
    free, seen = disk.free_bytes(s, host, at)
    if type(free) is not int or free < 0 or seen > s.now():
        return {}
    cached = disk.cache_state(s, host, at)
    snapshot[host] = (cached, free, seen)
    reserved = disk.reserved_bytes(s, host, seen, at, cached or set())
    snapshot[host, "reserved"] = reserved
    return dict(free_bytes=free, reserved_bytes=reserved, available_bytes=free - reserved)


def _diagnose(s, disk, w, targets, at, snapshot, view):
    host = w["host"]
    if not targets or w["status"] != "online" or w.get("maintenance") or not s.has_feature(w, "prep"):
        return
    # Pool policy and denial reads must not grow with workers × sampled tasks.
    policy = s.pool_policy(host)
    repos = {s.normalize_repo(t["repo"]) for t, _ in targets}
    denied = {r["repo"] for r in s.db.all(
        f"SELECT repo FROM repo_denials WHERE worker_id=? AND expires_at>? AND repo IN ({','.join('?' * len(repos))})",
        w["id"], s.now(), *repos)}
    for task, bound in targets:
        if any(wid and wid != w["id"] for wid in (bound, task.get("pin_worker"), task.get("_holder"))):
            continue
        if task.get("checkout_paths") and not s.has_feature(w, "checkout_paths"):
            continue
        if task.get("adapter") and task["adapter"] not in w["adapters"]:
            continue
        if not task.get("pin_worker") and w["machine"].get("lease_paused"):
            continue
        explicit = bool(task.get("pin_worker") or task.get("psession"))
        if not s.pool_allowed(policy, task.get("pool_actor"), explicit) or s.normalize_repo(task["repo"]) in denied:
            continue
        block = disk.check(s, task, w, at, snapshot=snapshot)
        if not block:
            # check returns None both on a fit and on unknown data. Only label
            # a fit with a known estimate, and continue looking for a shortfall.
            cached = snapshot[host][0]
            if cached is not None and view["status"] == "unknown" and disk.applies(s, task, w) == "full":
                estimate = disk.estimate(s, task, host, at, cached, sparse=s.has_feature(w, "checkout_paths"),
                                         snapshot=snapshot)
                need = estimate["need_bytes"]
                if need is not None and need <= view["available_bytes"]:
                    view.update(status="sample_fits", need_bytes=need)
            continue
        if block.get("write_full"):
            continue
        need, room = block["need_bytes"], block["available_bytes"]
        if type(need) is int and type(room) is int and need > room:
            # A task-specific local reservation may exceed the server estimate.
            view.update(status="disk_low", need_bytes=need, shortfall_bytes=need - room,
                        available_bytes=room, reserved_bytes=view["free_bytes"] - room)
            return


def attach(s, workers, caller, project):
    if not (caller.get("role") == "admin" or s.assigned_user(caller)
            or (caller.get("client_id") and caller.get("kind") == "submitter")):
        return
    if s.allowed_projects(caller) == []:
        return
    disk = getattr(s, "disk_admission", None)
    at, snapshot, capacities, targets = time.time(), {}, {}, None
    for w in workers:
        if w["status"] == "revoked" or not w["machine"].get("can_pin"):
            continue
        view = w["checkout_disk"] = dict(status="unknown", free_bytes=None, reserved_bytes=None,
                                         available_bytes=None, warning_2gib=None, warning_10gib=None)
        host = w["host"]
        try:
            if host not in capacities:
                capacities[host] = {}
                capacities[host] = _capacity(s, disk, w, at, snapshot)
            view.update(capacities[host])
            if view["free_bytes"] is None:
                continue
            view["warning_2gib"] = view["free_bytes"] < (config.DISK_DEFAULT_GIB << 30)
            view["warning_10gib"] = view["warning_2gib"]  # legacy clients, same single threshold
            if disk is not None:
                if targets is None:
                    targets = []
                    targets = _sample(s, caller, project)
                _diagnose(s, disk, w, targets, at, snapshot, view)
        except READ_ERRORS:
            # Missing readings or an incomplete migration must not break the listing.
            continue
