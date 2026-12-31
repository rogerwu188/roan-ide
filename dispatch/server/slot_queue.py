"""Bounded, read-only explanations for the existing slots snapshot."""
from collections import defaultdict

from server import queue_view, site_plan

MAX_RUNS = 500
ACTIVE = ("queued", "leased", "running")


def _dur(sec, english=False):
    if sec is None:
        return ""
    sec = max(0, int(sec))
    if english:
        if sec < 60:
            return f"{sec}s"
        if sec < 3600:
            return f"{sec // 60}m" + (f"{sec % 60:02d}s" if sec % 60 else "")
        return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"
    if sec < 60:
        return f"{sec} 秒"
    if sec < 3600:
        return f"{sec // 60} 分" + (f"{sec % 60} 秒" if sec % 60 else "")
    return f"{sec // 3600} 小时" + (f"{(sec % 3600) // 60} 分" if (sec % 3600) // 60 else "")


def _waiting_entry(s, t, project, pred_id, pred, labels):
    started = (pred or {}).get("started_at") or (pred or {}).get("leased_at")
    elapsed = s.wait_s(started or (pred or {}).get("queued_at") or (pred or {}).get("created_at"))
    worker_id = (pred or {}).get("worker_id")
    label = labels.get(worker_id) if worker_id else None
    status = (pred or {}).get("status")
    if label:
        message = f"等待 {pred_id} 完成（{label} 已运行 {_dur(elapsed)}）"
        message_en = f"Waiting for {pred_id} to finish (running on {label} for {_dur(elapsed, True)})"
    elif status == "queued":
        message = f"等待 {pred_id} 完成（尚未分配机器）"
        message_en = f"Waiting for {pred_id} to finish (not assigned a machine yet)"
    else:
        message = f"等待 {pred_id} 完成"
        message_en = f"Waiting for {pred_id} to finish"
    return {
        "id": t["id"], "title": t.get("title") or t["id"], "project": project,
        "queued_at": t.get("queued_at") or t.get("created_at"),
        "wait_s": s.wait_s(t.get("queued_at") or t.get("created_at")),
        "predecessor_id": pred_id, "predecessor_title": (pred or {}).get("title"),
        "predecessor_status": status, "predecessor_worker_id": worker_id,
        "predecessor_worker_label": label, "predecessor_started_at": started,
        "predecessor_elapsed_s": elapsed, "message": message, "message_en": message_en,
    }


def _blocked_entry(s, t, project, pred_id, pred, labels):
    worker_id = (pred or {}).get("worker_id")
    return {
        "id": t["id"], "title": t.get("title") or t["id"], "project": project,
        "queued_at": t.get("queued_at") or t.get("created_at"),
        "wait_s": s.wait_s(t.get("queued_at") or t.get("created_at")),
        "predecessor_id": pred_id, "predecessor_title": (pred or {}).get("title"),
        "predecessor_status": (pred or {}).get("status"),
        "predecessor_error_code": (pred or {}).get("error_code"),
        "predecessor_error_msg": (pred or {}).get("error_msg"),
        "predecessor_worker_id": worker_id,
        "predecessor_worker_label": labels.get(worker_id) if worker_id else None,
        "message": f"前序任务 {pred_id} 未交付代码，无法继续",
        "message_en": f"Previous order {pred_id} delivered no code; this order cannot continue",
    }


def _merge_entry(s, t, project, wait):
    return {
        "id": t["id"], "title": t.get("title") or t["id"], "project": project,
        "queued_at": t.get("queued_at") or t.get("created_at"),
        "wait_s": s.wait_s(t.get("queued_at") or t.get("created_at")),
        "ahead": wait["ahead"], "current_task_id": wait["current_task_id"],
        "message": wait["text"], "message_en": wait["text_en"],
    }


def summarize(s, allow, seen, projects, split=None):
    """Queue explanations for the orders actually waiting for a slot.

    Waiting for one's own previous order (still running) is reported separately and is not part of
    the queue number or its timer. Neither is a merge that waits for the merges ahead of it. A previous order
    that ended without delivering code is actionable.
    `split`, when given, receives waiting_merge / waiting_previous / blocked_previous / queue_count / queue_oldest.
    """
    count = sum(q["n"] for q in seen)
    if split is not None:
        split.update(waiting_merge=[], waiting_previous=[], blocked_previous=[], queue_count=count, queue_oldest=None)
    if not count:
        return []
    # Never extrapolate from a page or mislabel the rest of a large queue.
    if count > MAX_RUNS:
        return None
    scope = s.p_sql(allow) if allow is not None else "1"
    args = allow or []
    rows = s.db.all(f"""SELECT id, kind, status, project, created_at, queued_at, session_key, psession,
        continued_from, parallel_with, parallel_base, parallel_worker, worker_id, started_at, leased_at, first_lease_at,
        finished_at, error_code, error_msg, pin_worker, pin_source, prefer_worker, pin_os, pool_actor, adapter,
        adapter_auto, adapter_from_project, adapter_inherited, policy_items, policy_plan, policy_overridden,
        policy_version, policy_scope, repo, push, needs, allow_dispatch_tools, internal_job, controller_job,
        branch_repair, id IN local_snapshot_tasks AS local_snapshot, workspace_spec, workspace_result, checkout_paths, checkout_only, when_busy, base_ref_from, base_ref, require_parent_delivery,
        require_changes, client_key_id, submitter_email, submitter_member_id, submitter, created_by, source,
        task_model, task_effort, title, prompt, resource_class, resource_class_from, task_type, stops,
        {s.HAS_ATTACH_SQL} n_attach
        FROM tasks WHERE kind='run' AND status='queued' AND {scope}
        ORDER BY COALESCE(queued_at,created_at), rowid LIMIT ?""", *args, MAX_RUNS + 1)
    # A lease or submission between reads must not produce contradictory totals.
    if len(rows) != count:
        return None
    facts = queue_view.views(s, rows, summary=True)
    pred_ids = set()
    for t in rows:
        if t.get("continued_from"):
            pred_ids.add(t["continued_from"])
        if facts[t["id"]]["queue_reason"] == "session_busy":
            if pred := s.continuation.blocking_turn(s, t):
                pred_ids.add(pred)
    parents = {}
    if pred_ids:
        ids = sorted(pred_ids)
        for i in range(0, len(ids), 200):
            chunk = ids[i:i + 200]
            marks = ",".join("?" * len(chunk))
            for p in s.db.all(f"""SELECT id,title,status,worker_id,started_at,leased_at,queued_at,created_at,
                                  error_code,error_msg FROM tasks WHERE id IN ({marks})""", *chunk):
                parents[p["id"]] = p
    labels = s.worker_labels()
    for r in s.db.all("SELECT w.id, w.host, m.num FROM workers w LEFT JOIN machines m ON m.host=w.host"):
        labels.setdefault(r["id"], (f'{r["num"]}#机' if r["num"] is not None else r["host"]))
    groups = {}
    by_project = defaultdict(dict)
    counts = defaultdict(lambda: {"queued": 0, "merge": 0, "waiting": 0, "blocked": 0, "oldest": None})
    quota_heads = set()
    merges, waiting, blocked = [], [], []
    queue_oldest = None
    for t in rows:
        project = s.task_project(t)
        key = (project, t["session_key"])
        fact = facts[t["id"]]
        code = fact["queue_reason"]
        if code == "merge_wait":
            merges.append(_merge_entry(s, t, project, fact["merge_wait"]))
            counts[project]["merge"] += 1
            continue
        if code == "session_busy":
            pred_id = s.continuation.blocking_turn(s, t) or t.get("continued_from")
            waiting.append(_waiting_entry(s, t, project, pred_id, parents.get(pred_id), labels))
            counts[project]["waiting"] += 1
            continue
        if code == "parent_not_delivered":
            pred_id = t.get("continued_from")
            pred = parents.get(pred_id)
            if pred and pred.get("status") in ACTIVE:
                waiting.append(_waiting_entry(s, t, project, pred_id, pred, labels))
                counts[project]["waiting"] += 1
            else:
                blocked.append(_blocked_entry(s, t, project, pred_id, pred, labels))
                counts[project]["blocked"] += 1
            continue
        detail = "handoff_" + fact["handoff"] if fact.get("handoff") else fact.get("executor_fault")
        if code == "adapter_quota_exhausted" and fact["bound"] and t["session_key"]:
            detail = "session_quota"
            quota_heads.add(key)
        stamp = t.get("queued_at") or t.get("created_at")
        counts[project]["queued"] += 1
        if counts[project]["oldest"] is None or stamp < counts[project]["oldest"]:
            counts[project]["oldest"] = stamp
        if queue_oldest is None or stamp < queue_oldest:
            queue_oldest = stamp
        # Oldest first, so the first occurrence gives each group's longest wait.
        for index in (groups, by_project[project]):
            if (code, detail) not in index:
                index[code, detail] = dict(queue_reason=code, detail=detail, count=0,
                                           longest_wait_s=s.wait_s(stamp))
                if code in site_plan.REASONS:
                    zh, en = site_plan.words(code, s.db)
                    index[code, detail].update(label=zh, label_en=en)
                if not detail and fact.get("memory"):
                    index[code, detail]["memory"] = fact["memory"]
            elif index[code, detail].get("memory") != fact.get("memory"):
                # A shared queue heading must never promise one machine's time for unrelated tasks.
                index[code, detail].pop("memory", None)
            group = index[code, detail]
            group["count"] += 1
            at = fact.get("quota_recovery_at")
            if at:
                group["quota_recovery_at"] = min(at, group.get("quota_recovery_at", at))
    for p in projects:
        c = counts.get(p["name"]) or {"queued": 0, "merge": 0, "waiting": 0, "blocked": 0, "oldest": None}
        p["queued"] = c["queued"]
        p["waiting_merge"] = c["merge"]
        p["waiting_previous"] = c["waiting"]
        p["blocked_previous"] = c["blocked"]
        p["longest_wait_s"] = s.wait_s(c["oldest"]) if c["oldest"] else None
        p["queue_reasons"] = list(by_project[p["name"]].values())
    if split is not None:
        split.update(waiting_merge=merges, waiting_previous=waiting, blocked_previous=blocked,
                     queue_count=sum(c["queued"] for c in counts.values()),
                     queue_oldest=queue_oldest)
    return list(groups.values())
