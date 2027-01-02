"""codex adapter: `codex exec --json`, headless.

Sandbox: --sandbox workspace-write with --cd <task dir> (writes only inside the task dir, no
network). a task marked trusted by the worker (common/trust.py)
runs with --sandbox danger-full-access instead; every other task is as before. The sandbox is codex's own (bundled
bwrap + seccomp, nothing to install); where no user namespace can be made the command fails, it never runs outside
(measured, codex-cli 0.174.0). --skip-git-repo-check only lets codex run in a plain
(non-git) task dir. Prompt goes in on stdin. Context continues with
`codex exec ... resume <native session id>`.

Parses both JSONL shapes codex has used:
  new: {"type":"thread.started","thread_id":..} / {"type":"item.completed","item":{"type":"agent_message","text":..}}
       / {"type":"turn.completed"} / {"type":"turn.failed","error":{..}} / {"type":"error","message":..}
  old: {"id":..,"msg":{"type":"session_configured","session_id":..}} / {"msg":{"type":"agent_message","message":..}}
       / {"msg":{"type":"task_complete","last_agent_message":..}} / {"msg":{"type":"error","message":..}}

Stock exec JSONL completes a turn with usage only. A separate response.completed
can only come from an executor that explicitly forwards a structured completion.
"""
import asyncio
import json
import os
import re
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from adapters import codex_stream
from adapters.base import CliAdapter, agent_env
from common import config, codex_reporting, content_block, exec_model_report, executor_limits


SECRET_PATHS = ("~/.ssh", "~/.aws", "~/.gnupg", "~/.netrc", "~/.git-credentials", "~/.config/gh",
                "~/.config/agent-runtime", "~/.codex/auth.json", "~/.claude", "~/.claude.json")


def denied_paths() -> tuple:
    """What no sandboxed task may read. On Linux codex hides a folder behind an empty read-only one and then cannot
    hide a file inside it as well: every start failed. So the worker's own settings file is named only when it lies
    outside those folders. The real path counts: a link that leads out of a hidden folder is still named itself."""
    env = config.ENV_FILE.resolve()
    if any(Path(p).expanduser() in env.parents for p in SECRET_PATHS):
        return SECRET_PATHS
    return (*SECRET_PATHS, str(env))


DEFAULT_MODEL = "gpt-6.3-astra"
DEFAULT_EFFORT = "ultra"
_PROFILES: dict = {}


@contextmanager
def cleanup_rule(workdir):
    """Codex loads project rules at startup, only from a trusted .codex layer.

    Never enable an existing project's config, hooks or symlinks, or use --trust
    (which persists trust in the user's home). Only remove what we created.
    """
    root = Path(workdir).resolve()
    layer = root / ".codex"
    if root == Path.home().resolve() or Path(config.get("AGENT_RUNTIME_WORK_ROOT")).resolve() not in root.parents:
        yield []
        return
    try:
        layer.mkdir(mode=0o700)
    except OSError:  # existing project layer or no writable scratch space
        yield []
        return
    rules = layer / "rules"
    rule = rules / "cleanup.rules"
    try:
        rules.mkdir(mode=0o700)
        with rule.open("x", encoding="utf-8") as f:
            f.write('prefix_rule(pattern = ["rm", "-f"], decision = "allow")\n')
        yield ["-c", 'projects={' + json.dumps(str(root), ensure_ascii=False) + '={trust_level="trusted"}}']
    finally:
        if not layer.is_symlink() and not rules.is_symlink():
            with suppress(OSError):
                rule.unlink(missing_ok=True)
                rules.rmdir()
                layer.rmdir()


def profiles_supported(binary: str) -> bool:
    """Permission profiles need codex >= 0.138; an older codex keeps the plain workspace-write sandbox."""
    if binary not in _PROFILES:
        try:
            import subprocess
            out = subprocess.run([binary, "--version"], stdin=subprocess.DEVNULL, env=agent_env(),
                                 capture_output=True, text=True, timeout=10).stdout
            m = re.search(r"(\d+)\.(\d+)", out)
            _PROFILES[binary] = bool(m) and (int(m.group(1)), int(m.group(2))) >= (0, 138)
        except Exception:
            _PROFILES[binary] = False
    return _PROFILES[binary]


def task_selection(task: dict):
    """Only a task lease can opt in. Probes construct a bare adapter."""
    defaults = task.get("codex_defaults_v1") is True
    model = task.get("requested_model") or task.get("model")
    effort = task.get("requested_effort") or task.get("model_reasoning_effort") or task.get("reasoning_effort")
    return model or (DEFAULT_MODEL if defaults else None), effort or (DEFAULT_EFFORT if defaults else None)


class CodexAdapter(CliAdapter):
    name = "codex"
    bin_env = "AGENT_RUNTIME_CODEX_BIN"

    def __init__(self, emit):
        super().__init__(emit)
        self.last_text: Optional[str] = None
        self.rpc = None
        self.completed = False
        self.error: Optional[str] = None
        self.provider_fault = None
        self.last_file: Optional[Path] = None
        self.requested_model = None
        self.requested_effort = None
        self.completion_diagnostics = None
        self.rollout_dirty = False      # exec_model_v1: a new turn may have written a turn_context
        self.rollout_context = None     # the last turn_context read from this session's rollout
        self.content_block_message: Optional[str] = None
        self.had_activity = False       # a command, patch or tool call ran before the run ended
        self._startup = None

    async def submit(self, prompt, workdir, resume=None):
        # Only a real launch needs the rule. Probes and command previews don't install it.
        self._startup = ExitStack()
        try:
            await super().submit(prompt, workdir, resume)
        except BaseException:
            await self._end_startup()
            raise

    async def _end_startup(self):
        if self._startup is not None:
            stack, self._startup = self._startup, None
            await asyncio.to_thread(stack.close)

    def command(self, workdir: str, resume: Optional[str]) -> list[str]:
        # exec_model_v1: a resumed rollout also holds earlier runs' turn_context records; skip those.
        self.rollout_since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        cmd = self._exec_command(workdir)
        if getattr(self, "gateway_url", None):
            # An isolated CODEX_HOME plus command-line overrides take precedence
            # over both the operator's login and any project provider selection.
            url = json.dumps(self.gateway_url + "/v1")
            cmd += ["-c", 'model_provider="sampleproject_gateway"',
                    "-c", 'model_providers.sampleproject_gateway={name="sampleproject",base_url=' + url +
                    ',env_key="sampleproject_MODEL_TOKEN",wire_api="responses",requires_openai_auth=false,'
                    'supports_websockets=false,stream_max_retries=5,request_max_retries=4}',
                    "-c", 'shell_environment_policy.exclude=["sampleproject_MODEL_TOKEN"]']
        elif not getattr(self, "trial_scope", None) and os.environ.get("AGENT_RUNTIME_CLOUD_ID"):
            cmd += ["-c", 'model_provider="openai"']
        if url := getattr(self, "dispatch_url", None):
            cmd += ["-c", 'mcp_servers={roan={url=' + json.dumps(url)
                    + ',bearer_token_env_var="AR_DISPATCH_TOKEN",default_tools_approval_mode="approve",required=true}}',
                    "-c", 'shell_environment_policy.exclude=["sampleproject_MODEL_TOKEN","AR_DISPATCH_TOKEN"]']
        selection = {}
        if self.requested_model:
            cmd += ["--model", self.requested_model]
            selection["model"] = self.requested_model
        if self.requested_effort:
            cmd += ["-c", "model_reasoning_effort=" + json.dumps(self.requested_effort)]
            selection["reasoning_effort"] = self.requested_effort
        cmd += getattr(self, "policy_args", [])   # cli_policy.prepare: subagents and background calls
        # Only consumed after submit succeeds. Never retain or parse argv.
        self.command_selection = codex_reporting.launch_fields(selection)
        if self.draft and codex_stream.supported(cmd[0]):
            self.rpc = codex_stream.Turn(self, cmd, resume)
            return codex_stream.command(cmd)
        return cmd + (["resume", resume] if resume else [])

    async def _input(self, prompt):
        if self.rpc:
            return await self.rpc.begin(prompt)
        return await super()._input(prompt)

    async def _pump_stdout(self):
        try:
            if self.rpc:
                return await self.rpc.run()
            return await super()._pump_stdout()
        finally:
            await self._end_startup()  # failed before turn.started

    async def _event(self, obj):
        if isinstance(obj, dict) and obj.get("type") == "turn.started":
            await self._end_startup()  # keep the rule out of git status and deliverables
        await super()._event(obj)

    def partial(self, obj):
        msg = obj.get("msg") if isinstance(obj.get("msg"), dict) else obj
        params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
        item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
        if obj.get("method") == "item/agentMessage/delta":
            if self.draft:
                self.draft.append(params.get("itemId"), params.get("delta"))
            return True
        if msg.get("type") in ("agent_message_delta", "agent_message_content_delta", "response.output_text.delta"):
            if self.draft:
                self.draft.append(msg.get("item_id"), msg.get("delta"))
            return True
        if obj.get("type") == "item.delta":
            if self.draft and item.get("type") in ("agent_message", "assistant_message"):
                self.draft.append(item.get("id"), item.get("delta") or obj.get("delta"))
            return True
        if self.draft:
            if obj.get("type") == "item.completed" and item.get("type") in ("agent_message", "assistant_message"):
                self.draft.finish(item.get("id"), obj)
            elif msg.get("type") == "agent_message":
                self.draft.finish(None, obj)
        return False

    def _exec_command(self, workdir: str) -> list[str]:
        # final message file lives next to (not inside) the task dir, still under the work root
        meta = Path(config.get("AGENT_RUNTIME_WORK_ROOT")) / ".ar-meta"
        meta.mkdir(parents=True, exist_ok=True)
        if getattr(self, "trial_scope", None):
            # Capture only JSONL, never follow an executor-written last-message path on the host.
            cmd = [config.get(self.bin_env), "exec", "--json", "--cd", workdir, "--skip-git-repo-check"]
            if getattr(self, "inbox_read_only", False) or getattr(self, "controller_only", False):
                return cmd + ["--sandbox", "read-only", "--ephemeral", "-c", "features.shell_tool=false"]
            return cmd + ["--sandbox", "workspace-write", "-c", "sandbox_workspace_write.network_access=true",
                          "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                          "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true"]
        self.last_file = meta / (Path(workdir).name + ".codex-last.txt")
        self.last_file.unlink(missing_ok=True)
        if getattr(self, "inbox_read_only", False) or getattr(self, "controller_only", False):
            return [config.get(self.bin_env), "exec", "--json", "--sandbox", "read-only", "--cd", workdir,
                    "--ephemeral", "-c", "features.shell_tool=false", "-c", "features.apps=false",
                    "-c", "mcp_servers={}", "-c", 'web_search="disabled"', "--skip-git-repo-check",
                    "--output-last-message", str(self.last_file)]
        if getattr(self, "trusted", False) is True:
            # Full access alone still prompts for rm -f. Noninteractive approvals
            # reject such commands unless an explicit execpolicy rule allows them.
            cmd = [config.get(self.bin_env), "exec", "--json", "--sandbox", "danger-full-access", "--cd", workdir,
                   "--skip-git-repo-check", "--output-last-message", str(self.last_file), "-c", codex_stream.NEVER]
            if self._startup is not None:
                cmd += self._startup.enter_context(cleanup_rule(workdir))
            return cmd
        dev = getattr(self, "dev_domains", None)
        if dev:   # a 开发/测试单: network on, but only through codex's proxy to these hosts; own ports allowed
            domains = "{ " + ", ".join(f'"{d}" = "allow"' for d in dev) + " }"
        if config.get("AGENT_RUNTIME_CODEX_DENY_SECRETS") != "0" and profiles_supported(config.get(self.bin_env)):
            # Profiles and --sandbox do not combine. Deny reads independently of network access:
            # even an offline task can send results and files back through the worker.
            fs = "{ " + ", ".join(f'{json.dumps(p, ensure_ascii=False)} = "deny"' for p in denied_paths()) + " }"
            cmd = [config.get(self.bin_env), "exec", "--json", "--cd", workdir,
                   "-c", 'default_permissions="ar_dev"', "-c", codex_stream.WORKSPACE_PROFILE,
                   "-c", "permissions.ar_dev.filesystem=" + fs]
            if dev:
                cmd += ["-c", "permissions.ar_dev.network.enabled=true",
                        "-c", "permissions.ar_dev.network.domains=" + domains, "-c", "features.network_proxy=true"]
            else:
                cmd += ["-c", codex_stream.OFFLINE_PROFILE]
            return cmd + ["--skip-git-repo-check", "--output-last-message", str(self.last_file)]
        if dev:
            net = ["-c", "sandbox_workspace_write.network_access=true", "-c", "features.network_proxy.enabled=true",
                   "-c", "features.network_proxy.domains=" + domains]
        else:
            net = ["-c", "sandbox_workspace_write.network_access=false"]
        cmd = [config.get(self.bin_env), "exec", "--json", "--sandbox", "workspace-write", "--cd", workdir, *net,
               "--skip-git-repo-check", "--output-last-message", str(self.last_file)]
        return cmd  # no prompt argument: codex reads it from stdin

    def on_json(self, obj: dict) -> None:
        self.evidence.codex(obj, getattr(self, "test_bin", ""))
        # A malformed item must not stop the stdout pump before the completion.
        sid = obj.get("thread_id") or obj.get("session_id")
        if isinstance(sid, str):
            self._set_session(sid)
        clean = codex_reporting.minimize(obj, diagnostics=self.completion_diagnostics)
        if clean is not obj:
            obj.clear()
            obj.update(clean)
        t = obj.get("type")
        if t in ("thread.started", "turn.started", "turn.completed") or isinstance(obj.get("msg"), dict) and \
                obj["msg"].get("type") in ("session_configured", "task_started", "task_complete"):
            self.rollout_dirty = True
        if t in ("turn.failed", "error"):
            self.provider_fault = executor_limits.provider_error(obj)
            self._note_content_block(obj)
        if t == "item.completed":
            item = obj.get("item")
            if isinstance(item, dict) and item.get("type") == "error":
                self.provider_fault = executor_limits.provider_error(item)
                self._note_content_block(item)
            if isinstance(item, dict) and item.get("type") not in (None, "agent_message", "assistant_message",
                                                                  "reasoning", "error"):
                self.note_tool(obj)
            if (isinstance(item, dict) and item.get("type") in ("agent_message", "assistant_message")
                    and isinstance(item.get("text"), str) and item["text"]):
                self.last_text = item["text"]
        elif t == "item.started":
            item = obj.get("item")
            if isinstance(item, dict) and item.get("type") not in (None, "agent_message", "assistant_message",
                                                                  "reasoning", "error"):
                self.note_tool(obj)
        elif t == "turn.completed":
            self.completed = True
        elif t == "turn.failed":
            error = obj.get("error")
            self.error = str((error.get("message") if isinstance(error, dict) else None) or error)
        elif t == "error":
            self.error = str(obj.get("message"))
        msg = obj.get("msg")
        if isinstance(msg, dict):  # older event shape
            mt = msg.get("type")
            if mt and (mt.startswith("exec_command") or mt.startswith("patch_apply")
                       or mt.startswith("mcp_tool_call") or mt in ("tool_call_begin", "tool_call_end")):
                self.note_tool(obj)
            if mt == "session_configured" and isinstance(msg.get("session_id"), str):
                self._set_session(msg.get("session_id"))
            elif mt == "agent_message" and msg.get("message"):
                self.last_text = msg["message"]
            elif mt == "task_complete":
                self.completed = True
                self.last_text = msg.get("last_agent_message") or self.last_text
            elif mt in ("error", "stream_error"):
                self.provider_fault = executor_limits.provider_error(msg)
                self._note_content_block(msg)
                self.error = str(msg.get("message"))

    def _note_content_block(self, obj) -> None:
        message = content_block.blocked_message(obj)
        if message:
            self.content_block_message = message

    def exec_model_report(self) -> dict:
        """exec_model_v1: requested = the options passed (None: config default); actual = the last
        turn_context (model, effort) in this session's own rollout file. Blocking file read: call off-loop."""
        if self.rollout_dirty and self.session_id and not getattr(self, "trial_scope", None):
            self.rollout_dirty = False
            home = exec_model_report.codex_home(getattr(self, "extra_env", None))
            ctx = exec_model_report.rollout_turn_context(exec_model_report.find_rollout(self.session_id, home),
                                                         getattr(self, "rollout_since", None))
            if ctx:
                self.rollout_context = ctx
        return exec_model_report.build(self.name, self.requested_model, self.requested_effort, self.rollout_context)

    def final_result(self) -> dict:
        self.rollout_dirty = True   # the process has exited: the rollout is complete, read it once more
        text = self.last_text
        if self.last_file and self.last_file.exists():
            text = self.last_file.read_text().strip() or text
            self.last_file.unlink(missing_ok=True)
        if catalog := getattr(self, "catalog_file", None):
            catalog.unlink(missing_ok=True)
        # Some CLIs reject configuration on stderr before emitting any JSON. Never copy stderr
        # into the result or retry with a different model.
        failure = {}
        blocked = None if self.completed else (
            content_block.blocked_message(self.error) or self.content_block_message
            or content_block.blocked_message(self.diagnostic))
        if blocked:
            key, name = content_block.service(self.name)
            failure["content_blocked"] = {"service": key, "name": name, "message": blocked}
        elif (self.requested_model or self.requested_effort) and not self.completed:
            detail = (self.error or "") + "\n" + self.diagnostic
            # A model/effort rejection must say so on the same line; a stderr header mentioning
            # the model next to an unrelated "invalid" error (e.g. a content-policy block) is not one.
            lines = [ln for ln in detail.splitlines() if ln.strip()]
            if any(re.search(r"model|reasoning|effort|ultra", ln, re.I)
                   and re.search(r"unsupported|not supported|does not support|invalid|unknown|not found|"
                                 r"does not exist|not available|unexpected argument|unrecognized|not a valid",
                                 ln, re.I) for ln in lines):
                failure["selection_error"] = "Codex 未接受请求的模型或推理强度，请核对 CLI 和提供方支持情况"
        return {
            **failure,
            **({"provider_fault": self.provider_fault} if self.provider_fault and not self.completed else {}),
            **({"activity": True} if self.had_activity else {}),
            "test_evidence": self.evidence.report(),
            "ok": text is not None and not failure and not (self.error and not self.completed),
            "final_text": text,
            "error": self.error or failure.get("selection_error"),
        }
