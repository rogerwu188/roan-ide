"""Project creation is in More, leaving the shared selector, help and deletion intact."""
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401
from test_workbench_layout import route
from page_source import chinese

HTML = Path(__file__).resolve().parents[1] / "server/static/admin.html"
MIRROR = "samplesite.roan.example.com"
DESKTOP, PHONE = {"width": 1280, "height": 590}, {"width": 390, "height": 844}


def set_host(monkeypatch, host):
    if host is None:
        monkeypatch.delenv("AGENT_RUNTIME_PUBLIC_HOST", raising=False)
    else:
        monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", host)


def open_page(pw, c, auth, viewport):
    browser = pw.chromium.launch(channel="chrome")
    page = browser.new_page(viewport=viewport)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", route(c, auth))
    page.goto("http://testserver/admin#workbench")
    return browser, page, errors


def key_of(c, name):
    return next(p["name"] for p in c.get("/v1/projects", headers=ADMIN).json()["projects"] if p["display_name"] == name)


def no_old_plus(page):
    """#projNew is not in the page at all (not merely hidden), and no standalone ＋ button stands in the menu."""
    expect(page.locator("#projNew")).to_have_count(0)
    assert page.locator("#projBox > button").evaluate_all("bs => bs.map(b => b.id || b.className)") == ["projDelete", "q"]
    assert page.locator("#menu button", has_text="＋").count() == 0


ROW = r"""() => {
  const box = document.querySelector('#projBox'), sel = document.querySelector('#projSel');
  const del = document.querySelector('#projDelete'), q = document.querySelector('#projBox button.q');
  const R = (e) => { const b = e.getBoundingClientRect(); return { x: b.x, y: b.y, w: b.width, h: b.height }; };
  const vis = (e) => e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  return {
    kids: [...box.children].filter(vis).map(k => k.id || k.className),
    box: R(box), sel: R(sel), del: R(del), q: R(q),
    padRight: parseFloat(getComputedStyle(box).paddingRight),
    overflow: document.documentElement.scrollWidth - innerWidth,
  };
}"""


def check_row(page, where):
    """项目下拉 · − · ?: same line and height, equal buttons, selector fills the freed width, no empty slot."""
    m = page.evaluate(ROW)
    assert m["kids"] == ["projSel", "projDelete", "q"], (where, m["kids"])
    sel, dele, q, box = m["sel"], m["del"], m["q"], m["box"]
    assert abs(sel["y"] - dele["y"]) < 0.5 and abs(sel["h"] - dele["h"]) < 0.5, (where, sel, dele)
    assert abs(dele["y"] - q["y"]) < 0.5 and abs(dele["w"] - q["w"]) < 0.5 and abs(dele["h"] - q["h"]) < 0.5, (where, dele, q)
    gap = dele["x"] - (sel["x"] + sel["w"])
    assert 0 <= gap <= 8, (where, "gap", gap)             # the selector takes the room the ＋ held; no placeholder
    assert sel["w"] >= 90, (where, "selector width", sel["w"])
    right = q["x"] + q["w"]
    assert abs((box["x"] + box["w"] - m["padRight"]) - right) <= 2, (where, "row does not fill the box", box, right)
    assert m["overflow"] <= 0, (where, "page scrolls sideways", m["overflow"])


def go(page, v):
    page.click('#menu button[data-v="%s"]' % v)
    expect(page.locator('#menu button[data-v="%s"]' % v)).to_have_attribute("aria-current", "page")
    if v == "workbench":
        expect(page.locator("#wbTotals")).to_be_visible()
    elif v in ("members", "settings"):
        expect(page.locator("#%sView" % v)).to_be_visible()
    else:
        expect(page.locator('.page[data-page="%s"]' % v)).to_be_visible()


def test_markup_and_served_page(runtime, monkeypatch):
    """The file and what /admin serves (main site and mirror) have no #projNew; the rest of the row and the
    creation entries are still there."""
    s, c = runtime
    page = chinese(HTML.read_text(encoding="utf-8"))
    assert "projNew" not in page
    assert page.count('aria-label="新建项目"') == 1 and page.index('aria-label="新建项目"') > page.index('id="wbCreateDlg"')
    for needle in ('id="projSel"', 'id="projDelete"', 'class="q" data-tip="project"', 'id="projForm"',
                   'id="bProjNew"', 'id="wbStartProject"', 'api("/v1/projects"', 'wbStartCreate()',
                   'canCreateProject()'):
        assert needle in page, needle
    for host in (None, MIRROR):
        set_host(monkeypatch, host)
        served = c.get("/admin").text
        assert "projNew" not in served, host
        for needle in ('id="projSel"', 'id="projDelete"', 'id="bProjNew"', 'id="wbCreateDlg"'):
            assert needle in served, (host, needle)
        assert 'content="默认项目"' in served   # an empty database, with or without a public host


ROLES = pytest.mark.parametrize("who", ["admin", "member", "member-empty"], ids=["admin", "member", "member-empty"])
HOSTS = pytest.mark.parametrize("host", [MIRROR, None], ids=["mirror", "main"])
VIEWPORTS = pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["1280x590", "390x844"])
ADMIN_PAGES = ["feed", "overview", "devices", "storage", "sessions", "members", "settings"]
MEMBER_PAGES = ["feed", "sessions"]


@HOSTS
@ROLES
@VIEWPORTS
def test_old_plus_never_appears(runtime, monkeypatch, host, who, viewport):
    """Admin/member, projects/none, main/mirror, every page and after a reload: #projNew is never in the page;
    where the sidebar row shows it is 项目下拉 · − · ? and lines up; workbench creation entries still work."""
    s, c = runtime
    set_host(monkeypatch, host)
    if who == "admin":
        auth = login(s, c, "admin", [])                   # only the default project: the empty case first
    elif who == "member":
        auth = login(s, c, "member", ["default"])
        assert c.post("/v1/projects", headers=auth, json={"name": "我的项目"}).status_code == 201
        create(c, "别人的项目")
    else:
        auth = login(s, c, "member", [])
        create(c, "别人的项目")
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, viewport)
        try:
            expect(page.locator("body")).to_have_class(re.compile(r"\bsigned\b"))
            expect(page.locator("#wbTotals")).to_be_visible()
            no_old_plus(page)
            if who == "admin":
                page.click("#wbMenuBtn")
                page.click("#bProjNew")
                expect(page.locator("#wbCreateDlg")).to_be_visible()
                expect(page.locator("#wbTrusted")).to_be_visible()
                expect(page.locator("#wbTrusted")).to_be_checked()
                page.uncheck("#wbTrusted")
                page.keyboard.press("Escape")
                expect(page.locator("#wbCreateDlg")).to_be_hidden()
                # every other page with only the default project: pick · − · ?, aligned, no empty slot
                for v in ADMIN_PAGES:
                    go(page, v)
                    no_old_plus(page)
                    expect(page.locator("#projBox")).to_be_visible()
                    for sel in ("#projSel", "#projDelete", "#projBox .q"):
                        expect(page.locator(sel)).to_be_visible()
                    check_row(page, (who, host, viewport["width"], v, "empty"))
                    assert page.locator("#projSel option").count() == 2
                go(page, "workbench")
                page.click("#wbMenuBtn")
                page.click("#bProjNew")
                expect(page.locator("#wbCreateDlg")).to_be_visible()
                expect(page.locator("#wbTrusted")).to_be_checked()
                page.uncheck("#wbTrusted")
                page.fill("#wbName", "直播剪辑")
                page.click("#wbCreate button[type=submit]")
                expect(page.locator("#wbCreateDlg")).to_be_hidden()
                expect(page.locator("#projSel option:checked")).to_have_text("直播剪辑")
                studio = key_of(c, "直播剪辑")
                assert not s.project_get(studio)["trusted"]
                no_old_plus(page)
                go(page, "devices")
                no_old_plus(page)
                check_row(page, (who, host, viewport["width"], "devices", "one"))
                expect(page.locator("#projSel option")).to_have_count(3)
                page.select_option("#projSel", "default")
                expect(page.locator("#projDelete")).to_be_disabled()       # 默认项目不能删除
                page.select_option("#projSel", studio)
                expect(page.locator("#projDelete")).to_be_enabled()        # 权限不变: other projects deletable
                check_row(page, (who, host, viewport["width"], "devices-studio"))
            elif who == "member":
                go(page, "feed")
                page.select_option("#fProject", label="我的项目")
                expect(page.locator("#projSel option:checked")).to_have_text("我的项目")
                no_old_plus(page)
                go(page, "workbench")
            else:
                page.click("#wbMenuBtn")
                expect(page.locator("#bProjNew")).to_have_text("新建项目")
                no_old_plus(page)
                page.click("#bProjNew")
                expect(page.locator("#wbCreateDlg")).to_be_visible()
                expect(page.locator("#wbTrusted")).to_be_hidden()
                page.fill("#wbName", "第一个项目")
                page.click("#wbCreate button[type=submit]")
                expect(page.locator("#wbCreateDlg")).to_be_hidden()
                expect(page.locator("#projSel option:checked")).to_have_text("第一个项目")
                assert s.project_get(key_of(c, "第一个项目"))["trusted"]
                no_old_plus(page)
                for v in MEMBER_PAGES:
                    go(page, v)
                    no_old_plus(page)
                go(page, "workbench")
            # reload: a page with the row (admin) or the workbench (member) still has no #projNew
            if who == "admin":
                go(page, "devices")
            page.reload()
            expect(page.locator("body")).to_have_class(re.compile(r"\bsigned\b"))
            if who == "admin":
                expect(page.locator("#projBox")).to_be_visible()
                no_old_plus(page)
                check_row(page, (who, host, viewport["width"], "devices-after-reload"))
            else:
                expect(page.locator("#wbTotals")).to_be_visible()
                no_old_plus(page)
            assert not errors, errors
        finally:
            browser.close()
