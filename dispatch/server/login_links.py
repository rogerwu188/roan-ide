"""Deployment-specific sign-in links. The public home and full /admin share the numbered guide.
Both full sign-in pages put the manual in the header.
An empty or invalid deployment address removes the link.
"""
from datetime import datetime, timezone
import os
import re
from html import escape
from typing import Optional
from urllib.parse import urlsplit

from common import config, deployment
from server import i18n, onboard, site_brand

RUSTDESK_SOURCE = "https://github.com/rustdesk/rustdesk"
DEFAULTS = {
    "ROAN_IDE_SOURCE_URL": "https://github.com/rogerwu188/roan-os",
    "ROAN_RUSTDESK_URL": "https://rustdesk.com/download",
    "ROAN_SIGNUP_URL": deployment.SIGNUP_URL,
    "ROAN_MANUAL_URL": "",
}
MANUAL_MARK = "<!-- LOGIN_MANUAL -->"
TRIAL_MARK = "<!-- LOGIN_TRIAL -->"
IMAGE_MARK = "<!-- LOGIN_IMAGE -->"
MARK = "<!-- LOGIN_RESOURCES -->"
SIGNUP_MARK = "<!-- LOGIN_SIGNUP -->"
FOOTER_MARK = "<!-- LOGIN_FOOTER -->"
IDE_SOURCE_MARK = "<!-- IDE_SOURCE -->"
GITHUB_ICON = ('<svg class="lrGh" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">'
               '<path fill="currentColor" d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 '
               '0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 '
               '1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15'
               '-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82'
               '.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 '
               '1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z"/></svg>')


def link(name: str) -> Optional[str]:
    """The configured address (default when unset), or None when empty / not an http(s) address."""
    value = os.environ.get(name, DEFAULTS[name]).strip()   # the env file is already in os.environ (load_env)
    if not value or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    return value if parsed.scheme in ("https", "http") and parsed.hostname else None


def _a(url: str, text: str, cls: str, icon: str = "", *, marker: str = "",
       lang="zh") -> str:
    attr = f" data-{marker}" if marker else ""
    label = escape(text)
    return f'<a{attr} class="{cls}" href="{escape(url)}" target="_blank" rel="noopener">{icon}{label}</a>'


def _card(key: str, step: int, title: str, desc: str, buttons: str, foot: str) -> str:
    tag = "div" if foot.startswith("<div") else "p"
    detail = f'<{tag} class="lrFoot">{foot}</{tag}>'
    return (f'<section class="lrCard" data-card="{key}" data-step="{step}" aria-label="{step}. {escape(title)}">'
            f'<h3 class="lrTitle"><span class="lrNum tn" aria-hidden="true">{step}</span>{escape(title)}</h3>'
            f'{detail if key == "pool" else ""}<p class="lrDesc">{escape(desc)}</p>'
            f'<div class="lrBtns">{buttons}</div>'
            f'{detail if key != "pool" else ""}</section>')


IDE_OPEN = '<button type="button" class="lrMini" id="loginIdeOpen">打开 ROAN IDE</button>'


def _ide_foot(src: Optional[str], admin: bool = False) -> str:
    """ROAN IDE, second and small: for programmers who want their own IDE. The download links (this computer's
    first, marked data-dl) are filled into #loginIdeBtns by the page; 「打开 ROAN IDE」 runs openIde
    (roan://login?server=<origin>, 1.5 s focus check, the note + this platform's download lit up when nothing opened).
    On /admin that button stands beside 登录后接入 instead."""
    gh = _a(src, "GitHub 开源 · MIT · 源自 Orca", "lrLink", GITHUB_ICON) if src else ""
    second = gh if admin else IDE_OPEN + gh
    return ('<div class="lrIde">'
            '<div class="lrIdeLine"><span class="lrIdeAsk">下载 ROAN IDE</span>'
            '<span class="lrIdeDl" id="loginIdeBtns"></span></div>'
            + (f'<div class="lrIdeLine">{second}</div>' if second else "") +
            '<p class="ideMiss" role="status" hidden>未检测到 ROAN IDE，请先安装。</p></div>')


def _built_in(kind, address):
    # Explicit destinations stay pinned, even if the operator chose the original URL.
    key = "ROAN_SIGNUP_URL" if kind == "SIGNUP" else f"ROAN_POOL_{kind}_URL"
    if key in os.environ:
        return False
    # Process defaults can also be customized.
    return address == deployment.DEFAULTS["AGENT_RUNTIME_DEFAULT_" + kind + "_URL"]


def _store_url(address, lang):
    locale = {"zh": "zh-CN", "ja": "ja"}.get(lang, "en")
    return address.replace("/zh-CN/", "/" + locale + "/", 1)


def _store_link(kind, address, label, cls, lang, switch):
    if not address:
        return ""
    built_in = _built_in(kind, address)
    return _a(_store_url(address, lang) if built_in else address, label, cls,
              marker="store" if built_in and switch else "", lang=lang)


def login_resources_html(admin: bool = False, *, public=False, brand=None, lang="zh") -> str:
    """The numbered connection guide shared by the public home page and full sign-in."""
    brand = brand or site_brand.DEFAULT
    steps = []
    src = link("ROAN_IDE_SOURCE_URL") if brand.sales == "all" else None
    # the tools people already use (Claude / Codex / Cursor / WorkBuddy …) connect after sign-in with
    # one copied command, nothing to install; ROAN IDE is the small line under it, for programmers.
    steps.append(("ide", "接入 AI 工具", "登录后，复制命令接入现有工具。",
                  '<button type="button" class="lrBtn primary" id="loginToolGo">登录后接入</button>'
                  + (IDE_OPEN if admin else ""), _ide_foot(src, admin)))
    rd = link("ROAN_RUSTDESK_URL")
    if brand.sales == "all":
        steps.append(("rustdesk", "远程管理", "通过 RustDesk 远程访问终端。",
                      _a(rd, "下载 RustDesk", "lrBtn primary") if rd else "",
                      _a(RUSTDESK_SOURCE, "GitHub 源代码", "lrLink", GITHUB_ICON)))
    else:
        steps.append(("rustdesk", "远程管理", "通过远程桌面访问终端。",
                      _a(rd, "下载远程桌面工具", "lrBtn primary") if rd else "", ""))
    cards = "".join(_card(key, n, *rest) for n, (key, *rest) in enumerate(steps, 1))
    heading = ('<section class="lgSteps" aria-label="接入">' if admin else
               '<section class="lgSteps" aria-labelledby="lgStepsTitle"><h2 class="lgStepsTitle" id="lgStepsTitle">接入指南</h2>')
    return heading + f'<div class="loginRes" id="loginRes" data-n="{len(steps)}">{cards}</div></section>'


def login_signup_html(lang="zh", *, switch=False) -> str:
    url = link("ROAN_SIGNUP_URL")
    anchor = _store_link("SIGNUP", url, "申请开通", "lgSignupLink", lang, switch)
    return f'<p class="lgSignup" id="loginSignup">{anchor}</p>' if anchor else ""


def login_footer_html(brand: Optional[site_brand.Brand] = None, *, admin: bool = False) -> str:
    brand = brand or site_brand.current()
    items = []
    manual, src = link("ROAN_MANUAL_URL"), link("ROAN_IDE_SOURCE_URL")
    if manual and not admin and brand.sales == "all":
        items.append(_a(manual, "用户手册", "lgFootLink"))
    if not brand.custom and brand.sales == "all":
        if src:
            items.append(_a(src, "ROAN OS 按 AGPL-3.0 开源，另有商业授权。", "lgFootLink"))
        if deployment.VENDOR_URL:
            items.append(_a(deployment.VENDOR_URL, deployment.VENDOR_NAME, "lgFootLink"))
        items.append(f"<span>© {datetime.now(timezone.utc).year} 3 Body Labs</span>")
    items.append('<span class="lgVer tn" id="loginRelease">版本号待分配</span>')
    return '<footer class="lgFoot" id="loginFoot">' + "".join(items) + "</footer>"


def ide_source_html(brand: Optional[site_brand.Brand] = None) -> str:
    """「开源代码 · GitHub」 with the IDE's licence, from the same ROAN_IDE_SOURCE_URL (empty / not http(s): no link at
    all; none on a mirror): the 接入 card (cloned out of <template id="wbIdeSrc">) and both download pages.
    MIT is the IDE's licence only; the dispatch center in the same repository has another one."""
    src = link("ROAN_IDE_SOURCE_URL")
    if not src or (brand or site_brand.current()).custom or not (onboard.primary_site() or config.self_managed()):
        return ""
    return (f'<a class="ideSrc" href="{escape(src)}" target="_blank" rel="noopener">{GITHUB_ICON}'
            '<span>开源代码 · GitHub</span><small class="ideLic">MIT 许可</small></a>')


TAGLINE = MIRROR_TAGLINE = site_brand.TAGLINE


def login_manual_html(fallback: str = "") -> str:
    manual = link("ROAN_MANUAL_URL") or fallback
    return _a(manual, "文档", "lgManual") if manual else ""


def login_image_html(brand: site_brand.Brand = site_brand.DEFAULT) -> str:
    image = "terminals-plain.webp" if brand.custom or brand.sales != "all" else "terminals.webp"
    return (f'<img class="lgShot" src="/admin/img/{image}" width="1200" height="779" '
            'alt="三台相连的终端" decoding="async" fetchpriority="high">')


def _login_forms(page: str, local: bool) -> str:
    """Keep the forms and their handlers together. Local copy stays out of shared language versions."""
    forms = r"  <!-- LOGIN_FORMS -->\n(.*?)  <!-- /LOGIN_FORMS -->\n"
    welcome = r"\n +/\* local-console\n(.*?)\n +/local-console \*/"
    hint = '  <div class="t" id="terminalLogin"></div>\n'
    page = re.sub(forms, hint if local else r"\1", page, flags=re.S)
    page = re.sub(welcome, r"\n\1" if local else "", page, flags=re.S)
    if local:
        return re.sub(r"/\* login-forms \*/.*?/\* /login-forms \*/", "", page, flags=re.S)
    # Strip inline markers and whole marker lines without changing the original HTML.
    return re.sub(r"\n +/\* /?login-forms \*/(?=\n)|/\* /?login-forms \*/", "", page)


def fill(page: str, brand: Optional[site_brand.Brand] = None, *,
         actions: Optional[tuple[str, str]] = None) -> str:
    """The /admin page with the signed-out parts filled in for this deployment."""
    brand = brand or site_brand.current()
    # start.py has no public host. An independent server with a domain still uses email.
    local = config.standalone() and not config.get("AGENT_RUNTIME_PUBLIC_HOST")
    page = _login_forms(page, local)
    if not onboard.primary_site() or brand != site_brand.DEFAULT:
        page = page.replace("<wbr>".join(TAGLINE), "".join(MIRROR_TAGLINE))   # translate the mirror subtitle as one text
    page = page.replace(IDE_SOURCE_MARK, ide_source_html(brand))
    if brand.simple:
        for mark in (MANUAL_MARK, TRIAL_MARK, IMAGE_MARK, SIGNUP_MARK, MARK, FOOTER_MARK):
            page = page.replace(mark, "")
        return page
    public_links = brand.sales == "all"
    header, hero = (actions or (login_manual_html(), "")) if public_links else ("", "")
    resources = "" if local else login_resources_html(admin=True, brand=brand)
    return (page.replace(MANUAL_MARK, header).replace(TRIAL_MARK, hero).replace(IMAGE_MARK, login_image_html(brand))
            .replace(SIGNUP_MARK, login_signup_html(switch=True) if public_links else "").replace(MARK, resources)
            .replace(FOOTER_MARK, login_footer_html(brand, admin=True)))
