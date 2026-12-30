"""an earlier change (worker side): a task's own model, from its lease (requested_model / requested_effort).

Each adapter takes it where it already takes the machine's default:
  claude_code  adapter.requested_model -> `--model <model>` (ClaudeCodeAdapter.command)
  codex        adapters.codex.task_selection already reads requested_model / requested_effort ->
               `--model <model> -c model_reasoning_effort="<effort>"` (CodexAdapter.command)
  gemini       `--model <model>`; a lease from before model_policy only knows the model this machine is set up for
               (AGENT_RUNTIME_GEMINI_MODEL, or what the station sent), another is refused here
The task's model is never swapped for a default or a fallback. When the CLI says the model does not exist, is
not allowed or not supported for the account, the task fails with MODEL_UNAVAILABLE (refused()).
Only leases marked requested_model_is_default may go on with the administrator's backup model (cli_policy.backup); an
older server's lease has none and retries Claude without --model.
"""
import re
from typing import Optional

from adapters import cli_policy
from common.executor_limits import REFUSED_RE
from common import content_block

FEATURE = "task_model_v1"
UNAVAILABLE = "MODEL_UNAVAILABLE"
# Claude Code's notice that its built-in table does not know the model. The run goes on with that model.
NOTICE_RE = re.compile(r"^.*\[claude-code:unrecognized_model\].*$", re.M)


def apply(name: str, adapter, task: dict) -> Optional[str]:
    """Set the task's model on the adapter. Returns a refusal text when this machine cannot run it."""
    adapter.model_policy = cli_policy.of(task)
    model = task.get("requested_model")
    if not isinstance(model, str) or not model:
        return None
    if name == "claude_code":
        adapter.requested_model = model
    elif name == "gemini":
        from adapters import gemini_model      # not at the top: adapters imports its members first
        configured = gemini_model().strip()
        if model != configured and not adapter.model_policy:
            return f"本机 Gemini 只配置了 {configured or '（未配置）'}，不能跑 {model}"
        adapter.requested_model = model
    # codex: task_selection (adapters/codex.py) already put requested_model / requested_effort on the adapter
    return None


def refused(res: dict, diagnostic: str = "") -> Optional[str]:
    """The CLI's own words when it refused the model (None: some other failure)."""
    if res.get("selection_error"):
        return str(res["selection_error"])
    if content_block.detect(res, error_msg=diagnostic):
        return None
    final = str(res.get("final_text") or "")
    texts = [str(res.get("error") or ""), diagnostic or "", final if len(final) < 600 else ""]
    for text in texts:
        text = NOTICE_RE.sub("", text)
        m = REFUSED_RE.search(text)
        if m:
            line = next((ln for ln in text.splitlines() if m.group(0) in ln), m.group(0))
            return line.strip()[:300]
    return None


def claude_default_refusal(res: dict, diagnostic: str) -> Optional[str]:
    """Only retry a refused launch. Send a reason code, never CLI output, to the shared machine view."""
    if res.get("ok") or res.get("model_limited") or res.get("num_turns") not in (None, 0, 1):
        return None
    said = refused(res, diagnostic)
    if not said:
        if re.search(r"unrecognized (?:arguments?|option).*--model|unexpected argument .?--model", diagnostic, re.I):
            return "cli"
        if re.search(r"not_found_error[^\n]{0,120}model:", diagnostic + "\n" + str(res.get("final_text") or ""), re.I):
            return "unavailable"
        return None
    if re.search(r"access|permission|forbidden|not allowed|无权", said, re.I):
        return "access"
    if re.search(r"unknown|invalid|--model|not a valid", said, re.I):
        return "cli"
    return "unavailable"
