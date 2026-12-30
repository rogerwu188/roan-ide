"""Check bilingual layouts and interaction against a real ASGI app with synthetic accounts."""
import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from test_cont_quota_acceptance import PROJECT, rt  # noqa: F401
from test_merge_inbox import message, run, setup
from test_merge_queue_browser import open_drawer
from test_workbench_layout import route


def test_workbench(rt):
    s, c, p = setup(rt)
    web, key = p["lead"][0], p["bob"][1]
    tid = run(c, key)
    message(c, key, f"请合并并发布 {tid}", target="lead", title="修复报表 · Export reports")
    message(c, key, "Check the report " + "x" * 160, target="lead", title="核对结果 · Check results")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            for locale in ("en-US", "zh-CN"):
                en = locale == "en-US"
                for width in (1440, 1024, 360):
                    page = browser.new_page(viewport={"width":width, "height":900}, locale=locale,
                                            is_mobile=width == 360, has_touch=width == 360)
                    page.set_default_timeout(10000)
                    errors = []
                    page.on("pageerror", lambda err: errors.append(err.name))
                    page.route("**/*", route(c, web))
                    page.add_init_script(f"localStorage.setItem('ar_project','{PROJECT}')")
                    page.goto("http://testserver/admin#workbench")
                    inbox = page.locator("#sentToMe")
                    expect(inbox).to_contain_text("Sent to me" if en else "发给我的")
                    expect(page.locator("#mnWb")).to_have_text("2")
                    expect(page.locator("#bNeedN")).to_have_text("2")
                    page.locator('#bNeed [data-source="merge"] button').first.click()    # 待处理 opens the window, at this one
                    expect(inbox.get_by_role("button", name="Review" if en else "审批", exact=True)).to_be_visible()
                    assert inbox.locator(".wbLine b").first.bounding_box()["height"] < 56
                    for selector in ("html", "#incoming", "#sentToMe"):
                        assert page.locator(selector).evaluate("e => e.scrollWidth <= e.clientWidth + 1"), (selector, width)
                    if out := os.getenv("INBOX_SHOTS"):
                        page.locator("#incoming").screenshot(path=Path(out)/f"inbox-{locale}-{width}.png")
                    inbox.locator("summary").nth(1).click()
                    expect(inbox.locator("details").nth(1).get_by_role("button", name="Reply and close" if en else "回复并完成")).to_be_visible()
                    page.click("#closeInbox")
                    if page.locator("#personalBtn").is_visible():
                        page.click("#personalBtn")
                    else:
                        page.click("#wbMenuBtn")
                        page.locator("#wbMenu").get_by_text("Personal settings" if en else "个人设置").click()
                    prefs = page.locator("#personalPrefs")
                    expect(prefs).to_be_visible()
                    assert prefs.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
                    if out:
                        prefs.screenshot(path=Path(out)/f"preferences-{locale}-{width}.png")
                    page.click("#personalDrawer [data-close]")
                    open_drawer(page)
                    policy = page.locator("#mergePolicy")
                    expect(policy).to_contain_text("Release steps" if en else "发布步骤")
                    policy.scroll_into_view_if_needed()
                    assert policy.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
                    if out:
                        policy.screenshot(path=Path(out)/f"policy-{locale}-{width}.png")
                    if width == 360:
                        policy.locator("select").select_option("confirm")
                        policy.locator("textarea").fill("deploy/ship.sh")
                        policy.get_by_role("checkbox").uncheck()
                        policy.get_by_role("button", name="Save" if en else "保存").click()
                        expect(policy.locator("[role=status]")).to_have_text("Saved" if en else "已保存")
                        path = f"/v1/projects/{PROJECT}/merge-policy"
                        stored = c.get(path, headers=web).json()
                        assert stored == dict(mode="confirm", release_steps="deploy/ship.sh", allow_member_release=False,
                                              release_check_url="", release_wait_s=3600)
                        assert c.put(path, headers=web, json=dict(mode="lead_ai")).is_success
                    assert not errors
                    page.close()
        finally:
            browser.close()


def test_overview_and_reply(rt):
    s, c, p = setup(rt)
    web, sender = p["boss"][0], p["bob"][1]
    message(c, sender, "交付情况", target="boss")
    message(c, sender, "请核对", target="boss")
    s.disk_notice("host", 100, {(PROJECT, "boss")})
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            for locale in ("en-US", "zh-CN"):
                page = browser.new_page(viewport={"width":1440, "height":900}, locale=locale)
                page.route("**/*", route(c, web))
                page.add_init_script(f"localStorage.setItem('ar_project','{PROJECT}')")
                page.goto("http://testserver/admin#overview")
                expect(page.locator("#mnWb")).to_have_text("2", timeout=15000)
                text = "待回复消息 · 2" if locale == "zh-CN" else "Messages awaiting reply · 2"
                entry = page.locator("#ovNeed .ovNeedItem").filter(has_text=text)
                expect(entry).to_be_visible(timeout=15000)
                assert int(page.locator("#ovNeedN").text_content()) >= 2
                for width in (1440, 360, 1024):
                    page.set_viewport_size({"width":width, "height":900})
                    assert entry.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
                    if out := os.getenv("INBOX_SHOTS"):
                        entry.screenshot(path=Path(out)/f"overview-{locale}-{width}.png")
                if locale == "en-US":
                    page.close()
            entry.get_by_role("button", name="查看").click()
            expect(page.locator("#systemInbox")).to_contain_text("系统通知", timeout=15000)
            for remaining in (1, 0):
                page.locator('#bNeed [data-source="message"] button').first.click()
                first = page.locator("#sentToMe details[open]")
                first.get_by_role("button", name="回复并完成").click()
                first.locator("textarea").fill("已核对")
                first.get_by_role("button", name="确认", exact=True).click()
                expect(page.locator("#sentToMe details")).to_have_count(remaining, timeout=15000)
            expect(page.locator("#sentToMe")).to_have_count(0)
            page.click("#wbMenuBtn")
            page.click("#personalBtn")
            switches = page.locator("#personalPrefs input")
            switches.first.uncheck()
            expect(page.locator("#personalPrefs [role=status]")).to_have_text("已保存")
            switches.last.check()
            expect(switches.last).to_be_enabled()
            assert c.get("/v1/me/inbox", headers=web).json()["preferences"] == dict(notify=False, ai_first=True)
        finally:
            browser.close()
