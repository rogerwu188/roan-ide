"""the signed-out page. ROAN OS word mark, 定位, 申请开通 (ROAN_SIGNUP_URL), 接入指南
(获取终端 · 接入 AI 工具 · 远程管理) and the footer line; addresses per deployment, empty hides."""
import json
import os
import re
import struct
from pathlib import Path

import pytest

from server import login_links, site_brand
from page_source import chinese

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
                "https://github.com/rustdesk/rustdesk", "https://vendor.example.com/zh-CN/rentals",
                "https://vendor.example.com/zh-CN/pricing?plan=hardware",
                "https://vendor.example.com/zh-CN/compute-centers"):
        assert f'href="{url}" target="_blank" rel="noopener">' in html
    for text in ("租用裸金属", "购买终端", "算力中心方案（100 台起）", "下载 RustDesk"):
        assert text in html
    # the source lines: one link each, the GitHub mark first
    assert f'href="https://github.com/rogerwu188/roan-ide" target="_blank" rel="noopener">{GH}' in html
    assert html.split(GH, 1)[1].split("</a>")[0].endswith("ROAN IDE 源码 · MIT · 源自 Orca")
    assert f'href="https://github.com/rustdesk/rustdesk" target="_blank" rel="noopener">{GH}' in html
    assert html.split(GH)[2].split("</a>")[0].endswith("GitHub 源代码")
    assert html.count("lrBtn primary") == 3 and 'id="loginIdeBtns"' in html   # IDE links: /v1/ide/downloads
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


def test_admin_step2_buttons(monkeypatch):
    """/admin puts 打开 ROAN IDE beside 登录后接入; the ids and texts are those of the shared guide."""
    html = login_links.login_resources_html(admin=True)
    plain = login_links.login_resources_html()
    assert ('id="loginToolGo">登录后接入</button><button type="button" class="lrMini" id="loginIdeOpen">'
            "打开 ROAN IDE</button></div>") in html
    ids = lambda text: sorted(re.findall(r' id="([^"]+)"', text))   # noqa: E731
    words = lambda text: sorted(re.findall(r">([^<>]+)<", text))   # noqa: E731
    assert ids(html) == ids(plain) and words(html) == words(plain)
    assert sorted(re.findall(r'href="([^"]+)"', html)) == sorted(re.findall(r'href="([^"]+)"', plain))
    monkeypatch.setenv("ROAN_IDE_SOURCE_URL", "")
    assert '<div class="lrIdeLine"></div>' not in login_links.login_resources_html(admin=True)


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
    assert '"推荐"' not in page and "ideTag" not in page.split("<style", 1)[1].split("</script>")[-1]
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
    for v in urls.values():
        assert f'href="{v}"' in html
    assert "vendor.example.com/zh-CN/" not in html and "rustdesk.com/download" not in html and "example/roan-ide" not in html


def test_empty_hides(monkeypatch):
    monkeypatch.setenv("ROAN_IDE_SOURCE_URL", "")
    monkeypatch.setenv("ROAN_RUSTDESK_URL", "")
    monkeypatch.setenv("ROAN_POOL_RENT_URL", "")
    html = login_links.login_resources_html()
    assert "源自 Orca" not in html and "下载 RustDesk" not in html and "租用裸金属" not in html
    assert '<a class="lrBtn primary" href="https://vendor.example.com/zh-CN/pricing' in html   # 购买终端 leads when alone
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
    assert "loginSignup" not in login_links.fill(chinese(ADMIN_HTML.read_text(encoding="utf-8")))


def test_footer_links(monkeypatch):
    foot = login_links.login_footer_html()
    assert "用户手册" not in foot   # ROAN_MANUAL_URL is empty by default
    texts = re.findall(r">([^<>]+)</(?:a|span)>", foot)
    assert texts == ["调度中心源码公开 · 商用需授权", "worker", "© 2026 3 Body Labs", "版本号待分配"]
    assert 'href="https://github.com/rogerwu188/roan-ide" target="_blank" rel="noopener">调度中心源码公开 · 商用需授权<' in foot
    assert 'href="https://vendor.example.com/zh-CN" target="_blank" rel="noopener">worker<' in foot
    monkeypatch.setenv("ROAN_MANUAL_URL", "https://docs.example.com/manual")
    foot = login_links.login_footer_html()
    assert re.findall(r">([^<>]+)</(?:a|span)>", foot)[:2] == ["用户手册", "调度中心源码公开 · 商用需授权"]
    assert 'href="https://docs.example.com/manual" target="_blank" rel="noopener">用户手册<' in foot


def test_signed_out_page():
    page = login_links.fill(chinese(ADMIN_HTML.read_text(encoding="utf-8")))
    assert "<title>ROAN OS · 分布式智能体算力池任务调度中心</title>" in page
    assert '<div class="brand brandOut"><b class="wordmark">ROAN OS</b><span>分布式智能体<wbr>算力池任务调度中心</span></div>' in page
    # the signed-in top bar carries the same word mark
    assert '<div class="brand brandIn"><b class="wordmark">ROAN OS</b><span>分布式智能体<wbr>算力池任务调度中心</span></div>' in page
    login = login_section(page)
    assert "<!--" not in login.replace("<!-- example-change", "", 1).split("-->", 1)[1]   # every mark filled
    order = [login.index(s) for s in ('<h1 class="lgHead">企业自有<span class="lgNw">分布式 Agent 算力池</span></h1>',
                                      "终端集群并行执行任务，返回代码分支和结果。", 'id="emailForm"',
                                      'id="loginSignup"', 'class="lgShot"', "接入指南</h2>", 'id="loginFoot"')]
    assert order == sorted(order)
    assert 'src="/admin/img/login-hero.png"' in login
    assert "只有已授权的邮箱" not in page and '<div class="t">Roan 多智能体任务调度中心</div>' not in page
    assert steps(login) == [1, 2, 3]
    for a in re.findall(r"<a [^>]*href=\"http[^>]*>", login):   # every external link opens a new tab
        assert 'target="_blank" rel="noopener"' in a, a
    assert re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", login) is None   # no emoji
    # the version line is filled in the signed-out footer as well
    assert 'document.getElementById("loginRelease")' in page


def test_hero_image():
    data = HERO.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) <= 400 * 1024
    width, height = struct.unpack(">II", data[16:24])
    assert 1400 <= width <= 1800 and height < width
    page = chinese(ADMIN_HTML.read_text(encoding="utf-8"))
    assert f'width="{width}" height="{height}"' in page


try:
    from test_case_48_project_display_name import runtime  # noqa: F401,E402
except ModuleNotFoundError:
    runtime = None


@pytest.mark.skipif(runtime is None, reason="fastapi is not installed")
def test_admin_page_route(runtime, monkeypatch):
    _, c = runtime
    monkeypatch.setenv("ROAN_POOL_RENT_URL", "https://mirror.example.com/rent")
    monkeypatch.setenv("ROAN_SIGNUP_URL", "https://mirror.example.com/apply")
    r = c.get("/admin", headers=LOCAL)
    page = r.text
    assert login_links.MARK not in page and login_links.SIGNUP_MARK not in page and login_links.FOOTER_MARK not in page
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
        elif path == "/admin/img/login-hero.png":
            route.fulfill(status=200, content_type="image/png", body=HERO.read_bytes())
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
    (1280, 590), (1366, 650), (1440, 800), (1024, 700), (769, 650),
    (390, 844), (375, 812), (360, 740), (360, 640), (320, 568),
])
def test_first_viewport(chrome, signed_out_site, width, height):
    """LOGIN_VIEWPORT_SHOTS and LOGIN_FULL_SHOTS optionally save the untouched viewport and full page."""
    base, serve = signed_out_site
    phone = width <= 768
    page = chrome.new_page(viewport={"width": width, "height": height}, service_workers="block",
                           is_mobile=phone, has_touch=phone)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    hero_requests = []
    page.on("request", lambda req: hero_requests.append(req) if req.url.endswith("/login-hero.png") else None)
    page.route("**/*", serve)
    url = base + "/admin#devices"
    page.goto(url)
    page.wait_for_selector("#loginIdeBtns a.lrDl")
    # Only the public home displays the product preview.
    assert not page.locator(".lgShot").is_visible() and not hero_requests
    page.wait_for_function("document.activeElement.id === 'emailInput'")
    assert page.evaluate("scrollY === 0 && document.documentElement.scrollWidth <= innerWidth")
    assert sorted(page.locator("#loginIdeBtns a").all_text_contents()) == ["Mac", "Mac（Intel）", "Windows"]
    assert page.locator(".lrBtn").count() == 4
    assert page.locator(".lrTitle").count() == 3
    # Non-nested boxes so we can check every pair, including adjacent buttons and each download link.
    hero = ".brandOut b, .brandOut span, .lgHead, .lgLede, #emailForm .s, #emailInput, #emailGo, .lgSignupLink, .lgStepsTitle"
    assert page.locator(hero).count() == 9
    selectors = hero + ", header [data-jump], .lrTitle, .lrDesc, .lrBtn, .lrIdeAsk, .lrDl, .lrLink, #loginIdeOpen"
    boxes = page.locator(selectors).evaluate_all("""els => els.map(el => {
        const r = el.getBoundingClientRect();
        const required = !el.closest('.lgSteps') || (innerWidth <= 768 && el.matches('.lgStepsTitle'));
        return {name: el.id || el.textContent, required, ...r.toJSON(),
                visible: el.checkVisibility({opacityProperty: true, visibilityProperty: true}),
                // overflow: visible cuts nothing off, and a fallback font may be a little taller than line-height
                clipped: ((css, spare) => el.scrollWidth > el.clientWidth + spare(css.overflowX) ||
                    el.scrollHeight > el.clientHeight + spare(css.overflowY))(
                    getComputedStyle(el), overflow => overflow === 'visible' ? parseFloat(getComputedStyle(el).fontSize) * .15 : 0),
                button: el.matches('.lrBtn')};
    })""")
    for i, b in enumerate(boxes):
        assert b["visible"] and not b["clipped"] and b["width"] > 0 and b["height"] > 0, b
        assert 0 <= b["left"] < b["right"] <= width and b["top"] >= 0, b
        if b["required"]:
            assert b["bottom"] <= height, b
        for a in boxes[:i]:
            assert (a["right"] <= b["left"] or b["right"] <= a["left"] or
                    a["bottom"] <= b["top"] or b["bottom"] <= a["top"]), (a, b)
    buttons = [b for b in boxes if b["button"]]
    email = [b for b in boxes if b["name"] in ("emailInput", "emailGo")]
    # the button stands under the field, as wide and as high
    assert len({(b["left"], b["width"], b["height"]) for b in email}) == 1
    assert email[0]["bottom"] < email[1]["top"] <= email[0]["bottom"] + 16
    named = {b["name"]: b for b in boxes}
    head, field = named["企业自有分布式 Agent 算力池"], named["emailInput"]
    assert head["bottom"] < field["top"] if phone else head["right"] <= field["left"]
    assert len({b["height"] for b in buttons}) == 1
    assert buttons[0]["top"] == buttons[1]["top"]
    if not phone:
        assert len({b["top"] for b in buttons}) == 1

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

    for label, target, actions in [
        ("获取终端", '[data-card="pool"]', ".lrBtn"),
        ("远程管理", '[data-card="rustdesk"]', ".lrBtn"),
        ("下载 ROAN IDE", ".lrIde", ".lrDl"),
        ("接入 AI 工具", '[data-card="ide"]', "#loginToolGo"),
    ]:
        page.evaluate("scrollTo(0, 0)")
        jump = page.get_by_role("button", name=label, exact=True)
        assert hit(jump) and jump.is_enabled(), label
        if phone:
            jump.tap()
        else:
            jump.click()
        assert page.url == url
        detail = page.locator(target)
        assert detail.evaluate("el => document.activeElement === el")
        assert page.evaluate("scrollY > 0 && scrollX === 0 && document.documentElement.scrollWidth <= innerWidth")
        assert hit(detail), target
        links = detail.locator(actions).all()
        assert links and all(hit(link) for link in links), label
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
                assert 112 <= title["height"] <= 118  # two lines
                assert title["x"] == page.locator(".lgSteps").bounding_box()["x"] == (width - 1152) / 2
                assert field["width"] == 382 and field["x"] > width / 2
                assert abs(page.locator(".lgSteps").bounding_box()["y"] - height * .53) <= 2
            page.fill("#emailInput", "invalid")
            page.click("#emailGo")
            page.wait_for_selector("#emailErr")
            assert page.locator("#emailInput").bounding_box() == field


@pytest.mark.skipif(not os.getenv("LOGIN3_SHOTS"), reason="set LOGIN3_SHOTS to regenerate design screenshots")
def test_screenshots(chrome, signed_out_site):
    """docs/design/login-3: the signed-out page at 1440 and 390, default links, synthetic IDE addresses."""
    base, serve = signed_out_site
    out = Path(os.environ["LOGIN3_SHOTS"])
    out.mkdir(parents=True, exist_ok=True)
    errors = []
    for width, height in ((1440, 900), (390, 844)):
        with chrome.new_context(viewport={"width": width, "height": height}, device_scale_factor=2,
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
            assert signup["y"] == form["y"] and signup["x"] + signup["width"] == form["x"] + form["width"]
            if width > 768:
                assert head["x"] + head["width"] < form["x"]
            else:
                assert head["y"] + head["height"] <= form["y"]
            assert not page.locator(".lgShot").is_visible()
            # one size, one row per layer: cards, buttons, small links line up
            boxes = page.evaluate("""() => [...document.querySelectorAll('.lrCard')].map(c => {
                const r = e => { const b = c.querySelector(e).getBoundingClientRect(); return [b.top, b.height, b.width].map(Math.round); };
                const b = c.getBoundingClientRect(), R = Math.round;
                return { card: [R(b.top), R(b.width), R(b.height)], btn: r('.lrBtns > *'), foot: r('.lrFoot'),
                         num: c.querySelector('.lrNum').textContent,
                         over: [...c.querySelectorAll('.lrBtn')].some(a => a.scrollWidth > a.clientWidth) }; })""")
            assert [b["num"] for b in boxes] == ["1", "2", "3"]
            assert not any(b["over"] for b in boxes)
            if width > 768:   # one row on desktop: equally high columns; stacked on phones they keep their own height
                assert len({b["card"][2] for b in boxes}) == 1
            assert len({b["btn"][1] for b in boxes}) == 1   # every button one height
            if width > 768:
                assert len({b["btn"][0] for b in boxes}) == 1 and len({b["foot"][0] for b in boxes}) == 1
            # 打开 ROAN IDE beside the main button, the downloads under both, nothing over the edge
            card, opener = box('[data-card="ide"]'), box("#loginIdeOpen")
            assert box("#loginToolGo")["y"] == opener["y"] < box("#loginIdeBtns")["y"]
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
            assert page.inner_text("#loginIdeBtns .ideWant") == "Mac"
    assert not errors, errors
