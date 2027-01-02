"""Transactional mail through AWS SES or, for self-managed sites, SMTP (server.smtp_mail).
SES uses API v2 SendEmail and SigV4 in the standard library (no boto3).

Configuration (scheduler machine only):
  AGENT_RUNTIME_SES_REGION     default us-west-2
  AGENT_RUNTIME_MAIL_FROM      default common/deployment.py; none = mail is off
  AGENT_RUNTIME_SES_CREDS      default ~/.config/agent-runtime/ses.env, holding
                               AWS_ACCESS_KEY_ID=... / AWS_SECRET_ACCESS_KEY=... (or "- AccessKey: ..." lines)
  AGENT_RUNTIME_SES_ENDPOINT   tests only (a local fake); default https://email.<region>.amazonaws.com
The secret never leaves this module: not in a return value, log line or exception.
"""
import base64
import hashlib
import hmac
import json
import re
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import formataddr, parseaddr
from html import escape
from pathlib import Path
from typing import Optional, Sequence
from urllib.parse import quote, urlsplit

import httpx

from common import config, deployment, tool_preview
from server import attach, project_board, site_brand, smtp_mail
from server.i18n import tr

SEND_PATH = "/v2/email/outbound-emails"


class MailError(Exception):
    """Trusted text only (never a credential, header or the provider's response body)."""

    def __init__(self, code: str, msg: str = ""):
        super().__init__(msg or code)
        self.code = code


# The primary site also writes to the customers of a mirror. (name, host) of that mirror while it does.
_behalf = ContextVar("mail_on_behalf", default=None)


@contextmanager
def on_behalf(name: str, host: str):
    """Mails built and sent inside carry this site's name and host, as if that site had sent them."""
    token = _behalf.set((name, host))
    try:
        yield
    finally:
        _behalf.reset(token)


def settings() -> dict:
    region = config.get("AGENT_RUNTIME_SES_REGION") or "us-west-2"
    sender = config.get("AGENT_RUNTIME_MAIL_FROM") or deployment.MAIL_FROM
    if sender and (_behalf.get() or site_brand.current().custom):
        sender = formataddr((short_name(), parseaddr(sender)[1]))
    elif sender and mirror_name() and "<" not in sender:
        sender = formataddr((mirror_name(), sender))
    return {"region": region, "from": sender,
            "endpoint": config.get("AGENT_RUNTIME_SES_ENDPOINT") or f"https://email.{region}.amazonaws.com",
            "creds": Path(config.get("AGENT_RUNTIME_SES_CREDS") or Path.home() / ".config/agent-runtime/ses.env").expanduser()}


def configured() -> bool:
    if smtp_mail.enabled():
        try:
            return smtp_mail.read() is not None
        except smtp_mail.Problem:
            return False
    s = settings()
    return bool(s["from"]) and s["creds"].is_file()


def _creds(path: Path) -> attach.Creds:
    try:
        return attach.load_creds(path)
    except attach.StorageError:
        raise MailError("MAIL_CREDS", "mail credential file is missing or incomplete") from None


def send(to: str, subject: str, text: str, html: Optional[str] = None, *, reply_to: Optional[str] = None,
         attachments: Sequence[tuple[str, bytes, str]] = ()) -> str:
    """Blocking. Returns a message id. Never propagate a provider's private diagnostics.
    attachments: (file name, content, "type/subtype")."""
    if smtp_mail.enabled():
        try:
            return smtp_mail.send(smtp_mail.read(), to, subject, text, html, **({"reply_to": reply_to} if reply_to else {}),
                                  **({"attachments": attachments} if attachments else {}))
        except smtp_mail.Problem as exc:
            raise MailError(exc.code) from None
    s = settings()
    p = urlsplit(s["endpoint"])
    if p.scheme != "https" and p.hostname not in ("127.0.0.1", "localhost"):
        raise MailError("MAIL_CONFIG", "mail endpoint must be https")
    creds = _creds(s["creds"])
    files = [dict(FileName=name, ContentType=kind, ContentDisposition="ATTACHMENT", ContentTransferEncoding="BASE64",
                  RawContent=base64.b64encode(content).decode()) for name, content, kind in attachments]
    body = json.dumps({"FromEmailAddress": s["from"], "Destination": {"ToAddresses": [to]},
                       **({"ReplyToAddresses": [reply_to]} if reply_to else {}),
                       "Content": {"Simple": {"Subject": {"Data": subject, "Charset": "UTF-8"},
                                              "Body": {"Text": {"Data": text, "Charset": "UTF-8"},
                                                       **({"Html": {"Data": html, "Charset": "UTF-8"}} if html else {})},
                                              **({"Attachments": files} if files else {})}}},
                      ensure_ascii=False).encode()
    t = datetime.now(timezone.utc)
    day, stamp = t.strftime("%Y%m%d"), t.strftime("%Y%m%dT%H%M%SZ")
    scope = f"{day}/{s['region']}/ses/aws4_request"
    ph = hashlib.sha256(body).hexdigest()
    headers = {"content-type": "application/json", "host": p.netloc, "x-amz-content-sha256": ph, "x-amz-date": stamp}
    signed = ";".join(sorted(headers))
    canonical = "\n".join(("POST", SEND_PATH, "", "".join(f"{h}:{headers[h]}\n" for h in sorted(headers)), signed, ph))
    to_sign = "\n".join(("AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()))
    k = ("AWS4" + creds._secret).encode()
    for v in (day, s["region"], "ses", "aws4_request"):
        k = hmac.digest(k, v.encode(), "sha256")
    sig = hmac.new(k, to_sign.encode(), "sha256").hexdigest()
    headers["authorization"] = f"AWS4-HMAC-SHA256 Credential={creds.access}/{scope}, SignedHeaders={signed}, Signature={sig}"
    try:
        r = httpx.post(f"{p.scheme}://{p.netloc}{SEND_PATH}", content=body, timeout=20,
                       headers={k: v for k, v in headers.items() if k != "host"})
    except httpx.HTTPError:
        raise MailError("MAIL_UNREACHABLE", "mail service unreachable") from None
    if r.status_code != 200:
        code = ""
        try:
            code = str(r.json().get("__type") or r.headers.get("x-amzn-errortype") or "")[:60]
        except ValueError:
            pass
        raise MailError("MAIL_REJECTED", f"mail service answered {r.status_code} {code}".strip())
    try:
        return str(r.json().get("MessageId", ""))
    except ValueError:
        return ""


def mask(email: str) -> str:
    """For log lines: r***@mail.example.com."""
    user, _, dom = email.partition("@")
    return (user[:1] + "***@" + dom) if dom else "***"


BRAND = site_brand.SUBTITLE
BRAND_EN = "Private Agent Compute Pool"
COMPANY = "3 Body Labs"
MAIN = deployment.PRIMARY_HOST
SITE = MAIN   # with no public host set; "" on a site that started empty (app.use_origin)

# Transactional mail: one table layout, inline styles only (Gmail / Outlook / iCloud strip <style>), a solid
# button that still works where CSS is limited, and a plain-text part with the same content.
_FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Hiragino Sans GB','Microsoft YaHei',Helvetica,Arial,sans-serif"
_INK, _BODY, _MUTED, _LINE, _ACCENT = "#111827", "#374151", "#6b7280", "#e5e7eb", "#111827"


def site() -> str:
    """The host in the footer: this site's own public host. The main site keeps its name among several."""
    if _behalf.get():
        return _behalf.get()[1]
    hosts = [h.strip().lower() for h in (config.get("AGENT_RUNTIME_PUBLIC_HOST") or "").split(",") if h.strip()]
    return SITE if not hosts or SITE in hosts else hosts[0]


def mirror_name() -> str:
    """2026-12-25: what a mirror sends carries its own name (its address without our domain) and neither ours nor our
    company's. "" on the main site, whose mails stay as they are."""
    if _behalf.get():
        return _behalf.get()[0]
    if site_brand.current().custom:
        return site_brand.current().name
    return host_name(site())


def host_name(host: str) -> str:
    return "" if host in ("", MAIN) else host.removesuffix("." + MAIN.partition(".")[2])


def brand_name(lang: str = "zh") -> str:
    return mirror_name() or tr(lang, BRAND)


def short_name() -> str:
    return mirror_name() or site_brand.OURS


def _signature() -> str:
    return mirror_name() or " · ".join(filter(None, (COMPANY, site())))


def _site_link() -> str:
    host = escape(site())
    return f'<a href="https://{host}" style="color:{_MUTED};text-decoration:underline">{host}</a> · ' if host else ""


_HTML_LANG = {"zh": "zh-CN", "en": "en", "ja": "ja", "ko": "ko", "es": "es"}


def _layout(preheader: str, title: str, body_html: str, footnote: str, lang: str = "zh") -> str:
    e, mirror = escape, mirror_name()
    tagline = "" if mirror else (f'\n<span style="font-weight:400;color:{_MUTED};letter-spacing:0">&nbsp;·&nbsp;'
                                 f'{e(brand_name(lang))}</span>')
    sender = f"{e(mirror)} · " if mirror else f"{COMPANY} · {_site_link()}"
    return f"""<!DOCTYPE html>
<html lang="{_HTML_LANG[lang]}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><meta name="supported-color-schemes" content="light"><title>{e(title)}</title></head>
<body style="margin:0;padding:0;background:#f4f5f7;-webkit-text-size-adjust:100%">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent">{e(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f4f5f7">
<tr><td align="center" style="padding:40px 16px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:560px;table-layout:fixed;overflow-wrap:anywhere;word-wrap:break-word">
<tr><td style="padding:0 4px 20px;font:600 15px/1 {_FONT};color:{_INK};letter-spacing:.06em">{e(short_name())}{tagline}</td></tr>
<tr><td style="background:#ffffff;border:1px solid {_LINE};border-radius:12px;padding:40px 40px 32px">
<h1 style="margin:0 0 20px;font:600 22px/1.4 {_FONT};color:{_INK}">{e(title)}</h1>
{body_html}
</td></tr>
<tr><td style="padding:24px 4px 0;font:12px/1.7 {_FONT};color:{_MUTED}">{footnote}<br>
{sender}{tr(lang, "此邮件由系统发送，请勿直接回复。")}</td></tr>
</table></td></tr></table></body></html>"""


def _p(html: str, color: str = _BODY, size: int = 15, margin: str = "0 0 16px") -> str:
    return f'<p style="margin:{margin};font:{size}px/1.7 {_FONT};color:{color}">{html}</p>'


def _button(url: str, label: str) -> str:
    u = escape(url)
    return (f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:28px 0">'
            f'<tr><td style="border-radius:8px;background:{_ACCENT}">'
            f'<a href="{u}" target="_blank" style="display:inline-block;padding:13px 28px;font:600 15px/1.3 {_FONT};'
            f'color:#ffffff;text-decoration:none;border-radius:8px">{escape(label)}</a></td></tr></table>')


def _fallback(url: str, lang: str = "zh") -> str:
    u, mirror = escape(url), mirror_name()
    return (f'<div style="margin:24px 0 0;padding-top:20px;border-top:1px solid {_LINE}">'
            + _p(tr(lang, "若按钮不可用，请打开以下链接：") if mirror else tr(lang, "若按钮不可用，请将以下链接复制到浏览器："), _MUTED, 13, "0 0 6px")
            + f'<p style="margin:0;font:13px/1.6 {_FONT};word-break:break-all">'
              f'<a href="{u}" style="color:{_BODY};text-decoration:underline">{tr(lang, "打开 {0}", escape(mirror)) if mirror else u}</a></p></div>')


def _who(by: str, contact: str = "", lang: str = "zh") -> str:
    return tr(lang, "{0}（{1}）", by, contact) if contact and contact.lower() != by.lower() else by


def _strong(text: str) -> str:
    return f'<strong style="color:{_INK}">{escape(text)}</strong>'


# Every mail takes the reader's language (zh / en / ja / es / ko); the words are in server/static/i18n/.
def code_mail(code: str, minutes: int, lang: str = "zh") -> tuple[str, str, str]:
    brand = brand_name(lang)
    note = tr(lang, "如非本人操作，请忽略此邮件。")
    subject = tr(lang, "{0} 是登录验证码 · {1}", code, brand)
    text = (tr(lang, "{0} 登录验证码：{1}", brand, code) + "\n\n"
            + tr(lang, "{0} 分钟内有效，仅可使用一次。", minutes) + f"\n{note}\n\n{_signature()}")
    body = (_p(tr(lang, "请在登录页输入以下验证码："))
            + f'<p style="margin:8px 0 24px;font:600 34px/1.2 {_FONT};letter-spacing:10px;color:{_INK}">{escape(code)}</p>'
            + _p(tr(lang, "验证码 {0} 分钟内有效，仅可使用一次。", minutes), _MUTED, 14))
    html = _layout(tr(lang, "验证码 {0}，{1} 分钟内有效", code, minutes), tr(lang, "登录验证码"), body, note, lang)
    return subject, text, html


def trial_code_mail(code: str, seconds: int, site: str, lang: str = "zh") -> tuple[str, str, str]:
    """Same message for new, invited and existing addresses. No link or account information."""
    title = tr(lang, "扫码试用邮箱验证")
    intro = tr(lang, "正在为 {0} 验证试用或登录申请。", mirror_name() or site)
    expiry = (tr(lang, "验证码 {0} 分钟内有效，仅可使用一次。请勿转发。", seconds // 60) if seconds % 60 == 0
              else tr(lang, "验证码 {0} 秒内有效，仅可使用一次。请勿转发。", seconds))
    note = tr(lang, "如非本人操作，请忽略此邮件。")
    body = (_p(escape(intro))
            + f'<p style="font:600 34px/1.2 {_FONT};letter-spacing:10px;color:{_INK}">{escape(code)}</p>'
            + _p(expiry, _MUTED, 14))
    return (f"{title} · {brand_name(lang)}", f"{intro}\n\n{tr(lang, '验证码：{0}', code)}\n\n{expiry}\n{note}",
            _layout(title, title, body, note, lang))


def trial_approved_mail(url: str, lang: str) -> tuple[str, str, str]:
    title = tr(lang, "你的试用申请已通过")
    intro = tr(lang, "登录时输入本邮箱地址，获取 6 位验证码。")
    body = _p(intro) + _button(url, tr(lang, "前往登录")) + _fallback(url, lang)
    return title, f"{title}\n\n{intro}\n{url}", _layout(title, title, body, "", lang)


def trial_notice_mail(url: str, lang: str) -> tuple[str, str, str]:
    title = tr(lang, "有新的试用申请等待审批")
    intro = tr(lang, "请到「成员与接入」的「扫码试用」查看申请。")
    body = _p(intro) + _button(url, tr(lang, "查看申请")) + _fallback(url, lang)
    return title, f"{intro}\n{url}", _layout(title, title, body, "", lang)


# engineers work in ROAN IDE; its download links are on the workbench (from ROAN_IDE_DOWNLOADS)
IDE_LINE = "登录后可在「接入工具」下载 ROAN IDE。"


def ide_line(lang: str = "zh") -> str:
    return tr(lang, IDE_LINE).replace("ROAN IDE", "IDE") if mirror_name() else tr(lang, IDE_LINE)


def invite_mail(url: str, by: str, role_label: str, by_contact: str = "", lang: str = "zh") -> tuple[str, str, str]:
    who, brand, role = _who(by, by_contact, lang), brand_name(lang), tr(lang, role_label)
    line, note = ide_line(lang), tr(lang, "如不认识邀请人，请忽略此邮件。")
    subject = tr(lang, "{0} 邀请你加入 {1}", by, brand)
    text = (tr(lang, "{0} 已将你添加为 {1} 的{2}。", who, brand, role) + "\n\n"
            + tr(lang, "打开 {0}，输入本邮箱地址，使用收到的 6 位验证码登录。", url)
            + f"\n{line}\n\n{note}\n\n{_signature()}")
    body = (_p(tr(lang, "{0} 已将你添加为 {1} 的{2}。", _strong(who), brand, escape(role)))
            + _p(tr(lang, "登录时输入本邮箱地址，获取 6 位验证码。"))
            + _p(escape(line), _MUTED, 14)
            + _button(url, tr(lang, "前往登录")) + _fallback(url, lang))
    html = _layout(tr(lang, "{0} 已将你添加为{1}", by, role), tr(lang, "已加入团队"), body, note, lang)
    return subject, text, html


def invitation_mail(url: str, by: str, to: str = "", expires_at: str = "", by_contact: str = "",
                    lang: str = "zh") -> tuple[str, str, str]:
    who, brand = _who(by, by_contact, lang), brand_name(lang)
    subject = tr(lang, "{0} 邀请你加入 {1}", by, brand)
    until = ""
    if expires_at:
        try:
            until = datetime.fromisoformat(expires_at.replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        except ValueError:
            until = ""
    valid = (tr(lang, "邀请 72 小时内有效（至 {0}），仅可使用一次", until) if until
             else tr(lang, "邀请 72 小时内有效，仅可使用一次"))
    only = tr(lang, "，仅限 {0} 本人使用", to) if to else ""
    stop = tr(lang, "。")
    line, note = ide_line(lang), tr(lang, "如不认识邀请人或无意加入，请忽略此邮件。")
    intro = tr(lang, "接受邀请后，可使用本邮箱登录、创建项目，并在已接入的工具中向团队算力池提交任务。")
    text = (tr(lang, "{0} 邀请你加入 {1}。", who, brand) + ("" if lang in ("zh", "ja") else " ") + f"{intro}\n{line}\n\n"
            + tr(lang, "接受邀请：{0}", url) + f"\n\n{valid}{only}{stop}\n{note}\n\n{_signature()}")
    body = (_p(tr(lang, "{0} 邀请你加入 {1}。", _strong(who), brand))
            + _p(intro)
            + _p(escape(line), _MUTED, 14)
            + _button(url, tr(lang, "接受邀请"))
            + _p(escape(valid + only) + stop, _MUTED, 13, "0")
            + _fallback(url, lang))
    html = _layout(subject, tr(lang, "邀请你加入团队"), body, note, lang)
    return subject, text, html


DIGEST_LIMIT = 5
# A mail subject can appear on a lock screen. In addition to the board's redaction, omit addresses,
# short-lived codes and everything after a credential label, even when it was split with whitespace.
_PRIVATE = re.compile(  # i18n-skip
    r"(?:[a-z][a-z0-9+.-]*:)?//|localhost|@|(?:[\w-]+\.)+(?:internal|local(?:domain)?|lan|corp|intranet)\b"
    r"|(?:\d{1,3}\.){3}\d{1,3}|(?:[a-f0-9]{0,4}:){2,}|[\w.-]+:\d{2,5}\b|[/\\](?:home|root|etc|var|users)[/\\]"
    r"|(?<![a-z0-9])(?:\d[ -]?){5}\d(?![a-z])|\bcode\s*[:=]?\s*\d{4}|(?:验证码|校验码|动态码|密钥|秘钥|密码|口令|令牌|인증\s*코드|비밀번호"
    r"|código de (?:verificación|acceso)|contraseña|(?:verification|login|security|one.time)[ _-]?code"
    r"|\b(?:otp|bearer|(?:api|access)[ _-]?key|token|secret|password|passcode|pin)\b)\s*(?:[:=]|是|为|\s+[\w-])"
    r"|(?:ark|ecc|eci|enr|wkt|trial)_[a-z0-9_-]{6,}|[a-z0-9_-]{32,}", re.I)


def _mail_field(value: str, fallback: str) -> str:
    value = unicodedata.normalize("NFKC", value or "")
    value = "".join(c for c in value if unicodedata.category(c) != "Cf")
    value = " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", value).split())
    value = tool_preview.redact_text(project_board.scrub(value))
    for hidden in ("（邮箱已隐藏）", "（密钥已隐藏）", tool_preview.MASK):
        value = value.replace(hidden, "…")
    if found := _PRIVATE.search(value):
        value = value[:found.start()].rstrip() + "…"
    return value[:200] if value.strip("… ") else fallback


def digest_mail(items: list[dict], lang: str = "zh", *, total: Optional[int] = None) -> tuple[str, str, str]:
    """One safe, site-local workbench link per delivery. No request body or login token in the mail."""
    n = total or len(items)
    host, brand = site(), short_name()
    label = tr(lang, "查看并处理")
    sections, plain = [], []
    for i, item in enumerate(items[:DIGEST_LIMIT]):
        sender = _mail_field(item["submitter"], tr(lang, "项目成员"))
        project = _mail_field(item["project"], tr(lang, "项目"))
        title = _mail_field(item["title"], tr(lang, "{0} 发来的消息", sender))
        if not i:
            first = title
        at = datetime.fromisoformat(item["arrived"].replace("Z", "+00:00"))
        stamp = at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        fields = [tr(lang, "项目：{0}", project), tr(lang, "发起人：{0}", sender), stamp]
        url = f"https://{host}/admin#workbench/inbox/{quote(item['id'], safe='')}" if host else ""
        action = tr(lang, item["action"])
        lines = [title, *fields, action]
        if url:
            lines.extend([label, url])
        plain.append("\n".join(lines))
        block = _p(_strong(title), size=17, margin="0 0 8px") if n > 1 else ""
        block += _p("<br>".join(map(escape, fields)), _MUTED, 14, "0 0 12px") + _p(escape(action))
        if url:
            block += _button(url, label)
        sections.append(block)
    count = tr(lang, "共 {0} 条新消息", n)
    subject = " · ".join([first, count, brand] if n > 1 else [first, brand])
    text = (count + "\n\n" if n > 1 else "") + "\n\n".join(plain)
    body = f'<div style="border-top:1px solid {_LINE};margin:0 0 24px"></div>'.join(sections)
    if n > DIGEST_LIMIT:
        more = tr(lang, "其余 {0} 条请在工作台查看。", n - DIGEST_LIMIT)
        text += "\n\n" + more
        body += _p(escape(more), _MUTED, 14)
    html = _layout(tr(lang, items[0]["action"]), count if n > 1 else first, body,
                   tr(lang, "你已开启新消息提醒。"), lang)
    return subject, text + "\n\n" + _signature(), html


def team_mail(url, by, contact, projects, added, lang):
    title = tr(lang, "项目邀请")
    who = _who(by, contact, lang)
    line = (tr(lang, "{0} 已将你加入以下项目。", who) if added else
            tr(lang, "{0} 邀请你加入以下项目。", who))
    intro = tr(lang, "登录时输入本邮箱地址，获取 6 位验证码。")
    names = ", ".join(projects)
    body = (_p(escape(line)) + _p(_strong(names)) + _p(intro)
            + _button(url, tr(lang, "前往登录")) + _fallback(url, lang))
    return title, f"{line}\n{names}\n\n{intro}\n{url}", _layout(title, title, body, "", lang)


