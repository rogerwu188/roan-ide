"""Before a release that changes how executors start: run this machine's own CLIs with this version's arguments.

usage: python deploy/cli_policy_check.py [claude_code] [codex]     (on a worker machine, in the worker's account)

Each case is one or two very short turns. Prints one line per case: passed or not, seconds, the CLI version and every
model the CLI itself reported. No prompt, path, account or token is printed. Exit code 1 when a case failed."""
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for name in [k for k in os.environ if k == "CLAUDECODE" or k.startswith(("CLAUDE_CODE_", "CODEX_SANDBOX", "CODEX_THREAD"))]:
    os.environ.pop(name)       # this script may itself run inside an agent
os.environ["AGENT_RUNTIME_WORK_ROOT"] = tempfile.mkdtemp(prefix="cli-policy-check-")

from adapters import ADAPTERS, cli_policy, resolve_programs, task_model  # noqa: E402
from common import config, exec_model_report  # noqa: E402

CLAUDE = dict(allowed_models=["claude-opus-5-6", "claude-haiku-5-5"], default_model="claude-opus-5-6", backup_model=None,
              small_model="claude-haiku-5-5")
NO_SMALL = CLAUDE | dict(allowed_models=["claude-opus-5-6"], small_model=None)
CODEX = dict(allowed_models=["gpt-6.3-astra"], default_model="gpt-6.3-astra", backup_model=None,
             allowed_efforts=["low", "medium", "high", "xhigh", "ultra"])
OK = "Reply with exactly: OK"
CASES = [
    ("claude_code", "default", CLAUDE, {}, OK),
    ("claude_code", "subagent asks for sonnet", CLAUDE, {},
     'Use the Agent tool exactly once with subagent_type "general-purpose", model "sonnet" and the prompt "Reply with '
     'exactly: OK". When it returns, reply with exactly: OK'),
    ("claude_code", "background model closed", NO_SMALL, {}, OK),
    ("codex", "default ultra", CODEX, dict(requested_effort="ultra"), OK),
    ("codex", "low effort", CODEX | dict(allowed_efforts=["low", "medium"]), dict(requested_effort="low"), OK),
    ("codex", "subagent", CODEX, dict(requested_effort="low"),
     'Spawn exactly one sub-agent with the task "Reply with exactly: OK", wait for it, then reply with exactly: OK'),
]


def rollouts(session, since):
    """(model, effort) of every turn this run started, its subagents included."""
    found = set()
    for path in (exec_model_report.codex_home() / "sessions").rglob("rollout-*.jsonl"):
        if path.stat().st_mtime < since:
            continue
        text = path.read_text(errors="replace")
        if session and session not in text:
            continue
        for line in text.splitlines():
            try:
                context = exec_model_report.turn_context(json.loads(line))
            except ValueError:
                continue
            if context:
                found.add(f"{context.get('model')}/{context.get('reasoning_effort')}")
    return found


async def run(adapter_name, title, policy, extra, prompt):
    seen, since = set(), time.time() - 1

    async def emit(kind, payload):
        pass

    adapter = ADAPTERS[adapter_name](emit)
    adapter.trusted = True
    task = dict(requested_model=policy["default_model"], requested_model_is_default=True, model_policy=policy) | extra
    adapter.requested_model, adapter.requested_effort = task["requested_model"], task.get("requested_effort")
    if refused := task_model.apply(adapter_name, adapter, task):
        return print(f"FAIL {adapter_name} · {title}: {refused}") or False
    base = adapter.on_json

    def on_json(obj):
        if obj.get("type") == "system" and obj.get("subtype") == "init":
            seen.add("start " + str(obj.get("model")))
        if obj.get("type") == "result":
            seen.update("used " + m for m in obj.get("modelUsage") or {})
        base(obj)

    adapter.on_json = on_json
    workdir = tempfile.mkdtemp(dir=os.environ["AGENT_RUNTIME_WORK_ROOT"])
    started = time.monotonic()
    await asyncio.to_thread(cli_policy.prepare, adapter, workdir)
    await adapter.submit(prompt, workdir)
    try:
        res = await asyncio.wait_for(adapter.result(), 420)
    except asyncio.TimeoutError:
        await adapter.cancel()
        return print(f"FAIL {adapter_name} · {title}: no answer in 7 minutes") or False
    if adapter_name == "codex":
        seen |= {"turn " + x for x in rollouts(adapter.session_id, since)}
    outside = [x for x in seen if not any(m in x for m in policy["allowed_models"])]
    good = bool(res["ok"]) and "OK" in (res.get("final_text") or "") and not outside
    why = "" if good else " · " + re.sub(r"(/[\w.@-]+){2,}|\S+@\S+", "…", (str(res.get("error") or "") + " " + adapter.diagnostic)[-400:])
    print(f"{'ok  ' if good else 'FAIL'} {adapter_name} · {title} · {time.monotonic() - started:.0f} s · exit {res['exit_code']} · "
          + ", ".join(sorted(seen)) + (f" · OUTSIDE {outside}" if outside else "") + why, flush=True)
    return good


async def main():
    resolve_programs()
    wanted = set(sys.argv[1:]) or {"claude_code", "codex"}
    results = []
    for name, env in (("claude_code", "AGENT_RUNTIME_CLAUDE_BIN"), ("codex", "AGENT_RUNTIME_CODEX_BIN")):
        if name in wanted:
            said = subprocess.run([config.get(env), "--version"], capture_output=True, text=True).stdout.strip()
            print(name, said, "· model list limited:", bool(cli_policy.codex_catalog(config.get(env))) if name == "codex" else "by settings")
    for name, *case in CASES:
        if name in wanted:
            results.append(await run(name, *case))
    print(f"{sum(results)}/{len(results)} passed")
    return all(results)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
