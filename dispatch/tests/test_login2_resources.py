"""Public guide and signed-out /admin. Configured addresses, responsive layout and IDE handoff."""
from datetime import datetime, timezone
import json
import os
import re
import struct
from pathlib import Path

import pytest

from server import i18n, login_links, site_brand
from page_source import chinese, serve_words

ADMIN_HTML = Path(__file__).resolve().parent.parent / "server" / "static" / "admin.html"
HERO = ADMIN_HTML.parent / "img" / "login-hero.png"
KEYS = list(login_links.DEFAULTS)
LOCAL = {"Host": "127.0.0.1:8787"}
GH = '<svg class="lrGh"'


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)


def cards(html):
    # The settings menu further down uses the same attribute, always next to its own address.
    return re.findall(r'data-card="(\w+)"', re.sub(r'href="#settings/\w+" data-card="\w+"', "", html))


def steps(html):
    return [int(n) for n in re.findall(r'data-step="(\d)"', html)]


def login_section(page):
    start = page.index('<section id="login"')
    return page[start:page.index("\n</section>", start)]


def test_default_cards_and_links():
    html = login_links.login_resources_html()
    assert '<h2 class="lgStepsTitle" id="lgStepsTitle">接入指南</h2>' in html
    assert cards(html) == ["ide", "rustdesk"] and steps(html) == [1, 2]
    # the source lines: one link each, the GitHub mark first
    assert f'href="https://github.com/rogerwu188/roan-os" target="_blank" rel="noopener">{GH}' in html
    assert html.split(GH, 1)[1].split("</a>")[0].endswith("GitHub 开源 · MIT · 源自 Orca")
    assert f'href="https://github.com/rustdesk/rustdesk" target="_blank" rel="noopener">{GH}' in html
    assert html.split(GH)[2].split("</a>")[0].endswith("GitHub 源代码")
    assert html.count("lrBtn primary") == 2 and 'id="loginIdeBtns"' in html   # IDE links: /v1/ide/downloads
    page = chinese(ADMIN_HTML.read_text(encoding="utf-8"))
    login = login_section(page)
    assert login_links.MARK in login and "工程师请下载" not in page
    assert 'fetch("/v1/ide/downloads"' in page and '$("#loginIdeBtns")' in page and 'target: "_blank"' in page


def test_step2_existing_tools_first():
    """step 2 leads with the tools people already use; ROAN IDE is a small line after the main
    button, for programmers, with 「打开 ROAN IDE」 = the existing openIde (roan://login, no roan://open)."""
    html = login_links.login_resources_html()
    card = html[html.index('data-card="ide"'):html.index('data-card="rustdesk"')]
    desc = re.search(r'<p class="lrDesc">([^<]+)</p>', card).group(1)
    assert desc.startswith("登录后，复制命令接入现有工具。")
    assert "ROAN IDE" not in desc and "推荐" not in card
    order = [card.index(s) for s in ('<p class="lrDesc">', 'id="loginToolGo">登录后接入<', 'class="lrIde"',
                                     'id="loginIdeBtns"', 'id="loginIdeOpen">打开 ROAN IDE<', 'class="ideMiss"')]
    assert order == sorted(order)
    assert 'class="lrBtns"><button type="button" class="lrBtn primary" id="loginToolGo">' in card   # one main button
    page = chinese(ADMIN_HTML.read_text(encoding="utf-8"))
    assert 'openIde(e.currentTarget.closest(".lrCard"), e.currentTarget)' in page
    assert '"roan://login?server=" + encodeURIComponent(location.origin)' in page and "roan://open" not in page
    js = page[page.index("async function paintLoginIde"):page.index("let keyPopFor")]
    assert '"data-dl"' in js and "lrBtn" not in js   # this platform's link is the one lit up; no big buttons


def test_signup_link(monkeypatch):
    default = login_links.login_signup_html()
    assert default == ('<p class="lgSignup" id="loginSignup"><a class="lgSignupLink" '
                       'href="https://vendor.example.com/zh-CN/compute-centers#contact" target="_blank" rel="noopener">'
                       "申请开通</a></p>")
    monkeypatch.setenv("ROAN_SIGNUP_URL", "https://mirror.example.com/apply")
    assert 'href="https://mirror.example.com/apply" target="_blank" rel="noopener">申请开通' in \
        login_links.login_signup_html()
    monkeypatch.setenv("ROAN_SIGNUP_URL", "")
    assert login_links.login_signup_html() == ""
    assert 'id="loginSignup"' not in login_links.fill(chinese(ADMIN_HTML.read_text(encoding="utf-8")))


def test_footer_links(monkeypatch):
    foot = login_links.login_footer_html()
    assert "用户手册" not in foot   # ROAN_MANUAL_URL is empty by default
    texts = re.findall(r">([^<>]+)</(?:a|span)>", foot)
    assert texts == ["ROAN OS 按 AGPL-3.0 开源，另有商业授权。", "worker", f"© {datetime.now(timezone.utc).year} 3 Body Labs", "版本号待分配"]
    assert 'href="https://github.com/rogerwu188/roan-os" target="_blank" rel="noopener">ROAN OS 按 AGPL-3.0 开源，另有商业授权。<' in foot
    assert 'href="https://vendor.example.com/zh-CN" target="_blank" rel="noopener">worker<' in foot
    monkeypatch.setenv("ROAN_MANUAL_URL", "https://docs.example.com/manual")
    foot = login_links.login_footer_html()
    assert re.findall(r">([^<>]+)</(?:a|span)>", foot)[:2] == ["用户手册", "ROAN OS 按 AGPL-3.0 开源，另有商业授权。"]
    assert 'href="https://docs.example.com/manual" target="_blank" rel="noopener">用户手册<' in foot


def test_signed_out_page():
    page = login_links.fill(chinese(ADMIN_HTML.read_text(encoding="utf-8")))
    assert "<title>ROAN OS · 企业私有 Agent 算力池</title>" in page
    assert '<div class="brand brandOut"><b class="wordmark">ROAN OS</b></div>' in page
    assert 'data-jump=' not in page and 'class="lgManual"' not in page
    # the signed-in top bar carries the same word mark
    assert '<div class="brand brandIn"><b class="wordmark">ROAN OS</b><span>企业私有 <wbr>Agent 算力池</span></div>' in page
    login = login_section(page)
    assert "<!--" not in login
    order = [login.index(s) for s in ("企业私有", "Agent 算力池", "派任务，拿回代码和测试结果。",
                                      "额度用完、机器掉线，自动换一台接着做。", 'class="lgShot"', 'id="emailForm"',
                                      'id="loginSignup"', 'id="loginRes"', 'id="loginFoot"')]
    assert order == sorted(order)
    assert 'src="/admin/img/terminals.webp"' in login and 'login-hero.png' not in login
    assert "只有已授权的邮箱" not in page and '<div class="t">Roan 多智能体任务调度中心</div>' not in page
    assert steps(login) == [1, 2] and "接入指南" not in login
    for a in re.findall(r"<a [^>]*href=\"http[^>]*>", login):   # every external link opens a new tab
        assert 'target="_blank" rel="noopener"' in a, a
    assert re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", login) is None   # no emoji
    # the version line is filled in the signed-out footer as well
    assert 'document.getElementById("loginRelease")' in page




try:
    from test_case_48_project_display_name import runtime  # noqa: F401,E402
except ModuleNotFoundError:
    runtime = None


