"""POST /w/tasks/{id}/append, action "poll": is there something new for this order? Each running order asks about once a
second, and the answer is nearly always no. That answer needs one read and no transaction. Everything else (a message
is waiting, the lease or a permission has ended, any error) goes on to the ordinary endpoint with the same request."""
import json

from starlette.responses import Response

MAX = 16 << 10
NOTHING = b'{"open":true,"items":[]}'
# The same conditions as owned_task and task_append.worker_action.
QUIET = """SELECT t.id,t.project,t.client_key_id,t.submitter_email,t.submitter_member_id
  FROM tasks t JOIN task_append_state a ON a.task_id=t.id
  WHERE t.id=?1 AND t.kind='run' AND t.status IN ('leased','running') AND t.worker_id=?2 AND t.attempt=?3 AND t.leased_at=?4
    AND t.lease_expires_at>?5 AND a.enabled AND a.open
    AND a.lease_worker=?2 AND a.lease_attempt=?3 AND a.lease_leased_at=?4
    AND a.opened_worker=?2 AND a.opened_attempt=?3 AND a.opened_leased_at=?4
    AND NOT (a.sealed_at IS NOT NULL AND a.sealed_worker IS ?2 AND a.sealed_attempt IS ?3 AND a.sealed_leased_at IS ?4)
    AND NOT EXISTS(SELECT 1 FROM task_additions WHERE task_id=?1 AND state IN ('pending','received'))"""


def nothing_new(s, tid, data, token):
    """True: this worker's own live order, all permissions as before, no message. False: not certain."""
    wid, attempt, leased_at = data.get("worker_id"), data.get("attempt"), data.get("leased_at")
    if not (isinstance(wid, str) and type(attempt) is int and isinstance(leased_at, str) and leased_at
            and abs(attempt) < 2**63 and data.get("action") == "poll" and s.worker_known(wid, token)):
        return False
    t = s.db.one(QUIET, tid, wid, attempt, leased_at, s.now())
    if not t or not s.db.fact(("append", *t.values()), lambda: s.task_append.still_authorized(s, t)):
        return False
    s.worker_requests[wid] = s.now()
    return True


class QuietPolls:
    """Innermost middleware: the site's gates and records around it apply as to every request."""
    def __init__(self, app, scheduler):
        self.app, self.s = app, scheduler

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        parts = scope["path"].split("/")
        if len(parts) != 5 or parts[1] != "w" or parts[2] != "tasks" or parts[4] != "append" or not parts[3]:
            return await self.app(scope, receive, send)
        read, body = [], b""
        while True:
            message = await receive()
            read.append(message)
            if message["type"] != "http.request":
                break
            body += message.get("body", b"")
            if not message.get("more_body") or len(body) > MAX:
                break
        if message["type"] == "http.request" and not message.get("more_body") and self.quiet(scope, parts[3], body):
            return await Response(NOTHING, media_type="application/json")(scope, receive, send)

        async def again():
            return read.pop(0) if read else await receive()

        await self.app(scope, again, send)

    def quiet(self, scope, tid, body):
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            return False
        token = [v for k, v in scope["headers"] if k == b"authorization"]
        if not isinstance(data, dict) or len(token) != 1:
            return False
        if not nothing_new(self.s, tid, data, token[0].decode("latin-1").removeprefix("Bearer ").strip()):
            return False
        scope.setdefault("state", {})["access_worker"] = data["worker_id"]
        return True
