"""gemini adapter: Antigravity CLI (`agy` >= 1.5.22), personal subscription only.

The adapter itself only; registration/configuration are an earlier change's.  Official CLI shape
(https://antigravity.google/docs/cli/headless/ and /reference/):

  agy --input-format stream-json --output-format stream-json
      --disable-slash-commands --sandbox --settings '<inline JSON>'
      --model <explicit gemini-*> [--conversation <native id>]

  stdin : one JSON line {"event":"user","message":{"content":prompt}}, then closed.
  stdout: NDJSON  {"event":"init",...} / {"event":"step_update",...} / {"event":"result",...}
  stderr: diagnostics and permission notices (never forwarded verbatim).

Safety (first version):
  - Never `--dangerously-skip-permissions`, never `always-proceed`/`auto` mode, even when the worker
    marks the task trusted: Gemini v1 does not auto-approve every tool.
  - Per-task inline settings (never saved to disk): useG1Credits=false, modelProvider="" (no Gemini
    API key routing), agentMode="accept-edits", toolPermission="request-review",
    enableTerminalSandbox=true, allowNonWorkspaceAccess=false, disableSlashCommands=true and
    workspace-scoped permissions.allow plus explicit deny rules (web, push, shells to the outside,
    credential paths).  API-key / relay / paid-credit environment variables are blanked for the child.
  - If the project's permissions cannot be expressed (an invalid dev domain, a workdir that would
    break a rule), the task fails closed instead of dropping them; when dev domains are given, only
    those hosts get `read_url(...)` allow rules (everything else still needs approval and is
    soft-denied in headless mode).
  - A tool the CLI soft-denied (stderr notice or tool_info.error) fails the task even when the CLI
    exits 0 with status SUCCESS.  init.permission_mode and init.cwd are verified; a downgraded mode
    or a different directory fails closed.
  - `--model` is passed only for an explicit valid `gemini-*` slug and never falls back to another
    model/provider.  init.model is verified; a mismatch is a model failure and is not emitted as
    gemini.init.  Continuation uses only `--conversation <id>` (never `--continue` / `-c`).
  - Raw stdout/stderr is never forwarded.  Only these safe stdout events leave the adapter:
      {"type":"gemini.init","model":...}                     verified init.model (once)
      {"type":"gemini.step",...}                             sanitized progress (no tool args/output)
      {"type":"gemini.notice","code":...}                    classification only, no raw text
      {"type":"gemini.result",...}                           sanitized final answer/status
      {"type":"turn.completed","usage":{...}}                exactly once, from the final result
  - Usage: agy reports input_tokens and cache_read_tokens separately and thinking_tokens beside
    output_tokens (total = input + output; thinking is not inside output).  The emitted
    turn.completed uses the codex-style inclusive shape:
      input_tokens = agy.input_tokens + agy.cache_read_tokens   (already includes the cached part)
      output_tokens = agy.output_tokens                         (thinking stays separate)
      cached_input_tokens = agy.cache_read_tokens               (subset of input_tokens)
      thinking_tokens = agy.thinking_tokens                     (when reported)
    Missing/invalid counters are omitted, never filled with a fake 0.
"""
import asyncio
import json
import math
import os
import re
import signal
import sys
from pathlib import Path
from typing import Optional

from adapters.evidence import Evidence, public_event
from adapters.base import CREDENTIAL, REDACTED, CliAdapter, agent_env, own_secrets
from common import config, shield

MODEL_ENV = "AGENT_RUNTIME_GEMINI_MODEL"
GEMINI_MODEL_RE = re.compile(r"gemini-[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?")
CONVERSATION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
TOOL_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,63}")
HOST_RE = re.compile(r"(?:\*\.)?[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")

ALLOWED_PERMISSION_MODES = ("request-review", "strict")
# The CLI must confirm its mode/directory/model (the documented init event at stream start)
# before the prompt is written.  If it cannot confirm that, or the protocol turns out to read
# stdin before init, the run stays disabled and nothing is sent to the agent.
INIT_TIMEOUT_S = 10.0
READ_CHUNK_BYTES = 65536
MAX_LINE_BYTES = 4 * 1024 * 1024
MAIN_EVENTS = ("init", "step_update", "result")
SAFE_STEP_TYPES = ("user_input", "agent_response", "tool", "checkpoint")
SAFE_STATUSES = ("SUCCESS", "ERROR", "CANCELED", "INTERRUPTED", "INVALID", "WAITING", "RUNNING")
MAX_COUNT = 2 ** 60

GIT_VERBS = ("status", "diff", "add", "commit", "log", "show", "restore", "rm", "mv", "branch --show-current")
TEST_COMMANDS = ("pytest", "python -m pytest", "python3 -m pytest", "python -m unittest", "python3 -m unittest",
                 "npm test", "npm run test", "pnpm test", "yarn test", "make test", "make -C repo test",
                 "go test", "cargo test")
SECRET_PATHS = ("~/.ssh", "~/.aws", "~/.gnupg", "~/.netrc", "~/.git-credentials", "~/.config/gh",
                "~/.config/agent-runtime", "~/.config/gcloud", "~/.gemini", "~/.codex", "~/.claude",
                "~/.claude.json")
DENIED_COMMANDS = ("git push", "git -C repo push", "curl", "wget", "ssh", "scp", "nc", "ncat", "telnet", "ftp")

# API-key / relay / paid-credit settings in the environment: blanked for the child.  The inline
# --settings overrides useG1Credits and modelProvider from the user's settings.json; these stop the
# CLI from silently picking an API key, a custom endpoint or a service-account credential from env.
BLOCKED_ENV = (
    "GEMINI_API_KEY", "GEMINI_API_KEY_FILE", "GEMINI_CLI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_API_KEY",
    "GOOGLE_CLOUD_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_ACCESS_TOKEN",
    "CLOUDSDK_AUTH_ACCESS_TOKEN", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_QUOTA_PROJECT",
    "GEMINI_BASE_URL", "GEMINI_API_BASE_URL", "GEMINI_ENDPOINT", "GOOGLE_GEMINI_BASE_URL",
    "GOOGLE_GENAI_BASE_URL", "GOOGLE_GEMINI_ENDPOINT", "ANTIGRAVITY_API_KEY", "ANTIGRAVITY_BASE_URL",
    "ANTIGRAVITY_ENDPOINT", "ANTIGRAVITY_ACCESS_TOKEN", "AGY_API_KEY", "AGY_BASE_URL", "AGY_ENDPOINT",
    "AGY_ACCESS_TOKEN", "AGY_USE_G1_CREDITS", "ANTIGRAVITY_USE_G1_CREDITS", "ANTIGRAVITY_USE_CREDITS",
    "USE_G1_CREDITS", "G1_CREDITS", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_GCA",
    "GOOGLE_CLOUD_USE_GCA", "GOOGLE_CLOUD_CREDENTIALS", "CLOUDSDK_CORE_PROJECT",
)
BLOCKED_ENV_RE = re.compile(
    r"^(?:GEMINI|GOOGLE_GENAI|GOOGLE_GEMINI|ANTIGRAVITY|AGY)_(?:API_KEY|BASE_URL|ENDPOINT|ACCESS_TOKEN|"
    r"OAUTH_TOKEN|REFRESH_TOKEN|CREDITS?|PAID_[A-Z_]*|BILLING_[A-Z_]*)$")

# ---- text classification (internal only; raw lines are never emitted or stored in results)
# Only the provider's account-level refusal. A 403 from a tool, a sandbox
# permission_denied, and a model quoting the message are not account bans.
SERVICE_DISABLED = re.compile(r"\bthis service has been disabled (?:in|for) (?:this|your) account\b", re.I)

QUOTA_RE = re.compile(
    r"hit your (?:[\w.-]+ )?limit\b|usage limit|limit reached|rate limit reached|out of (?:credits|usage)|"
    r"ran out of (?:credits|usage)|insufficient_quota|quota exceeded|exceeded your (?:current )?quota|"
    r"credit balance is too low|(?:quota|usage|credits?) (?:is |are |has been )?(?:reached|exhausted|exceeded|"
    r"depleted|used up)|exhausted (?:your|the) (?:[\w-]+ )?(?:quota|limit|credits)|plan'?s? quota|"
    r"resource_exhausted|额度已?用尽|配额已?耗尽", re.I)
MODEL_RE = re.compile(
    r"invalid model selection|no access to (?:the )?model|model[^.\n]{0,80}(?:is )?not supported|"
    r"model_not_found|model[^.\n]{0,80}(?:does not exist|not found|not recognized|not available)|"
    r"not_found_error[^\n]{0,40}model|invalid model|unknown model|is not recognized|"
    r"model[^.\n]{0,40}not available for (?:your|this) account", re.I)
AUTH_RE = re.compile(
    r"not logged in|please log ?in|invalid api key|(?<![\w.])401(?![\w.])|authentication required|"
    r"authentication (?:failed|error)|not authenticated|unauthenticated|login required|sign[- ]?in required|"
    r"invalid credentials|credentials? (?:expired|invalid)|token (?:expired|invalid)|unauthorized|"
    r"run (?:agy )?login|please sign in|sign in to continue|session expired|login (?:expired|invalid)|"
    r"re-?authenticate|invalid_grant", re.I)
MISSING_RE = re.compile(r"env: [\w.+-]+: No such file or directory|[\w.+-]+: command not found|command not found", re.I)

DENIAL_RE = re.compile(
    r"\bpermission[_\s-]?denied\b|\bpermissiondenied\b|"
    r"\bsoft[- ]?denied\b|\bauto[- ]?denied\b|\brequires?\s+(?:your\s+)?approval\b|\bneeds?\s+approval\b|"
    r"\bapproval\s+(?:required|denied|refused|unavailable|(?:is )?not available|cannot be obtained)\b|"
    r"\bnot\s+(?:auto-?)?approved\b|\bunapproved\b|\bdenied\s+in\s+headless\b|"
    r"\bnot\s+(?:allowed|permitted)\s+by\s+(?:the\s+)?permissions?\b|"
    r"\bpermissions?\s+(?:denied|refused|blocked)\b|\bdenied\s+by\s+(?:the\s+)?permissions?\b|"
    r"\badd\s+(?:an?\s+)?allow\s+rule\b|\bpermissions\.allow\b|"
    r"\b(?:tool|action|command)\b[^\n]{0,80}\b(?:denied|not allowed|not permitted|blocked|refused|"
    r"not auto-?approved|unapproved)\b", re.I)
TOOL_FROM_LINE_RES = (
    re.compile(r"\btool\s+[`'\"]([A-Za-z][\w.:-]{0,63})[`'\"]", re.I),
    re.compile(r"\btool\s+([A-Za-z][\w.:-]{0,63})\b", re.I),
    re.compile(r"\baction\s+[`'\"]([A-Za-z][\w.:-]{0,63})[`'\"]", re.I),
    re.compile(r"\bcommand\s+[`'\"]([A-Za-z][\w.:-]{0,63})[`'\"]", re.I),
    re.compile(r"([A-Za-z][\w.:-]{0,63})\s+(?:was\s+|were\s+)?(?:soft[- ]denied|denied|not allowed|not permitted|blocked|refused)\b", re.I),
    re.compile(r"(?:permission denied|denied|blocked)[:\s]+[`'\"]?([A-Za-z][\w.:-]{0,63})", re.I),
)
TOOL_STOP = {"permission", "permissions", "tool", "tools", "action", "actions", "command", "commands", "approval",
             "request", "requests", "operation", "access", "the", "a", "an", "this", "that", "was", "were", "is",
             "are", "has", "have", "not", "allowed", "denied", "user", "reason", "policy", "sandbox", "soft",
             "call", "calls", "one", "some", "been", "be", "its", "it"}

URL_RE = re.compile(r"https?://[^\s<>\"'`\)\]]+", re.I)
SENSITIVE_URL_RE = re.compile(
    r"[?&#](?:code|token|access_token|id_token|refresh_token|key|api_key|apikey|secret|session|session_id|state|"
    r"sig|signature|x-amz-signature|auth|password|otp|challenge|redirect_uri)=|/o/oauth|/oauth/?|/oauth2?/|"
    r"/signin|/login|/auth(?:/|\b)|/verify|/device/(?:code|token)|accounts\.google\.com|"
    r"console\.cloud\.google\.com|clients\d*\.googleusercontent\.com|"
    r"antigravity\.google[^\s]*(?:auth|login|token|callback)", re.I)
SECRET_PATTERNS = (
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.I), "Bearer " + CREDENTIAL),
    (re.compile(r"\bya29\.[A-Za-z0-9._-]{8,}"), CREDENTIAL),
    (re.compile(r"\bya30\.[A-Za-z0-9._-]{8,}"), CREDENTIAL),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"), CREDENTIAL),
    (re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{12,}"), CREDENTIAL),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}"), CREDENTIAL),
    (re.compile(r"\bark_[a-z]_[A-Za-z0-9]{16,}"), CREDENTIAL),
    (re.compile(r"\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password)\s*[:=]\s*[^\s\"'`,;]{8,}",
                re.I), lambda m: m.group(0).split(":", 1)[0].split("=", 1)[0] + ": " + CREDENTIAL),
)


class GeminiConfigError(RuntimeError):
    """The adapter cannot run safely as configured (model, conversation id, or permissions)."""


def _rule_path_ok(path: str) -> bool:
    return bool(path) and not any(c in path for c in "()\r\n\0")


def task_settings(workdir: str, test_bin: str = "", dev_domains: Optional[list] = None) -> dict:
    """Inline --settings for one task.  Raises GeminiConfigError when the project's permissions cannot be
    expressed (never drops a restriction to make the run start)."""
    root = str(Path(workdir).resolve())
    if not _rule_path_ok(root):
        raise GeminiConfigError(
            "cannot enforce sandbox/permission settings: task directory cannot be expressed as a permission rule")
    domains = []
    for raw in (dev_domains or []):
        d = str(raw).strip().lower()
        if not HOST_RE.fullmatch(d):
            raise GeminiConfigError(
                "cannot enforce sandbox/permission settings: invalid dev domain: " + repr(d)[:60])
        if d not in domains:
            domains.append(d)
    allow = [f"read_file({root})", f"write_file({root})"]
    for verb in GIT_VERBS:
        allow += [f"command(git -C repo {verb})", f"command(git {verb})"]
    allow += [f"command({t})" for t in TEST_COMMANDS]
    if test_bin:
        allow += [f"command({test_bin}/{exe} -m pytest)" for exe in ("python", "python3")]
        allow += [f"command({test_bin}/pytest)"]
    deny = ["execute_url(*)", "unsandboxed(*)", "mcp(*)"]
    deny += [f"command({c})" for c in DENIED_COMMANDS]
    for p in SECRET_PATHS:
        deny += [f"read_file({p})", f"write_file({p})"]
        expanded = os.path.expanduser(p)
        if expanded != p:
            deny += [f"read_file({expanded})", f"write_file({expanded})"]
    if domains:
        # only these hosts may be read by URL tools / sandboxed commands; anything else still needs
        # approval, which headless mode cannot obtain -> soft-denied
        allow += [f"read_url({d})" for d in domains]
    else:
        deny.append("read_url(*)")
    return {
        "useG1Credits": False,
        "modelProvider": "",
        "agentMode": "accept-edits",
        "toolPermission": "request-review",
        "enableTerminalSandbox": True,
        "allowNonWorkspaceAccess": False,
        "disableSlashCommands": True,
        "permissions": {"allow": allow, "deny": deny},
    }


def resolve_model(requested: Optional[str] = None) -> str:
    """The explicit Gemini model for this run.  Missing or non-Gemini models are refused."""
    raw = requested if isinstance(requested, str) and requested.strip() else None
    if raw is None:
        raw = config.get(MODEL_ENV)
    if not isinstance(raw, str) or not raw.strip():
        raise GeminiConfigError(MODEL_ENV + " is not set; an explicit gemini-* model is required")
    model = raw.strip()
    if not GEMINI_MODEL_RE.fullmatch(model):
        raise GeminiConfigError("only an explicit gemini-* model is allowed for the gemini adapter")
    return model


def _count(value) -> Optional[int]:
    """A reported token counter: a non-negative int (bool and floats are not counters).  None when absent."""
    return value if type(value) is int and 0 <= value < MAX_COUNT else None


def turn_usage(usage) -> Optional[dict]:
    """agy result.usage -> the emitted turn.completed usage.  agy reports cache reads outside input_tokens
    and thinking beside output_tokens (official: total = input + output; thinking is separate).  The
    emitted input_tokens is inclusive of the cached subset (so it is not added twice), cached_input_tokens
    is that subset, and thinking_tokens stays separate.  Unknown counters are omitted, never a fake 0."""
    if not isinstance(usage, dict):
        return None
    inp = _count(usage.get("input_tokens"))
    out = _count(usage.get("output_tokens"))
    cache = _count(usage.get("cache_read_tokens"))
    think = _count(usage.get("thinking_tokens"))
    result = {}
    if inp is not None:
        # agy reports cache_read outside input: the emitted inclusive input is the sum of the known parts.
        result["input_tokens"] = inp + (cache or 0)
    # A missing or invalid input_tokens is unknown, never 0: a known cache count alone does not establish
    # the input total (nor the cache hit rate), so it is kept without inventing an input_tokens value.
    if out is not None:
        result["output_tokens"] = out
    if cache is not None:
        result["cached_input_tokens"] = cache
    if think is not None:
        result["thinking_tokens"] = think
    return result or None


def _safe_tool_name(name) -> Optional[str]:
    if not isinstance(name, str):
        return None
    name = name.strip().strip("`'\"")
    if not TOOL_NAME_RE.fullmatch(name) or name.lower() in TOOL_STOP:
        return None
    if re.search(r"token|secret|bearer|authorization", name, re.I):
        return None
    return name


def _tool_from_line(line: str) -> Optional[str]:
    for pat in TOOL_FROM_LINE_RES:
        for m in pat.finditer(line or ""):
            name = _safe_tool_name(m.group(1))
            if name:
                return name
    return None


def _error_text(err) -> str:
    if isinstance(err, str):
        return err[:4000]
    if isinstance(err, dict):
        return " ".join(str(err.get(k) or "") for k in ("type", "message", "code"))[:4000]
    return ""


def _structured_denial(err) -> bool:
    """A structured refusal (`type` or `code` is permission_denied), even with no message."""
    if not isinstance(err, dict):
        return False
    for key in ("type", "code"):
        value = err.get(key)
        if isinstance(value, str) and re.fullmatch(r"(?i)permission[_\s-]?denied", value.strip()):
            return True
    return False


def _kind_of_text(text: str) -> Optional[str]:
    if not text:
        return None
    if QUOTA_RE.search(text):
        return "quota"
    if MODEL_RE.search(text):
        return "model"
    if AUTH_RE.search(text):
        return "auth"
    if MISSING_RE.search(text):
        return "missing"
    return None


def _redact_url(match) -> str:
    url = match.group(0)
    tail = url.rstrip(".,;:")
    suffix = url[len(tail):]
    return ("[link]" + suffix) if SENSITIVE_URL_RE.search(tail) else url


class GeminiAdapter(CliAdapter):
    name = "gemini"
    bin_env = "AGENT_RUNTIME_GEMINI_BIN"

    def __init__(self, emit):
        super().__init__(emit)
        self.requested_model = None
        self._model: Optional[str] = None
        self.actual_model: Optional[str] = None
        self._init_seen = False
        self._init_emitted = False
        self.final: Optional[dict] = None
        self._results_seen = 0
        self._last_usage_raw = None
        self._usage_emitted = False
        self._final_emitted = False
        self.model_error: Optional[str] = None
        self.permission_error: Optional[str] = None
        self._denied_names: set = set()
        self._denied_flag = False
        self._stderr_cats: set = set()
        self._stderr_buf = ""
        self._pending: list = []
        self._notices_seen: set = set()
        self._step_text: dict = {}
        self._step_final: dict = {}
        self._step_done_sent: dict = {}
        self._step_order: list = []
        self._parse_errors = 0
        self._stream_error: Optional[str] = None
        self._expected_session: Optional[str] = None
        self.session_error: Optional[str] = None
        self._init_gate = asyncio.Event()
        self._init_ok = False
        self._prompt_aborted = False
        self._reset_delivery()
        self.init_timeout = INIT_TIMEOUT_S
        self.max_line_bytes = MAX_LINE_BYTES

    # -- command / environment ---------------------------------------------------------------

    def _binary(self) -> str:
        return (config.get(self.bin_env) or "").strip() or "agy"

    def settings(self, workdir: str) -> dict:
        settings = task_settings(workdir, getattr(self, "test_bin", "") or "", getattr(self, "dev_domains", None))
        if getattr(self, "controller_only", False):
            settings["permissions"]["allow"] = []
            settings["permissions"]["deny"] += ["command(*)", "read_file(*)", "write_file(*)"]
        return settings

    def command(self, workdir: str, resume: Optional[str]) -> list[str]:
        self._model = resolve_model(self.requested_model)
        settings = self.settings(workdir)
        cmd = [self._binary(), "--input-format", "stream-json", "--output-format", "stream-json",
               "--disable-slash-commands", "--sandbox",
               "--settings", json.dumps(settings, ensure_ascii=False, separators=(",", ":")),
               "--model", self._model]
        if resume:
            if not isinstance(resume, str) or not CONVERSATION_RE.fullmatch(resume):
                raise GeminiConfigError("invalid native conversation id for --conversation")
            cmd += ["--conversation", resume]
        return cmd

    @property
    def extra_env(self):
        """Task environment merged with the blocked API/relay/paid-credit settings blanked.

        The property keeps the filtering in effect for both this class's own launch path and the shared
        `launch_cli` that passes `agent_env(self.extra_env)` (P2 supervision).
        """
        extra = getattr(self, "_extra_env", None) or {}
        env = dict(extra)
        for key in list(os.environ) + list(extra):
            if key in BLOCKED_ENV or BLOCKED_ENV_RE.fullmatch(key):
                env[key] = ""
        return env

    @extra_env.setter
    def extra_env(self, value) -> None:
        self._extra_env = dict(value) if isinstance(value, dict) else {}

    def _child_env(self) -> dict:
        return agent_env(self.extra_env)

    def _reset_delivery(self) -> None:
        # Delivery/terminal bookkeeping.  An early terminal (a result before the prompt was handed to the
        # CLI) is irreversible: no later init may reopen the gate and no text from it is ever forwarded.
        self._init_count = 0
        self._early_terminal = False
        self._prompt_written = False      # write() returned (delivery not yet confirmed)
        self._prompt_delivered = False    # write + drain + close (+ wait_closed) completed without error
        self._prompt_write_error: Optional[str] = None
        self._close_pending = False       # close() issued, waiting for the pipe to be confirmed closed
        self._results_after = 0           # results seen after the prompt was written
        self._result_unbound = False      # a terminal not tied to the verified main session
        # a terminal that arrived after write() but before delivery was confirmed (e.g. while
        # drain() was blocked) answered a prompt the CLI never fully received: irreversible failure,
        # even when the transport later resumes and the delivery completes.
        self._premature_terminal = False
        # the one terminal that is attributed to this task: after confirmed delivery, bound to the
        # main session fixed by the verified init, and the first such terminal.  Only it may set the
        # final payload, carry text out, or have its usage metered.
        self._bound_result = False

    def _delivery_failure(self) -> Optional[str]:
        """Why a SUCCESS status cannot count as success (None when it can)."""
        if self._early_terminal:
            return "early_result"
        if self._prompt_write_error:
            return "prompt_" + self._prompt_write_error
        if not self._prompt_delivered:
            return "prompt_undelivered"
        if self._premature_terminal:
            return "premature_result"
        if self._results_after > 1:
            return "duplicate_result"
        if self._results_after != 1:
            return "result_missing"
        if self._result_unbound or not self.session_id or not self._bound_result:
            return "result_unbound"
        return None

    def _text_allowed(self) -> bool:
        # A terminal before the prompt was confirmed delivered (or one not bound to the main session, or a
        # duplicate) answered nothing we can attribute to this task: no text from it is ever forwarded.
        if self._early_terminal or self._premature_terminal or self._result_unbound:
            return False
        if self._prompt_write_error or not self._prompt_delivered:
            return False
        if self._results_after == 0:
            return True                  # only steps forwarded after confirmed delivery remain
        return self._results_after == 1 and self._bound_result

    async def _wait_for_init(self) -> bool:
        """The prompt is only written after the CLI's init confirmed the enforced mode, the task
        directory and the requested model (and the continued session, when resuming)."""
        if not self._init_gate.is_set():
            try:
                await asyncio.wait_for(self._init_gate.wait(), timeout=self.init_timeout)
            except asyncio.TimeoutError:
                if not self._init_seen:
                    self.permission_error = self.permission_error or "init_timeout"
                    self._notice("permission_settings")
                self._init_ok = False
        return bool(self._init_ok and not self._early_terminal and not self.permission_error
                    and not self.model_error and not self.session_error)

    async def _feed(self, stream, prompt: str) -> None:
        try:
            if not await self._wait_for_init():
                self._prompt_aborted = True
                return
            line = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
            stream.write(line.encode("utf-8"))
            self._prompt_written = True
            await stream.drain()
            try:
                stream.close()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                self._prompt_write_error = "close_" + type(exc).__name__
                return
            # drain() may return while bytes are still buffered in the transport; the pipe only counts as
            # delivered once the transport flushed everything and closed it without an error.
            waiter = getattr(stream, "wait_closed", None)
            if callable(waiter):
                self._close_pending = True
                try:
                    await waiter()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:     # a failed flush/close is never a delivery
                    self._prompt_write_error = "close_" + type(exc).__name__
                    return
                finally:
                    self._close_pending = False
            self._prompt_delivered = True
        except asyncio.CancelledError:
            raise
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            # the CLI can exit before consuming all input: never a success, never raised
            self._prompt_write_error = "write_" + type(exc).__name__
        finally:
            try:
                stream.close()
            except OSError:
                pass

    async def submit(self, prompt: str, workdir: str, resume: Optional[str] = None) -> None:
        self.evidence = Evidence(resume)
        self.workdir = workdir
        if resume:
            self.native_ids.add(resume)      # scrubbed from everything that leaves
        cmd = await asyncio.to_thread(self.command, workdir, resume)
        self._expected_session = resume if isinstance(resume, str) and resume else None
        self._init_gate = asyncio.Event()
        self._init_ok = False
        self._prompt_aborted = False
        self._reset_delivery()
        shared = getattr(super(), "launch_cli", None)
        if callable(shared):
            # P2 shared supervision: spawn, ownership hooks (on_started/execution_fds), pumps, then async feed.
            await shared(prompt, workdir, resume, argv=cmd)
            return
        # Existing base: the same ordering and ownership rules.  Draining both output streams starts
        # before stdin is written, so a CLI that answers before reading its prompt cannot deadlock
        # the parent on a full stdin pipe.
        launch = asyncio.create_subprocess_exec
        scope_options = {}
        fds = getattr(self, "execution_fds", None)
        if sys.platform in ("linux", "darwin") and fds is not None:
            from adapters.child_scope import launch
            if sys.platform == "darwin":
                scope_options["mac_session"] = True
        if scope := getattr(self, "trial_scope", None):
            from worker.trial_sandbox import Launch
            self.proc = await Launch(*scope, workdir).spawn(
                cmd, workdir, stdin=-1, stdout=-1, stderr=-1, start_new_session=True, limit=16 * 1024 * 1024)
        else:
            self.proc = await launch(
                *cmd, cwd=workdir, env=self._child_env(),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                pass_fds=fds or (), start_new_session=True, limit=16 * 1024 * 1024, **scope_options)
        shield.order(self.proc.pid, low=getattr(self, "low_priority", False))
        self._group = self.proc.pid
        started = getattr(self, "on_started", None)
        if callable(started):
            started()
        self._pumps = [asyncio.create_task(self._pump_stdout()), asyncio.create_task(self._pump_stderr())]
        self._input = asyncio.create_task(self._feed(self.proc.stdin, prompt))

    async def _settle_input(self) -> None:
        task = getattr(self, "_input", None)
        if task is None or task.done():
            return
        if self._close_pending:
            # the prompt is flushed and the pipe is closing: give the confirmation a bounded moment
            await asyncio.wait([task], timeout=2.0)
            if task.done():
                return
        task.cancel()
        transport = getattr(getattr(self.proc, "stdin", None), "transport", None)
        if transport is not None and not transport.is_closing():
            try:
                transport.abort()
            except Exception:                # cleanup only: never turn a closed pipe into a failure
                pass
        await asyncio.gather(task, return_exceptions=True)

    # -- safe event emission -----------------------------------------------------------------

    def _queue(self, event: dict) -> None:
        self._pending.append(event)

    def _notice(self, code: str, **extra) -> None:
        key = (code, tuple(sorted(extra.items())))
        if key in self._notices_seen:
            return
        self._notices_seen.add(key)
        self._queue({"type": "gemini.notice", "code": code, **extra})

    async def _drain(self) -> None:
        while self._pending:
            event = self._pending.pop(0)
            await self.emit("stdout", event)

    # -- sanitising --------------------------------------------------------------------------

    def _sanitize_text(self, text: str) -> str:
        if not isinstance(text, str) or not text:
            return ""
        out = URL_RE.sub(_redact_url, text)
        for secret in sorted(own_secrets(), key=len, reverse=True):
            if len(secret) >= 8:
                out = out.replace(secret, CREDENTIAL)
        for native in sorted((i for i in self.native_ids if isinstance(i, str)), key=len, reverse=True):
            if len(native) >= 4:
                out = out.replace(native, REDACTED)
        for pattern, repl in SECRET_PATTERNS:
            out = pattern.sub(repl, out)
        return out

    # -- native ids --------------------------------------------------------------------------

    def _note_ids(self, value, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(value, dict):
            for k, v in value.items():
                if k in ("conversation_id", "session_id", "thread_id") and isinstance(v, str) and v.strip():
                    v = v.strip()
                    if len(v) <= 512:
                        self.native_ids.add(v)
                else:
                    self._note_ids(v, depth + 1)
        elif isinstance(value, list):
            for item in value[:200]:
                self._note_ids(item, depth + 1)

    def _session_fail(self, code: str) -> None:
        if not self.session_error:
            self.session_error = code

    def _note_scrub(self, value) -> None:
        if isinstance(value, str):
            value = value.strip()
            if value and len(value) <= 512:
                self.native_ids.add(value)

    def _adopt_session(self, candidate, main: bool = True, adopt: bool = True) -> None:
        """Only a syntactically valid main-session id from a known main event is considered, and only the
        first verified init (before the prompt is written) may fix the main session.  Every later main
        event is compared against it; unknown events, nested subagent ids and later conflicting ids never
        overwrite it, and a terminal can never establish the session on its own."""
        if not isinstance(candidate, str) or not candidate.strip():
            return
        value = candidate.strip()[:512]
        self.native_ids.add(value)
        if not main:
            return
        if not CONVERSATION_RE.fullmatch(value):
            self._session_fail("conversation_invalid")
            return
        expected = self._expected_session
        if expected and value != expected:
            self._session_fail("conversation_mismatch")
            return
        if self.session_id:
            if value != self.session_id:
                self._session_fail("conversation_mismatch")
            return
        if adopt:
            self._set_session(value)

    @staticmethod
    def _event_id(obj: dict, payload) -> Optional[str]:
        """The main-session id an event claims: its top-level id, else its payload's own id."""
        top = obj.get("conversation_id")
        if isinstance(top, str) and top.strip():
            return top.strip()[:512]
        if isinstance(payload, dict):
            own = payload.get("conversation_id")
            if isinstance(own, str) and own.strip():
                return own.strip()[:512]
        return None

    def _capture_ids(self, obj: dict, payload, main: bool = False, adopt: bool = False) -> None:
        top = obj.get("conversation_id")
        top_present = isinstance(top, str) and bool(top.strip())
        if main:
            if top_present:
                self._adopt_session(top, main=True, adopt=adopt)
        else:
            self._note_scrub(top)           # unknown event: scrub only, never adopt
        if isinstance(payload, dict):
            own = payload.get("conversation_id")
            own_present = isinstance(own, str) and bool(own.strip())
            if main:
                if own_present:
                    if top_present:
                        self._note_scrub(own)   # never lets a payload overwrite the main session id
                    else:
                        self._adopt_session(own, main=True, adopt=adopt)
            else:
                self._note_scrub(own)
            for k, v in payload.items():
                if k != "conversation_id":
                    self._note_ids(v)       # subagent ids: scrubbed, never adopted as the session

    # -- parsing -----------------------------------------------------------------------------

    def _mark_stream_error(self, code: str) -> None:
        if not self._stream_error:
            self._stream_error = code
        self._notice("stream_error")

    def _terminate_for_stream_error(self) -> None:
        proc = getattr(self, "proc", None)
        if not proc or proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    async def _pump_stream(self, stream, name: str, on_line) -> None:
        """Bounded, continuous draining of one pipe.  Lines over the cap are discarded until
        their newline, and read failures never stop us from draining the other data or turn the
        run into a success."""
        buf = bytearray()
        discarding = False
        failures = 0
        try:
            while True:
                try:
                    chunk = await stream.read(READ_CHUNK_BYTES)
                    failures = 0
                    self._moved = getattr(self, "_moved", 0) + 1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._mark_stream_error(f"{name}_read_error:{type(exc).__name__}")
                    failures += 1
                    try:
                        eof = stream.at_eof()
                    except Exception:
                        eof = False
                    if eof:
                        break
                    if failures >= 3:
                        # The pipe can no longer be drained safely: stop the child instead of
                        # waiting forever while it blocks on a full pipe.
                        self._terminate_for_stream_error()
                        break
                    await asyncio.sleep(0.01)
                    continue
                if not chunk:
                    break
                start = 0
                while True:
                    nl = chunk.find(b"\n", start)
                    if nl < 0:
                        piece = chunk[start:]
                        if not discarding:
                            if len(buf) + len(piece) > self.max_line_bytes:
                                buf.clear()
                                discarding = True
                                self._mark_stream_error(f"{name}_line_too_long")
                            else:
                                buf.extend(piece)
                        break
                    piece = chunk[start:nl]
                    if discarding:
                        discarding = False
                    else:
                        if len(buf) + len(piece) > self.max_line_bytes:
                            buf.clear()
                            self._mark_stream_error(f"{name}_line_too_long")
                        else:
                            buf.extend(piece)
                            line = bytes(buf).decode("utf-8", errors="replace").rstrip("\r")
                            buf.clear()
                            if line.strip():
                                await on_line(line)
                                await self._drain()
                    start = nl + 1
            if buf and not discarding:
                line = bytes(buf).decode("utf-8", errors="replace").rstrip("\r")
                buf.clear()
                if line.strip():
                    await on_line(line)
                    await self._drain()
        except asyncio.CancelledError:
            raise
        except Exception as exc:           # never let a stream error crash the worker
            self._mark_stream_error(f"{name}_error:{type(exc).__name__}")

    async def _stdout_line(self, line: str) -> None:
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            self._parse_errors += 1
            self._notice("unparsed_output")
            return
        if isinstance(obj, dict):
            self.on_json(obj)
        else:
            self._parse_errors += 1
            self._notice("unparsed_output")

    async def _stderr_line(self, line: str) -> None:
        self._handle_stderr_line(line)

    async def _pump_stdout(self):
        try:
            await self._pump_stream(self.proc.stdout, "stdout", self._stdout_line)
        finally:
            # stdout closed or became unreadable before confirmation: never wait forever to send.
            self._init_gate.set()

    async def _pump_stderr(self):
        await self._pump_stream(self.proc.stderr, "stderr", self._stderr_line)

    def _handle_stderr_line(self, line: str) -> None:
        # Internal classification only: the line itself is never emitted, logged or put in the result.
        self._stderr_buf = (self._stderr_buf + "\n" + line)[-4000:]
        if line.lstrip().startswith(("AGY_ERROR:", "error:")) and SERVICE_DISABLED.search(line):
            self._stderr_cats.add("service_disabled")
            return
        if DENIAL_RE.search(line):
            tool = _tool_from_line(line)
            if tool:
                self._add_denied(tool)
                self._notice("permission_denied", tool=tool)
            else:
                self._denied_flag = True
                self._notice("permission_denied")
        kind = _kind_of_text(line)
        if kind:
            self._stderr_cats.add(kind)
            self._notice(kind)

    def _add_denied(self, tool: Optional[str]) -> None:
        if tool:
            self._denied_names.add(tool)
            self._denied_flag = True
        else:
            self._denied_flag = True

    def is_denied(self) -> bool:
        return self._denied_flag or bool(self._denied_names)

    def denied_list(self) -> Optional[list]:
        if not self.is_denied():
            return None
        return sorted(self._denied_names) or ["unknown"]

    def on_json(self, obj: dict) -> None:
        event = obj.get("event")
        if not isinstance(event, str):
            event = obj.get("type") if obj.get("type") in MAIN_EVENTS else None
        main = event in MAIN_EVENTS
        payload = obj.get(event) if isinstance(event, str) else None
        # only the first init, before anything was written and before any terminal, may fix the session
        adopt = (event == "init" and self._init_count == 0 and not self._prompt_written
                 and not self._early_terminal)
        # A step_update that arrives after any terminal is inert: even a different conversation id
        # (top-level or payload-only) must not change the session, success/failure, usage, denial flags
        # or result text.  Its ids are still remembered for redaction only (never adopted).
        closed = (self._early_terminal or self._premature_terminal or self._result_unbound
                  or self._results_after > 0)
        late_step = event == "step_update" and closed
        self._capture_ids(obj, payload, main=main and not late_step, adopt=adopt)
        eid = self._event_id(obj, payload) if main else None
        if event == "init":
            self._on_init(payload)
            if not self._init_ok:
                self._init_gate.set()
        elif event == "step_update":
            # Nothing before the task was confirmed delivered, after any terminal (early, unbound, duplicate
            # or failed), or claimed by another conversation is forwarded or merged into the answer.
            # Before delivery is confirmed (write done, drain/close still pending) only a real refusal of
            # the main session is remembered; its text is never forwarded.
            own = bool(self.session_id) and (eid is None or eid == self.session_id)
            if own and not closed:
                if self._prompt_delivered and not self._prompt_write_error:
                    self._on_step(payload)
                elif self._prompt_written:
                    self._record_step_denial(payload)
        elif event == "result":
            attributed = False
            if not self._prompt_written:
                # A terminal before the prompt was handed over: irreversible failure, gate closed for good
                self._early_terminal = True
                self._init_ok = False
                self._prompt_aborted = True
            else:
                if not self._prompt_delivered or self._prompt_write_error:
                    # written but delivery not confirmed (drain blocked / close pending / write failed):
                    # irreversible, a later resumed transport cannot turn it into a success
                    self._premature_terminal = True
                self._results_after += 1
                if not (eid and self.session_id and eid == self.session_id):
                    self._result_unbound = True
                # (a foreign id seen elsewhere still fails the run via session_error, but this terminal itself
                # is the delivered, main-session one: its provable usage is kept)
                attributed = (not self._premature_terminal and not self._result_unbound
                              and not self._bound_result and self._results_after == 1)
                if attributed:
                    self._bound_result = True
            self._on_result(payload, attributed)
            self._init_gate.set()            # an error/result before init: do not send the prompt
        # unknown events are ignored (forward compatible, nothing raw leaves)

    def _finish_init(self) -> None:
        self._init_ok = bool(self._init_seen and not self._early_terminal and self._init_count == 1
                             and not self.permission_error and not self.model_error and not self.session_error)
        self._init_gate.set()

    def _on_init(self, init) -> None:
        self._init_seen = True
        self._init_count += 1
        if self._init_count > 1 or self._early_terminal or self._prompt_written:
            # a repeated or late init never (re)opens the gate and is never reported as verified
            if self._init_count > 1:
                self._session_fail("init_repeated")
            self._init_ok = False
            self._init_gate.set()
            return
        if not isinstance(init, dict):
            self.permission_error = self.permission_error or "invalid_init"
            self._finish_init()
            return
        if self._expected_session and self.session_id != self._expected_session:
            self._session_fail("conversation_unverified" if not self.session_id else "conversation_mismatch")
        if not self.session_id:
            # first run too: without a verified main session no terminal can ever be attributed, so the
            # prompt is not sent (a later result can never establish the session itself)
            self._session_fail("conversation_unverified")
        mode = init.get("permission_mode")
        if isinstance(mode, str) and mode:
            if mode not in ALLOWED_PERMISSION_MODES:
                code = mode if re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", mode) else "unknown"
                self.permission_error = self.permission_error or ("mode_" + code)
        else:
            # The CLI did not confirm the review/sandbox mode we asked for: never assume it held.
            self.permission_error = self.permission_error or "mode_unverified"
        cwd = init.get("cwd")
        if isinstance(cwd, str) and cwd and self.workdir:
            try:
                same = os.path.realpath(cwd) == os.path.realpath(self.workdir)
            except (OSError, ValueError):
                same = False
            if not same:
                self.permission_error = self.permission_error or "workdir_mismatch"
        else:
            self.permission_error = self.permission_error or "workdir_unverified"
        model = init.get("model")
        if isinstance(model, str) and model.strip():
            model = model.strip()
            requested = self._model
            if requested is None:
                try:
                    requested = resolve_model(self.requested_model)
                except GeminiConfigError:
                    requested = None
            if GEMINI_MODEL_RE.fullmatch(model) and (requested is None or model == requested):
                if self.actual_model and self.actual_model != model:
                    self.model_error = "model_mismatch"
                    self._notice("model_mismatch")
                else:
                    self.actual_model = model
                    if (not self._init_emitted and not self._prompt_aborted and not self.session_error
                            and not self._early_terminal):
                        self._init_emitted = True
                        self._queue({"type": "gemini.init", "model": model})
            else:
                self.model_error = "model_mismatch" if GEMINI_MODEL_RE.fullmatch(model) else "not_gemini"
                self._notice(self.model_error)
        elif self._model:
            # --model was passed: the official CLI reports the model in init; absence cannot be verified
            self.model_error = "model_unverified"
            self._notice("model_unverified")
        self._finish_init()

    def _on_step(self, step) -> None:
        if not isinstance(step, dict):
            return
        idx = step.get("step_index")
        if type(idx) is not int or idx < 0:
            idx = None
        state = step.get("state")
        if state not in ("ACTIVE", "DONE"):
            state = None
        raw_type = step.get("step_type")
        stype = raw_type if isinstance(raw_type, str) and raw_type in SAFE_STEP_TYPES else "other"
        event = {"type": "gemini.step"}
        if idx is not None:
            event["step_index"] = idx
        if state:
            event["state"] = state
        event["step_type"] = stype
        if stype == "agent_response":
            delta = step.get("text_delta")
            delta = delta if isinstance(delta, str) else ""
            final_text = self._merge_delta(idx, state, delta)
            key = idx if idx is not None else "?"
            if self.draft and state == "ACTIVE" and self._text_allowed():
                self.draft.append(key, delta, self._sanitize_text)
            if state == "DONE" and final_text and self._step_done_sent.get(key) != final_text:
                # sanitised as one complete text: a secret/id/link split across deltas cannot slip out
                self._step_done_sent[key] = final_text
                safe = self._sanitize_text(final_text)
                if safe:
                    event["text_delta"] = safe
                    if self.draft:
                        self.draft.finish(key, event)
        elif stype == "tool":
            info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
            name = _safe_tool_name(step.get("tool_name")) or _safe_tool_name(info.get("name"))
            if name:
                event["tool_name"] = name
            err = info.get("error")
            denied = _structured_denial(step) or _structured_denial(err) or bool(DENIAL_RE.search(_error_text(err)))
            self.evidence.gemini(idx, state, name, info, denied, getattr(self, "test_bin", ""))
            if info.get("error"):
                event["tool_error"] = True
            if name == "run_command" and not denied and self._text_allowed():
                event = public_event(dict(event, tool_info=info), private=own_secrets() | self.native_ids)
        self._record_step_denial(step)
        # tool_info.parameters / output / error text and subagent_info are never forwarded
        self._queue(event)

    def _record_step_denial(self, step) -> None:
        """Remember a real refusal (tool_info.error or a structured denial) from a main-session step_update.
        Safe before delivery is confirmed because it forwards no text; never called for a foreign
        conversation id or after any terminal."""
        if not isinstance(step, dict):
            return
        raw_type = step.get("step_type")
        stype = raw_type if isinstance(raw_type, str) and raw_type in SAFE_STEP_TYPES else "other"
        if stype == "tool":
            info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
            name = _safe_tool_name(step.get("tool_name")) or _safe_tool_name(info.get("name"))
            err = info.get("error")
            if err:
                text = _error_text(err)
                if _structured_denial(err) or DENIAL_RE.search(text):
                    tool = name or _tool_from_line(text)
                    self._add_denied(tool)
                    self._notice("permission_denied", **({"tool": tool} if tool else {}))
        if _structured_denial(step):
            self._add_denied(None)
            self._notice("permission_denied")

    def _merge_delta(self, idx, state, delta: str) -> str:
        """Accumulate one response step.  Returns the complete raw text on DONE, else ''."""
        key = idx if idx is not None else "?"
        if key not in self._step_text:
            self._step_order.append(key)
            self._step_text[key] = ""
            self._step_final[key] = ""
        prev = self._step_text[key]
        if state == "DONE":
            if delta:
                if prev and delta.startswith(prev):
                    final = delta
                elif prev:
                    final = prev + delta
                else:
                    final = delta
            else:
                final = prev
            self._step_final[key] = final
            self._step_text[key] = final
            return final
        self._step_text[key] = prev + delta
        return ""

    def _on_result(self, res, attributed: bool = False) -> None:
        self._results_seen += 1
        if not isinstance(res, dict):
            return
        if attributed or not self._bound_result:
            self.final = res                 # a duplicate/unbound terminal never replaces the bound one
        if attributed and isinstance(res.get("usage"), dict):
            # only the attributed terminal's usage is metered (success or a delivered failure alike)
            self._last_usage_raw = res["usage"]
        err = res.get("error")
        text = _error_text(err) if err is not None else ""
        if self.final is res and self._status() == "ERROR" and SERVICE_DISABLED.search(text):
            return
        if _structured_denial(res) or (err is not None and _structured_denial(err)) or DENIAL_RE.search(text):
            tool = _tool_from_line(text)
            self._add_denied(tool)
            self._notice("permission_denied", **({"tool": tool} if tool else {}))

    # -- result ------------------------------------------------------------------------------

    def _status(self) -> Optional[str]:
        if not isinstance(self.final, dict):
            return None
        status = self.final.get("status")
        if isinstance(status, str) and status.upper() in SAFE_STATUSES:
            return status.upper()
        return "UNKNOWN"

    def _response_text(self) -> Optional[str]:
        if isinstance(self.final, dict):
            response = self.final.get("response")
            if isinstance(response, str) and response:
                return response
        parts = [self._step_final[k] for k in self._step_order if self._step_final.get(k)]
        return "\n".join(parts) if parts else None

    def _num_turns(self) -> Optional[int]:
        v = self.final.get("num_turns") if isinstance(self.final, dict) else None
        return v if type(v) is int and 0 <= v < MAX_COUNT else None

    def _duration_ms(self) -> Optional[int]:
        v = self.final.get("duration_seconds") if isinstance(self.final, dict) else None
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            try:
                if math.isfinite(v):
                    return int(round(float(v) * 1000))
            except (OverflowError, ValueError):
                pass
        return None

    def _blob(self) -> str:
        parts = []
        if isinstance(self.final, dict):
            err = self.final.get("error")
            if isinstance(err, str):
                parts.append(err[:4000])
            elif err is not None:
                parts.append(_error_text(err))
        parts.append(self._stderr_buf[-4000:])
        return "\n".join(p for p in parts if p)

    def _kind_from_blob(self) -> Optional[str]:
        blob = self._blob()
        if "quota" in self._stderr_cats or QUOTA_RE.search(blob):
            return "quota"
        if "model" in self._stderr_cats or MODEL_RE.search(blob):
            return "model"
        if "auth" in self._stderr_cats or AUTH_RE.search(blob):
            return "auth"
        if "missing" in self._stderr_cats or MISSING_RE.search(blob):
            return "missing"
        return None

    @staticmethod
    def _kind_message(kind: str) -> str:
        return {
            "quota": "usage limit reached",
            "model": "invalid model selection: model not available",
            "auth": "authentication required: not logged in",
            "missing": "agy: command not found",
        }.get(kind, "agent error")

    def _classify(self, exit_code: Optional[int]) -> tuple[str, Optional[str]]:
        status = self._status()
        if self.cancelled or status == "CANCELED":
            return "canceled", "cancelled"
        if status == "INTERRUPTED":
            return "interrupted", "interrupted"
        if ("service_disabled" in self._stderr_cats or
                (status == "ERROR" and SERVICE_DISABLED.search(_error_text(self.final.get("error"))))):
            return "service_disabled", "Gemini service disabled for this account"
        if self.permission_error:
            return "permission_settings", "permission settings not enforced: " + self.permission_error
        if self.model_error:
            return "model", "invalid model selection: " + self.model_error
        if self.session_error:
            return "error", "session verification failed: " + self.session_error
        if self._stream_error:
            return "error", "output stream error: " + self._stream_error
        if status == "SUCCESS":
            if isinstance(self.final, dict) and self._model and not self._init_seen:
                return "model", "invalid model selection: model_unverified"
            if self._early_terminal:
                kind = self._kind_from_blob()
                if kind:
                    return kind, self._kind_message(kind)
                return "error", "task delivery not confirmed: early_result"
            if self._expected_session and self.session_id != self._expected_session:
                return "error", "session verification failed: conversation_unverified"
            if self.is_denied():
                return "permission_denied", "tool permission denied: " + ", ".join(self.denied_list() or [])
            failure = self._delivery_failure()
            if failure:
                return "error", "task delivery not confirmed: " + failure
            if exit_code in (0, None):
                return "success", None
            kind = self._kind_from_blob()
            if kind:
                return kind, self._kind_message(kind)
            if exit_code == 127:
                return "missing", "agy: command not found"
            return "error", f"agy exited with code {exit_code}"
        kind = self._kind_from_blob()
        if kind:
            return kind, self._kind_message(kind)
        if self.is_denied():
            return "permission_denied", "tool permission denied: " + ", ".join(self.denied_list() or [])
        if exit_code == 127:
            return "missing", "agy: command not found"
        if self.final is None:
            if exit_code not in (0, None):
                return "error", f"agy exited with code {exit_code}"
            return "error", "agy produced no result"
        return "error", "agent reported an error"

    def final_result(self) -> dict:
        text = self._response_text() if self._text_allowed() else None
        safe = self._sanitize_text(text) if isinstance(text, str) else None
        subtype, error = self._classify(None)
        return {
            "test_evidence": self.evidence.report(self._text_allowed() and not self.session_error),
            "ok": subtype == "success",
            "final_text": safe if safe else None,
            "num_turns": self._num_turns(),
            "duration_ms": self._duration_ms(),
            "subtype": subtype,
            "denied": self.denied_list(),
            "error": error,
            "model": self.actual_model,
        }

    async def result(self) -> dict:
        try:
            res = await super().result()      # exits, drains both pumps, adds exit_code / native_session_id
        finally:
            await self._settle_input()        # no orphan stdin task after exit/cancel on the existing base
        exit_code = res.get("exit_code")
        subtype, error = self._classify(exit_code)
        if self._stream_error and subtype == "error":
            error = "output stream error: " + self._stream_error
        res["ok"] = subtype == "success" and exit_code == 0 and not self.cancelled
        res["subtype"] = subtype
        res["error"] = error
        res["final_text"] = (res.get("final_text") or None) if self._text_allowed() else None
        res["num_turns"] = self._num_turns()
        res["duration_ms"] = self._duration_ms()
        res["denied"] = self.denied_list()
        res["model"] = self.actual_model
        self.diagnostic = error or ""
        status = self._status() or "MISSING"
        if not self._final_emitted:
            self._final_emitted = True
            if subtype in ("quota", "auth", "model", "missing", "permission_denied", "permission_settings"):
                self._notice(subtype)
            await self._drain()
            summary = {"type": "gemini.result", "status": status, "ok": res["ok"], "subtype": subtype}
            if res.get("final_text"):
                summary["response"] = res["final_text"]
            if res["num_turns"] is not None:
                summary["num_turns"] = res["num_turns"]
            if res["duration_ms"] is not None:
                summary["duration_ms"] = res["duration_ms"]
            if res["denied"]:
                summary["denied"] = res["denied"]
            if error and not res["ok"]:
                summary["error"] = error
            if res.get("model"):
                summary["model"] = res["model"]
            await self.emit("stdout", summary)
            usage = turn_usage(self._last_usage_raw)
            if usage and not self._usage_emitted:
                self._usage_emitted = True
                await self.emit("stdout", {"type": "turn.completed", "usage": usage})
        self._stderr_buf = ""                 # internal classification buffer is not kept
        return res
