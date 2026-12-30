"""Project selection and the settings drawer share the sidebar's state."""
import pytest
from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import create, login, runtime  # noqa: F401
from test_workbench_layout import route

LAPTOP, PHONE = {"width": 1280, "height": 590}, {"width": 390, "height": 844}
VIEWPORTS = pytest.mark.parametrize("viewport", [LAPTOP, PHONE], ids=["1280x590", "390x844"])


def open_page(pw, c, auth, viewport, project=None, ui=None, hash="workbench"):
    browser = pw.chromium.launch(channel="chrome")
    page = browser.new_page(viewport=viewport)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", route(c, auth))
    if project:
        page.add_init_script(f"localStorage.setItem('ar_project', {project!r})")
    if ui:
        page.add_init_script(f"localStorage.setItem('ar_ui', {ui!r})")
    page.goto("http://testserver/admin#" + hash)
    return browser, page, errors


def open_settings(page):
    page.click("#wbMenuBtn")
    page.click("#wbProjBtn")
    expect(page.locator("#wbProjDrawer")).to_be_visible()
    return page.locator("#wbProjDrawer")


def close_settings(page):
    page.locator("#wbProjDrawer [data-close]").click()
    expect(page.locator(".wbDrawer.on")).to_have_count(0)


def pick(page, label):
    from test_workbench_layout import pick_project
    pick_project(page, label)


def live(c, name):
    return any(p["name"] == name for p in c.get("/v1/projects", headers={"Authorization": "Bearer local-std48"}).json()["projects"])


@VIEWPORTS
def test_admin_selects_from_settings(runtime, viewport):
    s, c = runtime
    admin = login(s, c, "admin", [])
    create(c, "studio")
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, admin, viewport, project="")
        try:
            drawer = open_settings(page)
            drawer.locator("#wbSettingsProject").select_option("studio")
            expect(page.locator("#projSel")).to_have_value("studio")
            expect(page.locator("#wbProjectTitle")).to_contain_text("studio")
            close_settings(page)
            page.reload()
            expect(page.locator("#projSel")).to_have_value("studio")
            assert not errors
        finally:
            browser.close()


@VIEWPORTS
def test_settings_tip_and_delete_rules(runtime, viewport):
    """? in 项目设置 says what a project is. 删除项目: default → there but disabled; 全部项目 → not there; another
    member's board → not there; the admin's own studio → the same dialog; 取消 deletes nothing; 确定 does."""
    s, c = runtime
    admin = login(s, c, "admin", [])
    login(s, c, "member", ["default"])
    create(c, "studio")
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, admin, viewport, project="default")
        try:
            expect(page.locator("#wbTotals")).to_be_visible()
            drawer = open_settings(page)
            drawer.locator(".q[data-tip=project]").click()
            expect(page.locator("#tip")).to_contain_text("项目独立管理任务和会话，共享终端。")
            drawer.locator(".dhead h3").click()                                # (Esc would close the drawer too)
            expect(page.locator("#tip")).to_be_hidden()
            expect(page.locator("#wbDelete")).to_be_visible()
            expect(page.locator("#wbDelete")).to_be_disabled()
            expect(page.locator("#wbDelete")).to_have_attribute("title", "默认项目不能删除")
            close_settings(page)
            pick(page, "全部项目")
            open_settings(page)
            expect(page.locator("#wbDeleteRow")).to_be_hidden()
            close_settings(page)
            # someone else's board: never
            pick(page, "studio")
            if page.locator("#wbMember").is_visible():
                page.locator("#wbMember").select_option("member@example.org")
            else:
                page.locator("#wbMember").evaluate("(s, v) => { s.value = v; s.dispatchEvent(new Event('change')); }", "member@example.org")
            expect(page.locator("#wbTotals")).to_be_visible()
            open_settings(page)
            expect(page.locator("#wbDeleteRow")).to_be_hidden()
            close_settings(page)
            page.locator("#wbMember").evaluate("(s, v) => { s.value = v; s.dispatchEvent(new Event('change')); }", "admin@example.org")
            expect(page.locator("#projSel")).to_have_value("studio")
            # own board, studio: the sidebar's dialog, one click on 确定 deletes; 取消 changes nothing
            drawer = open_settings(page)
            expect(drawer.locator("#wbProjectTitle")).to_contain_text("studio")
            delete = page.locator("#wbDelete")
            expect(delete).to_be_enabled()
            delete.click()
            expect(page.locator("#deleteDlg")).to_be_visible()
            expect(page.locator("#deleteTitle")).to_have_text("删除项目「studio」？")
            expect(page.locator("#deleteDlg input")).to_have_count(0)
            expect(page.locator("#deleteConfirm")).to_be_enabled()
            page.click("#deleteCancel")
            expect(page.locator("#deleteDlg")).to_be_hidden()
            assert live(c, "studio")
            delete.click()
            page.click("#deleteConfirm")
            expect(page.locator("#deleteDlg")).to_be_hidden()
            assert not live(c, "studio") and live(c, "default")
            expect(page.locator("#projSel")).not_to_have_value("studio")
            assert not errors, errors
        finally:
            browser.close()


def test_member_may_delete_only_what_they_created(runtime):
    s, c = runtime
    member = login(s, c, "member", ["default"])
    mine = c.post("/v1/projects", headers=member, json={"name": "我的项目"}).json()["name"]
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, member, PHONE, project="default")
        try:
            expect(page.locator("#wbTotals")).to_be_visible()
            open_settings(page)
            expect(page.locator("#wbDeleteRow")).to_be_hidden()          # default, not theirs
            close_settings(page)
            pick(page, "我的项目")
            open_settings(page)
            expect(page.locator("#wbDelete")).to_be_enabled()
            page.click("#wbDelete")
            page.click("#deleteCancel")
            assert live(c, mine)
            assert not errors, errors
        finally:
            browser.close()


def test_other_admin_pages_keep_the_row(runtime):
    """终端池 (an admin page) keeps the row without the old ＋: 项目下拉 · − · ?, and the − rules."""
    s, c = runtime
    admin = login(s, c, "admin", [])
    create(c, "studio")
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, admin, LAPTOP, project="default", hash="devices")
        try:
            expect(page.locator('.page[data-page="devices"]')).to_be_visible()
            for sel in ("#projBox", "#projSel", "#projDelete", "#projBox .q"):
                expect(page.locator(sel)).to_be_visible()
            expect(page.locator("#projNew")).to_have_count(0)
            assert page.locator("#projBox > button:visible").evaluate_all("bs => bs.map(b => b.id || b.className)") == ["projDelete", "q"]
            expect(page.locator("#projDelete")).to_be_disabled()           # default
            page.select_option("#projSel", "studio")
            expect(page.locator("#projDelete")).to_be_enabled()
            page.click("#menu button[data-v=workbench]")
            expect(page.locator("#wbTotals")).to_be_visible()
            expect(page.locator("#projSel")).to_have_value("studio")
            page.click("#menu button[data-v=devices]")
            expect(page.locator("#projBox")).to_be_visible()
            assert live(c, "studio")
            assert not errors, errors
        finally:
            browser.close()
