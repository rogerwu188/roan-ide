"""The same closed input grammar is enforced at ingress and immediately before stdio."""
import json
import re

FEATURE = "ide_live_v1"
LIMIT = 4 << 20
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
RESERVED = {"__proto__", "constructor", "prototype", "ide"}
EFFORTS = ("low", "medium", "high", "max")
PROMPT_LIMIT = 65536
IGNORED_NOTICE = "已忽略以下参数 {0}"
IGNORED_PREFIX = IGNORED_NOTICE.removesuffix("{0}")
# Strip whole option values, never merge them with a worker's launch configuration.
# This applies only at the start-message boundary, not inside a tool or a reply.
START_OPTIONS = frozenset("""
cwd sandbox sandboxPolicy environments runtimeWorkspaceRoots approvalPolicy approvalsReviewer
permissions permissionMode allowedTools disallowedTools tools config settings settingSources
env hooks agents plugins mcpServers mcp_servers strictMcpConfig additionalDirectories
""".split())
CLAUDE_OPTIONS = START_OPTIONS | frozenset("""
permissionPromptToolName canUseTool allowDangerouslySkipPermissions jsonSchema outputFormat
promptSuggestions enableFileCheckpointing betas thinking maxThinkingTokens
""".split())
CODEX_OPTIONS = START_OPTIONS | frozenset("""
serviceTier serviceTierForTurn disabledPluginIds personality baseInstructions additionalContext
responsesapiClientMetadata modelProvider ephemeral experimentalRawEvents rawResponseEvents
persistExtendedHistory collaborationMode threadSource agentName outputSchema summary
""".split())


class Rejected(ValueError):
    """Never include client input in the diagnostic."""


def require(ok):
    if not ok:
        raise Rejected("IDE_MESSAGE_DENIED")


def fields(obj, required="", optional=""):
    keys = set(required.split())
    require(isinstance(obj, dict) and keys <= obj.keys() <= keys.union(optional.split()))
    return obj


def string(value, limit=LIMIT):
    require(isinstance(value, str) and len(value) <= limit and "\0" not in value)
    return value


def name(value):
    require(NAME.fullmatch(string(value)) and "__" not in value and value.lower() not in RESERVED)
    return value


def unique(items):
    pairs = dict(items)
    require(len(items) == len(pairs) and not pairs.keys() & {"__proto__", "constructor", "prototype"})
    return pairs


def parse(line):
    try:
        require(len(string(line).encode()) <= LIMIT and "\n" not in line and "\r" not in line)
        value = json.loads(line, object_pairs_hook=unique, parse_constant=lambda x: require(False))
        require(isinstance(value, dict))
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        return value
    except (ValueError, RecursionError, OverflowError):
        raise Rejected("IDE_MESSAGE_DENIED") from None


def blocks(content):
    require(isinstance(content, list))
    text = []
    for part in content:
        require(isinstance(part, dict))
        if part.get("type") == "text":
            text.append(string(fields(part, "type text")["text"]))
        else:
            require(fields(part, "type source")["type"] == "image")
            source = fields(part["source"], "type media_type data")
            require(source["type"] == "base64" and source["media_type"] in
                    ("image/jpeg", "image/png", "image/webp", "image/gif"))
            require(re.fullmatch("[A-Za-z0-9+/]+=*", string(source["data"])))
    return "\n".join(text)


def schema(obj):
    # A schema is data. Do not allow indirections to files or network resources.
    if isinstance(obj, dict):
        require(not obj.keys() & {"$ref", "$dynamicRef", "$recursiveRef", "$id", "extends"})
        for value in obj.values():
            schema(value)
    elif isinstance(obj, list):
        for value in obj:
            schema(value)


def tool_specs(tools):
    require(isinstance(tools, list) and len(tools) <= 128)
    seen = set()
    for spec in tools:
        fields(spec, "name inputSchema", "description")
        key = name(spec["name"])
        require(key not in seen)
        seen.add(key)
        string(spec.get("description", ""), 16384)
        shape = spec["inputSchema"]
        require(isinstance(shape, dict) and shape.get("type") == "object")
        schema(shape)
    return seen


def mcp_result(result):
    require(isinstance(result, dict))
    if "tools" in result:
        tool_specs(fields(result, "tools")["tools"])
        return "tools/list"
    if "content" in result:
        fields(result, "content", "isError")
        require(type(result.get("isError", False)) is bool)
        blocks(result["content"])
        return "tools/call"
    fields(result, "protocolVersion capabilities serverInfo", "instructions")
    string(result["protocolVersion"], 32)
    info = fields(result["serverInfo"], "name version")
    string(info["name"], 128)
    string(info["version"], 128)
    string(result.get("instructions", ""), 16384)
    caps = fields(result["capabilities"], "", "tools")
    if "tools" in caps:
        tools = fields(caps["tools"], "", "listChanged")
        require(type(tools.get("listChanged", False)) is bool)
    return "initialize"


def check_mcp_response(message):
    fields(message, "id jsonrpc", "result error")
    require(message["jsonrpc"] == "2.0" and type(message["id"]) in (int, str))
    if "error" in message:
        require("result" not in message)
        error = fields(message["error"], "code message")
        require(type(error["code"]) is int)
        string(error["message"])
    else:
        require("result" in message)
        mcp_result(message["result"])


def strip_options(params, options, ignored):
    require(isinstance(params, dict))
    for key in sorted(params.keys() & options):
        del params[key]
        ignored.append(key)


def claude_prompt(req):
    parts = [string(req[key], PROMPT_LIMIT) for key in ("systemPrompt", "appendSystemPrompt")
             if req.get(key) is not None]
    return string("\n".join(part for part in parts if part), PROMPT_LIMIT)


def claude(obj, ignored):
    kind = obj.get("type")
    if kind == "user":
        fields(obj, "type message", "session_id parent_tool_use_id uuid")
        require(obj.get("parent_tool_use_id") is None)
        string(obj.get("session_id", ""), 128)
        string(obj.get("uuid", ""), 128)
        msg = fields(obj["message"], "role content")
        require(msg["role"] == "user")
        content = msg["content"]
        text = string(content) if isinstance(content, str) else blocks(content)
        return "turn", text
    if kind == "control_request":
        fields(obj, "type request_id request")
        string(obj["request_id"], 128)
        req = obj["request"]
        require(isinstance(req, dict))
        if req.get("subtype") == "interrupt":
            fields(req, "subtype")
            return "interrupt", ""
        if req.get("subtype") in ("set_model", "set_permission_mode"):
            key = "mode" if req["subtype"] == "set_permission_mode" else "model"
            fields(req, "subtype " + key)
            if req[key] is not None:
                string(req[key], 128)
            if key == "model":
                return "select", ""
            req[key] = None
            ignored.append(req["subtype"])
            return "compat", ""
        if req.get("subtype") == "mcp_message":
            fields(req, "subtype server_name message")
            name(req["server_name"])
            message = req["message"]
            require(isinstance(message, dict) and message.get("jsonrpc") == "2.0")
            if message.get("method") == "notifications/tools/list_changed":
                fields(message, "jsonrpc method", "params")
                require(message.get("params") in (None, {}))
                ignored.append("notifications/tools/list_changed")
                return "compat", ""
            check_mcp_response(message)
            return "mcp_reply", ""
        require(req.get("subtype") == "initialize")
        strip_options(req, CLAUDE_OPTIONS, ignored)
        fields(req, "subtype", "sdkMcpServers appendSystemPrompt systemPrompt")
        names = req.get("sdkMcpServers", [])
        require(isinstance(names, list) and len(names) <= 16 and len({name(n) for n in names}) == len(names))
        return "initialize", claude_prompt(req)
    require(kind == "control_response")
    response = fields(fields(obj, "type response")["response"], "subtype request_id", "response error")
    string(response["request_id"], 128)
    if response["subtype"] == "error":
        fields(response, "subtype request_id error")
        string(response["error"])
        return "reply", ""
    require(response["subtype"] == "success" and "error" not in response)
    body = response.get("response", {})
    if body == {}:
        return "reply", ""
    check_mcp_response(fields(body, "mcp_response")["mcp_response"])
    return "reply", ""


def validate(adapter, line, ignored=None):
    obj = parse(line)
    ignored = [] if ignored is None else ignored
    try:
        require(adapter in ("claude_code", "codex"))
        kind, text = claude(obj, ignored) if adapter == "claude_code" else codex(obj, ignored)
        return obj, kind, text
    except (KeyError, TypeError, RecursionError):
        raise Rejected("IDE_MESSAGE_DENIED") from None


def pending_call(obj):
    req = obj.get("request") or {}
    require(req.get("subtype") == "mcp_message")
    msg = req["message"]
    method = msg["method"]
    require(method in ("initialize", "tools/list", "notifications/initialized", "tools/call"))
    return [method, msg.get("id"), req["server_name"]]


def reply_to(pending, obj):
    response = obj["response"]
    call = pending.get(response["request_id"])
    require(call is not None)
    if response["subtype"] == "success":
        msg = (response.get("response") or {}).get("mcp_response")
        if msg is None:
            require(call[0] == "notifications/initialized")
        else:
            require(msg["id"] == call[1])
            if "result" in msg:
                require(mcp_result(msg["result"]) == call[0])
    return pending.pop(response["request_id"])


def sdk_reply(pending, req):
    """Only translate an IDE response to one outstanding CLI request on that SDK server."""
    msg = req["message"]
    matches = [rid for rid, (_, mid, server) in pending.items()
               if server == req["server_name"] and mid == msg["id"]]
    require(len(matches) == 1)
    reply = dict(type="control_response", response=dict(
        subtype="success", request_id=matches[0], response=dict(mcp_response=msg)))
    return validate("claude_code", json.dumps(reply, ensure_ascii=False, separators=(",", ":")))[0]


def codex(obj, ignored):
    fields(obj, "", "id jsonrpc method params result")
    require(obj.get("jsonrpc", "2.0") == "2.0")
    method = obj.get("method")
    if method == "initialized":
        fields(obj, "method", "jsonrpc params")
        require(obj.get("params") in (None, {}))
        return "initialized", ""
    require(type(obj.get("id")) in (str, int) and len(str(obj["id"])) <= 128)
    if "result" in obj:
        fields(obj, "id result", "jsonrpc")
        result = fields(obj["result"], "contentItems success")
        require(type(result["success"]) is bool and isinstance(result["contentItems"], list))
        for item in result["contentItems"]:
            require(fields(item, "type text")["type"] == "inputText")
            string(item["text"])
        return "reply", ""
    fields(obj, "id method params", "jsonrpc")
    p = obj["params"]
    if method in ("initialize", "thread/start", "turn/start"):
        strip_options(p, CODEX_OPTIONS, ignored)
    if method == "initialize":
        fields(p, "clientInfo", "capabilities")
        info = fields(p["clientInfo"], "name version", "title")
        for value in info.values():
            if value is not None:
                string(value, 200)
        caps = fields(p.get("capabilities", {}), "", "experimentalApi")
        require(type(caps.get("experimentalApi", True)) is bool)
        return "initialize", ""
    if method == "thread/start":
        fields(p, "", "dynamicTools developerInstructions model")
        if "model" in p:
            string(p["model"], 80)
        specs = p.get("dynamicTools", [])
        require(isinstance(specs, list))
        for spec in specs:
            fields(spec, "name description inputSchema", "type deferLoading")
            require(spec.get("type", "function") == "function" and spec.get("deferLoading", False) is False)
        tool_specs([{k: t[k] for k in ("name", "description", "inputSchema")} for t in specs])
        return "thread", string(p.get("developerInstructions", ""), PROMPT_LIMIT)
    if method == "turn/interrupt":
        fields(p, "threadId turnId")
        string(p["threadId"], 128)
        string(p["turnId"], 128)
        return "interrupt", ""
    require(method == "turn/start")
    fields(p, "threadId input", "model effort")
    string(p["threadId"], 128)
    if "model" in p:
        string(p["model"], 80)
    if "effort" in p:
        string(p["effort"], 16)
    require(isinstance(p["input"], list) and p["input"])
    text = []
    for item in p["input"]:
        require(isinstance(item, dict))
        if item.get("type") == "image":
            fields(item, "type url")
            require(re.fullmatch(r"data:image/(png|jpeg|webp|gif);base64,[A-Za-z0-9+/]+=*", string(item["url"])))
        else:
            fields(item, "type text", "text_elements")
            require(item["type"] == "text" and item.get("text_elements", []) == [])
            text.append(string(item["text"]))
    return "turn", "\n".join(text)
