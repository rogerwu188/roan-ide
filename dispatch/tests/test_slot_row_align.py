"""SLOT-ALIGN: the executor groups of one 工位图 row line up (display only, measured in a real browser).

Reported: two groups side by side at about 225 CSS px each, 「Claude Code 2/6 在跑 · 空闲 4/6 · 改」 next to
「Codex 1/6 在跑 · 空闲 5/6 · 改」; the longer Claude Code line wrapped its 空闲 and pushed its cells about 19 px lower.

- a closed machine: the cells of its tools stand side by side under the tool's name, the middles of the blocks
  differ by at most 1 CSS px; an opened one has a line per tool with shared column tracks,
  also with a long quota line, a 未上报 or a reported Gemini, and after the 4 s refresh
- groups side by side: the first cells' top edges differ by at most 1 CSS px (one shared row track for the heads),
  also with a dated quota reset and the next subscription, a 未上报 or a reported Gemini, and after the 4 s refresh
- groups stacked in one column (Gemini under Claude Code, every group on a phone): the names, the counts and the
  first cells share their left edge; cells keep one size and one spacing
- nothing is cut: the name, count, state, recovery time, 空闲 and the 改 button stay whole and inside the group;
  no button covers a text
- 概览 reuses the cells: the first cells of its groups on one line share their top edge too; nothing added there
- no JS measures and writes back a layout; no pixel offset is written in to make up a difference

Synthetic only: throwaway scheduler (temp DB) in this process, example.org accounts, made-up hosts, every other
host aborted (the same helpers as test_slot_quota_label). ALIGN_REPORT=<dir> also writes the measured numbers
and screenshots there."""
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from test_devices2_layout import open_rows
from test_slot_quota_label import add_worker, beat, bearer, go, open_page, windows
from page_source import chinese

HTML = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))
ALL3 = ("claude_code", "codex", "gemini")
WIDTHS = (1440, 1280, 1100, 1024, 900, 820, 390)
TOL = 1

MEASURE = """() => {
  const R = (e) => { if (!e) return null; const r = e.getBoundingClientRect(); return {l: r.left, t: r.top, r: r.right, b: r.bottom, w: r.width, h: r.height}; };
  const cut = (e) => e && (e.scrollWidth > e.clientWidth + 1 || e.scrollHeight > e.clientHeight + 1);
  return [...document.querySelectorAll('#slotRows .slrow')].map(row => ({host: row.dataset.host,
    groups: [...row.querySelectorAll('.sgroups > .sgroup')].map(g => {
      const slots = [...g.querySelectorAll('.cells > .slot')];
      const texts = [...g.querySelectorAll('.gl > :is(.gn, .gc, .chip, .gf)')].filter(e => e.offsetParent);
      return {a: g.dataset.adapter || 'reserved-' + g.dataset.reserved, box: R(g), gn: R(g.querySelector('.gn')),
              gc: R(g.querySelector('.gc')), chip: R(g.querySelector('.chip')), gf: R(g.querySelector('.gf')),
              btn: R(g.querySelector('.gl > button')), slots: slots.slice(0, 8).map(R), n: slots.length,
              cut: texts.filter(cut).map(e => e.className + ':' + e.textContent),
              texts: texts.map(R), text: g.querySelector('.gl').textContent};
    })}));
}"""
OVERVIEW = """() => [...document.querySelectorAll('#ovMachines .ovMach')].map(m => ({host: m.dataset.host,
  groups: [...m.querySelectorAll('.gs > .g')].map(g => { const s = g.querySelector('.slot'), r = g.getBoundingClientRect();
    return {a: g.querySelector('small').textContent, top: Math.round(r.top), left: r.left, slot: s && s.getBoundingClientRect().top,
            label: g.querySelector('small').scrollWidth > g.querySelector('small').clientWidth + 1}; })}))"""


def inside(a, b):
    return a["l"] >= b["l"] - TOL and a["r"] <= b["r"] + TOL and a["t"] >= b["t"] - TOL and a["b"] <= b["b"] + TOL


def overlap(a, b):
    return min(a["r"], b["r"]) - max(a["l"], b["l"]) > TOL and min(a["b"], b["b"]) - max(a["t"], b["t"]) > TOL


def check_rows(rows, width, vw):
    """-> the measured differences; asserts every rule of the module doc"""
    out = {"width": width, "rows": {}}
    for row in rows:
        gs = row["groups"]
        lines = {}                      # groups side by side share the top of their box (one grid row)
        for g in gs:
            lines.setdefault(round(g["box"]["t"]), []).append(g)
        cols = {}
        for g in gs:
            cols.setdefault(round(g["box"]["l"]), []).append(g)
        side = [max(x["slots"][0]["t"] for x in line if x["slots"]) - min(x["slots"][0]["t"] for x in line if x["slots"])
                for line in lines.values() if sum(bool(x["slots"]) for x in line) > 1]
        heads = [max(x["gn"]["t"] for x in line) - min(x["gn"]["t"] for x in line) for line in lines.values() if len(line) > 1]
        left = [max(max(x[k]["l"] for x in col if x[k]) - min(x[k]["l"] for x in col if x[k]) for k in ("gn", "gc"))
                for col in cols.values() if len(col) > 1]
        left += [max(x["slots"][0]["l"] for x in col if x["slots"]) - min(x["slots"][0]["l"] for x in col if x["slots"])
                 for col in cols.values() if sum(bool(x["slots"]) for x in col) > 1]
        sizes = {(round(s["w"], 1), round(s["h"], 1)) for g in gs for s in g["slots"]}
        steps = {round(g["slots"][i + 1]["l"] - g["slots"][i]["l"], 1) for g in gs for i in range(len(g["slots"]) - 1)
                 if abs(g["slots"][i + 1]["t"] - g["slots"][i]["t"]) < TOL}
        out["rows"][row["host"]] = {"side_by_side_top_diff": max(side, default=0), "head_top_diff": max(heads, default=0),
                                    "column_left_diff": max(left, default=0), "cell_sizes": sorted(sizes), "cell_steps": sorted(steps),
                                    "lines": [[x["a"] for x in line] for line in lines.values()],
                                    "group_widths": sorted({round(g["box"]["w"]) for g in gs})}
        where = (width, row["host"], out["rows"][row["host"]])
        assert max(side, default=0) <= TOL and max(heads, default=0) <= TOL and max(left, default=0) <= TOL, where
        assert len(sizes) <= 1 and len(steps) <= 1, where
        for g in gs:
            assert not g["cut"], (width, row["host"], g["a"], g["cut"])
            assert all(inside(t, g["box"]) for t in g["texts"]), (width, row["host"], g["a"], g["text"])
            assert all(s["r"] <= vw + TOL for s in g["slots"]), (width, row["host"], g["a"])
            if g["btn"]:
                assert inside(g["btn"], g["box"]) and g["btn"]["w"] > 0, (width, row["host"], g["a"])
                assert not any(overlap(g["btn"], t) for t in g["texts"]), (width, row["host"], g["a"], g["text"])
    return out


GEM_OK = dict(health="ok", account_type="subscription", active_model="gemini-test", exec_mode="cli")


def add_personal_worker(c, auth, host, adapters=ALL3):
    """A worker the synthetic admin session enrolled themselves with the personal Gemini feature (synthetic)."""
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


def setup(s, c, auth, monkeypatch):
    """s-6: the screenshot: 6 slots each, Claude Code 2 running, Codex 1 (no gemini reported);
    q-7: Claude Code out of quota with a recovery time, personal Gemini reported to its own authorized owner;
    g-8: all three running; o-9: an older worker with Claude Code and Codex only"""
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_ACCOUNT_SLOTS", "10")
    ws = {"s-6": add_worker(c, "s-6", slot_aware=True), "q-7": add_personal_worker(c, auth, "q-7"),
          "g-8": add_personal_worker(c, auth, "g-8"), "o-9": add_worker(c, "o-9")}
    ok = {a: {"health": "ok"} for a in ALL3}
    ok["gemini"] = dict(GEM_OK)
    beat(c, *ws["s-6"], {a: ok[a] for a in ("claude_code", "codex")})
    # Always exercise the longer cross-day label, regardless of when the test runs.
    later = int(datetime(2099, 12, 23, 19, tzinfo=timezone.utc).timestamp())
    beat(c, *ws["q-7"], ok | windows(later - 3600, later))
    beat(c, *ws["g-8"], ok)
    beat(c, *ws["o-9"], {a: ok[a] for a in ("claude_code", "codex")})
    for host in ("s-6", "q-7", "g-8"):
        for a in ("claude_code", "codex"):
            assert c.put(f"/v1/slots/{host}/{a}", headers=ADMIN, json={"slots": 6}).is_success
    for host, adapters in (("s-6", ("claude_code", "claude_code", "codex")), ("g-8", ("claude_code", "codex", "gemini"))):
        wid, tok = ws[host]
        for a in adapters:
            t = c.post("/v1/tasks", headers=auth, json={"prompt": "示例", "adapter": a, "pin_worker": wid,
                                                        "project": "default"})
            assert t.is_success, t.text
            r = c.post("/w/lease?wait=0", headers=bearer(tok), json={"worker_id": wid})
            assert r.is_success and r.json()["task"]["id"] == t.json()["id"], r.text
    sl = {m["host"]: {g["adapter"]: g for g in m["groups"]} for m in c.get("/v1/slots", headers=auth).json()["machines"]}
    assert (sl["s-6"]["claude_code"]["running"], sl["s-6"]["claude_code"]["slots"], sl["s-6"]["claude_code"]["free"]) == (2, 6, 4)
    assert (sl["s-6"]["codex"]["running"], sl["s-6"]["codex"]["free"]) == (1, 5) and "gemini" not in sl["s-6"]
    assert [sl["s-6"][a]["available"] for a in ("claude_code", "codex")] == [4, 5]
    assert sl["q-7"]["claude_code"]["stop_label"] == "额度已用完"
    assert sl["q-7"]["claude_code"]["recovery_label"] == "5 小时额度已满，12 月 23 日 19:00 UTC 恢复，先用 GPT 订阅"
    assert sl["q-7"]["gemini"]["installed"] and "gemini" not in sl["o-9"]
    return sl


def test_markup():
    css = HTML.split("/* example-change 终端池", 1)[1].split("#guide {", 1)[0]
    # one grid: every tool of a machine is a line of it, its name, state, cells and counts share the column tracks
    assert re.search(r"#devCard \.dev\.open \.sgroup \{[^}]*grid-template-columns: subgrid", css)
    assert not re.search(r"margin-top:\s*-?\d+px", css) and not re.findall(r"font-size:\s*\d+px", css) and "box-shadow" not in css
    js = HTML.split("function slotGroups(", 1)[1].split("let TRUST_NOTE", 1)[0] + HTML.split("function renderSlots(", 1)[1].split("\n  }\n", 1)[0]
    assert "getBoundingClientRect" not in js and "offsetHeight" not in js and ".style.height" not in js
    assert "ResizeObserver" not in js and "MutationObserver" not in js


def test_rows_align(runtime, monkeypatch):
    s, c = runtime
    auth = login(s, c, "admin", [])
    sl = setup(s, c, auth, monkeypatch)
    report = Path(os.environ["ALIGN_REPORT"]) if os.environ.get("ALIGN_REPORT") else None
    if report:
        report.mkdir(parents=True, exist_ok=True)
    results = []
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, "devices", locale="zh-CN")
        try:
            page.locator('#poolMode [data-view="map"]').click()
            expect(page.locator("#slotRows .slrow")).to_have_count(4, timeout=20000)
            s6 = page.locator('#slotRows .slrow[data-host="s-6"]')
            expect(s6.locator('.sgroup[data-adapter="claude_code"] .gl')).to_contain_text("Claude Code 2/6")
            expect(s6.locator('.sgroup[data-adapter="claude_code"] .gf')).to_have_text("空闲 4/6")
            expect(s6.locator('.sgroup[data-adapter="codex"] .gf')).to_have_text("空闲 5/6")
            expect(s6.locator('.sgroup.unreported[data-reserved="gemini"]')).to_have_count(1)
            q7 = page.locator('#slotRows .slrow[data-host="q-7"] .sgroup[data-adapter="claude_code"] .chip')
            expect(page.locator('#slotRows .slrow[data-host="g-8"] .sgroup[data-adapter="gemini"] .slot.busy')).to_have_count(1)
            for width in WIDTHS[:-1]:            # closed: one line, the cells of the tools share their middle (one may fold)
                page.set_viewport_size({"width": width, "height": 900})
                page.wait_for_timeout(250)
                tops = page.evaluate("""() => [...document.querySelectorAll('#slotRows .slrow')].map(row =>
                    [...row.querySelectorAll('.sgroup > .cells')].filter(e => e.offsetParent)
                      .map(e => (r => (r.top + r.bottom) / 2)(e.getBoundingClientRect())))""")
                assert len(tops) == 4 and all(len(t) > 1 or i for i, t in enumerate(tops)), (width, tops)
                if width > 900:
                    assert all(max(t) - min(t) <= TOL for t in tops if t), (width, tops)
            page.set_viewport_size({"width": 1440, "height": 900})
            open_rows(page)
            for phase in ("first", "refreshed"):
                if phase == "refreshed":
                    page.set_viewport_size({"width": 1280, "height": 900})
                    refresh = page.wait_for_event("response", lambda r: r.url.split("?")[0].endswith("/v1/slots"))
                    assert refresh.ok
                    expect(page.locator("#slotRows .sgroup")).to_have_count(12)
                expect(q7).to_have_text(sl["q-7"]["claude_code"]["recovery_label"])
                for width in WIDTHS:
                    page.set_viewport_size({"width": width, "height": 900})
                    page.wait_for_timeout(250)
                    assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0, width
                    out = check_rows(page.evaluate(MEASURE), width, width)
                    out["phase"] = phase
                    results.append(out)
                    if report and phase == "first":
                        page.locator('#slotRows .slrow[data-host="s-6"]').screenshot(path=str(report / f"devices-{width}-s-6.png"))
                        page.locator('#slotRows .slrow[data-host="q-7"]').screenshot(path=str(report / f"devices-{width}-q-7.png"))
            # each tool has a line of its own at every width, so a long state never pushes the cells beside it
            assert all(len(line) == 1 for r in results for row in r["rows"].values() for line in row["lines"]), results
            # 概览: the cells of the groups on one line share their top; nothing new there
            for width in (1440, 1280, 900, 390):
                page.set_viewport_size({"width": width, "height": 900})
                go(page, "overview")
                expect(page.locator("#ovMachines .ovMach")).to_have_count(4, timeout=20000)
                for m in page.evaluate(OVERVIEW):
                    lines = {}
                    for g in m["groups"]:
                        lines.setdefault(g["top"], []).append(g)
                    diff = max([max(x["slot"] for x in v) - min(x["slot"] for x in v) for v in lines.values() if len(v) > 1], default=0)
                    results.append({"overview": width, "host": m["host"], "side_by_side_top_diff": diff})
                    assert diff <= TOL, (width, m)
                    assert not any(g["label"] for g in m["groups"]), (width, m)
                expect(page.locator("#ovMachines .sgroup.unreported")).to_have_count(0)
                expect(page.locator("#ovMachines button:not(.slot)")).to_have_count(0)
                if report:
                    page.locator("#ovMachines").screenshot(path=str(report / f"overview-{width}.png"))
            assert not errors, errors
        finally:
            browser.close()
    if report:
        (report / "measure.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
