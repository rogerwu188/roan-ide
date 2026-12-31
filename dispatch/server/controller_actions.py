"""Closed set of controller operations. Only called after checking the seat under the writer lock."""
from common import dispatch_tools
from server import controller_brief as brief, controller_safety, merge_execution, merge_queue
from server.controller_brief import error, require

FIELDS = {
    "list_tasks": {"status", "limit"},
    "get_task_status": {"task_id"},
    "get_task_result": {"task_id"},
    "list_merge_requests": set(),
    "submit_task": {"prompt", "title", "adapter", "task_type", "priority", "continue_from", "idempotency_key"},
    "append_task": {"task_id", "prompt", "idempotency_key"},
    "send_ticket": {"target", "title", "prompt", "idempotency_key"},
    "request_merge_release": {"task_id", "target", "expected_commit", "idempotency_key"},
    "resolve_merge_request": {"task_id", "expected_commit", "state", "note", "merged_commit", "published"},
}
SUBMISSIONS = {"submit_task", "append_task", "send_ticket", "request_merge_release"}


def arguments(body, automatic=False):
    action, args = body.get("action"), body.get("arguments", {})
    require(isinstance(action, str) and isinstance(args, dict))
    if action not in FIELDS or not args.keys() <= FIELDS[action]:
        raise error(403, "CONTROLLER_SCOPE")
    for key, value in args.items():
        expected = int if key in ("limit", "priority") else bool if key == "published" else str
        require(type(value) is expected, key)
        if isinstance(value, str) and dispatch_tools.TOKEN.search(value):
            raise error(403, "CONTROLLER_SCOPE")
    if action in ("submit_task", "append_task", "send_ticket"):
        require(args.get("prompt", "").strip(), "prompt")
    if automatic:
        controller_safety.guard(action, args)
    return action, args


def target(s, user, project, member, tid):
    require(tid, "task_id")
    if not brief.tasks(s, user, project, member, "id=?", [tid]):
        raise error(404, "CONTROLLER_TASK")
    return s.get_task(tid, user)


def describe(s, user, project, member, rows):
    items = [dict(task_id=t["id"], title=brief.clean(s, t["title"]), kind=t["kind"],
                  created_at=t["created_at"], finished_at=t["finished_at"]) for t in rows]
    return brief.progress(s, user, project, member, items)


def action(s, user, project, member, body):
    name, args = arguments(body, user.get("auto_controller"))
    if name == "list_merge_requests":
        return {"items": brief.merges(s, project)}
    if name == "list_tasks":
        limit = args.get("limit", 50)
        require(1 <= limit <= 100, "limit")
        states = args.get("status", "").split(",") if args.get("status") else []
        rows = brief.tasks(s, user, project, member, "status IN (SELECT value FROM json_each(?))" if states else "1",
                           [brief.encode(states)] if states else [], limit)
        return {"tasks": describe(s, user, project, member, rows)}

    if name in ("resolve_merge_request", "request_merge_release"):
        if merge_execution.policy(project)["mode"] != "auto":
            raise error(403, "CONTROLLER_AUTO_REQUIRED")
        target(s, user, project, member, args.get("task_id"))
        merge = s.db.one("""SELECT * FROM merge_requests WHERE project=? AND task_id=? AND commit_sha=?""",
                         project, args["task_id"], args.get("expected_commit"))
        if not merge:
            raise error(409, "CONTROLLER_TASK")
        if name == "resolve_merge_request":
            require(args.get("state") in ("merged", "returned", "void"), "state")
            result = merge_queue.op_resolve(user, **args)
            return dict(ok=result["ok"], changed=result["changed"], state=result["item"]["state"])
        require(merge["state"] == "pending" and args.get("target"), "target")
        ticket = s.TaskIn(project=project, kind="inbox", target=args["target"], source="mcp",
                          prompt=f"请合并并发布 {args['task_id']}", release_requested=True,
                          idempotency_key=args.get("idempotency_key"))
        result = s.op_submit(ticket, user)
        if user.get("dispatch_parent") and result["created"]:
            # Normal pool children never link. Only this sequence-checked request may do so.
            merge_queue.link_inbox(s.get_task(result["id"], user), user, None, True)
        if not s.db.one("""SELECT 1 FROM merge_inbox_links WHERE ticket_id=? AND line_id=?
                         AND requested_commit=? AND release_requested=1""",
                        result["id"], merge["line_id"], merge["commit_sha"]):
            raise error(409, "CONTROLLER_TASK")
        return summary(result)

    if name in ("get_task_status", "get_task_result", "append_task"):
        row = target(s, user, project, member, args.get("task_id"))
        if name == "append_task":
            if user.get("auto_controller") and (row["dispatch_parent"] != user["dispatch_parent"]
                                                  or not row["subscription_only"]):
                raise error(403, "CONTROLLER_SCOPE")
            if row["allow_dispatch_tools"] or row["internal_job"]:
                raise error(403, "CONTROLLER_SCOPE")
            out = s.op_append(row["id"], s.AppendIn(prompt=args["prompt"],
                              idempotency_key=args.get("idempotency_key")), user)
            return dict(task_id=row["id"], addition_id=out["addition"]["id"], created=out["created"])
        item = describe(s, user, project, member, [row])[0]
        if name == "get_task_result":
            result = s.op_result(row["id"]).get("result") or {}
            text = (result.get("final_text") or result.get("receipt")) if isinstance(result, dict) else None
            item["final_text"] = brief.clean(s, text, 8000) if isinstance(text, str) else None
        return item

    if name == "send_ticket":
        # An ordinary reference to a task is fine. Reject and roll back the entire
        # submission if the existing inbox parser actually links a merge request.
        automatic = merge_execution.policy(project)["mode"] == "auto"
        text = args.get("title", "") + "\n" + args["prompt"]
        if not automatic and (s.merge_auto.GO.search(text) or (
                merge_queue.RELEASE.search(text) and not merge_queue.NO_RELEASE.search(text))):
            raise error(403, "CONTROLLER_AUTO_REQUIRED")
        task = s.TaskIn(project=project, source="mcp", kind="inbox", **args)
        result = s.op_submit(task, user)
        if not automatic and s.db.one("SELECT 1 FROM merge_inbox_links WHERE ticket_id=?", result["id"]):
            raise error(403, "CONTROLLER_AUTO_REQUIRED")
        return summary(result)
    elif name == "submit_task":
        if args.get("continue_from"):
            parent = target(s, user, project, member, args["continue_from"])
            if parent["allow_dispatch_tools"] or parent["internal_job"] or parent["kind"] != "run":
                raise error(403, "CONTROLLER_SCOPE")
        task = s.TaskIn(project=project, source="mcp", **args)
        if user.get("auto_controller") and s.order_type(task, None, None) not in ("coding", "other"):
            raise error(403, "CONTROLLER_SCOPE")
    else:
        raise error(403, "CONTROLLER_SCOPE")
    return summary(s.op_submit(task, user))


def summary(result):
    return {k: result[k] for k in ("id", "status", "created")}
