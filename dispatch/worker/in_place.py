"""Recover a failed main turn without giving up the lease or workspace."""
import asyncio
import re
import time
from datetime import datetime, timezone

from adapters import model_gateway, task_model
from common import claude_reporting, content_block, executor_limits, session_usage
from worker import task_append

DELAYS = (20, 60, 120, 240)
AUTH_DELAY = 30
CONTINUE = "上一步因 API 故障中断，请接着做。先用 git status 和已有文件核对做到哪一步，不要重做已完成的部分。"


async def wait(seconds, interrupted):
    # Worker shutdown is a flag, not an asyncio event.
    end = time.monotonic() + seconds
    while not interrupted():
        left = end - time.monotonic()
        if left <= 0:
            return True
        await asyncio.sleep(min(left, 0.1))
    return False


def has_usage(report):
    return report and any(report["usage"].get(k) for k in ("input_tokens", "output_tokens"))


class Retries:
    def __init__(self, worker, task):
        self.worker, self.task = worker, task
        self.enabled = (task.get("adapter") in ("claude_code", "codex") and not task.get("merge_job")
                        and "session_restore" not in task and not task.get("local_snapshot"))
        self.consecutive = 0
        self.auth_tried = False
        self.history = []
        self.sessions = {}
        self.since = None
        self.original = None
        self.pending = False
        self.expected = None
        self.interrupted = False
        self.claude_report = None
        self.missing_usage = False
        self.totals = {}

    def delay(self, fault, adapter):
        started = getattr(adapter, "started_monotonic", None)
        if getattr(adapter, "new_tool", False) or (started is not None and time.monotonic() - started >= 300):
            self.consecutive = 0
        if fault == "api_auth" and not self.auth_tried and not self.task.get(model_gateway.FEATURE):
            account = getattr(self.worker, "last_probe", {}).get(self.task["adapter"], {})
            if account.get("account_type") == "subscription" and not account.get("base_host"):
                self.auth_tried = True
                return AUTH_DELAY, 1
        if fault == "api_temporary" and self.consecutive < len(DELAYS):
            self.consecutive += 1
            return DELAYS[self.consecutive - 1], self.consecutive

    async def connected(self, emit, session):
        self.pending = False
        await emit("prep", executor_limits.retry_notice(bool(session)))

    async def observe(self, emit, adapter, payload):
        if not isinstance(payload, dict) or payload.get("isReplay") or payload.get("is_replay"):
            return
        item = payload.get("item")
        if ((payload.get("type") == "assistant" and not payload.get("error"))
                or (isinstance(item, dict) and item.get("type") != "error")):
            if not self.expected or adapter.session_id == self.expected:
                await self.connected(emit, self.expected)

    async def next_turn(self, adapter, res, prompt, session, lost, emit, interrupted):
        if not self.enabled or interrupted():
            return
        if res.get("ok"):
            if self.pending:
                await self.connected(emit, session and session == res.get("native_session_id"))
            return
        diagnostic = getattr(adapter, "diagnostic", "")
        code = getattr(getattr(adapter, "proc", None), "returncode", None)
        if (code is None or code in (143, 137, -15, -9) or getattr(adapter, "cancelled", False)
                or content_block.detect(res, self.task["adapter"], error_msg=diagnostic)):
            return
        if lost and self.history:
            self.pending, self.expected = True, None
            return self.original + "\n\n" + CONTINUE, None

        fault = executor_limits.provider_fault(res)
        if not fault or res.get("model_limited") or executor_limits.limit_info(res, diagnostic):
            return
        # The gateway wraps its own channel failures in 503. Its /w/model/
        # URL next to "unavailable" can look like a model refusal.
        text = executor_limits.cli_text(res, diagnostic)
        if self.task.get(model_gateway.FEATURE) and "Upstream unavailable:" in text:
            if any(executor_limits.PROVIDER_FAULTS[k] in text for k in ("api_auth", "api_balance")):
                return
        elif task_model.refused(res, diagnostic):
            return
        if not (self.history or session or res.get("activity") or getattr(adapter, "had_activity", False)):
            return   # nothing done yet, so nothing to lose: another account can start it at once
        plan = self.delay(fault, adapter)
        if not plan:
            return
        seconds, number = plan
        session = res.get("native_session_id") or session
        if not isinstance(session, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,255}", session):
            session = None
        await emit("prep", executor_limits.retry_notice(bool(session), fault, seconds, number))
        if not await wait(seconds, interrupted):
            self.interrupted = True
            return

        self.history.append(dict(at=datetime.now(timezone.utc).isoformat(), fault=fault, wait_s=seconds))
        if session:
            self.sessions[session] = None
        if self.original is None:
            self.original = prompt
            self.since = getattr(adapter, "rollout_since", None)
        if self.task["adapter"] == "claude_code":
            report = claude_reporting.report(getattr(adapter, "final", None))
            if not has_usage(report):
                self.missing_usage = True
            self.claude_report = task_append.add_report(self.claude_report, report)
        task_append.accumulate(self.totals, res)
        if res.get("activity"):
            self.totals["activity"] = True
        self.pending, self.expected = True, session
        return (CONTINUE if session else prompt), session

    async def claude_total(self, final, segment, emit):
        if not self.history:
            return final
        total = task_append.add_report(claude_reporting.report(self.claude_report), final)
        if self.missing_usage or not has_usage(final):
            # The completion backup is ignored if any result reached the server.
            if gap := session_usage.claude_gap(segment, total):
                await emit("stdout", gap)
                total = task_append.add_report(total, gap)
        return total

    def finish(self, res):
        if self.history:
            task_append.accumulate(res, self.totals)
            if self.totals.get("activity"):
                res["activity"] = True
