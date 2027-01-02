"""Self-managed outbound mail. A private, atomically replaced JSON file is the only source of credentials."""
import json
import os
import re
import smtplib
import ssl
import stat
import tempfile
from dataclasses import asdict, dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

from common import config

TIMEOUT = 15
ERRORS = {
    "MAIL_CONFIG": "请检查发信服务器、端口、加密方式、账号、密码和发件人。",
    "MAIL_CREDS": "无法读写发信配置，请检查服务器上的文件和权限。",
    "MAIL_AUTH": "邮箱登录失败，请检查账号和密码。",
    "MAIL_TLS": "无法建立加密连接，请检查加密方式和服务器证书。",
    "MAIL_TIMEOUT": "发信超时，请稍后重试。",
    "MAIL_UNREACHABLE": "无法连接发信服务器，请检查地址和端口。",
    "MAIL_REJECTED": "邮件未发出，请检查发件人和收件人地址。",
}


class Problem(Exception):
    def __init__(self, code):
        super().__init__(ERRORS[code])
        self.code = code


def enabled():
    return config.self_managed() and (config.get("AGENT_RUNTIME_MAIL_BACKEND") or "smtp").lower() == "smtp"


def path():
    custom = config.get("AGENT_RUNTIME_SMTP_FILE")
    return Path(custom).expanduser() if custom else Path(config.get("AGENT_RUNTIME_DB")).expanduser().parent / "smtp.json"


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    encryption: str
    username: str
    sender: str
    password: str = field(repr=False)

    def public(self):
        return dict(host=self.host, port=self.port, encryption=self.encryption,
                    username=self.username, sender=self.sender)


def parse(raw, *, reuse=False):
    if (not isinstance(raw, dict) or set(raw) - set(Settings.__annotations__)
            or type(raw.get("port")) is not int or not 1 <= raw["port"] <= 65535):
        raise Problem("MAIL_CONFIG")
    for name in ("host", "encryption", "username", "sender", "password"):
        value = raw.get(name, "")
        if not isinstance(value, str) or len(value) > 512 or re.search(r"[\x00-\x1f\x7f]", value):
            raise Problem("MAIL_CONFIG")
    host = raw.get("host", "").strip().lower()
    encryption = raw.get("encryption", "").upper()
    username, sender = raw.get("username", "").strip(), raw.get("sender", "").strip()
    if (not re.fullmatch(r"[a-z0-9][a-z0-9.\-]{0,252}", host) or encryption not in ("SSL", "STARTTLS")
            or not username or not username.isascii() or not re.fullmatch(r"[\w.%+\-]+@[\w.\-]+", sender, re.ASCII)):
        raise Problem("MAIL_CONFIG")
    password = raw.get("password")
    if not password and reuse:
        saved = read()
        # Never send a saved password to a newly supplied endpoint or under a different identity.
        if saved and (host, raw["port"], encryption, username) == (
                saved.host, saved.port, saved.encryption, saved.username):
            password = saved.password
    if not password or not password.isascii():
        raise Problem("MAIL_CONFIG")
    return Settings(host, raw["port"], encryption, username, sender, password)


def read():
    try:
        with os.fdopen(os.open(path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            st = os.fstat(stream.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1
                    or stat.S_IMODE(st.st_mode) != 0o600 or st.st_size > 16384):
                raise Problem("MAIL_CREDS")
            return parse(json.load(stream))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        raise Problem("MAIL_CREDS") from None


def save(settings):
    target = path()
    try:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if target.is_symlink():
            raise Problem("MAIL_CREDS")
        with tempfile.NamedTemporaryFile("w", dir=target.parent, delete=False) as stream:
            try:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(asdict(settings), stream)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(stream.name, target)
            finally:
                Path(stream.name).unlink(missing_ok=True)
    except OSError:
        raise Problem("MAIL_CREDS") from None


def send(settings, to, subject, text, html=None, *, reply_to=None, attachments=()):
    if settings is None:
        raise Problem("MAIL_CREDS")
    try:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = settings.sender, to, subject
        if reply_to:
            msg["Reply-To"] = reply_to
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=settings.sender.partition("@")[2])
        msg.set_content(text)
        if html:
            msg.add_alternative(html, subtype="html")
        for name, content, kind in attachments:
            main, _, sub = kind.partition("/")
            msg.add_attachment(content, maintype=main, subtype=sub, filename=name)
        context = ssl.create_default_context()
        if settings.encryption == "SSL":
            client = smtplib.SMTP_SSL(settings.host, settings.port, timeout=TIMEOUT, context=context)
        else:
            client = smtplib.SMTP(settings.host, settings.port, timeout=TIMEOUT)
        with client:
            if settings.encryption == "STARTTLS":
                client.starttls(context=context)
            client.login(settings.username, settings.password)
            client.send_message(msg, from_addr=settings.sender, to_addrs=[to])
        return str(msg["Message-ID"])
    except smtplib.SMTPAuthenticationError:
        raise Problem("MAIL_AUTH") from None
    except (ssl.SSLError, smtplib.SMTPNotSupportedError):
        raise Problem("MAIL_TLS") from None
    except (smtplib.SMTPServerDisconnected, TimeoutError) as exc:
        timeout = isinstance(exc, TimeoutError) or isinstance(exc.__context__, TimeoutError)
        raise Problem("MAIL_TIMEOUT" if timeout else "MAIL_UNREACHABLE") from None
    except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused, ValueError):
        raise Problem("MAIL_REJECTED") from None
    except OSError:
        raise Problem("MAIL_UNREACHABLE") from None
