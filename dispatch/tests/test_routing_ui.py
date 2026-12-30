"""Check real settings, task detail, and the category change at desktop and phone widths."""
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from sources_util import Pool
from test_design_ui import fits, inside
from test_send_run1 import open_bench
from test_case_48_project_display_name import login, runtime  # noqa: F401


@pytest.mark.parametrize("width", [1440, 1024, 360])
def test_table_and_rerun(runtime, width):
    s, c = runtime
    auth = login(s, c, "admin", ["default"])
    viewport = dict(width=width, height=900)
    order = c.post("/v1/tasks", headers=auth, json=dict(prompt="给咖啡店做一张海报", project="default")).json()
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, auth, viewport)
        page.set_default_timeout(6000)
        def check(loc, name):
            expect(loc).to_be_visible()
            loc.scroll_into_view_if_needed()
            inside(page, loc, viewport)
            assert loc.evaluate("x => x.scrollWidth <= x.clientWidth + 1")
            fits(page, viewport)
            if directory := os.getenv("ROUTE_SHOTS"):
                loc.screenshot(path=str(Path(directory) / f"{name}-{width}.png"))

        try:
            page.locator('#bPanel .activityRow[data-id="%s"]' % order["id"]).click(position={"x": 4, "y": 4})
            line = page.locator("#tdRoute")
            expect(line).to_contain_text("Codex 工位")
            expect(line).to_contain_text("通道")
            check(line, "detail")
            line.get_by_role("button", name="更改类型并重试", exact=True).click()
            picker = page.locator("#askDlg").get_by_role("combobox", name="任务类型", exact=True)
            picker.select_option("video")
            check(page.locator("#askDlg"), "switch")
            page.locator("#askYes").click()
            expect(line).to_contain_text("视频（指定）")
            expect(page.locator("#tdResult")).to_contain_text("通道")
            assert s.db.one("SELECT count(*) n FROM tasks WHERE kind='media' AND status='failed'")["n"] == 1
            page.click("#tdClose")
            Pool(s, c).channel("studio", "Studio", kinds=("image",))
            page.goto("http://testserver/admin#settings")
            page.locator('#setNav a[href="#settings/policy"]').click()
            page.locator('[data-fold="routes"] > summary').click()
            table = page.locator("#policyBody .routeTable")
            expect(table.locator("tbody tr")).to_have_count(4)
            expect(table.locator('[data-type="design"]')).to_contain_text("按量计费")
            check(table, "policy")
            # 「生图执行线路：优先 Codex 订阅」 is now the subscription's place among the image sources.
            page.get_by_role("tab", name="图像", exact=True).click()
            codex = page.locator('.psrc tr[data-source="sub:codex"]')
            inside(page, codex, viewport)
            while codex.locator(".ord b").inner_text() != "1":
                codex.locator(".grip").press("ArrowUp")
            if not codex.get_by_role("switch").is_checked():
                codex.get_by_role("switch").check()
            page.locator("#policyFoot .primary").click()
            expect(page.locator("#policyNote")).to_contain_text("已保存，对新任务生效。")
            expect(table.locator('[data-type="design"]')).to_contain_text("Codex 订阅")
            assert s.dispatch.current(s.db)["image_priority"] == "codex"
            assert not errors
        finally:
            browser.close()
