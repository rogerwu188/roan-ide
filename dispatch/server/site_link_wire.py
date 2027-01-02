"""The public subset of the local relay. Validate before sending AND before dispatch."""
import base64
import hashlib
import re

from common import site_spec

BASE = "/v1/site-link/"
MAX_BODY = 2 << 20
MODEL_BODY = 32 << 20
IDE_MEMBERS = "ide_members_v1"
IDE_DIGEST = re.compile(r"[0-9a-f]{64}")
IDE_PAGE = 1500  # within the smallest relay frame, including JSON overhead
HOSTS = "cloud_hosts_v1"
EVENTS = "settlement_events_v1"
BALANCE = "settlement_balance_v2"
RATES = "internal_settlement_v3"
TIMED = {EVENTS, RATES, "site_usage", "site_usage_rows", "site_usage_mix"}
CATALOG = re.compile(r"ch:(?:mp_[0-9a-f]{12}|sm_[0-9a-f]{32}):(?:gpt|claude|image|video)")
SOURCE = re.compile(r"sub:(?:codex|claude_code|gemini)|ch:sm_[0-9a-f]{32}:(?:gpt|claude|gemini|image|video)")
NUMBER = re.compile(r"[0-9]{1,24}(?:\.[0-9]{1,95})?(?:[Ee][+-]?[0-9]{1,2})?")


def signed(method, path, stamp, nonce, body):
    return "\n".join((method, path, stamp, nonce, hashlib.sha256(body).hexdigest())).encode("ascii")


def check(ok):
    if not ok:
        raise ValueError("invalid site message")


def activation(m):
    check(type(m) is dict and set(m) == {"code", "hostname", "public_key", "version"})
    check(re.fullmatch("[a-zA-Z0-9_-]{32,128}", m["code"]))
    check(len(m["hostname"]) <= 253 and site_spec.DOMAIN.fullmatch(m["hostname"]))
    check(re.fullmatch("[a-zA-Z0-9_.+-]{1,64}", m["version"]))
    key = base64.b64decode(m["public_key"], validate=True)
    check(len(key) == 32 and base64.b64encode(key).decode() == m["public_key"])
    return key


def count(n):
    check(type(n) is int and 0 <= n < 2**63)




def public_model(model):
    from server import official_prices
    return model == "unknown" or any(official_prices._source(adapter, model)
                                     for adapter in ("codex", "claude_code", "gemini"))


def tokens(totals):
    for kind, adapters in totals.items():
        check(kind in ("coding", "other", "api"))
        for adapter, sides in adapters.items():
            check(adapter in ("codex", "claude_code"))
            for side, n in sides.items():
                check(side in ("sub", "api"))
                count(n)




def validate(m, *, hosted=False):
    check(type(m) is dict)
    op = m["op"]
    if op == HOSTS:
        action = m["action"]
        extra = {"list": set(), "reserve": {"batch", "count"}, "launch": {"id", "script"},
                 "joined": {"id", "day"}, "stop": {"id", "stop", "until"},
                 "unused": {"id"}, "saved": {"id"}}[action]
        if action == "joined" and "joined_at" in m:
            check(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", m["joined_at"]))
            check(m["joined_at"][:10] == m["day"])
            extra.add("joined_at")
        if action == "joined" and "remote_id" in m:
            check(re.fullmatch("[A-Za-z0-9_-]{6,32}", m["remote_id"]))
            extra.add("remote_id")
        check(set(m) == {"op", "action"} | extra)
        if "id" in extra or "batch" in extra:
            check(re.fullmatch("[0-9a-f]{32}", m.get("id", m.get("batch"))))
        if action == "reserve":
            check(type(m["count"]) is int and 1 <= m["count"] <= 100)
        if action == "launch":
            check(type(m["script"]) is str and m["script"].startswith("#!/bin/bash") and
                  len(m["script"].encode()) <= 16384)
        if action == "stop":
            check(type(m["stop"]) is bool and re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", m["until"]))
        if action == "joined":
            check(re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", m["day"]))
    elif hosted and op == "attachment":
        from server import attachment_relay as relay
        check(set(m) == {"op", "message"} and type(m["message"]) is dict)
        check(m["message"]["op"] in (*relay.FIELDS, "snapshot", "check", "ready", "health"))
    elif hosted and op in ("cloud_space", "cloud_space_action", "cloud_object"):
        # Control.handle_peer and cloud_space.hosted enforce the full per-operation grammar.
        pass
    elif op in (BALANCE, "site_brand") or op == EVENTS and "rows" not in m:
        check(set(m) == {"op"})
    elif op == IDE_MEMBERS:
        if set(m) != {"op"}:
            check(set(m) == {"op", "previous", "revision", "part", "more", "digests"})
            check(m["previous"] == "" or IDE_DIGEST.fullmatch(m["previous"]))
            check(IDE_DIGEST.fullmatch(m["revision"]))
            check(type(m["part"]) is int and 0 <= m["part"] < 1024 and type(m["more"]) is bool)
            values = m["digests"]
            check(type(values) is list and len(values) <= IDE_PAGE and (not m["more"] or len(values) == IDE_PAGE))
            check(all(type(v) is str and IDE_DIGEST.fullmatch(v) for v in values))
            check(len(set(values)) == len(values))
    elif op == "site_plan":
        check(set(m) - ({"version", "health"} if hosted else {"version"}) == {"op", "connected"})
        if "health" in m:
            h = m["health"]
            check(type(h) is dict and h.keys() - {"version"} == {"online", "healthy", "alerts", "commit"})
            check(type(h["healthy"]) is bool and re.fullmatch(r"(?:[0-9a-f]{7,40}|unknown)", h["commit"]))
            count(h["online"])
            check(type(h["alerts"]) is list and len(h["alerts"]) <= 3
                  and set(h["alerts"]) <= {"standby", "storage", "clock"})
            if "version" in h:
                check(re.fullmatch(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", h["version"]))
        if "version" in m:
            check(re.fullmatch(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", m["version"]))
        count(m["connected"])
    elif op == "site_health":
        check(set(m) == {"op", "terminals"})
        count(m["terminals"])
    elif op == RATES:
        from datetime import date
        check(set(m) == {"op", "start", "end"})
        first, last = date.fromisoformat(m["start"]), date.fromisoformat(m["end"])
        check(first.isoformat() == m["start"] and last.isoformat() == m["end"] and 0 <= (last - first).days < 366)
    elif op == EVENTS:
        from server import settlement_evidence
        check(set(m) == {"op", "batch", "rows"} and re.fullmatch("[0-9a-f]{64}", m["batch"]))
        check(type(m["rows"]) is list and 1 <= len(m["rows"]) <= 64)
        for row in m["rows"]:
            settlement_evidence._validate(row, public=True)
    elif op == "site_usage":
        check(set(m) == {"op", "days"} and type(m["days"]) is dict and 1 <= len(m["days"]) <= 93)
        for day, amount in m["days"].items():
            check(re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", day) and NUMBER.fullmatch(amount))
    elif op == "site_usage_mix":
        check(set(m) == {"op", "model"} and (m["model"] is None or public_model(m["model"])))
    elif op == "site_usage_rows":
        from server import site_amounts
        fields = {"op", "rows", "day"}
        if set(m) != fields:
            check(set(m) == fields | {"batch", "part", "more"} and re.fullmatch("[0-9a-f]{32}", m["batch"]))
            count(m["part"])
            check(type(m["more"]) is bool)
        check(re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", m["day"]) and type(m["rows"]) is list)
        for row in m["rows"]:
            site_amounts.validate_usage(row)
            check(public_model(row["model"]))
    elif op == "site_brand_save":
        check(m.get("by") == "mirror")
        if "mirror_sales" in m:
            check(hosted and set(m) == {"op", "by", "mirror_sales"} and m["mirror_sales"] in ("all", "admin", "off"))
        elif "brand" in m:
            check(set(m) == {"op", "by", "brand"} and m["brand"] is None)
        else:
            check(set(m) == {"op", "by", "items", "seen"})
            for field in ("items", "seen"):
                values = m[field]
                check(type(values) is dict and values.keys() <= ({"name", "logo"} if hosted else {"name"}))
                for v in values.values():
                    check(type(v) is str and (field == "items" or re.fullmatch("[0-9a-f]{16}", v)))
    else:
        raise ValueError("unsupported site message")
    return op
