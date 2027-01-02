"""MCP entry (Streamable HTTP) served by the same server process at /mcp.

Tools reuse the REST operations in server/app.py (op_*); nothing is reimplemented.
Auth: the same Bearer credentials as /v1 (the admin key or a client key), checked before the request reaches
the MCP stack; the tools then act as that caller (ops.as_client / ops.own_inbox apply to a client key).
Uses the official `mcp` package (2.x: MCPServer, formerly FastMCP).
"""
import asyncio
import contextvars
import json
import logging
import secrets
import threading
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated, Any, Callable, Literal, Optional

from fastapi import HTTPException
from pydantic import Field, StrictBool, StrictInt, ValidationError
from starlette.responses import JSONResponse

from server.output_refs import OutputRef
from server import automations, controller, dispatch_policy, dispatch_tools, merge_queue, project_board
from server.media import MEDIA_RULE
from common import config
from server import audit_events, entry_access, settlement_admission, site_brand, worker_access
from common.executors import EXECUTOR_NAMES

# Examples document the supported executors without narrowing older free-form callers.
Adapter = Annotated[Optional[str], Field(examples=list(EXECUTOR_NAMES))]
Preference = Annotated[Optional[str], Field(examples=["subscription", *EXECUTOR_NAMES])]

if TYPE_CHECKING:
    from mcp.server.transport_security import TransportSecuritySettings

LOCAL_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
LOCAL_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]


def transport_security(public_host: Optional[str] = None) -> "TransportSecuritySettings":
    """DNS-rebinding protection stays on. Allowed: local hosts (any port), plus the public host name(s)
    from AGENT_RUNTIME_PUBLIC_HOST (comma-separated; empty = local only) and their https origins."""
    from mcp.server.transport_security import TransportSecuritySettings
    if public_host is None:
        public_host = config.get("AGENT_RUNTIME_PUBLIC_HOST")
    public = [h.strip().lower() for h in (public_host or "").split(",") if h.strip()]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=LOCAL_HOSTS + public,
        allowed_origins=LOCAL_ORIGINS + [f"https://{h}" for h in public],
    )


# who this request is (set by BearerGuard, read by the tools; the request's tasks and threads inherit it)
CURRENT_USER: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("ar_mcp_user", default=None)
WORKER_TOOLS = {"submit_task", "get_task_status", "get_task_result", "check_inbox", "ack_ticket",
                "done_ticket", "cancel_task", "redirect_ticket", "create_upload", "complete_upload"}


def handshake_succeeded(method, request_id, body):
    """A JSON-RPC error is often an HTTP 200. Check the actual reply sent by the stateless JSON transport."""
    try:
        reply = json.loads(body)
    except (ValueError, RecursionError):
        return False
    if not isinstance(reply, dict) or reply.get("id") != request_id or "error" in reply:
        return False
    result = reply.get("result")
    if not isinstance(result, dict):
        return False
    if method == "initialize":
        return isinstance(result.get("serverInfo"), dict) and bool(result.get("protocolVersion"))
    return isinstance(result.get("tools"), list)


class BearerGuard:
    """ASGI wrapper: 401 unless `Authorization: Bearer <token>` is a credential auth() knows.
    auth(token) -> the user (a dict) or None."""

    def __init__(self, app, auth: Callable[[str], Optional[dict]], ops):
        self.app, self.auth, self.ops = app, auth, ops
        self.clients = OrderedDict()

    async def client_request(self, user, scope, receive, send):
        # Stateless MCP authenticates every POST. Only a session id this guard issued on initialize correlates
        # a client label; a User-Agent shared by several tools never hands one connection another's identity.
        headers = dict(scope["headers"])
        cid = user.get("client_id") or user.get("worker_id") or user.get("dispatch_parent") or "admin-key"
        sid = headers.get(b"mcp-session-id")
        identity = self.clients.get((cid, "id", sid)) if sid else None
        data = bytearray()
        new_id = None
        method = request_id = attempted_at = None
        response = bytearray()
        status = None
        complete = False

        async def read():
            nonlocal new_id, method, request_id, attempted_at
            msg = await receive()
            if msg["type"] != "http.request":
                return msg
            data.extend(msg.get("body", b"")[:max(0, 65537 - len(data))])
            if msg.get("more_body"):
                return msg
            client = identity or self.ops.identify_client(headers.get(b"user-agent", b"").decode(errors="ignore"))
            if len(data) <= 65536:
                try:
                    payload = json.loads(data)
                except (ValueError, RecursionError):
                    payload = None
                if isinstance(payload, dict):
                    method, request_id = payload.get("method"), payload.get("id")
                if method == "initialize":
                    # The SDK prepares options on every POST. Only initialize returns the instructions.
                    if user.get("via") == "worker":
                        worker_access.observe("M3", 200, "RULES_FILTERED", tool="initialize")
                    params = payload.get("params")
                    info = params.get("clientInfo") if isinstance(params, dict) else None
                    name = info.get("name") if isinstance(info, dict) else None
                    # This initialize's own clientInfo decides the session; an unrecognized name stays
                    # unknown instead of inheriting the app of an earlier connection with the same UA.
                    client = self.ops.identify_client(name if isinstance(name, str) else "")
                    new_id = secrets.token_hex(16).encode()
                    self.clients[(cid, "id", new_id)] = client
                    while len(self.clients) > 4096:
                        self.clients.popitem(last=False)
            entry_access.client_info(*client)
            audit_events.identify(user, client[1])
            if user.get("personal"):
                self.ops.record_client(user, client)
            if user.get("client_id") and method in ("initialize", "tools/list"):
                attempted_at = self.ops.now()
                self.ops.record_mcp_connection(user, attempted_at, "pending")
            return msg

        async def reply(msg):
            nonlocal status, complete
            if msg["type"] == "http.response.start":
                status = msg["status"]
                if new_id and status == 200:
                    msg["headers"].append((b"mcp-session-id", new_id))
            await send(msg)
            if attempted_at and status == 200 and msg["type"] == "http.response.body":
                response.extend(msg.get("body", b""))
                complete = not msg.get("more_body")

        # An authenticated initialization can fail in the transport before the SDK
        # reads the body. Inspect small RPCs first and replay the original frames.
        frames = deque()
        if user.get("client_id"):
            while len(data) <= 65536:
                frame = await read()
                frames.append(frame)
                if not frame.get("more_body"):
                    break

        async def replay():
            return frames.popleft() if frames else await read()

        try:
            await self.app(scope, replay, reply)
        finally:
            if attempted_at:
                ok = complete and handshake_succeeded(method, request_id, response)
                # Successful initialization alone is still waiting for tools/list.
                if not ok or method == "tools/list":
                    self.ops.record_mcp_connection(user, attempted_at, "connected" if ok else "failed")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode(errors="replace")
            token = auth.removeprefix("Bearer ").strip()
            try:
                if token.startswith(dispatch_tools.PREFIX):
                    user = dispatch_tools.authenticate(self.ops, token)
                else:
                    user = self.auth(token) if token else None
            except HTTPException as exc:
                await JSONResponse(exc.detail, status_code=exc.status_code)(scope, receive, send)
                return
            if not user:
                await JSONResponse({"error_code": "UNAUTHORIZED"}, status_code=401,
                                   headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
            scope.setdefault("state", {})["user"] = user
            if user.get("agent_owner"):
                sid = dict(scope.get("headers") or []).get(b"mcp-session-id", b"")
                user = user | {"controller_mcp": sid.decode(errors="replace")}
            CURRENT_USER.set(user)
            audit_events.identify(user)
            if user.get("via") == "worker":
                worker_access.begin(self.ops.db, self.ops.now, user, scope["method"], "/mcp")
            # the working directory's project, from the connector's own header.
            self.ops.WORKSPACE_PROJECT.set(
                dict(scope.get("headers") or []).get(b"x-roan-project", b"").decode(errors="replace").strip()[:100] or None)
            if scope["method"] == "POST":
                return await self.client_request(user, scope, receive, send)
        await self.app(scope, receive, send)


def _call(fn, *args):
    try:
        return fn(*args)
    except HTTPException as e:  # REST errors reach the caller as tool errors, text included (ToolError; any
        # other exception type is treated as a crash by mcp 2.x and its text withheld)
        from mcp.server.mcpserver.exceptions import ToolError
        detail = e.detail if isinstance(e.detail, dict) else {"error_msg": str(e.detail)}
        entry_access.error(detail.get("error_code"), tool_status=e.status_code)
        raise ToolError(f"{e.status_code} {detail}") from None


# user-level default dispatch rule written into client rule files by connect.sh and shown in /admin.
# One source of truth: GET /v1/dispatch-rules/text serves this text; connect.sh and admin.html both read it.
POOL_RULE_TEXT = """开发、编程、内容生成和测试等任务默认通过 ROAN 算力池连接器的 submit_task 提交。
仅以下情况保留在本机：依赖本机文件、屏幕或登录状态，仍在讨论且任务未明确，或用户明确要求「本地做」。
通常省略 adapter 和 prefer，按 get_dispatch_rules 返回的当前规则自动选择执行器。工位繁忙时等待原任务，不要另建任务切换到 API。
提交前简要说明将使用算力池，提交后返回任务编号。追加修改时使用 continue_from 和 append_if_active=true 续接原任务。
Use submit_task to send development, coding, generation and test tasks to the ROAN pool by default. Keep work local only for local files, screen access, local sign-in, open discussions without a defined task, or an explicit request to run locally ("本地做")."""

# first line of the MCP instructions (short, before the rest of the connector notes)
DISPATCH_FIRST = "默认派算力池：开发、编程、生成、跑测试等任务默认用 submit_task 派给 ROAN 算力池，不在本地执行；只有必须用本机文件/屏幕/登录状态、还在讨论没形成任务、或用户说「本地做」时才本地做。"

DISPATCH_RULES = """默认：任务都派给算力池。
只有这三种留在本地：必须用本机文件、屏幕或本机登录状态的；用户正在和你来回讨论、还没形成明确任务的；用户明确说「本地做」的。
派出去之前用一句话告诉用户「这件我派给算力池」，派完给出单号；不需要先征求同意。用户说「本地做」时以用户为准。"""

# PROJ-CODE-DEFAULTS: one line of every project's dispatch rules (get_dispatch_rules, the MCP instructions and
# the submit_task description, which carry those rules)
CODE_DEFAULTS_RULE = "编程任务只要说明项目，仓库和分支由项目自带；不要自己猜仓库地址或分支名。"
PIN_RULE = ("pin_worker 只用于必须在那台机器上做的事（读它的文件、看它的屏幕、只有它装了的软件）；"
            "只是想优先某台，用 prefer_worker。")

RULE_HINT = ("派单后用 list_events 取回执，不必逐张 get_task_result；每次会话开始和每次巡检调一次。\n"
             "项目按这个顺序确定：显式 project；任务带的 repo 只关联一个项目时用它；连接器所在目录带 X-Roan-Project 时用它；"
             "都没有时用默认项目。签发给本人的密钥默认是它的绑定项目（不必传 project），也可以点名本人有权限的其他项目"
             "（管理员可用全部项目），点名无权项目会报 PROJECT_FORBIDDEN 并列出可用项目。"
             "项目共享连接器密钥只能进它所属的项目，指定其他项目报 PROJECT_MISMATCH。"
             "个人接入密钥没有默认项目：只剩一个可用项目时自动用它，多个项目又没有线索时不会建单，会列出可选项目，请说明派到哪个项目。"
             "用 list_my_projects 查看可用项目（own 是默认项目）。"
             "个人接入密钥和签发给本人的密钥可用 create_project 建项目，默认完全访问，无需审批。"
             "用户还没有项目时，直接问项目名称并用 create_project 新建，再继续原来的任务；项目共享连接器密钥不能新建项目。"
             "非管理员用 repos 申请关联仓库仍须等管理员确认。"
             "派单时带上 repo，可以让派单自动落到关联了该仓库的项目。\n"
             "同一件事的补充、修改用 submit_task(continue_from=原单号, append_if_active=true)，无需先查状态。"
             "只接受原单追加时用 append_task。新工作或独立依赖仍用 submit_task。\n"
             "每次会话开始时调用一次 get_dispatch_rules，按返回的最新规则派单。\n"
             + MEDIA_RULE)
# part of every project's dispatch rules (op_dispatch_rules)
MERGE_RULE = "编程单做完后由项目负责人合并和发布或按项目设置自动处理。发收件单，在正文写自己的完整单号和「请合并」或「请合并并发布」，系统会自动转交。不要直接改主分支。被退回时按原因用 continue_from 接着改。"
LOCAL_CASES = {
    "local_resources": "必须用本机文件、屏幕或本机登录状态的",
    "discussion": "用户正在和你来回讨论、还没形成明确任务的",
    "explicit_local": "用户明确说「本地做」的",
}


POLICY_RULE = "按订阅优先的顺序调度时，指定执行器只调整同类账号的优先级。是否排队按对应任务的策略执行。"
SUBMIT_POLICY_NOTE = "默认先用完各订阅账号再走 API。Claude 或 GPT 订阅还有额度但工位已满时，任务排队等待。指定 claude_code / codex 不会跳过其他可用订阅。自定义策略以 get_dispatch_rules 为准。"
ONE_THING_RULE = "一张单只做一件事：按用户原话派，不附带顺手的其他修改；小改动写明文件和改法，不要求全站检查。"
PRIORITY_RULE = "priority 数字越小越先派：1 最急，默认 5，9 最后。P0 填 1，不要填 9。"


def dispatch_rules(prefs: dict) -> str:
    if prefs["dispatch_mode"] == "pool":
        return DISPATCH_RULES + "\n" + MEDIA_RULE
    if prefs["dispatch_mode"] == "local":
        rule = "除非用户明确说「派出去」，都在本机做。"
    else:
        cases = [text for key, text in LOCAL_CASES.items() if prefs["dispatch_custom"][key]]
        rule = ("以下情况留在本地：" + "；".join(cases) + "。其余任务都派给算力池。") if cases else "任务都派给算力池。"
        extras = [label + "：\n" + prefs[key] for key, label in
                  (("project_extra", "项目补充规则"), ("client_extra", "接入方补充规则（在项目规则之后生效）"))
                  if prefs.get(key)]
        if extras:
            rule += ("\n系统硬性规则：只接已注册接入方的任务，项目共享连接器密钥限所属项目，签发给本人的密钥限本人有权限的项目，个人密钥限用户获授权的项目，凭据不外传。"
                     "\n以下为派单人补充规则；与系统硬性规则冲突时以系统规则为准\n"
                     + "\n".join(extras) + "\n补充规则结束。")
    return (rule + "\n派出去之前用一句话告诉用户「这件我派给算力池」，派完给出单号；不需要先征求同意。"
            + "\n" + MEDIA_RULE)


def build(ops: Any, auth: Callable[[str], Optional[dict]], public_host: Optional[str] = None):
    """ops: the server.app module (op_submit/op_status/op_result/op_cancel/op_workers/op_inbox/op_ack/op_done/op_inbox_summary/op_list_tasks, TaskIn).
    auth: ops.bearer_user (token -> user or None).
    public_host: overrides AGENT_RUNTIME_PUBLIC_HOST (tests).
    Returns (mcp_server, asgi_app). Call mcp_server.session_manager.run() in the app lifespan."""
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
    from mcp.types import ToolAnnotations

    def current_rules():
        if (CURRENT_USER.get() or {}).get("dispatch_parent"):
            return "限本项目。最多派出 20 张单，同时未完成不超过 10 张，派出的单不能再派单。"
        if (CURRENT_USER.get() or {}).get("via") == "worker" and not worker_access.auditing():
            return "工位凭据仅可收发会话单及查询本工位的任务。"
        return RULE_HINT + "\n" + ops.op_dispatch_rules(CURRENT_USER.get() or {})["rules"]

    class ProjectServer(MCPServer):
        async def call_tool(self, name, arguments, context=None):
            user = CURRENT_USER.get() or {}
            if name in controller.TOOLS:
                if arguments.keys() <= controller.ALLOWED[name] | {"project"}:
                    try:
                        return await super().call_tool(name, arguments, context)
                    except ToolError as exc:
                        if not isinstance(exc.__cause__, ValidationError):
                            raise
                # Never echo invalid input (MCP validation may include its value).
                return _call(controller.perform, ops, user, arguments.get("project"), name, None,
                             controller.error(400, "CONTROLLER_INVALID"))
            bound = controller.restricted(ops, user)
            if bound:
                _call(controller.deny_tool, ops, user, bound, name)
            submits = name in ("submit_task", "append_task", "generate_image", "generate_video", "run_automation")
            if submits:
                entry_access.task_call(append=name == "append_task")
            if submits or name == "redirect_ticket":
                try:
                    await settlement_admission.before_submission(ops.db)
                except HTTPException as exc:
                    raise ToolError(f"{exc.status_code} {exc.detail}") from None
            if user.get("dispatch_parent"):
                result = "denied"
                label = name if name in dispatch_tools.TOOLS else "unknown"
                try:
                    if name not in dispatch_tools.TOOLS:
                        if name in {t.name for t in await super().list_tools()}:
                            label = name
                        raise ToolError("403 DISPATCH_SCOPE")
                    _call(dispatch_tools.verify, ops, user)
                    project = arguments.get("project")
                    if project is not None and (not isinstance(project, str) or ops.project_key(project) != user["project"]):
                        raise ToolError("403 DISPATCH_SCOPE")
                    if name == "update_inbox_branch" and set(arguments) - {"branch", "files", "message", "base_commit"}:
                        raise ToolError("403 DISPATCH_SCOPE")
                    if (arguments.get("allow_dispatch_tools") or arguments.get("create_session")
                            or arguments.get("release_requested") or arguments.get("diagnostics")
                            or dispatch_tools.TOKEN.search(json.dumps(arguments))):
                        raise ToolError("403 DISPATCH_SCOPE")
                    result = "error"
                    value = await super().call_tool(name, arguments, context)
                    if not (getattr(value, "isError", False) or getattr(value, "is_error", False)):
                        result = "ok"
                    return value
                finally:
                    dispatch_tools.audit(ops, user, label, result)
            if name == "update_inbox_branch":
                raise ToolError("403 DISPATCH_SCOPE")
            if user.get("via") != "worker":
                return await super().call_tool(name, arguments, context)
            # An unregistered tool name can be arbitrary text. Never log it.
            if name not in WORKER_TOOLS and name not in {t.name for t in await super().list_tools()}:
                raise ToolError("403 WORKER_SCOPE")
            token = worker_access.begin(ops.db, ops.now, user, "POST", "/mcp", tool=name, params=arguments)
            try:
                if name not in WORKER_TOOLS and not worker_access.observe("M3", 403, "WORKER_SCOPE"):
                    raise ToolError("403 WORKER_SCOPE")
                return await super().call_tool(name, arguments, context)
            finally:
                worker_access.current.reset(token)

        async def list_tools(self):
            tools = await super().list_tools()
            user = CURRENT_USER.get() or {}
            if controller.restricted(ops, user):
                return [tool for tool in tools if tool.name in controller.TOOLS]
            if not controller.available(ops, user):
                tools = [tool for tool in tools if tool.name not in controller.TOOLS]
            if not ops.mirror_models.is_mirror(ops.db):
                for tool in tools:
                    if tool.name == "submit_task":
                        tool.description = (tool.description or "") + "\n" + SUBMIT_POLICY_NOTE
            if (CURRENT_USER.get() or {}).get("dispatch_parent"):
                return [tool for tool in tools if tool.name in dispatch_tools.TOOLS or tool.name in controller.TOOLS]
            tools = [tool for tool in tools if tool.name != "update_inbox_branch"]
            if user.get("via") == "worker" and not worker_access.observe(
                    "M3", 200, "TOOLS_FILTERED", tool="tools/list"):
                tools = [tool for tool in tools if tool.name in WORKER_TOOLS]
            for tool in tools:
                if tool.name == "submit_task":
                    tool.description = current_rules() + "\n\n" + (tool.description or "")
            return tools

    mcp = ProjectServer(name="agent-runtime", version="0.3.0",
                    instructions=DISPATCH_FIRST + "\n"
                                 "这是 ROAN OS 算力池的连接器，可提交任务、查询进度与结果、管理项目员工和收发工单。\n"
                                 "Agent task scheduler. Submitters: submit_task, then get_task_status / get_task_result or "
                                 "list_tasks; append_task adds a supplement to an unfinished task. "
                                 "Sessions: check_inbox every few minutes, ack_ticket, do it, done_ticket. "
                                 "For merge_instruction or release_instruction use resolve_merge_request instead. Never ack merge_linked.\n"
                                 + RULE_HINT)

    async def submit_task(prompt: str, title: Optional[str] = None, adapter: Adapter = None,
                    idempotency_key: Optional[str] = None, session_key: Optional[str] = None,
                    repo: Optional[str] = None, base_ref: Optional[str] = None, push: Optional[str | bool] = None,
                    timeout_s: Optional[int] = 0, idle_timeout_s: Optional[int] = 0,
                    priority: int = 5, pin_worker: Optional[str] = None, prefer_worker: Optional[str] = None,
                    pin_strict: Optional[bool] = None, prefer: Preference = None,
                    kind: Optional[str] = None, target: Optional[str] = None,
                    submitter: Optional[str] = None, client: Optional[str] = None,
                    client_app: Optional[str] = None, attachments: Optional[list[str]] = None,
                    project: Optional[str] = None, session: Optional[str] = None, create_session: bool = False,
                    role: Optional[str] = None, display_name: Optional[str] = None,
                    where: Optional[str] = None, owner: Optional[str] = None,
                    task_type: Optional[dispatch_policy.TaskType] = None, notify: Optional[str] = None,
                    no_auto_retry: bool = False, continue_from: Optional[str] = None, append_if_active: bool = False,
                    when_busy: Literal["parallel", "wait"] = "parallel",
                    prompt_prefix: Optional[str] = None,
                    require_parent_delivery: Optional[bool] = None,
                    require_changes: Optional[bool] = None,
                    resource_class: Optional[Literal["light", "heavy"]] = None,
                    checkout_only: Optional[Annotated[list[str], Field(min_length=1, max_length=64)]] = None,
                    checkout_paths: Optional[Annotated[list[str], Field(max_length=64)]] = None,
                    output_refs: Optional[Annotated[list[OutputRef], Field(max_length=20)]] = None,
                    model: Optional[str] = None, reasoning_effort: Optional[str] = None,
                    release_requested: Optional[bool] = None, allow_dispatch_tools: StrictBool = False) -> dict:
        """Submit a task. adapter: claude_code, codex or gemini; omit to use the current dispatch policy.
        allow_dispatch_tools: 允许使用调度工具，默认关闭。仅管理员或本项目负责人可在新会话启用，续单沿用。
        model: 用户指定了模型就用 model 参数带上；没指定不要自己选。e.g. claude-fable-5-2 or gpt-6.3-astra (list_models
        lists the ones the administrator allows). The adapter follows from it (claude- → claude_code, gpt- → codex, gemini- → gemini); a model
        that contradicts adapter, or whose adapter cannot be told, is an error (MODEL_ADAPTER_CONFLICT /
        MODEL_ADAPTER_UNKNOWN) and no task is created. 只能用管理员开放的型号和强度：点名没开放的当场拒绝
        (MODEL_NOT_ALLOWED)，不建单，也不会换成别的型号。Omitted: the site's default model and effort, set by the
        administrator (never a machine's own setting). continue_from keeps a model the original task was given by name,
        as long as it is still allowed; otherwise the default. A model the executor's account cannot use fails with MODEL_UNAVAILABLE (never swapped).
        reasoning_effort: optional, Codex only; one of allowed_efforts in list_models.
        同一对话里，用户对已派出的单提出修改、补充时，传 continue_from=原单 id 和 append_if_active=true，
        无需预查状态。服务端优先追加到本会话最早未结束的执行单（含排队和备料），返回原单、appended=true
        和 addition（含附件 id）。已结束、封口、不支持、超限或指定不同机器、执行器、模型时建续单，返回
        appended=false，可含 append_reason。相同请求重试沿用同一个 idempotency_key。仅接受原单追加时用
        append_task。append_if_active 默认 false，单传 continue_from 仍建续单。不要同时指定其他会话。
        when_busy: 同一件事的补充优先 append_task；下一步或另一件事用 continue_from，前序没做完也会马上开工
        （与前序并行，新会话、新目录，起点不含前序未交付的改动）；必须等前序结果的传 when_busy=wait。
        指定项目会话、本地目录仓库、require_parent_delivery=true、与前序推送同一分支时仍按顺序等待。
        全新、互不相关的任务或独立依赖不要传 continue_from，可以并行派多张。
        notify: optional session inbox for retry and finished receipts.
        task_type 可选 design（生图）、video（生视频）、coding（编程）或 other。省略时由服务器自动分类。
        参考图放 attachments，媒体通道按量计费，成品见 outputs。指定 Codex 出图用 adapter=codex。
        生图和生视频不检出代码、不推送，不能带 repo / push。修改真实网页或代码用 coding。
        Same idempotency_key returns the original task. Tasks sharing a session_key continue the same agent session, one step at a time.
        kind: run (default, worker) or inbox. 收件单 target 填姓名、登录名或成员工号发给本人，
        填项目会话名发给项目的 AI。返回 inbox_delivery.destination 和 waiting_on，分别说明收件人和当前处理人。
        要合并或发布，在正文写本项目自己的完整单号或 ar/ 分支，明确写「请合并」或「请合并并发布」。
        release_requested 可显式指定是否请求发布。系统按项目设置自动转交，不用另外找人。
        get_task_status / get_task_result 中的 inbox_delivery.stage 显示未收、已收、处理中、已回复。
        For merges or releases include your full task ID in the message. Routing is automatic.
        submitter: your name (shown in the task list as who sent it). With your own client key the name,
        client and client_app come from the key.
        client: what you are running in - desktop (Claude / Codex desktop app; the default), cli or program.
        client_app: its name, e.g. "Claude 桌面" or "Codex 桌面" (shown as 下单人（client_app）).
        output_refs: 同派单人同项目的已就绪产物列表，每项仅含 task_id 和 attachment_id。续单也须明确指定。
        attachments: ids from create_upload + complete_upload (all from one draft_id).
        repo: the task's code, owner/name or a clone URL; the worker checks it out to repo/ in the task's
        directory at base_ref (a branch, tag or commit; default: the default branch) before the agent starts.
        checkout_only: optional literal repository-relative files or directories. Limits a new managed checkout
        to these paths plus root instructions, README.md, Git settings and common dependency/test manifests.
        Omit on a new task for all ordinary files. Nested evidence/ must be named explicitly. Requires a compatible worker.
        checkout_paths: additional required files or directories, including explicit evidence/ paths. Never narrows
        the checkout. Ordinary continue_from turns inherit the direct parent's scope and additions, even when
        repeating the same branch. Extend with checkout_paths. Each merged list allows 64 paths of 512 bytes each.
        require_parent_delivery: true requires the parent's confirmed code delivery even for reviews.
        By default a failed or cancelled parent without a delivery does not block the next coding turn.
        when_busy=wait waits for the parent to finish, even if it delivers no code.
        A continuation without base_ref starts from the commit its parent delivered (else the nearest delivered
        ancestor); an explicit base_ref is used as given. For independent repair pass false and explicitly set base_ref to release or a full SHA. Untyped turns inherit
        the parent change requirement. A new explicit SHA defaults to independent recovery.
        require_changes: defaults to true for explicit coding with repo and push. Set false for review or no-op.
        push: true selects the task branch. A branch name selects a specific target. The worker also
        pushes unfinished checkpoints there on quota, model limit or provider stops. Only a successful
        completion delivers the changes. The agent never pushes.
        priority: 数字越小越先派,1 最急,默认 5,9 最后。P0 填 1,不要填 9。Lower goes first.
        timeout_s: run time warning threshold in seconds (default 0, disabled).
        idle_timeout_s: warning threshold in seconds without progress (default 0, disabled).
        Both only add a warning to task details and existing stall notices. Neither stops or retries a task.
        no_auto_retry: use true for deployments or migrations. An interrupted task fails with NEEDS_CONFIRM
        instead of retrying. Check the previous run before submitting again.
        pin_worker: 只用于必须在那台机器上做的事（读它的文件、看它的屏幕、只有它装了的软件）；只是想优先某台，用 prefer_worker。
        run it on this machine only: a worker id from list_workers, or the machine's number
        ("27#"; "27#机 W2" for a machine's second worker). Omitted: any free machine takes it.
        Coding orders with a repo are lenient by default: after the machine is offline or full for 2 minutes,
        another machine of the same OS that passes every claim check and has a free slot takes it. Other orders
        stay strict and wait for that machine. pin_strict=true / false sets this explicitly.
        With continue_from and no repo: omitted, the follow-up stays on the machine last named in that chain
        (pin_source=inherited); given, it moves to the new machine. Coding orders with a repo do not inherit it.
        prefer_worker: same syntax as pin_worker, cannot be combined with pin_worker. Give it to that machine
        first; if it has not taken the order within 3 seconds, any machine that can run it may take it.
        pin_strict: optional boolean with pin_worker. Omitted = lenient for coding orders with a repo, strict for
        everything else; true = always wait for that machine; false = allow the same-OS auto release.
        prefer: optional soft preference for "subscription", "claude_code", "codex" or "gemini".
        Omit to use the site's policy. A preference cannot bypass the site's rules for queueing or using paid APIs.
        create_session: true to create the named session if missing before submitting. Otherwise it must exist.
        Creation requires role (one sentence). Suggested display_name: 项目-职责-序号.
        project: which project the task belongs to. Determined in this order: an explicit project; else the
        task's repo when exactly one project has it as an associated repository; else the X-Roan-Project
        header of the connector's working directory; else the default project (a key issued to a person:
        its bound project; a shared connector key: the project it belongs to). A key issued to a person may
        name other projects that person can use (an admin: any project); naming one without permission is
        PROJECT_FORBIDDEN and lists the projects you can use. A shared connector key can only use its own
        project (another project is PROJECT_MISMATCH). A personal agent key has no default project: with
        several projects and no clue, nothing is created; the error lists your projects and asks which one
        (CLIENT_PROJECT_UNSET). Must be one of list_my_projects. With no project at all, suggest a name, call
        create_project once the user agrees, then submit again.
        repo: the task's code, owner/name or a clone URL; the worker checks it out to repo/ in the task's
        directory at base_ref (a branch, tag or commit; default: the default branch) before the agent starts.
        Passing it also lets a project associated with that repository be selected automatically.
        只能使用该项目 confirmed_repos 中的仓库。仓库关联待管理员确认时请等审批通过后再派。
        编程任务只要说明项目，仓库和分支由项目自带；不要自己猜仓库地址或分支名。
        项目设了默认仓库、基础分支和推送时可以不带这三项（list_my_projects 每个项目的 code_defaults：默认用哪个
        仓库、哪个分支、是否自动推送；也有 repos、default_repo、default_base_ref、default_push）：
        编程单不带 repo 时用项目的默认仓库 default_repo（为空则不补；它不影响按 repo 认项目）；repo 是默认仓库或
        本项目关联的仓库且不带 base_ref 时用 default_base_ref；
        编程单有 repo、不带 push 且 default_push 为 true 时 push=true。显式给的值优先，continue_from 续单照旧继承；
        结果里 repo_from / base_ref_from / push_from 为 explicit 或 project_default；项目关联了多个仓库时不补 repo，
        结果带 repo_hint（「本项目关联了多个仓库，请说明用哪个」及仓库列表）。
        session: one project session by name (list_project_sessions; "<project>/<name>" also works): the task
        continues that session's conversation on its machine. A closed session or an offline machine is an error
        (SESSION_CLOSED / SESSION_OFFLINE); the task is not sent elsewhere.
        工号: target or session may also be an AI 员工's 工号 (staff_no, e.g. "AI-NNN", from list_sessions /
        list_project_sessions): an inbox employee gets an inbox ticket, a project session employee the next step.
        prompt_prefix: optional, run tasks only. The short name of one of the task's project's own task rules
        (get_task_rules), e.g. "task-rules", or "task-rules@3" for that fixed version; never the rule text, a
        path or a URL. The server puts that version's text word for word after the mandatory run instruction
        and before your prompt. Omitted: no project rules. A project without the switch on, or a name it
        does not have, is an error (TASK_RULES_DISABLED / TASK_RULES_NOT_FOUND) and no task is created.
        resource_class: optional, "heavy" or "light". An explicit value is used as given (resource_class_from
        = explicit) and overrides automatic classification, including when continuing a task with
        continue_from. Other values are rejected (the MCP schema refuses them before the tool runs).
        Omitted: the server's automatic rules decide the class. Coding tasks that require changes to
        a repository default to heavy."""
        body = ops.TaskIn(allow_dispatch_tools=allow_dispatch_tools,
                          require_parent_delivery=require_parent_delivery, require_changes=require_changes, task_type=task_type, notify=notify, timeout_s=timeout_s, idle_timeout_s=idle_timeout_s, pin_worker=pin_worker,
                          prefer_worker=prefer_worker, pin_strict=pin_strict,
                          prefer=prefer, prompt=prompt, title=title, adapter=adapter, idempotency_key=idempotency_key,
                          session_key=session_key, repo=repo, base_ref=base_ref, push=push, priority=priority,
                          checkout_only=checkout_only, checkout_paths=checkout_paths,
                          no_auto_retry=no_auto_retry, continue_from=continue_from, append_if_active=append_if_active, when_busy=when_busy,
                          created_by="mcp", kind=kind, target=target, release_requested=release_requested,
                          source="mcp", submitter=submitter,
                          client=client, client_app=client_app, attachments=attachments or [], output_refs=output_refs or [],
                          project=project, session=session, create_session=create_session,
                          role=role, display_name=display_name, where=where, owner=owner,
                          prompt_prefix=prompt_prefix, resource_class=resource_class,
                          model=model, reasoning_effort=reasoning_effort)
        entry_access.client_info(client, client_app, ops.identify_client)
        user = dict(CURRENT_USER.get() or {})
        if kind != "inbox" or continue_from:
            await ops.safety_policy.mcp(ops, user, prompt, model)
        result = await asyncio.to_thread(_call, ops.op_submit, body, user)
        entry_access.submitted(result, model)
        return result

    mcp.tool()(submit_task)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    def list_automations(project: Optional[str] = None) -> dict:
        """List visible pool automations, optionally by project. All schedules and timestamps are UTC."""
        return _call(automations.listing, ops, CURRENT_USER.get(), project)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    def get_automation(automation_id: str) -> dict:
        """Read a pool automation, including its next UTC run and any pause reason."""
        return _call(automations.detail, ops, CURRENT_USER.get(), automation_id)

    @mcp.tool()
    def create_automation(name: str, project: str, prompt: str, schedule: automations.Schedule,
                          task_type: Optional[dispatch_policy.TaskType] = None, repo: Optional[str] = None,
                          base_ref: Optional[str] = None, enabled: bool = True) -> dict:
        """Schedule ordinary pool tasks as yourself. Times are UTC, minimum interval one hour.
        schedule examples: {"type":"once","at":"2030-01-01T09:00Z"}, {"type":"hourly","minute":15},
        {"type":"daily","time":"09:00"}, {"type":"weekdays","time":"09:00"},
        {"type":"weekly","weekday":1,"time":"09:00"} (Monday=1), {"type":"cron","expr":"0 9 * * 1-5"}.
        Leave repo and base_ref empty for project defaults. A running previous task skips the next occurrence."""
        body = automations.Definition(name=name, project=project, prompt=prompt, schedule=schedule,
                                      task_type=task_type, repo=repo, base_ref=base_ref, enabled=enabled)
        return _call(automations.save, ops, CURRENT_USER.get(), body)

    @mcp.tool()
    def update_automation(automation_id: str, changes: automations.Changes) -> dict:
        """Edit your pool automation. Send only changed fields, replacing a schedule in full. Times are UTC."""
        return _call(automations.save, ops, CURRENT_USER.get(), changes, automation_id)

    @mcp.tool()
    def pause_automation(automation_id: str) -> dict:
        """Pause future UTC runs of your automation. Existing tasks continue."""
        return _call(automations.save, ops, CURRENT_USER.get(), automations.Changes(enabled=False), automation_id)

    @mcp.tool()
    def resume_automation(automation_id: str) -> dict:
        """Resume your automation with the current credential from its next future UTC occurrence."""
        return _call(automations.save, ops, CURRENT_USER.get(), automations.Changes(enabled=True), automation_id)

    @mcp.tool()
    async def run_automation(automation_id: str) -> dict:
        """Run your pool automation once now, even if paused. The UTC schedule stays unchanged."""
        try:
            return await automations.fire(ops, automation_id, CURRENT_USER.get())
        except HTTPException as exc:
            raise ToolError(f"{exc.status_code} {exc.detail}") from None

    @mcp.tool()
    def delete_automation(automation_id: str) -> dict:
        """Delete your UTC schedule. Already submitted tasks are retained."""
        return _call(automations.remove, ops, CURRENT_USER.get(), automation_id)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    def list_automation_runs(automation_id: str, limit: Annotated[int, Field(ge=1, le=200)] = 50,
                             offset: Annotated[int, Field(ge=0)] = 0) -> dict:
        """Read the last 90 days of UTC runs, task IDs, statuses and skip or failure reasons, newest first."""
        return _call(automations.history, ops, CURRENT_USER.get(), automation_id, limit, offset)

    @mcp.tool()
    async def update_inbox_branch(branch: str, files: dict[str, Optional[str]], message: str,
                                  base_commit: Optional[str] = None) -> dict:
        """Update the project's default repository inbox branch. files maps relative paths to full
        UTF-8 contents (null deletes). Pass the 40-digit base_commit you edited to detect conflicts.
        Only fast-forward updates. Concurrent changes are rebased up to three times."""
        from server import inbox_branch
        return await asyncio.to_thread(_call, inbox_branch.update, ops, CURRENT_USER.get(),
                                       branch, files, message, base_commit)

    @mcp.tool()
    def list_models() -> dict:
        """The models the administrator allows for submit_task(model=...), per executor type (claude_code / codex /
        gemini): models, default_model (used when none is named), allowed_efforts and default_effort (Codex), and available (whether an online, usable executor of that type can run a task with a model now).
        用户指定了模型就用 model 参数带上；没指定不要自己选。不在清单里的型号会被拒绝。"""
        return _call(ops.op_list_models, CURRENT_USER.get())

    @mcp.tool()
    def list_events(since: Optional[str] = None, limit: int = 200, ack: Optional[str] = None) -> dict:
        """按 seq 升序读取自己的回执。since 传上一页 next，缺省从同一把 Key 的确认位置读取。
        ack 确认截至该 seq 的所有回执，省略则只读。unacked 是尚未确认的总数。
        所有有权的 finished 回执顶层都带完整 outputs（本单产出文件，字段同 get_task_result：id、name、size、
        mime、status、status_text、download_path，就绪时带短期 download_url 与 url_expires_at，失败时带
        error_code）和 verification（{state: passed | failed | not_tested | unknown,
        reason: denied | no_evidence | reported, passed, failed}）。每页签名短链有预算：最新 20 条 finished
        回执内至多 60 个就绪文件带 download_url；超出预算的就绪文件仍列出且带 links_deferred=true 和需鉴权的
        相对下载路径 download_path（事件顶层带 links_deferred 与 links_hint），可凭当前登录/Key 直接请求
        download_path，或重新调用 get_task_result / list_events 取新的短期链接。失去项目权限或归属不符的
        回执不返回 outputs 与 verification。收到完成回执后，请把 outputs 里 status=ready 的 download_url
        直接以用户可点击的文件链接交给用户；不要自动下载或执行文件。"""
        return _call(ops.op_list_events, CURRENT_USER.get(), since, limit, ack)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    def get_dispatch_policy(project: Optional[str] = None) -> dict:
        """读取全局和归属项目的派单策略、说明、版本与修改时间。"""
        return _call(ops.op_dispatch_policy, CURRENT_USER.get() or {}, project)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    def get_task_rules(project: Optional[str] = None) -> dict:
        """列出项目的任务规则（名称、选用版本、各版本 sha256），供 submit_task 的 prompt_prefix 使用；enabled=false 时该项目不能用。"""
        return _call(ops.op_task_rules, CURRENT_USER.get() or {}, project)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    def get_dispatch_rules(project: Optional[str] = None) -> dict:
        """每次会话开始时调用一次。读取项目当前派单规则。签发给本人的密钥默认使用默认项目（绑定项目），
        可点名本人有权限的其他项目（project）；项目共享连接器密钥默认使用所属项目，只能进所属项目。
        个人接入密钥有多个项目时须指定 project；还没有项目时，rules 说明如何新建。"""
        return _call(ops.op_dispatch_rules, CURRENT_USER.get() or {}, project)

    @mcp.tool()
    def create_upload(name: str, size: int, sha256: str, mime: Optional[str] = None,
                      draft_id: Optional[str] = None) -> dict:
        """Upload an input for a task or an addition. Returns the attachment id, task_id (pass it as
        draft_id for further files of the same submission) and `upload`: either {method: PUT, url, headers} - PUT the bytes
        to url within 15 minutes - or {multipart, part_size, parts}: get part URLs with POST
        /v1/attachments/{id}/parts (HTTP). Then call complete_upload, then submit_task(attachments=[ids]) or append_task(attachments=[ids]).
        UPLOAD_RESTART from a later step: the site changed its storage; call create_upload again and resend the file."""
        user = CURRENT_USER.get() or {}
        owner = ops.input_owner(user)
        return _call(lambda: ops.new_attachment(ops.draft_for(draft_id), "input",
                                                ops.AttachIn(name=name, size=size, sha256=sha256, mime=mime), owner))

    @mcp.tool()
    def complete_upload(attachment_id: str, parts: Optional[list[dict]] = None) -> dict:
        """After the PUT (or all parts: [{n, etag}]) finished: checks the file is in storage, marks it ready."""
        user = CURRENT_USER.get() or {}
        owner = ops.input_owner(user)
        return _call(lambda: ops.finish_upload(ops.uploading(attachment_id, owner=owner), parts))

    @mcp.tool()
    def get_task_status(task_id: str) -> dict:
        """核对要续接的单，将其 id 传给 submit_task 的 continue_from。Task record: status is queued | leased | running | succeeded | failed | cancelled.
        Codex 的 exec_model.models/state 兼容旧版启动信息。核验看 confirmation 和 reported 内同一条的
        model、reasoning_effort、source、at、executor_lease。requested 中的 worker.launch 仅记录工位成功启动
        CLI 时传入的选项。configured/requested 不作确认或计费依据，缺字段即未上报。
        exec_model.card（Claude Code/Codex）：requested_model、requested_effort、actual_model、actual_effort 原值及
        text 中的展示文字；未传参数为「默认(config)」，旧版执行器为「执行器版本过旧，升级后上报」；reporter 为
        reported | waiting | legacy | pending。Claude 实际模型取 system/init，Codex 取本次会话 rollout 的 turn_context。
        本人或本站管理员可见可选 executor.output（最近至多 80 条受控进度、工具状态和测试计数，at 为入库时间）；
        有采样时含 sampled_at 和 processes（name、cpu_percent、可选本轮稳定序号 number）。
        cpu_basis 为 short_window（短窗差值）或 macos_ps（macOS ps），旧版无标记为系统 ps。缺采样不代表空闲。
        若有 recovery_message，recovered_results 列出已找回的各轮 result、outputs 和是否已采用（adopted）。
        Top-level outputs (run tasks): the produced files (id, name, size, mime, status, status_text and, when
        ready, download_path plus a short-lived download_url and url_expires_at; failures an error_code).
        Top-level verification:
        {state: passed | failed | not_tested | unknown, reason: denied | no_evidence | reported, passed, failed}
        normalized from the run's reported test evidence (failed > 0 wins; blocked without failure is
        not_tested; only passed > 0 without failure or blocked is passed; legacy denied Bash is not_tested/denied;
        no record is unknown/no_evidence). Give ready download_url links to the user as clickable files; never
        auto-download or execute them; call again for a fresh link after expiry.
        顶层 can_append（布尔）、append_reason（安全文字）和 additions（按序数组，各 {id, prompt, state, reply, reason, attachments?, forwarded_to?}，
        state=pending|received|done|failed）说明追加是否可用及历史。仅原派单主体可见 append_reason 和附件临时下载地址。管理员可只读查看追加文字和过程。"""
        return _call(ops.op_status, task_id)

    @mcp.tool()
    def get_task_result(task_id: str) -> dict:
        """Result of a task: final_text, branch, commit_sha, exit_code (or error_code / error_msg).
        若有 recovery_message，recovered_results 列出已找回的各轮 result、outputs 和是否已采用（adopted）。
        token_usage: this task's input/output/cache read/cache write tokens and cache_hit_rate (state reported |
        partial | unreported | pending; null counters = not reported). outputs: the files it produced - id, name,
        size, mime, status (ready | uploading | failed | expired | recovery_pending | missing | unavailable),
        status_text and, when ready, download_path (authenticated relative download route) plus a short-lived
        download_url (expires at url_expires_at; call again for a fresh one) or, when unavailable, an
        error_code. delivery: whether the code was delivered (delivered | missing | null), from the push and commit
        only. outputs_delivery (pending | recovered | missing | expired | null) and outputs_note {packed, archive,
        archive_uploaded, not_uploaded, text, uploading (only when > 0: files the worker still uploads in the
        background, added to this task when done)}: files packed into one zip or not uploaded; neither changes status.
        verification: {state: passed | failed | not_tested |
        unknown, reason: denied | no_evidence | reported, passed, failed} from this run's test evidence (failed
        wins; blocked without failure is not_tested; only passed > 0 with no failure and no blocked is passed;
        legacy denied Bash is not_tested/denied; no record is unknown/no_evidence). With the completion receipt,
        give ready download_url links to the user as clickable files; never auto-download or execute them.
        顶层 can_append/append_reason/additions 同 get_task_status；append_reason 和 additions 仅原派单主体可见。
        exec_model: optional, the same bounded projection as get_task_status (actual model and, for Codex, reasoning
        effort from the executor's own reported events; null for inbox tickets; missing fields = 未上报)."""
        return _call(ops.op_result, task_id)

    @mcp.tool()
    async def append_task(task_id: str, prompt: str, idempotency_key: Optional[str] = None,
                    attachments: Optional[list[str]] = None) -> dict:
        """同一件事只允许追加到指定执行单时使用，失败不建单。自动选择追加或续单请用
        submit_task(continue_from=原单号, append_if_active=true)。限原派单主体、同项目。
        排队、备料和运行中均可提交，封口后拒收。单条最多 8000 字，全单最多 32 条。
        attachments 传同一草稿 create_upload + complete_upload 的附件 id，需 task_append_v2 工位。
        成功返回 {task_id, addition: {id, prompt, state, reply, reason, attachments?}, created}。
        同一 idempotency_key 重试返回同一条。Codex 和 Claude Code 等当前命令结束后逐条续跑。
        在 get_task_status 的 additions 中按编号查看回复、附件和可能的转交续单号 forwarded_to。"""
        user = dict(CURRENT_USER.get() or {})
        await ops.safety_policy.mcp(ops, user, prompt)
        body = ops.AppendIn(prompt=prompt, idempotency_key=idempotency_key, attachments=attachments or [])
        result = _call(ops.op_append, task_id, body, user)
        entry_access.submitted(result)
        return result

    @mcp.tool()
    def cancel_task(task_id: str) -> dict:
        """Cancel a task that has not finished yet. With your own client key: only a task you submitted
        (a session key: only a ticket in its own inbox)."""
        return _call(ops.op_cancel, task_id, CURRENT_USER.get())

    @mcp.tool()
    def list_workers(project: Optional[str] = None, diagnostics: bool = False) -> dict:
        """Registered workers with host-wide light_running, heavy_running/heavy_limit and capacity_summary.
        Unrestricted admins see host-wide codex_execution.latest and first_target (gpt-6.3-astra
        with ultra in one completion). Times are first server observations, not installation dates.
        executor_capacity shows physical free/total, available for admission, status_label and optional
        recovery_label (estimate only). A blocked executor cannot take work even if its probe returned ok.
        可用内存: mem_avail_mb / mem_total_mb (from the worker's heartbeat: MemAvailable, or the macOS
        equivalent) and mem_label. Coding, repository and heavy jobs use mem_per_order_mb (1536 by default,
        768 on a machine of 8 GiB or less, which also keeps mem_margin_mb = 256 free: 1 GiB in all).
        Light non-coding jobs without checkout use mem_per_light_order_mb (512 by default).
        mem_available_mb is the lesser of host and shared task cgroup headroom across generations.
        mem_room_mb = max(0, mem_available_mb - mem_margin_mb - mem_young_mb). Only recent leases reserve
        memory: coding jobs for 10 minutes less what they really use, light ones (and jobs an older worker
        does not measure) for 90 s. mem_pressure_high: sustained memory pressure, no new job is taken. Neither mem_total_mb nor the estimate for all live leases (mem_running_mb) limits this budget.
        mem_room_orders and mem_room_light_orders are alternative host-wide counts, never additive.
        mem_light_only means only the latter fit. mem_short means neither fits and available is zero.
        Full executors show 已满. Only otherwise free slots show a memory restriction. When recent
        reservations alone block new work, mem_young counts jobs still holding memory and mem_resume_at
        is the first expiry at which a light task fits (UTC, null if unknown). Otherwise a shortage
        shows measured available memory. Memory notices in mem_status_label and capacity_summary
        use UTC and have English variants ending in _en. Restricted views omit memory figures.
        A missing or stale (>120 s) report or AGENT_RUNTIME_MEM_PER_ORDER_MB=0 disables memory admission.
        Running tasks are unaffected. Disk warnings only warn.
        Workers on the same host share machine counts. Optional checkout_disk shows free_bytes,
        reserved_bytes and available_bytes (null means unknown). For one project, disk_low describes
        one sampled queued checkout only, with need_bytes and shortfall_bytes. sample_fits means
        at least one estimate fits. Unknown data gives no assurance of a fit. warning_2gib is true
        below 2 GiB of physical free space, false at or above 2048 MiB, null if unknown. The legacy
        warning_10gib field mirrors it. Neither the sample nor the warning determines worker availability.
        diagnostics=true (admin only) adds bounded recent facts per worker: per-minute counts over the
        last 30 minutes, last authenticated /w/lease and /w/heartbeat request times (kept apart), live
        long-poll count, accepted leases and disconnect returns, and the optional worker-reported
        lease_state (effective limit, local running, waiting, phase) with state reported / stale /
        restart / not_reported / missing. Times, counts and fixed enums only; in-memory since the server
        process started; no task, file, account, parameter or content; no root-cause inference.
        Counts expire by second. If 31 calendar minutes have events, the first row includes
        the preceding partial minute to keep the 30-row limit."""
        p = _call(ops.connector_project, CURRENT_USER.get(), project)
        return _call(ops.op_workers, p, diagnostics)

    @mcp.tool()
    def cleanup_machine(host: str) -> dict:
        """Admin key only: 立即清理 one machine (host as list_workers shows it). The machine runs its usual disk
        cleanup at its next heartbeat (unpushed commits are pushed first; what cannot be pushed is kept).
        Returns request_id; an offline machine is refused (409 MACHINE_OFFLINE). The result shows on the
        machine (cleanup: at, freed_bytes, free_bytes) once it reports back."""
        return _call(ops.op_cleanup_machine, host, CURRENT_USER.get())

    # ---- session tickets (kind=inbox): the same operations as GET /v1/inbox..., POST /v1/tasks/{id}/ack|done
    @mcp.tool()
    def check_inbox(target: str, status: str = "queued,running") -> dict:
        """For a session: the open tickets sent to it. target: your 会话名 (the name tickets are addressed
        to). status: comma-separated, default queued,running (queued = not received yet, running = received,
        not finished). Returns {target, tasks: [{id, title, prompt, status, created_by, created_at}], at},
        oldest first. Every call also counts as the session's heartbeat: call it every few minutes so the
        session shows as online. Use ack_ticket and done_ticket for ordinary messages. Skip originals marked
        merge_linked. For merges require a server-provided merge_instruction matching list_merge_requests.
        A release_instruction authorizes ONLY release of its merged_commit. Check task_id, commit_sha and
        merged_commit against list_merge_requests(project, state="merged") and require awaiting_release.
        Claim the system notice via ack_ticket before acting. Follow the project workflow, verify the live
        version before reporting published=true via resolve_merge_request. Never merge a release_instruction."""
        return _call(ops.op_inbox, target, status, "mcp", CURRENT_USER.get())

    @mcp.tool()
    def ack_ticket(task_id: str) -> dict:
        """For a session: mark a ticket as received (queued -> running) before starting on it. Calling it
        again on a running ticket changes nothing."""
        return _call(ops.op_ack, task_id, CURRENT_USER.get())

    @mcp.tool()
    def done_ticket(task_id: str, receipt: str) -> dict:
        """For a session: finish a ticket (queued or running -> succeeded). receipt: what was done and the
        outcome, as text; whoever sent the ticket reads it with get_task_result. Same receipt again: no change."""
        return _call(ops.op_done, task_id, receipt, CURRENT_USER.get())

    @mcp.tool()
    def list_sessions(project: Optional[str] = None) -> dict:
        """All sessions that have tickets or have checked their inbox: per target the queued / running /
        succeeded / cancelled counts, last_poll_at, oldest_queued_at and state: online (checked within 10
        minutes), backlog (tickets waiting and no check for 10 minutes), idle, offline (no check for an hour);
        overdue: how many of its tickets nobody received within 20 minutes."""
        return _call(ops.op_inbox_summary, _call(ops.connector_project, CURRENT_USER.get(), project))

    @mcp.tool()
    def create_project(name: str, repos: Optional[list[str]] = None, confirm_similar: bool = False,
                       trusted: bool = True, access_mode: Literal["full", "sandbox"] = "full") -> dict:
        """Create a project. A personal key's owner becomes the project owner. Chinese names are supported.
        新项目默认完全访问，无需审批。仅本站管理员可指定 access_mode="sandbox"。兼容旧客户端，忽略 trusted。
        Full access by default, no approval needed. Only site admins can select sandbox. The legacy trusted flag is ignored.
        새 프로젝트는 승인 없이 기본적으로 전체 접근이 허용됩니다. 이 사이트의 관리자만 샌드박스를 선택할 수 있습니다.
        El acceso total se activa por defecto sin aprobación. Solo los administradores del sitio pueden elegir el entorno aislado.
        返回 access_mode（sandbox 沙箱、full 完全访问）及 trust_pending（有无待审批的完全访问申请）。
        repos 可填 owner/name 或公网 HTTPS、SSH 地址。管理员直接关联，其他人提交后等待审批。
        confirmed_repos 是已确认仓库，repo_requests 列出申请状态。审批通过前不可派到该仓库。
        同名提醒：名字去掉空格、统一全半角、忽略大小写后与已有未归档项目相同时，不会创建，返回 409
        PROJECT_NAME_SIMILAR（完全同名为 PROJECT_EXISTS，只能改名）。你必须先把返回的提示原样告诉用户
        （similar.member=true 表示用户已经在该项目里，直接用那个项目即可）。只有用户看到提示后明确说
        「仍要新建」时，才可再次调用并带 confirm_similar=true；不要自行带这个参数，也可以请用户改名。"""
        return _call(ops.create_for_user, CURRENT_USER.get() or {},
                     ops.ProjectIn(name=name, repos=repos, confirm_similar=bool(confirm_similar),
                                   trusted=trusted, access_mode=access_mode))

    @mcp.tool()
    def request_project_trust(project: str, reason: Optional[str] = None) -> dict:
        """项目已关闭完全访问时，负责人或创建人可用 reason 说明理由并申请开启。不传理由时只查询当前权限和最近一次审批结果。"""
        return _call(ops.project_approvals.request_trust, CURRENT_USER.get(), project, reason)

    @mcp.tool()
    def list_my_projects() -> dict:
        """返回本连接器可用的全部项目。签发给本人的密钥返回本人有权限的全部项目，own 是默认项目（绑定项目），
        可点名其他可用项目；项目共享连接器密钥只有所属项目。派单授权受限时只返回授权的项目。
        dispatcher 是本连接器的派单人名称；每个项目的 opening 是该项目的开场白。
        每个项目带 access_mode（sandbox 沙箱、full 完全访问）、trust_pending 和 trust_request（最近审批结果），
        以及 code_defaults（编程单默认用哪个仓库、哪个分支、是否自动推送，summary 一行，note 为提示）、
        repos（自动认项目的仓库）、confirmed_repos（允许派单的全部仓库）、repo_requests（关联申请）、default_repo（编程单没带仓库时用的默认仓库，空＝不补；不影响按仓库认项目）、default_base_ref
        （默认基础分支，空＝不设）、default_push（编程单默认推送）：设了的项目派编程单可以不带 repo、base_ref、push。
        新聊天第一次派单前先调用它，向用户说明「你是谁（dispatcher）、能派到哪些项目」；用户没指定项目
        而可用项目不止一个时，先问派到哪个项目，再派单。projects 为空时会多返回 next，按它告诉用户。能新建时说「您还没有项目，可以直接新建一个，
        告诉我项目名称就行」，用户给出名称就调用 create_project；用户已经说了要做什么任务时，先建议一个项目名，
        用户同意就新建并接着派单，这时不要提管理员。只有用户想加入别人已有的项目时，才说请那个项目的负责人或管理员添加。"""
        return _call(ops.op_my_projects, CURRENT_USER.get())

    @mcp.tool()
    def create_project_session(name: str, project: Optional[str] = None, machine: Optional[str] = None,
                               adapter: Adapter = None, note: Optional[str] = None,
                               role: Optional[str] = None, display_name: Optional[str] = None,
                               where: Optional[str] = None, owner: Optional[str] = None) -> dict:
        """Create an employee. name is the stable code. Supply role (required, one sentence).
        Suggested display_name: 项目-职责-序号. Omit machine and adapter for automatic selection.
        还没有项目时，先问用户项目名称，用 create_project 新建，再创建员工。"""
        fields = ops.StaffFields(role=role, display_name=display_name, where=where, owner=owner)
        return _call(ops.connector_session, CURRENT_USER.get(), project, name, machine, adapter, note, False, fields)

    @mcp.tool()
    def close_project_session(name: str, project: Optional[str] = None) -> dict:
        """Close a project session permanently. Queued tasks fail and the name stays reserved."""
        return _call(ops.connector_session, CURRENT_USER.get(), project, name, None, None, None, True)

    @mcp.tool()
    def list_projects(project: Optional[str] = None) -> dict:
        """本连接器可用的项目：签发给本人的密钥返回本人有权限的全部项目（默认项目见 own，可点名其他项目），
        项目共享连接器密钥只有所属项目；传 project 只返回该项目。每个项目含 sessions（进行中的项目会话）、
        queued、running、archived，以及 code_defaults（编程单默认仓库 · 分支 · 自动推送）、repos、default_repo、default_base_ref、default_push。
        projects 为空时，调用 list_my_projects，按返回的 next 告诉用户。"""
        p = _call(ops.connector_project, CURRENT_USER.get(), project)
        result = _call(ops.op_projects, CURRENT_USER.get())
        if p:
            result["projects"] = [r for r in result["projects"] if r["name"] == p]
        return result

    @mcp.tool()
    def list_project_sessions(project: Optional[str] = None) -> dict:
        """The project sessions you can use: lasting agent sessions of a project, each on one machine and one
        executor. Per session: name, full_name (<project>/<name>), worker_label, adapter, turns, queued,
        running, last_task, state: idle | busy | offline (its machine) | closed. submit_task(session=name)
        continues one."""
        return _call(ops.op_psessions, _call(ops.connector_project, CURRENT_USER.get(), project), CURRENT_USER.get())

    @mcp.tool()
    async def redirect_ticket(task_id: str, target: Optional[str] = None, to_run: bool = False,
                        adapter: Adapter = None) -> dict:
        """For whoever sent a ticket that nobody has received yet (status queued, e.g. one shown as overdue):
        send it to another session (target: that 会话名), or make it a run task that a worker runs
        (to_run=true; adapter optional). Give one of the two. Another session: the ticket keeps its id. A run
        task: the ticket is closed (CONVERTED) and a new run task with the same text, sender and files is
        returned (converted_from = the ticket)."""
        user = dict(CURRENT_USER.get() or {})
        body = ops.RedirectIn(target=target, to_run=to_run, adapter=adapter)
        if prompt := _call(ops.conversion_input, task_id, body, user):
            entry_access.task_call()
            await ops.safety_policy.mcp(ops, user, prompt)
        result = _call(ops.op_redirect, task_id, body, user)
        entry_access.submitted(result)
        return result

    @mcp.tool()
    def list_tasks(status: Optional[str] = None, to: Optional[str] = None, submitter: Optional[str] = None,
                   limit: int = 50, overdue: Optional[bool] = None, project: Optional[str] = None) -> dict:
        """查找要续接的单，将其 id 传给 submit_task 的 continue_from。For whoever submits tasks: follow their progress. Newest first, light rows (no prompt / result:
        get_task_status and get_task_result have those). status: comma-separated (queued, leased, running,
        succeeded, failed, cancelled). to: inbox:<会话名> or worker:<worker id>. submitter: the name given
        at submit_task. limit: default 50. overdue=true: only tickets no session received within 20 minutes
        (redirect_ticket sends one elsewhere). Rows carry last_output_at: when a running task last said anything.
        project: only that project's tasks (a shared connector key always sees only its own project)."""
        return _call(lambda: ops.op_list_tasks(status=status, to=to, submitter=submitter, limit=limit,
                                               overdue=overdue, project=project))

    @mcp.tool()
    def list_merge_requests(project: str, state: str = "pending", limit: int = 50) -> dict:
        """项目负责人（及管理员）用：列出该项目的待合并记录，按完成时间从早到晚。state: pending（默认，待合并）|
        merged | returned（已退回，不算待合并，新退回的在前）| void | all。每条含 task_id、title、submitter（派单人）、by_lead（是否负责人自己派的）、
        repo、base_ref、base_commit、branch、commit_sha、finished_at、tests（执行器测试结论摘要，可空）、
        failed_tests（最近一次合并没过的测试、报错和机器，没有时不带）、state、
        new_commits（有新提交）、overdue（有人请求合并、超过 30 分钟没有结果，排在最前）、inbox_requests（收件单编号、派单人留言及是否要求发布）。
        项目绑定的负责人会话可查转交给自己的记录。按 notice_id 核对合并提醒。收到 release_instruction 时，
        只核对 state=merged 且 awaiting_release=true 的对应交付及 merged_commit，不要再次合并。
        负责人会话处理后用 resolve_merge_request 回填。"""
        return _call(merge_queue.op_list, CURRENT_USER.get(), project, state, limit)

    @mcp.tool()
    def resolve_merge_request(task_id: str, state: str, note: Optional[str] = None,
                              merged_commit: Optional[str] = None, expected_commit: Optional[str] = None,
                              published: bool = False) -> dict:
        """项目负责人（及管理员）回填一条待合并的结果。state: merged（可带 merged_commit，合并后的提交号）|
        returned（退回，必须带 note 写原因；派单人会收到回执，按原因用 continue_from 接着改）| void（作废，
        不需要合并）。转交的请求用当前 task_id，负责人会话回填合并须提供核实的完整源提交号 expected_commit
        和合并后完整提交号 merged_commit。明确要求发布且实际发布成功才传 published=true。没过的测试在最新主分支上
        单独跑同一条，主分支也不过的算原有失败，不挡合并，在 note 写「主分支原有失败 N 条，未新增」。冲突无法解决、
        有新增失败或提交号不符时直接退回，逐条说明原因。退回后同一派单人修好重交，系统自动按原请求重新请求。已退回的记录可以补填 merged 或 void，会留操作记录；
        代码已在目标分支上的由系统自动改为 merged。同一结果重复调用是幂等的（changed=false）。错误码：
        403 MERGE_LEAD_REQUIRED、404 MERGE_REQUEST_NOT_FOUND、400 BAD_STATE / NOTE_REQUIRED / BAD_COMMIT。"""
        return _call(merge_queue.op_resolve, CURRENT_USER.get(), task_id, state, note, merged_commit,
                     expected_commit, published)

    @mcp.tool()
    def get_project_board(project: str, window: str = "24h") -> dict:
        """只读：一次看清一个项目现在怎么样（与管理台「项目页」同一份数据），给负责人的 AI 用。window: 24h（默认）|
        3d | 7d，只影响 members 里的计数。返回 counts（在跑 / 排队 / 待合并张数）、code_defaults（编程单默认）、
        active（进行中：派单人、机器、已跑秒数 running_s、最近输出 last_output_at、排队原因 queue_reason_text）、
        members（按派单人：sent / succeeded / failed / no_changes / running、latest、recent 最近 20 张）、
        merge（待合并）、finished（最近 50 张已结束的单，失败的带 reason）。state=no_changes 是「未交付改动」，多半在等
        派单人决定，不算失败。权限：管理员看所有项目、项目负责人看自己负责的项目，都是全部内容（view=full）；项目成员
        （view=member）自己的单看全部，别人的单只有标题、派单人、状态和时间，merge 只含自己的单；不在项目里返回
        403 PROJECT_FORBIDDEN。人只给显示名和成员 ID，不含邮箱和密钥。"""
        return _call(project_board.op_board, CURRENT_USER.get(), project, window)

    async def controller_call(tool, project, **body):
        try:
            return await controller.invoke(ops, CURRENT_USER.get() or {}, project, tool, body)
        except HTTPException as exc:
            entry_access.error(exc.detail["error_code"], tool_status=exc.status_code)
            detail = exc.detail
            if detail["error_code"] == "CONTROLLER_STALE":
                detail = detail | {"next_tool": "get_project_brief"}
            raise ToolError(f"{exc.status_code} {json.dumps(detail, ensure_ascii=False)}") from None

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def get_controller(project: str) -> dict:
        """第一步，查看主控、交接序号和报到期限。First check the seat and deadline, then use take_controller."""
        return await controller_call("get_controller", project)

    @mcp.tool()
    async def take_controller(project: str, client_type: Literal["claude_desktop", "roan_ide", "pool"],
                              session_id: str, model: str, force: StrictBool = False,
                              expected_sequence: Optional[StrictInt] = None) -> dict:
        """第二步，在独立连接接手，返回档案、在办状态、上次说明及待处理收件单和合并请求。
        仅本人明确要求抢占时传 force 和刚读取的 expected_sequence。巡检不可抢占。
        Take a free or expired seat. Keep this connection, session_id and returned sequence for renew_controller,
        controller_action and updates. Force only on explicit human instruction with the observed sequence."""
        body = dict(client_type=client_type, session_id=session_id, model=model, force=force)
        if expected_sequence is not None:
            body["expected_sequence"] = expected_sequence
        return await controller_call("take_controller", project, **body)

    @mcp.tool()
    async def renew_controller(project: str, session_id: str, sequence: StrictInt,
                               quota_exhausted: StrictBool = False) -> dict:
        """接手后每隔时限的三分之一报到。序号失效立即停止，读取交接说明。
        Renew before the deadline. Report quota_exhausted only on confirmed exhaustion.
        On CONTROLLER_STALE stop and call get_project_brief."""
        return await controller_call("renew_controller", project, session_id=session_id, sequence=sequence,
                                     quota_exhausted=quota_exhausted)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def get_project_brief(project: str) -> dict:
        """读取完整档案、在办单最新状态和交接说明。Read the live brief and its version before writing."""
        return await controller_call("get_project_brief", project)

    @mcp.tool()
    async def update_project_brief(project: str, session_id: str, sequence: StrictInt, version: StrictInt, changes: dict) -> dict:
        """仅传要改的栏。决定只追加，用户原话放 quote。版本冲突先核对 current 再重试。
        Patch goal, in_progress [{task_id,note}], awaiting_user, next_check (UTC), decisions
        [{source:user,quote} or {source:controller,text}, optional supersedes]. Review current on conflict."""
        return await controller_call("update_project_brief", project, session_id=session_id, sequence=sequence,
                                     version=version, changes=changes)

    @mcp.tool()
    async def controller_action(project: str, session_id: str, sequence: StrictInt, action: str, arguments: dict) -> dict:
        """接手后用此工具查单、派单、追加和发收件单。仅自动合并发布项目可请求和回填。其余事项记入等负责人处理。
        After takeover use list_tasks(status?,limit?), get_task_status/get_task_result(task_id),
        submit_task(prompt,title?,adapter?,task_type?,priority?,continue_from?,idempotency_key?),
        append_task(task_id,prompt), send_ticket(target,prompt), list_merge_requests({}),
        request_merge_release(task_id,target,expected_commit) or
        resolve_merge_request(task_id,expected_commit,state,note?,merged_commit?,published?)."""
        return await controller_call("controller_action", project, session_id=session_id, sequence=sequence,
                                     action=action, arguments=arguments)

    @mcp.tool()
    async def hand_over_controller(project: str, session_id: str, sequence: StrictInt, version: Optional[StrictInt] = None,
                                   note: Optional[str] = None, abandon: StrictBool = False) -> dict:
        """最后带档案版本和交接说明交班，或用 abandon=true 放弃席位。
        Finish with the brief version and a handover note, or abandon the seat without a note."""
        return await controller_call("hand_over_controller", project, session_id=session_id, sequence=sequence,
                                     version=version, note=note, abandon=abandon)

    # builds the session manager; we route to it ourselves so it sits behind BearerGuard at /mcp
    # (in mcp 2.x transport_security is given here; it ends up in the session manager used below)
    mcp.streamable_http_app(stateless_http=True, json_response=True,
                            transport_security=transport_security(public_host))
    from server import media   # list_media_models / generate_image / generate_video
    media.register_mcp(mcp, CURRENT_USER, _call, ToolAnnotations)

    # MCP 2 builds fresh initialization options for each stateless request. Keep shared server
    # metadata immutable so concurrent connectors never see each other's rules.
    server = mcp.session_manager.app
    init_options = server.create_initialization_options

    def project_options(*args, **kwargs):
        options = init_options(*args, **kwargs)
        # only our own notes carry the site's name; the project's rules are the customer's words
        if (CURRENT_USER.get() or {}).get("dispatch_parent"):
            options.instructions = current_rules()
            return options
        options.instructions = site_brand.current().text(options.instructions.removesuffix(RULE_HINT)) + current_rules()
        return options

    server.create_initialization_options = project_options
    return mcp, BearerGuard(StreamableHTTPASGIApp(mcp.session_manager), auth, ops)


class DeferredEndpoint:
    """Keep the SDK and tool schemas out of HTTP startup. One manager owns all requests in a lifespan."""

    def __init__(self, ops, auth):
        self.ops, self.auth = ops, auth
        self._lock = threading.Lock()
        self._pair = None
        self._manager = None
        self._stop = None

    def load(self):
        with self._lock:
            if self._pair is None:
                self._pair = build(self.ops, self.auth)
            return self._pair

    @asynccontextmanager
    async def lifespan(self):
        self._stop = asyncio.Event()
        try:
            yield
        finally:
            self._stop.set()
            if self._manager is not None:
                await asyncio.gather(self._manager, return_exceptions=True)
                self._manager = None
                self._pair = None  # MCP session managers can only run once.
            self._stop = None

    def warmup(self):
        """Called after bind. An early client and the background load share one manager."""
        if self._stop is None or self._stop.is_set() or self._manager is not None:
            return
        self._ready = asyncio.get_running_loop().create_future()
        self._manager = asyncio.create_task(self._serve(self._ready))

    async def _serve(self, ready):
        try:
            server, endpoint = await asyncio.to_thread(self.load)
            async with server.session_manager.run():
                ready.set_result(endpoint)
                await self._stop.wait()
        except Exception as exc:
            if not ready.done():
                # A failed warm-up must not poison subsequent requests. There may be
                # no client yet to observe the exception on this particular future.
                self._manager = self._pair = None
                ready.set_exception(exc)
                ready.exception()
                logging.getLogger(__name__).warning("MCP initialization failed: %s", type(exc).__name__)
            else:
                raise

    async def __call__(self, scope, receive, send):
        # No await between checking and publishing the shared future. A disconnected
        # first client must not cancel initialization for the next connection.
        self.warmup()
        endpoint = await asyncio.shield(self._ready)
        await endpoint(scope, receive, send)
