"""A new member connects a tool, creates a project and copies an example."""
import pytest
from playwright.sync_api import expect, sync_playwright

from test_proj_label_create import DESKTOP, MIRROR, PHONE, site
from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401
from test_workbench_layout import route

VIEWPORTS = pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["1280x590", "390x844"])


def nothing_issued(s):
    """No key, connect code, session or project session was made for anyone on the way."""
    for table in ("client_keys", "connect_codes", "personal_key_clients", "inbox_sessions", "project_sessions"):
        assert s.db.one(f"SELECT COUNT(*) n FROM {table}")["n"] == 0, table


def fresh_bench(pw, c, auth, viewport):
    browser = pw.chromium.launch(channel="chrome")
    page = browser.new_page(viewport=viewport)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", route(c, auth))
    page.goto("http://testserver/admin")   # no hash, nothing in localStorage: the very first visit
    return browser, page, errors


@VIEWPORTS
@pytest.mark.parametrize("assigned", [[], ["default"]])
def test_first_guide(runtime, monkeypatch, viewport, assigned):
    s, c = runtime
    site(monkeypatch, MIRROR)
    member = login(s, c, "member", assigned)
    with sync_playwright() as pw:
        browser, page, errors = fresh_bench(pw, c, member, viewport)
        try:
            expect(page.locator("#startToggle")).to_have_attribute("aria-expanded", "true")
            expect(page.locator("#startTool h2")).to_have_text("接入工具")
            expect(page.locator("#startTask h2")).to_contain_text("在工具中提交测试任务")
            page.click("#startTool h2")
            expect(page.locator("#startTool")).to_contain_text("在手机上查看进度、下载结果和处理待办。")
            if not assigned:
                page.click("#startProject h2")
                page.fill("#startName", "引导里建的")
                page.click("#startForm button[type=submit]")
                expect(page.locator("#startProject.done")).to_be_visible()
                expect(page.locator("#startSample")).to_contain_text("引导里建的")
            expect(page.locator("#startSample")).to_contain_text("判断闰年")
            expect(page.locator("#startCopy")).to_have_count(1)
            nothing_issued(s)
            assert not errors
        finally:
            browser.close()


def test_login_page_untouched(runtime):
    """Signed out: the login page, no workbench, no pool request."""
    s, c = runtime
    asked = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(viewport=PHONE)
            page.on("request", lambda r: asked.append(r.url))
            page.route("**/*", route(c, {}))
            page.goto("http://testserver/admin")
            expect(page.locator("#wbTotals")).to_be_hidden()
            expect(page.locator("#startCard")).to_be_hidden()
            assert not [u for u in asked if "/v1/pool/summary" in u]
        finally:
            browser.close()
