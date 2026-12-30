"""ROAN IDE download entries on the scheduler's own pages, all from ROAN_IDE_DOWNLOADS."""
import json
import os
from pathlib import Path

import pytest
from page_source import chinese

try:   # the scheduler's own dependencies (requirements.txt); the static checks below run without them
    from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
    server = pytest.mark.usefixtures()
except ModuleNotFoundError:
    server = pytest.mark.skip(reason="fastapi is not installed")

LOCAL = {"Host": "127.0.0.1:8787"}
RELEASE = {"mac": {"url": "https://dl.example.com/ide-arm64.dmg", "x64_url": "https://dl.example.com/ide-x64.dmg",
                   "version": "1.4.0"},
           "win": {"url": "https://dl.example.com/ide.exe", "version": "1.4.0"},
           "token": "not-for-the-page"}
ADMIN_HTML = Path(__file__).resolve().parent.parent / "server" / "static" / "admin.html"
CONNECT_HTML = ADMIN_HTML.parent / "connect-ide.html"
IDE_PAGE = "/admin/connect/ide?state=s-Abc_123.xyz~&redirect=roan://auth"


@server
def test_downloads_route(runtime, monkeypatch):
    _, c = runtime
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(RELEASE))
    r = c.get("/v1/ide/downloads", headers=LOCAL)   # no sign-in
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json() == {"configured": True, "version": "1.4.0",
                        "mac": {"url": RELEASE["mac"]["url"], "x64_url": RELEASE["mac"]["x64_url"], "version": "1.4.0"},
                        "win": {"url": RELEASE["win"]["url"], "version": "1.4.0"}}
    assert "not-for-the-page" not in r.text


@server
@pytest.mark.parametrize("value", [None, "", "not json", "[]", json.dumps({"mac": {"url": "javascript:alert(1)"},
                                                                           "win": {"url": "/relative.exe"}})])
def test_not_configured_no_dead_link(runtime, monkeypatch, value):
    s, c = runtime
    if value is None:
        monkeypatch.delenv("ROAN_IDE_DOWNLOADS", raising=False)
    else:
        monkeypatch.setenv("ROAN_IDE_DOWNLOADS", value)
    assert c.get("/v1/ide/downloads", headers=LOCAL).json() == {"configured": False, "version": None,
                                                                 "mac": None, "win": None}
    web = login(s, c, "member", ["default"])
    page = c.get(IDE_PAGE, headers=web | LOCAL).text
    assert "下载地址未配置，请联系管理员" in page and "javascript:" not in page and "ide.roan.example.com" not in page


@server
def test_partial_and_connect_page(runtime, monkeypatch):
    s, c = runtime
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps({"mac": {"url": "https://dl.example.com/a.dmg"},
                                                         "win": {"url": "ftp://dl.example.com/x.exe"}}))
    d = c.get("/v1/ide/downloads", headers=LOCAL).json()
    assert d["configured"] and d["win"] is None and d["mac"]["x64_url"] is None and d["version"] is None
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(RELEASE))
    web = login(s, c, "member", ["default"])
    page = c.get(IDE_PAGE, headers=web | LOCAL).text
    for url in (RELEASE["mac"]["url"], RELEASE["mac"]["x64_url"], RELEASE["win"]["url"]):
        assert f'href="{url}"' in page
    assert "__IDE_DOWNLOADS__" not in page


def test_no_fixed_download_host():
    """Every entry reads the deployment's value: no roan.example.com download address written into the pages."""
    for path in (ADMIN_HTML, CONNECT_HTML):
        assert "ide.roan.example.com" not in path.read_text(encoding="utf-8")
    html = chinese(ADMIN_HTML.read_text(encoding="utf-8"))
    assert html.count('fetch("/v1/ide/downloads"') == 1 and "下载地址未配置，请联系管理员" in html


def test_invite_mails_mention_ide():
    from server import mailer
    for subject, text, html in (mailer.invite_mail("https://x.example/admin", "示例", "成员"),
                                mailer.invitation_mail("https://x.example/admin#invite=t", "示例", "a@example.com")):
        assert "登录后可在「接入工具」下载 ROAN IDE" in text and "登录后可在「接入工具」下载 ROAN IDE" in html


@server
@pytest.mark.skipif(not os.getenv("STD87_SHOTS"), reason="set STD87_SHOTS to regenerate design screenshots")
@pytest.mark.parametrize("configured", [True, False])
def test_screenshots(runtime, monkeypatch, configured):
    """docs/design/std87: 首次引导, 接入工具 drawer and the login page at 1440, with and without ROAN_IDE_DOWNLOADS.
    Synthetic addresses only; no key is ever shown."""
    from playwright.sync_api import sync_playwright

    s, c = runtime
    if configured:
        monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps(RELEASE))
    else:
        monkeypatch.delenv("ROAN_IDE_DOWNLOADS", raising=False)
    tag = "configured" if configured else "unconfigured"
    out = Path(os.environ["STD87_SHOTS"])
    out.mkdir(parents=True, exist_ok=True)
    r = c.post("/v1/members", headers=ADMIN, json=dict(email="dev@example.com", name="示例成员", role="member",
                                                       invite=False, projects=["default"]))
    assert r.status_code == 201, r.text
    r = c.post("/v1/members", headers=ADMIN, json=dict(email="admin@example.com", name="示例管理员", role="admin",
                                                       invite=False, projects=["default"]))
    assert r.status_code == 201, r.text
    for token, email in (("shot", "dev@example.com"), ("shotadmin", "admin@example.com")):
        s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
                 s.token_hash(token), s.project(), email, s.now(3600))
    base = "http://127.0.0.1:8787"

    def serve(route):
        req = route.request
        headers = {k: v for k, v in req.headers.items() if k.lower() not in ("host", "content-length")}
        resp = c.request(req.method, req.url[len(base):], headers=headers | LOCAL, content=req.post_data_buffer,
                         follow_redirects=False)
        route.fulfill(status=resp.status_code, headers=dict(resp.headers), body=resp.content)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        errors = []
        # signed out: the login page
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        ctx.route(base + "/**", serve)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base + "/admin")
        page.wait_for_selector("#loginIdeBtns > *")
        assert ("Windows" in page.inner_text("#loginIdeBtns")) == configured
        page.screenshot(path=out / f"login-{tag}-1440.png")
        ctx.close()
        # a new member's first visit: 首次引导, then 接入工具
        ctx = browser.new_context(viewport={"width": 1440, "height": 1000}, device_scale_factor=1)
        ctx.add_cookies([{"name": s.SESSION_COOKIE, "value": "shot", "url": base}])
        ctx.route(base + "/**", serve)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base + "/admin#workbench")
        page.locator("#startIdeFold > summary", has_text="下载 ROAN IDE").click()
        page.wait_for_selector("#startIde .ideAddr")
        assert page.inner_text("#startIde output") == base
        # this computer's download as the button (the others small), 打开 ROAN IDE beside it
        assert (page.locator("#startIde a.ideBtn").count() == 1) == configured
        assert page.inner_text("#startIde .ideOpen") == "打开 ROAN IDE"
        assert page.locator("#startIde .ideNone").count() == (0 if configured else 1)
        page.wait_for_timeout(300)
        page.screenshot(path=out / f"start-{tag}-1440.png", full_page=True)
        ctx.close()
        # an admin's own workbench: 接入工具 drawer, ROAN IDE on top
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        ctx.add_cookies([{"name": s.SESSION_COOKIE, "value": "shotadmin", "url": base}])
        ctx.route(base + "/**", serve)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base + "/admin#workbench")
        page.wait_for_selector("#wbClientsBtn", state="visible")
        page.wait_for_timeout(800)
        page.click("#wbClientsBtn")
        page.wait_for_selector("#wbIdeCard .ideAddr", state="visible")
        page.wait_for_timeout(400)
        assert page.evaluate("document.documentElement.scrollWidth") == 1440
        page.screenshot(path=out / f"drawer-{tag}-1440.png")
        ctx.close()
        browser.close()
    assert not errors, errors


def test_case_90_open_ide_entry():
    """「打开 ROAN IDE」 is the roan://login deep link with this origin; 已装过 = the server's ide_authorized or
    this browser's own record of one opening; no iframe / pop-up probing."""
    html = chinese(ADMIN_HTML.read_text(encoding="utf-8"))
    assert '"roan://login?server=" + encodeURIComponent(location.origin)' in html
    assert "u.ide_authorized" in html and "m.ide_authorized" in html and '"roanIdeOpened"' in html
    for text in ("打开 ROAN IDE", "下载 ROAN IDE", "重新下载", "未检测到 ROAN IDE，请先安装。"):
        assert text in html
    # The API test frame is unrelated to opening the desktop app.
    launch = html[html.index("function openIde("):html.index("const ideVersion =")]
    assert "location.href =" in launch and "iframe" not in launch.lower()
    assert "window.open(\"roan:" not in html
