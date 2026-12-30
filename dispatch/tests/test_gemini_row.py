"""GEMINI-ROW: every machine of the 终端池 工位图 keeps a Gemini line after Claude Code and Codex (display only).

- an older report without any gemini group: one neutral 「未上报」 line, no cell, no count, no button; the figures of
  the page (空闲 / 停接空位 / 离线) and the terminal list columns stay what the data says
- a real gemini group (adapter == "gemini") is drawn by the same group code as the others, exactly once, with its 改
- personal Gemini is included only when it is really visible and authorized to this caller (GEM: the owner's own
  session on a worker the owner enrolled with gemini_personal_v1); any other caller gets the neutral reserved line
- its states stay apart: 运行 / 未启用 (0 slots) / 未安装 / 额度用尽 / 离线; a group with no reason in the data is
  「原因未知」 in grey, never 未登录 and never red
- the 4 s refresh draws nothing twice; Claude Code, Codex, Gemini keep that order everywhere; the line names align
  (wide screens: Gemini under Claude Code; phone: one column) and nothing overflows at 1440 / 1280 / 390

Synthetic only: throwaway scheduler (temp DB) in this process, example.org accounts, made-up hosts, every other
host aborted (the same helpers as test_slot_quota_label / test_devices2_layout). No real account, login or Gemini
quota is used."""
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from test_slot_quota_label import add_worker, beat, bearer, go, open_page
from test_devices2_layout import FITS, open_rows
from test_workbench_layout import route
from page_source import chinese

HTML = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))
ALL3 = ("claude_code", "codex", "gemini")
OWNER = "owner@example.org"
GEM_OK = dict(health="ok", account_type="subscription", active_model="gemini-test", exec_mode="cli")


def owner_auth(s, c):
    """A synthetic site admin who owns the personal Gemini workers (synthetic session, no real login)."""
    s.db.run("INSERT OR IGNORE INTO members(project,email,name,role) VALUES(?,?,?,?)", s.project(), OWNER, "owner", "admin")
    s.db.run("INSERT OR IGNORE INTO member_projects(project,email,pname) VALUES(?,?,?)", s.project(), OWNER, "default")
    s.db.run("INSERT OR REPLACE INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("owner"), s.project(), OWNER, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=owner", "X-AR-Session": "1"}


def add_personal_worker(c, auth, host, adapters=ALL3):
    """A worker the synthetic owner enrolled themselves, with the personal Gemini feature (synthetic data)."""
    r = c.post("/v1/enroll", headers=auth, json={})
    assert r.is_success, r.text
    r = c.post("/w/enroll", json={"code": r.json()["code"], "name": "w-" + host, "host": host})
    assert r.is_success, r.text
    tok = r.json()["worker_token"]
    r = c.post("/w/register", headers=bearer(tok), json={
        "name": "w-" + host, "host": host, "adapters": list(adapters), "max_concurrency": 5,
        "features": ["slots", "gemini_personal_v1"], "usage": {"gemini": dict(GEM_OK)}})
    assert r.is_success, r.text
    return r.json()["worker_id"], tok


def counts(c, auth=ADMIN):
    """空闲 / 停接空位 as the band reads them from the real cells (online machines, installed groups)."""
    sl = c.get("/v1/slots", headers=auth).json()
    cells = [x for m in sl["machines"] if m["online"] for g in m["groups"] if g["installed"] for x in g["cells"]]
    return sl, sum(x["state"] == "idle" for x in cells), sum(x["state"] == "na" for x in cells)


# the y / x of each group's name per row, read from the page. The rows are opened: a machine lists its tools there,
# one line each. A closed row has only the seats, every tool in the column of its own name (IN_COLUMN).
IN_COLUMN = """() => [...document.querySelectorAll('#slotRows .dev:not(.open) .sgroup:not(.noCells)')].filter(g => g.offsetParent).map(g => {
  const head = [...document.querySelectorAll('#poolCols > *')].find(h => h.textContent.trim() === g.querySelector('.gn').textContent.trim());
  return head ? Math.abs(head.getBoundingClientRect().left - (g.matches('.none') ? g.querySelector('.chip') : g.querySelector('.cells')).getBoundingClientRect().left) : -1; })"""
GEOM = """host => Object.fromEntries([...document.querySelectorAll(`#slotRows .slrow[data-host="${host}"] .sgroups > .sgroup`)]
  .map(g => [g.dataset.adapter || 'reserved-' + g.dataset.reserved,
             (r => [Math.round(r.left), Math.round(r.top), Math.round(r.bottom)])(g.querySelector('.gn').getBoundingClientRect())]))"""
ORDER = """host => [...document.querySelectorAll(`#slotRows .slrow[data-host="${host}"] .sgroups > .sgroup`)]
  .map(g => g.dataset.adapter || 'reserved-' + g.dataset.reserved)"""


def test_markup() -> None:
    js = HTML.split("const RESERVED_GROUPS", 1)[1].split("function slotGroup(", 1)[0]
    # the placeholder never touches the data: nothing pushed into m.groups, no cell, no button, no figure
    assert "m.groups.push" not in HTML and "groups.push" not in js and "slotCell" not in js and "button" not in js
    assert '"接入账号"' in js and "执行器未上报，不计入工位" in js and 'class: "sgroup unreported"' in js
    assert 'el("div", { class: "sgroups" }, slotGroups(m, myRole === "admin"))' in HTML
    assert "m.groups.map((g) => slotGroup(m, g, admin))" not in HTML
    assert '!reason ? "unknown"' in HTML                     # no reason in the data: neutral, not 登录失效
    assert '"未启用 · 工位 0"' in HTML
    css = HTML.split("/* example-change 终端池", 1)[1].split("#guide {", 1)[0]
    assert "chip.unreported" in css and not re.findall(r"font-size:\s*\d+px", css) and "box-shadow" not in css
    assert "onclick: () => editHeavyLimit(m)" in HTML and "onclick: () => editSlots(m, g)" in HTML


def test_old_report_without_gemini(runtime):
    s, c = runtime
    wa, ta = add_worker(c, "a-1")
    beat(c, wa, ta, {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}})
    wb, tb = add_worker(c, "b-2", adapters=("codex",))
    beat(c, wb, tb, {"codex": {"health": "ok"}})
    beat(c, wb, tb, {"codex": {"health": "auth"}})
    sl, idle, held = counts(c)
    assert not any(g["adapter"] == "gemini" for m in sl["machines"] for g in m["groups"])
    assert (idle, held) == (10, 5)
    auth = login(s, c, "admin", [])
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, "devices", locale="zh-CN")
        page.set_viewport_size({"width": 1440, "height": 900})
        try:
            page.locator('#poolMode [data-view="map"]').click()   # 终端池 opens in the simple view
            expect(page.locator("#slotRows .slrow")).to_have_count(2, timeout=20000)
            for host in ("a-1", "b-2"):
                row = page.locator(f'#slotRows .slrow[data-host="{host}"]')
                ph = row.locator('.sgroup.unreported[data-reserved="gemini"]')
                expect(ph).to_have_count(1)
                expect(ph.locator(".gl")).to_have_text("Gemini 未上报 执行器未上报，不计入工位 接入账号")
                expect(ph.locator(".slot, .cells, button, .gc, .gf")).to_have_count(0)
                expect(row.locator('.sgroup[data-adapter="gemini"]')).to_have_count(0)
                assert page.evaluate(ORDER, host) == ["claude_code", "codex", "reserved-gemini"]
            # neutral: not red, not amber, not 未登录
            chip = page.locator('#slotRows .slrow[data-host="a-1"] .chip.unreported')
            assert chip.evaluate("e => getComputedStyle(e).color") != page.locator("#slotRows .chip.bad").first.evaluate(
                "e => getComputedStyle(e).color")
            expect(page.locator("#slotRows .sgroup.unreported", has_text="未登录")).to_have_count(0)
            # the figures and the terminal list columns are the data's, the placeholder adds nothing
            expect(page.locator("#poolFacts .idle b")).to_have_text(str(idle))
            expect(page.locator("#poolFacts .held b")).to_have_text(str(held))
            expect(page.locator("#slotRows .slot")).to_have_count(sum(len(g["cells"]) for m in sl["machines"] for g in m["groups"]))
            expect(page.locator("#devHead > span")).to_have_count(3)
            expect(page.locator("#devHead")).not_to_contain_text("Gemini")
            # one per machine, also after the 4 s refresh
            page.wait_for_timeout(4600)
            expect(page.locator("#slotRows .sgroup.unreported")).to_have_count(2)
            expect(page.locator("#slotRows .sgroup")).to_have_count(6)
            # closed: the seats of every tool stand under its own name
            assert page.evaluate(IN_COLUMN) and max(page.evaluate(IN_COLUMN)) <= 1 and min(page.evaluate(IN_COLUMN)) >= 0
            # opened: Gemini under Claude Code, same left edge; side by side never
            open_rows(page)
            for width in (1440, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                page.wait_for_timeout(300)
                g = page.evaluate(GEOM, "a-1")
                assert g["reserved-gemini"][0] == g["claude_code"][0] and g["reserved-gemini"][1] > g["claude_code"][2], (width, g)
                assert g["codex"][0] == g["claude_code"][0] and g["codex"][1] > g["claude_code"][2], (width, g)
                over, bad = page.evaluate(FITS)
                assert over <= 0 and not bad, (width, over, bad)
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(300)
            g = page.evaluate(GEOM, "a-1")
            assert g["claude_code"][0] == g["reserved-gemini"][0] and g["claude_code"][2] < g["reserved-gemini"][1], g   # two columns fit
            over, bad = page.evaluate(FITS)
            assert over <= 0 and not bad, (390, over, bad)
            # the first screen still shows real cells at the user's 1280 x 560
            page.set_viewport_size({"width": 1280, "height": 560})
            page.wait_for_timeout(300)
            assert page.locator("#slotRows .slot").first.evaluate("e => e.getBoundingClientRect().bottom") < 560
            # The overview has no unreported placeholder, and links to the same rules.
            go(page, "overview")
            page.click("#ovMore > summary")
            expect(page.locator("#ovReserve")).to_be_visible(timeout=20000)
            expect(page.locator(".page[data-page=overview] .sgroup.unreported")).to_have_count(0)
            page.locator("#ovReserve").click()
            expect(page.locator("#slotRules[open] li")).to_have_count(4)
            assert not errors, errors
        finally:
            browser.close()


def setup_reported(s, c, monkeypatch):
    """g-1 Gemini runs one order; g-2 Gemini out of quota; g-3 Gemini set to 0 slots; g-4 Gemini not installed;
    g-5 offline; o-6 an older worker that reports no gemini at all. The personal Gemini workers belong to the
    synthetic owner (the only caller authorized to see them); o-6 is a shared worker."""
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_ACCOUNT_SLOTS", "10")
    auth = owner_auth(s, c)
    ok = {a: {"health": "ok"} for a in ALL3}
    ok["gemini"] = dict(GEM_OK)
    ws = {}
    for host in ("g-1", "g-2", "g-3", "g-4", "g-5"):
        ws[host] = add_personal_worker(c, auth, host)
    beat(c, *ws["g-1"], ok)
    beat(c, *ws["g-2"], ok | {"gemini": dict(GEM_OK, health="quota")})
    beat(c, *ws["g-3"], ok)
    for host in ("g-1", "g-2", "g-4", "g-5"):
        assert c.put(f"/v1/slots/{host}/gemini", headers=ADMIN, json={"slots": 5}).is_success
    assert c.put("/v1/slots/g-3/gemini", headers=ADMIN, json={"slots": 0}).is_success
    beat(c, *ws["g-4"], ok | {"gemini": dict(GEM_OK, health="missing")})
    beat(c, *ws["g-5"], ok)
    s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE host=?", s.now(-3600), "g-5")
    wo, to = add_worker(c, "o-6")
    beat(c, wo, to, {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}})
    wid, tok = ws["g-1"]
    t = c.post("/v1/tasks", headers=auth, json={"prompt": "示例", "adapter": "gemini", "pin_worker": wid,
                                               "project": "default"})
    assert t.is_success, t.text
    r = c.post("/w/lease?wait=0", headers=bearer(tok), json={"worker_id": wid})
    assert r.is_success and r.json()["task"]["id"] == t.json()["id"], r.text
    sl, idle, held = counts(c, auth)
    gem = {m["host"]: next((g for g in m["groups"] if g["adapter"] == "gemini"), None) for m in sl["machines"]}
    assert gem["g-1"]["running"] == 1 and gem["g-1"]["usable"]
    assert not gem["g-2"]["usable"] and gem["g-2"]["stop_label"] == "额度已用完"
    assert gem["g-3"]["slots"] == 0 and gem["g-3"]["usable"]
    assert not gem["g-4"]["installed"]
    assert not next(m for m in sl["machines"] if m["host"] == "g-5")["online"]
    assert gem["o-6"] is None
    return idle, held


def test_reported_gemini_states(runtime, monkeypatch):
    s, c = runtime
    idle, held = setup_reported(s, c, monkeypatch)
    auth = owner_auth(s, c)
    strip = {"on": False}

    def extra(r):
        """an older or partial report: the gemini group of g-2 (and its worker probe) carries no reason at all"""
        u = urlsplit(r.request.url)
        if r.request.method != "GET" or not strip["on"] or u.path not in ("/v1/slots", "/v1/workers"):
            return r.fallback()
        if u.path == "/v1/slots":
            data = c.get("/v1/slots", headers=auth).json()
            for m in data["machines"]:
                for g in m["groups"]:
                    if m["host"] == "g-2" and g["adapter"] == "gemini":
                        for k in ("stop_label", "health_label", "status_label", "recovery_label", "quota_recovery_at"):
                            g.pop(k, None)
                        for cell in g["cells"]:
                            cell.pop("why", None)
        else:
            data = c.get("/v1/workers", headers=auth).json()
            for w in data["workers"]:
                if w["host"] == "g-2":
                    for row in w.get("usage") or []:
                        if row.get("adapter") == "gemini":
                            for k in ("health", "health_label", "stop_label", "setup_hint", "stale", "blocked",
                                      "usable", "pct", "windows", "quota_recovery_at", "recovery_label"):
                                row.pop(k, None)
        r.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="zh-CN")
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", route(c, auth))
        page.route("**/v1/slots", extra)
        page.route("**/v1/workers", extra)
        page.goto("http://testserver/admin#devices")
        try:
            page.locator('#poolMode [data-view="map"]').click()   # 终端池 opens in the simple view
            expect(page.locator("#slotRows .slrow")).to_have_count(6, timeout=20000)

            def gem(host):
                return page.locator(f'#slotRows .slrow[data-host="{host}"] .sgroup[data-adapter="gemini"]')

            def check():
                for host in ("g-1", "g-2", "g-3", "g-4", "g-5"):
                    expect(gem(host)).to_have_count(1)
                    expect(page.locator(f'#slotRows .slrow[data-host="{host}"] .sgroup.unreported')).to_have_count(0)
                    assert page.evaluate(ORDER, host) == ["claude_code", "codex", "gemini"], host
                    expect(gem(host).locator(".gl > button")).to_have_text("编辑")   # the group's own action
                expect(page.locator('#slotRows .slrow[data-host="o-6"] .sgroup.unreported[data-reserved="gemini"]')).to_have_count(1)
                expect(page.locator("#slotRows .sgroup.unreported")).to_have_count(1)
                expect(page.locator("#slotRows .sgroup")).to_have_count(5 * 3 + 3)

            check()
            # 运行
            expect(gem("g-1")).to_have_class(re.compile(r"\bok\b"))
            expect(gem("g-1").locator(".gl")).to_contain_text("Gemini 1/5")
            expect(gem("g-1").locator(".slot.busy")).to_have_count(1)
            expect(gem("g-1").locator(".slot.idle")).to_have_count(4)
            # 额度用尽 (amber, its own wording)
            expect(gem("g-2")).to_have_class(re.compile(r"\bquota\b"))
            expect(gem("g-2").locator(".gl")).to_contain_text("额度已用完")
            expect(gem("g-2").locator(".slot.na.quota")).to_have_count(5)
            # 未启用: 0 slots, no cell, not 未安装
            expect(gem("g-3").locator(".gl .chip")).to_have_text("未启用 · 工位 0")
            expect(gem("g-3").locator(".gl")).to_contain_text("Gemini 0/0")
            expect(gem("g-3").locator(".slot")).to_have_count(0)
            # 未安装 / 离线
            expect(gem("g-4").locator(".gl .chip")).to_have_text("未接入")
            expect(gem("g-4")).to_have_class(re.compile(r"\bnone\b"))
            expect(gem("g-5")).to_have_class(re.compile(r"\boff\b"))
            expect(gem("g-5").locator(".gl .chip")).to_have_text("失联")      # it asked for work a moment ago
            expect(gem("g-5").locator(".gl .chip")).to_have_attribute("title", "工位程序失联")
            # the figures as the data says (real gemini cells counted once, the placeholder never)
            expect(page.locator("#poolFacts .idle b")).to_have_text(str(idle))
            expect(page.locator("#poolFacts .held b")).to_have_text(str(held))
            expect(page.locator("#poolFacts .offline")).to_contain_text("1")
            # the terminal list: the executor columns and the detail blocks in the same order
            expect(page.locator("#devHead > span")).to_have_count(4)
            heads = page.locator("#devHead > span").all_inner_texts()
            assert [h for h in heads if h in ("Claude Code", "Codex", "Gemini")] == ["Claude Code", "Codex", "Gemini"], heads
            page.locator('#slotRows .dev:has-text("g-2") > .r').click()
            page.locator('#slotRows .dev.open [data-tab="quota"]').click()
            blocks = page.locator("#slotRows .dev.open .dd .exs > .ex")
            expect(blocks).to_have_count(3)
            names = [t.split()[0] for t in blocks.all_inner_texts()]
            assert names[:2] == ["Claude", "Codex"] and names[2].startswith("Gemini"), names

            # refreshed twice: nothing drawn twice, the opened row stays open
            page.wait_for_timeout(8600)
            check()
            expect(page.locator("#slotRows .dev.open")).to_have_count(1)

            # no reason in the data: grey 原因未知, never 未登录, never red
            strip["on"] = True
            page.wait_for_timeout(4600)
            expect(gem("g-2")).to_have_class(re.compile(r"\bunknown\b"))
            expect(gem("g-2").locator(".gl .chip")).to_have_text("原因未知")
            expect(gem("g-2")).not_to_contain_text("未登录")
            expect(gem("g-2").locator(".chip.bad, .slot.bad")).to_have_count(0)
            check()

            assert page.evaluate(IN_COLUMN) and max(page.evaluate(IN_COLUMN)) <= 1 and min(page.evaluate(IN_COLUMN)) >= 0
            open_rows(page)
            for width, height in ((1440, 900), (1280, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(300)
                over, bad = page.evaluate(FITS)
                assert over <= 0 and not bad, (width, over, bad)
                g = page.evaluate(GEOM, "g-1")
                assert g["gemini"][0] == g["claude_code"][0] and g["gemini"][1] > g["claude_code"][2], (width, g)
            assert not errors, errors
        finally:
            browser.close()


def test_visibility_two_states_and_alignment(runtime, monkeypatch):
    """Every authorized project member sees the shared station and the same reservation capacity."""
    s, c = runtime
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_ACCOUNT_SLOTS", "10")
    owner = owner_auth(s, c)
    other = login(s, c, "admin", [])          # another site admin, not the owner of p-1
    ok = {a: {"health": "ok"} for a in ALL3}
    ok["gemini"] = dict(GEM_OK)
    wp, tp = add_personal_worker(c, owner, "p-1")
    beat(c, wp, tp, ok)
    ws, ts = add_worker(c, "s-2")
    beat(c, ws, ts, {a: ok[a] for a in ("claude_code", "codex")})
    assert c.put("/v1/slots/p-1/gemini", headers=ADMIN, json={"slots": 5}).is_success

    # Shared slots enter project reserves, with hardware limits independent of the subscription.
    seen_owner = c.get("/v1/slots", headers=owner).json()
    seen_other = c.get("/v1/slots", headers=other).json()
    mo = next(m for m in seen_owner["machines"] if m["host"] == "p-1")
    mx = next(m for m in seen_other["machines"] if m["host"] == "p-1")
    assert next(g for g in mo["groups"] if g["adapter"] == "gemini")["slots"] == 5
    assert next(g for g in mx["groups"] if g["adapter"] == "gemini")["slots"] == 5
    assert mo["slot_total"] == 15 and mo["heavy_slot_total"] == 10
    assert seen_owner["total"] == seen_owner["reserved_total"] == 25
    assert seen_other["total"] == seen_other["reserved_total"] == 25

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            # state 1: the authorized owner sees the real personal Gemini group, aligned under Claude Code
            page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="zh-CN")
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", route(c, owner))
            page.goto("http://testserver/admin#devices")
            try:
                page.locator('#poolMode [data-view="map"]').click()   # 终端池 opens in the simple view
                expect(page.locator("#slotRows .slrow")).to_have_count(2, timeout=20000)
                row = page.locator('#slotRows .slrow[data-host="p-1"]')
                expect(row.locator('.sgroup[data-adapter="gemini"]')).to_have_count(1)
                expect(row.locator('.sgroup[data-adapter="gemini"] .gemInfo')).to_have_count(1)
                expect(row.locator(".sgroup.unreported")).to_have_count(0)
                assert page.evaluate(ORDER, "p-1") == ["claude_code", "codex", "gemini"]
                expect(page.locator('#slotRows .slrow[data-host="s-2"] .sgroup.unreported[data-reserved="gemini"]')).to_have_count(1)
                open_rows(page)
                for width in (1440, 1280):
                    page.set_viewport_size({"width": width, "height": 900})
                    page.wait_for_timeout(250)
                    g = page.evaluate(GEOM, "p-1")
                    assert g["gemini"][0] == g["claude_code"][0] and g["gemini"][1] > g["claude_code"][2], (width, g)
                    assert g["codex"][0] == g["claude_code"][0] and g["codex"][1] > g["claude_code"][2], (width, g)
                    over, bad = page.evaluate(FITS)
                    assert over <= 0 and not bad, (width, over, bad)
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(250)
                g = page.evaluate(GEOM, "p-1")
                assert g["claude_code"][0] == g["gemini"][0] and g["claude_code"][2] < g["gemini"][1], g
                assert not errors, errors
            finally:
                page.close()
            # Another member sees the same station on p-1. The placeholder is for s-2 only.
            page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="zh-CN")
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", route(c, other))
            page.goto("http://testserver/admin#devices")
            try:
                page.locator('#poolMode [data-view="map"]').click()   # 终端池 opens in the simple view
                expect(page.locator("#slotRows .slrow")).to_have_count(2, timeout=20000)
                expect(page.locator('#slotRows .slrow[data-host="p-1"] .sgroup[data-adapter="gemini"]')).to_have_count(1)
                expect(page.locator('#slotRows .slrow[data-host="s-2"] .sgroup.unreported[data-reserved="gemini"]')).to_have_count(1)
                expect(page.locator("#slotRows .slot")).to_have_count(25)
                expect(page.locator("#poolFacts .idle b")).to_have_text("25")
                open_rows(page)
                for width in (1440, 1280):
                    page.set_viewport_size({"width": width, "height": 900})
                    page.wait_for_timeout(250)
                    g = page.evaluate(GEOM, "p-1")
                    assert g["gemini"][0] == g["claude_code"][0] and g["gemini"][1] > g["claude_code"][2], (width, g)
                    assert g["codex"][0] == g["claude_code"][0] and g["codex"][1] > g["claude_code"][2], (width, g)
                    over, bad = page.evaluate(FITS)
                    assert over <= 0 and not bad, (width, over, bad)
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(250)
                g = page.evaluate(GEOM, "p-1")
                assert g["claude_code"][0] == g["gemini"][0] and g["claude_code"][2] < g["gemini"][1], g
                assert not errors, errors
            finally:
                page.close()
        finally:
            browser.close()
