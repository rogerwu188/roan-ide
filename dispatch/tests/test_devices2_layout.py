"""the 终端池 page relaid out (layout and wording only).

- the 工位规则 of the 终端池 are folded under the map: four short lines with the same four terms and their ?, the
  30-minute queue alert, reserve first and borrowing; 概览 links to these same rules
- the figures are read from /v1/slots as the server drew the cells: 空闲 (idle) and 停接空位 (free, executor takes no
  new order) are never merged, and no 可接单 figure is invented; not installed and offline stay their own states
- each executor group keeps its wording (「Claude Code 0/5 · 额度用尽 · …，不接单」) with the state as a chip; 额度用尽
  is amber (class bad kept), 未登录 stays red; a 固定会话 order is marked
- the columns stay dynamic, the opened rules / row survive the 4 s refresh, nothing overflows at 1440 / 1280 / 390
- no MutationObserver, no new px font size, no shadow

Synthetic only: throwaway scheduler (temp DB) in this process, example.org accounts, made-up hosts, every other
host aborted (the same helpers as test_slot_quota_label)."""
import re
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from test_slot_quota_label import add_worker, beat, bearer, open_page
from page_source import chinese

HTML = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))


def test_markup_rules_and_style() -> None:
    dev = HTML.split('<div class="page" data-page="devices" hidden>', 1)[1].split('<div class="page"', 1)[0]
    # the rules: folded, under the map, after the projects; 概览 links to them
    assert '<details class="rules" id="slotRules">' in dev and 'id="slotRules" open' not in HTML
    assert dev.index('id="slotRows"') < dev.index('id="slotProjects"') < dev.index('class="sfoot"') < dev.index('id="slotRules"')
    assert dev.index('id="slotStats"') < dev.index('id="slotTerm"') < dev.index('id="poolFacts"') < dev.index('id="slotRows"')
    assert 'id="ovReserve"' in HTML and 'id="ovRules"' not in HTML
    assert 'fillRules($("#slotRules"), DEV_RULES)' in HTML
    rules = HTML.split("const DEV_RULES = [", 1)[1].split("\n  ];", 1)[0]
    assert len(re.findall(r"^    \[", rules, re.M)) == 4
    for tip in ("rslot", "rpool", "reserve", "rqueue"):
        assert rules.count('tip: "' + tip + '"') == 1, tip
    for s in ("超过 30 分钟时通知管理员", "预留工位", "借用", "按排队顺序", "空闲时不占用工位", "固定会话"):
        assert s in rules, s
    assert "暂停接收任务" not in rules and "各有 5" not in rules
    # every entry of the page stays (including the link from 概览)
    for s in ('id="addDevice"', 'href="#connect">接入工具', 'data-tip="slotmap"', 'data-tip="dev"', 'id="devSeg"', 'data-d="quota"',
              'id="deviceUsage"', 'id="cloudDisk"', "工位规则、预留工位与完全访问", "空闲时不占用工位", "按排队顺序",
              "onclick: () => editSlots(m, g)", "onclick: () => editReserved(p, s)", "onclick: () => editHeavyLimit(m)",
              "trustSwitch(p, short)", "cleanBox(m, info)", "toggleDev(w?.id, host)", '"暂无终端"', '"暂无匹配的终端"'):
        assert s in HTML, s
    # The observer targets are checked in test_slot_machine_panel_layout.
    scripts = HTML.split("function poolMachines(", 1)[1].split("function editReserved(", 1)[0]
    assert "MutationObserver" not in scripts and "ResizeObserver" not in scripts
    css = HTML.split("/* example-change 终端池", 1)[1].split("#guide {", 1)[0]
    assert not re.findall(r"font-size:\s*\d+px", css) and not re.findall(r"font:[^;]*\d+px/", css)
    assert "box-shadow" not in css and "—" not in css


def setup(s, c):
    """a-1: both executors fine, one 固定会话 order on Claude Code; b-2: Claude Code out of quota;
    c-3: only Codex installed and not signed in."""
    wa, ta = add_worker(c, "a-1")
    beat(c, wa, ta, {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}})
    wb, tb = add_worker(c, "b-2")
    beat(c, wb, tb, {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}})
    assert c.put("/v1/usage/b-2/claude_code", headers=ADMIN, json={"manual_pct": 2}).is_success
    wc, tc = add_worker(c, "c-3", adapters=("codex",))
    beat(c, wc, tc, {"codex": {"health": "ok"}})
    beat(c, wc, tc, {"codex": {"health": "auth"}})      # worked here before: a login that was lost
    t = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "示例", "adapter": "claude_code", "pin_worker": wa})
    assert t.is_success, t.text
    r = c.post("/w/lease?wait=0", headers=bearer(ta), json={"worker_id": wa})
    assert r.is_success and r.json()["task"]["id"] == t.json()["id"], r.text
    s.db.run("UPDATE tasks SET psession='dev-1' WHERE id=?", t.json()["id"])
    sl = c.get("/v1/slots", headers=ADMIN).json()
    cells = [(g, x) for m in sl["machines"] if m["online"] for g in m["groups"] if g["installed"] for x in g["cells"]]
    return sum(x["state"] == "idle" for _, x in cells), sum(x["state"] == "na" for _, x in cells)


def open_rows(page, rows="#slotRows"):
    """A closed row of the table has the name, the state, the seats and what is free. The rest opens with the row."""
    closed = page.locator(rows + ' .dev > .r[aria-expanded="false"]')
    while closed.count():
        closed.first.click()


FITS = """() => [document.documentElement.scrollWidth - innerWidth,
  [...document.querySelectorAll('.page[data-page=devices] :is(.gl, .cell, .chip, #slotStats > span, .sproj, .slegend > span)')]
    .filter(e => e.offsetParent).filter(e => e.scrollWidth > e.clientWidth + 1 || e.getBoundingClientRect().right > innerWidth + 1)
    .map(e => e.className + ' ' + e.textContent.slice(0, 30))]"""


def test_devices_page(runtime):
    s, c = runtime
    idle, held = setup(s, c)
    assert idle == 5 + 4 + 5 and held == 5 + 5   # a-1 (1 busy), b-2 Codex; b-2 Claude out of quota, c-3 Codex 未登录
    auth = login(s, c, "admin", [])
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, "devices", locale="zh-CN")
        try:
            page.locator('#poolMode [data-view="map"]').click()
            rows = page.locator("#slotRows .slrow")
            expect(rows).to_have_count(3, timeout=20000)
            stats = page.locator("#poolFacts")
            expect(stats.locator(".idle b")).to_have_text(str(idle))
            # Each legacy worker has a shared ceiling of five. Host a has
            # one order already, b can only use Codex and c cannot take work.
            expect(stats.locator(".available b")).to_have_text("9")
            expect(stats.locator(".held b")).to_have_text(str(held))
            expect(stats).not_to_contain_text("可接单")
            expect(page.locator("#slotCount")).to_be_hidden()
            # the groups: same wording as before, the state as a chip, the cells say why
            b = page.locator('#slotRows .slrow[data-host="b-2"] .sgroup[data-adapter="claude_code"]')
            expect(b).to_have_class(re.compile(r"\bquota\b"))
            expect(b.locator(".gl")).to_contain_text("Claude Code 0/5 · 额度已用完 · 恢复时间未知")
            expect(b.locator(".gl .chip.quota")).to_have_count(1)
            expect(b.locator(".slot.na.quota")).to_have_count(5)
            cc = page.locator('#slotRows .slrow[data-host="c-3"] .sgroup[data-adapter="codex"]')
            expect(cc.locator(".gl .chip.bad")).to_contain_text("登录失效")
            expect(page.locator('#slotRows .slrow[data-host="c-3"] .sgroup[data-adapter="claude_code"].none .chip')).to_have_text("未接入")
            expect(page.locator('#slotRows .slrow[data-host="a-1"] .slot.busy.sess')).to_have_count(1)
            expect(page.locator('#slotRows .slrow[data-host="a-1"] .sgroup[data-adapter="codex"] .gl')).not_to_contain_text("暂停接收任务")
            # terminal list: 额度用尽 amber (still .bad), 未登录 red; executor columns from the data
            expect(page.locator("#devHead > span")).to_have_count(3)
            open_rows(page)
            expect(page.locator("#slotRows .cell.bad.quota")).to_have_count(1)
            expect(page.locator("#slotRows .cell.bad:not(.quota)")).to_have_count(1)
            assert page.locator("#slotRows .cell.quota").evaluate("e => getComputedStyle(e).color") == "rgb(152, 86, 0)"
            # the rules: folded, four lines, the four ?; they stay as opened through the 4 s refresh
            rules = page.locator("#slotRules")
            expect(rules).not_to_have_attribute("open", "")
            rules.locator("summary").click()
            expect(rules.locator("li")).to_have_count(4)
            expect(rules.locator("button.q")).to_have_count(4)
            for host in ("a-1", "c-3"):
                page.locator(f'#slotRows .dev[data-host="{host}"] > .r').click()
            expect(page.locator("#slotRows .dev.open")).to_have_count(1)
            page.locator('#slotRows .dev.open [data-tab="quota"]').click()
            page.locator('#poolProjects > summary').click()
            page.wait_for_timeout(4800)
            expect(rules).to_have_attribute("open", "")
            expect(page.locator("#slotRows .dev.open .dd .ex .stop.quota")).to_have_count(1)
            # projects: the 放权 sentence once
            expect(page.locator("#slotProjects .trustNote")).to_have_count(1)
            expect(page.locator("#slotProjects .sproj .trust")).not_to_contain_text("开启后")
            for width in (1440, 1280, 390):
                page.set_viewport_size({"width": width, "height": 900})
                page.wait_for_timeout(300)
                over, bad = page.evaluate(FITS)
                assert over <= 0 and not bad, (width, over, bad)
            # 概览 links to the pool with both disclosures open
            page.set_viewport_size({"width": 1280, "height": 900})
            page.goto("http://testserver/admin#overview")
            page.reload()
            page.click("#ovMore > summary")
            page.locator("#ovReserve").click(timeout=20000)
            expect(page.locator("#slotRules li")).to_have_count(4)
            expect(page.locator("#slotRules li").first).to_be_visible()
            expect(page.locator("#slotProjects .sproj .trust input[role=switch]").first).to_be_visible()
            expect(page.locator("#slotProjects .trustNote")).to_contain_text("开启后")
            assert not errors, errors
        finally:
            browser.close()
