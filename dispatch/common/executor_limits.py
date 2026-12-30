"""Quota and provider errors reported by the CLI on an unsuccessful invocation."""
import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from common import content_block

_MODEL = r"(?:model|模型)"
_REFUSED = (r"not found|does not exist|doesn't exist|not available|unavailable|not supported|unsupported|"
            r"does not support|invalid|unknown|not a valid|no access|not have access|don't have access|"
            r"not allowed|permission|forbidden|not enabled|unrecogni[sz]ed|not recogni[sz]ed|不存在|无权|不支持|不可用")
REFUSED_RE = re.compile(rf"{_MODEL}[^\n]{{0,120}}(?:{_REFUSED})|(?:{_REFUSED})[^\n]{{0,60}}{_MODEL}|"
                        r"issue with the selected model|model_not_(?:found|supported|in_accessible_catalog)|"
                        r"invocation of model ID [^\n]{1,180}with on-demand throughput (?:isn['’]t|is not) supported|"
                        r"no (?:available )?(?:channels?|endpoints?|providers?) (?:available |found )?for (?:the )?model|"
                        r"模型[^\n]{0,90}(?:无可用渠道|没有可用的?渠道|未开放|未配置)|无可用渠道[^\n]{0,60}模型", re.I)


_LIMIT = re.compile(r"hit your (?:[\w.-]+ )?limit\b|usage limit|rate limit reached|out of usage|"
                    r"quota exceeded|exceeded your (current )?quota|额度已?用尽|配额已?耗尽", re.I)
# The OpenAI entry still groups billing failures with quota. The scheduler instead
# recognizes those phrases only in an actual provider error, never in tool logs.
QUOTA = re.compile(_LIMIT.pattern + r"|out of credits|insufficient_quota|credit balance is too low", re.I)


# A "model limit" whose name is really an account window is the whole executor (probe.ACCOUNT_LIMIT_RE).
ACCOUNT_WINDOW = re.compile(r"^(account|usage|weekly|daily|monthly|subscription|plan|session|spending|rate|"
                            r"\d+-hour|five_hour|seven_day)$", re.I)
CLI_LINE_MAX = 300   # the CLI's own closing line ("You've hit your limit · resets 3pm") is one short line


# Only failed Claude/Codex runs. Keep the wire value closed: no raw API responses
# or diagnostic streams are needed to pause a route or explain the retry.
PROVIDER_FAULTS = {
    "api_temporary": "API 临时故障",
    "api_auth": "API 密钥无效或被拒",
    "api_balance": "API 余额不足",
}
_STATUS = re.compile(r"^(?:unexpected (?:http )?status(?: code)?|http(?:/\d(?:\.\d)?)?(?: error)?|"
                     r"exceeded retry limit, last status|status(?: code)?|error)?"
                     r"\s*[:=]?\s*(401|402|403|5\d\d)(?=$|[\s:,-])", re.I)
_PROVIDER_ERRORS = (
    ("api_balance", re.compile(
        r"(?:(?:your |the )?(?:account )?(?:credit )?balance (?:is )?(?:too low|insufficient|exhausted)|"
        r"(?:insufficient|not enough)[ _-](?:account |user[ _-])?(?:credits?|balance|funds|quota)|"
        r"(?:you (?:are |have )?)?out of credits|"
        r"payment[ _-]required|billing_error|billing_hard_limit_reached|(?:账户|账号|可用)?余额(?:已用完|不足)|(?:用户|令牌)额度不足|预扣费额度失败|欠费)", re.I)),
    ("api_auth", re.compile(
        r"(?:(?:invalid|incorrect|revoked|expired|missing)[ _-](?:x-)?api[ _-]?key|"
        r"(?:x-)?api[ _-]?key (?:is )?(?:invalid|revoked|expired|rejected|denied)|"
        r"authentication_(?:error|failed)|permission_error|unauthorized|forbidden|accessdeniedexception|"
        r"failed to authenticate\b|not logged in\b|oauth (?:session|(?:access |refresh )?token) (?:has )?(?:been )?(?:expired|revoked)|"
        r"(?:API\s*)?密钥(?:无效|被拒|已过期))", re.I)),
    ("api_temporary", re.compile(
        r"(?:(?:the )?(?:(?:server|service|model|api) (?:is )?)?overload(?:ed)?(?:_error)?\b|"
        r"(?:service|upstream)[ _]unavailable|(?:internal[ _])?server[ _]error|bad gateway|gateway timeout|"
        r"(?:api[ _-]?)?(?:connection|request|read|connect|network|upstream|socket)[ _-]?"
        r"(?:error|failed|failure|refused|reset|closed|lost|timeout|timed out)|"
        r"(?:failed|unable|could not) to connect|error sending request for url|connect ECONN|"
        r"stream disconnected before completion|stream error:.*(?:disconnect|timeout|timed out)|"
        r"ECONN(?:RESET|REFUSED|ABORTED)|ETIMEDOUT|EAI_AGAIN|ENOTFOUND|APITimeoutError|"
        r"timeout(?:error)?\b|timed out\b|(?:服务|服务器|系统)过载|(?:请求|连接|网络)(?:失败|超时|断开))", re.I)),
)


def retry_notice(resume, fault=None, seconds=None, number=None):
    """A prep event carries its own translation key, like other localized fields."""
    args = []
    if fault == "api_temporary":
        key = ("API 临时故障，{0} 秒后在原会话继续（第 {1} 次）" if resume else
               "API 临时故障，{0} 秒后在原目录重新开始（第 {1} 次）")
        args = [seconds, number]
    elif fault == "api_auth":
        key = ("订阅登录失败，{0} 秒后在原会话继续" if resume else
               "订阅登录失败，{0} 秒后在原目录重新开始")
        args = [seconds]
    else:
        key = "已在原会话继续" if resume else "已在原目录重新开始"
    return dict(stage="执行器重试", text=key.format(*args), text_i18n=dict(key=key, args=args))


def _error_fields(error):
    """Look only at the error envelope. Do not walk arbitrary event content."""
    for item in (error, error.get("error") if isinstance(error, dict) else None):
        if isinstance(item, str):
            yield item
        if isinstance(item, dict):
            for key in ("status_code", "statusCode", "status", "http_status", "code", "type", "message", "text"):
                if type(item.get(key)) in (str, int):
                    yield str(item[key])


def _provider_line(line):
    if m := _STATUS.match(line):
        return {"401": "api_auth", "403": "api_auth", "402": "api_balance"}.get(m[1], "api_temporary")
    return next((reason for reason, pattern in _PROVIDER_ERRORS if pattern.match(line)), None)


def provider_error(error):
    """CLI error fields, including the JSON-encoded API error in a Codex message."""
    for value in _error_fields(error):
        line = re.sub(r"^(?:failed to authenticate\.\s*)?(?:api error|error)\s*:\s*", "",
                      value.strip()[:1000], flags=re.I)
        if fault := _provider_line(line):
            return fault
        if m := re.fullmatch(r"(?:400\s+|429\s+)?(\{.*\})", line):
            try:
                data = json.loads(m[1])
            except ValueError:
                continue
            if isinstance(data, dict) and isinstance(data.get("error"), dict):
                for field in _error_fields(data):
                    if fault := _provider_line(field):
                        return fault


def provider_fault(result, error=""):
    if model_only(result) or content_block.detect(result, error_msg=error):
        return None
    fault = result.get("provider_fault")
    if isinstance(fault, str) and fault in PROVIDER_FAULTS:
        return fault
    if fault := provider_error(result.get("error")):
        return fault
    for value in (error, result.get("error_msg"), result.get("final_text")):
        line = value.strip() if isinstance(value, str) else ""
        if len(line) > CLI_LINE_MAX or len(line.splitlines()) != 1:
            continue
        # A number at the start of an answer (e.g. "500 tests passed") is not an HTTP error.
        if m := re.match(r"^(?:40[123]|5\d\d)\s+(.+)", line):
            if not _provider_line(m[1]):
                continue
        if fault := provider_error(line):
            return fault


def cli_text(result, error=""):
    """What the CLI itself said about the run: its error / stderr channels, and its closing result only when
    that is one short line. The agent's own answer (which may quote the user's text or a tool's output) is
    not a report about the executor."""
    parts = [error, result.get("error"), result.get("stderr"), result.get("message"), result.get("error_msg")]
    final = str(result.get("final_text") or "").strip()
    if final and len(final) <= CLI_LINE_MAX and "\n" not in final:
        parts.append(final)
    return "\n".join(str(x or "") for x in parts)


def model_only(result):
    """One model was limited and the executor is otherwise usable (no limited fallback, no account window)."""
    model = result.get("model_limited")
    if not model or result.get("fallback_limited"):
        return False
    return not (isinstance(model, dict) and ACCOUNT_WINDOW.match(str(model.get("model") or "")))


def limit_info(result, error=""):
    """The whole executor reported its quota used up: {"reset": raw reset or None}; otherwise None."""
    if model_only(result) or content_block.detect(result, error_msg=error):
        return None
    text = cli_text(result, error)
    limits = [result.get(k) for k in ("fallback_limited", "model_limited")]
    if not any(limits) and not result.get("quota_limited") and not _LIMIT.search(text):
        return None
    reset = next((v["resets_at"] for v in limits if isinstance(v, dict) and v.get("resets_at")), None)
    match = re.search(r"\bresets?\s+(?:at\s+)?([^\n·]{1,80})", text, re.I)
    return {"reset": reset or result.get("resets_at") or (match[1].strip().rstrip(".") if match else None)}


def passed(raw, now):
    """An absolute reset time (ISO / epoch) that is already over: a late report of a window that has reset."""
    value = str(raw or "").strip()
    try:
        if value.isdigit():
            return datetime.fromtimestamp(int(value), timezone.utc) <= now
        if re.match(r"^\d{4}-", value):
            at = datetime.fromisoformat(re.sub("[Zz]$", "+00:00", value))   # before 3.11: no "Z"
            return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)) <= now
    except (ValueError, OverflowError, OSError):
        pass
    return False


def reported_reset(raw, now, default_zone):
    """Resolve clock-only CLI times on the reporting machine, including midnight rollover."""
    value = str(raw or "").strip()
    try:
        if value.isdigit():
            at = datetime.fromtimestamp(int(value), timezone.utc)
        elif re.match(r"^\d{4}-", value):
            at = datetime.fromisoformat(re.sub("[Zz]$", "+00:00", value))   # before 3.11: no "Z"
            if not at.tzinfo:
                at = at.replace(tzinfo=default_zone)
        else:
            zone = re.search(r"\(([^()]+)\)", value)
            local = now.astimezone(ZoneInfo(zone[1]) if zone else default_zone)
            clock = value.split("(")[0].strip().replace(" ", "").upper()
            fmt = "%I:%M%p" if ":" in clock else "%I%p"
            if not clock.endswith(("AM", "PM")):
                fmt = "%H:%M"
            dated = bool(re.match("[A-Z]{3}\\d+,", clock))
            parsed = datetime.strptime(clock, ("%b%d," if dated else "") + fmt)
            at = local.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
            if dated:
                at = at.replace(month=parsed.month, day=parsed.day)
            if at <= now:
                at = at.replace(year=at.year+1) if dated else at + timedelta(days=1)
        if at > now:
            return at.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError, ZoneInfoNotFoundError):
        pass
    return None


def reset_time(raw, now, default_zone):
    """Scheduling pause, including the fallback that is not a reported recovery time."""
    return reported_reset(raw, now, default_zone) or now + timedelta(hours=1)
