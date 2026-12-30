"""Work through the real page, forwarding the browser's explicit action to isolated ASGI."""
from playwright.sync_api import expect, sync_playwright

from test_send_run1 import open_bench
from test_case_48_project_display_name import login, runtime
from test_workbench_layout import route


def test_explicit_next_step_after_reload(runtime):
    s, c = runtime
    auth = login(s, c, "member", ["default"])
    first = c.post("/v1/tasks", headers=auth, json=dict(project="default", prompt="build")).json()
    s.db.run("UPDATE tasks SET status='succeeded',finished_at=? WHERE id=?", s.now(), first["id"])
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, auth, {"width": 1280, "height": 590})
        try:
            page.reload()
            page.click("#bPanel .activityRow")
            page.fill("#tdMsg", "address?")
            page.click("#tdSend button")
            expect(page.locator("#tdTitle")).to_have_text("address?")
            tasks = s.db.all("SELECT continued_from FROM tasks ORDER BY rowid")
            assert len(tasks) == 2 and tasks[1]["continued_from"] == first["id"]
            assert not errors
        finally:
            browser.close()


def test_admin_view_sends_no_workbench_action(runtime):
    s, c = runtime
    admin = login(s, c, "admin", ["default"])
    login(s, c, "member", ["default"])
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, admin, {"width": 390, "height": 844})
        try:
            page.locator("#wbMember").select_option("member@example.org")
            expect(page.locator("#wbTotals strong")).to_have_count(4)
            page.click("#wbMenuBtn")
            expect(page.locator("#bProjNew")).to_be_hidden()
            expect(page.locator("#wbEditName")).to_be_hidden()
            assert s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == 0
            assert not errors
        finally:
            browser.close()


def test_same_page_account_change_during_upload(runtime):
    s, c = runtime
    auth = login(s, c, "admin", ["default"])
    other = login(s, c, "member", ["default"])
    import time
    uploads, held = [], []

    def upload(req):
        uploads.append(req.request.post_data_json)
        if len(uploads) == 2:
            held.append(req)
        else:
            req.fulfill(json={"task_id": "draft-a", "id": "file-a", "upload": {"url": "/mock-put"}})

    hooks = [("**/v1/attachments", upload), ("**/mock-put", lambda r: r.fulfill(body="")),
             ("**/v1/attachments/file-a/complete", lambda r: r.fulfill(json={})),
             ("**/v1/auth/code", lambda r: r.fulfill(json={})),
             ("**/v1/auth/verify", lambda r: r.fulfill(json={}))]
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, auth, {"width": 1280, "height": 590}, hooks)
        try:
            page.goto("http://testserver/admin#sessions")
            page.click("#writeMessage")
            page.fill("#msgText", "only A")
            def file(name):
                return {"name": name, "mimeType": "text/plain", "buffer": b"test"}
            page.set_default_timeout(15000)
            page.set_input_files("#msgFile", [file("a.txt"), file("pending.txt")])
            deadline = time.monotonic() + 10
            while not held and time.monotonic() < deadline:
                page.evaluate("0")
            assert held
            assert uploads[1]["draft_id"] == "draft-a"
            page.click("#msgCancel")
            page.click("#logout")
            expect(page.locator("#login")).to_be_visible()
            auth.clear()
            auth.update(other)
            page.fill("#emailInput", "member@example.org")
            page.click("#emailGo")
            page.fill("#codeInput", "123456")
            expect(page.locator("#msgText")).to_have_value("")
            expect(page.locator("#msgRecipient")).to_have_value("")
            held.pop().fulfill(json={"task_id": "late-a", "id": "file-a", "upload": {"url": "/mock-put"}})
            expect(page.locator("#msgFiles")).to_be_hidden()
            expect(page.locator("#msgText")).to_have_value("")
            assert len(uploads) == 2 and not errors
        finally:
            browser.close()
