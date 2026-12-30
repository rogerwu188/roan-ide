"""Narrow, content-free backup of a Claude CLI result for the completion request."""
import re

_MODEL = re.compile(r"claude-[a-zA-Z0-9.-]{1,64}(?:\[1[mM]\])?")
_USAGE = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_MODEL_USAGE = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens",
                "cacheCreation5mInputTokens", "cacheCreation1hInputTokens")
_TTLS = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")


def _project(data, fields):
    out = {k: data[k] if type(data[k]) is int else None for k in fields if k in data}
    if "cache_creation" in data:
        split = data["cache_creation"]
        out["cache_creation"] = ({k: split[k] if type(split[k]) is int else None for k in _TTLS if k in split}
                                 if isinstance(split, dict) else None)
    return out


def report(obj):
    if (not isinstance(obj, dict) or obj.get("type") != "result"
            or any(k in obj for k in ("role", "tool_call_id", "tool_result", "tool_output", "tool"))):
        return
    usage, models = obj.get("usage", {}), obj.get("modelUsage", {})
    if not isinstance(usage, dict) or not isinstance(models, dict) or len(models) > 32:
        return
    if any(not isinstance(m, str) or not _MODEL.fullmatch(m) or not isinstance(v, dict)
           for m, v in models.items()):
        return
    counters = _project(usage, _USAGE)
    if counters or models:
        return {"type": "result", "usage": counters,
                "modelUsage": {m: _project(v, _MODEL_USAGE) for m, v in models.items()}}
