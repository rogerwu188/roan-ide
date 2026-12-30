"""Offline admin with synthetic projects, queue alerts, timings and pin actions."""
import pytest
from playwright.sync_api import expect

from test_admin_members_browser import browser, open_page, MOCK, URL  # noqa: F401

SETUP = f"""
const sample = {{ count:12, median_s:.3, p90_s:1.2, max_s:532, over_3s:1,
  slow:[{{id:"t_{1:016x}",seconds:532,reason:"指定机器工位已满"}}] }};
data.stats = {{queued:1,lease_speed:{{today:sample,week:sample}}}};
data.slots = {{machines:[],projects:[],by_adapter:{{}},lease_attention:[
  {{id:"t_{2:016x}",project:"default",reason:"有合规空位，工位未发起领单请求",can_retry:true,retries:2}}]}};
data["tasks/t_{1:016x}"] = {{id:"t_{1:016x}",project:"default",kind:"run",
  status:"succeeded",title:"模拟慢单",lease_timing:{{accept_s:532,prepare_s:4.1,launch_s:.4,first_reply_s:9,total_s:560}}}};
data["tasks/t_{2:016x}"] = {{id:"t_{2:016x}",project:"default",kind:"run",
  status:"queued",title:"模拟排队",pin_release:"{0:d}# 掉线，点这里改为任意机器", pin_release_en:"{0:d}# is offline — click to allow any machine"}};
for (const id of ["t_{1:016x}","t_{2:016x}"]) data["tasks/"+id+"/events/recent"]={{events:[]}};
"""


@pytest.mark.parametrize("width", [1440, 1024, 360])
def test_speed_and_retry(browser, width):
    ctx = browser.new_context(viewport={"width": width, "height": 900}, offline=True, service_workers="block", locale="zh-CN")
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(e.message))
    page.set_default_timeout(8000)
    page.add_init_script(MOCK)
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body="<html></html>")
               if r.request.url == URL else r.abort())
    try:
        open_page(page, SETUP, view="overview")
        expect(page.locator("#ovSpeed")).to_be_visible()
        summary = page.locator("#ovSpeedBox > summary")
        expect(summary).to_have_text("查看明细")
        expect(page.locator("#ovMetrics")).to_have_text("中位数0.3 秒90% 以内1.2 秒最慢8 分 52 秒")
        expect(page.locator("#speedRows")).to_be_hidden()
        summary.click()
        expect(page.locator("#speed-week")).to_contain_text("近 7 天")
        expect(page.locator("#speed-today .sp3")).to_contain_text("第 90 百分位1.2 秒最慢8 分 52 秒")
        page.locator("#speed-today summary").click()
        slow = page.locator("#speed-today .slowList button")
        expect(slow).to_contain_text("指定机器工位已满")
        need = page.locator("#ovNeed .ovNeedItem").filter(has_text=f"t_{2:016x}")
        expect(need).to_contain_text("空闲工位未请求任务")
        for item in (slow, need, page.locator("#speedRows")):
            assert item.evaluate("n => n.scrollWidth<=n.clientWidth+1 && n.getBoundingClientRect().right<=innerWidth+1")
        need.get_by_text("重试", exact=True).click()
        assert page.evaluate("window.write.slice(0,2)") == ["POST", f"tasks/t_{2:016x}/retry-lease"]
        slow.click()
        expect(page.locator("#tdMeta .leaseTimes")).to_contain_text("接收任务 8 分 52 秒 · 准备 4.1 秒 · 启动 0.4 秒 · 首次回复 9 秒")
        page.locator("#tdClose").click()
        need.get_by_text("查看任务").click()
        pin = page.locator("#tdMeta .pinRelease")
        expect(pin).to_contain_text(f"{0:d}# 掉线")
        pin.click()
        assert page.evaluate("window.write.slice(0,2)") == ["POST", f"tasks/t_{2:016x}/release-pin"]
        assert not errors
    finally:
        ctx.close()
