"""Project access requests through real REST, MCP, lease and inbox paths on a temporary DB."""
import asyncio
import json
import os
from pathlib import Path
import threading
import time

import pytest

from test_proj_trust_default import WORKER, lease, register
from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from test_case_79_personal_key_projects import mcp_call, mcp_runtime, member

APPLY = "/v1/projects/studio/trust-requests"
PENDING = "/v1/project-requests"


def request(c, web):
    return c.post(APPLY, headers=web, json={"reason": "需要读取工位上的测试素材，验证直播回放导出。"})


def decide(c, rid, decision="approve", reason="", headers=ADMIN):
    return c.post(f"{PENDING}/{rid}/decision", headers=headers, json={"decision": decision, "reason": reason})


def setup(s, c):
    web = login(s, c, "member", ["default"])
    resp = c.post("/v1/projects", headers=web, json={"name": "studio", "trusted": True}).json()
    assert resp["access_mode"] == "full" and not resp["can_request_trust"]
    assert request(c, web).json()["trust_request"] is None
    assert c.put("/v1/projects/studio/trusted", headers=ADMIN, json={"trusted": False}).is_success
    assert c.get("/v1/projects/studio/board", headers=web).json()["can_request_trust"]
    return web


def test_request_permissions_duplicate_rejection_inbox_and_switch(runtime):
    s, c = runtime
    web = setup(s, c)
    other = member(c, s, "other@example.org", projects=["studio"])
    assert request(c, other).status_code == 403
    assert c.get(PENDING, headers=web).status_code == 403
    assert c.post(APPLY, headers=web, json={"reason": "  "}).status_code == 400
    s.issue_client_key("my-inbox", "session", None, None, None, project="studio", owner_email="member@example.org")
    s.project_roles.set_lead(s.db, "studio", "other@example.org", None, s.now())
    assert request(c, web).json()["trust_pending"]
    rid = request(c, web).json()["trust_request"]["id"]
    data = c.get(PENDING, headers=ADMIN).json()
    assert data["count"] == 1 and data["requests"][0]["applicant_name"] == "member"
    assert decide(c, rid, headers=other).status_code == 403
    assert decide(c, rid, "reject", "请先缩小文件范围").is_success
    assert decide(c, rid).status_code == 409
    board = c.get("/v1/projects/studio/board", headers=web).json()
    assert board["trust_request"]["decision_reason"] == "请先缩小文件范围" and not board["trusted"]
    assert "decision_reason" not in c.get("/v1/projects/studio/board", headers=other).json()["trust_request"]
    inbox = s.db.all("SELECT prompt FROM tasks WHERE kind='inbox' AND target='my-inbox'")
    assert len(inbox) == 1 and "请先缩小文件范围" in inbox[0]["prompt"]
    assert request(c, other).json()["trust_pending"]
    assert c.put("/v1/projects/studio/trusted", headers=ADMIN, json={"trusted": True}).is_success
    assert not c.get(PENDING, headers=ADMIN).json()["count"]
    assert c.post("/v1/projects", headers=ADMIN, json={"name": "open", "trusted": True}).json()["trusted"]


def test_leased_task_unchanged_and_permission_failure_receipt(runtime, monkeypatch):
    s, c = runtime
    web = setup(s, c)
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", WORKER["Authorization"].split()[1])
    monkeypatch.setenv("AGENT_RUNTIME_TRUST_HOSTS", "*")
    register(c, "one", "internal")
    register(c, "two", "sandbox")
    for _ in range(4):
        assert c.post("/v1/tasks", headers=ADMIN, json={"project": "studio", "prompt": "test"}).is_success

    def fail(tid, wid, expect_hint):
        r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
            worker_id=wid, status="failed", error_code="AGENT_FAILED", error_msg="permission denied", result={}))
        assert r.is_success, r.text
        receipt = json.loads(s.db.one("SELECT payload FROM receipts WHERE type='finished' AND task_id=?", tid)["payload"])
        result = s.op_result(tid)
        for text in (result["error_msg"], result["failure"]["next"], receipt["error_msg"]):
            assert ("申请整机权限" in text and "request_project_trust" in text) is expect_hint

    first = lease(c, "one:w")
    assert not first["trusted"]
    fail(first["id"], "one:w", True)
    tid = lease(c, "one:w")["id"]
    before = s.get_task(tid)
    rid = request(c, web).json()["trust_request"]["id"]
    assert decide(c, rid).json()["status"] == "approved"
    assert s.get_task(tid) == before
    fail(tid, "one:w", False)  # no need to apply again after approval during this lease
    for wid in ("one:w", "two:w"):
        task = lease(c, wid)
        assert task["trusted"]
        fail(task["id"], wid, False)  # even on a machine that requires sandboxing


def test_mcp_trust(runtime):
    s, c = runtime
    web = login(s, c, "member", ["default"])
    token = c.post("/v1/me/key", headers=web, json={"project": "default"}).json()["key"]
    auth = {"Authorization": "Bearer " + token}

    async def check():
        async with mcp_runtime(s) as m:
            made, err = mcp_call(m, auth, "create_project", name="studio", trusted=True)
            assert not err and made["access_mode"] == "full" and not made["trust_pending"]
            assert c.put("/v1/projects/studio/trusted", headers=ADMIN, json={"trusted": False}).is_success
            req, err = mcp_call(m, auth, "request_project_trust", project="studio", reason="运行设备测试")
            assert not err and req["trust_pending"]
            listed, err = mcp_call(m, auth, "list_my_projects")
            assert not err and all("trust_pending" in p and "access_mode" in p for p in listed["projects"])
            assert decide(c, req["trust_request"]["id"]).is_success
            current, err = mcp_call(m, auth, "request_project_trust", project="studio")
            assert not err and current["access_mode"] == "full" and current["trust_request"]["status"] == "approved"
    asyncio.run(check())


def test_browser_approval(runtime):
    playwright = pytest.importorskip("playwright.sync_api")
    import uvicorn
    s, c = runtime
    setup(s, c)
    login(s, c, "admin", [])
    s.db.run("UPDATE members SET name='周宁' WHERE email='member@example.org'")
    s.db.run("UPDATE members SET name='管理员' WHERE email='admin@example.org'")
    c.put("/v1/projects/studio/display-name", headers=ADMIN, json={"display_name": "直播回放测试"})
    server = uvicorn.Server(uvicorn.Config(s.app, host="127.0.0.1", port=0, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started and time.monotonic() < deadline:
            time.sleep(.05)
        base = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"

        def capture(page, name):
            if out := os.environ.get("PROJECT_APPROVAL_SHOTS"):
                page.screenshot(path=Path(out) / (name + ".png"))

        with playwright.sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome")
            def page(role, route):
                ctx = browser.new_context(viewport={"width": 1320, "height": 960}, service_workers="block")
                ctx.add_cookies([{"name": s.SESSION_COOKIE, "value": role, "url": base}])
                tab = ctx.new_page()
                tab.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base) else r.abort())
                tab.goto(base + "/admin#" + route)
                return tab

            user = page("member", "project=studio")
            user.once("dialog", lambda d: d.accept("需要读取工位上的测试素材，验证直播回放导出。"))
            user.locator("#pbAccess button").click(timeout=10000)
            user.locator("#pbAccess").get_by_text("完全访问待审批", exact=False).wait_for(timeout=10000)
            capture(user, "申请人项目页")
            admin = page("admin", "devices")
            admin.locator("#approvalRows button.primary").wait_for(timeout=10000)
            assert admin.inner_text("#approvalCount") == "1"
            sizes = admin.locator("#approvalRows button").evaluate_all(
                "bs => bs.map(b => [b.offsetHeight, getComputedStyle(b).borderRadius])")
            assert len(sizes) == 2 and sizes[0] == sizes[1]
            capture(admin, "待审批列表")
            admin.locator("#approvalRows button.primary").click()
            admin.locator("#approvalCard").wait_for(state="hidden", timeout=10000)
            user.reload()
            user.locator("#pbAccess").get_by_text("执行权限 · 完全访问", exact=True).wait_for(timeout=10000)
            user.evaluate("localStorage.setItem('ar_project', 'studio')")
            user.goto(base + "/admin#workbench")
            user.reload()
            user.click("#wbMenuBtn")
            user.click("#wbProjBtn")
            editor = user.locator("#wbRepos")
            editor.locator("input").fill("acme/player")
            editor.get_by_role("button", name="添加").click()
            editor.get_by_text("仓库关联待管理员确认", exact=False).wait_for(timeout=10000)
            admin.reload()
            admin.locator("#approvalRows").get_by_text("关联仓库 acme/player", exact=False).wait_for(timeout=10000)
            admin.once("dialog", lambda d: d.accept("请补充授权范围"))
            admin.locator("#approvalRows").get_by_role("button", name="拒绝").click()
            admin.locator("#approvalCard").wait_for(state="hidden", timeout=10000)
            user.goto(base + "/admin#project=studio")
            user.locator("#pbAccess").get_by_text("请补充授权范围", exact=False).wait_for(timeout=10000)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(10)
