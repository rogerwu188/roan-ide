"""is RustDesk (open-source remote desktop, https://rustdesk.com) installed on this machine, and its ID.

Read only. The heartbeat carries {"installed": bool, "id": "123456789"} or {"installed": bool, "error_code": ...}.
- installed: the `rustdesk` command / /usr/bin/rustdesk (Linux), /Applications/RustDesk.app (macOS), the usual
  install paths (Windows).
- id: `rustdesk --get-id` first; when it prints nothing (on Linux it may need the service), the `id = '...'` line of
  the user's RustDesk.toml. Only that one line is matched: no password, key, salt or permanent-password field is
  ever parsed, kept or sent.
Never raises: a failure is an error code, and it never stops the worker from taking orders.
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

DOWNLOAD_URL = "https://rustdesk.com/download"
ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,32}$")
TOML_ID = re.compile(r"""^\s*id\s*=\s*['"]([A-Za-z0-9_-]{6,32})['"]\s*$""")
CODES = {
    "RUSTDESK_ID_UNAVAILABLE": "RustDesk is installed but did not give its ID (start it once, or run as its user)",
    "RUSTDESK_DETECT_FAILED": "checking for RustDesk failed",
}


def _home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def binary(platform: Optional[str] = None) -> Optional[str]:
    """Path of the RustDesk program, or None when it is not installed."""
    platform = platform or sys.platform
    if platform.startswith("linux"):
        found = shutil.which("rustdesk")
        if found:
            return found
        return next((p for p in ("/usr/bin/rustdesk", "/usr/local/bin/rustdesk", "/opt/rustdesk/rustdesk")
                     if os.path.exists(p)), None)
    if platform == "darwin":
        for app in ("/Applications/RustDesk.app", str(_home() / "Applications/RustDesk.app")):
            if os.path.isdir(app):
                exe = os.path.join(app, "Contents/MacOS/RustDesk")
                return exe if os.path.exists(exe) else app
        return None
    if platform.startswith("win"):
        roots = [os.environ.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
        for root in filter(None, roots):
            for rel in ("RustDesk\\rustdesk.exe", "Programs\\RustDesk\\rustdesk.exe"):
                p = os.path.join(root, rel)
                if os.path.exists(p):
                    return p
        return shutil.which("rustdesk")
    return shutil.which("rustdesk")


def config_files(platform: Optional[str] = None) -> list[Path]:
    platform = platform or sys.platform
    home = _home()
    if platform == "darwin":
        return [home / "Library/Preferences/com.carriez.RustDesk/RustDesk.toml"]
    if platform.startswith("win"):
        appdata = os.environ.get("APPDATA")
        return [Path(appdata) / "RustDesk/config/RustDesk.toml"] if appdata else []
    return [home / ".config/rustdesk/RustDesk.toml"]


def id_from_command(exe: str, timeout: float = 5) -> Optional[str]:
    if not exe or os.path.isdir(exe):
        return None
    try:
        out = subprocess.run([exe, "--get-id"], capture_output=True, text=True, timeout=timeout,
                             stdin=subprocess.DEVNULL).stdout or ""
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    # the ID is the last word that looks like one (some builds print a log line first)
    words = [w for w in out.split() if ID_RE.match(w)]
    return words[-1] if words else None


def id_from_config(path: Path) -> Optional[str]:
    """Only the `id = '...'` line; every other line (password, salt, key, ...) is skipped unparsed."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = TOML_ID.match(line)
                if m:
                    return m.group(1)
    except OSError:
        return None
    return None


def detect(platform: Optional[str] = None) -> dict:
    """{"installed": bool, "id"?: str, "error_code"?: str}; never any other field."""
    exe = None
    try:
        exe = binary(platform)
        if not exe:
            return {"installed": False}
        rid = id_from_command(exe)
        if not rid:
            rid = next(filter(None, (id_from_config(p) for p in config_files(platform))), None)
        return {"installed": True, "id": rid} if rid else {"installed": True, "error_code": "RUSTDESK_ID_UNAVAILABLE"}
    except Exception:
        return {"installed": bool(exe), "error_code": "RUSTDESK_DETECT_FAILED"}
