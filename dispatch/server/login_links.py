"""the signed-out page's server-filled parts.

- 申请开通 link under the sign-in form (ROAN_SIGNUP_URL);
- 接入指南: ① 获取终端 (ROAN_POOL_RENT_URL / BUY / CENTER) ② 接入 AI 工具: the tools people already use first
  (登录后复制一条命令接入); ROAN IDE only as a small line for programmers (ROAN_IDE_SOURCE_URL; the download links come
  from GET /v1/ide/downloads = ROAN_IDE_DOWNLOADS, filled by the page, with 「打开 ROAN IDE」 = openIde)
  ③ 远程管理 (ROAN_RUSTDESK_URL);
- the footer line: 用户手册 (ROAN_MANUAL_URL) · GitHub (ROAN_IDE_SOURCE_URL) · Provider · © · 版本 (filled by the page).

Addresses come from the deployment (each mirror sets its own); an empty value hides that button / link, and the
获取终端 card disappears when all three of its addresses are empty (the remaining steps are renumbered).
No fastapi import: app.py calls fill() when it serves /admin."""
import os
from html import escape
from typing import Optional
from urllib.parse import urlsplit

from common import deployment
from server import onboard, site_brand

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


def _a(url: str, text: str, cls: str, icon: str = "") -> str:
    return f'<a class="{cls}" href="{escape(url)}" target="_blank" rel="noopener">{icon}{escape(text)}</a>'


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


def login_resources_html(admin: bool = False) -> str:
    """接入指南: 获取终端 → 接入开发工具（或下载 ROAN IDE）→ 远程管理, numbered in the order shown.
    admin: the markup /admin's own design needs; the public home page takes the default."""
    rent_cls, buy_cls = (" lrRent", " lrBuy") if admin else ("", "")
    steps = []
    rent, buy, center = (link(k) for k in ("ROAN_POOL_RENT_URL", "ROAN_POOL_BUY_URL", "ROAN_POOL_CENTER_URL"))
    if rent or buy or center:
        btns = (_a(rent, "租用裸金属", "lrBtn primary" + rent_cls) if rent else "") + \
               (_a(buy, "购买终端", ("lrBtn" if rent else "lrBtn primary") + buy_cls) if buy else "")
        steps.append(("pool", "获取终端", "租用或购买终端，组建算力池。", btns,
                      _a(center, "算力中心方案（100 台起）", "lrLink") if center else ""))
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
    return (f'<section class="lgSteps" aria-labelledby="lgStepsTitle"><h2 class="lgStepsTitle" id="lgStepsTitle">接入指南</h2>'
            f'<div class="loginRes" id="loginRes" data-n="{len(steps)}">{cards}</div></section>')


def login_signup_html() -> str:
    url = link("ROAN_SIGNUP_URL")
    return ('<p class="lgSignup" id="loginSignup">' + _a(url, "申请开通", "lgSignupLink") + "</p>") if url else ""


def login_footer_html(brand: Optional[site_brand.Brand] = None) -> str:
    brand = brand or site_brand.current()
    items = []
    manual, src = link("ROAN_MANUAL_URL"), link("ROAN_IDE_SOURCE_URL")
    if manual:
        items.append(_a(manual, "用户手册", "lgFootLink"))
    if src and not brand.custom:
        items.append(_a(src, "调度中心源码公开 · 商用需授权", "lgFootLink"))
    if not brand.custom:
        if deployment.VENDOR_URL:
            items.append(_a(deployment.VENDOR_URL, deployment.VENDOR_NAME, "lgFootLink"))
        items.append("<span>© 2026 3 Body Labs</span>")
    items.append('<span class="lgVer tn" id="loginRelease">版本号待分配</span>')
    return '<footer class="lgFoot" id="loginFoot">' + "".join(items) + "</footer>"


def ide_source_html(brand: Optional[site_brand.Brand] = None) -> str:
    """「源代码 · github.com/…」 in the 接入工具 drawer's ROAN IDE line, from the same ROAN_IDE_SOURCE_URL
    (empty / not http(s): no link at all). The page clones it out of <template id="wbIdeSrc">."""
    src = link("ROAN_IDE_SOURCE_URL")
    if not src or (brand or site_brand.current()).custom:
        return ""
    parts = urlsplit(src)
    shown = (parts.hostname or "") + parts.path.rstrip("/")
    return _a(src, "源代码 · " + shown, "ideSrc", GITHUB_ICON)


TAGLINE, MIRROR_TAGLINE = ("分布式智能体", "算力池任务调度中心"), ("企业专属 Agent ", "算力池调度中心")   # where it may break


def fill(page: str, brand: Optional[site_brand.Brand] = None) -> str:
    """The /admin page with the signed-out parts filled in for this deployment."""
    brand = brand or site_brand.current()
    if not onboard.primary_site() or brand != site_brand.DEFAULT:
        for at in ("", "<wbr>"):
            page = page.replace(at.join(TAGLINE), "".join(MIRROR_TAGLINE))   # whole: the languages translate it as one text
    if brand.simple:
        for mark in (SIGNUP_MARK, MARK, FOOTER_MARK):
            page = page.replace(mark, "")
    return page.replace(SIGNUP_MARK, login_signup_html()).replace(MARK, login_resources_html(admin=True)) \
        .replace(FOOTER_MARK, login_footer_html(brand)).replace(IDE_SOURCE_MARK, ide_source_html(brand))
