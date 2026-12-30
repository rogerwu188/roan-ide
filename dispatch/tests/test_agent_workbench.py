"""Browser interactions backed by the same isolated FastAPI app, no external traffic."""
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, expect

from pool_helpers import join_public_worker
from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401


def test_workbench(runtime, monkeypatch):
    s, c = runtime
    monkeypatch.setattr(s.mailer, "configured", lambda: False)
    admin = login(s, c, "admin", [])
    join_public_worker(c, ADMIN)   # inviting needs a machine in the public pool
    errors = []

    def respond(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "testserver":
            return route.abort()
        headers = {k: v for k, v in req.headers.items() if k in ("content-type", "x-ar-session")}
        if admin:
            headers.update(admin)
        response = c.request(req.method, url.path + ("?" + url.query if url.query else ""),
                             content=req.post_data_buffer, headers=headers)
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers.get("content-type", "text/plain"))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("dialog", lambda dialog: dialog.accept())
        page.route("**/*", respond)
        page.goto("http://testserver/admin#settings")
        expect(page.locator("#defaultConcurrency")).to_have_value("5")
        expect(page.locator("#projectLimit")).to_have_value("10")
        page.click("#navMembers")
        submit = page.locator('#mAdd button[type=submit]')
        page.fill("#mEmail", "admin@example.org")
        submit.click()
        expect(page.locator("#mHint")).to_have_text("该邮箱已加入。")
        expect(submit).to_have_text("邀请成员")
        expect(submit).to_be_enabled()

        held = []
        page.route("**/v1/invitations", lambda route: held.append(route))
        page.fill("#mEmail", "desk@example.org")
        with page.expect_request("**/v1/invitations"):
            submit.click()
        expect(submit).to_have_text("邀请中")
        expect(submit).to_be_disabled()
        page.locator("#mAdd").evaluate("form => form.requestSubmit()")
        assert len(held) == 1
        respond(held[0])
        expect(submit).to_have_text("已邀请")
        expect(submit).to_be_disabled()
        expect(page.locator("#mList .mrow").filter(has_text="desk@example.org")).to_contain_text("待接受")
        expect(page.locator("#mShare")).to_be_visible()
        page.fill("#mEmail", "next@example.org")
        expect(submit).to_have_text("邀请成员")
        expect(submit).to_be_enabled()
        invite = page.locator("#mShareText").text_content()
        # MEMBERS-PENDING: after a reload the row comes from GET /v1/members (pending_invites), not page memory
        page.reload()
        page.click("#navMembers")
        pending = page.locator("#mList .mrow.pendingInvite").filter(has_text="desk@example.org")
        expect(pending).to_contain_text("待接受")
        expect(pending.locator("button.invited")).to_have_text("已邀请")
        expect(pending.locator("button.invited")).to_be_disabled()
        expect(submit).to_have_text("邀请成员")
        admin.clear()
        page.goto("about:blank")
        page.goto(invite)
        expect(page.locator("#startCard")).to_be_visible()
        expect(page.locator("#wbTotals")).to_be_visible()
        expect(page.locator("#startCard h1")).to_have_text("开始使用")
        expect(page.locator("#startTool.cur h2")).to_have_text("接入工具")
        assert page.locator("#startCard").bounding_box()["y"] < page.locator("#wbTotals").bounding_box()["y"]
        expect(page.locator("#startConnect")).to_be_visible()
        page.click("#startTool h2")
        page.get_by_role("button", name="生成密钥", exact=True).click()
        panel = page.locator("#startConnect")
        expect(panel).to_contain_text("已显示完整密钥")
        for name, client in [("Claude 桌面", "claude_desktop"), ("Claude Code", "claude_code"), ("Codex", "codex")]:
            panel.get_by_role("button", name=name, exact=True).click()
            expect(panel.locator("pre").filter(has_text="--client ")).to_contain_text("--client " + client)
        key = panel.locator("output").last.text_content()
        assert c.get("/v1/me", headers={"Authorization": "Bearer " + key, "User-Agent": "Codex"}).is_success
        page.reload()
        expect(page.locator("#startTool")).to_contain_text("已连接 Codex")
        expect(page.locator("#wbSetup")).to_be_hidden()
        assert key not in page.content()
        page.click("#startToggle")   # folded again after the reload
        page.fill("#startName", "测试项目")
        page.click("#startForm button[type=submit]")
        expect(page.locator("#startProject.done")).to_be_visible()
        auth = {"Authorization": "Bearer " + key}
        task = c.post("/v1/tasks", headers=auth, json={"project": "测试项目", "prompt": "hello"})
        assert task.is_success
        assert c.post("/v1/tasks/" + task.json()["id"] + "/cancel", headers=auth).is_success
        page.reload()
        expect(page.locator("#wbAllocation")).to_contain_text("并发上限5")
        expect(page.locator("#wbAllocation")).to_contain_text("全局 v1")
        expect(page.locator("#projBox")).to_be_visible()
        page.click("#wbMenuBtn")
        page.click("#wbProjBtn")
        page.click("#wbDelete")
        page.click("#deleteConfirm")
        expect(page.locator("#wbProject")).to_be_hidden()
        expect(page.locator("#projNew")).to_have_count(0)   # the old sidebar ＋ is gone, not merely hidden
        assert not errors
        browser.close()
