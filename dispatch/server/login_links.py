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

CLOUD_USD = "79"
RENT_USD = "99"

RUSTDESK_SOURCE = "https://github.com/rustdesk/rustdesk"
DEFAULTS = {
    "ROAN_IDE_SOURCE_URL": "https://github.com/rogerwu188/roan-ide",
    "ROAN_RUSTDESK_URL": "https://rustdesk.com/download",
    "ROAN_POOL_RENT_URL": deployment.RENT_URL,
    "ROAN_POOL_BUY_URL": deployment.BUY_URL,
    "ROAN_POOL_CENTER_URL": deployment.CENTER_URL,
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
       price="", lang="zh") -> str:
    attr = f" data-{marker}" if marker else ""
    label = escape(text)
    if price:
        rate = escape(i18n.tr(lang, "${0} / 月", price))
        label = (f'<span class="lrName">{label}</span>'
                 f'<span class="lrRate tn" data-usd="{price}" data-i18n-skip>{rate}</span>')
    return f'<a{attr} class="{cls}" href="{escape(url)}" target="_blank" rel="noopener">{icon}{label}</a>'


def _card(key: str, step: int, title: str, desc: str, buttons: str, foot: str) -> str:
    tag = "div" if foot.startswith("<div") else "p"
    return (f'<section class="lrCard" data-card="{key}" data-step="{step}" aria-label="{step}. {escape(title)}">'
            f'<h3 class="lrTitle"><span class="lrNum tn" aria-hidden="true">{step}</span>{escape(title)}</h3>'
            f'<p class="lrDesc">{escape(desc)}</p>'
            f'<div class="lrBtns">{buttons}</div>'
            f'<{tag} class="lrFoot">{foot}</{tag}></section>')


IDE_OPEN = '<button type="button" class="lrMini" id="loginIdeOpen">打开 ROAN IDE</button>'


def _ide_foot(src: Optional[str], admin: bool = False) -> str:
    """ROAN IDE, second and small: for programmers who want their own IDE. The download links (this computer's
    first, marked data-dl) are filled into #loginIdeBtns by the page; 「打开 ROAN IDE」 runs openIde
    (roan://login?server=<origin>, 1.5 s focus check, the note + this platform's download lit up when nothing opened).
    On /admin that button stands beside 登录后接入 instead."""
    gh = _a(src, "ROAN IDE 源码 · MIT · 源自 Orca", "lrLink", GITHUB_ICON) if src else ""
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


def _store_link(kind, address, label, cls, lang, switch, *, price=""):
    if not address:
        return ""
    built_in = _built_in(kind, address)
    return _a(_store_url(address, lang) if built_in else address, label, cls,
              marker="store" if built_in and switch else "", price=price, lang=lang)


def rental_url(lang):
    """Use the localized rental page unless the deployment has its own address."""
    address = link("ROAN_POOL_RENT_URL")
    if not address:
        return None
    return _store_url(address, lang) if _built_in("RENT", address) else address




def _inquiry_url(plan, lang="zh"):
    path = "/" if lang == "zh" else "/" + lang
    address = f"https://{deployment.PRIMARY_HOST}{path}?plan={plan}"
    project = config.get("AGENT_RUNTIME_PROJECT") or ""
    if not onboard.primary_site() or project.startswith("pool-"):
        site = project[5:] if project.startswith("pool-") else (config.get("AGENT_RUNTIME_PUBLIC_HOST") or "").split(".")[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", site):
            address += "&from=" + site
    return address


def purchase_url(plan, lang, brand):
    """Where a site without its own public home sends ?plan=cloud and ?plan=metal."""
    address = link("ROAN_POOL_RENT_URL")
    if address and _built_in("RENT", address) and not brand.custom and deployment.PRIMARY_HOST:
        return _inquiry_url(plan, lang)
    return rental_url(lang)


def _center_link(address, public, brand, lang, primary):
    if not address:
        return ""
    enabled = _built_in("CENTER", address) and (public or (not brand.custom and deployment.PRIMARY_HOST))
    if enabled and public:
        address = _store_url(address, lang)
    elif enabled:
        address = _inquiry_url("center")
    cls = "lrBtn primary lrCenter" if primary else "lrBtn lrCenter"
    return _a(address, "自建（100 台起）", cls, marker="center" if enabled else "")


def _own_computer(public, brand):
    if brand.custom or not deployment.PRIMARY_HOST:
        return "也可以接入自己的电脑"
    path = "/try?from=home-own"
    text = "也可以接入自己的电脑，免费试用"
    if public:
        return f'<a class="lrLink" href="{path}">{text}</a>'
    origin = "" if onboard.primary_site() else "https://" + deployment.PRIMARY_HOST
    return _a(origin + path, text, "lrLink")


def login_resources_html(admin: bool = False, *, public=False, brand=None, lang="zh") -> str:
    """The numbered connection guide shared by the public home page and full sign-in."""
    brand = brand or site_brand.DEFAULT
    steps = []
    rent, center = link("ROAN_POOL_RENT_URL"), link("ROAN_POOL_CENTER_URL")
    if rent or center:
        # Like the center dialog, purchases link to the primary site only on unbranded sign-in pages.
        if rent and (public or (not brand.custom and deployment.PRIMARY_HOST)):
            cloud = "?plan=cloud" if public else _inquiry_url("cloud")
            buttons = _a(cloud, "云主机 · 虚拟机", "lrBtn primary lrCloud", marker="cloud",
                         price=CLOUD_USD, lang=lang)
            in_site = _built_in("RENT", rent)
            metal = ("?plan=metal" if public else _inquiry_url("metal")) if in_site else rental_url(lang)
            buttons += _a(metal, "物理机 · Mini PC", "lrBtn primary lrRent", marker="metal" if in_site else "",
                          price=RENT_USD, lang=lang)
            desc = "租云主机或物理机，也可以自建。" if center else "租云主机或物理机。"
        else:
            buttons = _store_link("RENT", rent, "按月租用", "lrBtn primary lrRent", lang, not public)
            desc = "按月租，或者自己建。"
        buttons += _center_link(center, public, brand, lang, primary=not rent)
        steps.append(("pool", "获取终端", desc, buttons, _own_computer(public, brand)))
    src = link("ROAN_IDE_SOURCE_URL")
    # the tools people already use (Claude / Codex / Cursor / WorkBuddy …) connect after sign-in with
    # one copied command, nothing to install; ROAN IDE is the small line under it, for programmers.
    steps.append(("ide", "接入 AI 工具", "登录后，复制命令接入现有工具。",
                  '<button type="button" class="lrBtn primary" id="loginToolGo">登录后接入</button>'
                  + (IDE_OPEN if admin else ""), _ide_foot(src, admin)))
    rd = link("ROAN_RUSTDESK_URL")
    steps.append(("rustdesk", "远程管理", "通过 RustDesk 远程访问终端。",
                  _a(rd, "下载 RustDesk", "lrBtn primary") if rd else "",
                  _a(RUSTDESK_SOURCE, "GitHub 源代码", "lrLink", GITHUB_ICON)))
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
    if manual and not admin:
        items.append(_a(manual, "用户手册", "lgFootLink"))
    if src and not brand.custom:
        items.append(_a(src, "调度中心源码公开 · 商用需授权", "lgFootLink"))
    if not brand.custom:
        if deployment.VENDOR_URL:
            items.append(_a(deployment.VENDOR_URL, deployment.VENDOR_NAME, "lgFootLink"))
        items.append(f"<span>© {datetime.now(timezone.utc).year} 3 Body Labs</span>")
    items.append('<span class="lgVer tn" id="loginRelease">版本号待分配</span>')
    return '<footer class="lgFoot" id="loginFoot">' + "".join(items) + "</footer>"


def ide_source_html(brand: Optional[site_brand.Brand] = None) -> str:
    """「源代码 · GitHub」 with the IDE's licence, from the same ROAN_IDE_SOURCE_URL (empty / not http(s): no link at
    all; none on a mirror): the 接入 card (cloned out of <template id="wbIdeSrc">) and both download pages.
    MIT is the IDE's licence only; the dispatch center in the same repository has another one."""
    src = link("ROAN_IDE_SOURCE_URL")
    if not src or (brand or site_brand.current()).custom or not (onboard.primary_site() or config.self_managed()):
        return ""
    return (f'<a class="ideSrc" href="{escape(src)}" target="_blank" rel="noopener">{GITHUB_ICON}'
            '<span>源代码 · GitHub</span><small class="ideLic">MIT 许可</small></a>')


TAGLINE, MIRROR_TAGLINE = ("分布式智能体", "算力池任务调度中心"), ("企业专属 Agent ", "算力池调度中心")   # where it may break


def login_manual_html(fallback: str = "") -> str:
    manual = link("ROAN_MANUAL_URL") or fallback
    return _a(manual, "文档", "lgManual") if manual else ""


def login_image_html(brand: site_brand.Brand = site_brand.DEFAULT) -> str:
    image = "terminals-plain.webp" if brand.custom else "terminals.webp"
    return (f'<img class="lgShot" src="/admin/img/{image}" width="1200" height="779" '
            'alt="三台相连的终端" decoding="async" fetchpriority="high">')


def fill(page: str, brand: Optional[site_brand.Brand] = None, *,
         actions: Optional[tuple[str, str]] = None) -> str:
    """The /admin page with the signed-out parts filled in for this deployment."""
    brand = brand or site_brand.current()
    if not onboard.primary_site() or brand != site_brand.DEFAULT:
        for at in ("", "<wbr>"):
            page = page.replace(at.join(TAGLINE), "".join(MIRROR_TAGLINE))   # whole: the languages translate it as one text
    page = page.replace(IDE_SOURCE_MARK, ide_source_html(brand))
    if brand.simple:
        for mark in (MANUAL_MARK, TRIAL_MARK, IMAGE_MARK, SIGNUP_MARK, MARK, FOOTER_MARK):
            page = page.replace(mark, "")
        return page
    header, hero = actions or (login_manual_html(), "")
    return (page.replace(MANUAL_MARK, header).replace(TRIAL_MARK, hero).replace(IMAGE_MARK, login_image_html(brand))
            .replace(SIGNUP_MARK, login_signup_html(switch=True)).replace(MARK, login_resources_html(admin=True, brand=brand))
            .replace(FOOTER_MARK, login_footer_html(brand, admin=True)))
