"""an empty or offline pool is not 「保底超过在线工位」 (display only; reserves, config, API, dispatch unchanged).

A mirror with no terminal and a reserve of 7 used to say 「保底超过在线工位：所有项目保底合计 7，在线工位只有 0」 on
终端池 → 工位图 and 概览, as if 7 slots existed or the new site were broken. Now the 工位图, 概览 and the workbench
share an earlier change's line (GET /v1/pool/summary, the public pool by machine):
- 0/0: 「算力终端 0/0 在线 · 没有算力终端，任务无法执行」, 添加终端 for an admin (the old dialog), 请联系管理员 otherwise;
- 0/N: 终端全部离线 (查看终端), said once on 概览 instead of once per public machine; online with no usable executor:
  said apart; busy / queued is fine; a failed summary is 算力状态暂不可用;
- the overage notice only while there are online slots to exceed (s.total > 0), and then still shown;
- each project's reserve where it is configured: 「已配置 7，当前可用 0」 while it is more than the online slots
  (the 改 entry stays; a reserve is a priority when a slot is free, never a promise of one);
- other anomalies (a private machine offline, a long queue) stay.

Against a throwaway scheduler (temp DB, made-up hosts, example.org accounts; nothing real is read)."""
import json

import pytest
import re

from playwright.sync_api import expect, sync_playwright

from test_proj_label_create import MIRROR, site
from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401
from test_workbench_layout import route

DESKTOP, PHONE = {"width": 1280, "height": 800}, {"width": 390, "height": 844}


def worker(s, wid, host, adapters=("codex",), online=True):
    s.db.run("INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at) VALUES(?,?,?,?,?,?,?)",
             wid, wid, host, json.dumps(list(adapters)), 2, "online", s.now() if online else s.now(-3600))


def reserve(s, n, project="default"):
    s.db.run("UPDATE projects SET reserved_slots=? WHERE name=?", n, project)   # a reserve set before (stored config)


def reserved(s, project="default"):
    return s.db.one("SELECT reserved_slots FROM projects WHERE name=?", project)["reserved_slots"]


def open_page(pw, c, auth, viewport, view, fail=None, *, locale=None):
    browser = pw.chromium.launch(channel="chrome")
    page = browser.new_page(viewport=viewport, locale=locale)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", route(c, auth))
    if fail is not None:
        page.route("**/v1/pool/summary", lambda r: r.abort() if fail["on"] else route(c, auth)(r))
    page.goto("http://testserver/admin#" + view)
    return browser, page, errors


def fits(page):
    assert page.evaluate("document.documentElement.scrollWidth") <= page.viewport_size["width"]


def need_titles(page):
    return page.locator("#ovNeed .ovNeedItem b").all_text_contents()


def test_server_answers_unchanged(runtime, monkeypatch):
    """The API still says what it said: reserved_over is the server's arithmetic; only the page reads it in context."""
    s, c = runtime
    site(monkeypatch, MIRROR)
    reserve(s, 7)
    sl = c.get("/v1/slots", headers=ADMIN).json()
    assert (sl["total"], sl["reserved_sum"], sl["reserved_over"]) == (0, 7, True)
    assert c.put("/v1/projects/default/reserved", headers=ADMIN, json={"reserved_slots": 8}).status_code == 409   # as before
    assert reserved(s) == 7


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["1280x800", "390x844"])
def test_empty_mirror(runtime, monkeypatch, viewport):
    s, c = runtime
    site(monkeypatch, MIRROR)
    reserve(s, 7)
    auth = login(s, c, "admin", [])
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, viewport, "devices")
        try:
            line = "算力终端 0/0 在线 · 没有算力终端，任务无法执行 添加终端"
            # 终端池 → 工位图 → 项目分配
            page.locator('#poolMode [data-view="map"]').click()
            page.locator("#poolProjects > summary").click()
            expect(page.locator("#slotTerm")).to_have_text("算力终端 0/0 在线 · 暂无可用终端 添加终端")
            expect(page.locator("#slotCard")).not_to_contain_text("在线工位仅")
            expect(page.locator("#slotWarn")).to_be_hidden()
            row = page.locator('#slotProjects .sproj[data-project="default"]')
            expect(row).to_contain_text("已配置 7，当前可用 0")
            expect(page.locator("#slotLegend")).to_contain_text("预留工位 已配置 7，当前可用 0")
            row.get_by_role("button", name="编辑").click()             # the entry stays; it does not push a change
            dlg = page.locator("dialog[open]")
            expect(dlg).to_contain_text("暂无在线工位")
            expect(dlg).to_contain_text("已预留的 7 个工位将在终端上线后生效")
            expect(dlg).not_to_contain_text("最多预留")
            page.keyboard.press("Escape")
            page.locator("#slotTerm").get_by_role("button", name="添加终端").click()
            expect(page.locator("#enroll")).to_be_visible()
            page.keyboard.press("Escape")
            fits(page)
            # 概览: one item, no overage, the badge and count follow
            page.goto("http://testserver/admin#overview")
            expect(page.locator("#ovAlertN")).to_have_text("系统提醒 1")
            expect(page.locator("#ovTerm")).to_have_text("0 / 0在线")
            expect(page.locator("#ovNeed .ovNeedItem").first.get_by_role("button", name="添加终端")).to_be_visible()
            expect(page.locator("#mnOv")).to_have_text("")       # the badge counts personal to-dos
            assert need_titles(page) == ["未接入终端，无法运行任务。"]
            expect(page.locator("#ovBoard")).not_to_contain_text("预留工位超过")
            expect(page.locator("#ovNeed")).to_contain_text("算力终端 0/0 在线")
            fits(page)
            # the workbench says the same
            page.goto("http://testserver/admin#workbench")
            expect(page.locator("#wbTotals strong")).to_have_count(4)
            fits(page)
            assert not errors, errors
        finally:
            browser.close()
    assert reserved(s) == 7


def test_member_on_empty_site(runtime, monkeypatch):
    s, c = runtime
    site(monkeypatch, MIRROR)
    reserve(s, 7)
    member = login(s, c, "member", ["default"])
    t = c.post("/v1/tasks", headers=member, json={"project": "default", "prompt": "第一张单"})
    assert t.is_success and c.post(f"/v1/tasks/{t.json()['id']}/cancel", headers=member).is_success
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, member, PHONE, "workbench")
        try:
            expect(page.locator("#wbTotals strong")).to_have_count(4)
            expect(page.locator("#wbPending")).to_be_hidden()
            expect(page.locator("body")).not_to_contain_text("保底超过")
            fits(page)
            assert not errors, errors
        finally:
            browser.close()


def test_offline_unusable_overage_and_queue(runtime, monkeypatch):
    s, c = runtime
    site(monkeypatch, MIRROR)
    reserve(s, 7)
    worker(s, "w1", "studio-1", online=False)
    worker(s, "w2", "studio-2", online=False)
    worker(s, "w9", "private-9", online=False)                      # a private machine, offline: still its own item
    auth = login(s, c, "admin", [])
    assert c.put("/v1/machines/private-9/pool", headers=ADMIN, json={"state": "private", "members": ["admin@example.org"]}).is_success
    t = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "等很久的单"})   # a long queue: never hidden
    s.db.run("UPDATE tasks SET created_at=? WHERE id=?", s.now(-3600), t.json()["id"])
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, DESKTOP, "overview", locale="zh-CN")
        try:
            expect(page.locator("#ovAlertN")).to_have_text("系统提醒 3")
            expect(page.locator("#ovNeed .ovNeedItem").first).to_contain_text("算力终端 0/2 在线")
            expect(page.locator("#ovTerm")).to_contain_text("0 / 2在线")
            titles = need_titles(page)
            assert titles[0] == "终端全部离线，无法运行任务。", titles
            assert any(x.endswith(" 离线") for x in titles[1:]) and any(x.startswith("任务排队超过") for x in titles), titles
            assert not any("预留工位" in x for x in titles), titles
            page.locator("#ovNeed .ovNeedItem").first.get_by_role("button", name="查看终端").click()
            expect(page).to_have_url("http://testserver/admin#devices")
            expect(page.locator("#slotCard")).not_to_contain_text("在线工位仅")
            expect(page.locator("#slotCard")).to_contain_text("任务排队超过")    # the queue reminder stays on the 工位图
            # online, but no executor that can take an order: said apart, still no overage (0 slots online)
            s.db.run("UPDATE workers SET last_heartbeat_at=?, adapters='[]' WHERE id='w1'", s.now())
            expect(page.locator("#slotTerm")).to_have_text(
                "算力终端 1/2 在线 · 终端在线，暂无可用执行器 查看终端", timeout=10000)
            expect(page.locator("#slotCard")).not_to_contain_text("在线工位仅")
            # a usable machine with 5 codex slots: 7 > 5 is a real overage, and it is said
            s.db.run("UPDATE workers SET adapters='[\"codex\"]' WHERE id='w1'")
            expect(page.locator("#slotTerm")).to_have_text("算力终端 1/2 在线", timeout=10000)
            expect(page.locator("#slotWarn")).to_contain_text("已预留 7 个工位，在线工位仅 5 个。")
            expect(page.locator('#slotProjects .sproj[data-project="default"]')).to_contain_text("已配置 7，当前可用 5")
            page.goto("http://testserver/admin#overview")
            expect(page.locator("#ovNeedAll")).to_have_text("全部 4 项")
            page.locator("#ovNeedAll").click()
            warning = page.locator("#ovNeed .ovNeedItem").filter(has_text="预留工位超过在线工位")
            expect(warning.locator("b")).to_have_text("预留工位超过在线工位")
            expect(warning.locator("small")).to_have_text("预留 7 个 · 在线 5 个")
            assert "终端全部离线，无法运行任务。" not in need_titles(page)
            # within the online slots: just the number, nothing else
            reserve(s, 2)
            page.goto("http://testserver/admin#devices")
            expect(page.locator('#slotProjects .sproj[data-project="default"] .tn').first).to_have_text("2编辑")
            expect(page.locator("#slotCard")).not_to_contain_text("在线工位仅")
            expect(page.locator("#slotCard")).not_to_contain_text("当前可用")
            assert not errors, errors
        finally:
            browser.close()


def test_recovery_and_failure(runtime, monkeypatch):
    s, c = runtime
    site(monkeypatch, MIRROR)
    reserve(s, 7)
    auth = login(s, c, "admin", [])
    fail = {"on": True}
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, PHONE, "overview", fail)
        try:
            expect(page.locator("#ovTerm")).to_have_text("终端状态加载失败")      # never 0 on a failure
            expect(page.locator("#ovOk")).to_be_hidden()
            assert "未接入终端，无法运行任务。" not in need_titles(page)
            expect(page.locator("#ovBoard")).not_to_contain_text("预留工位超过")
            fail["on"] = False
            expect(page.locator("#ovAlertN")).to_have_text(re.compile("1$"), timeout=10000)
            expect(page.locator("#ovOk")).to_be_hidden()
            worker(s, "w1", "studio-1", adapters=("codex", "claude_code"))      # 10 slots online: 7 fits
            expect(page.locator("#ovTerm")).to_contain_text("1 / 1在线", timeout=10000)   # recovered
            expect(page.locator("#ovAlertN")).to_have_text("", timeout=10000)
            expect(page.locator("#mnOv")).to_have_text("")
            fits(page)
            assert not errors, errors
        finally:
            browser.close()
    assert reserved(s) == 7
