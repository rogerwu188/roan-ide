"""Worker-local constraints shared by leases, machine selection and capacity views."""
import json
import re
from dataclasses import dataclass
from typing import Optional, Union

from server import lease_diag


SLOW_REASON = "机器响应缓慢，暂停接收任务，恢复后自动继续"
RECOVERED_CODES = ("heartbeat_silent", "loop_stuck")
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", re.ASCII)


def clean_recovered(value):
    """{count, last_at, code}: how often the worker program replaced itself after losing the server
    (worker/supervisor.py). Fixed codes only; anything else is dropped."""
    if (not isinstance(value, dict) or type(value.get("count")) is not int or not 0 < value["count"] < 2**31
            or value.get("code") not in RECOVERED_CODES
            or not isinstance(value.get("last_at"), str) or not STAMP.fullmatch(value["last_at"])):
        return None
    return {k: value[k] for k in ("count", "last_at", "code")}


def recovered(worker):
    return clean_recovered(json.loads((worker or {}).get("admission") or "{}").get("self_recovered"))


def report(body, now, load, previous=None):
    """Keep only admission facts. Omitted fields (e.g. a draining peer renewing)
    leave the leader's report alone. A fresh registration starts a new generation.
    """
    data = json.loads(previous or "{}")
    if "slot_cap" in body.model_fields_set:
        cap = body.slot_cap
        if cap is None or (type(cap) is int and 1 <= cap <= lease_diag.MAX_LIMIT):
            # Explicit null = follows server slots. A startup max_concurrency or
            # yesterday's smaller server slot count is not a permanent local cap.
            data["slot_cap"] = cap
            data.pop("limit", None)
            data.pop("slot_cap_hint", None)
            hint = getattr(body, "slot_cap_hint", None)
            if cap is None and (hint == "invalid" or type(hint) is int and 1 <= hint < 2**31):
                data["slot_cap_hint"] = hint
    if seen := clean_recovered(getattr(body, "self_recovered", None)):
        data["self_recovered"] = seen
    if type(body.admission_paused) is bool:
        data["paused"] = body.admission_paused
        if body.admission_paused and getattr(body, "admission_reason", None) == SLOW_REASON:
            data["reason"] = SLOW_REASON
        else:
            data.pop("reason", None)
    runtime = lease_diag.clean_runtime(getattr(body, "lease_state", None))
    if runtime:
        if "slot_cap" not in data:
            # Older workers (including service wrappers) only report the effective limit.
            data["limit"] = runtime["limit"]
        # The server counts running + preparing leases live. Count only the
        # difference, so completion of a known task immediately releases its slot.
        extra = max(0, runtime["running"] - load()) if runtime["running"] else 0
        if extra:
            data["extra"] = extra
        else:
            data.pop("extra", None)
        if extra or "limit" in data:
            data["at"] = now()
        else:
            data.pop("at", None)
    return json.dumps(data) if data else None


@dataclass(frozen=True)
class Budget:
    configured: int
    local: Optional[int]
    paused: bool
    load: int
    hint: Optional[Union[int, str]] = None
    slow: bool = False

    @property
    def limit(self):
        return self.configured if self.local is None else min(self.configured, self.local)

    @property
    def room(self):
        return 0 if self.paused else max(0, self.limit - self.load)

    @property
    def reason(self):
        if self.paused:
            return "local_slow" if self.slow else "local_memory"
        if self.local is not None and self.local < self.configured and self.load >= self.local:
            return "local_limit"
        return None

    @property
    def label(self):
        if self.paused:
            return SLOW_REASON if self.slow else "本机已启用内存保护，暂停接收任务"
        if self.local is not None and self.local < self.configured:
            return f"本机上限 {self.local} 个任务" + ("，已满" if self.reason else "")
        return None


def budget(worker, configured, load, now):
    data = json.loads(worker.get("admission") or "{}")
    fresh = "at" in data and data["at"] >= now(-lease_diag.REPORT_STALE_SECONDS)
    cap = data.get("slot_cap", data.get("limit") if fresh else None)
    slow = bool(worker.get("slow")) or data.get("reason") == SLOW_REASON
    return Budget(configured, cap, slow or data.get("paused", False), load + (data.get("extra", 0) if fresh else 0),
                  data.get("slot_cap_hint"), slow)
