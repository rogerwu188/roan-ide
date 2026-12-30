"""Only metadata and numeric counters from the current CLI stream. Never walk arbitrary JSON."""
import hashlib
import json
import re

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,79})?")
_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "ultra", "max", "persistent")
_NON_EXECUTION = frozenset(("role", "item", "tool", "tool_call", "tool_calls", "tool_call_id",
                            "tool_result", "tool_output", "call_id", "function_call", "function_call_output"))
_MIXED_COMPLETION = frozenset(("msg", "message", "messages", "content", "payload", "turn_context", "request",
                               "tool_use", "tool_results", "function_call_result"))


def _clean(obj):
    return (isinstance(obj, dict) and _NON_EXECUTION.isdisjoint(obj) and _MIXED_COMPLETION.isdisjoint(obj)
            and (obj.get("text") is None or isinstance(obj["text"], dict))  # Responses text format options
            and obj.get("incomplete_details") is None
            and obj.get("error") is None and obj.get("status", "completed") == "completed")


def _completion(obj):
    # Validate only the envelopes supplying metadata. Legitimate response.output
    # may contain role/tool items and is never a source of execution evidence.
    reasoning = obj.get("reasoning")
    return _clean(obj) and (reasoning is None or (_clean(reasoning) and "type" not in reasoning))


def fields(obj):
    result = {}
    model = obj.get("model")
    if (isinstance(model, str) and len(model) <= 80 and _MODEL.fullmatch(model)
            and not model.lower().startswith(("sk-", "sk_", "ghp_", "github_pat_"))):
        result["model"] = model
    reasoning = obj.get("reasoning")
    effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    direct = obj.get("reasoning_effort")
    if direct is None or effort is None or direct == effort:
        value = direct if direct is not None else effort
        if value in _EFFORTS:
            result["reasoning_effort"] = value
    return result


def launch_fields(value):
    """Only the two options passed by the worker. Never accept stdout or a usage envelope here."""
    if not isinstance(value, dict) or value.keys() - {"model", "reasoning_effort"}:
        return {}
    return fields(value)


def metadata(p):
    if not isinstance(p, dict) or not _NON_EXECUTION.isdisjoint(p):
        return None
    kind = p.get("type")
    if kind is None and isinstance(p.get("msg"), dict) and p["msg"].get("type") == "session_configured":
        return "configured", "session_configured", fields(p["msg"])
    if kind in ("thread.started", "turn.started"):
        return ("configured" if kind == "thread.started" else "requested"), kind, fields(p)
    if kind in ("response.completed", "turn.completed"):
        if not _completion(p) or p.get("object", "response") != "response":
            return None
        if "response" in p or kind == "response.completed":
            response = p.get("response")
            if not isinstance(response, dict) or not _completion(response):
                return None
            if response.get("type", "response") != "response" or response.get("object", "response") != "response":
                return None
            return "reported", kind + ".response", fields(response)
        return "reported", kind, fields(p)
    return None


_WRITES = {
    ttl: (f"cache_write_{ttl}", f"cache_write_{ttl}_tokens", f"cache_write_{ttl}_input_tokens")
    for ttl in ("30m", "12h")
}
_CACHE = ("cached_tokens", "cached_input_tokens", "cache_write_tokens", "cache_write_input_tokens",
          "cache_creation_input_tokens",
          *_WRITES["30m"], *_WRITES["12h"])


def counters(usage, *, known_read=None):
    """Inclusive input, output, read and optional write subsets. Never add aliases."""
    if not isinstance(usage, dict):
        return
    details = usage.get("input_tokens_details", {})
    if not isinstance(details, dict):
        return

    def counter(keys):
        values = [d[k] for d in (usage, details) for k in keys if k in d]
        if not values:
            return None
        if any(type(n) is not int or not 0 <= n < 2**60 or n != values[0] for n in values):
            raise ValueError
        return values[0]

    raw, output = usage.get("input_tokens"), usage.get("output_tokens")
    if any(type(n) is not int or not 0 <= n < 2**60 for n in (raw, output)):
        return
    try:
        read = counter(("cached_input_tokens", "cached_tokens"))
        half, long = counter(_WRITES["30m"]), counter(_WRITES["12h"])
        written = counter(("cache_write_tokens", "cache_write_input_tokens", "cache_creation_input_tokens"))
    except ValueError:
        return
    if read is None:
        read = known_read  # only for reconciliation against complete responses
    writes = (half or 0) + (long or 0)
    if read is None or read + writes > raw or written not in (None, writes):
        return
    return raw, output, read, half, long


def _numbers(obj, keys):
    # An ill-typed reported write must not turn into an absent (zero) write.
    return {k: obj[k] if type(obj[k]) is int else None for k in keys if k in obj}


def _usage(obj):
    if not isinstance(obj, dict):
        return {}
    counters = _numbers(obj, ("input_tokens", "output_tokens", "request_count", *_CACHE))
    if "input_tokens_details" in obj:
        details = obj["input_tokens_details"]
        counters["input_tokens_details"] = _numbers(details, _CACHE) if isinstance(details, dict) else None
    return counters


def _key(obj, name):
    """Only an opaque replay key survives the worker and server's two projections."""
    value = obj.get(name)
    if isinstance(value, str) and 0 < len(value) <= 256:
        return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()
    key = obj.get("usage_key")
    if isinstance(key, str) and re.fullmatch("[a-f0-9]{64}", key):
        return key


class CompletionDiagnostics:
    """Opt-in, constant-space observations from this lease's parsed stdout only."""
    def __init__(self):
        self._flags = set()

    def observe(self, event, info, projected):
        self._flags.add(event["type"])
        if not info:
            self._flags.add("rejected")
            return
        source = event.get("response", event)
        data = info[2]
        if (event["type"] == "turn.completed" and isinstance(event.get("usage"), dict)
                and event.keys() <= {"type", "usage"}):
            self._flags.add("usage_only")
        if source.get("model") is not None and "model" not in data:
            self._flags.add("model_filtered")
        reasoning = source.get("reasoning") or {}
        if ("reasoning_effort" not in data
                and (source.get("reasoning_effort") is not None or reasoning.get("effort") is not None)):
            self._flags.add("effort_filtered")
        # Compare before the adapter discards the envelope. No values or IDs survive.
        if metadata(projected) != info:
            self._flags.add("projection_loss")
        elif data:
            if "model" in data:
                self._flags.add("model_projected")
            if "reasoning_effort" in data:
                self._flags.add("effort_projected")
            if "model" in data and "reasoning_effort" in data:
                self._flags.add("pair_projected")

    def snapshot(self, delivery):
        flags = self._flags.copy() or {"no_completion"}
        if delivery.failed:
            flags.add("batch_unacknowledged")
        if delivery.replay_limited:
            flags.add("replay_limited")
        return sorted(flags)


def minimize(p, *, diagnostics=None):
    """Drop provider response bodies before transport and on receipt from older workers."""
    if not isinstance(p, dict) or p.get("type") not in ("response.completed", "turn.completed"):
        return p
    info = metadata(p)
    out = {"type": p["type"]}
    if isinstance(p.get("rate_limits"), dict):
        keys = ("used_percent", "resets_at", "resets_in_seconds", "window_minutes")
        out["rate_limits"] = {
            name: {k: window[k] for k in keys if type(window.get(k)) in (int, float)}
            for name, window in p["rate_limits"].items()
            if name in ("primary", "secondary") and isinstance(window, dict)
        }
    if p["type"] == "turn.completed":
        if isinstance(p.get("usage"), dict):
            # Keep the old turn fields exactly as reported for token accounting.
            out["usage"] = _usage(p["usage"])
            out["usage"].update({k: v for k, v in p["usage"].items()
                                 if k.endswith("_tokens") and type(v) in (int, float)})
        if key := _key(p, "turn_id"):
            out["usage_key"] = key
        out.update(_numbers(p, ("request_count",)))
    if info:
        if "response" in p:
            # Keep the pre-projection evidence independent of usage and replay keys.
            out["response"] = info[2].copy()
            response = p["response"]
            if "usage" in response:
                out["response"]["usage"] = _usage(response["usage"])
                out["response"].update(_numbers(response, ("request_count",)))
            if key := _key(response, "id"):
                out["response"]["usage_key"] = key
        else:
            out.update(info[2])
    elif "usage" in out:
        # Retain the rejection across both projections. The old turn counters
        # remain usable for Token totals but must not pick up a prior model.
        out["status"] = "invalid"
    if diagnostics is not None:
        diagnostics.observe(p, info, out)
    return out


METER_EVENTS = ("turn.started", "response.completed", "turn.completed")
MAX_REPORT_ITEMS = 64
MAX_REPORT_BYTES = 16384
MAX_MORE_BYTES = 8 << 20      # what does not fit in the report travels beside it (usage_more)
MAX_RECOVERED = 8


def reported_payload(payload):
    """The completion-only fallback never carries counters, IDs, requests or response bodies."""
    info = metadata(payload)
    if info and info[0] == "reported" and info[2]:
        result = {"type": payload["type"]}
        if "response" in payload:
            result["response"] = info[2]
        else:
            result.update(info[2])
        return result


def _report_item(payload):
    """Strict subset of minimize. No arbitrary *_tokens keys, diagnostics, IDs or output."""
    if not isinstance(payload, dict) or payload.get("type") not in METER_EVENTS:
        return
    kind = payload["type"]
    info = metadata(payload)
    if not info:
        return
    item = {"type": kind}
    if kind == "turn.started":
        return item  # boundary only, never a requested model
    target = item
    if "response" in payload:
        target = item["response"] = {}
    target.update(info[2])  # model and effort from this completion envelope only
    pairs = [(payload, item, "turn_id")]
    if "response" in payload:
        pairs.append((payload["response"], target, "id"))
    for obj, dest, id_field in pairs:
        if key := _key(obj, id_field):
            dest["usage_key"] = key
        dest.update(_numbers(obj, ("request_count",)))
        if "request_count" in dest and not (dest["request_count"] and 0 < dest["request_count"] < 2**31):
            return
        if "usage" in obj and (obj is not payload or kind == "turn.completed"):
            usage = obj["usage"]
            if not isinstance(usage, dict):
                return
            dest["usage"] = _usage(usage)
            dest["usage"].update(_numbers(usage, ("total_tokens",)))
            # Bound the sum over the entire suffix below SQLite's integer limit.
            for value in dest["usage"].values():
                numbers = value.values() if isinstance(value, dict) else (value,)
                if any(type(n) is not int or not 0 <= n < 2**50 for n in numbers):
                    return
    return item


def _meter_only(items):
    """Keep the pre-effort digest and byte budget without mutating the evidence."""
    result = []
    for item in items:
        target = item.get("response", item)
        if "reasoning_effort" in target:
            clean = {k: v for k, v in target.items() if k != "reasoning_effort"}
            item = dict(item, response=clean) if "response" in item else clean
        result.append(item)
    return result


def _project_items(items):
    if not isinstance(items, list) or not 0 < len(items) <= MAX_REPORT_ITEMS:
        return
    projected = [_report_item(item) for item in items]
    if None not in projected:
        return projected


def recovery_report(after, items):
    """Bounded legacy or v2 projection. Optional effort cannot displace counters."""
    if type(after) is not int or not 0 <= after < 2**31 or not (projected := _project_items(items)):
        return
    report = {"after": after, "items": projected}
    if len(json.dumps(report)) <= MAX_REPORT_BYTES:
        return report
    report["items"] = _meter_only(projected)
    if len(json.dumps(report)) <= MAX_REPORT_BYTES:
        return report


def batch_items(items):
    """Stable numbered-batch identity, including receipts stored before effort was retained."""
    if projected := _project_items(items):
        clean = _meter_only(projected)
        if len(json.dumps({"after": 0, "items": clean})) <= MAX_REPORT_BYTES:
            return clean


def meter_size(payload):
    """Bytes of this counter in batch_items, about. The server can only recognise a batch below MAX_REPORT_BYTES."""
    item = _report_item(payload)
    return len(json.dumps(_meter_only([item]))) if item else 0


def is_meter_event(event):
    payload = event.get("payload")
    return (event.get("kind") == "stdout" and isinstance(payload, dict)
            and payload.get("type") in METER_EVENTS)


def valid_batch(seq):
    return type(seq) is int and 0 < seq < 2**31


class Delivery:
    """One counter per executor lease. Only retain projections of uncertain batches."""
    def __init__(self):
        self.last = 0
        self.failed = False
        self.replay_limited = False
        self.batches = []
        self._meter_batches = []
        self.more = []          # batches beyond the report's limits; servers that do not know the field ignore it
        self._reported = []
        self.size = 0

    def next_batch(self):
        self.last += 1
        return self.last

    def remember(self, seq, items):
        self.failed = True
        for index, payload in enumerate(items):
            if clean := reported_payload(payload):
                self._reported.append((seq, index, clean))
                del self._reported[:-MAX_RECOVERED]
        projected = _project_items(items)
        if projected and self.size + len(items) <= MAX_REPORT_ITEMS:
            batch = dict(seq=seq, items=_meter_only(projected))
            # Reserve space for the largest possible final sequence number.
            candidate = dict(version=2, last=2**31 - 1, batches=[*self._meter_batches, batch])
            if len(json.dumps(candidate)) <= MAX_REPORT_BYTES:
                self._meter_batches.append(batch)
                self.batches.append(dict(seq=seq, items=projected))
                self.size += len(items)
                return
        self.replay_limited = True
        if projected:
            self.more.append(dict(seq=seq, items=_meter_only(projected)))

    def report(self):
        # An empty list still lets the server detect absent, oversized batches.
        if self.failed:
            report = dict(version=2, last=self.last, batches=self.batches)
            # Optional evidence must never crowd out a usage batch.
            if len(json.dumps(report)) > MAX_REPORT_BYTES:
                report["batches"] = self._meter_batches
                self.replay_limited = True
            return report

    def reported(self):
        """When the replay is limited, keep the exact position even for repeated model names."""
        result = []
        for seq, index, payload in self._reported:
            if self.replay_limited:
                payload = dict(payload, usage_batch=seq, usage_index=index)
            if payload not in result:
                result.append(payload)
        return result


def read_delivery(report, more=None):
    """Reproject on the server. No user-supplied envelope can add arbitrary events."""
    if not isinstance(report, dict) or report.get("version") != 2 or not valid_batch(report.get("last")):
        return
    batches = report.get("batches")
    if not isinstance(batches, list) or len(batches) > MAX_REPORT_ITEMS:
        return
    clean = {}
    size = 0
    for batch in batches:
        if not isinstance(batch, dict):
            return
        seq, items = batch.get("seq"), batch.get("items")
        if not valid_batch(seq) or seq > report["last"] or seq in clean or not isinstance(items, list):
            return
        size += len(items)
        if size > MAX_REPORT_ITEMS or not (projected := recovery_report(0, items)):
            return
        clean[seq] = projected["items"]
    if len(json.dumps(report)) > MAX_REPORT_BYTES:
        return
    if isinstance(more, list) and len(json.dumps(more)) <= MAX_MORE_BYTES:
        for batch in more:
            # A bad one is left out: its number is then missing, and that marks the gap.
            seq = batch.get("seq") if isinstance(batch, dict) else None
            if valid_batch(seq) and seq <= report["last"] and seq not in clean and (
                    projected := recovery_report(0, batch.get("items"))):
                clean[seq] = projected["items"]
    return report["last"], clean
