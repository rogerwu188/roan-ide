"""an earlier change 一期: the board, task view, overview and menu (front end only, existing endpoints only).

STD70_SHOTS=<dir> also writes the screenshots kept in docs/design/roan-os-v1/impl/."""
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from test_workbench_layout import launch_chrome
from test_case_48_project_display_name import create, login, runtime  # noqa: F401
from page_source import chinese

HTML = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))


def test_page_static():
    board = HTML[HTML.index('<div id="wbBoard"'):HTML.index('<div id="startCard"')]
    for word in ("待处理", "任务动态", "全部任务", "全部标为已看", "接入工具", "项目设置", "个人密钥", "新建项目"):
        assert word in board, word
    assert "<form" not in board and 'id="uiToggle"' not in HTML
    for path in ('"/messages"', '"/v1/tasks"', "/events/recent?limit=", "/v1/stats/usage?days=1", '"/cancel"'):
        assert path in HTML, path
    assert 'id="uiToggle"' not in HTML   # 「切回旧版」 removed: everyone is on the new pages
    assert "body:not(.v1) .v1only { display: none !important; }" in HTML
    for group in ("工作区", "算力池", "团队", "客户", "管理"):
        assert f'<div class="mgrp v1only">{group}</div>' in HTML
    # the old entries are all still there
    for v in ("overview", "workbench", "feed", "devices", "storage", "sessions", "members", "settings"):
        assert f'data-v="{v}"' in HTML
    for old in ('id="detail"', 'id="guide"', 'id="dReceipts"', 'id="dEvents"', 'id="wbMember"'):
        assert old in HTML, old
    # no new endpoint: every path the page calls was there before (the server is unchanged)
    assert not re.search(r'api\("/v1/(board|overview|ui)', HTML)


def route(c, headers):
    def respond(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "testserver":
            return route.abort()
        if url.path.endswith("/events"):        # a stream without an end (see test_workbench_layout)
            return route.fulfill(status=200, body="", content_type="text/event-stream")
        response = c.request(req.method, url.path + "?" + url.query, content=req.post_data_buffer,
                             headers={**headers, "Content-Type": "application/json"})
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers.get("content-type", "text/plain"))
    return respond


def test_board_detail_overview_and_switch(runtime, monkeypatch):
    s, c = runtime
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "test-worker")
    monkeypatch.setattr(s, "worker_requests", {})
    shots = os.environ.get("STD70_SHOTS")
    admin = login(s, c, "admin", [])
    member = login(s, c, "member", ["default"])
    s.db.run("UPDATE projects SET reserved_slots=4 WHERE name='default'")
    assert c.post("/w/register", headers={"Authorization": "Bearer test-worker"},
                  json=dict(host="desk.local", name="w", adapters=["claude_code", "codex"])).is_success
    s.db.run("INSERT OR REPLACE INTO machines(host,num) VALUES('desk.local',2)")

    def order(prompt, **fields):
        r = c.post("/v1/tasks", headers=member, json=dict(project="default", prompt=prompt))
        assert r.is_success, r.text
        tid = r.json()["id"]
        if fields:
            sets = ",".join(k + "=?" for k in fields)
            s.db.run(f"UPDATE tasks SET {sets} WHERE id=?", *fields.values(), tid)
        return tid

    now = s.now()
    failed = order("战斗结算接口改成批量提交\n把 /v1/battle/settle 改成批量提交，补并发测试。", status="failed", error_code="RUN_TIMEOUT",
                   error_msg="运行 30 分钟未完成", finished_at=now, started_at=now, session_key="sk-std70",
                   adapter="claude_code", worker_id="desk.local:w")
    order("迁移 users 表：手机号字段加密", status="failed", error_code="NEEDS_CONFIRM", finished_at=now, adapter="codex")
    running = order("地图编辑器：撤销/重做栈", status="running", started_at=now, adapter="claude_code", worker_id="desk.local:w")
    s.db.run("INSERT INTO events(task_id,ts,kind,payload) VALUES(?,?,?,?)", running, now, "stdout",
             json.dumps({"type": "text", "text": "npm test -- editor/history"}))
    order("补全 replay 模块的类型标注")
    done = order("登录页加入 OAuth", status="succeeded", finished_at=now, started_at=now, adapter="codex",
                 result=json.dumps({"final_text": "已加入 Google / GitHub 登录，测试全部通过。", "branch": "ar/t_51a2",
                                    "commit_sha": "51a2c0ffee1234567", "exit_code": 0}))

    expect.set_options(timeout=30_000)   # a busy CI machine: the page polls every 4 s through the test client
    try:
        run_browser(s, c, admin, member, failed, done, shots)
    finally:
        expect.set_options(timeout=5_000)


def run_browser(s, c, admin, member, failed, done, shots):
    with sync_playwright() as pw:
        browser = launch_chrome(pw)
        errors = []

        def open_page(auth, hash_):
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", route(c, auth))
            page.add_init_script("localStorage.setItem('ar_project','default')")
            page.goto("http://testserver/admin#" + hash_)
            return page

        # ---- 成员工作台: the board on top, the old panels under it
        page = open_page(member, "workbench")
        expect(page.locator("#wbTotals")).to_be_visible()
        expect(page.locator("#bNeed")).to_contain_text("战斗结算接口改成批量提交")
        expect(page.locator("#bNeed")).to_contain_text("运行超时")
        expect(page.locator("#bNeed")).to_contain_text("待确认")
        expect(page.locator("#bPanel")).to_contain_text("地图编辑器")
        expect(page.locator("#bPanel")).to_contain_text("补全 replay")
        expect(page.locator("#bPanel")).to_contain_text("登录页加入 OAuth")
        expect(page.locator("#bSeenAll")).to_be_visible()
        expect(page.locator("#mnWb")).to_have_text("2")
        if shots:
            page.wait_for_timeout(600)
            page.screenshot(path=f"{shots}/board.png")

        # ---- 任务详情
        page.locator("#bNeed .todoRow", has_text="战斗结算").get_by_text("查看").click()
        view = page.locator("#tdView")
        expect(view).to_be_visible()
        expect(page.locator("#tdPrompt")).to_contain_text("/v1/battle/settle")
        expect(page.locator("#tdStatus")).to_contain_text("运行超时")
        expect(page.locator("#tdSend")).to_be_visible()                  # it has a session: 接着修 is possible
        expect(page.locator("#tdGroups")).to_contain_text("待处理 2")
        if shots:
            page.wait_for_timeout(400)
            page.screenshot(path=f"{shots}/detail.png")
        page.locator("#tdGroups .tdLi", has_text="登录页加入 OAuth").click()
        expect(page.locator("#tdFacts")).to_contain_text("ar/t_51a2")
        expect(page.locator("#tdSend")).to_be_visible()
        page.click("#tdRaw")
        expect(page.locator("#detail")).to_have_attribute("aria-hidden", "false")   # the old drawer is still reachable
        page.click("#dClose")
        page.click("#tdBack")
        expect(view).to_be_hidden()
        page.reload()
        expect(page.locator("#bSeenAll")).to_be_hidden()                 # 已看, from localStorage
        assert page.evaluate("JSON.parse(localStorage.getItem('ar_v1_seen'))").count(done) == 1

        # ---- 「切回旧版」 is gone, and an old saved choice no longer brings the old page back
        expect(page.locator("#uiToggle")).to_have_count(0)
        page.evaluate("localStorage.setItem('ar_ui', 'old')")
        page.reload()
        expect(page.locator("#wbTotals")).to_be_visible()
        page.close()

        # ---- 管理员总览
        page = open_page(admin, "overview")
        expect(page.locator("#ovBoard")).to_be_visible()
        expect(page.locator("#ovKpis > div")).to_have_count(3)
        expect(page.locator("#ovBoard h1")).to_contain_text("概览")
        expect(page.locator("#ovKpis .ovLabel")).to_have_text(["设备状态", "今日任务", "今日用量"])
        page.click('#ovFilter button[value="failed"]')
        expect(page.locator("#ovFails")).to_contain_text("战斗结算接口改成批量提交")
        expect(page.locator("#ovMachines")).to_contain_text(f"{2:d}#")
        run = page.locator('#ovProjects [data-project="default"] .run')
        expect(run).to_have_text("1 / 4")
        expect(run).to_have_attribute("title", "在用 1 · 预留工位 4")
        expect(page.locator("#guide")).to_have_count(1)
        groups = page.locator("#menu .mgrp")
        expect(groups).to_have_text(["工作区", "算力池", "团队", "客户", "管理"])
        s.db.run("UPDATE workers SET last_heartbeat_at='2020-01-01T00:00:00.000000Z' WHERE host='desk.local'")
        # A recent authenticated request without heartbeats means lost contact. Only complete silence is offline.
        need = page.locator("#ovNeed")
        lost = need.locator(".ovNeedItem", has_text="desk.local")
        expect(lost).to_contain_text("工位程序失联", timeout=45_000)
        expect(lost.get_by_role("button", name="查看终端", exact=True)).to_be_visible()
        s.worker_requests.pop("desk.local:w")
        offline = need.locator(".ovNeedItem", has_text="终端全部离线")
        expect(offline).to_contain_text("算力终端 0/1 在线", timeout=45_000)
        expect(offline.get_by_role("button", name="查看终端", exact=True)).to_be_visible()
        expect(lost).to_have_count(0)
        if shots:
            page.wait_for_timeout(600)
            page.screenshot(path=f"{shots}/overview.png")
        page.close()
        assert not errors, errors
        browser.close()
