"""D23.2: normalize a run's reported test evidence into the top-level verification summary.

Input is the run's result JSON (never a separate store):
  result.test_evidence = {version: 1, passed: int, failed: int, blocked: int}   (D23.3 worker)
  legacy result.denied  = list of refused tool names (e.g. ["Bash"])

Rules:
  - failed > 0 wins, even when some tests passed or others were blocked -> state "failed"
  - blocked > 0 without a failure is conservatively incomplete      -> state "not_tested"
  - passed > 0 with no failure and no blocked                       -> state "passed"
  - a valid report with 0/0/0 means nothing ran                     -> state "not_tested"
  - invalid or missing evidence (types checked strictly: bool is not an int, no negatives, version must be
    the integer 1) falls back to the legacy record: denied Bash without a positive record means commands
    were refused and nothing passed -> state "not_tested", reason "denied"
  - no record at all (old tasks, cancelled tasks, inbox tickets)    -> state "unknown", reason "no_evidence"

Output shape (always the same keys, counts non-negative integers):
  {state: "passed"|"failed"|"not_tested"|"unknown",
   reason: "denied"|"no_evidence"|"reported", passed: int, failed: int}
"""
from typing import Any

MAX_COUNT = 2 ** 63 - 1
STATES = ("passed", "failed", "not_tested", "unknown")
REASONS = ("denied", "no_evidence", "reported")


def _count(value: Any):
    """A reported test-call count: a real, non-negative int within signed 64-bit bounds (bool is rejected)."""
    if type(value) is not int or value < 0 or value > MAX_COUNT:
        return None
    return value


def _summary(state: str, reason: str, passed: int = 0, failed: int = 0) -> dict:
    return {"state": state, "reason": reason, "passed": passed, "failed": failed}


def from_result(result: Any) -> dict:
    """Normalize result.test_evidence (or legacy result.denied). Never raises on odd input."""
    if isinstance(result, dict):
        evidence = result.get("test_evidence")
        if isinstance(evidence, dict) and type(evidence.get("version")) is int and evidence["version"] == 1:
            passed = _count(evidence.get("passed"))
            failed = _count(evidence.get("failed"))
            blocked = _count(evidence.get("blocked"))
            if passed is not None and failed is not None and blocked is not None:
                if failed > 0:
                    state = "failed"
                elif blocked > 0:
                    state = "not_tested"     # blocked without a failure: incomplete, never passed
                elif passed > 0:
                    state = "passed"
                else:
                    state = "not_tested"     # reported, but nothing ran
                return _summary(state, "reported", passed, failed)
        denied = result.get("denied")
        if isinstance(denied, list) and any(type(name) is str and name == "Bash" for name in denied):
            return _summary("not_tested", "denied")
    return _summary("unknown", "no_evidence")


def from_parts(test_evidence: Any, denied: Any) -> dict:
    """Same normalization for evidence pieces read directly from storage (e.g. json_extract of result)."""
    result = {}
    if test_evidence is not None:
        result["test_evidence"] = test_evidence
    if denied is not None:
        result["denied"] = denied
    return from_result(result)
