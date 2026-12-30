"""「移动端接入」 on the workbench.

The static entry sits beside the 选择工具 heading in the 接入工具 drawer (and in the first-run guide), outside
wbConnect, the tool buttons and every executor/GEM path. On a computer it shows how to open this site's workbench on
a phone and copies exactly `location.origin + '/admin#workbench'` — no query, hash, project, sign-in, credential or
tracking parameter, same-origin on the main site and a mirror. On a phone (390, 320) it gives short steps and
返回工作台: the drawer folds away, nothing reloads, the draft and project choice stay as they were, and the
first-run create/select project flow is unchanged.

Synthetic only: a throwaway scheduler (temp DB) in this process, example.org accounts, every other host aborted.
No real service, account, key or machine is touched."""
import re
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import create, login, runtime  # noqa: F401

DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}
SMALL = {"width": 320, "height": 568}


def route(c, headers, hosts=("testserver",)):
    def respond(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname not in hosts:
            return route.abort()
        response = c.request(req.method, url.path + "?" + url.query, content=req.post_data_buffer,
                             headers={**headers, "Content-Type": "application/json"})
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers.get("content-type", "text/plain"))
    return respond


def open_page(pw, c, auth, viewport, origin="http://testserver", hosts=("testserver",), query="", hash_="workbench"):
    browser = pw.chromium.launch(channel="chrome")
    page = browser.new_page(viewport=viewport)
    page.set_default_navigation_timeout(75_000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    # http://testserver is not a secure context: record exactly what the textarea copy fallback put on the clipboard
    page.add_init_script("""window.__copied = null; document.addEventListener('copy', () => {
        const a = document.activeElement;
        window.__copied = a && 'value' in a ? a.value.slice(a.selectionStart, a.selectionEnd) : String(getSelection());
    }, true);""")
    page.route("**/*", route(c, auth, hosts))
    page.goto(origin + "/admin" + query + ("#" + hash_ if hash_ else ""))
    # The empty board is visible before the account and connection actions have loaded.
    expect(page.locator("#wbTotals strong").first).to_be_visible()
    return browser, page, errors


def open_drawer(page):
    if page.locator("#wbClientsBtn").is_visible():
        page.click("#wbClientsBtn")
    else:
        page.click("#wbMenuBtn")
        page.click("#wbToolsOpen")
    drawer = page.locator("#wbClientsDrawer")
    expect(drawer).to_be_visible()
    return drawer


def open_phone(page):
    page.click("#wbJoinPhone")
    dlg = page.locator("#wbPhoneDlg")
    expect(dlg).to_be_visible()
    return dlg


def check_phone_heading(drawer):
    head = drawer.locator("#wbJoin .wbJoinHead")
    expect(head.locator("h3")).to_have_text("选择工具")
    entry = head.locator("#wbJoinPhone")
    expect(entry).to_be_visible()
    expect(entry).to_have_text("移动端接入")
    # Measure in a single frame, even while the drawer is sliding in.
    assert head.evaluate("""h => {
        const row = h.getBoundingClientRect();
        const title = h.querySelector('h3').getBoundingClientRect();
        const button = h.querySelector('#wbJoinPhone').getBoundingClientRect();
        return Math.abs(title.left - row.left) < 1 && Math.abs(button.right - row.right) < 1
            && title.right < button.left && Math.abs(title.y + title.height / 2 - button.y - button.height / 2) < 1;
    }""")
    return entry


def member_auth(s, c, role="member", projects=("default",)):
    auth = login(s, c, role, list(projects))
    if role == "member":   # past the first-run guide, which holds the panel until then
        t = c.post("/v1/tasks", headers=auth, json={"project": "default", "prompt": "第一张单"})
        assert t.is_success and c.post(f"/v1/tasks/{t.json()['id']}/cancel", headers=auth).is_success
    return auth


def fits(page, box):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    clipped = box.evaluate("""b => [...b.querySelectorAll('span,p,li,output,h3,button')]
        .filter(e => e.offsetParent && e.scrollWidth > e.clientWidth + 1 && getComputedStyle(e).overflow !== 'visible'
                     && e.tagName !== 'OUTPUT' && !e.closest('.wbTabs'))
        .map(e => e.textContent)""")
    assert not clipped, clipped


LEAK = ("utm_source", "utm=1", "secret-proj", "tok-leak", "admin@example.org", "member@example.org",
        "local-std48", "session=", "Authorization")


@pytest.mark.parametrize("role", ["admin", "member"])
@pytest.mark.parametrize("origin,hosts", [("http://testserver", ("testserver",)),
                                          ("http://mirror.testserver", ("mirror.testserver",))],
                         ids=["main", "mirror"])
def test_desktop_shows_clean_link_and_copies_it(runtime, role, origin, hosts):
    s, c = runtime
    auth = member_auth(s, c, role)
    create(c, "secret-proj", auth)
    clean = origin + "/admin#workbench"
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, DESKTOP, origin=origin, hosts=hosts,
                                          query="?utm_source=share&utm=1&project=secret-proj&token=tok-leak")
        try:
            page.evaluate("localStorage.setItem('ar_project', 'secret-proj')")
            drawer = open_drawer(page)
            entry = check_phone_heading(drawer)
            assert entry.evaluate("b => b.getAttribute('aria-haspopup')") == "dialog"
            # static: outside the wbConnect-owned slot, same heading row as the tools title
            expect(drawer.locator("#wbJoinHere #wbJoinPhone")).to_have_count(0)
            assert entry.bounding_box()["y"] < drawer.locator("#wbJoinHere").bounding_box()["y"] + 40

            dlg = open_phone(page)
            desk = dlg.locator("#wbPhoneDesk")
            expect(desk).to_be_visible()
            expect(dlg.locator("#wbPhoneMob")).to_be_hidden()
            url = desk.locator("#wbPhoneUrl")
            expect(url).to_have_text(clean)
            text = dlg.inner_text()
            assert "手机浏览器" in text and "本人账号" in text
            assert "Safari" in text and "Android Chrome" in text and "添加到主屏幕" in text
            assert "移动应用需单独配置" in text and "远程 MCP 和身份验证" in text
            for bad in LEAK:
                assert bad not in url.inner_text() and bad not in text, bad
            # the drawer stays open on a computer: the panel sits over it
            expect(drawer).to_be_visible()
            fits(page, dlg)

            copy = dlg.locator("#wbPhoneCopy")
            expect(copy).to_have_text("复制链接")
            copy.click()
            expect(copy).to_have_text("已复制")
            assert page.evaluate("window.__copied") == clean
            for bad in LEAK:
                assert bad not in page.evaluate("window.__copied"), bad
            # reopen: the button is back to 复制链接 and copies the same clean link
            dlg.locator("#wbPhoneClose").click()
            expect(dlg).to_be_hidden()
            dlg = open_phone(page)
            expect(dlg.locator("#wbPhoneCopy")).to_have_text("复制链接")
            dlg.locator("#wbPhoneCopy").click()
            expect(dlg.locator("#wbPhoneCopy")).to_have_text("已复制")
            assert page.evaluate("window.__copied") == clean
            # switching project and coming back never changes or leaks the link
            dlg.locator("#wbPhoneClose").click()
            expect(dlg).to_be_hidden()
            page.locator("#wbClientsDrawer [data-close]").click()
            expect(page.locator(".wbDrawer.on")).to_have_count(0)
            from test_workbench_layout import pick_project
            pick_project(page, "secret-proj")
            expect(page.locator("#projSel option:checked")).to_have_text("secret-proj")
            open_drawer(page)
            dlg = open_phone(page)
            expect(dlg.locator("#wbPhoneUrl")).to_have_text(clean)
            assert page.evaluate("window.__copied") == clean
            assert not errors, errors
            assert not s.db.one("SELECT COUNT(*) n FROM client_keys")["n"]
        finally:
            browser.close()


@pytest.mark.parametrize("role", ["admin", "member"])
@pytest.mark.parametrize("viewport", [PHONE, SMALL], ids=["390x844", "320x568"])
@pytest.mark.parametrize("origin,hosts", [("http://testserver", ("testserver",)),
                                          ("http://mirror.testserver", ("mirror.testserver",))],
                         ids=["main", "mirror"])
def test_phone_steps_fold_drawer_and_keep_the_draft(runtime, role, viewport, origin, hosts):
    s, c = runtime
    auth = member_auth(s, c, role)
    create(c, "secret-proj", auth)
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, viewport, origin=origin, hosts=hosts,
                                          query="?utm_source=share&utm=1&project=secret-proj&token=tok-leak")
        try:
            page.evaluate("localStorage.setItem('ar_project', 'secret-proj')")
            page.evaluate("window.__stay = 1")
            proj_before = page.locator("#projSel option:checked").inner_text()

            drawer = open_drawer(page)
            check_phone_heading(drawer).click()

            dlg = page.locator("#wbPhoneDlg")
            expect(dlg).to_be_visible()
            mob = dlg.locator("#wbPhoneMob")
            expect(mob).to_be_visible()
            expect(dlg.locator("#wbPhoneDesk")).to_be_hidden()
            # the current drawer folds away; nothing reloads
            expect(page.locator(".wbDrawer.on")).to_have_count(0)
            expect(page.locator("#wbScrim")).to_be_hidden()
            expect(page.locator("#wbTotals strong").first).to_be_visible()
            assert page.evaluate("window.__stay") == 1

            text = dlg.inner_text()
            for phrase in ("使用本人账号登录", "在已接入的工具中提交任务",
                           "查看进度、下载结果和处理待办", "Safari", "添加到主屏幕", "Android Chrome",
                           "移动应用需单独配置", "远程 MCP 和身份验证"):
                assert phrase in text, phrase
            assert "手机浏览器提交任务" not in text
            assert "所有 App 都可以" not in text and "所有 App 都能用" not in text
            for bad in LEAK:
                assert bad not in text, bad
            back = dlg.locator("#wbPhoneBack")
            expect(back).to_be_visible()
            expect(back).to_have_text("返回工作台")
            expect(dlg.locator("#wbPhoneClose")).to_be_hidden()
            fits(page, dlg)

            back.click()
            expect(dlg).to_be_hidden()
            expect(page.locator(".wbDrawer.on")).to_have_count(0)
            expect(page.locator("#wbTotals strong").first).to_be_visible()
            assert page.evaluate("window.__stay") == 1                       # no reload
            assert page.locator("#projSel option:checked").inner_text() == proj_before    # project choice unchanged
            fits(page, page.locator('.page[data-page="workbench"]'))
            assert not errors, errors
            assert not s.db.one("SELECT COUNT(*) n FROM client_keys")["n"]
        finally:
            browser.close()


@pytest.mark.parametrize("role", ["admin", "member"])
def test_desktop_to_phone_switch_never_leaks(runtime, role):
    s, c = runtime
    auth = member_auth(s, c, role)
    clean = "http://testserver/admin#workbench"
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, DESKTOP, query="?token=tok-leak&utm=1&p=secret-proj")
        try:
            open_drawer(page)
            dlg = open_phone(page)
            expect(dlg.locator("#wbPhoneDesk")).to_be_visible()
            dlg.locator("#wbPhoneCopy").click()
            expect(dlg.locator("#wbPhoneCopy")).to_have_text("已复制")
            assert page.evaluate("window.__copied") == clean
            page.set_viewport_size(PHONE)
            expect(dlg.locator("#wbPhoneMob")).to_be_visible()
            expect(dlg.locator("#wbPhoneDesk")).to_be_hidden()
            expect(dlg.locator("#wbPhoneBack")).to_be_visible()
            expect(dlg.locator("#wbPhoneCopy")).to_be_hidden()
            assert page.evaluate("window.__copied") == clean
            page.set_viewport_size(DESKTOP)
            expect(dlg.locator("#wbPhoneDesk")).to_be_visible()
            expect(dlg.locator("#wbPhoneUrl")).to_have_text(clean)
            expect(dlg.locator("#wbPhoneCopy")).to_have_text("复制链接")
            for bad in LEAK:
                assert bad not in dlg.inner_text(), bad
            dlg.locator("#wbPhoneClose").click()
            expect(dlg).to_be_hidden()
            assert not errors, errors
        finally:
            browser.close()


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE, SMALL], ids=["1280x800", "390x844", "320x568"])
def test_first_run_guide_entry_and_create_select_unchanged(runtime, viewport):
    """A new member without projects: the first step’s 移动端接入 opens the
    same panel, and closing it leaves first-run 创建/选择项目 exactly as before."""
    s, c = runtime
    member = login(s, c, "member", [])
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, member, viewport, query="?utm=1&token=tok-leak")
        try:
            expect(page.locator("#startCard")).to_be_visible()
            # no tool yet, the guide opens at the tool step
            expect(page.locator("#startToggle")).to_have_attribute("aria-expanded", "true")
            expect(page.locator("#startPhoneOpen")).to_be_visible()
            expect(page.locator("#wbClientsBtn")).to_be_visible()
            page.evaluate("window.__stay = 1")
            entry = page.locator("#startPhoneOpen")
            expect(entry).to_be_visible()
            expect(entry).to_have_text("移动端接入")
            entry.click()
            dlg = page.locator("#wbPhoneDlg")
            expect(dlg).to_be_visible()
            if viewport is DESKTOP:
                expect(dlg.locator("#wbPhoneDesk")).to_be_visible()
                expect(dlg.locator("#wbPhoneUrl")).to_have_text("http://testserver/admin#workbench")
            else:
                expect(dlg.locator("#wbPhoneMob")).to_be_visible()
                expect(dlg.locator("#wbPhoneBack")).to_be_visible()
                dlg.locator("#wbPhoneBack").click()
                expect(dlg).to_be_hidden()
            assert page.evaluate("window.__stay") == 1
            expect(page.locator("#wbTotals strong").first).to_be_visible()
            if viewport is DESKTOP:
                expect(page.locator("#startCard")).to_be_visible()
                dlg.locator("#wbPhoneClose").click()
                expect(dlg).to_be_hidden()
            page.click("#wbMenuBtn")
            page.click("#bProjNew")
            expect(page.locator("#wbCreateDlg")).to_be_visible()
            page.fill("#wbName", "手机首单")
            page.click("#wbCreate button[type=submit]")
            expect(page.locator("#wbCreateDlg")).to_be_hidden()
            expect(page.locator("#projSel option:checked")).to_have_text("手机首单")
            fits(page, page.locator('.page[data-page="workbench"]'))
            assert not errors, errors
        finally:
            browser.close()
