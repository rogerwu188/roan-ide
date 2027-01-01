"""What GET /v1/pool/summary adds to its counts: the site's API channels, and how each terminal reaches each model.

Everything here is a projection of what other pages already show: the channels of 模型接入 (model_channels, and
mirror_models.public on a mirror) and the usage the 概览 reads (app.pool_usage, app.site_channel, account_checks.state).
Stored results only, nothing is probed. No share, price, amount, address, key or platform origin leaves this module.

s is the app module."""
import re

from common import machine as machinemod
from server import account_checks, cloud_desktop, i18n, mirror_models, model_channels

TOOLS = {"claude": "claude_code", "gpt": "codex", "gemini": "gemini"}
API_CHANNEL = "API 通道"

# a channel's status in 模型接入 -> (status, Chinese, English)
CHANNEL = {
    "active": ("ok", "可用", "Available"),
    "off": ("off", "已停用", "Disabled"),
    "paused": ("off", "已暂停", "Paused"),
    "not_connected": ("off", "未接入", "Not connected"),
    "expired": ("off", "已到期", "Expired"),
    "exhausted": ("quota", "额度已用完", "Quota used up"),
    "daily": ("quota", "已达今日上限", "Daily limit reached"),
    "unavailable": ("error", "不可用", "Unavailable"),
    "api_auth": ("error", "认证失败", "Authentication failed"),
    "unknown": ("error", "状态未知", "Unknown status"),
    "waiting": ("waiting", "连接中", "Connecting"),
}
KINDS = {"teamrelay": ("TeamRelay", "TeamRelay"), "bedrock": ("AWS Bedrock", "AWS Bedrock"), "azure": ("Azure", "Azure"),
         "anthropic": ("Anthropic", "Anthropic"), "openai": ("OpenAI", "OpenAI"), "image": ("图像", "Image"),
         "video": ("视频", "Video"), "other": ("其他", "Other")}

SUBSCRIPTION = ("subscription", "使用订阅账号", "Using subscription")
SITE_API = ("api", "使用本站 API", "Using site API")
OWN_API = ("api", "使用终端自带的 API", "Using the terminal's own API")
SIGNED_OUT = ("signed_out", "未登录", "Signed out")
LAPSED = ("signed_out", "登录失效", "Sign-in expired")
QUOTA = ("quota", "额度已用完", "Quota used up")
MISSING = ("off", "未安装", "Not installed")
NOT_CONNECTED = ("off", "未接入", "Not connected")
OFFLINE = ("offline", "终端离线", "Terminal offline")
UNKNOWN = ("unknown", "状态未知", "Unknown status")
_BEST = ("subscription", "api", "quota", "signed_out", "unknown", "offline", "off")


def full_view(s, user):
    """An admin, or the key an admin's own ROAN IDE was given, unless an admin limited that key to some projects
   . Everywhere else such a key acts as a member (app.key_identity). Here the page is the IDE's own,
    so its admin reads what the 概览 tells them; the key gets no other right."""
    if s._admin_role(user):
        return True
    if (user or {}).get("via") != "client" or (user.get("identity") or {}).get("role") != "admin":
        return False
    # connect_id: issued through the sign-in of the IDE. The app of a key is only what its last caller said it was.
    key = s.db.one("SELECT client_type, connect_id, client FROM client_keys WHERE id=?", user["client_id"])
    ide = key and key["client_type"] == "agent" and key["connect_id"] and key["client"] != "mobile"
    return bool(ide) and s.dispatcher_limit(user["client_id"]) is None


# ---- channels

def model_name(mid):
    """modelName of admin.html: a known id by its short name, anything else as it is."""
    if m := re.fullmatch(r"claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?(?:\[([^\]]*)\])?", mid, re.I):
        return m[1].capitalize() + " " + m[2] + (f".{m[3]}" if m[3] else "") + (" " + m[4].upper() if m[4] else "")
    if m := re.fullmatch(r"claude-(\d+)(?:-(\d))?-(opus|sonnet|haiku)(?:-\d{8}|-latest)?", mid, re.I):
        return m[3].capitalize() + " " + m[1] + (f".{m[2]}" if m[2] else "")
    if m := re.fullmatch(r"gpt-(\d[0-9a-z.]*)((?:-[a-z][a-z0-9]*)*?)(?:-\d{4}-\d{2}-\d{2})?", mid, re.I):
        return " ".join(["GPT", m[1], *(w[:1].upper() + w[1:] for w in m[2].split("-") if w)])
    return mid


def _kind(row, serves):
    """row: a channel this site added itself, or None for one the platform supplies (whose origin is not told)."""
    if serves and not set(serves) - {"image", "video"}:
        return "image" if "image" in serves else "video"
    if row and model_channels.provider(row) == "TeamRelay":
        return "teamrelay"
    vendor = row and row["vendor"]
    return vendor if vendor in KINDS else "other"


def _channel(cid, name, kind, status, serves):
    state, zh, en = CHANNEL.get(status, CHANNEL["unknown"])
    models = dict.fromkeys(m for names in serves.values() for m in names)
    label, label_en = KINDS[kind]
    return dict(id=cid, name=name, kind=kind, kind_label=label, kind_label_en=label_en, status=state, status_label=zh,
                status_label_en=en, serves=[k for k in model_channels.KINDS if k in serves],
                models=[dict(id=m, name=model_name(m)) for m in models])


def channels(s, user):
    day, cache = s.now()[:10], mirror_models.current(s.db)
    out = []
    for row in s.media.providers():
        if mirror_models.managed_id(row["id"]):
            continue
        seen = model_channels._pool_channel(row, day)
        status = "off" if not row["enabled"] or row.get("stopped") else seen["status"]
        out.append(_channel(row["id"], row["name"], _kind(row, seen["serves"]), status, seen["serves"]))
    if cache:
        for row in cache.public():
            out.append(_channel(row["id"], row["name"], _kind(None, row["serves"]), row["status"], row["serves"]))
        if not out and not cache.available():       # the 概览 has this one row until the platform has answered
            out.append(_channel("waiting", API_CHANNEL, "other", "waiting", {}))
    if full_view(s, user):
        return out
    # A name can hold a person's name, and a kind or a model list tells the channels apart.
    return [dict(name=API_CHANNEL, kind=None, **{k: ch[k] for k in ("status", "status_label", "status_label_en", "serves")})
            for ch in out]


# ---- terminals

def access(s, u, adapter, workers, online):
    """How orders for this tool run on this machine, from the same usage and the same judgement as the 概览."""
    if u is None:
        return NOT_CONNECTED
    if not online:
        return OFFLINE
    if "site_api" in u:             # app.cloud_pool_usage has decided
        return SITE_API if u["site_api"] else SIGNED_OUT
    health = u.get("health")
    if health == "missing":
        return MISSING
    if u.get("unused"):             # never signed in here
        return SITE_API if s.site_channel(adapter, workers) else SIGNED_OUT
    state = account_checks.state(u, False, True)
    if state == "disabled":
        return NOT_CONNECTED
    if state == "auth":
        return LAPSED
    if state == "quota":
        return QUOTA
    if state == "ok" or adapter != "gemini" and health == "ok" and not u["blocked"]:    # an old quota number is no fault
        return OWN_API if u.get("account_type") in ("api", "relay", "bedrock") else SUBSCRIPTION
    label = u.get("health_label") if health in s.HEALTH_BAD else None
    if not label:
        return UNKNOWN
    return "unknown", label, _english(label)


def _english(label):
    text = i18n.tr("en", label)
    return UNKNOWN[2] if i18n._CJK.search(text) else text


def _gemini(s, workers, user, full, allocation):
    """Each enrolled worker is an account of its own: the best one this caller may know about."""
    found = []
    for w in workers:
        if s.gemini_enabled(w) and (full or w["id"] in allocation or account_checks.owner(s, w, user)):
            found.append(access(s, s.gemini_usage(w), "gemini", [w], _online(s, w)))
    return min(found, key=lambda x: _BEST.index(x[0]), default=NOT_CONNECTED)


def _online(s, w):
    return s.worker_online(w) and w["status"] != "offline"


def _name(s, host, workers, note, info):
    """poolDisplayName of admin.html. note: None for who may not read it."""
    reported, named = info.get("computer_name"), info.get("cloud_name")
    label = machinemod.model_label(info.get("os"), info.get("model"), reported or host) or info.get("model") or ""
    if machinemod.is_cloud_host(host) or re.match(r".+? 云主机(?: · .+)?$", label):     # i18n-skip: reads a model label
        for name in (note, reported, named, *(w["name"] for w in workers)):
            if name and not re.search("cloud-[0-9a-f]{8}", name, re.I):
                return name
        return "云主机"
    return note or named or host


def _visible(s, user):
    """(the hosts GET /v1/workers lists for this caller, whether these are only the caller's own cloud desktops)"""
    if s.member_session(user) and not s.allowed_projects(user):
        mine = cloud_desktop.visible_ids(s, user)
        return {w["host"] for w in s.console_batch.current().table("workers") if w["id"] in mine}, True
    return {w["host"] for w in s.listed_workers(user)}, False


def terminals(s, user):
    user = user or {}
    shown, desktops = _visible(s, user)
    hosts = {host: h for host, h in s.slot_hosts().items() if host in shown and s.pool_policy(host)["state"] != "removed"}
    full, batch = full_view(s, user), s.console_batch.current()
    allocation = {} if full or desktops else s.gemini_capacity([w for h in hosts.values() for w in h["workers"]], user)
    out = []
    for host, h in hosts.items():
        row, workers = s.machine_row(host), h["workers"]
        usage = {u["adapter"]: u for u in s.pool_usage(host, h)}
        tools = {}
        for model, adapter in TOOLS.items():
            if adapter == "gemini":
                found = _gemini(s, workers, user, full, allocation)
            else:
                mine = [w for w in workers if adapter in s.adapters_of(w)]
                found = access(s, usage.get(adapter), adapter, mine, any(_online(s, w) for w in mine))
            tools[model] = dict(zip(("state", "label", "label_en"), found))
        note = (row["note"] or "").strip() if full else None
        out.append(dict(host=host, name=_name(s, host, workers, note, batch.row("machine_info", host) or {}),
                        number=None if desktops else row["num"],
                        type="cloud" if machinemod.is_cloud_host(host) else "physical", access=tools))
    out.sort(key=lambda t: (t["number"] is None, t["number"] or 0, t["host"]))
    return out


def view(s, user):
    """Inside a console_batch scope."""
    return dict(api_channels=channels(s, user), terminals=terminals(s, user))
