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
    assert cards(html) == ["pool", "ide", "rustdesk"] and steps(html) == [1, 2, 3]
    assert re.findall(r'<span class="lrNum tn" aria-hidden="true">(\d)</span>([^<]+)</h3>', html) == [
        ("1", "获取终端"), ("2", "接入 AI 工具"), ("3", "远程管理")]
    for url in ("https://github.com/rogerwu188/roan-ide", "https://rustdesk.com/download",
                "https://github.com/rustdesk/rustdesk", "https://vendor.example.com/zh-CN/rentals/new",
                "https://vendor.example.com/zh-CN/compute-centers"):
        assert f'href="{url}" target="_blank" rel="noopener">' in html
    for text in ("云主机 · 虚拟机", "物理机 · Mini PC", "$79 / 月", "$99 / 月", "自建（100 台起）", "也可以接入自己的电脑，免费试用", "下载 RustDesk"):
        assert text in html
    # the source lines: one link each, the GitHub mark first
    assert f'href="https://github.com/rogerwu188/roan-ide" target="_blank" rel="noopener">{GH}' in html
    assert html.split(GH, 1)[1].split("</a>")[0].endswith("ROAN IDE 源码 · MIT · 源自 Orca")
    assert f'href="https://github.com/rustdesk/rustdesk" target="_blank" rel="noopener">{GH}' in html
    assert html.split(GH)[2].split("</a>")[0].endswith("GitHub 源代码")
    assert html.count("lrBtn primary") == 4 and 'id="loginIdeBtns"' in html   # IDE links: /v1/ide/downloads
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


def test_admin_links(monkeypatch):
    html = login_links.login_resources_html(admin=True)
    assert cards(html) == ["pool", "ide", "rustdesk"]
    assert steps(html) == [1, 2, 3] and "接入指南" not in html and "lgStepsTitle" not in html
    assert re.findall(r'aria-hidden="true">[123]</span>([^<]+)</h3>', html) == ["获取终端", "接入 AI 工具", "远程管理"]
    assert re.findall(r'<p class="lrDesc">([^<]+)</p>', html) == [
        "租云主机或物理机，也可以自建。", "登录后，复制命令接入现有工具。", "通过 RustDesk 远程访问终端。"]
    labels = [">云主机 · 虚拟机</span>", ">物理机 · Mini PC</span>", ">自建（100 台起）</a>", "也可以接入自己的电脑，免费试用", "登录后接入", "打开 ROAN IDE", "下载 ROAN IDE",
              "loginIdeBtns", "ROAN IDE 源码 · MIT · 源自 Orca", "下载 RustDesk", "GitHub 源代码"]
    assert 'href="https://github.com/rogerwu188/roan-ide"' in html and f'href="{login_links.RUSTDESK_SOURCE}"' in html
    assert [html.index(x) for x in labels] == sorted(html.index(x) for x in labels)
    assert 'id="loginToolGo"' in html and 'id="loginIdeOpen"' in html and 'class="ideMiss"' in html
    assert 'href="https://vendor.example.com/zh-CN/rentals/new"' in html and 'href="https://vendor.example.com/zh-CN/compute-centers"' in html
    assert 'try?from=home-own"' in html and 'href="https://rustdesk.com/download"' in html
    assert "购买" not in html and "plan=hardware" not in html
    monkeypatch.setenv("ROAN_RUSTDESK_URL", "")
    monkeypatch.setenv("ROAN_POOL_RENT_URL", "")
    monkeypatch.setenv("ROAN_POOL_BUY_URL", "")
    monkeypatch.setenv("ROAN_POOL_CENTER_URL", "javascript:bad()")
    monkeypatch.setenv("ROAN_IDE_SOURCE_URL", "")
    partial = login_links.login_resources_html(admin=True)
    assert cards(partial) == ["ide", "rustdesk"] and steps(partial) == [1, 2]
    assert "下载 RustDesk" not in partial and "GitHub 源代码" in partial and "源自 Orca" not in partial
    assert '<div class="lrIdeLine"></div>' not in partial


def test_first_visit_existing_tools_first():
    """首次引导 ① the tools people already use first (「接入常用工具」); ROAN IDE
    folded under it, no 推荐; the 接入工具 drawer: the tools, then ROAN IDE."""
    page = chinese(ADMIN_HTML.read_text(encoding="utf-8"))
    start = page[page.index('<div class="startStep" id="startTool">'):page.index('<div class="startStep" id="startProject">')]
    assert start.index('class="startOwn"') < start.index('<details class="startIdeFold"') < start.index('id="startIde"')
    assert '<h3 class="startSub">选择工具</h3>' in start
    for phrase in ("网页派单", "不接工具也能用", "通过手机浏览器提交任务", 'id="startWebGo"'):
        assert phrase not in page
    assert "在已接入的工具中提交任务。" in page
    assert "用你已经在用的 AI 工具接入" not in page and "无需安装新软件" not in page
    assert "<summary><b>下载 ROAN IDE</b></summary>" in start and "程序员？" not in page   # an earlier change
    # The phone stylesheet also styles the optional badge on the separate Connect page.
    assert '"推荐"' not in page and "推荐" not in start and "ideTag" not in start
    # installed / 授权过: open and first, 「打开 ROAN IDE」 leading (an earlier change unchanged)
    assert "placeIdeFold(box, state === \"installed\")" in page and ".startIdeFold.first { order:-1; }" in page
    drawer = page[page.index('id="wbClientsDrawer"'):page.index('id="wbTaskDrawer"')]
    assert drawer.index('id="wbJoin"') < drawer.index('id="wbIdeCard"') < drawer.index('id="wbMachines"')
    # the tools, most common first; the ones without a write-up get the plain MCP config, nothing made up
    js = page[page.index("const MCP_TOOLS"):page.index("const toolKey")]
    for name in ("WorkBuddy", "CodeBuddy", "Trae", "Windsurf", "Cline", "通义灵码", "其他 MCP 工具"):
        assert f'"{name}' in js
    order = [js.index(s) for s in ('pick("Claude 桌面")', 'pick("Claude Code")', 'pick("Codex")', 'pick("Cursor")',
                                   "MCP_TOOLS.map", 'pick("Gemini CLI")', "[OTHER_MCP")]
    assert order == sorted(order)
    assert "--client workbuddy" not in page and "--client trae" not in page


def test_config_overrides(monkeypatch):
    urls = {k: f"https://mirror.example.com/{k.lower()}" for k in KEYS}
    for k, v in urls.items():
        monkeypatch.setenv(k, v)
    html = login_links.login_resources_html() + login_links.login_signup_html() + login_links.login_footer_html()
    admin = login_links.fill(ADMIN_HTML.read_text())
    assert urls.pop("ROAN_POOL_BUY_URL") not in html + admin
    for v in urls.values():
        assert f'href="{v}"' in html and f'href="{v}"' in admin
    assert "vendor.example.com/zh-CN/" not in html and "rustdesk.com/download" not in html and "example/roan-ide" not in html


def test_empty_hides(monkeypatch):
    monkeypatch.setenv("ROAN_IDE_SOURCE_URL", "")
    monkeypatch.setenv("ROAN_RUSTDESK_URL", "")
    monkeypatch.setenv("ROAN_POOL_RENT_URL", "")
    html = login_links.login_resources_html()
    assert "源自 Orca" not in html and "下载 RustDesk" not in html and "按月租用" not in html
    assert 'class="lrBtn primary lrCenter" href="https://vendor.example.com/zh-CN/compute-centers"' in html
    assert 'class="lgFootLink" href="https://github.com/example' not in login_links.login_footer_html()
    monkeypatch.setenv("ROAN_POOL_BUY_URL", "")
    monkeypatch.setenv("ROAN_POOL_CENTER_URL", "javascript:alert(1)")   # not an address: hidden as well
    html = login_links.login_resources_html()
    assert cards(html) == ["ide", "rustdesk"] and steps(html) == [1, 2] and 'data-n="2"' in html
    assert "javascript:" not in html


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
    assert texts == ["调度中心源码公开 · 商用需授权", "worker", f"© {datetime.now(timezone.utc).year} 3 Body Labs", "版本号待分配"]
    assert 'href="https://github.com/rogerwu188/roan-ide" target="_blank" rel="noopener">调度中心源码公开 · 商用需授权<' in foot
    assert 'href="https://vendor.example.com/zh-CN" target="_blank" rel="noopener">worker<' in foot
    monkeypatch.setenv("ROAN_MANUAL_URL", "https://docs.example.com/manual")
    foot = login_links.login_footer_html()
    assert re.findall(r">([^<>]+)</(?:a|span)>", foot)[:2] == ["用户手册", "调度中心源码公开 · 商用需授权"]
    assert 'href="https://docs.example.com/manual" target="_blank" rel="noopener">用户手册<' in foot


def test_signed_out_page():
    page = login_links.fill(chinese(ADMIN_HTML.read_text(encoding="utf-8")))
    assert "<title>ROAN OS · 分布式智能体算力池任务调度中心</title>" in page
    assert '<div class="brand brandOut"><b class="wordmark">ROAN OS</b></div>' in page
    assert 'data-jump=' not in page and 'class="lgManual"' not in page
    # the signed-in top bar carries the same word mark
    assert '<div class="brand brandIn"><b class="wordmark">ROAN OS</b><span>分布式智能体<wbr>算力池任务调度中心</span></div>' in page
    login = login_section(page)
    assert "<!--" not in login
    order = [login.index(s) for s in ("搭建你自己的", "Agent 算力中心", "派任务，拿回代码和测试结果。",
                                      "额度用完、机器掉线，自动换一台接着做。", 'class="lgShot"', 'id="emailForm"',
                                      'id="loginSignup"', 'id="loginRes"', 'id="loginFoot"')]
    assert order == sorted(order)
    assert 'src="/admin/img/terminals.webp"' in login and 'login-hero.png' not in login
    assert "只有已授权的邮箱" not in page and '<div class="t">Roan 多智能体任务调度中心</div>' not in page
    assert steps(login) == [1, 2, 3] and "接入指南" not in login
    for a in re.findall(r"<a [^>]*href=\"http[^>]*>", login):   # every external link opens a new tab
        assert 'target="_blank" rel="noopener"' in a, a
    assert re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", login) is None   # no emoji
    # the version line is filled in the signed-out footer as well
    assert 'document.getElementById("loginRelease")' in page




try:
    from test_case_48_project_display_name import runtime  # noqa: F401,E402
except ModuleNotFoundError:
    runtime = None


@pytest.mark.skipif(runtime is None, reason="fastapi is not installed")
def test_admin_page_route(runtime, monkeypatch):
    _, c = runtime
    monkeypatch.setenv("ROAN_POOL_RENT_URL", "https://mirror.example.com/rent")
    monkeypatch.setenv("ROAN_SIGNUP_URL", "https://mirror.example.com/apply")
    monkeypatch.setenv("ROAN_MANUAL_URL", "https://manual.example.com/guide")
    r = c.get("/admin", headers=LOCAL)
    page = r.text
    assert login_links.MARK not in page and login_links.SIGNUP_MARK not in page and login_links.FOOTER_MARK not in page
    assert page.count('href="https://manual.example.com/guide"') == 1
    assert 'href="https://manual.example.com/guide" target="_blank" rel="noopener">文档</a>' in page.partition("</header>")[0]
    assert cards(login_section(page)) == ["pool", "ide", "rustdesk"]
    assert 'href="https://mirror.example.com/rent"' in page and 'href="https://mirror.example.com/apply"' in page
    assert "img-src data: 'self'" in r.headers["content-security-policy"]
    img = c.get("/admin/img/login-hero.png", headers=LOCAL)
    assert img.status_code == 200 and img.headers["content-type"] == "image/png" and img.content == HERO.read_bytes()


@pytest.fixture
def login_brand():
    return site_brand.DEFAULT


@pytest.fixture
def signed_out_site(login_brand):
    """Serve the real template and image, synthetic downloads and no session. Never forward requests."""
    page_html = site_brand.page(login_links.fill(ADMIN_HTML.read_text(encoding="utf-8"), login_brand), login_brand)
    ide = {"configured": True, "version": "1.4.0",
           "mac": {"url": "https://dl.example.com/ide-arm64.dmg", "x64_url": "https://dl.example.com/ide-x64.dmg",
                   "version": "1.4.0"},
           "win": {"url": "https://dl.example.com/ide.exe", "version": "1.4.0"}}
    base = "http://127.0.0.1:8787"

    def serve(route):
        if not route.request.url.startswith(base + "/"):
            return route.abort()
        path = route.request.url[len(base):].split("?")[0]
        if path == "/admin":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=page_html)
        elif path in ("/admin/img/terminals.webp", "/admin/img/terminals-plain.webp"):
            route.fulfill(path=HERO.parent / Path(path).name, content_type="image/webp")
        elif serve_words(route):
            return
        elif path == "/v1/ide/downloads":
            route.fulfill(status=200, content_type="application/json", body=json.dumps(ide))
        elif path == "/v1/version":
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"short": "0a36b16", "version": "0.5.7", "released_at": "2026-12-18T10:00:00+08:00"}))
        else:
            route.fulfill(status=401, content_type="application/json", body='{"detail":"unauthorized"}')

    return base, serve


@pytest.fixture(scope="module")
def chrome():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        yield browser
        browser.close()


@pytest.mark.parametrize("width,height", [
    (1920, 1080), (1280, 720), (768, 1024), (1280, 590), (1366, 650), (1440, 800), (1024, 700), (769, 650),
    (390, 844), (375, 812), (360, 740), (360, 640), (320, 568),
])
def test_first_viewport(chrome, signed_out_site, width, height):
    """LOGIN_VIEWPORT_SHOTS and LOGIN_FULL_SHOTS optionally save the untouched viewport and full page."""
    base, serve = signed_out_site
    phone = width <= 768
    page = chrome.new_page(locale="zh-CN", viewport={"width": width, "height": height}, service_workers="block",
                           is_mobile=phone, has_touch=phone)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    hero_requests = []
    page.on("request", lambda req: hero_requests.append(req) if "/admin/img/" in req.url else None)
    page.route("**/*", serve)
    url = base + "/admin#devices"
    page.goto(url)
    page.wait_for_selector("#loginIdeBtns a.lrDl")
    assert page.locator(".lgShot").is_visible()
    assert [r.url for r in hero_requests] == [base + "/admin/img/terminals.webp"]
    assert page.locator(".lgShot").evaluate("el => el.naturalWidth === 1200 && el.naturalHeight === 779")
    page.wait_for_function("document.activeElement.id === 'emailInput'")
    assert page.evaluate("scrollY === 0 && document.documentElement.scrollWidth <= innerWidth")
    assert page.locator("#loginIdeBtns a").all_text_contents() == ["Mac", "Mac（Intel）", "Windows"]
    assert page.locator("#loginIdeBtns [data-dl]").get_attribute("href").endswith("/ide-arm64.dmg")
    assert page.locator(".lrBtn").count() == 5 and page.locator(".lrLink").count() == 3
    assert page.locator(".lrNum").all_text_contents() == ["1", "2", "3"]
    assert page.locator(".lrCard + .lrCard").evaluate_all("""(els) => els.every(el =>
        getComputedStyle(el)[innerWidth > 768 ? 'borderLeftWidth' : 'borderTopWidth'] === '1px')""")
    assert page.locator(".lrBtn, .lrMini").evaluate_all("""els => els.length === 6 && els.every(el =>
        getComputedStyle(el).borderWidth === '1px' &&
        getComputedStyle(el, el.matches('.lrMini') ? '::after' : '::before').maskImage !== 'none')""")
    # Non-nested boxes. The image itself has transparent-looking white margins.
    nav = "#publicMenuButton" if width < 768 else "#langSel"
    hero = f".brandOut b, {nav}, .lgHead, .lgLede, #emailForm .s, #emailInput, #emailGo, .lgSignupLink"
    assert page.locator(hero).count() == 8
    selectors = hero + ", .lrTitle, .lrDesc, .lrBtn, .lrLink, .lrIdeAsk, .lrDl, #loginIdeOpen"
    boxes = page.locator(selectors).evaluate_all("""els => els.map(el => {
        const r = el.getBoundingClientRect();
        const required = !el.closest('.lgSteps') || (innerWidth === 1280 && innerHeight === 720);
        return {name: el.id || el.textContent, required, ...r.toJSON(),
                visible: el.checkVisibility({opacityProperty: true, visibilityProperty: true}),
                // overflow: visible cuts nothing off, and a fallback font may be a little taller than line-height
                clipped: ((css, spare) => el.scrollWidth > el.clientWidth + spare(css.overflowX) ||
                    el.scrollHeight > el.clientHeight + spare(css.overflowY))(
                    getComputedStyle(el), overflow => overflow === 'visible' ? parseFloat(getComputedStyle(el).fontSize) * .15 : 0)};
    })""")
    for i, b in enumerate(boxes):
        assert b["visible"] and not b["clipped"] and b["width"] > 0 and b["height"] > 0, b
        assert 0 <= b["left"] < b["right"] <= width and b["top"] >= 0, b
        if b["required"]:
            assert b["bottom"] <= height, b
        for a in boxes[:i]:
            assert (a["right"] <= b["left"] or b["right"] <= a["left"] or
                    a["bottom"] <= b["top"] or b["bottom"] <= a["top"]), (a, b)
    email = [b for b in boxes if b["name"] in ("emailInput", "emailGo")]
    # The phone action is taller, still aligned to the field.
    assert len({(b["left"], b["width"]) for b in email}) == 1
    assert [b["height"] for b in email] == [48, 52 if width < 768 else 48]
    assert email[0]["bottom"] < email[1]["top"] <= email[0]["bottom"] + 16
    named = {b["name"]: b for b in boxes}
    head, field = named["搭建你自己的 Agent 算力中心"], named["emailInput"]
    photo = page.locator(".lgShot").bounding_box()
    titles = page.locator(".lrTitle").evaluate_all("els => els.map(el => el.getBoundingClientRect().top)")
    if (width, height) in ((1280, 720), (390, 844)):
        assert page.locator(".lrBtns > :not(:has(.lrRate))").evaluate_all(
            "els => els.every(e => e.getBoundingClientRect().height === (innerWidth < 768 ? 48 : 40))")
        assert page.locator(".lrTitle").evaluate_all(
            "els => els.every(e => getComputedStyle(e).fontSize === '17px')")
        if phone:
            assert photo["height"] == 227 and named["emailGo"]["bottom"] < titles[0]
            assert page.locator('[data-card="pool"] .lrTitle').evaluate(
                "e => e.getBoundingClientRect().bottom <= innerHeight")
        else:
            assert photo["height"] == 300
            assert page.locator("#loginFoot").evaluate("""foot =>
                foot.getBoundingClientRect().bottom === innerHeight &&
                document.documentElement.scrollHeight === innerHeight""")
    if phone:
        assert len(set(titles)) == 3 and titles == sorted(titles)
        assert head["bottom"] < photo["y"] < photo["y"] + photo["height"] < field["top"]
    else:
        center = photo["x"] + photo["width"] / 2
        assert head["right"] < center < field["left"]
        assert len(set(titles)) == 1

    # Measure the actual hit target before Playwright has a chance to auto-scroll anything.
    def hit(locator):
        return locator.evaluate("""el => {
            const r = el.getBoundingClientRect();
            return r.top >= 0 && r.bottom <= innerHeight &&
                el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
        }""")

    for selector in ("#emailInput", "#emailGo", ".lgSignupLink"):
        assert hit(page.locator(selector)), selector
    if out := os.getenv("LOGIN_VIEWPORT_SHOTS"):
        page.screenshot(path=Path(out) / f"login-{width}x{height}.png")
    if out := os.getenv("LOGIN_FULL_SHOTS"):
        # The closed phone task drawer waits below 100vh. Exclude it only during full-page capture.
        page.screenshot(path=Path(out) / f"login-{width}x{height}-full.png", full_page=True,
                        style="#detail[aria-hidden=true] { visibility:hidden !important; }")

    assert page.locator("#loginIdeBtns a:visible").count() == 3
    page.locator("#loginIdeBtns").evaluate("el => el.scrollIntoView({block: 'center'})")
    assert all(hit(link) for link in page.locator("#loginIdeBtns a").all())
    assert page.url == url and page.evaluate("scrollX === 0 && document.documentElement.scrollWidth <= innerWidth")
    page.click("#loginToolGo")
    page.wait_for_function("document.activeElement.id === 'emailInput' && document.activeElement.getBoundingClientRect().top >= 0")
    assert page.url == url and hit(page.locator("#emailInput"))
    page.close()
    assert not errors, errors


@pytest.mark.parametrize("login_brand", [site_brand.Brand(login="full"), site_brand.Brand(login="simple")],
                         ids=["full", "simple"])
def test_desktop_layout(chrome, signed_out_site, login_brand):
    """Keep both designs at CSS scale, including after an error."""
    base, serve = signed_out_site
    with chrome.new_context(locale="zh-CN", service_workers="block") as ctx:
        ctx.route("**/*", serve)
        page = ctx.new_page()
        page.goto(base + "/admin")
        page.wait_for_selector("#emailInput")
        for width, height in ((1440, 900), (1600, 1000)):
            page.set_viewport_size(dict(width=width, height=height))
            field = page.locator("#emailInput").bounding_box()
            submit = page.locator("#emailGo").bounding_box()
            assert field["height"] == submit["height"] == 48
            assert field["width"] == submit["width"] and field["x"] == submit["x"]
            assert 10 <= submit["y"] - field["y"] - field["height"] <= 16
            if login_brand.simple:
                assert not page.locator("#loginSignup, #loginRes, #loginFoot").count()
                assert page.locator("#loginLang").is_visible()
                assert field["width"] == 380 and field["x"] * 2 + field["width"] == width
                assert abs(field["y"] - height / 2) <= 24
                assert page.locator(".lgBrand").bounding_box()["y"] < field["y"]
            else:
                title = page.locator(".lgHead").bounding_box()
                assert 124 <= title["height"] <= 126  # two lines
                assert title["x"] == page.locator(".lgSteps").bounding_box()["x"] == max(64, (width - 1440) / 2)
                assert field["width"] == 340 and field["x"] > width / 2
                assert page.locator(".lgSteps").bounding_box()["y"] < height
                assert page.locator(".lgShot").is_visible()
            page.fill("#emailInput", "invalid")
            page.click("#emailGo")
            page.wait_for_selector("#emailErr")
            assert page.locator("#emailInput").bounding_box() == field


@pytest.mark.skipif(not os.getenv("LOGIN3_SHOTS"), reason="set LOGIN3_SHOTS to regenerate design screenshots")
def test_screenshots(chrome, signed_out_site):
    """Capture the full sign-in page with default links and synthetic IDE addresses."""
    base, serve = signed_out_site
    out = Path(os.environ["LOGIN3_SHOTS"])
    out.mkdir(parents=True, exist_ok=True)
    errors = []
    for width, height in ((1440, 900), (390, 844)):
        with chrome.new_context(locale="zh-CN", viewport={"width": width, "height": height}, device_scale_factor=2,
                                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) Chrome/131") as ctx:
            ctx.route("**/*", serve)
            page = ctx.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(base + "/admin")
            page.wait_for_selector("#loginIdeBtns a.lrDl")
            page.wait_for_function("document.getElementById('loginRelease').textContent.includes('0.5.7')")
            page.wait_for_timeout(300)
            assert page.evaluate("document.documentElement.scrollWidth") == width
            assert page.locator(".brandOut .wordmark").is_visible() and not page.locator(".brandIn").is_visible()
            assert not page.locator("#releaseInfo").is_visible()
            # the hero: 定位 on the left, sign-in on the right (under it on phones), 申请开通 on the form's first line
            box = lambda sel: page.locator(sel).bounding_box()   # noqa: E731
            head, form, signup = box(".lgHead"), box("#emailForm"), box("#loginSignup")
            assert signup["x"] + signup["width"] == form["x"] + form["width"]
            if width < 768:
                label = box("#emailForm .s")
                assert label["y"] + label["height"] / 2 == signup["y"] + signup["height"] / 2
                assert signup["y"] + signup["height"] < box("#emailInput")["y"]
            else:
                assert signup["y"] == form["y"]
            if width > 768:
                assert head["x"] + head["width"] < form["x"]
            else:
                assert head["y"] + head["height"] <= form["y"]
            assert page.locator(".lgShot").is_visible()
            assert page.locator(".lrTitle").all_text_contents() == ["1获取终端", "2接入 AI 工具", "3远程管理"]
            card, opener = box('[data-card="ide"]'), box("#loginIdeOpen")
            tool = box("#loginToolGo")
            if width < 768:
                assert tool["y"] + tool["height"] < opener["y"] and tool["width"] == opener["width"]
            else:
                assert tool["y"] == opener["y"]
            assert opener["y"] + opener["height"] <= box("#loginIdeBtns")["y"]
            assert card["x"] <= opener["x"] and opener["x"] + opener["width"] <= card["x"] + card["width"]
            assert page.evaluate("document.getElementById('loginIdeOpen').scrollWidth <= "
                                 "document.getElementById('loginIdeOpen').clientWidth")
            foot = box("#loginFoot")
            assert foot["x"] >= 0 and foot["x"] + foot["width"] <= width
            # the viewport grown to the content, not full_page: the phone's task sheet waits just below 100vh
            page.set_viewport_size({"width": width, "height": max(height, page.evaluate("document.body.scrollHeight"))})
            page.wait_for_timeout(200)
            page.screenshot(path=out / f"login-{width}.png")
            # 登录后接入 goes to the sign-in form; 打开 ROAN IDE with nothing installed: the
            # note shows and this computer's download (Mac here) is lit up
            page.click("#loginToolGo")
            page.wait_for_function("document.activeElement.id === 'emailInput'")
            page.click("#loginIdeOpen")
            page.wait_for_timeout(1800)
            assert page.locator('[data-card="ide"] .ideMiss').is_visible()
            assert page.locator("#loginIdeBtns .ideWant").get_attribute("data-os") == "mac"
    assert not errors, errors


@pytest.mark.parametrize("login_brand", [site_brand.DEFAULT, site_brand.Brand(name="青屿工作室", login="full")])
def test_full_page_languages(chrome, signed_out_site, login_brand):
    """Check actual line breaks, translated download labels and brand substitution after switching."""
    base, serve = signed_out_site
    with chrome.new_context(locale="zh-CN", color_scheme="dark", user_agent="Windows NT 10.0") as ctx:
        ctx.route("**/*", serve)
        page = ctx.new_page()
        page.goto(base + "/admin")
        page.wait_for_selector("#loginIdeBtns [data-dl]")
        assert page.locator("#loginIdeBtns [data-dl]").get_attribute("href").endswith("/ide.exe")
        assert page.locator("#loginIdeBtns a:visible").all_text_contents() == ["Windows", "Mac", "Mac（Intel）"]
        assert page.locator(".lgShot").evaluate("e => getComputedStyle(e).mixBlendMode") == "multiply"
        for lang in ("en", "es", "ko", "ja", "zh"):
            if page.viewport_size["width"] < 768:
                page.locator("#publicMenuButton").click()
            page.select_option("#langSel", lang)
            page.wait_for_function("l => document.documentElement.lang.startsWith(l)", arg=lang)
            assert page.locator(".lgSignupLink").get_attribute("href") == "https://vendor.example.com/zh-CN/compute-centers#contact"
            rent = page.locator(".lrRent")
            assert rent.get_attribute("href") == "https://vendor.example.com/zh-CN/rentals/new"
            assert rent.get_attribute("target") == "_blank"
            center = page.locator(".lrCenter")
            expected = "https://vendor.example.com/zh-CN/compute-centers"
            if login_brand.custom:
                assert not page.locator(".lrCloud").count()
            else:
                assert page.locator(".lrCloud").get_attribute("href") == "https://agents.roan.example.com" + ("/" if lang == "zh" else "/" + lang) + "?plan=cloud"
                assert page.locator(".lrRate").all_text_contents() == [i18n.tr(lang, "${0} / 月", p) for p in (79, 99)]
                assert page.locator(".lrName").all_text_contents() == [
                    i18n.tr(lang, key) for key in ("云主机 · 虚拟机", "物理机 · Mini PC")]
            assert center.get_attribute("href") == expected
            assert center.get_attribute("target") == "_blank"
            if lang == "en":
                assert page.locator(".lgHead").text_content() == "Build Your Own Agent Data Center"
            text = page.locator("#login").inner_text()
            assert "—" not in text and "–" not in text
            assert ("ROAN IDE" in text) == (not login_brand.custom)
            source = page.locator(".lrIde .lrLink")
            assert source.is_visible() and source.inner_text() == login_brand.text(i18n.tr(lang, "ROAN IDE 源码 · MIT · 源自 Orca"))
            assert source.get_attribute("href") == login_links.DEFAULTS["ROAN_IDE_SOURCE_URL"]
            if login_brand.custom:
                assert all(s not in text for s in ("worker", "3 Body Labs", "ROAN"))
                assert i18n.tr(lang, "调度中心源码公开 · 商用需授权") not in page.locator("#loginFoot").inner_text()
            if not login_brand.custom:
                own = page.locator('[data-card="pool"] .lrLink')
                assert own.inner_text() == i18n.tr(lang, "也可以接入自己的电脑，免费试用")
                assert own.get_attribute("href").endswith("/try?from=home-own")
            for width in (1920, 1440, 1280, 1024, 768, 390, 360):
                page.set_viewport_size({"width": width, "height": 720 if width == 1280 else 844})
                assert page.locator('[data-card="pool"] .lrBtn').evaluate_all("""els => els.every(el => {
                    const lines = el.childElementCount ? [...el.children] : [el];
                    return el.scrollWidth <= el.clientWidth + 1 && lines.every(line => {
                        const range = document.createRange();
                        range.selectNodeContents(line);
                        return range.getClientRects().length === 1 &&
                            range.getBoundingClientRect().left >= el.getBoundingClientRect().left;
                    });
                })"""), (width, lang)
                assert page.evaluate("""() => {
                  const head = document.querySelector('.lgHead'), img = document.querySelector('.lgShot').getBoundingClientRect();
                  const r = head.getBoundingClientRect(), line = parseFloat(getComputedStyle(head).lineHeight);
                  return document.documentElement.scrollWidth <= innerWidth && Math.abs(r.height - 2 * line) < 1 &&
                    document.querySelector('#emailGo').getBoundingClientRect().bottom <= innerHeight &&
                    (innerWidth !== 1280 || (document.documentElement.scrollHeight === innerHeight &&
                      document.querySelector('#loginFoot').getBoundingClientRect().bottom <= innerHeight)) &&
                    (innerWidth > 768 ? r.right < img.x + img.width * .16 : r.bottom < img.top);
                }"""), (width, lang)


def test_full_login_steps(chrome, signed_out_site):
    base, serve = signed_out_site
    with chrome.new_context(locale="zh-CN", viewport={"width": 390, "height": 844}) as ctx:
        ctx.route("**/*", serve)
        page = ctx.new_page()
        sent = []

        def send(route):
            sent.append(route.request.post_data_json)
            route.fulfill(json={"resend_after": 1})

        page.route("**/v1/auth/code", send)
        page.route("**/v1/auth/verify", lambda r: r.fulfill(status=400, json={"error_code": "BAD_CODE"}))
        page.goto(base + "/admin")
        page.wait_for_function("document.querySelector('#loginRelease').textContent === '版本 0.5.7'")
        page.fill("#emailInput", "user@example.invalid")
        page.click("#emailGo")
        page.wait_for_selector("#codeForm")
        assert not page.locator("#loginSignup").is_visible()
        page.click("#codeResend")
        assert sent == [{"email": "user@example.invalid"}] * 2
        page.fill("#codeInput", "111111")
        page.wait_for_selector("#codeErr:not(:empty)")
        page.click("#codeBack")
        assert page.locator("#emailInput").is_visible() and page.locator("#loginSignup").is_visible()
        page.goto(base + "/admin?key=1")
        page.wait_for_selector("#keyInput")
        assert not page.locator("#emailForm").is_visible() and not page.locator("#loginSignup").is_visible()
        page.click("#loginToolGo")
        assert page.evaluate("document.activeElement.id === 'keyInput'")
