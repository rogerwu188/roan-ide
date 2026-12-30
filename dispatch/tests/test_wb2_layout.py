"""The dashboard fits long titles and keeps each action reachable."""
import pytest
from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401
from test_workbench_layout import launch_chrome, route

SHORT, DESK, PHONE = {"width": 1280, "height": 560}, {"width": 1440, "height": 900}, {"width": 390, "height": 844}
LONG = "把结算接口改成批量提交，补并发与幂等测试，并给出压测前后对比数据、回滚方案和灰度发布步骤说明（第二阶段）"


def seed(s, c, member):
    now = s.now()

    def order(auth, prompt, **fields):
        r = c.post("/v1/tasks", headers=auth, json=dict(project="default", prompt=prompt))
        assert r.is_success, r.text
        tid = r.json()["id"]
        s.db.run(f"UPDATE tasks SET {','.join(k + '=?' for k in fields)} WHERE id=?", *fields.values(), tid)
        return tid

    order(member, LONG, status="failed", error_code="RUN_TIMEOUT", error_msg="运行 30 分钟未完成", finished_at=now,
          started_at=now, adapter="claude_code")
    order(member, "迁移 users 表：手机号字段改为加密存储", status="failed", error_code="NEEDS_CONFIRM", finished_at=now,
          adapter="codex")
    order(member, "补全 replay 模块的类型标注", status="failed", error_code="REPO_DENIED", finished_at=now, adapter="codex")


def open_bench(pw, c, auth, viewport):
    browser = launch_chrome(pw)
    page = browser.new_page(viewport=viewport)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", route(c, auth))
    page.add_init_script("localStorage.setItem('ar_project', '')")
    page.goto("http://testserver/admin#workbench")
    expect(page.locator("#wbTotals")).to_be_visible()
    return browser, page, errors


def box(page, sel):
    return page.locator(sel).first.bounding_box()


@pytest.mark.parametrize("viewport", [SHORT, DESK, PHONE])
def test_pending_rows_and_switch(runtime, viewport):
    s, c = runtime
    admin = login(s, c, "admin", [])
    member = login(s, c, "member", ["default"])
    seed(s, c, member)
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, admin, viewport)
        try:
            page.select_option("#wbMember", "member@example.org")
            rows = page.locator("#bNeed .todoRow")
            expect(rows).to_have_count(3)
            expect(rows.locator(".title").filter(has_text=LONG)).to_have_attribute("title", LONG)
            for row in rows.all():
                expect(row.locator("button")).to_have_count(1)
                assert row.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
            rows.first.get_by_text("查看").click()
            expect(page.locator("#tdStop")).to_be_hidden()
            expect(page.locator("#tdSend")).to_be_hidden()
            assert not errors
        finally:
            browser.close()


def test_scope_empty_line_outside_the_workbench_unchanged(runtime):
    s, c = runtime
    admin = login(s, c, "admin", [])
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, admin, DESK)
        try:
            # .bEmpty { padding: var(--s16) } as before for the overview's lists; the roomier line is #bPanel's only
            pad = page.evaluate("""() => { const d = document.createElement('div'); d.className = 'bEmpty';
                document.querySelector('#ovNeed').append(d); const p = getComputedStyle(d).padding; d.remove(); return p; }""")
            assert pad == "16px"
            assert not errors, errors
        finally:
            browser.close()
