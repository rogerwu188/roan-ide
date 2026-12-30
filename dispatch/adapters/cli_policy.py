"""an earlier change (worker side): keep the CLI's own subagents and background calls inside the range of the task's lease.

lease["model_policy"] = {allowed_models, default_model, backup_model, small_model (Claude), allowed_efforts (Codex)}. An
older server sends none: the CLI starts as before. What each version can be held to is written in docs/model-policy.md;
whatever a CLI cannot be told is left to the model gateway and to the server's comparison with the reported models.
"""
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Optional

from common import config, exec_model_report

try:
    import tomllib
except ImportError:   # workers run on Python 3.10 too
    tomllib = None

FEATURE = "model_policy_v1"
FIELD = "model_policy"
CODEX_FROM = (0, 174)      # older ones were not checked: an unknown agents.* key can stop them from starting
CATALOG_TTL_S = 3600
CLOSED = "sampleproject-closed"    # an empty model list stops codex from starting
# For models from gpt-5.6 on, codex keeps the tools in an input item and says so in a header of its own. A relay or an
# Azure resource which does not know that form drops them: the order "succeeds" without one command having run
# (openai/codex #31875, #37380). Over a channel codex therefore speaks the published Responses API.
PUBLISHED = {"use_responses_lite": False, "multi_agent_version": "v1", "experimental_supported_tools": []}
_CATALOGS: dict = {}       # binary -> (time, models)


class ShellDisabled(Exception):
    """Positive evidence before the CLI receives the prompt. An unknown capability is not a refusal."""


def of(task: dict) -> Optional[dict]:
    raw = task.get(FIELD)
    if not isinstance(raw, dict) or not isinstance(raw.get("allowed_models"), list):
        return None
    allowed = [m for m in raw["allowed_models"] if isinstance(m, str) and m]
    if not allowed:
        return None
    names = {k: raw[k] if raw.get(k) in allowed else None for k in ("default_model", "backup_model", "small_model")}
    return names | {"allowed_models": allowed,
                    "allowed_efforts": [e for e in raw.get("allowed_efforts") or [] if isinstance(e, str)]}


# ---- Claude Code: the settings file of the task

def claude_settings(policy: dict, main: Optional[str]) -> dict:
    """availableModels holds the main model, the Agent tool's model argument and agent files. The env block pins what
    the aliases stand for; it wins over the machine's own settings."""
    allowed = policy["allowed_models"]
    main = main or policy["default_model"] or allowed[0]
    small = policy["small_model"] or main

    def family(name):
        found = [m for m in allowed if m.startswith(f"claude-{name}-")]
        return main if main in found or not found else found[0]

    env = {f"ANTHROPIC_DEFAULT_{name.upper()}_MODEL": family(name) for name in ("opus", "sonnet", "fable")}
    return {"availableModels": list(dict.fromkeys([main, *allowed])),
            "env": env | {"ANTHROPIC_DEFAULT_HAIKU_MODEL": small, "ANTHROPIC_SMALL_FAST_MODEL": small,
                          "CLAUDE_CODE_SUBAGENT_MODEL": main}}


# ---- Codex: a model list of its own and -c overrides

def _run(binary, *args) -> str:
    from adapters.base import agent_env
    return subprocess.run([binary, *args], capture_output=True, text=True, timeout=30, env=agent_env(),
                          stdin=subprocess.DEVNULL).stdout


def codex_catalog(binary: str) -> Optional[list]:
    """The CLI's own model list. None: this version cannot be limited (or did not answer)."""
    at, models = _CATALOGS.get(binary, (0, None))
    if models and time.monotonic() - at < CATALOG_TTL_S:
        return models
    try:
        version = re.search(r"(\d+)\.(\d+)", _run(binary, "--version"))
        if not version or (int(version[1]), int(version[2])) < CODEX_FROM:
            return None
        models = json.loads(_run(binary, "debug", "models"))["models"]
        if not models or not all(isinstance(m, dict) and isinstance(m.get("slug"), str) for m in models):
            return None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    _CATALOGS[binary] = (time.monotonic(), models)
    return models


def limited(models: list, policy: dict) -> list:
    # ultra is sent to the model as xhigh / max: without those rows the CLI would quietly run it on high
    efforts = {*policy["allowed_efforts"], *(("xhigh", "max") if "ultra" in policy["allowed_efforts"] else ())}
    out = []
    for m in models:
        if m["slug"] not in policy["allowed_models"]:
            continue
        levels = [x for x in m.get("supported_reasoning_levels") or []
                  if isinstance(x, dict) and x.get("effort") in efforts]
        if levels:
            m = m | {"supported_reasoning_levels": levels}
            if m.get("default_reasoning_level") not in [x["effort"] for x in levels]:
                m["default_reasoning_level"] = levels[0]["effort"]
        out.append(m)
    return out or [models[0] | {"slug": CLOSED, "display_name": CLOSED, "visibility": "hide"}]


def _tables(text: str) -> dict:
    """Without tomllib: the string values of plain tables and an explicit shell opt-out."""
    top: dict = {}
    table = top
    for raw in text.splitlines():
        line = raw.strip()
        if head := re.match(r"\[\s*([^\[\]]+?)\s*\]\s*(?:#.*)?$", line):
            table = top
            for quoted, single, bare in re.findall(r"""\"([^"]*)\"|'([^']*)'|([\w-]+)""", head[1]):
                below = table.setdefault(quoted or single or bare, {})
                table = below if isinstance(below, dict) else {}
        elif pair := re.match(r"""["']?([\w-]+)["']?\s*=\s*(["'])(.*?)\2""", line):
            table.setdefault(pair[1], pair[3])
        elif re.fullmatch(r"shell_tool\s*=\s*false\s*(?:#.*)?", line):
            table["shell_tool"] = False
        elif table is top and re.fullmatch(r"features\.shell_tool\s*=\s*false\s*(?:#.*)?", line):
            top["features"] = {"shell_tool": False}
    return top


def _toml(path: Path) -> dict:
    try:
        text = path.read_text()
        return tomllib.loads(text) if tomllib else _tables(text)
    except (OSError, ValueError):
        return {}


def pinned_outside(roots: list, allowed: list) -> bool:
    """A codex agent file with its own `model` is not checked against the model list (0.174): is there one outside?"""
    files = []
    for root in roots:
        files += sorted((root / "agents").glob("**/*.toml"))
        agents = _toml(root / "config.toml").get("agents")
        for item in agents.values() if isinstance(agents, dict) else ():
            if isinstance(item, dict) and isinstance(item.get("config_file"), str):
                files.append(root / Path(item["config_file"]).expanduser())
    names = [_toml(f).get("model") for f in files]
    return any(isinstance(n, str) and n not in allowed for n in names)


def published(models: list) -> list:
    return [m | {k: v for k, v in PUBLISHED.items() if k in m} for m in models]


def codex_args(policy: Optional[dict], model: Optional[str], effort: Optional[str], workdir: str, home: Path,
               target: Path, channel: bool = False, *, requires_commands: bool = False) -> list:
    """Blocking: reads the CLI's list and writes the limited one to target. channel: the order runs over an API."""
    selected = model
    if requires_commands:
        settings = _toml(home / "config.toml")
        features = settings.get("features")
        if isinstance(features, dict) and features.get("shell_tool") is False:
            raise ShellDisabled
        selected = model or settings.get("model")
    models = codex_catalog(config.get("AGENT_RUNTIME_CODEX_BIN"))
    if not models:
        return []
    if requires_commands and any(m["slug"] == selected and m.get("shell_type") == "disabled" for m in models):
        raise ShellDisabled
    if not policy and not channel:
        return []     # capability check alone must not replace the subscription's catalog
    if policy:
        models = limited(models, policy)
    if channel:
        models = published(models)
    target.write_text(json.dumps({"models": models}, ensure_ascii=False))
    args = {"model_catalog_json": str(target)}
    if not policy:      # a lease from before the policy has no range to keep to
        return [x for k, v in args.items() for x in ("-c", f"{k}={json.dumps(v)}")]
    if model:
        args |= dict.fromkeys(("review_model", "memories.extract_model", "memories.consolidation_model"), model)
    own = next((m for m in models if m["slug"] == model), None)
    if own:   # a default the list does not know makes every subagent fail; without one they run on the main model
        args["agents.default_subagent_model"] = model
        if effort in [x.get("effort") for x in own.get("supported_reasoning_levels") or []]:
            args["agents.default_subagent_reasoning_effort"] = effort
    out = [x for k, v in args.items() for x in ("-c", f"{k}={json.dumps(v)}")]
    if pinned_outside([home, Path(workdir) / ".codex"], policy["allowed_models"]):
        out += ["-c", "agents.enabled=false"]
    return out


# ---- both

def prepare(adapter, workdir: str) -> None:
    """Before each launch, off the event loop."""
    policy = getattr(adapter, "model_policy", None)
    # The terminal's own API goes straight to its provider, with no gateway_url.
    # Use the same tool encoding without changing its provider, credentials or sandbox.
    channel = bool(getattr(adapter, "gateway_url", None) or getattr(adapter, "codex_local_api", False))
    required = getattr(adapter, "requires_commands", False) and not getattr(adapter, "inbox_read_only", False)
    if (policy or channel or required) and getattr(adapter, "name", None) == "codex":
        meta = Path(config.get("AGENT_RUNTIME_WORK_ROOT")) / ".ar-meta"
        meta.mkdir(parents=True, exist_ok=True)
        adapter.catalog_file = meta / (Path(workdir).name + ".codex-models.json")
        home = exec_model_report.codex_home(getattr(adapter, "extra_env", None))
        adapter.policy_args = codex_args(policy, getattr(adapter, "requested_model", None),
                                         getattr(adapter, "requested_effort", None), workdir, Path(home),
                                         adapter.catalog_file, channel, requires_commands=required)


def backup(task: dict, current: Optional[str]) -> Optional[str]:
    """What an order that named nothing continues with when `current` cannot be used."""
    spare = (of(task) or {}).get("backup_model")
    return spare if spare and spare != current and task.get("requested_model_is_default") is True else None
