"""The one line an environment check shows a person: which line of the output helps, and nothing private in it.

Used by the worker before a report leaves the machine and by the server on whatever arrives. Pure functions."""
import json
import re

LIMIT = 300
SHORT = 80
MASK = "***"

# Codex could not set up its sandbox: nothing to do with the account.
SANDBOX_RE = re.compile(r"\bbwrap\b|\bbubblewrap\b|fs sandbox helper|failed to create session", re.I)
# The same failure is wrapped in several messages. What follows the last of these is the cause.
_CAUSES = (r"\b(?:bwrap|bubblewrap)\s*:", r"fs sandbox helper", r"failed to create session\s*:?")

_NOISE = re.compile(r"reading (?:prompt|additional input) from stdin|note: run with .*RUST_BACKTRACE|stack backtrace|"
                    r"at\s+\S.*:\d+(?::\d+)?\)?$|node:internal|Node\.js v\d|[\W_]+$", re.I)
_TELLS = re.compile(r"error|fail|cannot|can't|could ?n[o']t|unable|denied|refused|invalid|missing|not found|no such|"
                    r"unexpected|panick|timed? ?out|错误|失败|无法|不能|拒绝", re.I)
_STAMP = re.compile(r"^\[?\d{4}-\d\d-\d\d[T ][\d:.,]+(?:Z|[+-]\d\d:?\d\d)?\]?\s+(?:(?:ERROR|WARN|INFO|FATAL)\s+)?(?:[\w:]+:\s+)?")

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069]+")
_URL = re.compile(r"\b([a-z][a-z0-9+.-]{0,24}://)(?:[^\s/@'\"<>]*@)?([^\s?#'\"<>]*)(?:[?#][^\s'\"<>]*)?", re.I)
_FIELD = re.compile(r"([\w-]*(?:api[_-]?key|token|passw(?:or)?d|passwd|secret|authorization|cookie|credential|private[_-]?key)s?)"
                    r"(\\?[\"']?\s*[:=]\s*\\?[\"']?)(?:(?:Bearer|Basic)\s+)?[^\s\"',;&\\]+", re.I)
_FLAG = re.compile(r"(--?[\w-]*(?:api-?key|token|password|passwd|secret))\s+[^\s\"',;&]+", re.I)
_KEYS = re.compile(r"\bBearer\s+[\w.~+/=-]+|(?<![A-Za-z0-9])(?:sk-|gh[pousr]_|github_pat_|glpat-|ark_[a-z]_|xox[a-z]-|hf_|npm_|"
                   r"AIza|AKIA|ASIA)[\w-]{4,}|\beyJ[\w.-]{10,}", re.I)
_BASE64 = re.compile(r"(?<![\w./~+=-])(?=[^\s]*[a-z])(?=[^\s]*[A-Z])(?=[^\s]*\d)[A-Za-z0-9+/]{32,}={0,2}")
_OPAQUE = re.compile(r"[A-Za-z0-9_-]{24,}")
_WORDS = re.compile(r"[A-Za-z]{0,16}(?:[_-]+[A-Za-z]{0,16})+")
_EMAIL = re.compile(r"[\w.%+-]+@(?!\d)[\w-]+(?:\.[\w-]+)*")
_HOME = re.compile(r"(?:/(?:var|export|usr))?/(?:home|Users)/[^\s/\\'\"`:;,|<>()]+|(?<![\w.~-])/root(?![\w.-])|"
                   r"\b[A-Z]:[\\/]+(?:Users|Documents and Settings)[\\/]+(?:[^\\/\r\n'\"`:;,|<>]+(?=[\\/])|[^\s\\/'\"`:;,|<>]+)|"
                   r"\$\{?HOME\b\}?|%USERPROFILE%", re.I)
_USER = re.compile(r"\b(user(?:name)?|logname)(\s*[=:]\s*|\s+[`'\"])[^\s`'\",;]+", re.I)


def sandbox(adapter, text):
    return adapter == "codex" and isinstance(text, str) and bool(SANDBOX_RE.search(text))


def clean(text, limit=LIMIT, home="", user=""):
    """One line without the home directory, account names, e-mail addresses or anything that looks like a key.
    What is too long loses its middle: the start says what failed, the end says why."""
    if not isinstance(text, str):
        return None
    s = " ".join(_CONTROL.sub(" ", _ANSI.sub("", text[:20000])).split())
    if home and len(home) > 1:
        s = re.sub(re.escape(home.rstrip("/\\")) + r"(?![\w.-])", "~", s)
    s = _HOME.sub("~", s)
    s = _URL.sub(r"\1\2", s)
    s = _FIELD.sub(lambda m: m[1] + m[2] + MASK, s)
    s = _FLAG.sub(lambda m: m[1] + " " + MASK, s)
    s = _BASE64.sub(MASK, _KEYS.sub(MASK, s))
    s = _OPAQUE.sub(lambda m: m[0] if _WORDS.fullmatch(m[0]) else MASK, s)
    s = _USER.sub(lambda m: m[1] + m[2] + MASK, _EMAIL.sub(MASK, s))
    if user and user != "root":
        s = re.sub(r"(?<![\w.-])" + re.escape(user) + r"(?![\w-])", MASK, s)
    if len(s) > limit:
        s = s[:limit] if limit < 100 else s[:limit // 3] + "…" + s[-(limit - limit // 3 - 1):]
    return s or None


def message(line):
    """The sentence inside an event the command line printed as JSON, or the line itself."""
    for _ in range(4):
        try:
            value = json.loads(line)
        except (ValueError, TypeError, RecursionError):
            break
        found = None
        while isinstance(value, dict):
            value = found = next((value[k] for k in ("error", "message", "msg", "text", "result", "detail")
                                  if isinstance(value.get(k), (str, dict)) and value[k]), None)
        if not isinstance(found, str):
            break
        line = found
    return line


def best(adapter, texts):
    """The most useful line of a failed check: the cause of a sandbox failure, else the last line that names a
    problem, else the last line that says anything."""
    lines = []
    for text in texts:
        for line in message(text).splitlines():
            line = _STAMP.sub("", _ANSI.sub("", line).strip())
            if line and not _NOISE.match(line):
                lines.append(line)
    if adapter == "codex":
        for pattern in _CAUSES:
            for line in reversed(lines):
                found = list(re.finditer(pattern, line, re.I))
                if found:
                    return line[found[-1].start():]
        lines = [x for x in lines if sandbox(adapter, x)] or lines
    return next((x for x in reversed(lines) if _TELLS.search(x)), lines[-1] if lines else "")
