"""Only synthetic orders. Set MERGE_INBOX_SCREENSHOTS to keep the checked admin panels."""
import os
import re
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from test_cont_quota_acceptance import ADMIN, PROJECT, rt  # noqa: F401
from test_merge_inbox import assign, message, resolve, run, setup
from test_merge_queue_browser import open_drawer
from test_workbench_layout import route


def capture(page, selector, name):
    box = page.locator(selector)
    expect(box).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert box.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
    if folder := os.getenv("MERGE_INBOX_SCREENSHOTS"):
        # Only the relevant panels, never the signed-in account or personal key area.
        assert not re.search(r"@|(?:ark|ecc|eci|enr|trial|wkt)_|接入码|密钥", box.inner_text())
        width = page.viewport_size["width"]
        path = Path(folder) / f"{name}-{width}.png"
        if width == 390 and selector == "#feedCard":
            # Keep the navigation outside the list screenshot.
            box.evaluate("e => e.scrollIntoView({block: 'start'})")
            rows = box.locator('.item[data-kind="inbox"]')
            first, last = rows.first.bounding_box(), rows.nth(4).bounding_box()
            top, bottom = first["y"] - 6, last["y"] + last["height"] + 6
            assert top >= 0 and bottom <= page.viewport_size["height"]
            page.screenshot(path=path, clip=dict(x=0, y=top, width=width, height=bottom - top), animations="disabled")
        else:
            box.screenshot(path=path, animations="disabled")


def test_self_dispatched_merge_and_admin_correction(rt):
    s, c, people = setup(rt)
    web, key = people["boss"]
    tid = run(c, key, title="修复报表导出")
    run(c, people["lead"][1], title="修复筛选")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            for width in (1280, 390):
                p = browser.new_page(viewport={"width": width, "height": 900}, locale="zh-CN",
                                     is_mobile=width == 390, has_touch=width == 390, service_workers="block")
                p.route("**/*", route(c, web))
                p.add_init_script(f"localStorage.setItem('ar_project','{PROJECT}')")
                p.goto("http://testserver/admin#workbench")
                p.wait_for_selector("#wbProjBtn:visible, #wbMenuBtn:visible", timeout=15000)
                open_drawer(p)
                row = p.locator(f'#wbMerge .mrRow[data-task="{tid}"]')
                expect(row).to_be_visible()
                expect(p.locator("#bNeed")).not_to_contain_text("未设置负责人会话")
                row.get_by_role("button", name="已合并").click()
                row.get_by_role("button", name="恢复待合并").click()
                row.get_by_role("button", name="确认恢复").click()
                expect(row).to_contain_text("请填写更正原因")
                row.get_by_label("更正原因").fill("提交号误填")
                capture(p, "#wbMerge", "correct-merge")
                row.get_by_role("button", name="确认恢复").click()
                expect(row).to_contain_text("更正原因：提交号误填")
                expect(row.get_by_role("button", name="已合并")).to_be_visible()
                p.close()
        finally:
            browser.close()


def test_admin_inbox_layout(rt):
    s, c, people = setup(rt)
    web, key = people["boss"]
    s.db.run("UPDATE members SET name='林然' WHERE role='admin'")
    tid = run(c, key, title="修复报表导出时的日期格式")
    long_name = "华东地区产品和运营联合评审组" * 2
    message(c, web, "请审阅新版本的界面说明", target=long_name)
    ready = message(c, web, "核对本周交付清单", target="小唐")["id"]
    assert c.post(f"/v1/tasks/{ready}/done", headers=ADMIN, json={"receipt": "核对完毕"}).is_success
    busy = message(c, web, "确认本次更新范围", target="小林")["id"]
    assert c.post(f"/v1/tasks/{busy}/ack", headers=ADMIN).is_success
    waiting = message(c, web, "确认下次发布窗口")["id"]
    linked = message(c, web, f"请合并并发布 {tid}，验收已通过。", title="报表导出修复，请合并并发布")["id"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            for width, locale in [(1280, "zh-CN"), (390, "zh-CN"), (390, "en-US")]:
                english = locale == "en-US"
                suffix = "-en" if english else ""
                label = "Forwarded to the project lead" if english else "已转负责人执行"
                help_text = ("Project AI · Maintainer · Not received · With lead" if english else "项目 AI · Maintainer · 未收 · 当前处理人 lead")
                p = browser.new_page(viewport={"width": width, "height": 900}, locale=locale,
                                     is_mobile=width == 390, has_touch=width == 390, service_workers="block")
                p.set_default_timeout(18000)
                errors = []
                p.on("pageerror", lambda e: errors.append(e.name))
                p.route("**/*", route(c, web))
                p.add_init_script(f"localStorage.setItem('ar_project','{PROJECT}')")
                p.goto("http://testserver/admin#feed")
                feed = p.locator(f'#feed [data-id="{linked}"]')
                expect(feed.locator(".st")).to_have_text(label, timeout=18000)
                expect(p.locator(f'#feed [data-id="{waiting}"] .st')).to_have_text(
                    "Waiting for Maintainer to confirm" if english else "等待 Maintainer 确认")
                expect(p.locator(f'#feed [data-id="{busy}"] .st')).to_have_text(
                    "Received by 小林, in progress" if english else "小林 已收，处理中")
                expect(p.locator(f'#feed [data-id="{ready}"] .st')).to_have_text("Done" if english else "已完成")
                long_status = p.locator("#feed .st").filter(has_text=long_name)
                assert long_name in long_status.get_attribute("title")
                assert long_status.evaluate("e => getComputedStyle(e).textOverflow === 'ellipsis' && e.scrollWidth > e.clientWidth")
                capture(p, "#feedCard", "feed" + suffix)
                feed.click()
                p.click("#tdRaw")
                expect(p.locator("#dStatus")).to_have_text(label)
                assert p.locator("#dStatus").evaluate("e => e.scrollWidth <= e.clientWidth + 1")
                expect(p.locator("#dMeta")).to_contain_text(help_text)
                capture(p, "#detail", "detail" + suffix)
                p.click("#dClose")
                p.click("#tdClose")
                p.click('#menu [data-v="workbench"]')
                expect(p.locator("#bNeed")).to_contain_text(
                    "No project lead session configured" if english else "未设置负责人会话", timeout=18000)
                capture(p, "#bNeed", "admin-todo" + suffix)
                capture(p, "#wbRecent", "workbench" + suffix)
                open_drawer(p)
                expect(p.locator("#wbMerge .mrMessage")).to_contain_text(linked)
                expect(p.locator("#wbMerge .mrMessage")).to_contain_text("Release requested" if english else "请求发布")
                capture(p, "#wbMerge", "merge" + suffix)
                p.click("#wbProjDrawer [data-close]")
                p.locator('#bNeed [data-source="permission"] .todoActs button').last.click()
                expect(p.locator("#cProj")).to_have_value(PROJECT)
                expect(p.locator("#cRole")).to_have_value("Coordinator")
                # A cached older API response still renders via the legacy status dictionary.
                if width == 1280:
                    def legacy(request):
                        data = c.get("/v1/tasks", headers=web).json()
                        for t in data["tasks"]:
                            t.pop("status_text", None)
                            t.pop("status_text_en", None)
                        request.fulfill(json=data)

                    p.route("**/v1/tasks?*", legacy)
                    p.click('#menu [data-v="feed"]')
                    expect(feed.locator(".st")).to_have_text("未接收")
                assert not errors
                p.close()
            # The same dispatch is delivered when the role is configured. A missed claim
            # adds one warning for the administrator without creating a second inbox task.
            auth = assign(c)
            s.db.run("UPDATE merge_requests SET forwarded_at=? WHERE task_id=?", s.now(-601), tid)
            s.reap_overdue()
            for width, locale in [(1280, "zh-CN"), (390, "zh-CN"), (390, "en-US")]:
                english = locale == "en-US"
                p = browser.new_page(viewport={"width": width, "height": 900}, locale=locale,
                                     is_mobile=width == 390, has_touch=width == 390, service_workers="block")
                p.route("**/*", route(c, web))
                p.add_init_script(f"localStorage.setItem('ar_project','{PROJECT}')")
                p.goto("http://testserver/admin#workbench")
                expect(p.locator("#bNeed")).to_contain_text(
                    "session has not responded" if english else "负责人会话未响应", timeout=18000)
                capture(p, "#bNeed", "unclaimed" + ("-en" if english else ""))
                p.close()
            notice = s.db.one("SELECT notice_id FROM merge_requests WHERE task_id=?", tid)["notice_id"]
            assert c.post(f"/v1/tasks/{notice}/ack", headers=auth).is_success
        finally:
            browser.close()


def test_dispatch_results_layout(rt):
    """All five labels come from real transitions on isolated orders, including the published receipt."""
    s, c, people = setup(rt)
    web, key = people["boss"]
    ai = assign(c)
    titles = ["修复日期筛选", "调整导出格式", "修复搜索分页", "更新报表样式", "优化空白页"]
    labels = ["已转负责人执行", "负责人处理中", "已合并", "已发布", "已退回：测试未通过"]
    english = ["Forwarded to the project lead", "Project lead is working on it", "Merged", "Published",
               "Returned: 测试未通过"]
    heads = [f"{i + 2:040x}" for i in range(len(titles))]
    tasks = [run(c, key, head=head, title=title) for head, title in zip(heads, titles)]
    for i in reversed(range(len(titles))):
        tid = tasks[i]
        action = "请合并并发布" if i == 3 else "请合并"
        msg = message(c, web, f"{action} {tid}", title=titles[i] + " · " + action)
        if i:
            notice = s.db.one("SELECT notice_id FROM merge_requests WHERE task_id=?", tid)["notice_id"]
            assert c.post(f"/v1/tasks/{notice}/ack", headers=ai).is_success
        if i in (2, 3):
            resolve(c, ai, tid, "merged", expected_commit=heads[i], merged_commit=f"{i + 8:040x}", published=i == 3)
        if i == 4:
            resolve(c, ai, tid, "returned", note="测试未通过")
        assert c.get("/v1/tasks/" + msg["id"], headers=web).json()["status_text"] == labels[i]

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            for width, locale in [(1280, "zh-CN"), (390, "zh-CN"), (390, "en-US")]:
                p = browser.new_page(viewport={"width": width, "height": 1260 if width == 1280 else 900}, locale=locale,
                                     is_mobile=width == 390, has_touch=width == 390, service_workers="block")
                p.route("**/*", route(c, web))
                p.add_init_script(f"localStorage.setItem('ar_project','{PROJECT}')")
                p.goto("http://testserver/admin#workbench")
                p.click("#wbAll")
                for title, text in zip(titles, english if locale == "en-US" else labels):
                    p.locator("#feed .item", has_text=title).first.click()
                    expect(p.locator("#tdView")).to_contain_text(text)
                    p.click("#tdClose")
                capture(p, "#feedCard", "results" + ("-en" if locale == "en-US" else ""))
                p.close()
        finally:
            browser.close()
