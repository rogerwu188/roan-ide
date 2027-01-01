"""Personal Antigravity only. No prompt, settings files, account identifiers or raw diagnostics."""
import asyncio
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from subprocess import run as run_status
from time import time

import httpx

import adapters
from adapters import ADAPTERS, GEMINI_MODEL, gemini_enabled, gemini_model, gemini_program, gemini_requested
from common.executors import GEMINI_SETUP_HINTS
from worker.gemini_usage import DENIED, personal_metadata, table

FEATURE = "gemini_personal_v1"
SITE_FEATURE = "gemini_site_v1"      # takes the owner's switch and the model from the station, without a restart
MAX_MODELS = 60
VERSION = re.compile(r"(?:(?:agy|Antigravity CLI)(?: version)? )?v?(\d+)\.(\d+)\.(\d+)", re.I)
REASONS = {
    "missing": "需要官方 Antigravity CLI (agy ≥1.5.22) 和 Gemini 适配器",
    "model": "当前账号的 agy models 里没有要用的 gemini-* 型号",
    "auth": "请确认账号登录状态和用量查询结果",
    "quota": "Gemini 账号额度用尽",
    "error": "无法确认 Gemini 账号额度",
    "timeout": "agy 状态查询超时",
}
# Only these environment names are copied to the status commands.
ENV = ("HOME", "PATH", "USER", "LOGNAME", "LANG", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
       "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
WINDOWS = {300: "primary", 10080: "secondary"}


def allowed(task, offered):
    return (task.get(FEATURE) is True and gemini_enabled()
            and "gemini" in offered and "gemini" in ADAPTERS)


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def shape(value):
    # Fixed vocabulary. Never describe an arbitrary key, a string, an identifier or a count.
    return {dict: "object", list: "array", bool: "boolean", int: "number", float: "number",
            str: "text", type(None): "null"}[type(value)]


def decode_usage(raw, diagnostic):
    """Recognize the documented headless envelope; its usage field counts tokens.

    Only the CLI process establishes provenance. JSON or plan labels alone never
    grant access. Keep candidate JSON row shapes available for local diagnosis.
    """
    data = json.loads(raw, object_pairs_hook=unique)
    diagnostic["root"] = shape(data)
    if isinstance(data, dict) and ("status" in data or "response" in data):
        diagnostic["envelope"] = "unsupported"
        if data.get("status") != "SUCCESS" or not isinstance(data.get("response"), str):
            return None, False
        if not personal_metadata(data):
            return None, False
        diagnostic["envelope"] = "success"
        text = data["response"].strip()
        diagnostic["response"] = "text"
        if text.startswith(("{", "[")):
            data = json.loads(text, object_pairs_hook=unique)
            diagnostic["response"] = shape(data)
        else:
            rows = table(text)
            diagnostic["table_recognized"] = bool(rows)
            return rows, bool(rows)
    if isinstance(data, dict):
        diagnostic["members"] = sorted({shape(v) for v in data.values()})
        data = data.get("quotas")
    if isinstance(data, list):
        diagnostic["items"] = sorted({shape(v) for v in data})
        fields = ("model_group", "window_minutes", "remaining_count", "remaining_percent", "resets_at")
        diagnostic["fields"] = {key: sorted({shape(row[key]) for row in data if isinstance(row, dict) and key in row})
                                for key in fields}
        # Arbitrary nested JSON and statusLine objects are not the CLI report.
        return data, False
    return None, False


def reset_epoch(value):
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:Z|[+-]\d\d:\d\d)", value):
        value = int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    if type(value) is not int or not time() < value < 10**10:
        raise ValueError
    return value


def usage(raw, diagnostic=None):
    """Summarize the report independently of the personal-use declaration."""
    diagnostic = {} if diagnostic is None else diagnostic
    rows, confirmed = decode_usage(raw, diagnostic)
    if rows is None:
        return "auth", {}
    try:
        health, extra = windows(rows)
    except ValueError:
        diagnostic["row_structure"] = "unsupported"
        return "auth", {}
    diagnostic["row_structure"] = "candidate" if health in ("ok", "quota") else "incomplete"
    if confirmed is not True or health == "error":
        return "auth", {}
    return health, extra


def windows(rows):
    """Internal normalized rows, not a claim about the wire format of agy usage."""
    limits, seen = {}, set()
    exhausted = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError
        group = row.get("model_group")
        if group in ("Claude", "GPT", "Claude and GPT", "Claude and GPT models"):
            continue
        if group not in ("Gemini", "Gemini models"):
            raise ValueError
        minutes = row.get("window_minutes")
        if type(minutes) is not int or minutes not in WINDOWS or minutes in seen:
            raise ValueError
        seen.add(minutes)
        reset = reset_epoch(row.get("resets_at"))
        if row.get("unknown") is True and "remaining_count" not in row and "remaining_percent" not in row:
            continue
        if "remaining_count" in row and "remaining_percent" not in row:
            left = row["remaining_count"]
            if type(left) is not int or left < 0:
                raise ValueError
        else:
            left = row.get("remaining_percent")
            if type(left) not in (float, int) or not 0 <= left <= 100 or "remaining_count" in row:
                raise ValueError
            window = {"window_minutes": minutes, "used_percent": 100 - left}
            if reset is not None:
                window["resets_at"] = reset
            limits[WINDOWS[minutes]] = window
        if left == 0:
            exhausted.append(reset)
    extra = {"quota": {"rate_limits": limits}} if limits else {}
    if exhausted:
        if None not in exhausted:
            extra["resets_at"] = max(exhausted)
        else:
            extra["reset_unknown"] = True
        return "quota", extra
    if not seen:
        return "error", {}
    if len(limits) != len(WINDOWS):
        extra["health_reason"] = "账号及型号已核验，未取得完整额度百分比"
    return "ok", extra


def check(diagnostic=None):
    local = diagnostic is not None
    if not local:
        diagnostic = {}
    model = gemini_model()
    listed = []

    def report(health, extra=None):
        result = {"health": health, **(extra or {})}
        if health in ("ok", "quota"):
            result["account_type"] = "subscription"
        if GEMINI_MODEL.fullmatch(model):
            result["active_model"] = model
        if listed:      # model names only, for the site's 可用模型 list
            result["models"] = listed
        if adapters.gemini_site is not None and not local:
            result["via"] = "site"      # on only for as long as the station says so
        if health != "ok":
            result["health_reason"] = REASONS[health]
        return result

    def denied(code):
        return report("auth") | {"setup_code": code, "health_reason": GEMINI_SETUP_HINTS[code]}

    if gemini_requested() and not gemini_enabled():
        return denied("owner_required")
    if not gemini_enabled() or (not local and "gemini" not in ADAPTERS):
        return report("missing")
    binary = gemini_program()
    if not binary:
        return report("missing")
    if adapters.gemini_site is None and not GEMINI_MODEL.fullmatch(model):
        return report("model")
    if any(k.startswith(("GEMINI_", "GOOGLE_", "ANTIGRAVITY_", "AGY_", "CLOUDSDK_")) for k in os.environ):
        return denied("account")
    env = {k: os.environ[k] for k in ENV if k in os.environ}
    try:
        with tempfile.TemporaryDirectory(prefix="ar-agy-") as cwd:
            def run(*args):
                return run_status([binary, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)

            version = run("--version")
            match = VERSION.fullmatch(version.stdout.decode().strip())
            if version.returncode or not match or tuple(map(int, match.groups())) < (1, 5, 22):
                return report("missing")
            diagnostic["version_supported"] = True
            status = run("login", "--status")
            if status.returncode:
                return report("auth" if status.returncode == 1 else "error")
            login_text = status.stdout.decode().strip()
            if DENIED.search(login_text):
                return denied("account")
            if login_text.startswith("{"):
                login = json.loads(login_text, object_pairs_hook=unique)
                if not personal_metadata(login):
                    return denied("account")
            diagnostic["signed_in"] = True
            models = run("models")
            listing = models.stdout.decode()
            if DENIED.search(listing):
                return denied("account")
            if models.returncode:
                return report("model")
            listed = list(dict.fromkeys(name for line in listing.splitlines() for name in line.split()[:1]
                                        if len(name) <= 80 and GEMINI_MODEL.fullmatch(name)))[:MAX_MODELS]
            adapters.gemini_listed = set(listed)
            if model not in listed:
                return report("model")
            diagnostic["model_listed"] = True
            result = run("usage", "--json")
            if result.returncode:
                return denied("usage_failed")
            try:
                health, extra = usage(result.stdout, diagnostic)
            except (ValueError, OverflowError, RecursionError):
                return denied("usage_format")
            if health == "auth":
                return denied("usage_format")
            if health == "ok" and not local:
                # Late installation: pin the same absolute program as the probe.
                os.environ["AGENT_RUNTIME_GEMINI_BIN"] = binary
            return report(health, extra)
    except subprocess.TimeoutExpired:
        return report("timeout")
    except (FileNotFoundError, PermissionError):
        return report("missing")
    except (ValueError, OSError, OverflowError, RecursionError):
        return report("error")


async def reject_lease(worker, tid, owner, message="Gemini personal lease required", *, code="ADAPTER_UNAVAILABLE"):
    # Too early for the normal task lifecycle. Do not even inspect the task directory.
    body = {**owner, "status": "failed", "error_code": code,
            "error_msg": message}
    while not worker.stopping:
        try:
            response = await worker.post(f"/w/tasks/{tid}/complete", body)
            if response.status_code < 500:
                return
        except (OSError, httpx.HTTPError):
            pass
        await asyncio.sleep(3)


def failure(state):
    health = state["health"]
    if health == "quota":
        result = {"quota_limited": True}
        if state.get("resets_at") is not None:
            result["resets_at"] = state["resets_at"]
        return dict(error_code="QUOTA", error_msg=REASONS["quota"], result=result)
    # The server blocks auth by usage. REPO_AUTH would revoke repository access;
    # QUOTA would invent a reset and could requeue an authentication failure.
    code = "GEMINI_AUTH" if health == "auth" else "ADAPTER_UNAVAILABLE"
    return dict(error_code=code, error_msg=GEMINI_SETUP_HINTS.get(state.get("setup_code")) or REASONS.get(health, REASONS["error"]))


async def preflight(worker, task, probe):
    probed_at = datetime.now(timezone.utc).isoformat()
    state = await probe("gemini") or {"health": "error"}
    if not allowed(task, worker.adapters):
        return dict(error_code="ADAPTER_UNAVAILABLE", error_msg="Gemini personal lease required")
    if (state.get("health") == "ok" and state.get("account_type") == "subscription"
            and state.get("active_model") == gemini_model()):
        wanted = task.get("requested_model")
        if (task.get("model_policy") and isinstance(wanted, str) and state.get("models")
                and wanted != gemini_model() and wanted not in state["models"]):
            return dict(error_code="MODEL_UNAVAILABLE", error_msg=f"当前账号的 agy models 里没有 {wanted[:80]}")
        return None
    if state.get("health") not in REASONS:
        state = {"health": "auth", "health_reason": REASONS["auth"]}
    report = {**state, "probed_at": probed_at}
    worker.__dict__.setdefault("last_probe", {})["gemini"] = report
    try:
        await worker.send_heartbeat({"usage": {"gemini": report}})
    except (OSError, httpx.HTTPError):
        # A failed heartbeat cannot turn a declined lease into an execution.
        pass
    return failure(state)


def initial_probe(offered):
    """Advertise configured capability with its health in the SAME registration.

    Heartbeats update usage, not the registered adapter list. A transient failure
    must not remove a configured executor for the lifetime of the worker.
    """
    if not gemini_requested():
        return {}
    started = datetime.now(timezone.utc).isoformat()
    state = check() | {"probed_at": started}
    configured = gemini_enabled() and "gemini" in ADAPTERS and GEMINI_MODEL.fullmatch(gemini_model())
    if not configured:
        offered[:] = [name for name in offered if name != "gemini"]
    elif "gemini" not in offered:
        offered.append("gemini")
    return {"gemini": state}


def site_setting(reply):
    """The `gemini` field of a register / heartbeat reply. False: an older station, which says nothing."""
    if not isinstance(reply, dict) or "gemini" not in reply:
        return False
    said = reply["gemini"]
    if not isinstance(said, dict) or type(said.get("enabled")) is not bool:
        return None
    model = said.get("model")
    good = said["enabled"] and isinstance(model, str) and GEMINI_MODEL.fullmatch(model)
    return {"enabled": said["enabled"], "model": model if good else None}


async def apply_site(worker, reply) -> bool:
    """Follow the station at once: no environment file, no restart. True: the offered executors changed, register
    again. Nothing changes under a Gemini task that is running; the next heartbeat tries again."""
    said = site_setting(reply)
    if said is False or said == adapters.gemini_site or getattr(worker, "gemini_switching", False):
        return False
    if any(getattr(a, "name", None) == "gemini" for a in getattr(worker, "live_adapters", {}).values()):
        return False
    worker.gemini_switching = True
    try:
        before = list(worker.adapters)
        adapters.gemini_site = said
        offered = [name for name in before if name != "gemini"]
        state = await asyncio.to_thread(initial_probe, offered)
        worker.adapters[:] = offered
        probes = worker.__dict__.setdefault("last_probe", {})
        probes.pop("gemini", None)
        probes.update(state)
        if not state and getattr(worker, "capabilities", None):     # switched off: its line goes too
            worker.capabilities = worker.capabilities | {"items": {
                k: v for k, v in (worker.capabilities.get("items") or {}).items() if k != "gemini"}}
        # Also without a change of executors: a registration carries the new model and forgets the old report.
        return bool(state) or before != offered
    finally:
        worker.gemini_switching = False


def registration(worker):
    state = getattr(worker, "last_probe", {}).get("gemini")
    return {"usage": {"gemini": state}} if state and gemini_requested() else {}


def diagnose():
    # A person's own check in a terminal. Only exported settings: never load the worker env file or print a report.
    diagnostic = {"adapter_present": "gemini" in ADAPTERS, "owner_declared": gemini_enabled()}
    try:
        state = check(diagnostic)
        diagnostic["health"] = state["health"]
        if "setup_code" in state:
            diagnostic["setup_code"] = state["setup_code"]
        diagnostic["supported"] = state["health"] in ("ok", "quota")
    except Exception:
        return {"health": "error", "supported": False}
    return diagnostic


if __name__ == "__main__":
    result = diagnose()
    print(json.dumps(result))
    raise SystemExit(not result["supported"])
