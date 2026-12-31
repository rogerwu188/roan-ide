"""Public ROAN OS pages. Only the configured primary may serve these documents."""
import json
import re
from functools import lru_cache
from html import escape
from pathlib import Path

from starlette.datastructures import MutableHeaders

from common import config
from server import i18n, ide_download_page, login_links, onboard, self_host_release

ORIGIN = "https://" + onboard.PRIMARY_HOST
PATHS = {"zh": "/", "en": "/en", "ko": "/ko", "es": "/es"}
LANGS = {"zh": "zh-CN", "en": "en", "ko": "ko", "es": "es"}
NAMES = {"zh": "中文", "en": "English", "ko": "한국어", "es": "Español"}  # i18n-skip
IMAGE = "/admin/img/login-hero.png"

TITLE = "ROAN OS｜企业自己的 Agent 算力中心"
DESCRIPTION = "ROAN OS 把企业的 AI 订阅账号、官方 API 和终端放在一起调度，任务自动分配，额度用完自动切换。"
DEFINITION = "ROAN OS 是企业 Agent 算力中心的调度系统，由 3 Body Labs 开发。它管理多台终端，把任务分给订阅账号或官方 API 执行。"
PRIVATE = {
    "PRIVATE_SCOPE": "发送给平台的只有运营数据：用量、对账凭证、余额与套餐查询、在线台数、版本号、站点域名和品牌名称，以及激活校验和更新检查。任务内容、对话、代码、文件和成员名单不发送给平台。",
    "PRIVATE_TITLE": "数据私有，全部由客户自己管理",
    "PRIVATE_SETUP": "可由平台开通，也可安装在自己的服务器上。",
    "PRIVATE_DATA": "自己部署时，数据、文件、成员和审计日志都由你管理。",
    "PRIVATE_SOURCE": "源码公开，商用需授权。",
    "PRIVATE_DETAILS": "自己部署时发送的数据",
}
FAQ_TITLE = "常见问题"
FAQ = (
    ("ROAN OS 是什么？",
     "ROAN OS 是企业用来管理 AI Agent 的调度系统。工程师在自己常用的工具里提交任务，ROAN OS 分给终端执行，再把结果送回来。"),
    ("可以接哪些模型？",
     "可以接 Claude、ChatGPT 和 Gemini 的订阅账号，也可以接 AWS Bedrock、Azure、Anthropic、OpenAI 和 Google 的官方 API。"),
    ("订阅账号和官方 API 能一起用吗？",
     "可以。企业可以设定先后顺序或比例，也可以让系统自动均衡。一边额度用完或连接失败，任务会自动转到另一边。"),
    # WorkBuddy and Trae still require manual MCP setup, unlike the connect.sh clients.
    ("终端从哪里来？",
     "可以购买或租用，也可以接入企业自己的电脑。"),
)


class NoIndex:
    """Opt in only at the public handler, never by matching a path prefix or a user agent."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def response(message):
            if message["type"] == "http.response.start" and not scope.get("roan.public"):
                MutableHeaders(scope=message)["X-Robots-Tag"] = "noindex, nofollow"
            await send(message)

        await self.app(scope, receive, response)


def robots() -> str:
    # Let crawlers read noindex on the sign-in shell. Private data still requires authentication.
    agents = ("*", "Googlebot", "Google-Extended", "OAI-SearchBot", "ChatGPT-User",
              "Claude-SearchBot", "Claude-User", "PerplexityBot", "Perplexity-User")
    return ("".join(f"User-agent: {bot}\n" for bot in agents)
            + "Allow: /\nDisallow: /v1/\nDisallow: /w/\nDisallow: /mcp\nDisallow: /install/\n"
            + f"\nSitemap: {ORIGIN}/sitemap.xml\n")


def sitemap() -> str:
    urls = "".join(f"  <url><loc>{ORIGIN}{path}</loc></url>\n" for path in PATHS.values())
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + urls + '</urlset>\n')


def llms() -> str:
    links = "".join(f"- [{NAMES[lang]}]({ORIGIN}{path})\n" for lang, path in PATHS.items())
    return f"# ROAN OS\n\n> {i18n.tr('en', DEFINITION)}\n\n{DEFINITION}\n\n## ROAN OS\n\n{links}"


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")


def _head(lang, definition, faq):
    url = ORIGIN + PATHS[lang]
    title, desc = i18n.tr(lang, TITLE), i18n.tr(lang, DESCRIPTION)
    org = {"@type": "Organization", "@id": "https://3bodylabs.ai/#organization",
           "name": "3 Body Labs", "url": "https://3bodylabs.ai"}
    app = {"@type": "SoftwareApplication", "name": "ROAN OS", "url": url,
           "applicationCategory": "BusinessApplication", "operatingSystem": "Web",
           "description": definition, "publisher": {"@id": org["@id"]}, "image": ORIGIN + IMAGE}
    questions = {"@type": "FAQPage", "inLanguage": LANGS[lang], "mainEntity": [
        {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in faq
    ]}
    graph = {"@context": "https://schema.org", "@graph": [org, app, questions]}
    tags = [f'<title>{escape(title, quote=False)}</title>',
            f'<meta name="description" content="{escape(desc)}">',
            f'<link rel="canonical" href="{url}">']
    for key, path in PATHS.items():
        tags.append(f'<link rel="alternate" hreflang="{LANGS[key]}" href="{ORIGIN}{path}">')
    tags.append(f'<link rel="alternate" hreflang="x-default" href="{ORIGIN}/">')
    for name, value in {
        "og:type": "website", "og:site_name": "ROAN OS", "og:url": url,
        "og:title": title, "og:description": desc, "og:image": ORIGIN + IMAGE,
        "og:locale": {"zh": "zh_CN", "en": "en_US", "ko": "ko_KR", "es": "es_ES"}[lang],
        "twitter:card": "summary_large_image", "twitter:title": title,
        "twitter:description": desc, "twitter:image": ORIGIN + IMAGE,
    }.items():
        attr = "property" if name.startswith("og:") else "name"
        tags.append(f'<meta {attr}="{name}" content="{escape(value)}">')
    tags.append(f'<script type="application/ld+json">{_json(graph)}</script>')
    return "\n".join(tags)


def _downloads(data):  # i18n-skip: the existing login and IDE download strings
    mac, win = data["mac"] or {}, data["win"] or {}
    links = [("mac", mac.get("url"), "Mac"), ("mac", mac.get("x64_url"), "Mac（Intel）"),
             ("win", win.get("url"), "Windows")]
    items = [f'<a class="lrDl" data-os="{os}" href="{escape(url)}" target="_blank" rel="noopener">{label}</a>'
             for os, url, label in links if url]
    if not items:
        return '<span class="lrNone" role="note">下载地址未配置，请联系管理员。</span>'
    result = "".join(items)
    if ide_download_page.has_trial_mac(mac.get("url"), mac.get("x64_url")):
        result += ('<span class="ideMacHint">Mac 无法验证应用时，选择「完成」 · '
                   '<a href="/v1/ide/downloads#mac-install" target="_blank" rel="noopener noreferrer">查看安装步骤</a></span>')
    return result


# Use only the login messages the signed-out form needs, never the console's dictionary.
MESSAGES = {  # i18n-skip
    "TOO_SOON": "每分钟限发一次，请使用最新验证码。", "TOO_MANY": "已达每小时发送上限，请稍后重试。",
    "BAD_EMAIL": "邮箱格式错误，请检查后重试。", "MAIL_NOT_CONFIGURED": "邮件服务未配置，请联系管理员。",
    "EMAIL_NOT_AUTHORIZED": "该邮箱未获授权，请联系管理员邀请。", "TOO_MANY_EMAILS": "尝试次数过多，请 10 分钟后重试。",
    "MAIL_SEND_FAILED": "邮件发送失败，请点重新发送或联系管理员。",
    "BAD_CODE": "验证码错误或已过期，请重新发送。", "invalid": "请输入 6 位数字验证码。",
    "failed": "连接失败，请稍后重试。", "sent": "验证码已发送至 {0}，请查收邮件。",
    "resent": "验证码已重新发送至 {0}。", "resend": "重新发送", "wait": "重新发送（{0} 秒）",
    "version": "版本 {0}", "released": "{0} · 发版于 {1}", "pending": "版本号待分配", "unknown": "未知",
    "update": "有新版本，点击刷新", "discard": "有未提交的内容，刷新后会丢失。确定刷新吗？",
}


@lru_cache(maxsize=1)
def _template():
    static = Path(__file__).parent / "static"
    # Both pages are self-contained under the inline-only script policy.
    admin = (static / "admin.html").read_text(encoding="utf-8")
    updates = re.search(r'<script id="pageUpdates">.*?</script>', admin, re.S)
    return (static / "home.html").read_text(encoding="utf-8").replace("<!-- PAGE_UPDATES -->", updates[0])


def render(lang: str, downloads: dict, commit: str = "unknown") -> str:
    definition = i18n.tr(lang, DEFINITION)
    faq = [(i18n.tr(lang, q), i18n.tr(lang, a)) for q, a in FAQ]
    guide = login_links.login_resources_html()
    guide = guide.replace('id="loginIdeBtns"></span>', f'id="loginIdeBtns">{_downloads(downloads)}</span>')
    # The guide numbers are part of the accessible names, not translation keys.
    guide = re.sub(r'aria-label="(\d+\. )([^"]+)"', lambda m: f'aria-label="{m[1]}{escape(i18n.tr(lang, m[2]))}"', guide)
    template = _template()
    if not self_host_release.on() or config.self_managed():
        template = re.sub(r'<!-- SELF_HOST -->.*?<!-- /SELF_HOST -->', "", template, flags=re.S)
    page = i18n.page(template, lang)
    parts = {
        login_links.MARK: i18n.page(guide, lang),
        login_links.SIGNUP_MARK: i18n.page(login_links.login_signup_html(), lang),
        login_links.FOOTER_MARK: i18n.page(login_links.login_footer_html(), lang),
        **{key: escape(i18n.tr(lang, value), quote=False) for key, value in PRIVATE.items()},
        "HEAD": _head(lang, definition, faq),
        "DEFINITION": escape(definition, quote=False),
        "FAQ_TITLE": escape(i18n.tr(lang, FAQ_TITLE)),
        "FAQ": "\n".join(f"<div><dt>{escape(q, quote=False)}</dt><dd>{escape(a, quote=False)}</dd></div>" for q, a in faq),
        "LANGUAGES": "".join(f'<option value="{path}"{" selected" if key == lang else ""}>{NAMES[key]}</option>'
                             for key, path in PATHS.items()),
        "LINKS": " · ".join(f'<a href="{path}" lang="{LANGS[key]}">{NAMES[key]}</a>' for key, path in PATHS.items()),
        "MESSAGES": _json({k: i18n.tr(lang, v) for k, v in MESSAGES.items()}),
        "RELEASE": _json(commit),
    }
    return re.sub(r"__(\w+)__|<!-- LOGIN_\w+ -->", lambda m: parts[m[1] or m[0]], page)
