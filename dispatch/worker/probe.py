"""EXEC-HEALTH: can each executor on this machine actually take a task right now?

The machine heartbeat only says the worker process is up. Every PROBE_SECONDS the worker asks each agent
CLI for the shortest possible answer and reports, per adapter:
  health: ok | quota (usage limit reached) | auth (not signed in) | missing (command not found)
          | timeout | error
  health_reason: one short line (no keys, no account names; the server cleans it again)
  health_detail: with an `error`, the most useful line at up to 300 characters, cleaned the same way. For people
          only: which tasks are sent never depends on it
  quota: the agent's own rate-limit line when it printed one (the server reads remaining % from it)
A claude account at its limit answers at once without using anything; an account with quota left spends
one short turn. A running order may itself be stuck at startup, so it never suppresses a recheck.

the probe is the real task's own command. It is built by the adapter that runs tasks (same
program, same flags, same access, same default model: no --model of the probe's own, a gateway or API
account may not have that model) and it inherits the same environment as a task (API key, base URL /
gateway). Only one thing is added for claude: --max-turns 1, so the probe stays one turn.
Its access is the machine's own (common/trust.py): full on an internal machine, as for the orders of a project with the
default setting, and the sandbox only on a machine set to it. A sandbox that cannot start says nothing about the others.
Verdicts name a cause only when the agent said so in plain words:
  auth  : not logged in / please log in / invalid api key / 401
  quota : usage limit reached and the like, or a rejected rate-limit line
  model : the account may not use the model the CLI is set to (403 "no access to model", 400 "model is not
          supported", model_not_found): 模型不可用：<name>. The machine and the login are fine; the model
          setting of that one executor needs a look. Nothing here ever chooses a model.
  missing: the program, or the interpreter its script needs (env: node: No such file or directory)
Anything else that failed (a gateway's 400, a crash) is `error`: shown, and it does not stop tasks from being
sent unless a previous startup failure is still awaiting recovery.
Each result also says how the executor is signed in (account_type api / subscription, the gateway's host
name, the CLI's own apiKeySource word); never a key.

beside those windows each result says the plan the subscription is on: for codex the plan type its
own login declares (auth.json, or the id_token's chatgpt_plan_type claim decoded in memory) and, when the
short turn printed no window, the newest rate_limits of its own session records; for claude what its config
declares. A token is used inside this process only: never reported, logged or stored.
"""
from adapters.base import agent_env
import asyncio
import base64
import getpass
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

from common import check_text, config, trust
from common.executors import CLOUD_PLATFORMS, PROBE_AUTH, PROBE_EXIT, PROBE_MISSING, WAIT_TIMEOUT
from worker import probe_process

PROBE_TIMEOUT = 40
PROMPT = "Reply with the single word: ok"
# only the agent's own plain statements; a loose word ("oauth", "authenticate", "quota", "exceeded")
# in some other error must not stop a machine that works
QUOTA_RE = re.compile(r"usage limit|limit reached|hit your limit|out of (credits|usage)|insufficient_quota|"
                      r"quota exceeded|exceeded your (current )?quota|credit balance is too low", re.I)
AUTH_RE = re.compile(r"not logged in|please log ?in|invalid api key|(?<![\w.])401(?![\w.])|"
                     r"oauth (?:session|(?:access |refresh )?token) (?:has )?(?:been )?(?:expired|revoked)", re.I)


# the account cannot use the model the CLI asks for; the name is taken from the same sentence when it is there
MODEL_RE = re.compile(r"no access to (?:the )?model|model[^.\n]{0,80}(?:is )?not supported|model_not_found|"
                      r"model_not_in_accessible_catalog|model[^.\n]{0,80}does not exist|model[^.\n]{0,80}not found|"
                      r"not_found_error[^\n]{0,40}model|invalid model|unknown model", re.I)
MODEL_NAME_RES = (r"no access to (?:the )?model[ :`'\"]*([A-Za-z0-9][\w.:/-]*)",
                  r"The [`'\"]([^`'\"]{1,80})[`'\"] model",
                  r"Model metadata for [`'\"]([^`'\"]{1,80})[`'\"]",
                  r"model[ :`'\"]+([A-Za-z0-9][\w.:/-]*[\d-][\w.:/-]*)")
MISSING_RE = re.compile(r"env: ([\w.+-]+): No such file or directory|([\w.+-]+): command not found", re.I)


def model_name(blob: str) -> Optional[str]:
    for pat in MODEL_NAME_RES:
        m = re.search(pat, blob, re.I)
        if m:
            return m.group(1).strip(".,;:")[:60]
    return None


def codex_config(text: str) -> dict:
    """What decides where Codex sends its requests, from its config.toml: the top-level model_provider and
    openai_base_url, and each [model_providers.<id>] table's name / base_url / env_key. Read with tomllib where
    the Python has it; otherwise line by line (these keys are plain strings)."""
    try:
        import tomllib
        d = tomllib.loads(text)
        provs = {str(k): v for k, v in (d.get("model_providers") or {}).items() if isinstance(v, dict)}
        return {"model_provider": d.get("model_provider"), "openai_base_url": d.get("openai_base_url"),
                "providers": {k: {f: v.get(f) for f in ("name", "base_url", "env_key")} for k, v in provs.items()}}
    except ImportError:
        pass
    except Exception:
        return {}
    out: dict = {"providers": {}}
    table = ""
    for raw in text.splitlines():
        line = raw.strip()
        m = re.match(r"^\[+\s*([^\]]+?)\s*\]+$", line)
        if m:
            table = m.group(1).replace('"', "").replace("'", "")
            continue
        m = re.match(r"""^([A-Za-z0-9_-]+)\s*=\s*(["'])(.*?)\2""", line)
        if not m:
            continue
        key, val = m.group(1), m.group(3)
        if not table and key in ("model_provider", "openai_base_url"):
            out[key] = val
        elif table.startswith("model_providers.") and key in ("name", "base_url", "env_key"):
            out["providers"].setdefault(table.split(".", 1)[1], {})[key] = val
    return out


def _origin(url) -> Optional[str]:
    """scheme://host[:port] of a base URL: no user info, path or query ever leaves the machine."""
    from urllib.parse import urlsplit
    if not isinstance(url, str) or not url.strip():
        return None
    u = urlsplit(url.strip() if "//" in url else "//" + url.strip())
    host = (u.netloc or "").rsplit("@", 1)[-1]
    return f"{u.scheme or 'https'}://{host}" if host else None


# the plan a subscription is on. A declaration is read as a short id ("chatgpt_pro" -> "pro"); the
# server turns the id into the label /admin shows. Only a plain word is ever kept.
PLAN_ID_RE = re.compile(r"^[a-z0-9_]{1,20}$")


def plan_tier(value) -> Optional[str]:
    """A plan declaration as an id: 'ChatGPT_Pro', 'plus', 'max', 'chatgpt_team_plan' -> pro / plus / max / team.
    Anything that is not a plain word gives None."""
    if not isinstance(value, str):
        return None
    s = value.strip().lower().replace("-", "_").replace(" ", "_")
    for prefix in ("chatgpt_", "openai_", "claude_"):
        if s.startswith(prefix):
            s = s[len(prefix):]
    for suffix in ("_plan", "_tier", "_subscription"):
        if s.endswith(suffix):
            s = s[:-len(suffix)]
    return s if PLAN_ID_RE.match(s) else None


def _jwt_claims(token: str) -> dict:
    """A JWT's payload claims, decoded here and now. The token itself is never stored, returned or logged."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload.encode()))
        return claims if isinstance(claims, dict) else {}
    except (IndexError, ValueError, TypeError):
        return {}


def codex_plan(auth: dict) -> tuple[Optional[str], Optional[str]]:
    """(tier, where it was declared) from this machine's Codex login: a plain plan_type / plan field beside
    the login, or the chatgpt_plan_type claim of the id_token. Decoded in memory; never a token out."""
    if not isinstance(auth, dict):
        return None, None
    for key in ("plan_type", "planType", "plan"):
        tier = plan_tier(auth.get(key))
        if tier:
            return tier, "login"
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    claims = _jwt_claims(str(tokens.get("id_token") or ""))
    for key in ("https://api.openai.com/auth", "https://api.openai.com/auth.chatgpt_plan_type"):
        v = claims.get(key)
        if isinstance(v, dict):
            tier = plan_tier(v.get("chatgpt_plan_type") or v.get("plan_type"))
            if tier:
                return tier, "login"
        else:
            tier = plan_tier(v)
            if tier:
                return tier, "login"
    tier = plan_tier(claims.get("chatgpt_plan_type") or claims.get("plan_type"))
    return (tier, "login") if tier else (None, None)


def claude_plan(home: Path) -> tuple[Optional[str], Optional[str]]:
    """(tier, where it was declared) from claude's own config (~/.claude.json). The credential file is not
    read: only a plan word the config states, at its top level or on oauthAccount."""
    try:
        d = json.loads((Path(home) / ".claude.json").read_text())
    except (OSError, ValueError):
        return None, None
    if not isinstance(d, dict):
        return None, None
    oauth = d.get("oauthAccount") if isinstance(d.get("oauthAccount"), dict) else {}
    for src in (d, oauth):
        for key in ("subscriptionType", "planType", "plan"):
            tier = plan_tier(src.get(key))
            if tier:
                return tier, "login"
    return None, None


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


SESSION_BYTES = 256 * 1024   # only the end of a session record is read: the newest token_count is there
SESSION_FILES = 3            # and only the newest few files


def _rate_limits(obj, depth: int = 0) -> Optional[dict]:
    """The rate_limits object of a session event ("primary"/"secondary" windows), wherever it sits."""
    if depth > 6:
        return None
    if isinstance(obj, dict):
        rl = obj.get("rate_limits")
        if isinstance(rl, dict) and any(k in rl for k in ("primary", "secondary")):
            return rl
        for v in obj.values():
            got = _rate_limits(v, depth + 1)
            if got:
                return got
    elif isinstance(obj, list):
        for v in obj[:50]:
            got = _rate_limits(v, depth + 1)
            if got:
                return got
    return None


def codex_rate_limits(home: Path, files: int = SESSION_FILES) -> Optional[dict]:
    """The newest rate limits codex recorded on this machine: the last token_count event of the newest session
    files (<home>/sessions/**/*.jsonl). Returns {"rate_limits": {...}} — the same shape a task's own line has —
    or None. The session's text is never read out: only its rate_limits object."""
    base = Path(home) / "sessions"
    try:
        paths = [p for p in base.rglob("*.jsonl") if p.is_file()]
        paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for f in paths[:files]:
        try:
            with f.open("rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - SESSION_BYTES))
                text = fh.read().decode(errors="replace")
        except OSError:
            continue
        for raw in reversed(text.splitlines()):
            if "rate_limits" not in raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            rl = _rate_limits(obj)
            if rl:
                return {"rate_limits": rl}
    return None


def codex_account() -> dict:
    """How Codex on this machine is signed in, from what a task would run with:
      - ~/.codex/config.toml: the model_provider in use and its base_url (or openai_base_url / the environment's
        OPENAI_BASE_URL for the built-in provider). A base URL means requests go there: its host is reported and
        the server tells an official address from a relay by that host;
      - otherwise ~/.codex/auth.json: a ChatGPT login (tokens / auth_mode) or an API key;
      - otherwise an OPENAI_API_KEY in the environment (only whether it is set).
    Only kinds, a provider's name and a host name are read out: never a key or a token."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        conf = codex_config((home / "config.toml").read_text())
    except OSError:
        conf = {}
    if conf.get("model_provider") == "amazon-bedrock":
        return {"account_type": "api", "account_raw": CLOUD_PLATFORMS["BEDROCK"]}
    try:
        auth = json.loads((home / "auth.json").read_text())
    except (OSError, ValueError):
        auth = None
    auth = auth if isinstance(auth, dict) else {}
    provider = str(conf.get("model_provider") or "openai")
    prov = (conf.get("providers") or {}).get(provider) or {}
    base = prov.get("base_url") or (provider == "openai" and (os.environ.get("OPENAI_BASE_URL") or conf.get("openai_base_url"))) or None
    out: dict = {}
    if _origin(base):
        env_key = prov.get("env_key") if isinstance(prov.get("env_key"), str) else ("OPENAI_API_KEY" if provider == "openai" else None)
        has_key = bool(env_key and os.environ.get(env_key)) or bool(auth.get("OPENAI_API_KEY"))
        name = prov.get("name") if isinstance(prov.get("name"), str) and prov.get("name") else provider
        out = {"base_host": _origin(base),
               "account_raw": f"API（provider: {str(name)[:40]}；Key {'已配置' if has_key else '未见'}）"}
    elif auth.get("tokens") or str(auth.get("auth_mode") or "").lower() in ("chatgpt", "chatgptauthtokens"):
        out = {"account_type": "subscription", "account_raw": "ChatGPT 账号登录"}
        tier, where = codex_plan(auth)          # the plan this login is on (never the token)
        if tier:
            out |= {"plan_tier": tier, "plan_from": where}
    elif auth.get("OPENAI_API_KEY") or str(auth.get("auth_mode") or "").lower() == "apikey":
        out = {"account_type": "api", "account_raw": "API Key（auth.json）"}
    elif os.environ.get("OPENAI_API_KEY"):
        out = {"account_type": "api", "account_raw": "API Key（环境变量 OPENAI_API_KEY）"}
    return out


def account_info(adapter: str, api_key_source: Optional[str] = None) -> dict:
    """How this executor is signed in, from what a task would see: the environment, the CLI's own settings
    file, the CLI's word for where its key comes from. Only kinds and host names are read, never a secret."""
    out: dict = {}
    if adapter == "claude_code":
        try:
            home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
            conf = json.loads((home / "settings.json").read_text())
        except (OSError, ValueError):
            conf = {}
        settings = conf.get("env") if isinstance(conf, dict) else None
        settings = settings if isinstance(settings, dict) else {}
        for name, platform in CLOUD_PLATFORMS.items():
            flag = "CLAUDE_CODE_USE_" + name
            if str(os.environ.get(flag, settings.get(flag))).strip().lower() in ("1", "true", "yes", "on"):
                return {"exec_mode": "cli", "account_type": "api", "account_raw": platform}
        env = {k: os.environ.get(k) or settings.get(k)
               for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        helper = isinstance(conf, dict) and bool(conf.get("apiKeyHelper"))
        src = (api_key_source or "").strip()
        keyed = bool(env["ANTHROPIC_API_KEY"] or env["ANTHROPIC_AUTH_TOKEN"] or helper or (src and src.lower() != "none"))
        if env["ANTHROPIC_BASE_URL"]:
            out["base_host"] = env["ANTHROPIC_BASE_URL"]      # the server keeps the host name only
        if keyed or env["ANTHROPIC_BASE_URL"]:
            if not env["ANTHROPIC_BASE_URL"]:
                out["account_type"] = "api"
            out["account_raw"] = "API" + (f"（apiKeySource: {src}）" if src else "")
        elif src:                                              # the CLI answered and has no key: a subscription login
            out |= {"account_type": "subscription", "account_raw": "订阅登录（apiKeySource: none）"}
        if out.get("account_type") == "subscription":          # the plan its own config declares
            tier, where = claude_plan(Path.home())
            if tier:
                out |= {"plan_tier": tier, "plan_from": where}
    elif adapter == "codex":
        out = codex_account()
    if out:
        out["exec_mode"] = "cli"
    return out


class CloudLoginRequired(Exception):
    def __init__(self, adapter):
        super().__init__(f"No active local subscription login for {adapter} on this cloud worker")


def cloud_report_ready(worker, adapter):
    report = getattr(worker, "last_probe", {}).get(adapter) or {}
    return (report.get("health") == "ok" and report.get("account_type") == "subscription"
            and not report.get("base_host"))


async def cloud_ready(worker, adapter):
    return cloud_report_ready(worker, adapter) and await asyncio.to_thread(cloud_login, adapter)


def cloud_login(adapter: str) -> bool:
    """Check the Linux CLI's own login again at handoff. Never fall back to a key or a relay."""
    try:
        if adapter == "codex":
            home = codex_home()
            settings = home / "config.toml"
            conf = codex_config(settings.read_text()) if settings.exists() else {}
            if (conf.get("model_provider") not in (None, "openai") or conf.get("openai_base_url")
                    or "openai" in conf.get("providers", {}) or os.environ.get("OPENAI_BASE_URL")
                    or os.environ.get("OPENAI_API_KEY") or os.environ.get("CODEX_API_KEY")):
                return False
            auth = json.loads((home / "auth.json").read_text())
            token = (auth.get("tokens") or {}).get("access_token")
            if auth.get("OPENAI_API_KEY") or auth.get("auth_mode") not in (None, "chatgpt"):
                return False
        elif adapter == "claude_code":
            if account_info(adapter) or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
                return False
            home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
            auth = json.loads((home / ".credentials.json").read_text())
            token = (auth.get("claudeAiOauth") or {}).get("accessToken")
        else:
            return False
        return isinstance(token, str) and bool(token.strip())
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def command(adapter: str, workdir: str = ".") -> Optional[list]:
    """The command a real task of this adapter runs (built by the adapter itself), for one short turn."""
    if adapter == "gemini":  # never send the generic inference prompt
        return None
    from adapters import ADAPTERS
    cls = ADAPTERS.get(adapter)
    if cls is None or not hasattr(cls, "command"):
        return None
    task = cls(None)
    task.trusted = trust.machine_mode() == trust.INTERNAL
    cmd = task.command(workdir, None)
    if adapter == "claude_code":
        cmd += ["--max-turns", "1"]
    return cmd


ACCOUNT_LIMIT_RE = re.compile(r"hit your (?:account|usage|weekly|daily|monthly|subscription|plan|session|spending|rate|[0-9]+-hour) limit\b", re.I)


def model_limit(text: str, current: Optional[str] = None) -> Optional[dict]:
    match = re.search(r"hit your ([a-z0-9][\w.-]{0,63}) limit\b", text, re.I)
    name = match[1].lower() if match else None
    if ACCOUNT_LIMIT_RE.search(text):
        return None
    if not name and not re.search(r"switch to another model", text, re.I):
        return None
    reset = re.search(r"\bresets\s+([^\n·.]{1,80})", text, re.I)
    return {"model": name or current or "default", "resets_at": reset[1].strip() if reset else None}


def candidates(limit: dict, allowed: Optional[list] = None) -> list[str]:
    """allowed: the lease's own choice (model_policy) instead of this machine's list."""
    name = limit["model"].lower()
    configured = config.get("AGENT_RUNTIME_CLAUDE_FALLBACK_MODELS") or "opus,sonnet"
    models = (m.strip().lower() for m in (configured.split(",") if allowed is None else allowed))
    return [m for m in dict.fromkeys(models) if re.fullmatch(r"[a-z0-9][\w.-]{0,63}", m)
            and m != name and not name.startswith("claude-" + m + "-")
            and not m.startswith("claude-" + name + "-")]


def classify(adapter: str, lines: list, stderr: str, code: Optional[int]) -> dict:
    """Decide health from what the CLI printed. Pure function (tested without any agent installed)."""
    quota_line, texts, ok, key_source, answered = None, [], False, None, False
    said = []   # the same as texts, whole: a shortened JSON event cannot be read any more
    rejected = False
    current = None
    for raw in lines:
        try:
            o = json.loads(raw)
        except ValueError:
            texts.append(raw)
            said.append(raw)
            continue
        if not isinstance(o, dict):
            continue
        t = o.get("type")
        answered = True
        if t == "system" and isinstance(o.get("model"), str):
            current = o["model"]
        if t == "system" and "apiKeySource" in o:
            key_source = str(o.get("apiKeySource"))[:40]
        if t == "item.completed" and isinstance(o.get("item"), dict) and o["item"].get("type") == "error":
            texts.append(str(o["item"].get("message") or "")[:400])
            said.append(str(o["item"].get("message") or ""))
        if t == "rate_limit_event":
            quota_line = o
            info = o.get("rate_limit_info") or {}
            if str(info.get("status", "")).lower() == "rejected":
                rejected = True
        elif t == "result":  # claude
            texts.append(str(o.get("result") or ""))
            said.append(texts[-1])
            ok = not o.get("is_error") and o.get("subtype") in (None, "success", "error_max_turns")
        elif t in ("turn.completed",) or (isinstance(o.get("msg"), dict) and o["msg"].get("type") == "task_complete"):
            ok = True  # codex
        elif t in ("error", "turn.failed") or (isinstance(o.get("msg"), dict) and "error" in str(o["msg"].get("type"))):
            texts.append(json.dumps(o, ensure_ascii=False)[:400])
            said.append(raw)
        if isinstance(o.get("rate_limits"), dict) or (isinstance(o.get("msg"), dict) and "rate_limits" in json.dumps(o)):
            quota_line = o
    blob = " ".join(texts + [stderr or ""])
    out = account_info(adapter, key_source) if answered else {}
    if adapter == "claude_code" and (rejected or not ok or code != 0):
        limit = model_limit(blob, current)
        if limit:
            return {**out, "health": "error", "health_reason": "模型限额用完", "model_limited": limit}
    if quota_line:
        out["quota"] = quota_line
    if rejected:
        return {**out, "health": "quota", "health_reason": "额度用尽"}
    if ok and code == 0:
        return {**out, "health": "ok", "health_reason": None}
    if QUOTA_RE.search(blob) or (adapter == "claude_code" and ACCOUNT_LIMIT_RE.search(blob)):
        return {**out, "health": "quota", "health_reason": "额度用尽"}
    if MODEL_RE.search(blob):   # before auth: "Failed to authenticate ... 403 ... no access to model" is about the model
        name = model_name(blob)
        return {**out, "health": "model", "health_reason": "模型不可用" + (f"：{name}" if name else "") +
                "（检查该执行器的模型配置）"}
    if AUTH_RE.search(blob):
        return {**out, "health": "auth", "health_reason": PROBE_AUTH}
    miss = MISSING_RE.search(stderr or "")
    if miss or code == 127:
        return {"health": "missing", "health_reason": PROBE_MISSING.format((miss.group(1) or miss.group(2)) if miss else "")}
    line = next((s.strip() for s in reversed((stderr or "").splitlines() + texts) if s.strip()), "")
    out |= {"health": "error", "health_reason": private(line, check_text.SHORT) or PROBE_EXIT.format(code)}
    if detail := private(check_text.best(adapter, said + (stderr or "").splitlines())):
        out["health_detail"] = detail
    return out


def private(text: str, limit: int = check_text.LIMIT) -> Optional[str]:
    """Cleaned with what only this machine knows: whose it is and where they live."""
    try:
        user = getpass.getuser()
    except (KeyError, OSError, ImportError):
        user = ""
    return check_text.clean(text, limit, home=os.path.expanduser("~"), user=user)


async def probe(adapter: str) -> Optional[dict]:
    if adapter == "gemini":
        from worker import gemini
        return await asyncio.to_thread(gemini.check)
    first = await _probe_once(adapter)
    if not first or not first.get("model_limited"):
        return first
    limit = first["model_limited"]
    uncertain = None
    choices = candidates(limit)
    if not choices:
        return first
    for model in choices:
        result = await _probe_once(adapter, model)
        if not result:
            return None
        if result.get("model_limited") or result["health"] == "model":
            continue
        if result["health"] == "ok":
            return {**result, "model_limited": limit, "active_model": model}
        if result["health"] in ("quota", "auth", "missing"):
            return result
        uncertain = result
    if uncertain:
        return {**uncertain, "model_limited": limit}
    return {**first, "health": "quota", "health_reason": "候选模型均被拒绝"}


async def _probe_once(adapter: str, model=None) -> Optional[dict]:
    # The CLI is only part of a probe. Creating its cwd, reading settings and
    # inspecting the last local session can themselves block on the same disk.
    # Count interpreter imports, cwd creation and command construction against
    # the same deadline so the wrapper has time to reap a stalled CLI itself.
    deadline = time.monotonic() + PROBE_TIMEOUT
    args = [adapter, model or "", str(PROBE_TIMEOUT), str(deadline)]
    result = await probe_process.run(adapter, "worker.probe", args, PROBE_TIMEOUT)
    if result and result.get("health") == "timeout":
        result.pop("volume", None)
        if result.pop("output_seen", False):
            return {"health": "error", "health_reason": WAIT_TIMEOUT}
    return result


async def _run_cli(adapter, model, timeout, deadline):
    from worker.deep_cleanup import record_temp
    root = config.get("AGENT_RUNTIME_WORK_ROOT")
    work = tempfile.mkdtemp(prefix="tmp-ar-probe-", dir=root or None)
    fd = None
    if root:
        try:
            fd = record_temp(Path(work))
        except OSError:
            pass
    try:
        cmd = command(adapter, work)
        if cmd and model:
            cmd += ["--model", model]
        if not cmd:
            return None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=work, env=agent_env(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, limit=4 * 1024 * 1024)
        except FileNotFoundError:
            return {"health": "missing", "health_reason": PROBE_MISSING.format(os.path.basename(cmd[0]))}
        output_seen = False

        async def read(stream):
            nonlocal output_seen
            first = await stream.read(1)
            if first and not output_seen:
                output_seen = True
                print('{"output_seen": true}', flush=True)
            return first + await stream.read()

        proc.stdin.write(PROMPT.encode())
        proc.stdin.close()
        try:
            # Allow the wrapper a moment to clean up the temp directory. The
            # outer deadline still applies to the whole group, including wait.
            budget = deadline - time.monotonic() - min(2, timeout / 4)
            out, err, _ = await asyncio.wait_for(
                asyncio.gather(read(proc.stdout), read(proc.stderr), proc.wait()), max(0.01, budget))
        except asyncio.TimeoutError:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            return {"health": "timeout", "health_reason": f"{timeout:g} 秒无响应", "output_seen": output_seen}
        lines = [s for s in out.decode(errors="replace").splitlines() if s.strip()]
        result = classify(adapter, lines, err.decode(errors="replace")[-2000:], proc.returncode)
        # codex's own last session may know both windows when this short turn printed none
        if adapter == "codex" and not result.get("quota"):
            q = codex_rate_limits(codex_home())
            if q:
                result = {**result, "quota": q}
        return result
    finally:
        if fd is not None:
            os.close(fd)
        shutil.rmtree(work, ignore_errors=True)
        root = config.get("AGENT_RUNTIME_WORK_ROOT")      # what the adapter keeps beside a task dir, by its name
        if root:
            for f in Path(root, ".ar-meta").glob(os.path.basename(work) + ".*"):
                f.unlink(missing_ok=True)

if __name__ == "__main__":
    print(json.dumps({"result": asyncio.run(_run_cli(sys.argv[1], sys.argv[2], float(sys.argv[3]), float(sys.argv[4])))}))
