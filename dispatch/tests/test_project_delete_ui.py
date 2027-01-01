"""Exercise the real admin page with local, intercepted responses only."""
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
import pytest


def test_delete_controls():
    default = dict(name="default", display_name="Example Project")
    project = dict(name="p-12345678", display_name="测试项目", tasks=12, clients=3, sessions=2)
    deleted = False
    role = "admin"

    def respond(route):
        nonlocal deleted
        url = urlsplit(route.request.url)
        if url.path == "/admin":
            return route.fulfill(path=Path(__file__).parents[1] / "server/static/admin.html")
        if route.request.method == "DELETE":
            assert url.path == "/v1/projects/p-12345678"
            assert parse_qs(url.query)["display_name"] == ["测试项目"]
            deleted = True
        if url.path == "/v1/projects/p-12345678/restore":
            assert route.request.method == "POST"
            deleted = False
        route.fulfill(json={
            "/v1/me": dict(role=role, via="session", projects=["default"]),
            "/v1/projects": dict(projects=[default] if deleted else [default, project]),
            "/v1/projects/archived": dict(projects=[project] if deleted else []),
            "/v1/projects/p-12345678/deletion-info": project,
            "/v1/workers": dict(workers=[]),
            "/v1/tasks": dict(tasks=[]),
        }.get(url.path, {}))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.route("**/*", respond)
        page.goto("http://localhost/admin")
        select = page.locator("#projSel")
        delete = page.locator("#projDelete")
        select.select_option("default")
        expect(delete).to_be_disabled()
        expect(delete).to_have_attribute("title", "默认项目不能删除")
        select.select_option(project["name"])
        assert page.locator("#projNew").count() == 0    # the old standalone ＋ beside 选择项目 is gone
        for width in (1280, 900, 390):
            page.set_viewport_size(dict(width=width, height=800))
            if width <= 768:
                page.click("#mobileMore")
            boxes = [page.locator(sel).bounding_box() for sel in ("#projDelete", "#projBox .q")]
            assert len({(b["width"], b["height"], b["y"]) for b in boxes}) == 1
            sel = select.bounding_box()
            assert sel["y"] == boxes[0]["y"] and sel["height"] == boxes[0]["height"]
            assert sel["width"] >= 90
            assert 0 <= boxes[0]["x"] - (sel["x"] + sel["width"]) <= 8   # the selector takes the freed room; no empty slot
        page.set_viewport_size(dict(width=1280, height=800))
        delete.click()
        expect(page.locator("#deleteSummary")).to_have_text("任务 12 · 接入方（客户端密钥） 3 · 会话 2")
        expect(page.locator("#deleteDlg input")).to_have_count(0)
        expect(page.locator("#deleteConfirm")).to_be_enabled()
        page.click("#deleteConfirm")
        expect(select).to_have_value("default")
        expect(select.locator("option")).to_have_count(2)
        page.click("#navSettings")
        page.locator("#deletedProjects button").click()
        page.click("#askYes")
        expect(select.locator("option")).to_have_count(3)
        role = "member"
        page.reload()
        expect(page.locator("body")).to_have_class("v1 memberSession member signed")
        expect(delete).to_be_hidden()
        expect(page.locator("#deletedCard")).to_be_hidden()
        browser.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_delete_dialog_states(width):
    """One click deletes; a busy project says why it cannot; a request shows 处理中; a failure is told in the window."""
    default = dict(name="default", display_name="Example Project")
    project = dict(name="p-12345678", display_name="测试项目", tasks=12, clients=3, sessions=2, queued=0, running=0)
    held, errors = [], []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == "/admin":
            return route.fulfill(path=Path(__file__).parents[1] / "server/static/admin.html")
        if route.request.method == "DELETE":
            return held.append(route)      # answered below, so the state in between can be seen
        route.fulfill(json={
            "/v1/me": dict(role="admin", via="session", projects=["default"]),
            "/v1/projects": dict(projects=[default, project]),
            "/v1/projects/p-12345678/deletion-info": project,
            "/v1/workers": dict(workers=[]),
            "/v1/tasks": dict(tasks=[]),
        }.get(path, {}))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(viewport=dict(width=width, height=800))
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", respond)
        page.goto("http://localhost/admin")
        if width <= 768:
            page.click("#mobileMore")
        page.locator("#projSel").select_option(project["name"])
        dialog, go, cancel, err = (page.locator(x) for x in ("#deleteDlg", "#deleteConfirm", "#deleteCancel", "#deleteErr"))

        def answer(**reply):
            page.wait_for_timeout(50)
            assert len(held) == 1
            route = held.pop()
            route.fulfill(**reply) if reply else route.abort()

        def reopen():
            cancel.click()
            expect(dialog).to_be_hidden()
            page.locator("#projDelete").evaluate("b => b.click()")
            expect(dialog).to_be_visible()

        for state in (dict(queued=1), dict(running=1)):
            project.update(dict(queued=0, running=0) | state)
            page.locator("#projDelete").evaluate("b => b.click()")
            expect(dialog).to_be_visible()
            expect(go).to_be_disabled()
            expect(err).to_have_text("仍有任务排队中或运行中，请等待完成或取消任务。")
            cancel.click()
            expect(dialog).to_be_hidden()
        project.update(queued=0, running=0)
        page.locator("#projDelete").evaluate("b => b.click()")
        expect(page.locator("#deleteTitle")).to_have_text("删除项目「测试项目」？")
        expect(page.locator("#deleteBody")).to_contain_text("删除后密钥立即失效，历史记录和文件保留。")
        expect(page.locator("#deleteBody")).to_contain_text("管理员可在「设置 → 已删除项目」恢复。")
        expect(err).to_be_hidden()
        expect(cancel).to_have_text("取消")
        expect(go).to_have_text("确定")
        go.click()
        expect(go).to_have_text("处理中")
        expect(go).to_be_disabled()
        page.keyboard.press("Escape")
        expect(dialog).to_be_visible()          # the outcome is still to come
        answer()                                # the network is gone
        expect(err).to_have_text("删除失败，请重试")
        expect(go).to_have_text("确定")
        go.click()
        expect(err).to_be_hidden()
        answer(status=500, body="oops")
        expect(err).to_have_text("删除失败，请重试")
        go.click()
        answer(status=403, json=dict(error_code="ADMIN_ONLY"))
        expect(err).to_have_text("没有权限，请联系管理员")
        go.click()
        answer(status=409, json=dict(error_code="PROJECT_NAME_CHANGED", error_msg="项目名已变更，请重新确认"))
        expect(err).to_have_text("项目名已变更，请重新确认")
        expect(go).to_be_disabled()
        reopen()
        expect(err).to_be_hidden()
        box = dialog.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width
        assert dialog.evaluate("d => d.scrollWidth <= d.clientWidth")
        go.click()
        answer(json=project)
        expect(dialog).to_be_hidden()
        expect(page.locator("#projSel")).to_have_value("default")
        assert not errors, errors
        browser.close()
