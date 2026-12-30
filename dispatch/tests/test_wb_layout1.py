"""Workbench layout across phone and desktop widths."""
import pytest
from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401
from test_workbench_layout import launch_chrome, route

ACCENT = "rgb(79, 70, 229)"
LAPTOP, DESK, PHONE, SMALL = ({"width": 1280, "height": 590}, {"width": 1440, "height": 900},
                              {"width": 390, "height": 844}, {"width": 360, "height": 640})
ALL = pytest.mark.parametrize("viewport", [LAPTOP, DESK, PHONE, SMALL], ids=["1280x590", "1440x900", "390x844", "360x640"])


def open_bench(pw, c, auth, viewport, project=""):
    browser = launch_chrome(pw)
    page = browser.new_page(viewport=viewport)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", route(c, auth))
    page.add_init_script(f"localStorage.setItem('ar_project', {project!r})")
    page.goto("http://testserver/admin#workbench")
    expect(page.locator("#wbTotals")).to_be_visible()
    expect(page.locator("#wbRecent")).to_be_visible()
    return browser, page, errors


def box(page, sel):
    return page.locator(sel).bounding_box()


def inside(inner, outer, slack=0.5):
    return (inner["x"] >= outer["x"] - slack and inner["y"] >= outer["y"] - slack and
            inner["x"] + inner["width"] <= outer["x"] + outer["width"] + slack and
            inner["y"] + inner["height"] <= outer["y"] + outer["height"] + slack)


def apart(a, b):
    return (a["x"] + a["width"] <= b["x"] + 0.5 or b["x"] + b["width"] <= a["x"] + 0.5 or
            a["y"] + a["height"] <= b["y"] + 0.5 or b["y"] + b["height"] <= a["y"] + 0.5)


def no_overflow(page):
    assert page.evaluate("document.documentElement.scrollWidth") <= page.viewport_size["width"]

    cols = page.locator("#wbTotals > *")
    expect(cols).to_have_count(4)
    boxes = [cols.nth(i).bounding_box() for i in range(4)]
    for i, col in enumerate(boxes):
        assert inside(col, box(page, "#wbTotals"))
        assert all(apart(col, prev) for prev in boxes[:i])


@ALL
def test_new_member_no_project(runtime, viewport):
    s, c = runtime
    auth = login(s, c, "member", [])
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, auth, viewport)
        try:
            no_overflow(page)
            expect(page.locator("#wbPending")).to_be_hidden()
            expect(page.locator("#wbClientsBtn")).to_be_visible()
            expect(page.locator("#wbMember")).to_be_hidden()
            page.click("#wbMenuBtn")
            expect(page.locator("#bProjNew")).to_be_visible()
            assert not errors
        finally:
            browser.close()
