"""an earlier change 执行器放权: which mode one task runs in on this machine.

Two switches, both must say yes: the machine (AGENT_RUNTIME_TRUST_MODE=internal in its worker.env) and the
task's project (an admin marked it 可放权; the server sends that as task["trusted"]). Anything else, a value
this code does not know, or a server too old to send the field: sandbox. Unknown is treated as no.
"""
from common import config

INTERNAL, SANDBOX = "internal", "sandbox"


def machine_mode() -> str:
    return INTERNAL if (config.get("AGENT_RUNTIME_TRUST_MODE") or "").strip().lower() == INTERNAL else SANDBOX


def task_mode(task: dict) -> tuple[str, str]:
    """(mode, why): why is "" for internal, else "machine" or "project": which switch kept it in the sandbox."""
    if machine_mode() != INTERNAL:
        return SANDBOX, "machine"
    if task.get("trusted") is not True:
        return SANDBOX, "project"
    return INTERNAL, ""
