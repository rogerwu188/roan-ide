"""an earlier change. Only protocol metadata lives outside the existing task/attachment records."""
import asyncio
import hashlib
import json
import time
import uuid

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteError

from server import compat_formats as fmt, entry_access, entry_wire, safety_policy, task_append

WAIT = 600
FIELDS = ("when_busy", "require_parent_delivery", "require_changes", "task_type", "project", "session",
          "create_session", "prefer", "priority", "title", "repo", "base_ref", "push", "timeout_s",
          "idle_timeout_s", "role", "display_name", "where", "owner")


def mount(scheduler):
    global ops
    ops = scheduler
    # Public base URLs live under /v1 (the Cloudflare tunnel only forwards /v1, /w, /mcp, /admin, /install):
    #   OpenAI    https://dispatch.example.com/v1/openai     (SDK calls /v1/openai/responses ...)
    #   Anthropic https://dispatch.example.com/v1/anthropic  (SDK appends /v1: /v1/anthropic/v1/messages ...)
    ops.app.mount("/v1/openai", oa)
    ops.app.mount("/v1/anthropic/v1", ant)
    ops.app.mount("/v1/anthropic", ant)
    # the first-draft paths, kept as aliases (reachable once the tunnel forwards them)
    ops.app.mount("/openai/v1", openai_alias)
    # The Anthropic Python SDK appends /v1 even when base_url already ends in it.
    ops.app.mount("/anthropic/v1/v1", ant)
    ops.app.mount("/anthropic/v1", anthropic_alias)


def credential(request, anthropic):
    scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
    token = request.headers.get("x-api-key") if anthropic else None
    return (token or (bearer if scheme.lower() == "bearer" else "")).strip()


async def anthropic_alias(scope, receive, send):
    # Only the original alias overlaps. Preserve the existing app and its error handlers for task keys.
    if (scope["type"] == "http" and scope["method"] == "POST"
            and scope["path"] == scope["root_path"] + "/messages"):
        request = Request(scope, receive)
        if credential(request, True).startswith(ops.openai_entry.KEY_PREFIX):
            response = await ops.openai_entry.answer(request, anthropic=True)
            return await response(scope, receive, send)
    return await ant(scope, receive, send)


async def openai_alias(scope, receive, send):
    # A model key's Responses request is answered at once. A task key keeps the task API.
    if (scope["type"] == "http" and scope["method"] == "POST"
            and scope["path"] == scope["root_path"] + "/responses"):
        request = Request(scope, receive)
        if credential(request, True).startswith(ops.openai_entry.KEY_PREFIX):
            response = await ops.openai_entry.answer(request, shape=entry_wire.RESPONSES)
            return await response(scope, receive, send)
    return await oa(scope, receive, send)


def api(anthropic):
    async def auth(request: Request):
        token = credential(request, anthropic)
        if (token or request.headers.get("x-api-key", "").strip()).startswith(ops.openai_entry.KEY_PREFIX):
            raise HTTPException(401, ops.openai_entry.MODEL_KEY_MESSAGE)
        user = ops.bearer_user(token)
        if user and user["via"] == "key" and request.scope["endpoint"] in (responses, chat, messages, batches):
            ops.require_submitter(user)
            user["client_id"] = ops.ADMIN_KEY_ID  # namespace for legacy batches
        elif not user or user["via"] != "client":
            raise HTTPException(401, "A client key is required")
        if ops.session_key_name(user):
            raise HTTPException(403, "A submitter key is required")
        if user.get("personal"):
            ops.record_client(user, ops.identify_client(request.headers.get("user-agent", "")))
        ops.openai_entry.count_task_request(user)
        ops.CUR_USER.set(user)
        ops.audit_events.identify(user)
        ops.WORKSPACE_PROJECT.set(ops.request_workspace_project(request))
        request.state.user = user

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, dependencies=[Depends(auth)])

    @app.exception_handler(StarletteError)
    async def http_error(request, exc):
        d = exc.detail if isinstance(exc.detail, dict) else {}
        code, status = d.get("error_code"), exc.status_code
        entry_access.error(code)
        if code in ("NO_USABLE_EXECUTOR", "SESSION_OFFLINE"):
            status = 503
        if code == "BAD_SESSION" and "runs on" in d.get("error_msg", ""):
            status = 409
        msg = d.get("error_msg") or code or str(exc.detail)
        payload = fmt.error(anthropic, status, msg, code)
        if code in (*ops.member_quota.DENIALS, "PROJECT_MISMATCH", "CLIENT_PROJECT_UNSET", "UNREGISTERED_CLIENT", "PUSH_PROTECTED",
                    "BAD_REPO", "REPO_NOT_ASSOCIATED"):
            payload.update(error_code=code, error_msg=msg)
            payload["error"]["code"] = code
        return JSONResponse(payload, status)

    @app.exception_handler(RequestValidationError)
    @app.exception_handler(ValidationError)
    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        entry_access.error("invalid_request_error")
        msg = str(exc) if type(exc) is ValueError else "Invalid request fields"
        return JSONResponse(fmt.error(anthropic, 400, msg), 400)

    @app.exception_handler(Exception)
    async def internal(request, exc):
        return JSONResponse(fmt.error(anthropic, 500, "Internal server error"), 500)

    @app.get("/models")
    async def models():
        workers = online()
        data = []
        for name, adapter in fmt.MODELS.items():
            count = sum(a in json.loads(w["adapters"]) for w in workers for a in ("codex", "claude_code")
                        if not adapter or a == adapter)
            item = dict(id=name, online_executors=count)
            if anthropic:
                item.update(type="model", display_name=name, created_at="1970-01-01T00:00:00Z")
            else:
                item.update(object="model", created=0, owned_by="agents")
            data.append(item)
        if anthropic:
            return dict(data=data, has_more=False, first_id=data[0]["id"], last_id=data[-1]["id"])
        return dict(object="list", data=data)

    return app


oa, ant = api(False), api(True)


def online():
    return [w for w in ops.db.all("SELECT * FROM workers") if ops.worker_usable(w["id"])]


def lookup(identifier, prefix):
    if not isinstance(identifier, str) or not identifier.startswith(prefix):
        raise HTTPException(404, "Unknown id")
    tid = identifier[len(prefix):]
    row = ops.db.one("SELECT project FROM tasks WHERE id=? AND kind IN ('run','media')", tid)
    if not row:
        if ops.task_deletion.deleted(ops.db, tid):
            ops.task_deletion.gone()
        raise HTTPException(404, "Unknown task")
    ops.project_allowed(ops.CUR_USER.get(), ops.task_project(row))
    return ops.task_view(ops.get_task(tid))


def save(key, value):
    ops.db.run("INSERT INTO meta(key,value) VALUES(?,?)", "std36:" + key, json.dumps(value, ensure_ascii=False))


def load(key):
    row = ops.db.one("SELECT value FROM meta WHERE key=?", "std36:" + key)
    return json.loads(row["value"]) if row else None


def continuation(body, meta, kind, args):
    ref = body.get("previous_response_id")
    if not ref and body.get("conversation"):
        ref = body["conversation"]
        if isinstance(ref, dict):
            ref = ref.get("id")
        if not isinstance(ref, str):
            raise ValueError("Expected conversation id")
        if ref.startswith("conv_"):
            ref = "resp_" + ref[5:]
    if kind == "messages":
        ref = meta.get("previous_message_id")
    if not ref:
        return
    old = lookup(ref, "msg_" if kind == "messages" else "resp_")
    if not old["session_key"]:
        raise HTTPException(409, "No session has been assigned yet")
    if args.get("project") and args["project"] != old["project"]:
        raise HTTPException(409, "Previous task belongs to another project")
    args["project"] = old["project"]
    if args.get("session") and args["session"] != old["psession"]:
        raise HTTPException(409, "Conflicting session")
    if old["psession"]:
        args["session"] = old["psession"]
    else:
        args["session_key"] = old["session_key"]
        if old["session_key"].startswith(("std36-", "continue:")):
            args["continue_from"] = old["id"]
            args.setdefault("repo", old.get("repo"))
            args.setdefault("base_ref", old.get("base_ref"))
            if old.get("require_changes") and old.get("push"):
                args.setdefault("push", True if old["push"] == "1" else old["push"])
    if old["adapter"]:
        if args["adapter"] and old["adapter"] != args["adapter"]:
            raise HTTPException(409, "Session uses another executor")
        args["adapter"] = old["adapter"]


def submit(user, body, kind, key, parsed=None):
    """Caller owns the transaction, including creation of any new named session."""
    meta = body.get("metadata", {})
    if not isinstance(meta, dict):
        raise ValueError("Expected metadata object")
    text, files, items = parsed or fmt.prompt(body, kind == "responses")
    args = {k: meta[k] for k in FIELDS if k in meta}
    args.update(adapter=fmt.adapter(body.get("model", "auto")), pin_worker=meta.get("machine"))
    if "repo" in body:
        args.setdefault("repo", body["repo"])
    if "project" in body:
        ops.check_order_project(user, body["project"])
        args.setdefault("project", body["project"])
    if "project" in args:
        args["project"] = ops.project_key(args["project"])
    ops.check_order_project(user, args.get("project"))
    if "require_parent_delivery" in body:
        args.setdefault("require_parent_delivery", body["require_parent_delivery"])
    if "require_changes" in body:
        args.setdefault("require_changes", body["require_changes"])
    if "task_type" in body:
        args.setdefault("task_type", body["task_type"])
    if "adapter" in meta or "adapter" in body:
        args["adapter"] = fmt.adapter(meta.get("adapter", body.get("adapter")))
    explicit_adapter = bool(args["adapter"])
    explicit_base = bool(args.get("base_ref"))
    continuation(body, meta, kind, args)
    task = ops.TaskIn(**args, prompt=text, attachments=files, source="api", client="program",
                      created_by="api", idempotency_key=key or None)
    if not text.strip():
        raise ValueError("Empty prompt")
    task = ops.as_client(user if user.get("personal") else dict(user, client="program", app=None), task)
    if key:
        existing = ops.db.one("SELECT * FROM tasks WHERE idempotency_key=?", key)
        if existing:
            # Resolve access without reserving a new session on an idempotent replay.
            session_project = task.session.split("/")[0] if "/" in (task.session or "") else None
            ops.check_order_project(user, session_project)
            project = task.project or session_project
            project = ops.connector_project(user, project) or ops.DEFAULT_PROJECT
            if ops.task_project(existing) != project or existing["submitter"] != user["name"]:
                raise HTTPException(409, "Idempotency key already used")
            return ops.task_view(ops.get_task(existing["id"]))
    task = ops.with_project(user, task)
    if ops.draining():
        raise HTTPException(503, "Scheduler is draining, dispatch is paused")
    for fid in files:
        file_record(fid, user)
    sessions = ops.db.all("SELECT * FROM project_sessions WHERE project=? AND closed_at IS NULL AND disabled_at IS NULL",
                          task.project)
    # These APIs never hand out personal leases (personal_allowed=False), so Gemini's personal,
    # member-owned sessions must not steer their first-turn choice or machine filtering.
    sessions = [s for s in sessions if s["adapter"] != "gemini"]
    # Match project_candidates: an explicit private pin only uses sessions on that worker.
    if sessions and (task.pin_worker or task.worker_id):
        wid = ops.resolve_pin(task.pin_worker or task.worker_id)
        if ops.worker_policy(wid)["state"] == "private":
            sessions = [s for s in sessions if s["worker_id"] == wid]
    first_turn = not task.session_key and not sessions and kind != "chat"
    if first_turn:
        task = task.model_copy(update={"session_key": "std36-" + uuid.uuid4().hex})
    protocol_model = ("adapter" not in meta and "adapter" not in body and not task.continue_from
                      and body.get("model") not in ("codex", "claude-code"))
    # Only the current user message can request a paid generation. Preserve the
    # conversation on the task for text executors and the input_items endpoint.
    blocks = items[-1]["content"] if items[-1]["role"] == "user" else []
    turn = dict(prompt="\n".join(b["text"] for b in blocks if "text" in b),
                attachments=[b["file_id"] for b in blocks if "file_id" in b])
    row, created = ops.create_task(task, user, personal_allowed=False, explicit_adapter=explicit_adapter,
                                   explicit_base=explicit_base, protocol_model=protocol_model, protocol_turn=turn)
    if created and first_turn:
        save("first:" + row["id"], True)
    if created and kind == "responses":
        save("input:" + row["id"], items)
    if row["kind"] == "media" or row["task_type"] == "design":
        return ops.task_view(row)
    workers = online()
    if ops.project_auto(row) and sessions:
        # Busy sessions may queue. A permanently mismatched machine or adapter cannot.
        workers = [w for w in workers if any(
            s["worker_id"] == w["id"] and (not row["adapter"] or s["adapter"] == row["adapter"])
            and ops.pick_adapter(dict(row, adapter=s["adapter"]), w) for s in sessions)]
    if not task.continue_from and not ops.has_executor(row, workers):
        if block := ops.placement_reason(row, workers):
            reason = ops.fixed_admission.TEXT[block]
        elif not workers:
            reason = "no online worker matches the project sessions" if sessions else "no online worker"
        elif ops.has_executor(row, workers, ignore_quota=True):
            reason = "quota or health check blocks the requested executor"
        elif files and not any(ops.has_feature(w, "attachments") for w in workers):
            reason = "no online worker supports attachments"
        else:
            reason = "no matching machine, adapter or repository preparation support"
        raise HTTPException(503, "No usable executor: " + reason)
    return ops.task_view(row)


def usage(tid):
    total = output = 0
    for row in ops.db.all("SELECT payload FROM events WHERE task_id=? AND payload LIKE '%usage%'", tid):
        payload = json.loads(row["payload"])
        n = ops.tokens_from_event(payload)
        if n:
            total += n
            out = payload["usage"].get("output_tokens")
            if isinstance(out, (int, float)) and out > 0:
                output += int(out)
    return dict(input_tokens=total - output, output_tokens=output)


def result(t, kind, timeout=False):
    view = fmt.render(t, kind, usage(t["id"]), timeout)
    if t.get("kind") == "media" and t["status"] == "succeeded":
        # Only authenticated download paths. Never store or forward signed URLs.
        outputs, _ = ops._output_views_batch([t], ops.now())[t["id"]]
        view["metadata"]["outputs"] = outputs
    return view


COMPAT_STREAM_SHUTDOWN_GRACE = 0.25


class _CompatStreamResponse(StreamingResponse):
    """Compatible SDK stream that ends promptly while the server is shutting down.

    The task keeps running independently and can be read again by its id, so shutdown
    ends the stream without a fabricated terminal completion or error. A slow client can
    leave a send blocked on flow control; abort only that connection after a short grace
    so it cannot pin Uvicorn's full graceful-shutdown timeout."""

    shutdown_grace = COMPAT_STREAM_SHUTDOWN_GRACE

    async def __call__(self, scope, receive, send):
        done = asyncio.Event()
        complete = [False]

        async def tracked_send(message):
            await send(message)
            if message.get("type") == "http.response.body" and not message.get("more_body", False):
                complete[0] = True

        def abort_stalled():
            abort = getattr(ops._connection_transport(scope, send), "abort", None)
            if callable(abort):
                abort()

        async def watch():
            while not done.is_set() and not ops.shutting_down():
                await ops.wait_for_stop(0.05)
            if done.is_set():
                return
            try:
                await asyncio.wait_for(done.wait(), timeout=self.shutdown_grace)
                return
            except asyncio.TimeoutError:
                pass
            abort_stalled()

        watcher = asyncio.create_task(watch())
        try:
            await super().__call__(scope, receive, tracked_send)
        finally:
            done.set()
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass
            if ops.shutting_down() and not complete[0]:
                abort_stalled()
                # Let Uvicorn observe the aborted transport before this ASGI call returns.
                await asyncio.sleep(0)


async def events(t, kind):
    stream = fmt.Stream(kind, result(t, kind))
    cursor, last, partial = 0, "", ""
    heartbeat = time.monotonic() + 15
    try:
        if ops.shutting_down():
            return
        for line in stream.start():
            yield line
        while True:
            if ops.shutting_down():
                return                  # the task and its events remain; no false terminal frame
            raw = ops.get_task(t["id"])
            t = ops.task_view(raw)
            ops.uplink.VIEW.seen(ops.db, t["id"])
            allow = task_append.read_output(ops, raw, ops.CUR_USER.get())
            rows = ops.db.all(f"""SELECT id,payload FROM events WHERE task_id=? AND id>? AND kind='stdout'
                                  AND {task_append.event_filter(allow)} ORDER BY id LIMIT 200""", t["id"], cursor)
            for row in rows:
                if ops.shutting_down():
                    return
                cursor = row["id"]
                payload = json.loads(row["payload"])
                text = fmt.event_text(payload)
                if not text:
                    continue
                if payload.get("append"):
                    # Private progress never replaces the main answer for final deduplication.
                    yield stream.delta(text)
                    continue
                if payload.get("type") in ("content_block_delta", "stream_event"):
                    partial += text
                    last = partial
                else:
                    duplicate = text == partial
                    last, partial = text, ""
                    if duplicate:
                        continue
                yield stream.delta(text)
            if len(rows) == 200:
                continue
            if t["status"] in ops.TERMINAL:
                break
            if time.monotonic() >= heartbeat:
                if ops.shutting_down():
                    return
                yield ": keep-alive\n\n"
                heartbeat = time.monotonic() + 15
            if not rows:
                await ops.wait_for_stop(.4)
        if t["status"] != "succeeded" and kind != "responses":
            yield fmt.frame("error", fmt.error(kind == "messages", 500, t["error_msg"] or t["status"]))
            return
        final = (t["result"] or {}).get("final_text")
        if final and final != last:
            yield stream.delta(final)
        for line in stream.finish(result(t, kind)):
            yield line
    except Exception:
        if kind == "responses":
            yield stream.emit("error", code="api_error", message="Stream failed", param=None)
        else:
            yield fmt.frame("error", fmt.error(kind == "messages", 500, "Stream failed"))


async def order(request, body, kind):
    entry_access.task_request(body.get("model"))
    for flag in ("background", "stream"):
        if flag in body and not isinstance(body[flag], bool):
            raise ValueError(flag + " must be boolean")
    parsed = fmt.prompt(body, kind == "responses")
    denied = await safety_policy.task(ops, request.state.user, safety_policy.new_text(parsed[2]), body.get("model"),
                                      anthropic=kind == "messages")
    if denied:
        return denied
    with ops.db.conn.transaction():
        t = submit(request.state.user, body, kind, request.headers.get("idempotency-key"), parsed)
    entry_access.submitted(t, body.get("model"))
    if body.get("stream"):
        return _CompatStreamResponse(events(t, kind), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    if kind == "responses" and body.get("background"):
        return result(t, kind)
    deadline = time.monotonic() + WAIT
    while t["status"] not in ops.TERMINAL:
        if ops.shutting_down() or time.monotonic() >= deadline:
            return result(t, kind, True)
        await ops.wait_for_stop(.4)
        t = ops.task_view(ops.get_task(t["id"]))
    if kind != "responses" and t["status"] != "succeeded":
        raise HTTPException(500, t["error_msg"] or t["status"])
    return result(t, kind)


@oa.post("/responses")
async def responses(request: Request, body: dict):
    return await order(request, body, "responses")


@oa.post("/chat/completions")
async def chat(request: Request, body: dict):
    return await order(request, body, "chat")


@ant.post("/messages")
async def messages(request: Request, body: dict):
    return await order(request, body, "messages")


@oa.get("/responses/{rid}")
async def response(rid: str):
    return result(lookup(rid, "resp_"), "responses")


@oa.post("/responses/{rid}/cancel")
async def cancel(rid: str, request: Request):
    return result(ops.op_cancel(lookup(rid, "resp_")["id"], request.state.user), "responses")


@oa.get("/responses/{rid}/input_items")
async def inputs(rid: str):
    t = lookup(rid, "resp_")
    items = load("input:" + t["id"]) or fmt.prompt({"input": t["prompt"]}, True)[2]
    for i, item in enumerate(items):
        item.update(id=f"msg_{t['id']}_{i}", status="completed")
    return dict(object="list", data=items, first_id=items[0]["id"], last_id=items[-1]["id"], has_more=False)


def batch_tasks(bid, user):
    batch = load("batch:" + bid)
    if not batch or batch["owner"] != user["client_id"]:
        raise HTTPException(404, "Unknown batch")
    tasks = [(custom, lookup("msg_" + tid, "msg_")) for custom, tid in batch["items"]]
    return batch, tasks


def batch_view(bid, batch, tasks):
    counts = dict(processing=0, succeeded=0, errored=0, canceled=0, expired=0)
    for _, task in tasks:
        counts[{"failed": "errored", "succeeded": "succeeded", "cancelled": "canceled"}.get(task["status"], "processing")] += 1
    ended = not counts["processing"]
    return dict(id=bid, type="message_batch", processing_status="ended" if ended else "in_progress",
                request_counts=counts, created_at=batch["created"], expires_at=batch["expires"],
                ended_at=max(t["finished_at"] for _, t in tasks) if ended else None,
                cancel_initiated_at=batch.get("cancel"), archived_at=None,
                results_url=batch["url"] if ended else None)


@ant.post("/messages/batches")
async def batches(request: Request, body: dict):
    requests = body.get("requests")
    if not isinstance(requests, list) or not requests:
        raise ValueError("Expected non-empty requests")
    user, key = request.state.user, request.headers.get("idempotency-key")
    bid = "msgbatch_" + (hashlib.sha256((user["client_id"] + ":" + key).encode()).hexdigest() if key else uuid.uuid4().hex)
    # Inspect the entire batch before the first write. Never await a review inside a transaction.
    checked, budget = [], {}
    if not load("batch:" + bid):
        for entry in requests:
            if not isinstance(entry, dict) or not isinstance(entry.get("params"), dict):
                raise ValueError("Expected request params")
            params = entry["params"]
            parsed = fmt.prompt(params)
            caller = user.copy()
            if denied := await safety_policy.task(ops, caller, safety_policy.new_text(parsed[2]), params.get("model"),
                                                  anthropic=True, budget=budget):
                return denied
            checked.append((caller, parsed))
    with ops.db.conn.transaction():
        if not load("batch:" + bid):
            items = {}
            for entry, (caller, parsed) in zip(requests, checked, strict=True):
                custom = entry.get("custom_id")
                if not isinstance(custom, str) or not custom or custom in items:
                    raise ValueError("Expected unique custom_id")
                t = submit(caller, entry["params"], "messages", bid + ":" + custom if key else None, parsed)
                items[custom] = t["id"]
            save("batch:" + bid, dict(owner=user["client_id"], items=list(items.items()), created=ops.now(),
                                      expires=ops.now(86400), url=str(request.url).split("?", 1)[0] + "/" + bid + "/results"))
        batch, tasks = batch_tasks(bid, user)
        entry_access.batch(tasks, requests)
        return batch_view(bid, batch, tasks)


@ant.get("/messages/batches/{bid}")
async def batch_status(bid: str, request: Request):
    return batch_view(bid, *batch_tasks(bid, request.state.user))


@ant.post("/messages/batches/{bid}/cancel")
async def cancel_batch(bid: str, request: Request):
    user = request.state.user
    with ops.db.conn.transaction():
        batch, tasks = batch_tasks(bid, user)
        for _, task in tasks:
            if task["status"] not in ops.TERMINAL:
                ops.op_cancel(task["id"], user)
                batch.setdefault("cancel", ops.now())
        ops.db.run("UPDATE meta SET value=? WHERE key=?", json.dumps(batch), "std36:batch:" + bid)
        return batch_view(bid, *batch_tasks(bid, user))


@ant.get("/messages/batches/{bid}/results")
async def batch_results(bid: str, request: Request):
    _, tasks = batch_tasks(bid, request.state.user)
    if any(t["status"] not in ops.TERMINAL for _, t in tasks):
        raise HTTPException(409, "Batch still processing")

    def lines():
        for custom, t in tasks:
            if t["status"] == "succeeded":
                item = dict(type="succeeded", message=result(t, "messages"))
            elif t["status"] == "cancelled":
                item = dict(type="canceled")
            else:
                item = dict(type="errored", error=fmt.error(True, 500, t["error_msg"] or "Task failed"))
            yield json.dumps(dict(custom_id=custom, result=item), ensure_ascii=False) + "\n"

    return StreamingResponse(lines(), media_type="application/x-jsonl")


@ant.get("/messages/{mid}")
async def message(mid: str):
    return result(lookup("msg_" + mid if mid.startswith("t_") else mid, "msg_"), "messages")


def file_record(fid, user):
    row = ops.db.one("SELECT * FROM attachments WHERE id=? AND role='input' AND status='ready'", fid)
    if not row or row["created_by"] != user["client_id"] or row["expires_at"] <= ops.now():
        raise HTTPException(404, "Unknown file")
    if ops.task_deletion.deleted(ops.db, row["task_id"]):
        raise HTTPException(404, "Unknown file")
    if ops.db.one("SELECT 1 FROM tasks WHERE id=?", row["task_id"]):
        lookup("resp_" + row["task_id"], "resp_")
    return row


@oa.get("/files/{fid}")
async def file_info(fid: str, request: Request):
    row = file_record(fid, request.state.user)
    return dict(id=fid, object="file", bytes=row["size"], filename=row["name"], created_at=fmt.epoch(row["created_at"]),
                purpose=load("purpose:" + fid) or "user_data", status="processed", expires_at=fmt.epoch(row["expires_at"]))


@oa.post("/files")
async def upload(request: Request):
    user = request.state.user
    async with request.form(max_files=1) as form:
        file = form.get("file")
        if not hasattr(file, "filename"):
            raise ValueError("Expected multipart file")
        digest = hashlib.sha256()
        limit = ops.attach_settings()["max_bytes"]
        size = 0
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                raise HTTPException(413, "File too large")
            digest.update(chunk)
        await file.seek(0)
        body = ops.AttachIn(name=file.filename or "file", mime=file.content_type, size=size, sha256=digest.hexdigest())
        draft = ops.draft_for(None)
        if form.get("draft_id"):
            draft = ops.draft_for(file_record(form["draft_id"], user)["task_id"])
        a = await asyncio.to_thread(ops.new_attachment, draft, "input", body, user["client_id"])
        row = ops.uploading(a["id"])
        parts = []
        try:
            for n in range(1, ops.attach.parts_for(size) + 1):
                query = {"partNumber": n, "uploadId": row["upload_id"]} if row["upload_id"] else None
                data = await file.read(ops.attach.PART_SIZE)
                resp = await asyncio.to_thread(ops.s3call, ops.stored_at(row).request, "PUT", row["key"], query, data, row["mime"])
                if query:
                    parts.append(dict(n=n, etag=resp.headers["etag"]))
            await asyncio.to_thread(ops.finish_upload, row, parts)
        except Exception:
            await asyncio.to_thread(ops.drop_attachment, row)
            raise
        save("purpose:" + a["id"], str(form.get("purpose", "user_data")))
        return await file_info(a["id"], request)
