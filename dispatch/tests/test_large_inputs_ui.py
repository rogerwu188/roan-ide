"""Offline admin: how far large input files are, and the retry button. Synthetic tasks only."""
from playwright.sync_api import expect

from test_admin_members_browser import browser, open_page, MOCK, URL  # noqa: F401

SETUP = f"""
const base = {{project:"default", kind:"run", created_at:"2026-12-24T10:00:00.000Z", attempt:0, max_attempts:3}};
data["tasks/t_{1:016x}"] = {{...base, id:"t_{1:016x}", title:"下载中", status:"running",
  stage:"备料中：附件 320 / 1123 MB"}};
data["tasks/t_{2:016x}"] = {{...base, id:"t_{2:016x}", title:"复制中", status:"queued",
  queue_reason:"attachments_preparing", input_prep:{{state:"preparing", text:"附件准备中 64 / 1123 MB", can_retry:false}}}};
data["tasks/t_{3:016x}"] = {{...base, id:"t_{3:016x}", title:"复制失败", status:"failed",
  error_code:"OUTPUT_REF_STORAGE", error_msg:"附件准备失败：存储暂时不可用", input_prep:{{state:"failed", can_retry:true}}}};
for (const n of "123") data["tasks/t_"+n.repeat(16)+"/events/recent"] = {{events:[]}};
data.stats = {{queued:1}}; data.slots = {{machines:[],projects:[],by_adapter:{{}},lease_attention:
  ["1","2","3"].map(n => ({{id:"t_"+n.repeat(16),project:"default",reason:"任务 "+n,can_retry:false,retries:0}}))}};
"""


def test_progress_and_retry(browser):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, offline=True, service_workers="block")
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(e.message))
    page.set_default_timeout(8000)
    page.add_init_script(MOCK)
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body="<html></html>")
               if r.request.url == URL else r.abort())

    def show(n):
        page.locator("#ovNeed .ovNeedItem").filter(has_text="任务 " + n).get_by_text("查看任务").click()

    try:
        open_page(page, SETUP, view="overview")
        show("1")
        expect(page.locator("#tdMeta")).to_contain_text("准备中 附件 320 / 1123 MB")
        expect(page.locator("#tdStatus")).to_contain_text("准备中")
        page.locator("#tdClose").click()
        show("2")
        expect(page.locator("#tdStatus")).to_have_text("附件准备中")
        expect(page.locator("#tdMeta")).to_contain_text("附件准备中 64 / 1123 MB")
        page.locator("#tdClose").click()
        show("3")
        page.locator("#tdMeta").get_by_text("重新上传").click()
        assert page.evaluate("window.write.slice(0,2)") == ["POST", f"tasks/t_{3:016x}/retry-attachments"]
        assert not errors
    finally:
        ctx.close()
