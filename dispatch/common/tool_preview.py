"""Small, display-only tool fields. Never evaluate a command or resolve a path on disk."""
import hashlib
import json
import re
from pathlib import PurePosixPath

FEATURE = "tool_previews_v1"
LIMIT = 4096
MASK = "[credential]"
# Shared with append narration and live drafts. Keep the free-text policy separate
# from shell syntax (a paragraph, unlike a command, need not be a single line).
_SECRET = re.compile(r"(?<![a-zA-Z0-9])(?:sk-|gh[pousr]_|github_pat_|ark_[a-z]_|AIza|AKIA)[A-Za-z0-9_-]+|"
                     r"(?i:Bearer\s+[a-z0-9._~+/=-]+|(?:api[_-]?key|access[_-]?token|password|secret)"
                     r"\s*[:=]\s*[^\s\"'`,;]+)")


def redact_text(text):
    return _SECRET.sub(MASK, text)


_FILE = re.compile(r"(?:\.env(?:rc)?|\.token|(?<!\[)\bcredentials?\b(?!\s*[:=])|\bid_(?:rsa|dsa|ed25519|ecdsa)|"
                   r"\.(?:p12|p8|pfx|pem|key|jks|keystore|netrc|npmrc|pypirc|git-credentials|ssh|aws)|"
                   r"\bauth\.json|\b(?:p12|p8)\b)(?![a-z0-9_])", re.I)
_SCRIPT = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]|<<|"
                     r"--\s*(?:BEGIN|END)\b|\bPRIVATE[ _-]+KEY\b", re.I)
_HOME = re.compile(r"(?:[A-Za-z]:)?/(?:Users|home)/[^/'\";|&]+|/root(?=/)", re.I)
_SENSITIVE = re.compile(r"key|token|secret|pass|auth|cookie|credential|signature", re.I)
# Match the name once, then check it. No overlapping greedy scans over a long argument.
_FIELD = re.compile(r"(?<![\w.-])(?P<name>[a-zA-Z_][\w.-]*)['\"]?\s*\+?[:=]\s*|"
                    r"(?<![\w-])(?P<flag>--?[a-zA-Z][\w.-]*)['\"]?(?:\s*=\s*|\s+|$)")
_VALUE = re.compile(r"""(?:'[^']*'|"[^"]*"|[^\s'"\\`$]+)(?=\s|$)""")
_HEADER = re.compile(r"""(?:['"]?(?:proxy-)?(?:authorization|cookie|x-api-key)\s*[:=]|\bbearer\s+)""", re.I)
_URL = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]{0,24}:)?//[^\s'\"<>]+")
_PROGRAM = re.compile(r"""[ \t]*['"]?([\w./+~-]+)['"]?(?=\s|[;|&<>]|$)""")
_ASSIGN = re.compile(r"""[a-zA-Z_]\w*=(?:'[^'\r\n]*'|"[^"\r\n]*"|[^\s'"\\`$]*)[ \t]+""")
_ATTACHED = re.compile(r"(?<!\S)-(?:p|H|b|u)\S")
_WORD = re.compile(r"""[^\s'"<>]+""")
_ID = re.compile(r"[a-zA-Z0-9_.:-]{1,80}")


def fits(command):
    """Also bound local evidence and stall classifiers, including argv-shaped records."""
    if isinstance(command, str):
        return len(command) <= LIMIT and len(command.encode("utf8", "replace")) <= LIMIT
    if not isinstance(command, list) or len(command) > LIMIT:
        return False
    left = LIMIT + 1
    for arg in command:
        if not isinstance(arg, str) or len(arg) >= left:
            return False
        left -= len(arg.encode("utf8", "replace")) + 1
        if left < 0:
            return False
    return True


def _program(line, private):
    # In particular, never use a leading environment assignment as the fallback.
    pos = 0
    while assignment := _ASSIGN.match(line, pos):
        pos = assignment.end()
    match = _PROGRAM.match(line, pos)
    if match:
        name = match[1].rsplit("/", 1)[-1]
        if (re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.+-]{0,30}", name)
                and redact_text(name) == name and not any(v and v in name for v in private)):
            return name
    return ""


def _url(match):
    url = match[0]
    scheme, _, tail = url.partition("//")
    path = re.split(r"[?#]", tail, 1)[0]
    if "@" in path:
        path = path.rsplit("@", 1)[1]
    return scheme + "//" + path + ("?" + MASK if path != tail and "?" in tail else "")


def _fields(text):
    # Quoted headers / cookies and ambiguous or concatenated shell words may
    # contain spaces, semicolons and further assignments. Never release a suffix.
    if header := _HEADER.search(text):
        text = text[:header.start()] + MASK
    parts, pos = [], 0
    for match in _FIELD.finditer(text):
        if match.start() < pos:
            continue
        name = match["name"] or match["flag"]
        if not (_SENSITIVE.search(name) or name in ("-p", "-b", "-u", "--user",
                                                     "--data", "--data-raw", "--data-binary", "-d")):
            continue
        parts.extend((text[pos:match.start()], MASK))
        value = _VALUE.match(text, match.end())
        if not value or "cookie" in name.lower():
            return "".join(parts)
        pos = value.end()
    return "".join(parts) + text[pos:]


def _redact(text, private):
    text = _fields(_URL.sub(_url, text))
    for value in sorted(private, key=len, reverse=True):
        if value and value in text:
            text = text.replace(value, MASK)
    text = _HOME.sub("~", text)

    # Check for @ per word instead of restarting an unbounded email regex
    # at each byte of an argument. Mask opaque tokens, including base64 and hex.
    def word(match):
        token = match[0]
        if "@" in token[1:-1] or re.search(r"(?i)(?:^|[-_])(?:secret|password)[-_]", token):
            return MASK
        if "?" in token and "=" in token:
            return MASK
        if len(token) >= 32 and len(set(token)) >= 10:
            # Ordinary lowercase source paths are common. Check each path
            # component too, so embedding an opaque value in a path won't help.
            if not re.fullmatch(r"[a-z_./:-]+", token) or any(
                    len(part) >= 32 and len(set(part)) >= 10 for part in re.split(r"/|::", token)):
                return MASK
        return token
    return _WORD.sub(word, redact_text(text))


def command(value, private=()):
    if not fits(value):
        first = value[0] if isinstance(value, list) and value else value
        return _program(first[:128], private) if isinstance(first, str) else ""
    if isinstance(value, list):
        # Keep an argument containing whitespace indivisible for redaction.
        if any("'" in a and " " in a for a in value):
            return _program(value[0], private)
        value = " ".join("'" + a + "'" if re.search(r"\s", a) else a for a in value)
    line = value.strip(" \t")
    program = _program(line, private)
    if _SCRIPT.search(line):
        return program
    if _FILE.search(line):
        return (program + " 凭据文件").strip()
    if program in ("python", "python3", "perl", "ruby", "node") and re.search(r"\s-[ce]\b", line):
        return program
    if not program and not line.startswith(MASK + " ") and not re.match(r"[a-zA-Z_]\w*=", line):
        return ""
    if ("\\" in line or "`" in line or "$(" in line or "${" in line or _ATTACHED.search(line)
            or ((">" in line or "|" in line) and re.search(r"\b(?:echo|printf)\s", line))):
        return program
    return _redact(line, private)[:200]


def evidence_command(value):
    """Never turn a shortened or redacted display string into evidence of a real test."""
    if not fits(value):
        return None
    line = " ".join(value) if isinstance(value, list) else value
    # Local runner recognition has its own strict argv grammar. A long test
    # node ID or an absolute test-bin path can be valid even if hidden in the UI.
    if not (_SCRIPT.search(line) or _FILE.search(line) or _SECRET.search(line) or _fields(line) != line):
        return value


def hint(name, args, root, private):
    if name == "Bash":
        return "command", command(args.get("command"), private)
    if name in ("Read", "Write", "Edit"):
        field, value = "path", args.get("file_path", args.get("path"))
    elif name in ("Grep", "Glob"):
        field, value = "pattern", args.get("pattern")
    else:
        return None
    if not isinstance(value, str) or not fits(value) or _SCRIPT.search(value):
        return None
    if _FILE.search(value):
        return field, "凭据文件"
    if field == "path" or value.startswith(("/", "~/")):
        path = PurePosixPath(value)
        if ".." in path.parts or "\\" in value or value.startswith("~") or re.match(r"[A-Za-z]:", value):
            return None
        if path.is_absolute():
            if not root or not path.is_relative_to(root):
                return None
            path = path.relative_to(root)
        value = str(path).removeprefix("repo/")
    return field, _redact(value, private)[:80]


def identifier(key, scope=None, private=()):
    if type(key) is int and 0 <= key < 2**63:
        if scope is None:
            return key
    elif not isinstance(key, str) or not key or len(key) > 256:
        return None
    elif (scope is None and _ID.fullmatch(key) and redact_text(key) == key
          and not any(v and v in key for v in private)):
        return key
    raw = f"{scope}:{key}".encode("utf8", "replace")
    return hashlib.sha256(raw).hexdigest()[:24]


class Budget:
    """Charge the UTF-8 JSON delta across all blocks in a single event."""
    def __init__(self):
        self.left = 300

    def add(self, obj, field, value, *, clip=False):
        if value is None or value == "":
            return
        if clip:
            # At most 200 already-redacted characters. Account for JSON escapes
            # as well as UTF-8, without ever walking the original shell input.
            room = self.left - len(field) - 8
            value = value.encode("utf8", "replace").decode()
            for i, char in enumerate(value):
                room -= 2 if char in '"\\\t' else len(char.encode())
                if room < 0:
                    value = value[:i]
                    break
            if not value:
                return
        size = len(json.dumps({field: value}, ensure_ascii=False).encode())
        if size <= self.left:
            obj[field] = value
            self.left -= size


def without_previews(payload):
    """Project back to the original categories for shared streams and failure receipts."""
    if not isinstance(payload, dict):
        return payload
    item = payload.get("item")
    if isinstance(item, dict) and item.get("type") == "command_execution":
        safe = {"type": "command_execution"}
        if type(item.get("exit_code")) is int:
            safe["exit_code"] = item["exit_code"]
        if payload.get("append") and item.get("status") == "failed":
            safe["status"] = "failed"
        return dict(payload, item=safe)
    if isinstance(item, dict) and item.get("type") == "mcp_tool_call" and "command" in item:
        return dict(payload, item={k: v for k, v in item.items() if k != "command"})
    msg = payload.get("msg")
    if isinstance(msg, dict) and msg.get("type") in ("exec_command_begin", "exec_command_end"):
        return dict(payload, msg={"type": msg["type"]})
    if payload.get("type") == "gemini.step" and "command" in payload:
        return {k: v for k, v in payload.items() if k != "command"}
    message = payload.get("message")
    if (payload.get("type") in ("assistant", "user") and isinstance(message, dict)
            and isinstance(message.get("content"), list)):
        fields = {"command", "path", "pattern"}
        if not payload.get("append"):  # scoped links on private additions predate previews
            fields.update(("id", "tool_use_id"))
        blocks = []
        for b in message["content"]:
            if isinstance(b, dict) and b.get("type") in ("tool_use", "server_tool_use", "tool_result"):
                b = {k: v for k, v in b.items() if k not in fields}
            blocks.append(b)
        return dict(payload, message=dict(message, content=blocks))
    return payload
