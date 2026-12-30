"""what the server keeps and shows of a machine's RustDesk (remote desktop, https://rustdesk.com).

The worker's heartbeat says {"installed": bool, "id": "...", "error_code": "..."}. Only those three fields are
kept (anything else, e.g. a password someone's worker might send, is dropped before it is stored). The ID and the
enterprise ID server (ROAN_RUSTDESK_SERVER) are shown to an admin only; everyone else sees installed or not.
No FastAPI here: the rules are tested without the server's dependencies.
"""
import re
from typing import Any, Optional

DOWNLOAD_URL = "https://rustdesk.com/download"
ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,32}$")
CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,47}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.:\[\]_-]{1,253}$")


def clean(report: Any) -> Optional[dict]:
    """None when the worker said nothing usable (an older worker): keep what is stored."""
    if not isinstance(report, dict):
        return None
    out = {"installed": report.get("installed") is True}
    rid, code = report.get("id"), report.get("error_code")
    if out["installed"] and isinstance(rid, str) and ID_RE.match(rid.strip()):
        out["id"] = rid.strip()
    if isinstance(code, str) and CODE_RE.match(code):
        out["error_code"] = code
    return out


def id_server(value: Optional[str]) -> Optional[str]:
    v = (value or "").strip()
    return v if HOST_RE.match(v) else None


def view(stored: Optional[dict], admin: bool, server: Optional[str] = None) -> dict:
    """{"rustdesk": {installed, reported, error_code?, id?}, "download_url", "id_server"?}; id / id_server: admin only."""
    r = stored if isinstance(stored, dict) else {}
    rd = {"installed": bool(r.get("installed")), "reported": bool(r)}
    if r.get("error_code"):
        rd["error_code"] = r["error_code"]
    out = {"rustdesk": rd, "download_url": DOWNLOAD_URL}
    if admin:
        if rd["installed"] and r.get("id"):
            rd["id"] = r["id"]
        srv = id_server(server)
        if srv:
            out["id_server"] = srv
    return out
