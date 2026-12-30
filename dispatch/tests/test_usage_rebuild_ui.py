"""Admin path from an anomaly to the affected day and review after reconstruction."""
import sqlite3
from contextlib import closing

from playwright.sync_api import expect, sync_playwright

from server import usage_rebuild
from test_pool2_reserve_display import PHONE, fits, open_page
from test_case_48_project_display_name import login, runtime  # noqa: F401


def test_progress_basis_and_anomaly_link(runtime):
    app, client = runtime
    auth = login(app, client, "admin", [])
    day = app.now()[:10]
    app.db.run("""INSERT INTO task_tokens(task_id,part,project,day,adapter,tokens,orders)
               VALUES('missing',0,'default',?,'codex',1000000,1)""", day)
    app.db.run("""INSERT INTO usage_usd(task_id,part,incomplete,reason,reviewed,pending)
               VALUES('missing',0,1,'no_model',1,0)""")
    with closing(sqlite3.connect(app.db.path, isolation_level=None)) as conn, sync_playwright() as pw:
        conn.row_factory = sqlite3.Row
        assert usage_rebuild.step(conn) and usage_rebuild.step(conn)
        conn.execute("UPDATE usage_ledger SET posted=NULL")
        browser, page, errors = open_page(pw, client, auth, PHONE, "overview", locale="zh-CN")
        try:
            alert = page.locator("#ovNeed .ovNeedItem").filter(has_text="超过 1%")
            expect(alert).to_contain_text(day, timeout=15000)
            alert.get_by_role("button", name="查看用量").click()
            expect(page.locator("#usageReport")).to_contain_text("历史账目整理中", timeout=15000)
            assert f"start={day}&end={day}" in page.url
            while usage_rebuild.step(conn):
                pass
            expect(page.locator("#usageReport")).not_to_contain_text("历史账目整理中", timeout=20000)
            expect(page.locator("#usagePage .uMetricLink")).to_have_count(0)
            page.click("#usageDetails summary")
            expect(page.locator("#usageDetails")).to_contain_text("按同模型比例")
            expect(page.locator("#usageDetails")).to_contain_text("已入账")
            expect(page.locator("#usageDetails")).to_contain_text("未记录渠道")
            fits(page)
            assert not errors
        finally:
            browser.close()
