"""Provider refusals on pool jobs. Keep identity and exact input digests, never lease text."""
from fastapi import HTTPException

from common import content_block
from server import entry_access, safety_policy as policy, source_policy

BLOCKED = "服务商已拦截相同内容，1 小时内无法重复提交。请修改内容后重试。"


def previous(s, task_id):
    return s.db.one("""SELECT category,request_id,addition_id FROM safety_events
                       WHERE task_id=? AND action='provider' AND at>? ORDER BY at DESC LIMIT 1""",
                    task_id, s.now(-3600))


def gateway_blocked(s, task_id, leased_at):
    # A duplicate may already have its lease when the first refusal arrives.
    # Check again before forwarding, including the next in-order addition.
    row = s.db.one("""SELECT digest FROM safety_inputs WHERE id=COALESCE(
                          (SELECT id FROM task_additions WHERE task_id=? AND state='received'
                           AND received_leased_at=? ORDER BY seq LIMIT 1), ?)""", task_id, leased_at, task_id)
    return policy.replay(s, row["digest"]) if row else previous(s, task_id)


def input_of(s, task, addition=None):
    item = addition or task
    saved = s.db.one("SELECT * FROM safety_inputs WHERE id=?", item["id"])
    if saved:
        return saved
    # A task already queued at upgrade, a rerun or a switch of task type.
    method = {"scheduled": "automation", "mcp": "mcp", "admin": "web"}.get(task.get("source"), "program")
    return dict(digest=policy.content_digest(policy.user_messages(item["prompt"])), access_method=method,
                request_id=item["id"], external=False)


def rerun(s, user, task):
    """No newly authored text. Retain the original fingerprint even for a packaged conversation."""
    data = input_of(s, task)
    key = policy.principal(s, user, "api")
    rid = entry_access.task_request()
    if row := policy.replay(s, data["digest"]):
        denied = policy.Refusal(rid, row["category"], "safety_provider")
        raise HTTPException(400, {"error_code": denied.code, "error_msg": denied.member_message()})
    return user | {"_safety": policy.CheckedInput.from_key(key, data["digest"], rid)}


def repeated(s, task):
    if task.get("internal_job"):
        return False
    return policy.replay(s, input_of(s, task)["digest"])


def refused(s, task_id, category, *, channel=None, model=None, leased_at=None):
    """The gateway and /complete may report the same refusal. Commit only once."""
    db = s.db
    with db.conn.transaction():
        task = db.one("SELECT * FROM tasks WHERE id=?", task_id)
        if (not task or task["internal_job"] or task["kind"] not in ("run", "media")
                or leased_at and task["leased_at"] != leased_at):
            return
        # Additions are consumed in order. Never put a pending addition (or a
        # previous, successful turn) on the site-wide deny list.
        addition = db.one("""SELECT id,prompt FROM task_additions WHERE task_id=? AND state='received'
                             AND received_leased_at=? ORDER BY seq LIMIT 1""", task_id, task["leased_at"])
        if (old := previous(s, task_id)) and old["addition_id"] == (addition and addition["id"]):
            return old["request_id"]
        data = input_of(s, task, addition)
        if not addition and not data.get("key_id"):
            # A pre-upgrade task may have access history but no safety_inputs.
            # An addition or an idempotent replay is not proof of its origin.
            visits = db.all("""SELECT request_id,access_method FROM entry_access
                               WHERE task_id=? AND mode='task' AND request_id IS NOT NULL AND at>=? LIMIT 2""",
                            task_id, db.conn.display_since or "")
            if len(visits) == 1:
                data.update(request_id=visits[0]["request_id"],
                            access_method=entry_access.canonical_method(visits[0]["access_method"]))
        worker, host = task["worker_id"], task["worker_host"]
        machine = account = None
        if worker:
            num = s.machine_row(host)["num"]
            machine = f"{num}#" if num is not None else "unnumbered"
            lease = db.one("""SELECT l.account FROM token_leases l JOIN events e ON l.event_id=e.id
                              WHERE e.task_id=? AND e.kind='leased' ORDER BY e.id DESC LIMIT 1""", task_id)
            account = (lease or {}).get("account") or "subscription"
        cid = source_policy.split(task["source_id"] or "")[2]
        if channel:
            cid, account = channel["id"], channel["name"]
        elif cid:
            account = task["source_name"] or cid
        member = data.get("member_id") or task["submitter_member_id"]
        kid = data.get("key_id") or "member:" + (task["client_key_id"] or member or s.ADMIN_KEY_ID)
        key = dict(id=kid, name=task["submitter"] or kid,
                   access_method=data["access_method"], member=not data["external"], member_id=member,
                   task_id=task_id, addition_id=addition and addition["id"], adapter=task["adapter"],
                   worker_id=worker, machine=machine, account=account, channel_id=cid)
        policy.record(s, key, "task", data["request_id"], model or task["task_model"], category,
                      policy.PROVIDER_RULE, "provider", digest=data["digest"],
                      origin=account if cid else content_block.service(task["adapter"])[1])
        db.run("""UPDATE entry_access SET blocked='provider', error=?
                  WHERE task_id=? AND request_id=?""", content_block.CODE, task_id, data["request_id"])
        return data["request_id"]
