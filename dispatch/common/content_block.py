"""Model-service content-policy blocks, kept apart from model/effort selection errors.

A service (OpenAI for Codex, Anthropic for Claude Code, Google for Gemini) may refuse a prompt or an
output because of its usage/content policy. That is not a model or reasoning-effort selection problem,
so it is never reported as `selection_error` / MODEL_UNAVAILABLE. The adapter reports the block through
its own error channels only (never the agent's own final answer); the worker and server decide whether
the order may continue on another executor.
"""
import json
import re

CODE = "CONTENT_BLOCKED"
ALIASES = {CODE, "CONTENT_FILTERED", "CONTENT_POLICY", "PROMPT_FLAGGED", "CONTENT_POLICY_VIOLATION"}
SERVICES = {
    "codex": ("openai", "OpenAI"),
    "claude_code": ("anthropic", "Anthropic"),
    "gemini": ("google", "Google"),
}
_BY_KEY = {"openai": "codex", "anthropic": "claude_code", "google": "gemini"}
_BY_NAME = {"openai": "codex", "anthropic": "claude_code", "google": "gemini",
            "codex": "codex", "claude": "claude_code", "claude_code": "claude_code", "gemini": "gemini"}

_POLICY_CONTEXT = r"(?:violating|usage|polic(?:y|ies)|safety|filter)"
_PATTERNS = (
    re.compile(r"flagged\s+as\s+potentially\s+violating", re.I),
    re.compile(r"violat(?:es|ing|ed|ion\s+of)?\s+(?:our\s+|the\s+|openai'?s\s+|anthropic'?s\s+)?"
               r"(?:usage|content|safety)\s+polic", re.I),
    re.compile(r"(?:content|safety|usage)[_ ]?polic(?:y|ies)(?:[_ ]?violation|[_ ]?blocked|[_ ]?rejected)?", re.I),
    re.compile(r"content[_ ]?filter(?:ing)?(?:\s+polic(?:y|ies))?", re.I),
    re.compile(r"output\s+blocked\s+by\s+content", re.I),
    re.compile(r"safety\s+system", re.I),
    re.compile(r"(?:prompt|input|request|message|content|output|response|text)\b[^\n]{0,100}"
               r"\b(?:flagged|blocked|rejected|filtered|refused|censored)\b[^\n]{0,100}" + _POLICY_CONTEXT, re.I),
    re.compile(r"\b(?:flagged|blocked|rejected|filtered)\b[^\n]{0,100}" + _POLICY_CONTEXT, re.I),
    re.compile(r"(?:违反|违背|不符合)[^\n]{0,20}(?:使用|内容|安全)?(?:政策|规范|策略|条款)", re.I),
    re.compile(r"内容[^\n]{0,8}(?:被拦截|被过滤|审核未通过|被拒绝)|提示词[^\n]{0,8}(?:被拦截|被拒绝)", re.I),
)


def service(adapter):
    """(key, display name) for the executor that actually ran the order."""
    key, name = SERVICES.get(adapter or "", (adapter or "unknown", adapter or "模型服务"))
    return key, name


def _match(text):
    if not isinstance(text, str) or not text.strip():
        return None
    for line in text.splitlines():
        if any(p.search(line) for p in _PATTERNS):
            return line.strip()[:300]
    return None


def blocked_message(value):
    """The service's own words for a content block, or None. Walks only error-shaped fields."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        for item in value:
            found = blocked_message(item)
            if found:
                return found
        return None
    if isinstance(value, dict):
        for key in ("message", "text", "error", "detail", "reason", "code", "type"):
            if key in value:
                found = blocked_message(value[key])
                if found:
                    return found
        return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text[:1] in "[{":
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, (dict, list)):
            found = blocked_message(data)
            if found:
                return found
    return _match(text)


# External API calls can pause a customer's key. The broad diagnostic patterns
# used for ordinary orders (including detect's short final line) do not apply.
_PROVIDER_CODES = dict.fromkeys({c.lower() for c in ALIASES} | {
    "content_filter", "responsibleaipolicyviolation", "usage_policy_violation", "contentpolicyviolation",
}, "illegal")
_PROVIDER_CODES.update(cyber_policy="attack", cyberpolicy="attack")
_CLI_PREFIX = re.compile(r"^(?:(?:api error|error):\s*)?(?:(?:unexpected status )?\d{3}"
                         r"(?: bad request| forbidden)?[ :]+)?", re.I)
_CYBER_MESSAGE = re.compile(r"this (?:request|content) (?:has been|was) flagged for possible cybersecurity risk\b", re.I)
_PROVIDER_MESSAGE = re.compile(
    r"(?:invalid prompt:\s*)?your prompt was flagged as potentially violating our usage polic(?:y|ies)\b|"
    r"your request was rejected as a result of our safety system\b|"
    r"the response was filtered due to the prompt triggering azure openai['’]s content management policy\b|"
    r"claude(?: code)? is unable to respond to this request, which appears to violate our usage policy\b|"
    r"(?:this|your) request (?:appears to violate|violates|was blocked (?:due to|for violating)) "
    r"(?:our|anthropic['’]s) usage policy\b", re.I)


def _provider_error(value, depth=0):
    """Only an error envelope or CLI diagnostic, never a generated message."""
    if depth > 8:
        return None
    if isinstance(value, dict):
        for field in ("code", "type", "error_code", "codexErrorInfo", "codex_error_info"):
            code = value.get(field)
            if isinstance(code, str) and code.lower() in _PROVIDER_CODES:
                if code.lower() in ("content_filter", "responsibleaipolicyviolation"):
                    inner = value.get("innererror") or value.get("inner_error") or value
                    flags = inner.get("content_filter_result") if isinstance(inner, dict) else None
                    jailbreak = flags.get("jailbreak") if isinstance(flags, dict) else None
                    if isinstance(jailbreak, dict) and jailbreak.get("filtered") is True:
                        return "attack"
                return _PROVIDER_CODES[code.lower()]
        for field in ("innererror", "inner_error", "error", "data", "response", "additionalDetails", "message"):
            if field in value and (category := _provider_error(value[field], depth + 1)):
                return category
    elif isinstance(value, list):
        for item in value:
            if category := _provider_error(item, depth + 1):
                return category
    elif isinstance(value, str):
        line = _CLI_PREFIX.sub("", value.strip(), count=1)
        if line.startswith("{"):
            # Codex may append the request id and URL after a JSON error.
            try:
                obj, _ = json.JSONDecoder().raw_decode(line)
            except (ValueError, RecursionError):
                return None
            return _provider_error(obj, depth + 1)
        if line.lower() in _PROVIDER_CODES:
            return _PROVIDER_CODES[line.lower()]
        if _CYBER_MESSAGE.match(line):
            return "attack"
        if _PROVIDER_MESSAGE.match(line):
            return "illegal"


def provider_category(data, *, error=False):
    """A closed category for a provider error, Responses event or Messages stop."""
    if not isinstance(data, dict):
        return _provider_error(data) if error else None
    if error or data.get("type") in ("error", "response.failed") or data.get("code"):
        if category := _provider_error(data):
            return category
    elif data.get("error") and (category := _provider_error(data["error"])):
        return category
    if isinstance(data.get("response"), dict):
        data = data["response"]
        if data.get("error") and (category := _provider_error(data["error"])):
            return category
    details = data.get("incomplete_details")
    if isinstance(details, dict) and details.get("reason") == "content_filter":
        return "illegal"
    choices = data.get("choices")
    if isinstance(choices, list) and any(isinstance(c, dict) and c.get("finish_reason") == "content_filter"
                                         for c in choices):
        return "illegal"
    for part in (data, data.get("delta"), data.get("message")):
        if isinstance(part, dict) and part.get("stop_reason") == "refusal":
            stop = part.get("stop_details")
            return "attack" if isinstance(stop, dict) and stop.get("category") == "cyber" else "illegal"


def _short_line(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if text and len(text) <= 300 and "\n" not in text else None


def _marker_service(marker, adapter):
    """(adapter, key, name) named by an adapter's content_blocked marker."""
    name_field = None
    if isinstance(marker, dict):
        for field in ("service", "name"):
            value = marker.get(field)
            if not isinstance(value, str) or not value.strip():
                continue
            low = value.strip().lower()
            if field == "name":
                name_field = value.strip()
            if low in _BY_KEY:
                adapter = _BY_KEY[low]
            elif low in _BY_NAME:
                adapter = _BY_NAME[low]
    elif isinstance(marker, str):
        low = marker.strip().lower()
        if low in _BY_KEY:
            adapter = _BY_KEY[low]
        elif low in _BY_NAME:
            adapter = _BY_NAME[low]
    key, name = service(adapter)
    if name_field and name_field.lower() not in (_BY_KEY | _BY_NAME):
        name = name_field
    return adapter, key, name


def block_name(block, adapter=None):
    """Display name for a block marker, preferring the service of the executor that ran."""
    if isinstance(block, dict):
        name = block.get("name")
        if isinstance(name, str) and name.strip():
            low = name.strip().lower()
            if low in _BY_NAME:
                return service(_BY_NAME[low])[1]
        service_name = block.get("service")
        if isinstance(service_name, str):
            low = service_name.strip().lower()
            if low in _BY_KEY:
                return service(_BY_KEY[low])[1]
            if low in _BY_NAME:
                return service(_BY_NAME[low])[1]
        if isinstance(name, str) and name.strip():
            return name.strip()
    return service(adapter)[1]


def detect(result, adapter=None, error_code=None, error_msg=""):
    """Return {'service', 'name', 'message'} when this result is a model-service content block; else None."""
    result = result if isinstance(result, dict) else {}
    marker = result.get("content_blocked")
    message = None
    if marker:
        adapter, key, name = _marker_service(marker, adapter)
        if isinstance(marker, dict):
            message = (blocked_message(marker.get("message")) or blocked_message(marker)
                       or blocked_message(result.get("content_block_message"))
                       or blocked_message(result.get("error")) or blocked_message(error_msg))
        elif isinstance(marker, str) and marker.strip().lower() not in _BY_KEY | _BY_NAME:
            message = blocked_message(marker) or marker.strip()[:300]
        else:
            message = (blocked_message(result.get("content_block_message"))
                       or blocked_message(result.get("error")) or blocked_message(error_msg))
        return {"service": key, "name": name, "message": message or ""}
    if error_code in ALIASES:
        message = (blocked_message(result.get("content_block_message"))
                   or blocked_message(result.get("error")) or blocked_message(error_msg))
        key, name = service(adapter)
        return {"service": key, "name": name, "message": message or ""}
    candidates = [result.get("content_block_message"), result.get("error"), result.get("stderr"),
                  error_msg, _short_line(result.get("final_text"))]
    for value in candidates:
        message = blocked_message(value)
        if message:
            key, name = service(adapter)
            return {"service": key, "name": name, "message": message}
    return None


def activity(result, adapter_activity=False):
    """Did the order do real work before it was blocked (commands, commits or tool calls)?"""
    if adapter_activity:
        return True
    result = result if isinstance(result, dict) else {}
    marker = result.get("content_blocked")
    if isinstance(marker, dict):
        for key in ("activity", "had_activity", "progressed"):
            if marker.get(key) is True:
                return True
    for key in ("activity", "had_activity", "had_tool_calls", "tool_calls", "tools_used", "tools", "tool_use",
                "commands", "commands_run", "progressed", "changed_files"):
        value = result.get(key)
        if value is True or (isinstance(value, (list, dict)) and len(value) > 0) or (
                isinstance(value, int) and not isinstance(value, bool) and value > 0):
            return True
    head, base = result.get("commit_sha"), result.get("base_commit")
    if isinstance(head, str) and isinstance(base, str) and head and base and head != base:
        return True
    if result.get("dirty_checkout") is True or result.get("code_changed") is True or result.get("dirty") is True:
        return True
    evidence = result.get("test_evidence")
    if isinstance(evidence, dict) and any(
            isinstance(evidence.get(k), int) and not isinstance(evidence.get(k), bool) and evidence[k] > 0
            for k in ("passed", "failed", "blocked")):
        return True
    turns = result.get("num_turns")
    if isinstance(turns, int) and not isinstance(turns, bool) and turns > 1:
        return True
    return False


def fixed_reason(task, english=False):
    """The explicit dispatch constraint that forbids an automatic executor switch, in words; else None."""
    task = task if isinstance(task, dict) else {}
    if task.get("task_model"):
        return f"{'model' if english else '模型'} {task['task_model']}"
    if task.get("task_effort"):
        return f"{'reasoning effort' if english else '推理强度'} {task['task_effort']}"
    if task.get("policy_overridden") and task.get("adapter"):
        from common.executors import EXECUTOR_NAMES
        name = EXECUTOR_NAMES.get(task["adapter"], task["adapter"])
        return f"{'executor' if english else '执行器'} {name}"
    if task.get("pin_worker"):
        return f"{'machine' if english else '机器'} {task['pin_worker']}"
    if task.get("psession") or task.get("session_key"):
        return "a named session" if english else "指定会话"
    return None


def message(block):
    """The one sentence shown to the submitter."""
    return f"{block.get('name') or '模型服务'} 已拦截请求"


def message_en(block):
    return f"{block.get('name') or 'The model service'} blocked this request"
