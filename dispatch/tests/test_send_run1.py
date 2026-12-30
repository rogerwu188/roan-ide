"""Tasks submitted by tools appear on the personal dashboard and in Tasks."""
import pytest
from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import login, runtime  # noqa: F401
from test_workbench_layout import launch_chrome, route

LAPTOP, PHONE = {"width": 1280, "height": 590}, {"width": 390, "height": 844}
VIEWPORTS = pytest.mark.parametrize("viewport", [LAPTOP, PHONE], ids=["1280x590", "390x844"])
RUN_LIST = "status=queued%2Cleased%2Crunning"


def open_bench(pw, c, auth, viewport, hooks=()):
    """The workbench with project default chosen. hooks: (url glob, handler) routes added after the base route."""
    browser = launch_chrome(pw)
    page = browser.new_page(viewport=viewport)
    page.clock.install()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", route(c, auth))
    for glob, handler in hooks:
        page.route(glob, handler)
    page.add_init_script("localStorage.setItem('ar_project', 'default')")
    page.goto("http://testserver/admin#workbench")
    expect(page.locator("#wbTotals strong")).to_have_count(4)
    return browser, page, errors


@VIEWPORTS
@pytest.mark.parametrize("role", ["member", "admin"])
def test_tool_orders_in_activity(runtime, viewport, role):
    s, c = runtime
    auth = login(s, c, role, ["default"])
    for n in range(10):
        res = c.post("/v1/tasks", headers=auth, json=dict(project="default", prompt=f"核对排班表 {n}"))
        assert res.is_success, res.text
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, auth, viewport)
        try:
            rows = page.locator("#bPanel .activityRow")
            expect(rows).to_have_count(8)
            expect(rows.first).to_contain_text("核对排班表 9")
            expect(page.locator("#wbTotals small").last).to_have_text("排队 10")
            rows.first.click()
            expect(page.locator("#tdTitle")).to_contain_text("核对排班表 9")
            page.click("#tdClose")
            page.click("#wbAll")
            expect(page.locator("#feed .item")).to_have_count(10)
            assert not errors
        finally:
            browser.close()
