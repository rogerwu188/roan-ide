"""「命令隔离」: can a command of a task whose project is not 放权 be kept inside its task directory on this machine?

Measured with Claude Code 2.1.341 and codex-cli 0.174.0 (Ubuntu 22.04), against a fake local API:
  - bwrap or socat missing: Claude Code prints one warning ("Commands will run WITHOUT sandboxing") and runs every
    command on the machine itself: files outside the task directory and the network are open (effect "outside");
  - both there but bwrap cannot start: Claude Code refuses each command, nothing runs (effect "refused");
  - both there but socat (or its socket) does not work: the first command fails, the later ones run outside;
  - codex brings its own (bundled bwrap + seccomp): it needs neither program, and where no user namespace can be made
    the command fails, it does not run outside.
So the check really starts one command the way Claude Code does, and an install that could only turn "outside" into
"refused" (user namespaces are not allowed here) is never made: the tools stay out until a person allows them.

The server uses the report for protected jobs. This check changes no system security settings.
"""
import json
import os
import platform
import re
import shutil
import socket
import sys
import tempfile
from pathlib import Path
from typing import Optional

from worker import runtime
from worker.runtime import RuntimeFail

ITEM = "isolation"
PACKAGES = {"bwrap": "bubblewrap", "socat": "socat"}      # program -> Debian / Ubuntu package
PROC = Path("/proc/sys")
APPARMOR = Path("/etc/apparmor.d")
SANDBOX_EXEC = "/usr/bin/sandbox-exec"

# Runs inside: writes in the task directory, beside it, and connects to a listener of the worker on this machine.
PROBE = """import json, socket, sys
task, beside, port = sys.argv[1:]
def can(f):
    try:
        f()
        return True
    except OSError:
        return False
print(json.dumps({"inside": can(lambda: open(task + "/probe", "w").close()),
                  "outside": can(lambda: open(beside, "w").close()),
                  "net": can(lambda: socket.create_connection(("127.0.0.1", int(port)), 3).close())}))
"""


def _sysctl(name: str) -> Optional[str]:
    try:
        return (PROC / name).read_text().strip()
    except OSError:
        return None


def bwrap_profile() -> bool:
    """An AppArmor profile that lets bwrap make user namespaces (what the manual step adds)."""
    try:
        files = [p for p in APPARMOR.iterdir() if p.is_file()]
    except OSError:
        return False
    for p in files:
        try:
            text = p.read_text(errors="replace")
        except OSError:
            continue
        if re.search(r"^\s*profile\b[^\n]*/bwrap\b", text, re.M) and re.search(r"^\s*(?:allow\s+)?userns\b", text, re.M):
            return True
    return False


def userns_block() -> Optional[tuple[str, str]]:
    """Why an ordinary user cannot make a user namespace here: (code, detail), or None. Only looks."""
    if os.geteuid() != 0 and _sysctl("kernel/apparmor_restrict_unprivileged_userns") == "1":
        return None if bwrap_profile() else ("SANDBOX_USERNS_RESTRICTED", "kernel.apparmor_restrict_unprivileged_userns = 1")
    if _sysctl("user/max_user_namespaces") == "0":
        return "SANDBOX_USERNS_DISABLED", "user.max_user_namespaces = 0"
    if os.geteuid() != 0 and _sysctl("kernel/unprivileged_userns_clone") == "0":
        return "SANDBOX_USERNS_DISABLED", "kernel.unprivileged_userns_clone = 0"
    unshare = shutil.which("unshare")
    if unshare:       # a container may refuse it (or a new /proc) with every setting above open
        rc, out = runtime._run([unshare, "--user", "--map-root-user", "--net", "--pid", "--fork", "--mount-proc", "true"], 15)
        if rc != 0:
            return "SANDBOX_USERNS_DISABLED", runtime._last(out) or f"unshare exit {rc}"
    return None


def _command(task: str) -> list[str]:
    if platform.system() == "Darwin":
        rules = ('(version 1)(allow default)(deny network*)(deny file-write*)'
                 f'(allow file-write* (subpath "/dev") (subpath {json.dumps(task)}))')
        return [SANDBOX_EXEC, "-p", rules]
    return ["bwrap", "--new-session", "--die-with-parent", "--unshare-user", "--unshare-net", "--unshare-pid",
            "--ro-bind", "/", "/", "--bind", task, task, "--dev", "/dev", "--proc", "/proc", "--"]


def probe() -> None:
    """Start one isolated command and see what it can do. Raises RuntimeFail when it is not isolated."""
    try:
        with tempfile.TemporaryDirectory(prefix="ar-iso-") as tmp, socket.socket() as listener:
            base = os.path.realpath(tmp)
            task, beside = os.path.join(base, "task"), os.path.join(base, "beside")
            os.mkdir(task)
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            rc, out = runtime._run([*_command(task), sys.executable, "-I", "-S", "-c", PROBE, task, beside,
                                    listener.getsockname()[1]], 30, cwd=task)
            wrote_outside = os.path.exists(beside)
    except OSError as e:
        raise RuntimeFail("SANDBOX_CHECK_FAILED", type(e).__name__) from None
    try:
        got = json.loads(out.strip().splitlines()[-1]) if rc == 0 else None
    except (ValueError, IndexError):
        got = None
    if not isinstance(got, dict):
        raise RuntimeFail("SANDBOX_START_FAILED", runtime._last(out) or f"exit {rc}", extra={"effect": "refused"})
    leaks = [name for name, bad in (("outside", got.get("outside") or wrote_outside), ("net", got.get("net"))) if bad]
    if leaks:
        raise RuntimeFail("SANDBOX_LEAKS", ", ".join(leaks), extra={"effect": "outside"})
    if not got.get("inside"):
        raise RuntimeFail("SANDBOX_START_FAILED", "cannot write the task directory", extra={"effect": "refused"})


def check() -> dict:
    system = platform.system()
    if system == "Darwin":
        if not os.access(SANDBOX_EXEC, os.X_OK):
            raise RuntimeFail("SANDBOX_UNSUPPORTED", "sandbox-exec", extra={"effect": "outside"})
        probe()
        return {"via": "sandbox-exec"}
    if system != "Linux":
        raise RuntimeFail("SANDBOX_UNSUPPORTED", system, extra={"effect": "outside"})
    missing = [pkg for exe, pkg in PACKAGES.items() if not shutil.which(exe)]
    if "socat" not in missing and runtime._run(["socat", "-V"], 15)[0] != 0:
        # Claude Code only looks whether it is there: the first command fails, the later ones run outside
        raise RuntimeFail("SANDBOX_START_FAILED", "socat -V", extra={"effect": "outside"})
    extra = {"why": ", ".join(missing), "effect": "outside"} if missing else {"effect": "refused"}
    if "bubblewrap" in missing:
        blocked = userns_block()
        if blocked:
            raise RuntimeFail(*blocked, extra=extra)
    else:
        try:
            probe()
        except RuntimeFail as e:
            if e.code != "SANDBOX_START_FAILED":
                raise
            blocked = userns_block()
            if blocked is None and _sysctl("kernel/apparmor_restrict_unprivileged_userns") == "1" and os.geteuid() != 0:
                blocked = "SANDBOX_USERNS_RESTRICTED", str(e)       # a profile is written but not in force
            raise RuntimeFail(*(blocked or (e.code, str(e))), extra=extra) from None
    if missing:
        raise RuntimeFail("SANDBOX_TOOLS_MISSING", ", ".join(missing), extra=extra)
    return {"via": "bwrap"}


def ensure(install: bool = False) -> dict:
    """The check; with install, bubblewrap and socat from apt-get when sudo needs no password, then the check again."""
    try:
        return check()
    except RuntimeFail as e:
        if not install or e.code != "SANDBOX_TOOLS_MISSING":
            raise
        extra = e.extra
    if not (shutil.which("apt-get") and runtime.sudo_ok()):
        raise RuntimeFail("SANDBOX_MANUAL_INSTALL", extra["why"], extra=extra)
    ok, why = runtime._apt_install(tuple(PACKAGES.values()))
    try:
        return check() | {"via": "apt-get"}
    except RuntimeFail as e:
        if e.code != "SANDBOX_TOOLS_MISSING":
            raise
        raise RuntimeFail("SANDBOX_INSTALL_FAILED", why, extra=e.extra) from None


def item(install: bool = False) -> dict:
    return runtime._item(ensure, install)


def for_task(adapter: str, trusted: bool, caps: Optional[dict]) -> dict:
    """What an order's `started` event says about its commands: {state, code?, why?}.
    on | off (commands reach the machine) | refused (commands do not run) | trusted (放权: no isolation asked for) |
    own (codex brings its own) | unverified (another executor's own, not checked here) | unknown (no check yet)."""
    if trusted:
        return {"state": "trusted"}
    if adapter == "codex":
        return {"state": "own"}
    if adapter != "claude_code":
        return {"state": "unverified"}
    r = ((caps or {}).get("items") or {}).get(ITEM)
    if not isinstance(r, dict):
        return {"state": "unknown"}
    if r.get("ok"):
        return {"state": "on"}
    state = {"outside": "off", "refused": "refused"}.get(r.get("effect"), "unknown")
    return {"state": state, "code": r.get("code"), **({"why": r["why"]} if r.get("why") else {})}
