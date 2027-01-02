"""Single-use subscription checks. No task, lease, prompt or CLI transcript in this protocol."""
import json
import secrets
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, StrictInt

from common import machine
from server import console_batch, entry_usage, usage_costs

FEATURE = "account_test_v1"
CALLER = "@account_test"
Adapter = Literal["gemini", "claude_code", "codex"]
WORDS = {"ok": "可用", "unverified": "未验证", "auth": "登录失效", "quota": "额度已用完",
         "offline": "离线", "disabled": "未启用"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS account_checks(
 id TEXT PRIMARY KEY, worker_id TEXT NOT NULL, adapter TEXT NOT NULL, binding TEXT NOT NULL,
 started TEXT NOT NULL, deadline TEXT NOT NULL, sent TEXT, finished TEXT, result TEXT,
 model TEXT, elapsed_ms INTEGER, current INTEGER NOT NULL DEFAULT 1);
CREATE UNIQUE INDEX IF NOT EXISTS current_check ON account_checks(worker_id,adapter) WHERE current=1;
CREATE INDEX IF NOT EXISTS old_checks ON account_checks(deadline) WHERE current=0;
"""


class Result(BaseModel):
    worker_id: str
    id: str
    code: Literal["ok", "auth", "quota", "network", "old", "timeout", "model", "failed", "disabled"]
    model: str | None = Field(None, max_length=100, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
    elapsed_ms: int = Field(ge=0, le=120000)
    usage: dict[str, StrictInt] = Field(default_factory=dict, max_length=8)
    probe: dict | None = None


def owner(s, w, user):
    if user.get("via") != "session" or user.get("email") != w.get("owner_email") or not s.gemini_owned(w):
        return False
    token = s.gemini_enrollment(w["id"]) or {}
    return token.get("owner_email") == user["email"] and token.get("owner_member_id") == w["owner_member_id"]


def binding(s, w, adapter):
    # A new enrollment, member instance or opt-in must never inherit a result or an outstanding request.
    token = s.gemini_enrollment(w["id"]) or {}
    setting = s.gemini_site.setting(s, w) if adapter == "gemini" else None
    return json.dumps([w["host"], w.get("owner_member_id"), token.get("rowid"), token.get("created_at"),
                       (setting or {}).get("at")])


def current(s, w, adapter):
    batch = console_batch.current()
    if batch:
        row = next((r for r in batch.rows("account_checks", w["id"]) if r["adapter"] == adapter), None)
    else:
        row = s.db.one("SELECT * FROM account_checks WHERE worker_id=? AND adapter=? AND current=1",
                       w["id"], adapter)
    return row if row and row["binding"] == binding(s, w, adapter) else None


def registrant(s, w):
    """Use the display name for this enrollment only. Never fall back to an email or its local part."""
    token = s.gemini_enrollment(w["id"]) or {}
    email = token.get("owner_email")
    if batch := console_batch.current():
        m = next((m for m in batch.rows("members", email) if m["project"] == s.project()), None)
    else:
        m = s.db.one("SELECT name, instance_id FROM members WHERE project=? AND email=?", s.project(), email)
    if m and m["instance_id"] == token.get("owner_member_id"):
        name = (m["name"] or "").strip()
        if name and "@" not in name:
            return name
    return None


def state(u, offline, enabled):
    gem = u["adapter"] == "gemini"
    if gem and (not enabled or u.get("call_status") == "disabled"):
        return "disabled"
    if offline:
        return "offline"
    if u["health"] in ("auth", "quota"):
        return u["health"]
    if u["level"] == "red" and not u["reset_passed"] and u["blocked"]:
        return "quota"
    if u["health"] == "missing":
        return "disabled"
    if u["stale"] or u["blocked"] or u["health"] != "ok" or gem and u.get("call_status") != "verified":
        return "unverified"
    return "ok"


def has_login(u):
    """A CLI, enrollment or manual quota alone says nothing about a subscription login."""
    if not u or u.get("unused") or u.get("account_type") in ("api", "relay", "bedrock"):
        return False
    return bool(u.get("health_at") and u.get("health") in ("ok", "quota", "model"))


def view(s, w, u, mine=False):
    a = u["adapter"]
    row = current(s, w, a)
    gem = a == "gemini"
    setting = s.gemini_site.setting(s, w) if gem else None
    ready = s.gemini_enabled(w) if gem else True
    enabled = bool(setting["enabled"]) if setting else ready
    offline = w["status"] in ("offline", "revoked") or not s.worker_online(w)
    status = state(u, offline, enabled)
    checked = max(filter(None, [u.get("health_at"), u.get("task_ok_at")]), default=None)
    connected = ready and has_login(u)
    reason = None
    if not enabled or u.get("call_status") == "disabled":
        reason = "disabled"
    elif offline:
        reason = "offline"
    elif not s.has_feature(w, FEATURE):
        reason = "upgrade"
    elif not ready:
        reason = "disabled"
    test = None
    if row:
        code, at = row["result"], row["finished"]
        if code == "waiting":
            if not ready and setting and not s.task_models.default_model(s, "gemini"):
                code, at = "model", setting["at"]
        elif not code or at >= row["deadline"]:
            code, at = ("timeout", row["deadline"]) if row["deadline"] <= s.now() else ("pending", None)
        if at and at >= (checked or ""):
            checked = at
            if code in ("ok", "quota", "auth", "disabled"):
                connected = ready and enabled and code in ("ok", "quota")
            if (status != "offline" and reason != "disabled" and at >= s.now(-s.HEALTH_STALE_S)
                    and code in ("ok", "quota", "auth", "network", "failed", "model", "old", "disabled")):
                # A new environment report supersedes a manual test. Gemini also needs the current
                # model's verified call and a valid quota window.
                if code != "ok" or a != "gemini":
                    status = code if code in WORDS else "unverified"
        test = dict(code=code, at=at, started=row["started"], deadline=row["deadline"])
        if code == "ok":
            test.update(model=row["model"], elapsed_ms=row["elapsed_ms"])
    if machine.is_cloud_host(w.get("host")):
        connected = connected and cloud_login(s, w, a, u)
    if not gem and not connected:
        enabled, reason = False, "disabled"
    data = dict(worker_id=w["id"], adapter=a, status=status, checked_at=checked, reason=reason,
                test=test, mine=mine, enabled=enabled, connected=connected)
    if gem and not enabled and not mine:
        data["registrant"] = registrant(s, w)
    if gem and connected and not mine and not u["stale"] and s.primary_site():
        # The admin's account row needs percentages, never the login, raw probe or reset schedule.
        windows = []
        for window in u.get("windows") or [u]:
            pct, reset = window.get("pct"), window.get("reset")
            if (type(pct) not in (int, float) or not 0 <= pct <= 100 or window.get("reset_passed")
                    or (reset and reset <= s.now()) or (pct == 0 and u.get("usable"))):
                continue
            windows.append(dict(pct=pct, label=s.WINDOW_LABELS.get(window.get("window"))))
        if windows:
            data["quota"] = dict(pct=min(item["pct"] for item in windows), windows=windows)
    return data


def cloud_poll(w):
    """A previous generation's open poll cannot inherit a new registration's capability."""
    return "_checkout_poll" not in w or machine.CLOUD_SUBSCRIPTIONS in w["_checkout_poll"]


def cloud_capable(s, w):
    return s.has_feature(w, machine.CLOUD_SUBSCRIPTIONS) and cloud_poll(w)


def cloud_login(s, w, adapter, usage):
    # Neither quota history, manual overrides nor a configured local API prove an official login.
    return (adapter in machine.CLOUD_ADAPTERS and cloud_capable(s, w)
            and usage.get("account_type") == "subscription" and usage.get("account_from") == "worker"
            and not usage.get("base_host") and has_login(usage))


def accounts(s, w, user):
    cloud = machine.is_cloud_host(w.get("host"))
    if cloud and not cloud_capable(s, w):
        return {}
    mine = owner(s, w, user)
    if (not mine and user.get("role") != "admin") or w["status"] == "revoked":
        return {}
    offered = s.adapters_of(w)
    usage = s.host_usage(w["host"], [a for a in offered if a in ("codex", "claude_code")])
    if not cloud and (s.has_feature(w, "gemini_personal_v1") or s.has_feature(w, s.gemini_site.FEATURE)
            or "gemini" in offered or w.get("gemini_probe") or s.gemini_site.setting(s, w)) and s.gemini_owned(w):
        usage.append(s.gemini_usage(w))
    return {u["adapter"]: view(s, w, u, mine) for u in usage
            if not u["unused"] and u["account_type"] not in ("api", "relay", "bedrock")
            and (u["adapter"] == "gemini" or u.get("health_at"))}


def request(s, worker_id, adapter, user, *, start=False):
    with s.db.conn.transaction():
        w = s.require_worker(worker_id)
        if w["host"] in s.member_terminals.hidden(s, user):
            raise HTTPException(404, {"error_code": "UNKNOWN_WORKER"})
        if not s.primary_site() and not s.machine_types.lookup(s.db, w["host"]):
            raise HTTPException(404, {"error_code": "UNKNOWN_ACCOUNT"})
        if user.get("role") != "admin" and not owner(s, w, user):
            raise HTTPException(403, {"error_code": "FORBIDDEN"})
        data = accounts(s, w, user).get(adapter)
        if not data:
            raise HTTPException(404, {"error_code": "UNKNOWN_ACCOUNT"})
        if not start or data["reason"] or (data["test"] or {}).get("code") in ("pending", "waiting"):
            return data
        enqueue(s, w, adapter)
        return accounts(s, w, user)[adapter]


def enqueue(s, w, adapter, *, waiting=False):
    s.db.run("DELETE FROM account_checks WHERE current=0 AND deadline<?", s.now(-86400))
    s.db.run("UPDATE account_checks SET current=0 WHERE worker_id=? AND adapter=? AND current=1",
             w["id"], adapter)
    s.db.run("""INSERT INTO account_checks(id,worker_id,adapter,binding,started,deadline,model,result)
                VALUES(?,?,?,?,?,?,?,?)""", secrets.token_hex(16), w["id"], adapter, binding(s, w, adapter),
             s.now(), s.now(60), s.task_models.default_model(s, adapter) if adapter != "gemini" else None,
             "waiting" if waiting else None)
    s.db.conn.after_commit(s.db.pages.clear)


def offer(s, w, body):
    """Claim once in the heartbeat transaction, including when two heartbeats overlap."""
    cloud = machine.is_cloud_host(w.get("host"))
    if FEATURE not in (body.features or ()) or not s.has_feature(w, FEATURE):
        return {}
    if cloud and (machine.CLOUD_SUBSCRIPTIONS not in body.features or not cloud_capable(s, w)):
        return {}
    jobs = []
    for r in s.db.all("""SELECT * FROM account_checks WHERE worker_id=? AND current=1
                         AND sent IS NULL AND (deadline>? OR result='waiting')""", w["id"], s.now()):
        a = r["adapter"]
        if r["binding"] != binding(s, w, a) or a not in s.adapters_of(w):
            continue
        if cloud and not cloud_login(s, w, a, s.host_usage(w["host"], [a])[0]):
            continue
        if a == "gemini" and (not s.gemini_enabled(w) or s.gemini_usage(w).get("call_status") == "disabled"):
            continue
        if r["result"] == "waiting":
            # Starting the terminal and applying its saved switch can take a minute.
            # The 60 second test begins when the newly enabled worker can take it.
            r["started"] = s.now()
            s.db.run("UPDATE account_checks SET started=?,deadline=?,result=NULL WHERE id=?",
                     r["started"], s.now(60), r["id"])
            s.db.conn.after_commit(s.db.pages.clear)
        if s.db.run("UPDATE account_checks SET sent=? WHERE id=? AND sent IS NULL", s.now(), r["id"]).rowcount:
            jobs.append(dict(id=r["id"], adapter=a, model=r["model"], seconds=max(1, 59 - s.wait_s(r["started"]))))
    return {"account_tests": jobs} if jobs else {}


def meter(s, row, result, model):
    """The same per-request ledger and daily counters as a tool-free answer, with a separate caller."""
    usage = result.usage
    inp, out = usage.get("input"), usage.get("output")
    if (inp is None or out is None or not inp + out or any(not 0 <= v < 2**40 for v in usage.values())
            or usage.get("cache_read", 0) + usage.get("cache_write", 0) > inp):
        return
    a, at, rid = row["adapter"], row["sent"], "check_" + row["id"]
    s.db.run("""INSERT INTO openai_requests(id,at,key_id,model,adapter,worker_id,total_ms,
                input_tokens,output_tokens,estimated,status) VALUES(?,?,?,?,?,?,?,?,?,0,200)""",
             rid, at, CALLER, model, a, row["worker_id"], result.elapsed_ms, inp, out)
    prepared = None
    if a == "gemini":
        _, entry, amount = usage_costs.gateway_charge(s.db.conn, at[:10], a, model, dict(
            input_tokens=inp, output_tokens=out, prompt_tokens_details={"cached_tokens": usage.get("cache_read", 0)}))
        prepared = (entry, amount)
    channel = entry_usage.channel(a, "subscription")
    entry_usage.record(s.db, rid, at[:10], CALLER, a, model, channel,
                       inp, out, False, cache=usage, prepared=prepared, factor=entry_usage.site_factor(channel))


def finish(s, result):
    with s.db.conn.transaction():
        row = s.db.one("SELECT * FROM account_checks WHERE id=? AND worker_id=? AND sent IS NOT NULL",
                       result.id, result.worker_id)
        if not row or row["finished"]:
            return
        at, a = s.now(), row["adapter"]
        model = result.model or row["model"]
        code = result.code
        if code == "ok" and (not model or a == "gemini" and not s.run_models.GEMINI_MODEL.fullmatch(model)):
            code = "model"
        s.db.run("UPDATE account_checks SET finished=?,result=?,model=?,elapsed_ms=? WHERE id=?",
                 at, code, model, result.elapsed_ms, result.id)
        meter(s, row, result, model or "unknown")
        s.db.conn.after_commit(s.db.pages.clear)
        if a != "gemini" or not row["current"] or at >= row["deadline"]:
            return
        w = s.require_worker(result.worker_id)
        if (binding(s, w, a) != row["binding"] or not s.gemini_enabled(w)
                or s.gemini_usage(w).get("call_status") == "disabled"):
            return
        if result.probe and code in ("ok", "auth", "quota"):
            report = s.gemini_report(result.probe)
            if report["health"] == code and report["active_model"] == model:
                s.save_gemini_probe(w, report)
        if code in ("ok", "auth", "quota", "disabled", "model"):
            call = dict(at=at, status="verified", model=model) if code == "ok" else None
            if code == "disabled":
                call = dict(at=at, status="disabled")
            s.db.run("UPDATE workers SET gemini_call=? WHERE id=?", json.dumps(call) if call else None, w["id"])
