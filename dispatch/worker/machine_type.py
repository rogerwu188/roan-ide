"""Fail closed on missing, stale, malformed or mismatched authorization for non-work files."""
import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from common import dedicated as labels
from common.deployment import PRIMARY_HOST


def release_timer_installed():
    """Look for the per-user unit installed by install-release-monitor.sh."""
    config = os.environ.get("XDG_CONFIG_HOME")
    root = Path(config) if config and Path(config).is_absolute() else Path.home() / ".config"
    return (root / "systemd/user/agent-runtime-release-monitor.timer").is_file()


def tasks_only(worker):
    """Shared primary development hosts only allow the managed task sweep."""
    station = getattr(worker, "station", None)
    return (getattr(worker, "tasks_only", False)
            or getattr(worker, "host", None) in labels.PRIMARY_SHARED.values()
            or (getattr(worker, "worker_id", None) or "").rpartition(":")[0] in labels.PRIMARY_SHARED.values()
            or bool(station and station[1] in labels.PRIMARY_SHARED))


def device_key(url):
    """Only a site-specific digest leaves the machine. Reinstalling the worker keeps the same ID."""
    try:
        if sys.platform == "darwin":
            text = subprocess.check_output(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                                           text=True, timeout=5, stderr=subprocess.DEVNULL)
            match = re.search(r'"IOPlatformUUID"\s*=\s*"([a-fA-F0-9-]+)"', text)
            value = match[1] if match else ""
        elif sys.platform.startswith("linux") and os.environ.get("AGENT_RUNTIME_CLOUD_ID"):
            # A cloned /etc/machine-id must not join two machines' cleanup permissions.
            value = os.environ["AGENT_RUNTIME_CLOUD_ID"]
        elif sys.platform.startswith("linux"):
            # Use the persistent hardware UUID where available to this unprivileged user.
            try:
                value = Path("/sys/class/dmi/id/product_uuid").read_text().strip()
            except OSError:
                value = Path("/etc/machine-id").read_text().strip()
        else:
            return
        value = value.lower().replace("-", "")
        if re.fullmatch("[a-f0-9]{32}", value) and value not in ("0" * 32, "f" * 32):
            return hashlib.sha256(f"machine-type:{urlsplit(url).hostname}:{value}".encode()).hexdigest()
    except (OSError, ValueError, subprocess.SubprocessError):
        return


def valid(command):
    if (not isinstance(command, dict) or command.get("machine_type") != labels.DEDICATED
            or type(command.get("protocol")) is not int or command["protocol"] != labels.PROTOCOL
            or not isinstance(command.get("epoch"), str) or not re.fullmatch("[0-9a-f]{32}", command["epoch"])
            or type(command.get("line")) is not int or not 0 <= command["line"] <= 1 << 63
            or type(command.get("primary")) is not bool or not isinstance(command.get("worker"), str)
            or not command["worker"] or not isinstance(command.get("device"), str)
            or not re.fullmatch("[0-9a-f]{64}", command["device"])
            or "current" not in command or not isinstance(command.get("review"), dict)):
        return False
    if command["primary"] and command["worker"].rpartition(":")[0] in labels.PRIMARY_SHARED.values():
        return False
    current = command["current"]
    if current is not None and (not isinstance(current, str) or not re.fullmatch("[0-9a-f]{32}", current)):
        return False
    review = command["review"]
    return not review or (current is not None and review.get("id") == current
                          and isinstance(review.get("paths"), list) and len(review["paths"]) == 1
                          and isinstance(review["paths"][0], str) and review["paths"][0].startswith("/")
                          and isinstance(review.get("as_output", False), bool))


def permission(worker, reply):
    if (not isinstance(reply, dict) or reply.get("ok") is not True
            or reply.get("machine_type") != labels.DEDICATED):
        return
    command = reply.get("dedicated")
    if (not valid(command) or command["worker"] != getattr(worker, "worker_id", None)
            or command["device"] != getattr(worker, "cleanup_device", None)
            or "machine_num" not in reply or (reply["machine_num"] is not None and
                    (type(reply["machine_num"]) is not int or not 0 <= reply["machine_num"] <= 9999))):
        return
    if not command["primary"] and PRIMARY_HOST and urlsplit(getattr(worker, "url", "")).hostname == PRIMARY_HOST:
        return
    if command["primary"] and (reply["machine_num"] in labels.PRIMARY_SHARED
                               or getattr(worker, "host", None) in labels.PRIMARY_SHARED.values()):
        return
    return command


def active(worker):
    state = getattr(worker, "dedicated", None)
    return bool(state and state.expires > time.monotonic() and valid(state.command)
                and state.command["worker"] == getattr(worker, "worker_id", None)
                and state.command["device"] == getattr(worker, "cleanup_device", None)
                and not getattr(worker, "station_registering", False)
                and not getattr(worker, "stopping", False)
                and (not getattr(worker, "control", None) or getattr(worker.control, "active", False)))
