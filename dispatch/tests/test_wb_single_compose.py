"""A composer must not be present, including after a reload or keyboard shortcuts."""
import pytest
from playwright.sync_api import expect, sync_playwright

from test_send_run1 import VIEWPORTS, open_bench
from test_case_48_project_display_name import login, runtime  # noqa: F401


@VIEWPORTS
@pytest.mark.parametrize("role", ["member", "admin"])
def test_read_only_pages(runtime, viewport, role):
    s, c = runtime
    auth = login(s, c, role, ["default"])
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, auth, viewport)
        try:
            for stage in ("workbench", "feed", "reload"):
                if stage == "feed":
                    page.click("#wbAll")
                if stage == "reload":
                    page.reload()
                expect(page.locator("#wbTotals" if stage == "workbench" else "#fSearch")).to_be_visible()
                expect(page.locator("#composer,#bSend,#bPrompt,#tbBody,#tbTo,#wbCompose,#wbPrompt,#startWebGo")).to_have_count(0)
                if stage != "workbench":
                    page.fill("#fSearch", "核对本周排班表")
                page.keyboard.press("Control+Enter")
                page.keyboard.press("Meta+Enter")
            assert not s.db.one("SELECT id FROM tasks")
            assert not errors
        finally:
            browser.close()
