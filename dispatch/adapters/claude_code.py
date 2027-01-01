"""claude_code adapter: `claude -p --output-format stream-json`, headless.

Permissions: nobody is there to approve anything, so what the agent may do is written down before
it starts, in a settings file made for this one task (--settings), and everything else is refused:
  - read and write files inside the task directory only;
  - in repo/: git status / diff / add / commit / log / show (as `git -C repo ...`), and the repository's own
    test commands;
  - no web tools, no push, no credential files; shell commands run in Claude Code's sandbox (no network,
    no writes outside the task directory) where the machine has one: see the note at task_settings' `sandbox`.
--permission-mode acceptEdits. a task marked trusted by the worker (common/trust.py) runs with
--dangerously-skip-permissions and no task settings instead (only the allowed models, cli_policy); every other task is as before.
A merge order (merge_order) follows the same switch as an ordinary coding order. Under per-task rules it also gets
adapters/merge_guard.py, which answers for git and the repository's scripts in repo/ and main-baseline/. In both modes
git push is denied: only the worker publishes. The prompt goes in on stdin. Context continues with
--resume <native session id> (claude keys sessions by working directory, so session tasks reuse one
per-session dir).
"""
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Optional

from adapters import cli_policy
from adapters.base import CliAdapter
from common import config, content_block, exec_model_report, executor_limits

GIT_VERBS = ("status", "diff", "add", "commit", "log", "show", "restore", "rm", "mv", "branch --show-current")
TEST_COMMANDS = ("pytest", "python -m pytest", "python3 -m pytest", "python -m unittest", "python3 -m unittest",
                 "npm test", "npm run test", "pnpm test", "yarn test", "make test", "make -C repo test",
                 "go test", "cargo test")
NO_PUSH = ["Bash(git push:*)", "Bash(git -C repo push:*)"]
MERGE_GUARD = Path(__file__).with_name("merge_guard.py")
SECRET_PATHS = ("~/.ssh/**", "~/.aws/**", "~/.gnupg/**", "~/.netrc", "~/.git-credentials", "~/.config/gh/**",
                "~/.config/agent-runtime/**", "~/.codex/**", "~/.claude/**", "~/.claude.json")


def merge_hook(workdir: str, tests: list) -> dict:
    """The allow rules cannot cover `cd <dir> && git ...`: Claude Code asks about the directory first."""
    command = shlex.join([sys.executable, "-I", str(MERGE_GUARD), str(Path(workdir).resolve()), *tests])
    return {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": command, "timeout": 20}]}]}


def task_settings(workdir: str, test_bin: str = "", dev_domains: Optional[list] = None, merge: bool = False) -> dict:
    """The settings for one task: allow rules that name its directory, and nothing wider."""
    root = "/" + str(Path(workdir).resolve())          # "//abs/path": an absolute path in a permission rule
    tests = [t.strip() for t in (config.get("AGENT_RUNTIME_TEST_COMMANDS") or "").split(",") if t.strip()] \
        or list(TEST_COMMANDS)
    allow = [f"Read({root}/**)", f"Edit({root}/**)", "Glob", "Grep"]
    for verb in GIT_VERBS:
        allow += [f"Bash(git -C repo {verb}:*)", f"Bash(git {verb}:*)"]
    allow += [f"Bash({t}:*)" for t in tests]
    if test_bin:   # the environment the worker built for this repository's tests, by its full path too
        full = [f"{test_bin}/{exe} -m pytest" for exe in ("python", "python3")] + [f"{test_bin}/pytest"]
        allow += [f"Bash({t}:*)" for t in full]
        tests = tests + full
    deny = ["WebFetch", "WebSearch", *NO_PUSH, "Bash(curl:*)", "Bash(wget:*)",
            "Bash(ssh:*)", "Bash(scp:*)"] + [f"Read({p})" for p in SECRET_PATHS]
    sandbox = {"enabled": True, "autoAllowBashIfSandboxed": False, "allowUnsandboxedCommands": False}
    if dev_domains:   # a 开发/测试单: its own ports, and only these hosts (still no web tools, push or credentials)
        sandbox["network"] = {"allowedDomains": list(dev_domains), "allowLocalBinding": True}
    return {"permissions": {"allow": allow, "deny": deny},
            # shell commands (git, the tests) run sandboxed: no network (a 开发/测试单: the hosts above only),
            # writes only inside the task directory. Not on every machine (measured, Claude Code 2.1.341): with bwrap
            # or socat missing it prints one warning and runs them unsandboxed, allowUnsandboxedCommands or not; only
            # failIfUnavailable would stop it, and that fails the whole order, so it stays off. With both there and
            # bwrap unable to start, each command is refused. worker/isolation.py checks the machine and the order
            # records the result.
            "sandbox": sandbox} | ({"hooks": merge_hook(workdir, tests)} if merge else {})


class ClaudeCodeAdapter(CliAdapter):
    name = "claude_code"
    bin_env = "AGENT_RUNTIME_CLAUDE_BIN"
    # Every call reads the whole conversation again. Left to its 1M window an order went on at 460k tokens a call on
    # average, and calls above 400k were 69% of what Claude cost (2026-12-25). It is summed up at 200k instead.
    env_defaults = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000"}

    def __init__(self, emit):
        super().__init__(self._stream)
        self.forward = emit
        self.requested_model = None
        self.actual_model = None
        self.init_model = None   # exec_model_v1: the model of this run's system/init event only
        self.rate_events = []
        self.provider_fault = None
        self.content_block_message: Optional[str] = None
        self.had_activity = False       # a tool call ran before the run ended
        self.final: Optional[dict] = None  # the stream-json "result" line
        self.settings_file: Optional[Path] = None

    def command(self, workdir: str, resume: Optional[str]) -> list[str]:
        # beside (not inside) the task dir, still under the work root: the agent cannot rewrite its own rules
        meta = Path(config.get("AGENT_RUNTIME_WORK_ROOT")) / ".ar-meta"
        meta.mkdir(parents=True, exist_ok=True)
        self.settings_file = meta / (Path(workdir).name + ".claude-settings.json")
        policy = getattr(self, "model_policy", None)
        limits = cli_policy.claude_settings(policy, self.requested_model) if policy else {}
        trusted = getattr(self, "trusted", False)
        merge = getattr(self, "merge_order", False)
        trial = bool(getattr(self, "trial_scope", None))
        if trial:
            # All tools including Read are already inside the outer sandbox.
            trusted = False
            rules = {"permissions": {"allow": ["Bash", "Read", "Write", "Edit", "Glob", "Grep"],
                                      "deny": NO_PUSH if merge else []}}
        elif trusted and (limits or merge):
            rules = {"permissions": {"deny": NO_PUSH}} if merge else {}
        else:
            rules = task_settings(workdir, getattr(self, "test_bin", "") or "", getattr(self, "dev_domains", None), merge)
        self.settings_file.write_text(json.dumps(rules | limits, ensure_ascii=False, indent=1))
        cmd = [config.get(self.bin_env), "-p", "--output-format", "stream-json", "--verbose",
               "--permission-mode", "acceptEdits", "--settings", str(self.settings_file)]
        if trusted:
            # an earlier change 放权 (the machine is internal and an admin marked the task's project): no per-task rules,
            # no sandbox; the settings file above is passed only for the models it allows (a merge order: and for no push)
            cmd = [config.get(self.bin_env), "-p", "--output-format", "stream-json", "--verbose",
                   "--dangerously-skip-permissions"] + (["--settings", str(self.settings_file)] if limits or merge else [])
        if url := getattr(self, "dispatch_url", None):
            server = {"type": "http", "url": url, "headers": {"Authorization": "Bearer ${AR_DISPATCH_TOKEN}"}}
            cmd += ["--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {"roan": server}}),
                    "--allowedTools=mcp__roan__*"]
        if getattr(self, "controller_only", False):
            cmd += ["--tools", ""]  # No built-in tools, only the lease-bound MCP server.
        if self.draft:
            cmd.append("--include-partial-messages")
        # an operator's own list (AGENT_RUNTIME_CLAUDE_ALLOWED_TOOLS changed from its default) is still passed on,
        # on top of the task's rules; the default list is what the rules above already give, scoped to the task dir
        extra = (config.get("AGENT_RUNTIME_CLAUDE_ALLOWED_TOOLS") or "").strip()
        if not getattr(self, "controller_only", False) and extra and extra != config.DEFAULTS["AGENT_RUNTIME_CLAUDE_ALLOWED_TOOLS"]:
            cmd.append("--allowedTools=" + extra)
        if trial or os.environ.get("AGENT_RUNTIME_CLOUD_ID") or getattr(self, "gateway_url", None) or getattr(self, "dispatch_url", None):
            # Keep repository hooks and environment overrides out of the credential-bearing CLI.
            cmd += ["--setting-sources", ""]
        if self.requested_model:
            cmd += ["--model", self.requested_model]
        if resume:
            cmd += ["--resume", resume]
        return cmd

    def partial(self, obj):
        wire = obj.get("type") == "stream_event"
        if not self.draft or obj.get("parent_tool_use_id") or obj.get("isReplay"):
            return wire
        if wire:
            event = obj.get("event")
            if isinstance(event, dict):
                delta = event.get("delta")
                if event.get("type") == "message_start":
                    self.draft.reset()
                elif (event.get("type") == "content_block_delta" and isinstance(delta, dict)
                      and delta.get("type") == "text_delta"):
                    self.draft.append("assistant", delta.get("text"))
        elif obj.get("type") == "assistant" and isinstance(obj.get("message"), dict):
            blocks = obj["message"].get("content")
            if isinstance(blocks, list) and any(isinstance(b, dict) and b.get("type") == "text" for b in blocks):
                self.draft.finish("assistant", obj)
        elif obj.get("type") == "result":
            self.draft.finish("assistant", obj)
        return wire

    async def _stream(self, kind, payload):
        # A rejection can precede the result that identifies its scope.
        if isinstance(payload, dict):
            if payload.get("type") == "rate_limit_event":
                self.rate_events.append(payload)
                return
            if payload.get("type") == "error":
                self.diagnostic = (self.diagnostic + "\n" + str(payload.get("text", payload)))[-4000:]
        await self.forward(kind, payload)

    async def result(self) -> dict:
        from worker.probe import model_limit
        res = await super().result()
        model = self.actual_model or self.requested_model
        if model:
            res["model"] = model
        if not res["ok"] and not self.cancelled:
            limit = model_limit(str(res.get("final_text") or "") + "\n" + self.diagnostic, model)
            if limit:
                res["model_limited"] = limit
        for event in self.rate_events:
            if res.get("model_limited"):
                event["model_limited"] = res["model_limited"]
            await self.forward("stdout", event)
        return res

    def on_json(self, obj: dict) -> None:
        self.evidence.claude(obj, getattr(self, "test_bin", ""))
        self._set_session(obj.get("session_id"))
        if obj.get("type") == "system" and isinstance(obj.get("model"), str):
            self.actual_model = obj["model"]
        if init := exec_model_report.claude_init_model(obj):
            self.init_model = init
        if obj.get("type") == "assistant" and isinstance(obj.get("message"), dict):
            model = obj["message"].get("model")
            if isinstance(model, str) and model and model != "<synthetic>":
                self.actual_model = model
        if obj.get("type") == "error":
            self.provider_fault = executor_limits.provider_error(obj)
            self._note_content_block(obj)
        elif obj.get("type") == "assistant":
            self.provider_fault = executor_limits.provider_error(obj.get("error"))
            self._note_content_block(obj.get("error"))
            blocks = (obj.get("message") or {}).get("content") if isinstance(obj.get("message"), dict) else None
            if isinstance(blocks, list) and any(
                    isinstance(b, dict) and b.get("type") in ("tool_use", "server_tool_use") for b in blocks):
                self.note_tool(obj)
        elif obj.get("type") == "user":
            blocks = (obj.get("message") or {}).get("content") if isinstance(obj.get("message"), dict) else None
            if isinstance(blocks, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
                self.note_tool(obj)
        if obj.get("type") == "result":
            self.final = obj
            if obj.get("is_error"):
                errors = obj.get("errors")
                last = errors[-1] if isinstance(errors, list) and errors else None
                self.provider_fault = (executor_limits.provider_error(obj)
                                       or executor_limits.provider_error(last) or self.provider_fault)
                self._note_content_block(obj.get("errors"))
                self._note_content_block(last)
                self._note_content_block(obj.get("result"))

    def _note_content_block(self, value) -> None:
        message = content_block.blocked_message(value)
        if message:
            self.content_block_message = message

    def exec_model_report(self) -> dict:
        """exec_model_v1: requested = the --model passed (None: CLI config default); actual = system/init model."""
        actual = {"model": self.init_model} if self.init_model else None
        return exec_model_report.build(self.name, self.requested_model, None, actual)

    def final_result(self) -> dict:
        final = self.final or {}
        if self.settings_file:
            self.settings_file.unlink(missing_ok=True)
        denied = [d.get("tool_name") for d in (final.get("permission_denials") or []) if isinstance(d, dict)]
        blocked = None if (final and not final.get("is_error")) else (
            self.content_block_message
            or (content_block.blocked_message(final.get("errors")) if final else None)
            or (content_block.blocked_message(final.get("result")) if final else None)
            or content_block.blocked_message(self.diagnostic))
        failure = {}
        if blocked:
            key, name = content_block.service(self.name)
            failure["content_blocked"] = {"service": key, "name": name, "message": blocked}
        return {
            **failure,
            **({"provider_fault": self.provider_fault} if self.provider_fault and final.get("is_error", True) else {}),
            **({"activity": True} if self.had_activity else {}),
            "test_evidence": self.evidence.report(),
            "ok": bool(final) and not final.get("is_error"),
            "final_text": final.get("result"),
            "num_turns": final.get("num_turns"),
            "duration_ms": final.get("duration_ms"),
            "subtype": final.get("subtype"),
            "denied": denied or None,          # tools the rules refused (names only), e.g. ["Bash"]
        }
