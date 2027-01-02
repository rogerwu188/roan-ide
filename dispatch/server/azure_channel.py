"""A GPT channel known only by its address, a key and what the models are called there: Azure OpenAI, Azure behind a
gateway, or any relay with OpenAI's Responses API. Which of them it is, the test finds out (`detect`) and the channel
keeps as its `wire`; whoever fills in the form need not know.

`model` is the name the other side uses (Azure: the deployment). Only an actual answer can identify our model.
https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/responses
https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/codex
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from decimal import Decimal
from threading import Lock
from typing import Annotated
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
from pydantic import StringConstraints

# server.media is imported where it is used: it leads back here (media, member_quota, mirror_models), so this module must
# not need it while it loads, whichever of them is imported first.
HOSTS = (".openai.azure.com", ".services.ai.azure.com", ".cognitiveservices.azure.com")
ModelId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\s<>]+$")]
DEPLOYMENT = r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}$"
VERSION = "2025-04-01-preview"     # the older Azure format, when the address names no version
SHAPES = {"azure": "Azure 官方", "azure_relay": "Azure 格式的中转", "openai_relay": "OpenAI 格式的中转"}
BAD_KEY, FORBIDDEN, NO_DEPLOYMENT = "密钥无效", "权限不足或网络受限", "部署名不存在"
NO_QUOTA, FILTERED, UNREACHABLE = "每分钟 Token 额度不足（TPM）", "内容过滤", "无法连接该地址"
NO_MONEY, NO_MODEL = "余额不足", "模型不存在"
CHAT_ONLY = "该接口仅支持聊天，请联系服务商开通 /v1/responses。"
NO_STREAM, NO_ANSWER, NO_COMMANDS = "不支持流式返回", "未收到回复", "不支持命令执行，无法用于编程任务"
NOT_FOUND = "没有找到可用的部署，请向服务商索取部署名（Deployment name）"
DISCOVERY_SECONDS, MAX_DEPLOYMENTS, MAX_REQUESTS = 19.5, 12, 24
KEEP_S = 900   # a line that was just tested is not paid for again when the channel is saved
_TESTED: dict = {}
_FOUND: dict = {}


# ---- the address

def _official(host) -> bool:
    return any((host or "").endswith(x) and len(host) > len(x) for x in HOSTS)


_TAIL = re.compile(r"/(?:openai|v1|responses|completions|chat|deployments/[^/]+)$", re.I)


def address(raw: str) -> str:
    """Whatever was pasted -> https://<host>[/<path of a gateway>][?api-version=<date>], without the parts that are
    tried anyway: /openai, /v1, /deployments/<name>, /responses, /chat/completions."""
    raw = (raw or "").strip()
    bare, _, query = raw.partition("?")
    from server import media
    base, origin = media.parse_base(bare.partition("#")[0])
    path = base[len(origin):]
    while (cut := _TAIL.sub("", path)) != path:
        path = cut
    if _official(urlsplit(origin).hostname):
        path = ""   # nothing of a resource's own address stands before /openai (a project path is the portal's)
    dated = (parse_qs(query.partition("#")[0]).get("api-version") or [""])[0].strip()
    if not re.fullmatch(r"\d{4}-\d\d-\d\d(?:-preview)?", dated):
        dated = ""      # "preview" and "v1" belong to the newer format, which needs none
    return origin + path + ("?api-version=" + dated if dated else "")


def _wire(auth, base, version, host):
    shape = "azure" if _official(host) else (
        "openai_relay" if auth == "bearer" and not base.endswith(("/openai", "/openai/v1")) else "azure_relay")
    return dict(auth=auth, base=base, version=version, shape=shape)


def routes(target: str) -> list:
    """The formats to try on this one address, in turn."""
    p, _, query = target.partition("?api-version=")
    host = urlsplit(p).hostname
    v1, azure, old, version = p + "/v1", p + "/openai/v1", p + "/openai", query or VERSION
    dated = [("api-key", old, version)]
    out = [("api-key", azure, None)]
    if _official(host):
        out = dated + out if query else out + dated
    else:
        out = (dated if query else []) + [("bearer", v1, None)] + out + ([] if query else dated) + [
            ("subscription", azure, None), ("subscription", old, version), ("subscription", v1, None),
            ("api-key", v1, None), ("bearer", azure, None), ("bearer", old, version),
            ("api-key", p, None), ("subscription", p, None), ("bearer", p, None)]
    return [_wire(*x, host) for x in out]


def wire(ch) -> dict:
    """How to talk to a channel. A row without one (sent by a main site) is Azure's own v1 interface."""
    known = ch.get("wire")
    known = json.loads(known) if isinstance(known, str) else known
    base = (ch.get("base_url") or "").rstrip("/")
    return known or _wire("api-key", base, None, urlsplit(base).hostname)


def shown(w) -> str:
    """The address the admin page shows and sends back."""
    return w["base"] + ("?api-version=" + w["version"] if w.get("version") else "")


def url(w, op="responses") -> str:
    return w["base"] + "/" + op + ("?api-version=" + w["version"] if w.get("version") else "")


def key_header(w, key) -> dict:
    return {"bearer": {"authorization": "Bearer " + key}, "api-key": {"api-key": key},
            "subscription": {"ocp-apim-subscription-key": key}}[w["auth"]]


# ---- what it answers

def error_of(data) -> dict:
    """The error object of a refusal, a response.failed event or an error event."""
    if not isinstance(data, dict):
        return {}
    if isinstance(data.get("response"), dict):
        data = data["response"]
    err = data.get("error")
    return err if isinstance(err, dict) else data if "code" in data or "message" in data else {}


def filtered(data) -> bool:
    err = error_of(data)
    inner = err.get("innererror") if isinstance(err.get("innererror"), dict) else {}
    return err.get("code") == "content_filter" or inner.get("code") == "ResponsibleAIPolicyViolation"


def no_model(data) -> bool:
    err = error_of(data)
    return err.get("code") == "model_not_found" or "无可用渠道" in str(err.get("message") or "")


def reason(status, data) -> str | None:
    """What went wrong, in the words the admin page shows. None: nothing known."""
    from common import executor_limits
    err = error_of(data)
    if executor_limits.provider_error(err) == "api_balance" or status == 402:
        return NO_MONEY
    if no_model(data):
        return NO_MODEL
    if status == 401:
        return BAD_KEY
    if status == 403:
        return FORBIDDEN
    if err.get("code") == "DeploymentNotFound":
        return NO_DEPLOYMENT
    if status == 429:
        return NO_QUOTA
    if filtered(data):
        return FILTERED


def retry_after(headers) -> float:
    """Seconds Azure asks to wait: retry-after-ms, or retry-after."""
    for name, unit in (("retry-after-ms", 1000), ("retry-after", 1)):
        try:
            value = float(headers.get(name)) / unit
        except (TypeError, ValueError):
            continue
        if 0 <= value < 1e7:
            return min(max(value, 0.5), 600)
    return 10


# ---- 测试连接: the same kind of request Codex sends, so that "passed" means an order can work

COMMAND = "echo ok"
TOOLS = [dict(type="function", name="exec_command", description="Runs a shell command.", strict=False,
              parameters=dict(type="object", properties=dict(cmd=dict(type="string")), required=["cmd"], additionalProperties=False)),
         dict(type="custom", name="exec", description="Runs a script. The input is the script itself."),
         dict(type="web_search")]
ASK = dict(type="message", role="user", content=[dict(
    type="input_text", text=f"Call exec_command with `{COMMAND}`. When you have its output, answer with the single word: done")])
SPARE = {"reasoning", "include", "max_output_tokens", "tool_choice"}   # of the test itself; an answer without them counts


class Answer:
    """One upstream answer, read to its end."""
    def __init__(self, r):
        self.status, self.data, self.response, self.items, self.events = r.status_code, {}, None, [], 0
        kind = r.headers.get("content-type", "")
        if "text/event-stream" in kind:
            for block in re.split(r"\r?\n\r?\n", r.text):
                raw = "\n".join(x[5:].strip() for x in block.splitlines() if x.startswith("data:"))
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                self.events += 1
                if event.get("type") == "response.output_item.done" and isinstance(event.get("item"), dict):
                    self.items.append(event["item"])
                if event.get("type") in ("error", "response.failed"):
                    self.status, self.data = 400, event
                    return
                if event.get("type") in ("response.completed", "response.incomplete") and isinstance(event.get("response"), dict):
                    self.response = event["response"]
        else:
            try:
                data = r.json()
            except ValueError:
                data = {}
            self.data = data if isinstance(data, dict) else {}
            if r.status_code == 200 and isinstance(self.data.get("output"), list):
                self.response = self.data
        if self.response and isinstance(self.response.get("output"), list) and self.response["output"]:
            self.items = [x for x in self.response["output"] if isinstance(x, dict)]

    @property
    def ok(self):
        return self.status == 200 and self.response is not None and self.response.get("status") != "failed"

    @property
    def text(self):
        return "".join(str(c.get("text") or "") for x in self.items if x.get("type") == "message"
                       for c in x.get("content") or [] if isinstance(c, dict))

    @property
    def usage(self):
        use = (self.response or {}).get("usage")
        return use if counted(use) else None


def counted(use) -> bool:
    """A usage report with something in it. Some relays send none, some send zeros."""
    return isinstance(use, dict) and any(type(use.get(k)) is int and use[k] > 0 for k in ("input_tokens", "output_tokens", "total_tokens"))


def _post(w, key, body, op="responses", *, budget=None):
    """Answer, or None when nobody answers. Never follows a redirect: the key stays on this address."""
    headers = key_header(w, key) | {"accept": "text/event-stream, application/json"}
    if budget:
        r = budget.request("POST", url(w, op), headers, body)
        return Answer(r) if r is not None else None
    try:
        from server import media
        with media.client(90) as c:
            return Answer(c.post(url(w, op), headers=headers, json=body))
    except (httpx.HTTPError, UnicodeError):
        return None


def _first(name, budget=None) -> dict:
    return dict(model=name, input=[ASK], tools=TOOLS, tool_choice="required", reasoning=dict(effort="low"), include=[ENCRYPTED],
                max_output_tokens=64 if budget else 400, store=False, stream=True)


def _missing(got) -> bool:
    """No such interface here (as opposed to: here, but it refuses this request)."""
    if got.status == 200:
        return not got.ok
    message = json.dumps(got.data, ensure_ascii=False).lower()
    if got.status == 404:
        return not (no_model(got.data) or error_of(got.data).get("code") == "DeploymentNotFound")
    return got.status in (301, 302, 303, 307, 308, 405, 410) or got.status == 400 and "api-version" in message.replace(" ", "-")


def detect(target, key, name, saved=None, *, reuse=False, budget=None) -> dict:
    """{ok, reason, wire, first}: the first format that answers on this address. `first` is that answer, so that the
    model it was asked of is not paid for twice."""
    mark = _mark(target, key)
    if reuse and mark in _FOUND and time.monotonic() - _FOUND[mark][0] < KEEP_S:
        return dict(ok=True, reason="", wire=_FOUND[mark][1], first=None)
    tries = routes(target)
    if saved in tries:
        tries.insert(0, tries.pop(tries.index(saved)))
    why = ""
    for w in tries:
        got = _post(w, key, _first(name, budget), budget=budget)
        if got is None:
            return dict(ok=False, reason=UNREACHABLE)
        said = reason(got.status, got.data)
        if _missing(got):
            continue
        if said in (BAD_KEY, FORBIDDEN):
            if why != FORBIDDEN:
                why = said
            continue
        if got.status >= 500 and said != NO_MODEL:
            why = f"上游服务异常（HTTP {got.status}）"
            continue
        if len(_FOUND) > 200:
            _FOUND.clear()
        # The confirmation can send either the pasted address or the normalized one (including api-version).
        _FOUND[mark] = _FOUND[_mark(address(shown(w)), key)] = (time.monotonic(), w)
        return dict(ok=True, reason="", wire=w, first=got)
    if not _official(urlsplit(target).hostname) and _chat(target, key, name, budget):
        why = CHAT_ONLY
    return dict(ok=False, reason=why or "未找到 GPT 接口，请检查地址。")


def _chat(target, key, name, budget=None) -> bool:
    """Is Chat Completions there? An empty request is refused for free, and that is answer enough."""
    for w in routes(target):
        op = f"deployments/{name}/chat/completions" if w["version"] else "chat/completions"
        got = _post(w, key, {}, op, budget=budget)
        if got and (got.status in (200, 400, 422) or got.status == 503 and no_model(got.data)):
            return True
    return False


def _mark(*parts):
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def _clean(item):
    """An output item as input of the next request: nothing is stored there, so ids mean nothing."""
    return {k: v for k, v in item.items() if k not in ("id", "status")}


def _try(w, key, body, got=None, budget=None):
    """(answer, web search accepted, custom tools accepted). What the test alone needs may be left out when refused."""
    web = custom = True
    for _ in range(8):
        got = got or _post(w, key, body, budget=budget)
        if got is None or got.status not in (400, 422) or reason(got.status, got.data):
            break
        field = re.split(r"[.\[]", refused_param(got.data) or "")[0]
        tools = body.get("tools") or []
        if field in SPARE and field in body:
            body = {k: v for k, v in body.items() if k != field}
        elif any(t["type"] == "web_search" for t in tools) and _blames_tools(got.data):
            web, body = False, dict(body, tools=[t for t in tools if t["type"] != "web_search"])
        elif any(t["type"] == "custom" for t in tools) and _blames_tools(got.data):
            custom, body = False, dict(body, tools=[t for t in tools if t["type"] != "custom"])
        else:
            break
        got = None
    return got, body, web, custom


def _blames_tools(data) -> bool:
    err = error_of(data)
    return str(err.get("param") or "").startswith("tools") or bool(re.search(r"tool|web_search|custom", str(err.get("message") or ""), re.I)) \
        or not err.get("param")


def _ask(w, key, name, first=None, budget=None) -> dict:
    """Two short streamed requests, less than a cent: call a tool, take its result, answer."""
    from common import codex_reporting
    out = dict(ok=False, reason="", answers=False, commands=False, stream=False, usage=False, answered=None, web_search=None, unbooked=[])

    def paid(body, got):
        # Only counter fields survive in the test cache. A relay may echo headers anywhere in its answer.
        usage = codex_reporting._usage(got.usage)
        out["usage"] = out["usage"] or bool(got.usage)
        size = len(json.dumps(body)) // 4
        out["unbooked"].append(usage or dict(input_tokens=size, output_tokens=len(json.dumps(got.items)) // 4,
                                            total_tokens=size + len(json.dumps(got.items)) // 4))
        model = got.response.get("model")
        if not out["answered"] or budget:
            out["answered"] = model if isinstance(model, str) and re.fullmatch(r"[\w.:/@-]{1,100}", model) and key not in model else None

    def failed(got):
        code = str(error_of(got.data).get("code") or "") if got else ""
        out["reason"] = UNREACHABLE if got is None else reason(got.status, got.data) or (
            "不支持 Responses 接口" if code in ("OperationNotSupported", "unsupported_api") or _missing(got) else
            f"上游服务返回 HTTP {got.status}" + (f"（{code}）" if re.fullmatch(r"[\w.-]{1,40}", code) and key not in code else ""))
        return out
    got, body, web, custom = _try(w, key, _first(name, budget), first, budget)
    if got is None or not got.ok:
        return failed(got)
    paid(body, got)
    out.update(stream=got.events > 1, web_search=web)
    call = next((x for x in got.items if x.get("type") in ("function_call", "custom_tool_call") and x.get("call_id")), None)
    if call:
        kept = [_clean(x) for x in got.items if x.get("type") != "reasoning" or x.get("encrypted_content")]
        results = [dict(type=x["type"] + "_output", call_id=x["call_id"], output="ok") for x in got.items
                   if x.get("type") in ("function_call", "custom_tool_call") and x.get("call_id")]
        again = dict(body, input=[ASK, *kept, *results], tool_choice="none")
        got, again, _, _ = _try(w, key, again, budget=budget)
        if got is None or not got.ok:
            return failed(got)
        paid(again, got)
        out["stream"] = out["stream"] and got.events > 1
    out["answers"] = bool(got.text.strip()) and (not budget or got.response.get("status") in (None, "completed"))
    out["commands"] = bool(call and custom and out["answers"])
    out["ok"] = out["answers"] and out["stream"]
    out["reason"] = NO_ANSWER if not out["answers"] else NO_STREAM if not out["stream"] else "" if out["commands"] else NO_COMMANDS
    return out


def _expire_tests():
    now = time.monotonic()
    for old in [k for k, v in list(_TESTED.items()) if now - v[0] > KEEP_S]:
        _TESTED.pop(old, None)


def _check_one(w, key, name, reuse, first=None, budget=None):
    mark = _mark(shown(w), w["auth"], key, name)
    previous = _TESTED.get(mark)
    if reuse and first is None and previous and previous[1]["ok"]:
        return previous[1]
    out = _ask(w, key, name, first, budget)
    out["unbooked"] = (_TESTED.get(mark) or (0, {}))[1].get("unbooked", []) + out["unbooked"]
    _TESTED[mark] = (time.monotonic(), out)
    return out


def _line(model, name, result):
    return dict(model=model, deployment=name, other=bool(model) and other_model(model, name, result["answered"])) | {
        k: v for k, v in result.items() if k != "unbooked"}


def check(w, key, deployments, *, reuse=False, first=None):
    """[{model, deployment, ok, reason, answers, commands, stream, usage, answered, web_search}] in the order typed.
    `reuse`: an answer from the last minutes counts. `first`: what `detect` already got for the first line."""
    _expire_tests()
    names = list(dict.fromkeys(deployments.values()))
    with ThreadPoolExecutor(max_workers=6) as pool:   # each with the caller's context: it may keep transport logs quiet
        jobs = [pool.submit(contextvars.copy_context().run, _check_one, w, key, name, reuse,
                            first if name == names[0] else None) for name in names]
        got = dict(zip(names, [j.result() for j in jobs]))
    return [_line(m, d, got[d]) for m, d in deployments.items()]


def relay_wire(base) -> dict:
    """A relay or OpenAI itself, as the gateway talks to a channel with a model list."""
    return _wire("bearer", base.removesuffix("/v1") + "/v1", None, "")


def tested(w, key, deployments) -> list:
    """`check` from the last minutes, without asking anything: [] when it is not complete."""
    marks = [_TESTED.get(_mark(shown(w), w["auth"], key, name)) for name in deployments.values()]
    return check(w, key, deployments, reuse=True) if all(m and m[1]["ok"] and time.monotonic() - m[0] < KEEP_S for m in marks) else []


def unbooked(w, key, deployments):
    """[(our model, usage)] of the test answers no channel has been charged for yet. Hands them out once."""
    out = []
    for model, name in deployments.items():
        if tested := _TESTED.get(_mark(shown(w), w["auth"], key, name)):
            out += [(model, usage) for usage in tested[1]["unbooked"]]
            tested[1]["unbooked"] = []
    return out


# ---- automatic deployment discovery

class _Budget:
    """One wall clock and request count, including format detection, lists and tool follow-ups."""
    def __init__(self):
        self.end = time.monotonic() + DISCOVERY_SECONDS
        self.left = MAX_REQUESTS
        self.lock = Lock()

    def remaining(self):
        return max(0, self.end - time.monotonic())

    def request(self, method, target, headers, body=None):
        with self.lock:
            if not self.left or not self.remaining():
                return None
            self.left -= 1
        try:
            from server import media
            with media.client(min(self.remaining(), 2 if method == "GET" else 5)) as c:
                with c.stream(method, target, headers=headers, json=body) as r:
                    data = bytearray()
                    for chunk in r.iter_bytes():
                        if not self.remaining() or len(data) + len(chunk) > 1_000_000:
                            return None
                        data.extend(chunk)
                    return httpx.Response(r.status_code, headers={"content-type": r.headers.get("content-type", "")},
                                          content=bytes(data))
        except (httpx.HTTPError, UnicodeError):
            return None


def _safe_name(name, key):
    return isinstance(name, str) and re.fullmatch(DEPLOYMENT, name) and key not in name


def _catalog(w, key, op, budget):
    """Only names, never a model assignment. Even Azure's base catalog is just a source of candidates."""
    urls = [url(w, op)]
    if w["base"].endswith("/openai/v1"):
        urls.append(url(dict(w, base=w["base"][:-3], version=VERSION), op))
    elif w["version"]:
        urls.append(url(dict(w, base=w["base"] + "/v1", version=None), op))
    for target in urls:
        r = budget.request("GET", target, key_header(w, key))
        if r is None or r.status_code != 200:
            continue
        try:
            data = r.json()
        except ValueError:
            continue
        items = (data.get("data") or data.get("value") or data.get(op)) if isinstance(data, dict) else data
        if not isinstance(items, list):
            continue
        names = []
        for item in items:
            if isinstance(item, dict):
                item = (item.get("name") or item.get("id")) if op == "deployments" else (item.get("id") or item.get("name"))
            if not _safe_name(item, key):
                continue
            if op == "models" and re.search(r"embedding|dall-e|whisper|audio|image|tts|claude|gemini", item, re.I):
                continue
            names.append(item)
        if names:
            return names
    return []


def discover(target, raw, key, lines, allowed, saved=None):
    """Return the same wire and checks as a manual test. An empty model means the admin must choose it."""
    from server import model_policy
    budget = _Budget()
    _expire_tests()
    allowed = [m for m in allowed if _safe_name(m, key) and model_policy.kind_of_name(m) == "gpt"]
    match = re.search(r"/deployments/([^/]+)", urlsplit(raw).path, re.I)
    pasted = unquote(match[1]) if match else ""
    if not _safe_name(pasted, key):
        pasted = ""
    given = [d for d in lines.values() if d]
    wanted = [m for m, d in lines.items() if m and not d]
    preferred = sorted(allowed, key=lambda m: m not in wanted)
    guesses = list(dict.fromkeys(n for m in preferred for n in (m, m.replace(".", "-"))))
    seed = lines.get("") or pasted or next(iter(given or guesses), "gpt")
    pool = ThreadPoolExecutor(max_workers=3)

    def submit(fn, *args, **kwargs):
        return pool.submit(contextvars.copy_context().run, fn, *args, **kwargs)

    def connect():
        from server import media
        media.validate_target(target)
        return detect(target, key, seed, saved, reuse=True, budget=budget)

    def failure(why):
        return dict(ok=False, reason=why), []

    try:
        link = submit(connect).result(timeout=budget.remaining())
        if not link["ok"]:
            return link, []
        w = link["wire"]
        tested = {}

        def attempt(names):
            jobs = {}
            for name in names:
                if len(tested) + len(jobs) >= MAX_DEPLOYMENTS:
                    break
                if name not in tested and name not in jobs:
                    jobs[name] = submit(_check_one, w, key, name, True, link["first"] if name == seed else None, budget)
            wait(jobs.values(), timeout=budget.remaining())
            tested.update((n, j.result()) for n, j in jobs.items() if j.done())

        attempt([seed, *given])
        if seed not in tested:
            return failure(UNREACHABLE)
        if any(d not in tested for d in given):
            return failure(NOT_FOUND if budget.remaining() else UNREACHABLE)
        fatal = (BAD_KEY, FORBIDDEN, NO_QUOTA, NO_MONEY, UNREACHABLE)
        if tested[seed]["reason"] in fatal:
            return failure(tested[seed]["reason"])
        if (not given or wanted) and not (pasted and tested[seed]["ok"]):
            catalogs = [submit(_catalog, w, key, op, budget) for op in ("deployments", "models")]
            wait(catalogs, timeout=budget.remaining())
            deployments, models = [j.result() if j.done() else [] for j in catalogs]
            # Leave room for common spellings even if the provider lists hundreds of base models.
            listed = list(dict.fromkeys([*deployments, *models]))
            attempt([*listed[:MAX_DEPLOYMENTS // 2], *guesses, *listed[MAX_DEPLOYMENTS // 2:]])
        # A manually completed row must never count as discovering a different, unfinished row.
        manual = {m: d for m, d in lines.items() if m and d}
        good = [n for n, got in tested.items() if got["ok"] and got["answers"] and n not in manual.values()]
        if not good:
            # Hitting the request cap did not make the address unreachable.
            why = next((r["reason"] for r in tested.values() if r["reason"] in fatal
                        and (budget.left or r["reason"] != UNREACHABLE)), None)
            return failure(why or (UNREACHABLE if not budget.remaining() else NOT_FOUND))
        checks = [_line(m, d, tested[d]) for m, d in manual.items()]
        used = set(manual)
        for name in good:
            got = tested[name]
            actual = model_policy.canonical(got["answered"])
            model = next((m for m in allowed if m not in used and model_policy.canonical(m) == actual), "")
            checks.append(_line(model, name, got))
            used.add(model)
        return link, checks
    except TimeoutError:
        return failure(UNREACHABLE)
    finally:
        # Socket timeouts alone do not bound DNS or a slow trickle of response bytes.
        pool.shutdown(wait=False, cancel_futures=True)


def other_model(want, target, got) -> bool:
    """The answer names a model that is neither the one asked for nor what the admin calls it there."""
    from server import model_policy
    return bool(isinstance(got, str) and model_policy.kind_of_name(got)
                and model_policy.canonical(got) not in (model_policy.canonical(want), model_policy.canonical(target)))


def without_search(data) -> dict | None:
    """The request without the built-in web search. None: it has none."""
    tools = data.get("tools")
    if not isinstance(tools, list):
        return None
    kept = [t for t in tools if not (isinstance(t, dict) and str(t.get("type")).startswith("web_search"))]
    return dict(data, tools=kept) if len(kept) < len(tools) else None


# ---- what a running request may leave out

# Left out only after Azure has refused it by name. None of these changes what the model answers. store, tools,
# reasoning, text, temperature and the like do: such a refusal is reported, or the order goes to another source.
OPTIONAL = {"prompt_cache_key", "prompt_cache_retention", "service_tier", "client_metadata", "metadata",
            "safety_identifier", "user", "stream_options"}
ENCRYPTED = "reasoning.encrypted_content"
_NAMED = re.compile(r"(?:unsupported|unknown|unrecognized)(?: request)? (?:parameter|argument)s?(?: supplied)?:? *'?([\w.\[\]]+)", re.I)


def refused_param(data) -> str | None:
    """The parameter a 400 names as not accepted."""
    err = error_of(data)
    code, name = err.get("code"), err.get("param")
    if code in ("unsupported_parameter", "unknown_parameter") or code == "unsupported_value" and name == "service_tier":
        if isinstance(name, str) and re.fullmatch(r"[\w.\[\]-]{1,80}", name):
            return name
    found = _NAMED.search(str(err.get("message") or ""))
    return found[1][:80] if found else None


def droppable(name, body) -> str | None:
    """The whole field that may be left out for this refusal, or None."""
    field = re.split(r"[.\[]", name)[0]
    if field == "include" and set(body.get("include") or ()) <= {ENCRYPTED}:
        return field   # stateless answers carry it anyway: the field is only kept for compatibility
    return field if field in OPTIONAL and field in body else None


def without_foreign_reasoning(body) -> dict | None:
    """Reasoning another account encrypted cannot be read here. The conversation itself stays complete."""
    items = body.get("input")
    if not isinstance(items, list):
        return None
    kept = [x for x in items if not (isinstance(x, dict) and x.get("type") == "reasoning" and x.get("encrypted_content"))]
    return dict(body, input=kept) if len(kept) < len(items) else None


def request(ch, data, deployment) -> dict:
    """The standard tier is asked for by name: a deployment's own default could be the dearer priority one, and the
    budget counts standard prices. A place that knows no tiers says so once (see OPTIONAL)."""
    body = dict(data, model=deployment, service_tier="default")
    for name in ch.get("dropped") or ():
        body.pop(name, None)
    return body


# Built-in web searches are billed per call beside the tokens. OpenAI's list price; Azure's own is not published on
# the pages read (https://developers.openai.com/api/docs/pricing).
SEARCH_USD = Decimal("0.01")


def searches(response) -> int:
    use = response.get("tool_usage") if isinstance(response, dict) else None
    web = use.get("web_search") if isinstance(use, dict) else None
    if isinstance(web, dict) and type(web.get("num_requests")) is int:
        return max(0, web["num_requests"])
    items = response.get("output") if isinstance(response, dict) else None
    return sum(isinstance(x, dict) and x.get("type") == "web_search_call" for x in items or [])
