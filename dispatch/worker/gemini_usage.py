"""Interpret a successful agy usage report. This module cannot authorize a lease or account."""
import re

# Denials only. Never extract an identity, plan or credential from the login text.
DENIED = re.compile(
    r"\bapi\b|api[ _-]*(?:key|token|login)|service[ _-]*account|vertex[ _-]*ai|cloud[ _-]*project|"
    r"\b(?:enterprise|business|workspace|corporate|org|organi[sz]ation|team|reseller|managed|relay|proxy|denied|error|failed)\b|"
    r"not (?:logged|signed) in|not authenticated|logged out|signed out|unauthenticated|authentication required|access denied|forbidden|"
    r"服务账号|服务帐号|组织账号|企业版|未登录", re.I)
PERSONAL_PLANS = {"free", "personal", "individual", "plus", "pro", "ultra",
                  "google ai plus", "google ai pro", "google ai ultra", "google ai free"}
GROUPS = {"gemini": "Gemini", "gemini models": "Gemini", "claude": "Claude", "gpt": "GPT",
          "claude and gpt models": "Claude and GPT", "claude and gpt": "Claude and GPT"}
LIMITS = {"5h": 300, "5 hour": 300, "5 hours": 300, "5-hour": 300,
          "weekly": 10080, "7d": 10080, "7 days": 10080, "7-day": 10080}
# The documentation specifies the columns, not the exact delimiters. Match complete
# rows only. A bare count never acquires a percent sign.
ROW = re.compile(
    r"(Gemini(?: models)?|Claude and GPT(?: models)?|Claude|GPT)"
    r"(?:\s*[|│:]\s*|\s+)(5h|5 hours?|5-hour|weekly|7d|7 days|7-day)(?: limit)?"
    r"(?:\s*[|│:]\s*|\s+)(\d+(?:\.\d+)?%|\d+|exhausted|disabled|unknown|N/A|—)"
    r"(?:\s+left)?(?:(?:\s*[|│]\s*|\s+)(.+))?", re.I)
HEADER = re.compile(r"model(?: group)?\s*(?:[|│]\s*)?limit\s*(?:[|│]\s*)?"
                    r"(?:remaining|left)\s*(?:[|│]\s*)?resets?(?: at)?", re.I)
RESET = re.compile(r"\d{10}|\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:Z|[+-]\d\d:\d\d)")
RELATIVE = re.compile(r"(?:in )?(?:\d+[dhms]\s*){1,4}", re.I)


def personal_metadata(data):
    """Optional metadata may veto a report. It cannot establish its origin."""
    for key, value in data.items():
        name = re.sub("[^a-z0-9]", "", key.lower())
        if name in ("plan", "plantier", "accounttype", "subscriptiontier"):
            if not isinstance(value, str) or value.lower() not in PERSONAL_PLANS | {"subscription"}:
                return False
        elif name in ("product", "source", "provider"):
            if value not in ("agy", "antigravity", "Antigravity CLI"):
                return False
        elif name in ("authmode", "authtype", "logintype"):
            if value not in ("oauth", "oauth2", "personal"):
                return False
        elif name in ("error", "errors", "denied", "disabled", "quota", "quotas", "structuredoutput",
                      "org", "orgid", "api", "tenant", "project", "credentials", "auth", "overage"):
            return False
        elif name in ("success", "ok", "authenticated", "loggedin") and value is not True:
            return False
        elif name in ("exhausted", "quotaexhausted", "useg1credits") and value is not False:
            return False
        elif any(marker in name for marker in ("apikey", "serviceaccount", "organization", "organisation",
                                              "enterprise", "workspace", "cloudproject", "business", "vertex")):
            return False
        elif isinstance(value, dict) and not personal_metadata(value):
            return False
        elif isinstance(value, list) or (isinstance(value, str) and DENIED.search(value)):
            return False
    return True


def table(text):
    """Normalize conservative renderings of the documented /usage columns."""
    rows = []
    if DENIED.search(text):
        return None
    for raw in text.splitlines():
        line = raw.strip().strip("|│").strip()
        if not line or HEADER.fullmatch(line) or re.fullmatch(r"[-+|│─┼ ]+", line):
            continue
        if line.lower() in ("model quotas", "models & quota", "usage", "quota"):
            continue
        if line.lower().startswith("plan:") and line[5:].strip().lower() in PERSONAL_PLANS:
            continue
        match = ROW.fullmatch(line)
        if not match:
            return None
        group, limit, left, reset = match.groups()
        row = {"model_group": GROUPS[group.lower()], "window_minutes": LIMITS[limit.lower()]}
        if left.endswith("%"):
            row["remaining_percent"] = float(left[:-1])
        elif left.isdigit():
            row["remaining_count"] = int(left)
        elif left.lower() in ("exhausted", "disabled"):
            row["remaining_count"] = 0
        else:
            row["unknown"] = True
        if reset:
            reset = re.sub(r"^resets? (?:at )?", "", reset.strip(), flags=re.I)
            if RESET.fullmatch(reset):
                row["resets_at"] = int(reset) if reset.isdigit() else reset
            elif reset.lower() not in ("unknown", "n/a", "—", "-") and not RELATIVE.fullmatch(reset):
                return None
        rows.append(row)
    return rows or None
