"""Prepare Windows browser integration once, on the worker's first machine report."""
import os
from pathlib import Path

from common import machine

SYSTEM_OPENER = "/usr/local/bin/winopen"
USER_OPENER = "~/.local/bin/winopen"
# Keep the URL a single argument, including any query parameters from the sign-in page.
OPENER_SCRIPT = '''#!/bin/sh
exec "/mnt/c/Windows/System32/rundll32.exe" url.dll,FileProtocolHandler "$1"
'''


def ensure_opener() -> str:
    """Older workers can add a private copy without sudo. Never overwrite an existing tool."""
    try:
        system = Path(SYSTEM_OPENER)
        if system.is_file() and os.access(system, os.X_OK):
            return SYSTEM_OPENER
        local = Path(USER_OPENER).expanduser()
        local.parent.mkdir(parents=True, exist_ok=True)
        try:
            with local.open("x", encoding="ascii") as out:
                out.write(OPENER_SCRIPT)
                out.flush()
                os.fchmod(out.fileno(), 0o700)
        except FileExistsError:
            pass
        if local.is_file() and os.access(local, os.X_OK):
            return USER_OPENER
    except (OSError, RuntimeError):
        pass  # a read-only home must not prevent a worker from coming online
    return ""


def startup_identity() -> dict:
    info = machine.read_identity()
    if info.get("os") == "wsl":
        info["wsl_opener"] = ensure_opener()
    return info
