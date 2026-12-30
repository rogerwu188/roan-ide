"""Build a private CLI configuration without editing the operator's login or project files."""
import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing, suppress
from pathlib import Path

from common import exec_model_report, session_usage

FEATURE = "model_gateway_v1"
RETURN = "gateway_return_v1"


def _home(adapter, task, root):
    scope = [task.get("project"), task.get("session_key") or task["id"], adapter.name]
    return Path(root) / ".ar-meta" / "gateway" / hashlib.sha256(str(scope).encode()).hexdigest()


def _sessions(adapter):
    """(the machine's own home of this CLI, how to find one conversation in a home)."""
    if adapter.name == "claude_code":
        return session_usage.claude_home(), session_usage.find_claude
    if adapter.name == "codex":
        return exec_model_report.codex_home(), session_usage.find_codex
    raise ValueError("Unsupported gateway executor")


def take_back(adapter, task, root, resume):
    """The channel is out of money and the machine's own account goes on: bring that one conversation home.
    Returns the id to resume, or None when it cannot be continued (then the order starts a new conversation)."""
    own, _ = _sessions(adapter)
    return _carry(adapter, resume, _home(adapter, task, root), own, _provider(own))


def _carry(adapter, resume, source, target_home, provider):
    """Copy one conversation to the other side of the subscription boundary, unless the copy there is as new."""
    find = _sessions(adapter)[1]
    record, there = find(resume, source), find(resume, target_home)
    if record and (record.is_symlink() or not record.resolve().is_relative_to(source.resolve())):
        record = None
    if there and (not record or there.stat().st_mtime >= record.stat().st_mtime):
        if adapter.name != "codex" or _named(there) in (None, provider):
            return resume
        record = there     # brought here by a worker that did not change the name yet (before 0.5.62)
    if not record:
        return None
    raw = record.read_bytes()
    if adapter.name == "codex" and (raw := _portable(raw, provider)) is None:
        return None
    target = there or target_home / record.relative_to(source)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.is_symlink() or not target.resolve().is_relative_to(target_home.resolve()):
        return None
    part = target.with_name(target.name + ".part")
    part.unlink(missing_ok=True)
    with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(raw)
    os.replace(part, target)
    return resume


GATEWAY = "sampleproject_gateway"   # adapters/codex.py


def _provider(home):
    """The model provider the machine's own Codex uses. Only this one name is read from its settings."""
    try:
        text = (home / "config.toml").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "openai"
    top = re.split(r"(?m)^\s*\[", text)[0]
    found = re.search(r"""(?m)^\s*model_provider\s*=\s*["']([\w.-]{1,80})["']""", top)
    return found[1] if found else "openai"


def _named(record):
    """The provider's name in a Codex record."""
    with suppress(OSError, ValueError, AttributeError), record.open("rb") as rows:
        for line, _ in zip(rows, range(5)):
            row = json.loads(line)
            if row.get("type") == "session_meta":
                return row["payload"].get("model_provider")


def _index(home, conversation, provider):
    """Codex also keeps a list of its conversations beside the records and believes that one: a wrong name in it stays
    although the record is right. Only for the private home of a channel, never for the machine's own."""
    for path in home.glob("state_*.sqlite"):
        with suppress(sqlite3.Error), closing(sqlite3.connect(path, timeout=5)) as db, db:
            db.execute("UPDATE threads SET model_provider=? WHERE id=? AND model_provider<>?",
                       (provider, conversation, provider))


def _portable(raw, provider):
    """A Codex record another account can go on with. Codex refuses to resume under another provider than the one
    recorded, so that name is changed. Reasoning is encrypted for one account and left out; everything said and done
    stays. None: part of the conversation itself exists only encrypted (a compaction)."""
    def readable(items):
        return [x for x in items if not (isinstance(x, dict) and x.get("type") == "reasoning" and x.get("encrypted_content"))]

    def sealed(items):
        return any(isinstance(x, dict) and x.get("encrypted_content") for x in items)
    out, known = [], False
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            out.append(line)   # half a line from a killed run: Codex passes over it, and so does this
            continue
        known = True
        body = row.get("payload") if isinstance(row, dict) else None
        if isinstance(body, dict):
            if row.get("type") == "response_item":
                if not readable([body]):
                    continue
                if sealed([body]):
                    return None
            history = body.get("replacement_history")
            if row.get("type") == "compacted" and isinstance(history, list):
                body["replacement_history"] = readable(history)
                if sealed(body["replacement_history"]):
                    return None
            if row.get("type") == "session_meta" and "model_provider" in body:
                body["model_provider"] = provider
            settings = body.get("thread_settings")
            if isinstance(settings, dict) and "model_provider_id" in settings:
                settings["model_provider_id"] = provider
        if isinstance(row, dict) and "ordinal" in row:
            row["ordinal"] = len(out)
        out.append(json.dumps(row, ensure_ascii=False).encode())
    return b"\n".join(out) + b"\n" if known else raw   # nothing readable: hand it over as it is


def configure(adapter, task, server_url, root, resume):
    grant = task[FEATURE]
    # No URL supplied by a Host header or by a task. Use the worker's trusted origin.
    path = grant["base_url"]
    if not path.startswith("/w/model/"):
        raise ValueError("Invalid gateway path")
    adapter.gateway_url = server_url.rstrip("/") + path
    home = _home(adapter, task, root)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = adapter.extra_env
    if adapter.name == "claude_code":
        env.update(ANTHROPIC_BASE_URL=adapter.gateway_url, ANTHROPIC_AUTH_TOKEN=grant["token"],
                   CLAUDE_CONFIG_DIR=str(home), CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                   DISABLE_AUTOUPDATER="1")
    elif adapter.name == "codex":
        env.update(CODEX_HOME=str(home), sampleproject_MODEL_TOKEN=grant["token"])
    else:
        raise ValueError("Unsupported gateway executor")
    if resume:
        # Bring just the selected conversation across the subscription boundary.
        found = _carry(adapter, resume, _sessions(adapter)[0], home, GATEWAY)
        if found and adapter.name == "codex":
            _index(home, resume, GATEWAY)
        # A subscription rejection before the first turn can leave no transcript.
        return resume if found or not task.get("gateway_resume") else None
    return None


def environment(env, extra):
    # These variables can select another provider, load a local login or inject
    # extra auth headers. Never mutate the long-lived worker's environment.
    clean = {k: v for k, v in env.items() if not k.startswith(
        ("ANTHROPIC_", "CLAUDE_", "OPENAI_", "CODEX_", "AWS_", "AZURE_OPENAI_"))}
    clean.update({k: v for k, v in extra.items() if k in (
        "CODEX_HOME", "sampleproject_MODEL_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")})
    return clean
