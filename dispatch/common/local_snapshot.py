"""an earlier change v1 plain text manifests, verified independently by the scheduler and worker."""
import json
import re
import unicodedata

FEATURE = "local_snapshot_v1"
INPUT = "roan-local-v1.json"
OUTPUT = "roan-changes-v1.json"
MAX_FILES, MAX_FILE, MAX_BYTES = 2000, 1 << 20, 12 << 20

EXCLUDED = {"node_modules", "vendor", "dist", "build", "target", "out", "coverage", "__pycache__", "venv", "env"}
SECRET = re.compile(r"(^|[._-])(credentials?|secrets?|tokens?|passwords?|id_rsa|id_ed25519|id_ecdsa|id_dsa|"
                    r"private[._-]?key)([._-]|$)|\.(pem|key|p12|pfx|jks|keystore|env)$", re.I)
KEY = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.I)
DEVICE = re.compile(r"^(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)", re.I)


def _excluded(name):
    return name.startswith(".") or name.lower() in EXCLUDED or SECRET.search(name)


def _part(name):
    if (not name or len(name.encode()) > 255 or name.endswith((" ", ".")) or DEVICE.match(name)
            or re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', name)):
        raise ValueError("文件名不受支持")


def _text(text):
    if not isinstance(text, str) or "\x00" in text or KEY.search(text):
        raise ValueError("仅支持无密钥的 UTF-8 文本")
    if len(text.encode()) > MAX_FILE:
        raise ValueError("单个文本文件超过 1 MiB")


def _validate(paths):
    seen = {unicodedata.normalize("NFC", path).lower() for path in paths}
    if len(seen) != len(paths):
        raise ValueError("路径重名")
    for name in seen:
        parts = name.split("/")
        if any("/".join(parts[:i]) in seen for i in range(1, len(parts))):
            raise ValueError("目录和文件重名")


def _object(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("重复字段")
    return row


def _parse(data: bytes, field: str):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise ValueError("快照或变更包为空或超过 12 MiB")
    try:
        doc = json.loads(data.decode(), object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise ValueError("仅支持 UTF-8 JSON 文件包，字段不能重复") from None
    if (not isinstance(doc, dict) or set(doc) != {"version", "id", field}
            or type(doc["version"]) is not int or doc["version"] != 1
            or not isinstance(doc["id"], str) or not re.fullmatch("[a-f0-9]{32}", doc["id"])
            or not isinstance(doc[field], list) or len(doc[field]) > MAX_FILES
            or (field == "files" and not doc[field])):
        raise ValueError("文件包格式或文件数量无效")
    files = {}
    for item in doc[field]:
        # Only relative paths and plain text are representable. Reject aliases, links and extra metadata.
        if not isinstance(item, dict) or set(item) != {"path", "text"} or not isinstance(item["path"], str):
            raise ValueError("文件项格式无效")
        name = item["path"]
        parts = name.split("/", 64)
        if name in files or len(parts) > 64 or any(_excluded(p) for p in parts):
            raise ValueError("路径重复、层级过深或命中过滤规则")
        for part in parts:
            _part(part)
        if field != "changes" or item["text"] is not None:
            _text(item["text"])
        files[name] = item["text"]
    _validate(files)
    return doc["id"], files


def parse_snapshot(data: bytes) -> tuple[str, dict[str, str]]:
    return _parse(data, "files")


def parse_changes(data: bytes) -> tuple[str, dict[str, str | None]]:
    return _parse(data, "changes")
