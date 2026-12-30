"""an earlier change x an earlier change merge: one loadTerm() for 工作台 / 概览 / 终端池 and the admin's 成员 page;
a usable private machine with an empty public pool is never told that no task can run.
Throwaway scheduler (temp DB, made-up hosts, example.org accounts); nothing real is read or sent."""
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from test_pool2_reserve_display import DESKTOP, need_titles, open_page, worker
from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from page_source import chinese


def test_one_summary_for_four_pages_members_admin_only(runtime):
    s, c = runtime
    admin = login(s, c, "admin", [])
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, admin, DESKTOP, "overview")
        seen = []
        page.on("request", lambda r: seen.append(urlsplit(r.url).path))
        try:
            expect(page.locator("#ovNeed")).to_contain_text("未接入终端，无法运行任务。")   # empty pool, no private
            expect(page.locator("#ovTerm")).to_have_text("0 / 0在线")  # the reason appears only in the need item
            for view, box in (("devices", "#slotTerm"),):
                page.evaluate(f"location.hash = '#{view}'")
                expect(page.locator(box)).to_contain_text("算力终端 0/0 在线")
            page.evaluate("location.hash = '#members'")
            expect(page.locator("#mAdd button[type=submit]")).to_be_enabled()        # no machine needed
            assert "/v1/pool/summary" in seen and "/v1/invite-gate" not in seen
            assert not errors, errors
        finally:
            browser.close()
    owner = login(s, c, "owner", ["default"])
    with sync_playwright() as pw:                       # a 项目负责人 never gets the 成员 page 
        browser, page, errors = open_page(pw, c, owner, DESKTOP, "workbench")
        try:
            expect(page.locator("#wbTotals strong")).to_have_count(4)
            page.evaluate("location.hash = '#members'")
            expect(page.locator("#membersCard")).to_be_hidden()
            expect(page.locator("#mAdd")).to_be_hidden()
            assert not errors, errors
        finally:
            browser.close()


def test_load_term_condition_is_the_merged_one():
    from pathlib import Path
    html = chinese((Path(__file__).parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))
    body = html[html.index("  async function loadTerm() {"):html.index("  function clearTerm()")]
    assert ('if (!signedIn || !(["workbench", "overview", "devices"].includes(view) || (view === "members" && myRole === "admin"))) return;'
            in body)


def test_private_usable_with_empty_public_pool(runtime):
    s, c = runtime
    admin = login(s, c, "admin", [])
    worker(s, "p1", "priv-1")
    assert c.put("/v1/machines/priv-1/pool", headers=ADMIN, json={"state": "private", "members": ["admin@example.org"]}).is_success
    assert c.get("/v1/pool/summary", headers=admin).json()["private_usable"] == 1
    assert c.post("/v1/invitations", headers=ADMIN, json={"email": "x@example.org", "invite": False}).status_code == 201
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, admin, DESKTOP, "overview")
        try:
            expect(page.locator("#ovNeed")).to_contain_text("公共池无终端，可指定私用终端提交任务。")
            assert not any("任务无法执行" in t for t in need_titles(page))
            page.evaluate("location.hash = '#workbench'")
            expect(page.locator("#wbTotals strong")).to_have_count(4)
            expect(page.locator("#wbPending")).to_be_hidden()
            page.evaluate("location.hash = '#members'")
            expect(page.locator("#mAdd button[type=submit]")).to_be_enabled()
            assert not errors, errors
        finally:
            browser.close()
