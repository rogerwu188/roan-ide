"""Storage UI against a disposable scheduler, including the six-hour boundary."""
from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import login, runtime  # noqa: F401
from test_workbench_layout import route


def test_storage_page_fresh_stale_never_and_first_pass(runtime):
    server, client = runtime
    auth = login(server, client, "admin", [])
    record = server.storage_stats.record
    old = dict(status="ok", shared=0, projects={"default": dict(bytes=7, top=[])})
    now = "2026-12-24T15:00:00Z"
    record(server.db, "a", old, "2026-12-24T09:00:00Z")
    record(server.db, "a", {"status": "timeout"}, now)
    record(server.db, "b", old, "2026-12-24T08:30:00Z")
    record(server.db, "c", {"status": "error"}, now)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            for locale, stale, missing, scanning in (
                ("zh-CN", "上次统计 08:30", "暂无统计数据", "3 台终端正在统计用量"),
                ("en-US", "Last measured at 08:30", "No measurements yet",
                 "Measuring usage on 3 terminals"),
            ):
                for host in "def":
                    record(server.db, host, dict(old, done=60, total=80), now)
                page = browser.new_page(locale=locale, timezone_id="UTC")
                page.route("**/*", route(client, auth))
                page.clock.set_fixed_time(now)
                page.goto("http://testserver/admin#storage")
                hint = page.locator("#storageProgress")
                expect(hint).to_contain_text(scanning)
                expect(hint).to_contain_text("180/240")
                project = page.locator("#storageList details[data-name=default]")
                expect(project.locator("summary b").first).to_have_text("› " + server.project_label("default"))
                project.locator("summary").click()
                notes = project.locator(".usageLine:has(.mname) > :last-child")
                expect(notes).to_have_text(["", stale, "", "", ""])
                shared = page.locator("#storageList details").last
                shared.locator("summary").click()
                expect(shared.locator(".usageLine:has(.mname) > :last-child")).to_have_text(
                    ["", stale, missing, "", "", ""])
                for host in "def":
                    record(server.db, host, dict(old, done=80, total=80), now)
                page.click("#storageRefresh")
                expect(hint).to_be_hidden()
                expect(notes).to_have_text(["", stale, "", "", ""])
                page.close()
        finally:
            browser.close()


def test_storage_outage_note_on_home_and_storage_in_four_languages(runtime, monkeypatch):
    server, client = runtime
    monkeypatch.setattr(server.storage_health, "observe", lambda s: None)
    auth = login(server, client, "admin", [])
    keep = server.storage_health._keep
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            for locale, text in (("zh-CN", "附件存储连接异常，任务照常执行，成果恢复后自动上传"),
                                 ("en-US", "Attachment storage is unreachable."),
                                 ("es-ES", "No se puede conectar con el almacenamiento"),
                                 ("ko-KR", "첨부 파일 저장소에 연결할 수 없습니다.")):
                keep(server, {"since": 1, "seen": 1, "shown": True})
                page = browser.new_page(locale=locale)
                page.route("**/*", route(client, auth))
                for name in ("overview", "workbench", "storage"):
                    page.goto("about:blank")
                    page.goto("http://testserver/admin#" + name)
                    note = page.locator(".storageDown:visible")
                    expect(note).to_have_count(1)
                    expect(note).to_contain_text(text)
                keep(server, None)
                page.reload()
                expect(page.locator("#storageList")).to_be_visible()
                expect(note).to_have_count(0)
                page.close()
        finally:
            browser.close()


def test_daily_backup_rows_in_four_languages_only_on_main(runtime, monkeypatch, tmp_path):
    server, client = runtime
    auth = login(server, client, "admin", [])
    rows = [dict(name="main", last_ok="2026-12-24T03:10:00Z", state="ok"),
            dict(name="samplesite", last_ok=None, state="waiting"),
            dict(name="demo2", last_ok="2026-12-22T03:10:00Z", state="late"),
            dict(name="demo3", last_ok="2026-12-24T03:10:00Z", state="retrying"),
            dict(name="demo4", last_ok="2026-12-24T03:10:00Z", state="public")]
    show = dict(value=dict(enabled=True, sites=rows))
    monkeypatch.setattr(server, "daily_backup_status", lambda: show["value"])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            for locale, title, main, ok, off in (
                    ("zh-CN", "每日备份", "主站", "正常", "尚未开启。"),
                    ("en-US", "Daily backup", "Primary", "Healthy", "Not turned on yet."),
                    ("es-ES", "Copia de seguridad diaria", "Sitio principal", "Normal", "Aún no está activada."),
                    ("ko-KR", "일일 백업", "기본 사이트", "정상", "아직 켜지지 않았습니다.")):
                show["value"] = dict(enabled=True, sites=rows)
                page = browser.new_page(locale=locale, timezone_id="Asia/Tokyo", viewport=dict(width=390, height=844))
                page.route("**/*", route(client, auth))
                page.goto("http://testserver/admin#storage")
                card = page.locator("#backupCard")
                expect(card.locator("h2")).to_have_text(title)
                first = card.locator("[data-site=main]")
                expect(first.locator("b")).to_have_text(main)
                expect(first.locator("span")).to_have_text(ok)
                expect(first.locator("time")).to_contain_text("2026-12-24 03:10 UTC")
                expect(card.locator("[data-site]")).to_have_count(5)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                card.screenshot(path=str(tmp_path / f"backup-{locale}.png"))
                if locale == "zh-CN":
                    page.set_viewport_size(dict(width=1280, height=900))
                    card.screenshot(path=str(tmp_path / "backup-wide.png"))
                show["value"] = dict(enabled=False, sites=[])
                page.reload()
                expect(card.locator("#backupLead")).to_have_text(off)
                expect(card.locator("[data-site]")).to_have_count(0)
                show["value"] = None                                     # a mirror: the server sends no such field
                page.reload()
                expect(page.locator("#storageList")).to_be_visible()
                expect(card).to_be_hidden()
                page.close()
        finally:
            browser.close()
