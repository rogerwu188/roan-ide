"""Optional Ubuntu desktop. No install, IPC, filesystem wait or credential delivery on the heartbeat path."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

from common import machine

BASE = Path("/var/lib/roan-desktop")
SCRIPT = Path(__file__).with_name("desktop_install.py")
UNIT = "roan-desktop-install"


def eligible(worker):
    return sys.platform == "linux" and machine.is_cloud_host(getattr(worker, "host", None))


def report(worker):
    if not eligible(worker):
        return {}
    manual = getattr(worker, "desktop_manual", False)
    return {"desktop": {"version": 1, "manual": manual, **getattr(worker, "desktop_progress", {})}}


def run(*args, data=None):
    return subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=20, check=True).stdout


def reconcile(command):
    progress = BASE / "progress"
    current = json.loads(progress.read_text()) if progress.exists() else {}
    step = current.get("step", "check")
    if step != "installed" and current.get("attempt") != command["attempt"]:
        # A transient system unit survives worker upgrades, releases the worker's cgroup and
        # serializes concurrent generations. Never put a credential in this command.
        try:
            locale = os.getenv("LC_ALL") or os.getenv("LC_MESSAGES") or os.getenv("LANG", "")
            lang = "zh_CN.UTF-8" if locale.lower().startswith("zh") else "C.UTF-8"
            run("sudo", "-n", "systemd-run", "--collect", "--no-block", "--unit=" + UNIT,
                "--property=Nice=10", "--property=IOSchedulingClass=idle", "--setenv=LANG=" + lang,
                "/usr/bin/python3", "-I", str(SCRIPT), "--attempt", command["attempt"],
                "--server", command["server"], "--key", command["key"],
                "--language", command.get("language", "en"))
        except (OSError, subprocess.SubprocessError):
            return {"state": "failed", "step": "check", "error": "PERMISSION"}
        return {"state": "installing", "step": "check"}
    if current.get("error"):
        return {"state": "failed", "step": step, "error": current["error"]}
    if step != "installed":
        try:
            run("systemctl", "is-active", "--quiet", UNIT)
        except subprocess.CalledProcessError:
            return {"state": "failed", "step": step, "error": "INTERRUPTED"}
        return {"state": "installing", "step": step}
    raw = run("sudo", "-n", "/usr/bin/python3", "-I", str(SCRIPT), "--sync", data=json.dumps(command).encode())
    return dict(json.loads(raw), step=step)


def refresh(worker, language):
    # Separate from the install unit and its lock. An apt failure must never
    # interrupt the existing desktop or delay the one-time password POST.
    if language not in ("zh", "en", "ja", "ko", "es"):
        return
    previous, retry = getattr(worker, "desktop_retry", (None, 0))
    if language == previous and time.monotonic() < retry:
        return
    worker.desktop_retry = (language, time.monotonic() + 300)
    try:
        run("sudo", "-n", "systemd-run", "--collect", "--no-block", "--unit=roan-desktop-refresh",
            "--property=Nice=10", "--property=IOSchedulingClass=idle",
            "/usr/bin/python3", "-I", str(SCRIPT), "--refresh", "--language", language)
    except (OSError, subprocess.SubprocessError):
        pass  # no success marker, retry on a later heartbeat


async def update(worker, command):
    if not eligible(worker):
        return
    try:
        origin = worker.url
        worker.desktop_manual = await asyncio.to_thread((BASE / "manual").is_file)
        if not isinstance(command, dict):
            worker.desktop_progress = {}
            return
        url = urlsplit(origin)
        if url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")):
            return
        if not all(isinstance(command.get(k), str) and re.fullmatch("[0-9a-f]{32}", command[k])
                   for k in ("attempt", "generation")):
            return
        tag = {k: command[k] for k in ("generation", "attempt")}
        try:
            owner = hashlib.sha256(f"{origin.rstrip('/')}|{worker.worker_id}".encode()).hexdigest()
            result = await asyncio.to_thread(reconcile, dict(command, owner=owner))
            value = result.pop("password", None)
            if value:
                try:
                    if origin != worker.url or getattr(worker, "stopping", False):
                        return
                    # Never use an event queue, outbox, migration redirect, or automatic retry for this POST.
                    response = await worker.http.post(origin + "/w/cloud-desktop/password",
                        json=dict(tag, worker_id=worker.worker_id, id=result["id"], password=value,
                                  online=result["state"] == "ready"),
                        follow_redirects=False, timeout=12)
                    if response.status_code != 200 or response.json().get("ok") is not True:
                        result.update(state="failed", error="DELIVERY")
                except Exception:
                    result.update(state="failed", error="DELIVERY")
            worker.desktop_progress = tag | {k: result[k] for k in ("state", "step", "error", "id") if k in result}
            if result.get("refresh"):
                await asyncio.to_thread(refresh, worker, result["refresh"])
            else:
                worker.desktop_retry = (None, 0)
        except Exception:
            worker.desktop_progress = dict(tag, state="failed", step="session", error="SERVICE")
    except Exception:
        # No exception strings, response bodies or subprocess output in worker diagnostics.
        worker.desktop_progress = {}


def receive(worker, command):
    if not eligible(worker):
        return
    job = getattr(worker, "desktop_job", None)
    if job is None or job.done():
        worker.desktop_job = asyncio.create_task(update(worker, command))
