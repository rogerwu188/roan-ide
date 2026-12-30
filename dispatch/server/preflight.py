"""Only an unstarted lease can be moved on a capability failure."""
import json

from common import command_tools, content_block
from server import parsed


def unstarted(s, t, body):
    # started_at is the *first lease*. Even the worker's 'started' can precede
    # input preparation. For legacy running orders require explicit non-launch.
    # Native continuations can send a "no_records" usage report even if the
    # previous turn was the last process to touch the session.
    metered = isinstance(body.session_usage, dict) and body.session_usage.get("status") == "ok"
    result = body.result or {}
    if (body.status != "failed" or body.agent_done_ago_s is not None or body.codex_request or body.usage_report
            or metered or body.codex_reported
            or body.native_session_id or body.usage_last_batch is not None or result.get("exit_code") is not None
            or result.get("final_text") or result.get("commit_sha") or result.get("in_place_retries")
            or t.get("last_agent_output_at") or t.get("last_commit_at") or t.get("last_artifact_at")
            or s.finishing.of(s.db, t)["agent_done_at"]):
        return False
    lease = s.late_results.current(s.db, t["id"])
    if not lease or (body.executor_lease is not None and body.executor_lease != lease):
        return False
    if s.db.one("""SELECT 1 FROM stall_watch WHERE task_id=? AND leased_at=? AND attempt=?
                   AND (launch_at IS NOT NULL OR startup_output)""", t["id"], t["leased_at"], t["attempt"]):
        return False
    # A retry keeps its attempt number. Use the durable lease boundary, not
    # timestamps or launch evidence from an earlier run of the same order.
    facts = s.db.one("""SELECT max(CASE WHEN kind!='prep_timing' THEN 1
                             WHEN json_valid(payload) THEN json_extract(payload,'$.launched') END) launched
                        FROM events WHERE task_id=? AND id>? AND kind IN
                        ('prep_timing','stdout','stderr','tool_use','tool_call','tool_result','commit','push')""",
                     t["id"], lease)
    if facts["launched"] is None:
        return t["status"] == "leased" and (t.get("executor_launched_at") or "") < (t["leased_at"] or "")
    return facts["launched"] == 0


def exclusions(task, host):
    """A terminal setting is local. A channel's failed command test applies on every host."""
    stops = task.get("stops")
    if not stops or isinstance(stops, str) and command_tools.CODE not in stops:
        return ()
    if isinstance(stops, str):
        stops = parsed.shared(stops)
    return tuple(x.get("source_id") for x in stops if isinstance(x, dict)
                 and x.get("reason") == command_tools.CODE and x.get("host") in (host, None))


def _alternative(s, task):
    with s.heavy_poll_scope(fresh=True):
        candidate = s.continuation.project(s, task)
        return any(s.pin_release.can_take(s, candidate, w) for w in s.online_executors())


class _Exhausted(Exception):
    pass


def retry(s, task, body):
    """No completion prose can trigger a retry. Keep explicit pins, sessions and model constraints."""
    if (body.status != "failed" or not task.get("source_id") or not task.get("worker_host") or task.get("internal_job")
            or not command_tools.required(task) or content_block.activity(body.result)
            or (not task.get("pin_worker") and s.continuation.local_only(s, task))
            or not unstarted(s, task, body)):
        return None
    try:
        with s.db.conn.savepoint():
            result = s.redispatch(task, command_tools.CODE, command_tools.RETRY,
                                  source_id=task["source_id"], host=task["worker_host"])
            s.db.run("UPDATE tasks SET prefer_worker=NULL WHERE id=?", task["id"])
            if not _alternative(s, s.get_task(task["id"])):
                raise _Exhausted
            return result
    except _Exhausted:
        return None


def skip_chat_channel(s, task, worker, adapter, pick, state):
    """A channel already tested as text-only. Do not issue a lease, send a prompt or debit a share.
    Ordinary coding routing already filters these. An 'other' order can require a command too."""
    ch = pick.channel
    if not ch or not ch.get("talk_only") or not command_tools.required(task):
        return False
    names = s.source_policy.wanted_models(state, task, adapter)
    if not names or any(s.model_gateway.offers(ch, m, True) for m in names):
        return False
    stop = dict(reason=command_tools.CODE, source_id=pick.source, at=s.now(), by="server",
                worker_id=worker["id"], worker_label=s.machine_label(worker["id"]), adapter=adapter,
                attempt=task["attempt"], detail=command_tools.RETRY)
    stops = json.dumps([*s._json_list(task["stops"]), stop], ensure_ascii=False)
    if not _alternative(s, dict(task, stops=stops, prefer_worker=None)):
        s.fail_queued(task, command_tools.CODE, command_tools.MESSAGE)
    else:
        s.db.run("UPDATE tasks SET stops=?,prefer_worker=NULL WHERE id=?", stops, task["id"])
        s.db.event(task["id"], "requeued", stop)
        s.db.lease_wakeup.notify()
    return True
