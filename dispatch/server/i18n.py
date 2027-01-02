"""The server's side of the page languages. Words: server/static/i18n/<lang>.json, Chinese sentence -> translation.

  tr(lang, "共 {0} 个任务", n)     one sentence in a language, for mail and other text that leaves the server
  localize(content)               adds "<field>_i18n": {"key", "args"} next to the server's own Chinese texts of an
                                  answer. Only for a page that asked (header X-AR-Lang); every other caller - workers,
                                  connectors, API clients, a page in Chinese - gets the same bytes as ever.
  page(html, lang)                the words between the tags of a page made or kept by the server

Text people wrote is never looked up: only the fields in FIELDS, which the server fills itself, are.
"""
import asyncio
import hashlib
import html as _html
import json
import re
from collections import Counter, defaultdict
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

from server import quota_text

LANGS = ("zh", "en", "ja", "es", "ko")
HEADER = b"x-ar-lang"
MAIN_ONLY = "main-only"          # written by scripts/i18n_extract.py; not in an installation package
WORDS = Path(__file__).resolve().parent / "static/i18n"
asked: ContextVar[str] = ContextVar("page_lang", default="zh")   # the language of the page this request came from

_CJK = re.compile("[㐀-鿿]")
_HOLE = re.compile(r"\{(\w+)(?:, plural,((?:\s*=?\w+ \{[^{}]*\})+)\s*)?\}")
_FORM = re.compile(r"(=?\w+) \{([^{}]*)\}")


def known(lang) -> str:
    """One of LANGS for a stored choice, header or browser language; None when nothing usable was given."""
    first = str(lang or "").strip().lower().replace("_", "-").split("-")[0]
    return first if first in LANGS else None


def of_browser(accept: str) -> str:
    """The first language of an Accept-Language header; English for one we do not have, Chinese for no header."""
    first = (accept or "").split(",")[0].split(";")[0].strip()
    return known(first) or ("en" if first and first != "*" else "zh")


def _read(root: Path, lang: str) -> dict:
    try:
        return {k: v for k, v in json.loads((root / f"{lang}.json").read_text(encoding="utf-8")).items() if v}
    except (OSError, ValueError, AttributeError):
        return {}


def words(lang: str, root: Path = WORDS) -> dict:
    """The translated words of a language, English where it has none."""
    return _read(root, "en") | (_read(root, lang) if lang != "en" else {})


@lru_cache(maxsize=8)
def _words(lang):
    return words(lang)


def ready(lang: str, root: Path = WORDS) -> bool:
    """Translated, but for a few words that came last (those show in English)."""
    return len(_read(root, lang)) >= .95 * len(_read(root, "en")) > 0


@lru_cache(maxsize=3)
def _download_order(items):
    """Put similar phrases in the same gzip window. All languages share the key order.
    Start with common prefixes together, including labels used on different pages.
    """
    english = dict(items)
    keys = sorted(english)
    index = defaultdict(set)
    pairs = {}
    for i, key in enumerate(keys):
        # A pair of Chinese characters and a short English fragment both span
        # about six bytes. Match both sides of each entry before compressing.
        label = english[key]
        pairs[i] = set(zip(key, key[1:])) | {label[j:j+6] for j in range(len(label) - 5)}
        for pair in pairs[i]:
            index[pair].add(i)
    order = []
    for i in range(len(keys)):
        while i in pairs:
            order.append(keys[i])
            matches = Counter()
            for pair in pairs.pop(i):
                remaining = index[pair]
                remaining.remove(i)
                if len(remaining) < 10:  # ignore common pairs to bound the search
                    matches.update(remaining)
            if not matches:
                break
            i = max(matches, key=lambda j: (matches[j], -abs(i - j), -j))
    return tuple(order)


def body(lang: str, root: Path = WORDS, site: str = None) -> bytes:
    """What the page downloads. site ("mirror", "self"): without the words only the main site shows."""
    left_out = set(_read(root, MAIN_ONLY).get(site) or ()) if site else ()
    english = _read(root, "en")
    phrases = english if lang == "en" else english | _read(root, lang)
    order = _download_order(tuple((k, english.get(k, "")) for k in phrases))
    ordered = {k: phrases[k] for k in order if k not in left_out}
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":")).encode()


def version(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()[:12]


def _fill(lang, text, args):
    def one(m):
        try:
            value = args[int(m[1])] if m[1].isdigit() else args[m[1]]
        except (KeyError, IndexError, TypeError):
            return m[0]
        if not m[2]:
            return str(value)
        forms = dict(_FORM.findall(m[2]))
        try:
            n = float(str(value).replace(",", ""))
        except ValueError:
            n = None
        rule = "one" if n == 1 and lang in ("en", "es") else "other"
        pick = forms.get(f"={value}") or forms.get(rule) or forms.get("other") or ""
        return pick.replace("#", str(value))
    return _HOLE.sub(one, text)


def tr(lang: str, key: str, *args) -> str:
    text = key if lang not in LANGS or lang == "zh" else _words(lang).get(key) or key
    return _fill(lang, text, args) if args else text


# ---- the server's sentences in an answer
# Filled by the server only. Never add a field that can hold what a person or a program wrote (title, prompt, name, note,
# summary, reply, result, log, a plain "reason" or "message"): a person's "已完成" must stay as it is.
FIELDS = re.compile(r"error_msg|(?:\w+_)?(?:label|hint|warning|rule)|\w+_(?:text|note|why)|why|stage|fix|step|action"
                    r"|storage_error|upgrade_error|key_error|health_reason|last_reason|append_reason|route_reason|version_gap"
                    r"|capacity_summary|attention|waiting_on|destination|expect|machine|formula|execution|execution_route")
NOT_FIELDS = {"final_text", "output_text", "last_text", "reply_text", "prompt_text", "full_text", "user_text", "raw_text",
              "file_text", "project_label", "default_label", "client_label", "model_label"}
# These hold a name someone chose, or one of these few words of the server's when there is none.
NAMED = {"client_label", "dispatcher_tool", "tool", "created_by", "modified_by"}
OWN_NAMES = {"程序", "程序 REST", "个人接入密钥", "网页", "后台网页", "桌面端", "命令行", "管理员", "系统"}
NO_NAME = "默认项目"                       # the default project while nobody has named it
_MACHINE = re.compile(r"(?:(\d+)#机?|未编号)((?: .*)?)", re.S)


def _ours(k, v, content):
    """Is this field of this object a sentence the server made?"""
    if k == "error":                       # of a ROAN IDE local project (server/workspace.py)
        return {"state", "base", "download_path"} <= content.keys()
    if content.get(k + "_en"):             # it has the server's own English next to it, so the server made it
        return True
    if FIELDS.fullmatch(k) and k not in NOT_FIELDS:
        return True
    if k in NAMED:
        return v in OWN_NAMES
    if k in ("display_name", "project_label", "default_label"):
        return v == NO_NAME and (k == "default_label" or "default" in (content.get("name"), content.get("project")))
    if k == "shared_project":
        return v == NO_NAME
    if k in ("requested_model", "requested_effort", "actual_model", "actual_effort"):    # "未上报" in place of a value
        return v in _templates()[0]
    if k in ("title", "prompt") and content.get("system") and "arrived" in content:      # a notice from the system itself
        return True
    if k == "title":
        if content.get("redacted") and v == "IDE 对话":
            return True
        if (content.get("type"), v) in {("machine_upload_failed", "专用机器上传失败"),
                                         ("recovery_failed", "成果上传未完成"),      # sent before 2026-12-29
                                         ("recovery_failed", "旧任务文件待保存"),
                                         ("machine_cleanup_unknown", "专用机器有用途不明的文件")}:
            return True
        return "kind_label" in content and bool(_MACHINE.fullmatch(v)) \
            or content.get("kind") == "media" and v.startswith("媒体生成 · ")      # made from the prompt when none was given
    if k == "final_text":                  # what an agent said, except for pictures and videos
        return {"media", "files"} <= content.keys() and v.startswith("已生成 ")
    if k == "text" and content.get("stage") == "云空间取回" and (
            content.get("error") == "CLOUD_RESTORE_FAILED" or content.get("continuation_fallback") is True):
        return True
    if k == "text" and len(content) == 1:  # the log of a picture or video task
        return v.startswith(("第三方 API 已建单 ", "第三方任务状态："))
    if k == "run_mode":                    # otherwise a code
        return v == "媒体生成"
    if k == "status":                      # a code nearly everywhere; Chinese only where the server says it in words
        return True
    if k == "reason":                      # an addition's state, a pickup's, a failed task's, a channel's or a site's; not what a person gave
        if content.get("action") == "kept" and {"run", "scope", "freed_bytes"} <= content.keys():
            return True
        return ("ok" in content or "error_code" in content or {"adapter", "account_type"} <= content.keys() or "can_append" in content or "open" in content or content.keys() == {"id", "reason", "seconds"}
                or "state_text" in content and v.strip() in _templates()[0]
                or "can_retry" in content and v.endswith("该项目未设负责人"))      # merge_resume.without_lead
    if k == "detail" and content.get("reason") == "QUOTA" and content.get("by") == "worker":
        return True
    if k == "message":                     # events the server writes about a task, not what an agent said
        if (content.get("type"), content.get("reason")) in (("retry", "QUOTA"), ("handoff", "quota")):
            return True
        if content.get("type") == "retry" and content.get("reason") == "PREP_DISK_FULL":
            return True
        return content.get("type") in ("machine_low_disk", "machine_disk_ok", "machine_upload_failed", "recovery_failed",
                                       "machine_cleanup_unknown", "pin_released", "pin_taken") or bool(
            {"warn_only", "merge_state", "commit_sha", "new_commits", "handoff"} & content.keys())
    if k in ("summary", "note"):           # what an order gets when it names no repository
        return {"repo", "base_ref", "push"} <= content.keys()
    if k == "text" and content.keys() <= {"n", "text", "cmd", "cmds"}:     # the steps of a repair by hand
        return "n" in content
    if k in ("text", "next"):              # why it failed and what to do; test numbers
        return {"code", "next"} <= content.keys() or {"passed", "failed", "state"} <= content.keys()
    if k == "description":
        return "items" in content
    return False


@lru_cache(maxsize=1)
def _templates():
    try:
        raw = json.loads((WORDS / "server.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    exact, patterns = {}, []
    for key, inner in raw.items():
        names = re.findall(r"\{(\w+)\}", key)          # {0} {1} …, or {host} {repo} … filled by name
        parts = re.split(r"\{\w+\}", key)
        if len(parts) == 1:
            exact[key.strip()] = key
            continue
        fixed = "".join(parts)
        if len(_CJK.findall(fixed)) < 2:       # "{0}，{1}" fits everything: no use as a pattern
            continue
        patterns.append((len(fixed), max(parts, key=len).strip(),
                         re.compile("(.*?)".join(re.escape(p) for p in parts) + r"\Z", re.S), key, set(inner),
                         None if names[0].isdigit() else tuple(names)))
    patterns.sort(key=lambda p: -p[0])
    return exact, patterns


_MARKS = {"，", "；", "、", "。", "："}
_JOINT = re.compile(r"( · |，|；|、|。(?=.)|：|(?=（))")


def _as_dict(found):
    key, args = found
    named = args and isinstance(args[0], tuple)
    return {"key": key, "args": dict(args) if named else list(args)}


# merge_resume.alert and without_lead: a sentence of the server with the project's own name next to it
_NO_LEAD = re.compile(r"(?P<name>[^\n]*?) · 该项目未设负责人。\n(?P<rest>.*)"
                      r"|(?:(?P<what>.*) · )?(?P<project>[^\n]*?) · 该项目未设负责人", re.S)


def _no_lead(m):
    said = m["rest"] if m["rest"] is not None else m["what"]
    part = _describe(said) if said and _CJK.search(said) else None
    said = _as_dict(part) if part else said
    if m["rest"] is not None:
        return "{0} · 该项目未设负责人。\n{1}", (m["name"], said)
    return ("{0} · {1} · 该项目未设负责人", (said, m["project"])) if said else ("{0} · 该项目未设负责人", (m["project"],))


@lru_cache(maxsize=4096)
def _describe(text):
    if m := _NO_LEAD.fullmatch(text):
        return _no_lead(m)
    # Machine labels and free-form route prefixes otherwise swallow a quota notice as an opaque argument.
    if (m := quota_text.NOTICE.search(text)) and m[0] != text:
        def part(value):
            found = _describe(value) if _CJK.search(value) else None
            return _as_dict(found) if found else value
        return "{0}{1}{2}", (part(text[:m.start()]), part(m[0]), part(text[m.end():]))
    m = _MACHINE.fullmatch(text)
    if m and not m[2].startswith((" 磁盘空间不足", " 高负载任务已满 ", " 正在运行 ")):
        name = ("{0}#机", (m[1],)) if m[1] else ("未编号", ())
        return ("{0}{1}", (_as_dict(name), m[2])) if m[2] else name
    exact, patterns = _templates()
    if text.strip() in exact:
        return exact[text.strip()], ()
    found = _pieces(text)                      # several short facts in one line
    if found:
        return found
    for _, literal, pattern, key, inner, names in patterns:
        if literal not in text:
            continue
        m = pattern.match(text)
        if m and (len(literal) > 3 or not re.search("[，；。：]", "".join(m.groups()))):   # a short one says little
            args = []
            for i, value in enumerate(m.groups()):
                part = _describe(value) if _CJK.search(value) and (i in inner or _MACHINE.fullmatch(value)) else None
                args.append(_as_dict(part) if part else value)
            return key, tuple(zip(names, args)) if names else tuple(args)
    return None


def _pieces(text):
    """A line put together from sentences of the server: only when every Chinese piece is one."""
    def part(p):
        found = _describe(p) if _CJK.search(p) or p in _MARKS else None
        return _as_dict(found) if found else None if _CJK.search(p) else p

    # Keep the two commas in the fallback sentence together. Splitting at the
    # last comma would absorb the subscription name into the numeric limit.
    if " 高负载任务已满 " in text and "，改用 " in text:
        first, _, rest = text.partition("。")
        if rest and (left := part(first)) and (right := part(rest)):
            return "{0}{1}{2}", (left, part("。"), right)
        if m := re.fullmatch(r"(.+)，改用 ([^，]+)，([^，。]+)", text):
            return "{0}，改用 {1}，{2}", tuple(part(value) or value for value in m.groups())

    for m in reversed(list(_JOINT.finditer(text))):
        left = part(text[:m.start()]) if m.start() else None
        if left is None:
            continue
        right = part(text[m.start():])
        if right is not None and _CJK.search(text[m.start():]):      # "，预计机器暂不可用" with its own comma
            return "{0}{1}", (left, right)
        right = part(text[m.end():]) if m[0] and m.end() < len(text) else None
        if right is not None:
            return "{0}{1}{2}", (left, part(m[0]), right)
    m = re.fullmatch(r"([^\u3400-\u9fff]+ )(.{6,})", text, re.S)       # "studio、mini 可领取，等待工位来取"
    found = _templates()[0].get(m[2]) if m else None
    return ("{0}: {1}", (m[1].strip().replace("、", ", "), {"key": found, "args": []})) if found else None


def describe(text: str):
    """{"key", "args"} of a sentence the server made, or None."""
    if not isinstance(text, str) or len(text) > 2000 or not _CJK.search(text):
        return None
    found = _describe(text)
    return _as_dict(found) if found else None


def localize(content):
    """A copy with <field>_i18n added; the fields themselves stay as they are."""
    if isinstance(content, dict):
        out = {}
        for k, v in content.items():
            out[k] = localize(v) if isinstance(v, (dict, list, tuple)) else v
            if isinstance(v, str) and isinstance(k, str) and _CJK.search(v) and _ours(k, v, content):
                found = describe(v)
                if found and k + "_i18n" not in content:
                    out[k + "_i18n"] = found
        return out
    if isinstance(content, (list, tuple)):
        return [localize(v) for v in content]
    return content


class Asked:
    """ASGI: remembers the page's language for the request, and adds the _i18n fields to a JSON answer when it asked."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        lang = None
        if scope["type"] == "http":
            lang = known(next((v for k, v in scope["headers"] if k == HEADER), b"").decode("latin-1"))
        if not lang or scope.get("path", "").startswith("/v1/admin/audit"):
            return await self.app(scope, receive, send)
        token = asked.set(lang)
        start, parts = None, []

        async def add(message):
            nonlocal start
            if message["type"] == "http.response.start":
                kind = {k.lower(): v for k, v in message.get("headers", [])}
                if lang != "zh" and kind.get(b"content-type", b"").startswith(b"application/json") \
                        and b"content-encoding" not in kind:
                    start = message
                    return
            elif message["type"] == "http.response.body" and start:
                parts.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                whole = b"".join(parts)
                if whole:
                    whole = await asyncio.to_thread(_localized, whole)
                    start["headers"] = [(k, str(len(whole)).encode() if k.lower() == b"content-length" else v)
                                        for k, v in start["headers"]]
                await send(start)
                start = None
                message = {"type": "http.response.body", "body": whole}
            await send(message)

        try:
            await self.app(scope, receive, add)
        finally:
            asked.reset(token)


def _localized(whole: bytes) -> bytes:
    try:
        return json.dumps(localize(json.loads(whole)), ensure_ascii=False, separators=(",", ":")).encode()
    except (ValueError, UnicodeEncodeError, RecursionError):
        return whole


def _said(lang, found):
    args = found["args"]
    if isinstance(args, dict):
        args = {k: _said(lang, v) if isinstance(v, dict) else v for k, v in args.items()}
    else:
        args = [_said(lang, v) if isinstance(v, dict) else v for v in args]
    return _fill(lang, _words(lang).get(found["key"]) or found["key"], args)


def say(lang, text, otherwise):
    """A sentence the server made, in this language. otherwise: when it is not a known one."""
    if lang == "zh":
        return text
    found = describe(text)
    return _said(lang, found) if found else otherwise


# ---- pages made by the server
_TEXT = re.compile(r"(<(script|style)\b.*?</\2>|<!--.*?-->|<[^>]*>)|([^<]+)", re.S | re.I)
_ATTR = re.compile(r'((?:title|aria-label|placeholder|alt)=")([^"]*)(")')


def page(source: str, lang: str) -> str:
    if lang not in LANGS or lang == "zh":
        return source
    table = _words(lang)

    def say(text):
        key = re.sub(r"\s+", " ", _html.unescape(text)).strip()
        if not _CJK.search(key):
            return text
        found = {"key": key, "args": []} if table.get(key) else describe(key)      # "当前版本 1.2.3"
        if not found:
            return text
        return (text[:len(text) - len(text.lstrip())] + _html.escape(_said(lang, found), quote=True)
                + text[len(text.rstrip()):])

    def one(m):
        if m[3] is not None:
            return say(m[3])
        return m[1] if m[2] else _ATTR.sub(lambda a: a[1] + say(a[2]) + a[3], m[1])
    return re.sub(r'<html lang="[^"]*"', f'<html lang="{lang}"', _TEXT.sub(one, source), count=1)
