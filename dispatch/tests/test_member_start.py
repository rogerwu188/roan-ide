"""Member landing page against the real scheduler with a disposable database."""
import os
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.routing import Route
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from browser_env import needs_chrome, patient  # noqa: F401
from test_case_48_project_display_name import login, runtime  # noqa: F401
from test_workbench_layout import route

pytestmark = needs_chrome


@pytest.mark.parametrize("width", [1440, 400])
def test_first_task(runtime, width):
    s, c = runtime
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    app = FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint)])
    with TestClient(app) as mcp, sync_playwright() as pw:
        member = login(s, c, "member", [])
        assert c.post("/v1/me/profile", headers=member, json={"name": "老吴2"}).is_success
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": width, "height": 960})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", route(c, member))
        page.goto("http://testserver/admin")
        page.set_default_timeout(30_000)
        loc = page.locator

        def shot(name):
            if dest := os.getenv("MEMBER_SHOTS"):
                page.screenshot(path=Path(dest) / f"{name}-{width}.png", full_page=True)

        expect(loc("#startCard")).to_be_visible()
        expect(loc("#wbClientsBtn")).to_be_visible()
        expect(loc("#startCard")).to_have_class("card firstRun")   # open above the box, no tool yet
        expect(loc("#startConnect")).to_be_visible()
        loc("#startTool h2").click()
        expect(loc("#startToggle")).to_have_attribute("aria-expanded", "true")
        expect(loc("#startConnect output")).to_have_text("未生成")
        assert not s.db.one("SELECT COUNT(*) n FROM client_keys")["n"]   # opening the guide makes no key
        expect(loc("#startName")).to_have_value("老吴2的项目")
        expect(loc("#startForm .on")).to_have_text("自动")
        shot("new")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        panel = loc("#startConnect")
        panel.locator(".wbTabs").get_by_role("button", name="Cursor", exact=True).click()
        expect(panel.locator("pre").first).to_contain_text("$ROAN_KEY")
        panel.locator(".wbTabs").get_by_role("button", name="Codex", exact=True).click()
        panel.get_by_text("生成密钥").click()
        expect(panel).to_contain_text("已显示完整密钥")
        token = panel.locator("output").text_content()
        headers = {"Authorization": "Bearer " + token, "Host": "127.0.0.1:8787",
                   "Accept": "application/json, text/event-stream"}

        def rpc(method, **params):
            r = mcp.post("/mcp", headers=headers, json=dict(jsonrpc="2.0", id=1, method=method, params=params))
            assert r.is_success and not r.json()["result"].get("isError")
            if sid := r.headers.get("mcp-session-id"):
                headers["Mcp-Session-Id"] = sid
            return r.json()["result"]

        rpc("initialize", protocolVersion="2025-03-26", capabilities={}, clientInfo=dict(name="Codex", version="1"))
        assert c.get("/v1/projects", headers=member).json()["has_connected_tool"] is False
        assert rpc("tools/list")["tools"]
        expect(loc("#startTool h2")).to_have_text("已连接 Codex")
        # the held full key stays in the owner's guided panel, never in the command/example
        expect(panel.locator(".startKey output")).to_have_text(token)
        assert token not in panel.locator(".startCmd pre").text_content()
        shot("connected")
        page.click("#startForm button[type=submit]")
        expect(loc("#startProject.done")).to_be_visible()
        shot("project")
        page.click("#startCopy")
        rpc("tools/call", name="submit_task", arguments={"project": "老吴2的项目", "prompt": "写一个 Python 函数判断闰年，附上三个测试用例。"})
        expect(loc("#startTask.done")).to_be_visible()
        shot("received")
        page.click("#wbAll")
        expect(loc("#feed")).to_contain_text("判断闰年")
        page.goto("http://testserver/admin#workbench")
        page.reload()
        expect(loc("#bPanel")).to_contain_text("判断闰年")
        expect(loc("#startCard")).to_be_hidden()
        assert token not in page.content()   # plaintext lives only in page memory, never across a reload
        expect(loc("#wbTotals strong")).to_have_count(4)
        shot("returning")
        assert not errors
        browser.close()


def test_admin_without_projects(runtime):
    s, c = runtime
    admin = login(s, c, "admin", [])
    s.db.run("UPDATE projects SET archived_at=?", s.now())
    assert not c.get("/v1/me/workbench", headers=admin).json()["projects"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.route("**/*", route(c, admin))
        page.goto("http://testserver/admin#workbench")
        expect(page.locator("#wbTotals")).to_be_visible()   # the numbers are in the top bar's 概况
        expect(page.locator("#wbTotals strong")).to_have_count(4)
        expect(page.locator("#startCard")).to_be_hidden()
        expect(page.locator("#wbSetup")).to_be_hidden()
        expect(page.locator('[data-v="sessions"] .lbl')).to_have_text("会话与消息")
        if dest := os.getenv("MEMBER_SHOTS"):
            page.screenshot(path=Path(dest) / "admin-no-project.png")
        browser.close()


def test_existing_member_empty_filter(runtime):
    s, c = runtime
    member = login(s, c, "member", ["default"])
    assert c.post("/v1/me/profile", headers=member, json={"name": "林晓"}).is_success
    assert c.post("/v1/tasks", headers=member, json={
        "project": "default", "prompt": "为登录页补充表单校验测试"
    }).is_success
    project = c.post("/v1/projects", headers=member, json={"name": "网站改版"}).json()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.route("**/*", route(c, member))
        page.goto("http://testserver/admin#workbench")
        expect(page.locator("#bPanel")).to_contain_text("表单校验")
        expect(page.locator("#startCard")).to_be_hidden()
        expect(page.locator("#memberName")).to_have_text("林晓")
        expect(page.locator("#wbRecent h2")).to_have_text("任务动态")
        page.click("#wbAll")
        page.select_option("#fProject", project["name"])
        expect(page.locator("#feed")).to_contain_text("暂无任务")
        expect(page.locator("#projSel")).to_have_value(project["name"])
        browser.close()
