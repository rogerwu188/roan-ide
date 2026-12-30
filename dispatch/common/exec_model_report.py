"""执行模型上报 (exec_model_v1): requested and actual model / reasoning effort of one executor run.

Worker side, from the executor's own records only:
  claude_code  requested: the --model the worker passed (None = the CLI's own config default)
               actual:    model of the stream-json {"type": "system", "subtype": "init"} event
  codex        requested: the --model / model_reasoning_effort the worker passed (None = config default)
               actual:    the last turn_context (payload.model, payload.effort) in this session's rollout
                          file $CODEX_HOME/sessions/YYYY/MM/DD/rollout-*-<thread id>.jsonl

Wire shape (worker -> server, top level `exec_model_report` of /events and /complete):
  {"version": 1, "adapter": "claude_code" | "codex",
   "requested": {"model": str | None, "reasoning_effort": str | None},
   "reported":  {"source": "system.init" | "rollout.turn_context", "model": str, "reasoning_effort": str} | None}
Only these keys survive `read`; prompts, paths, ids and free text never travel.
"""
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

FEATURE = "exec_model_v1"
VERSION = 1
ADAPTERS = ("claude_code", "codex")
SOURCES = {"claude_code": "system.init", "codex": "rollout.turn_context"}
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "ultra", "max", "persistent")

DEFAULT_TEXT = "默认(config)"
LEGACY_TEXT = "执行器版本过旧，升级后上报"
UNREPORTED_TEXT = "未上报"
PENDING_TEXT = "待分配"
NOT_PROVIDED_TEXT = "CLI 不提供"

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,79}")
_THREAD = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{7,63}")
ROLLOUT_MAX_BYTES = 64 * 1024 * 1024   # never read an unbounded file


def clean_model(value) -> Optional[str]:
    if (isinstance(value, str) and _MODEL.fullmatch(value) and value != "<synthetic>"
            and not value.lower().startswith(("sk-", "sk_", "ghp_", "github_pat_"))):
        return value
    return None


def clean_effort(value) -> Optional[str]:
    return value if isinstance(value, str) and value in EFFORTS else None


# -- worker: Claude Code ------------------------------------------------------------------------------

def claude_init_model(obj) -> Optional[str]:
    """The model of a stream-json system/init event, or None for any other line."""
    if isinstance(obj, dict) and obj.get("type") == "system" and obj.get("subtype") == "init":
        return clean_model(obj.get("model"))
    return None


# -- worker: Codex rollout ---------------------------------------------------------------------------

def codex_home(env: Optional[dict] = None) -> Path:
    env = env or {}
    home = env.get("CODEX_HOME") or os.environ.get("CODEX_HOME")
    if home:
        return Path(home).expanduser()
    return Path(env.get("HOME") or Path.home()).expanduser() / ".codex"


def turn_context(obj) -> Optional[dict]:
    """{"model", "reasoning_effort"} of one rollout line, if it is a turn_context record."""
    if not isinstance(obj, dict):
        return None
    if obj.get("type") == "turn_context" and isinstance(obj.get("payload"), dict):
        payload = obj["payload"]
    elif obj.get("record_type") == "turn_context" and isinstance(obj.get("payload"), dict):
        payload = obj["payload"]
    else:
        return None
    out = {}
    if model := clean_model(payload.get("model")):
        out["model"] = model
    effort = payload.get("effort")
    if effort is None:
        effort = payload.get("reasoning_effort")
    if effort := clean_effort(effort):
        out["reasoning_effort"] = effort
    return out or None


def find_rollout(thread_id, home: Path) -> Optional[Path]:
    """This session's rollout file; None when the id is not a plain thread id or nothing matches."""
    if not isinstance(thread_id, str) or not _THREAD.fullmatch(thread_id):
        return None
    sessions = home / "sessions"
    try:
        found = [p for p in sessions.glob(f"*/*/*/rollout-*-{thread_id}.jsonl") if p.is_file()]
    except OSError:
        return None
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def _after(obj, since: Optional[str]) -> bool:
    """A record stamped before this run's launch belongs to an earlier run of a resumed session."""
    stamp = obj.get("timestamp") if isinstance(obj, dict) else None
    if since is None or not isinstance(stamp, str):
        return True
    try:
        return (datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc)
                >= datetime.fromisoformat(since.replace("Z", "+00:00")).astimezone(timezone.utc))
    except ValueError:
        return True


def rollout_turn_context(path: Optional[Path], since: Optional[str] = None) -> Optional[dict]:
    """The last turn_context of a rollout file (a resumed session appends; the newest turn wins).
    since (UTC ISO): ignore turn_context records stamped before this run was launched."""
    if path is None:
        return None
    latest = None
    try:
        if path.stat().st_size > ROLLOUT_MAX_BYTES:
            with path.open("rb") as f:
                f.seek(-ROLLOUT_MAX_BYTES, os.SEEK_END)
                data = f.read()
            lines = data.split(b"\n")[1:]
        else:
            lines = path.read_bytes().split(b"\n")
    except OSError:
        return None
    for raw in lines:
        if b"turn_context" not in raw:
            continue
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if (ctx := turn_context(obj)) and _after(obj, since):
            latest = ctx
    return latest


# -- wire -------------------------------------------------------------------------------------------

def build(adapter: str, requested_model=None, requested_effort=None, actual: Optional[dict] = None) -> dict:
    report = {"version": VERSION, "adapter": adapter,
              "requested": {"model": clean_model(requested_model), "reasoning_effort": clean_effort(requested_effort)},
              "reported": None}
    if actual:
        fact = {"source": SOURCES[adapter]}
        if model := clean_model(actual.get("model")):
            fact["model"] = model
        if effort := clean_effort(actual.get("reasoning_effort")):
            fact["reasoning_effort"] = effort
        if len(fact) > 1:
            report["reported"] = fact
    return report


def read(raw, adapter) -> Optional[dict]:
    """Server-side re-projection of a worker report. Anything unexpected is dropped, never partially kept."""
    if (not isinstance(raw, dict) or raw.get("version") != VERSION or adapter not in ADAPTERS
            or raw.get("adapter") != adapter or raw.keys() - {"version", "adapter", "requested", "reported"}):
        return None
    requested = raw.get("requested")
    if not isinstance(requested, dict) or requested.keys() - {"model", "reasoning_effort"}:
        return None
    model, effort = requested.get("model"), requested.get("reasoning_effort")
    if (model is not None and not clean_model(model)) or (effort is not None and not clean_effort(effort)):
        return None
    out = {"requested": {"model": model, "reasoning_effort": effort}, "reported": None}
    fact = raw.get("reported")
    if fact is not None:
        if (not isinstance(fact, dict) or fact.get("source") != SOURCES[adapter]
                or fact.keys() - {"source", "model", "reasoning_effort"}):
            return None
        clean = {"source": fact["source"]}
        if "model" in fact:
            if not clean_model(fact["model"]):
                return None
            clean["model"] = fact["model"]
        if "reasoning_effort" in fact:
            if not clean_effort(fact["reasoning_effort"]):
                return None
            clean["reasoning_effort"] = fact["reasoning_effort"]
        out["reported"] = clean if len(clean) > 1 else None
    return out
