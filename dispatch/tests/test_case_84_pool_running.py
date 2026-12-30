"""AI 员工 page shows 在岗 = 具名在岗员工 + 算力池在跑的执行位, and lists what the pool is running.

STD84_SHOTS=<dir> also writes pool-1440.png / pool-390.png (kept in docs/design/std84/)."""
import json
import os
from pathlib import Path
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ADMIN = {"Authorization": "Bearer std84-test"}
H = 3600
STAFF = "/v1/projects/{}/staff/inbox"
SESSIONS = "/v1/projects/{}/sessions"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "std84-test")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "std84-worker")
    from server import app as s
    db = s.DB(str(tmp_path / "test.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    assert s.op_project_create(s.ProjectIn(name="other")).get("name") == "other"
    client = TestClient(s.app)
    try:
        yield s, client
    finally:
        client.close()
        db.conn.close()


def post(c, path, body, expect=200):
    r = c.post(path, headers=ADMIN, json=body)
    assert r.status_code == expect, (path, r.status_code, r.text)
    return r.json()


def worker(c, host, name, adapters):
    r = c.post("/w/register", headers={"Authorization": "Bearer std84-worker"},
               json=dict(host=host, name=name, adapters=adapters))
    assert r.is_success, r.text
    return r.json()["worker_id"]


def staff(c, project, target, **extra):
    return post(c, STAFF.format(project), dict(target=target, role="开发", display_name="员工-" + target, **extra), 201)


def session(c, project, name, **extra):
    return post(c, SESSIONS.format(project), dict(name=name, role="开发", display_name="会话-" + name, **extra), 201)


def seed(s, c):
    """2 projects, 4 running orders + a queued one in default and 2 running in other; 3 named on duty, 2 retired."""
    ids = {
        "0#a": worker(c, "box0", "a", ["claude_code", "codex"]),
        "0#b": worker(c, "box0", "b", ["claude_code", "codex"]),
        "1#c": worker(c, "box1", "c", ["claude_code", "codex"]),
    }
    s.db.run("INSERT OR REPLACE INTO machines(host,num) VALUES('box0',0),('box1',1)")
    w0a, w0b, w1c = ids["0#a"], ids["0#b"], ids["1#c"]
    # Named staff: active inbox in both projects, one active project session; one retired inbox and one closed session.
    staff(c, "default", "A1")
    staff(c, "other", "B1")
    staff(c, "default", "R1")
    s.db.run("UPDATE inbox_staff SET created_at=? WHERE target='R1'", s.now(-49 * H))
    session(c, "default", "P1", worker=w0a, adapter="claude_code")
    session(c, "default", "P2", worker=w0a, adapter="claude_code")
    assert c.post(SESSIONS.format("default") + "/P2/close", headers=ADMIN).is_success

    now = s.now()
    running = {}

    def order(project, title, status="running", wid=None, adapter="claude_code", ago=60):
        t = c.post("/v1/tasks", headers=ADMIN, json=dict(project=project, kind="run", prompt=title))
        assert t.status_code in (200, 201), t.text
        t = t.json()
        if status != "queued":
            s.db.run("UPDATE tasks SET status=?, worker_id=?, adapter=?, started_at=?, leased_at=? WHERE id=?",
                     status, wid, adapter, s.now(-ago), s.now(-ago), t["id"])
        running[title] = t["id"]
        return t["id"]

    order("default", "补全导入导出", wid=w0a, adapter="claude_code", ago=300)
    order("default", "重写结算接口", wid=w0b, adapter="codex", ago=2 * H)
    order("default", "修复登录超时", wid=w1c, adapter="claude_code", ago=600)
    order("default", "补齐缓存失效", wid=w0a, adapter="codex", ago=90)
    order("default", "排队中的一单", status="queued")
    order("other", "其他项目任务一", wid=w0b, adapter="codex", ago=30 * 60)
    order("other", "其他项目任务二", wid=w1c, adapter="codex", ago=3 * H)
    return running


def login(c, s):
    r = c.post("/v1/members", headers=ADMIN, json=dict(email="admin@example.test", role="admin", invite=False, projects=[]))
    assert r.status_code == 201, r.text
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("std84admin"), s.project(), "admin@example.test", s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=std84admin", "X-AR-Session": "1"}


def boxes_ok(page, selector=".dev.poolrow"):
    """Rows stay inside the page and their cells do not overlap; the page never scrolls sideways."""
    return page.evaluate("""(sel) => {
      const bad = [];
      if (document.documentElement.scrollWidth > innerWidth + 1) bad.push("page " + document.documentElement.scrollWidth);
      for (const row of document.querySelectorAll(sel)) {
        if (!row.offsetParent) continue;
        const r = row.getBoundingClientRect();
        const cells = [...row.children].filter(x => x.offsetParent && x.getClientRects().length).map(x => [x.className, x.getBoundingClientRect()]);
        for (const [n, b] of cells) if (b.left < r.left - 1 || b.right > r.right + 1) bad.push(row.dataset.task + " " + n + " outside");
        for (let i = 0; i < cells.length; i++) for (let j = i + 1; j < cells.length; j++) {
          const [n1, a] = cells[i], [n2, b] = cells[j];
          if (a.width && b.width && a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1)
            bad.push(row.dataset.task + " " + n1 + " x " + n2);
        }
      }
      return bad;
    }""", selector)


def scrub(page):
    """Screenshots must not carry an email, a key or an enrollment code: mask the header and check the page."""
    page.evaluate("""() => {
      const who = document.querySelector('#who');
      if (who) who.textContent = '管理员';
    }""")
    text = page.locator("body").inner_text()
    assert "@" not in text and "std84-test" not in text and "std84-worker" not in text, text[:300]


def test_pool_running_page(runtime, monkeypatch):
    from playwright.sync_api import expect, sync_playwright
    from test_case_70_board_ui import route
    s, c = runtime
    seed(s, c)
    slots = c.get("/v1/slots", headers=ADMIN).json()
    assert slots["running"] == 6, slots["running"]
    tasks = c.get("/v1/tasks?kind=run&status=leased,running&limit=500", headers=ADMIN).json()["tasks"]
    assert len(tasks) == 6
    colors = {p["name"]: p["color"] for p in slots["projects"]}
    web = login(c, s)
    shots = os.environ.get("STD84_SHOTS")
    expect.set_options(timeout=30_000)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome")
            errors = []
            for width in (1440, 390):
                page = browser.new_page(viewport={"width": width, "height": 900})
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.route("**/*", route(c, web))
                page.add_init_script("localStorage.setItem('ar_project','')")
                page.goto("http://testserver/admin#sessions")
                expect(page.locator("#poolRunRows .dev.poolrow")).to_have_count(6)
                expect(page.locator("#stActive")).to_have_text("9")          # 3 named + 6 pool slots
                expect(page.locator("#stActiveSplit")).to_have_text("会话与收件人 3 · 算力池工位 6")
                expect(page.locator("#stRetired")).to_have_text("2")
                expect(page.locator("#stBacklog")).to_have_text("0")
                expect(page.locator("#poolRunCount")).to_have_text("6")
                expect(page.locator('#poolRunRows .dev.poolrow[data-project="default"]')).to_have_count(4)
                expect(page.locator('#poolRunRows .dev.poolrow[data-project="other"]')).to_have_count(2)
                expect(page.locator("#poolRunRows")).not_to_contain_text("排队中的一单")
                # 执行位 = machine number# + executor + W number, in machine/worker order
                slots_txt = page.locator("#poolRunRows .dev.poolrow .pslot").all_inner_texts()
                assert slots_txt == [f"{0:d}# Claude Code W1", f"{0:d}# Codex W1", f"{0:d}# Codex W2", f"{0:d}# Codex W2",
                                     f"{1:d}# Claude Code W1", f"{1:d}# Codex W1"], slots_txt
                # project swatch colours are the terminal-pool legend colours
                dot = page.locator('#poolRunRows .dev.poolrow[data-project="other"] .proj .sw').first
                expect(dot).to_have_attribute("style", "background:" + colors["other"])
                dot = page.locator('#poolRunRows .dev.poolrow[data-project="default"] .proj .sw').first
                expect(dot).to_have_attribute("style", "background:" + colors["default"])
                subs = {t["submitter"] for t in tasks}
                assert len(subs) == 1 and set(page.locator("#poolRunRows .who").all_inner_texts()) == subs
                # ? tip beside the heading
                page.locator('#poolRunCard button.q').click()
                expect(page.locator("#tip")).to_have_text(
                    "算力池任务由可用工位执行。")
                page.keyboard.press("Escape")
                expect(page.locator("#tip")).to_be_hidden()
                assert boxes_ok(page) == [], width
                # task title opens the existing task detail
                row = page.locator('#poolRunRows .dev.poolrow[data-project="default"] .task',
                                   has_text="补全导入导出").first
                row.click()
                expect(page.locator("#detail")).to_have_attribute("aria-hidden", "false")
                expect(page.locator("#dTitle")).to_have_text("补全导入导出")
                page.locator("#dClose").click()
                expect(page.locator("#detail")).to_have_attribute("aria-hidden", "true")
                # project selector filters the section and the number
                page.select_option("#projSel", "other")
                expect(page.locator("#poolRunRows .dev.poolrow")).to_have_count(2)
                expect(page.locator("#poolRunCount")).to_have_text("2")
                expect(page.locator("#stActive")).to_have_text("3")          # 1 named + 2 pool slots
                expect(page.locator("#stActiveSplit")).to_have_text("会话与收件人 1 · 算力池工位 2")
                expect(page.locator("#poolRunRows .dev.poolrow")).to_have_count(2)
                assert boxes_ok(page) == [], width
                page.select_option("#projSel", "")
                expect(page.locator("#poolRunRows .dev.poolrow")).to_have_count(6)
                expect(page.locator("#stActive")).to_have_text("9")
                if shots:
                    scrub(page)
                    page.evaluate("() => { scrollTo(0, 0); document.querySelector('#pages').scrollTop = 0; }")
                    tall = page.evaluate("() => Math.max(document.documentElement.scrollHeight, document.querySelector('#pages').scrollHeight + 120)")
                    page.set_viewport_size({"width": width, "height": max(900, tall)})
                    page.wait_for_timeout(300)
                    page.screenshot(path=f"{shots}/pool-{width}.png")
                    page.set_viewport_size({"width": width, "height": 900})
                    if width == 1440:
                        page.evaluate("""() => {
                          const q = document.querySelector('#poolRunCard button.q');
                          q.click();
                        }""")
                        page.wait_for_timeout(150)
                        page.screenshot(path=f"{shots}/pool-tip-1440.png")
                        page.locator('#poolRunCard button.q').click()
                page.close()
            # empty state: no named staff on duty, pool still running
            s.db.run("UPDATE inbox_staff SET created_at=?", s.now(-49 * H))
            s.db.run("UPDATE project_sessions SET closed_at=? WHERE name='P1'", s.now())
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.route("**/*", route(c, web))
            page.add_init_script("localStorage.setItem('ar_project','')")
            page.goto("http://testserver/admin#sessions")
            expect(page.locator("#sessions .empty")).to_have_text("暂无活跃会话或收件人，6 个任务运行中。")
            expect(page.locator("#stActive")).to_have_text("6")
            expect(page.locator("#stActiveSplit")).to_have_text("会话与收件人 0 · 算力池工位 6")
            # pool empty: the section says so and the old empty state is back
            s.db.run("UPDATE tasks SET status='succeeded', finished_at=? WHERE status IN ('leased','running')", s.now())
            page.reload()
            expect(page.locator("#poolRunRows .empty")).to_have_text("暂无运行中任务")
            expect(page.locator("#poolRunCount")).to_have_text("0")
            expect(page.locator("#stActive")).to_have_text("0")
            expect(page.locator("#sessions .empty")).to_have_text("暂无活跃的会话或收件人")
            page.close()
            assert not errors, errors
            browser.close()
    finally:
        expect.set_options(timeout=5_000)
