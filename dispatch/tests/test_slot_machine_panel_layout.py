"""SLOT-PANEL-LAYOUT: the machine column of the 终端池 工位图 stays readable on a 1280-wide admin window.

Reported: at 1280 CSS px (about 588 px tall), the device column is about 330 px; a machine named MacBook Air with
「内存余 1.5 GB · 磁盘余 2047 MiB · 磁盘紧张」, 「累计 586 单 · 2.4B token」, 「上次清理 11:34 · 释放 0.04 GiB ·
剩余 11.86 GiB」「已通知，等待机器执行」「详情」「立即清理」 all at once. The 累计 line was squeezed to one letter per
line, 详情 overlapped, and one machine took the whole screen.

The 工位图 is drawn by the real page (server/static/admin.html) against a throwaway scheduler (temp DB) in this
process, with synthetic example.org accounts, made-up hosts, and every other host aborted — the full card, not a
fragment. Checked at 1280x588, 1440x900, 1024x588, 900x588 (narrow desktop), 820x588 and 390x844:

- 统计 (累计 …) and 清理 (上次清理 … / 详情 / 立即清理) are each in a block of their own under the executor
  groups of the opened machine, side by side on a wide page only; neither is squeezed into a narrow column
- no text is stacked one character per line (逐字竖排); no text is clipped (scrollWidth/scrollHeight)
- no horizontal overflow of the page, the card or the row; no overlapping blocks in the machine panel
- one machine row stays compact (well under the 588 px viewport) with its details closed
- 清理 waiting (a previous report plus 已通知，等待机器执行), done (report only) and no record; a long 累计 line
- 详情 opens, its table stays inside the panel, and it stays open through the 4 s auto refresh; 项目明细 too
- 立即清理, 改 and 设置 are clickable (hit-test at their centre, at least 24 px), open their dialog, and 立即清理
  turns the machine into 已通知，等待机器执行; the machine's cleanup report then arrives and replaces it
- 工位 icons stay aligned (first cells of side-by-side groups share their top edge, same size and step) and the
  Gemini placeholder stays on every machine without a reported Gemini
- a member (non-admin) still cannot open the 终端池: the page falls back to 工作台 and the server refuses 立即清理 / 改
- no JS measures and writes back a layout; no px font size is added

Synthetic only: nothing real is read or changed. SLOT_PANEL_REPORT=<dir> also writes screenshots and measure.json.
Run alone: pytest tests/test_slot_machine_panel_layout.py -q
"""
import calendar
import json
import os
import re
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from test_slot_queue import fixed_time  # noqa: F401  keep the sample machines online during viewport checks
from test_devices2_layout import open_rows
from test_slot_quota_label import add_worker, beat, bearer, open_page
from page_source import chinese

HTML = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))
WIDTHS = ((1440, 900), (1280, 588), (1024, 588), (900, 588), (820, 588), (390, 844), (360, 844))
TOL = 1
GB = 1 << 30
MB = 1 << 20

# The report time is 11:34 UTC, independent of the test runner's time zone.
AT = calendar.timegm((2026, 12, 19, 11, 34, 0))

# a cleanup report as the worker sends it: 0.04 GiB freed, 11.86 GiB free, with reasons, notes, a breakdown and cache steps
CLEANUP_DONE = {
    "at": AT, "removed": 3, "freed_bytes": int(0.04 * GB), "free_bytes": int(11.86 * GB),
    "reasons": {"orphan_retry": 2, "session_latest": 1, "running": 1},
    "notes": [{"code": "push_failed", "detail": "示例仓库 example-org/demo 推送失败：远端不可用"}],
    "finished_dirs": {"removed": 2, "freed_bytes": int(0.02 * GB), "kept": 2,
                      "kept_reasons": {"continuable": 1, "outputs_pending": 1}},
    "breakdown": [{"name": "Docker 数据", "bytes": int(6.4 * GB), "cleanable": False},
                  {"name": "uv 缓存", "bytes": int(2.1 * GB), "cleanable": True},
                  {"name": "任务目录", "bytes": int(1.2 * GB), "cleanable": True}],
    "cache_steps": [{"name": "uv 缓存", "removed": 2, "freed_bytes": int(0.03 * GB), "note": "超过 14 天"},
                    {"name": "npm 缓存", "removed": 1, "freed_bytes": int(0.01 * GB)}],
}


def seed_usage(s, host, wid, adapter, tasks, tokens):
    """586 orders and 2.4B tokens on one machine, as /v1/stats sums them (task rows + project_tokens)."""
    s.db.add_project_tokens("default", host, adapter, tokens)
    stamp = "2026-12-19T03:00:00.000000Z"
    for i in range(tasks):
        s.db.run("""INSERT INTO tasks(id,title,prompt,adapter,status,worker_id,created_by,created_at,finished_at,
                                     kind,project) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                 f"{host}-{adapter}-{i:04d}", "示例任务", "示例", adapter, "succeeded", wid, "admin@example.org",
                 stamp, stamp, "run", "default")


def setup(s, c):
    """mac-air: MacBook Air, 1.5 GB memory, 2047 MiB disk (磁盘紧张), 586 orders / 2.4B tokens, a cleanup report
    and an admin's 立即清理 still waiting; mbp-2: a finished cleanup, no pending request; bare-3: no cleanup
    record at all. None reports Gemini, so every row keeps its Gemini placeholder."""
    wa, ta = add_worker(c, "mac-air")
    wb, tb = add_worker(c, "mbp-2")
    wc, tc = add_worker(c, "bare-3")
    assert c.patch("/v1/machines/mac-air", headers=ADMIN, json={"num": 1}).is_success
    assert c.patch("/v1/machines/mbp-2", headers=ADMIN, json={"num": 2}).is_success
    assert c.patch("/v1/machines/bare-3", headers=ADMIN, json={"num": 3}).is_success
    ok = {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}}
    beat(c, wa, ta, ok)
    beat(c, wb, tb, ok)
    beat(c, wc, tc, ok)
    machine_a = {"name": "MacBook Air", "model": "MacBookAir10,1", "os": "macos",
                 "mem_avail_mb": 1536, "mem_total_mb": 8192,
                 "disk_free_mb": 2047, "disk_total_mb": 245760}
    r = c.post("/w/heartbeat", headers=bearer(ta), json={"worker_id": wa, "machine": machine_a,
                                                         "slot_cap": None, "slot_cap_hint": 2,
                                                         "cleanup": CLEANUP_DONE})
    assert r.is_success, r.text
    r = c.post("/w/heartbeat", headers=bearer(tb), json={"worker_id": wb, "cleanup": {
        **CLEANUP_DONE, "removed": 1, "freed_bytes": int(0.01 * GB), "free_bytes": int(22.5 * GB)}})
    assert r.is_success, r.text
    r = c.post("/w/heartbeat", headers=bearer(tc), json={"worker_id": wc, "machine": {
        "name": "Office Mini", "model": "Macmini9,1", "os": "macos",
        "mem_avail_mb": 6144, "mem_total_mb": 16384, "disk_free_mb": 120000, "disk_total_mb": 500000}})
    assert r.is_success, r.text
    for host in ("mac-air", "mbp-2", "bare-3"):
        for a in ("claude_code", "codex"):
            assert c.put(f"/v1/slots/{host}/{a}", headers=ADMIN, json={"slots": 5}).is_success
    # Hundreds of separate disk commits can outlast the simulated workers' heartbeat TTL.
    with s.db.conn.transaction():
        seed_usage(s, "mac-air", wa, "claude_code", 500, 2_100_000_000)
        seed_usage(s, "mac-air", wa, "codex", 86, 300_000_000)
        seed_usage(s, "mbp-2", wb, "claude_code", 12, 48_000_000)
    # the admin already asked mac-air to clean up: its report is not back yet
    asked = c.post("/v1/machines/mac-air/cleanup", headers=ADMIN)
    assert asked.is_success, asked.text
    sl = c.get("/v1/slots", headers=ADMIN).json()
    by = {m["host"]: m for m in sl["machines"]}
    assert by["mac-air"]["machine"]["cleanup"]["removed"] == 3
    assert by["mac-air"]["machine"]["cleanup_request"]["requested_at"]
    assert "cleanup_request" not in by["mbp-2"]["machine"] and by["mbp-2"]["machine"]["cleanup"]
    assert "cleanup" not in by["bare-3"]["machine"]
    assert by["mac-air"]["machine"]["resource_warn"] == ["disk"]
    return asked.json(), (wa, ta)


# Everything measured on the real rendered card.
MEASURE = r"""() => {
  const TOL = 1;
  const R = (e) => { const r = e.getBoundingClientRect(); return {l:r.left, t:r.top, r:r.right, b:r.bottom, w:r.width, h:r.height}; };
  const inClosed = (e) => { const d = e.closest('details'); return !!d && !d.open && !e.closest('summary'); };
  const shown = (e) => !!e && !inClosed(e) && e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
  const clipped = (e) => e.scrollWidth > e.clientWidth + 1 || e.scrollHeight > e.clientHeight + 1;
  const overlap = (a, b) => Math.min(a.r, b.r) - Math.max(a.l, b.l) > TOL && Math.min(a.b, b.b) - Math.max(a.t, b.t) > TOL;
  const inside = (a, b) => a.l >= b.l - TOL && a.r <= b.r + TOL && a.t >= b.t - TOL && a.b <= b.b + TOL;
  // text stacked one character per line: every line of a text node holds a single non-space character
  const vertical = (root) => {
    const out = [];
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let n;
    while ((n = walker.nextNode())) {
      const text = n.nodeValue || "";
      if (!text.trim() || text.trim().length < 2) continue;
      const el = n.parentElement;
      if (!shown(el)) continue;
      const lines = new Map(); let chars = 0;
      for (let i = 0; i < text.length; i++) {
        if (/\s/.test(text[i])) continue;
        const range = document.createRange(); range.setStart(n, i); range.setEnd(n, i + 1);
        const r = range.getBoundingClientRect();
        if (!r.width && !r.height) continue;
        chars++;
        const key = Math.round(r.top / 2);
        lines.set(key, (lines.get(key) || 0) + 1);
      }
      if (lines.size >= 2 && Math.max(...lines.values()) === 1)
        out.push({text: text.trim().slice(0, 48), lines: lines.size, cls: (el.className || el.tagName)});
    }
    return out;
  };
  const controls = (root, box) => [...root.querySelectorAll("button, summary")].filter(shown).map((e) => {
    const r = R(e), cx = (r.l + r.r) / 2, cy = (r.t + r.b) / 2;
    let clip = {l: 0, t: 0, r: innerWidth, b: innerHeight};
    for (let a = e.parentElement; a; a = a.parentElement) {
      const cs = getComputedStyle(a);
      if (/(auto|scroll|hidden|clip)/.test(cs.overflowX + cs.overflowY)) {
        const ar = R(a);
        clip = {l: Math.max(clip.l, ar.l), t: Math.max(clip.t, ar.t), r: Math.min(clip.r, ar.r), b: Math.min(clip.b, ar.b)};
      }
    }
    const onScreen = cx >= clip.l && cx <= clip.r && cy >= clip.t && cy <= clip.b;
    const hit = onScreen ? document.elementFromPoint(cx, cy) : null;
    const closedDrawer = !!hit && !!hit.closest && !!hit.closest("#detail:not(.on), dialog:not([open])");   // off the page
    return {tag: e.tagName, text: (e.textContent || "").trim().slice(0, 24), rect: r, disabled: !!e.disabled,
            inBox: inside(r, box), onScreen, closedDrawer,
            hit: !onScreen || closedDrawer || (!!hit && (hit === e || e.contains(hit) || hit.contains(e))),
            hitEl: hit ? (hit.tagName + "." + (hit.className || "")) : null,
            big: r.h >= 23.5 && r.w >= 23.5};
  });
  const page = {vw: innerWidth, docW: document.documentElement.scrollWidth, docH: document.documentElement.scrollHeight};
  const rows = [...document.querySelectorAll("#slotRows .dev")].map((row) => {
    const rb = R(row), panel = row.querySelector(".machinePanel"), pb = R(panel), dd = R(row.querySelector(":scope > .dd"));
    const kids = [...panel.children].filter(shown);
    const blocks = kids.map((e) => ({cls: e.className, rect: R(e)}));
    const overlaps = [];
    for (let i = 0; i < kids.length; i++) for (let j = i + 1; j < kids.length; j++)
      if (overlap(R(kids[i]), R(kids[j]))) overlaps.push([kids[i].className, kids[j].className]);
    const sub = (sel) => { const e = row.querySelector(sel); if (!shown(e)) return null;
      const cs = [...e.children].filter(shown);
      return {rect: R(e), kids: cs.map((c) => ({cls: c.className || c.tagName, rect: R(c)})),
              overlaps: cs.flatMap((a, i) => cs.slice(i + 1).filter((b) => overlap(R(a), R(b))).map((b) => [a.className || a.tagName, b.className || b.tagName])),
              clipped: cs.filter(clipped).map((c) => c.className || c.tagName)}; };
    const usage = sub(".machineUsage"), care = sub(".machineCare"), head = sub(".machineHead"),
          metrics = sub(".machineMetrics"), clean = sub(".machineCare .clean"), details = sub(".machineCare details");
    // every rendered element inside the row stays inside the row (no horizontal overflow)
    const outside = [...row.querySelectorAll("*")].filter(shown).filter((e) => { const r = R(e);
      return r.w > 0 && r.h > 0 && (r.r > rb.r + TOL || r.l < rb.l - TOL); }).map((e) => (e.className || e.tagName) + ":" + (e.textContent || "").trim().slice(0, 20));
    const clips = [...row.querySelectorAll("*")].filter((e) => shown(e) && !e.matches(".dotSep")).filter(clipped).map((e) => (e.className || e.tagName) + ":" + (e.textContent || "").trim().slice(0, 24));
    const groups = [...row.querySelectorAll(".sgroups > .sgroup")].map((g) => {
      const slots = [...g.querySelectorAll(".cells > .slot")];
      return {a: g.dataset.adapter || ("reserved-" + g.dataset.reserved), unreported: g.classList.contains("unreported"),
              box: R(g), first: slots[0] ? R(slots[0]) : null, n: slots.length,
              sizes: slots.map((s) => { const r = R(s); return Math.round(r.w * 10) / 10 + "x" + Math.round(r.h * 10) / 10; }),
              cut: [...g.querySelectorAll(".gl > :is(.gn, .gc, .chip, .gf)")].filter(shown).filter(clipped).map((e) => e.className)};
    });
    const b = (sel) => { const e = row.querySelector(sel); return shown(e) ? R(e) : null; };
    return {host: row.querySelector(".slrow").dataset.host, row: rb, panel: pb, below: dd, blocks, overlaps,
            head, metrics, usage, care, clean, details,
            usageText: (usage ? row.querySelector(".machineUsage").textContent : ""),
            careText: (care ? row.querySelector(".machineCare").textContent : ""),
            summary: b(".machineCare > span"), cumulative: b(".machineUsage > b"),
            outside, clips, vertical: vertical(row), controls: controls(row, rb), groups,
            detailsOpen: !!row.querySelector(".machineCare details[open]"),
            usageOpen: !!row.querySelector(".machineUsage details[open]"),
            detailsText: (row.querySelector(".machineCare details") || {}).textContent || ""};
  });
  return {page, rows, vertical: vertical(document.querySelector("#slotCard")),
          card: R(document.querySelector("#slotCard")), cardOverflow: document.querySelector("#slotCard").scrollWidth - document.querySelector("#slotCard").clientWidth};
}"""


def inside(a, b):
    return a["l"] >= b["l"] - TOL and a["r"] <= b["r"] + TOL and a["t"] >= b["t"] - TOL and a["b"] <= b["b"] + TOL


def check_row(row, width, height):
    """the layout rules for one machine row -> (measured facts, list of broken rules)"""
    where = f"{width}x{height} {row['host']}"
    bad = []
    def need(ok, what):
        if not ok:
            bad.append(f"{where}: {what}")
    need(not row["vertical"], f"text stacked one character per line: {row['vertical']}")
    need(not row["overlaps"], f"panel blocks overlap: {row['overlaps']}")
    need(not row["outside"], f"overflows the row: {row['outside']}")
    need(not row["clips"], f"text clipped: {row['clips']}")
    for name in ("usage", "care", "head", "metrics", "clean", "details"):
        part = row[name]
        if not part:
            continue
        need(not part["overlaps"], f"{name} children overlap: {part['overlaps']}")
        need(not part["clipped"], f"{name} children clipped: {part['clipped']}")
        box = row["panel"] if name in ("head", "metrics") else row["below"]
        need(inside(part["rect"], box), f"{name} outside the panel: {part['rect']} vs {box}")
    panel_w = row["panel"]["w"]
    # 统计 and 清理: beside one another they have room for a line of text each, else each takes the whole width
    if row["usage"] and row["care"]:
        u, k = row["usage"]["rect"], row["care"]["rect"]
        side = max(u["l"], k["l"]) >= min(u["r"], k["r"]) - TOL
        for name, r in (("usage", u), ("care", k)):
            need(r["w"] >= (380 if side else row["below"]["w"] * 0.8), f"{name} squeezed to {r['w']:.0f}, side by side: {side}")
    if row["cumulative"]:
        need(row["cumulative"]["h"] <= 56, f"累计 not one horizontal line: h={row['cumulative']['h']:.0f}")
    for ctl in row["controls"]:
        need(ctl["inBox"], f"control outside the row: {ctl}")
        need(ctl["big"], f"control too small: {ctl}")
        if not ctl["disabled"]:
            need(ctl["hit"], f"control not hit-testable: {ctl}")
    # an opened machine shows its parts and no blank stretch, with its details closed
    if not row["detailsOpen"] and not row["usageOpen"]:
        limit = 900 if width >= 1440 else 1150 if width >= 1000 else 1400 if width >= 760 else 1550
        need(row["row"]["h"] <= limit, f"row too tall: {row['row']['h']:.0f}px (limit {limit})")
    # 工位: Gemini placeholder on every machine that reported none; side-by-side groups align
    need(any(g["unreported"] and g["a"] == "reserved-gemini" for g in row["groups"]), "no Gemini placeholder")
    lines = {}
    for g in row["groups"]:
        lines.setdefault(round(g["box"]["t"]), []).append(g)
    for line in lines.values():
        with_slots = [g for g in line if g["first"]]
        if len(with_slots) > 1:
            diff = max(g["first"]["t"] for g in with_slots) - min(g["first"]["t"] for g in with_slots)
            need(diff <= TOL, f"cells not aligned: {diff:.1f}px")
    sizes = {s for g in row["groups"] for s in g["sizes"]}
    need(len(sizes) <= 1, f"cell sizes differ: {sizes}")
    for g in row["groups"]:
        need(not g["cut"], f"group text clipped: {g}")
    facts = {k: row[k] for k in ("host", "usageText", "careText", "detailsOpen")} | {
        "row_h": round(row["row"]["h"], 1), "panel_w": round(panel_w, 1),
        "usage_w": round(row["usage"]["rect"]["w"], 1) if row["usage"] else 0,
        "care_w": round(row["care"]["rect"]["w"], 1) if row["care"] else 0,
        "cumulative_h": round(row["cumulative"]["h"], 1) if row["cumulative"] else 0,
        "summary_h": round(row["summary"]["h"], 1) if row["summary"] else 0,
        "vertical": row["vertical"], "overlaps": row["overlaps"], "outside": row["outside"], "clips": row["clips"]}
    return facts, bad


def measure_page(page, issues):
    data = page.evaluate(MEASURE)
    if data["page"]["docW"] - data["page"]["vw"] > 0:
        issues.append(f"page overflows horizontally: {data['page']['docW']} > {data['page']['vw']}")
    if data["cardOverflow"] > 0:
        issues.append(f"card overflows horizontally: {data['cardOverflow']}px")
    return data


def check_all(page, widths, results, issues, report=None, prefix=""):
    for width, height in widths:
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_timeout(250)
        data = measure_page(page, issues)
        if report:
            page.screenshot(path=str(report / f"{prefix}{width}x{height}.png"), full_page=False)
            page.locator("#slotCard").screenshot(path=str(report / f"{prefix}card-{width}x{height}.png"))
        for row in data["rows"]:
            facts, bad = check_row(row, width, height)
            results.append({"width": width, "height": height, **facts})
            issues.extend(bad)
        if report:
            (report / "measure.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
            (report / "issues.json").write_text(json.dumps(issues, ensure_ascii=False, indent=1), encoding="utf-8")


def test_markup():
    css = HTML.split("/* example-change 终端池", 1)[1].split("#guide {", 1)[0]
    # the blocks of the machine panel are stacked, never a 1fr/auto pair that squeezes one of them
    panel = css.split("#devCard .dev.open .machinePanel {", 1)[1].split("}", 1)[0]
    assert "grid-template-columns: minmax(0, 1fr)" in panel and "auto" not in panel, panel
    assert not re.search(r"machineUsage \{ grid-column: 1; \}", css)
    assert not re.search(r"machineCare \{ grid-column: 2; \}", css)
    assert not re.findall(r"font-size:\s*\d+px", css)
    assert "box-shadow" not in css
    js = HTML.split("function machinePanel(", 1)[1].split("function renderSlots(", 1)[0]
    assert "getBoundingClientRect" not in js and "offsetHeight" not in js and ".style.height" not in js
    # The public API page and the model dialog watch their own visibility.
    # No observers may affect layout on the pool.
    pool_script, = (script for script in re.findall(r"<script>(.*?)</script>", HTML, re.S)
                    if "function machinePanel(" in script)
    assert 'const page = $("#aePage")' in pool_script
    targets = re.findall(r'\.observe\(([^,;\n]+),', pool_script)
    if "apiNav" in targets:
        assert """const apiNav = $('#menu button[data-v="apientry"]');""" in pool_script
        assert 'cleanup.observe(apiNav, { attributes: true, attributeFilter: ["disabled"] });' in pool_script
    assert set(targets) <= {'$("#aePage")', 'page', 'aiDlg', 'apiNav'}
    assert "admin ? dedicatedButton(m.host, info.machine_type)" in js
    assert "machineTypeLabel(info.machine_type)" in js
    assert "共享开发机只清理工位目录" in HTML and "删除后不能恢复" in HTML
    assert "ResizeObserver" not in pool_script


def test_machine_panel_layout(runtime):
    s, c = runtime
    asked, (wa, ta) = setup(s, c)
    auth = login(s, c, "admin", [])
    report = Path(os.environ["SLOT_PANEL_REPORT"]) if os.environ.get("SLOT_PANEL_REPORT") else None
    if report:
        report.mkdir(parents=True, exist_ok=True)
    results, issues = [], []
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, "devices", locale="zh-CN")
        page.set_default_timeout(15000)
        try:
            page.locator('#poolMode [data-view="map"]').click()
            rows = page.locator("#slotRows .slrow")
            expect(rows).to_have_count(3, timeout=20000)
            # closed, a machine is one compact row of the table
            for width, height in WIDTHS:
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(150)
                tall = page.locator("#slotRows .dev").evaluate_all("es => es.map(e => Math.round(e.getBoundingClientRect().height))")
                if report:
                    page.locator("#slotCard").screenshot(path=str(report / f"closed-{width}x{height}.png"))
                assert max(tall) <= (160 if width > 1000 else 330), (width, tall)
            page.set_viewport_size({"width": 1280, "height": 900})
            open_rows(page)
            air = page.locator('#slotRows .dev:has(> .slrow[data-host="mac-air"])')
            # the reported machine: long name, 1.5 GB / 2047 MiB / 磁盘空间不足, 586 个任务 · 2.4B token, report + waiting
            expect(air.locator(".machineHead")).to_contain_text(f"{1:d}# MacBook Air")
            expect(air.locator(".slotCapHint")).to_have_text("已忽略本机上限 2，采用后台设置的 10 个工位")
            expect(rows.locator(".slotCapHint")).to_have_count(1)
            expect(air.locator(".machineMetrics")).to_contain_text(re.compile(r"可用内存\s*1\.5 GB"))
            expect(air.locator(".machineMetrics")).to_contain_text(re.compile(r"剩余磁盘\s*<2 GB"))
            expect(air.locator(".machinePanel > .warn")).to_have_text("磁盘空间不足")
            expect(air.locator(".machineUsage > b")).to_have_text("累计 586 个任务 · 2.4B token")
            expect(air.locator(".machineUsage")).to_contain_text("Claude Code 500 个任务 · 2.1B token")
            expect(air.locator(".machineUsage")).to_contain_text("Codex 86 个任务 · 300M token")
            expect(air.locator(".careSummary > *")).to_have_text(["清理中", "释放 <0.1 GB", "剩余 11.9 GB", "上次清理 11:34"])
            expect(air.locator(".machineCare .clean")).to_have_text("清理中")      # said once, by the button
            expect(air.locator(".machineCare .clean button")).to_be_disabled()
            expect(air.locator(".machineCare > details > summary")).to_have_text("详情")
            # the other two: a finished cleanup and no cleanup record
            mbp = page.locator('#slotRows .dev:has(> .slrow[data-host="mbp-2"])')
            expect(mbp.locator(".careSummary > *")).to_have_text(["释放 <0.1 GB", "剩余 22.5 GB", "上次清理 11:34"])
            expect(mbp.locator(".machineCare .clean button:enabled")).to_have_text("立即清理")
            bare = page.locator('#slotRows .dev:has(> .slrow[data-host="bare-3"])')
            expect(bare.locator(".machineCare > span")).to_have_text("暂无清理记录")
            expect(bare.locator(".machineCare details")).to_have_count(0)
            expect(bare.locator(".machineCare .clean button")).to_have_text("立即清理")
            # 磁盘空间不足 is the only warn; the reported numbers are not shrunk or hidden
            expect(air.locator(".machineMetrics")).to_be_visible()
            # every width, full card
            check_all(page, WIDTHS, results, issues, report, "admin-")

            # 详情 opens (the table stays inside the panel), survives the 4 s refresh, and closes again
            page.set_viewport_size({"width": 1280, "height": 588})
            det = air.locator(".machineCare > details")
            assert not det.evaluate("e => e.open")
            det.locator(":scope > summary").click()
            assert det.evaluate("e => e.open")
            record = det.locator('[data-care="record"]')
            assert not record.evaluate("e => e.open")
            record.locator("summary").click()
            expect(record.locator(".careRow").first).to_have_text("清理总数3 项")
            expect(record.locator("section").filter(has_text="已结束任务目录")).to_contain_text("已删除2 个")
            expect(det.locator(".diskBreakdown tbody tr")).to_have_count(3)
            expect(record.locator(".careRow").filter(has_text="uv 缓存")).to_contain_text("释放 <0.1 GB")
            check_all(page, ((1280, 588), (1440, 900), (1024, 588), (900, 588), (390, 844)), results, issues, report, "admin-details-open-")
            page.set_viewport_size({"width": 1280, "height": 588})
            page.wait_for_timeout(4600)                     # auto refresh
            assert det.evaluate("e => e.open")
            expect(air.locator(".machineCare .clean button:disabled")).to_have_text("清理中")
            data = measure_page(page, issues)
            for row in data["rows"]:
                facts, bad = check_row(row, 1280, 588)
                results.append({"phase": "after-refresh", **facts}); issues.extend(bad)
            assert record.evaluate("e => e.open")
            det.locator(":scope > summary").click()
            assert not det.evaluate("e => e.open")

            # 项目明细 in the usage row opens too and stays inside the panel
            page.set_viewport_size({"width": 1280, "height": 588})
            use = air.locator(".machineUsage details")
            use.locator("summary").click()
            assert use.evaluate("e => e.open")
            check_all(page, ((1280, 588), (390, 844)), results, issues, report, "admin-usage-open-")
            use.locator("summary").click()

            # controls are usable: 改 opens the slots dialog, 设置 opens the heavy-rule dialog
            page.set_viewport_size({"width": 1280, "height": 588})
            air.locator('.sgroup[data-adapter="claude_code"] .gl button[title^="编辑"]').click()
            expect(page.locator("#numDlg")).to_be_visible()
            expect(page.locator("#numTitle")).to_contain_text(f"工位数：{1:d}# MacBook Air · Claude Code")
            page.locator("#numCancel").click()
            expect(page.locator("#numDlg")).to_be_hidden()
            air.locator(".machineMetrics .heavyOpen").click()
            expect(page.locator("#heavyDlg")).to_be_visible()
            expect(page.locator("#heavyDlgTitle")).to_contain_text(f"高负载任务规则 · {1:d}# MacBook Air")
            page.locator("#heavyDlg .actions button").last.click()
            expect(page.locator("#heavyDlg")).to_be_hidden()

            # 立即清理 on the machine with no record: clickable, turns into a disabled 清理中, stays through refresh
            page.locator('#slotRows .dev:has(> .slrow[data-host="bare-3"]) .machineCare .clean button').click()
            expect(bare.locator(".machineCare .clean button:disabled")).to_have_text("清理中")
            page.wait_for_timeout(4600)
            expect(bare.locator(".machineCare .clean button:disabled")).to_have_text("清理中")
            check_all(page, ((1280, 588), (390, 844)), results, issues, report, "admin-bare-waiting-")

            # the cleanup report comes back for mac-air: the waiting note is replaced by the new report
            r = c.post("/w/heartbeat", headers=bearer(ta), json={"worker_id": wa, "cleanup": {
                **CLEANUP_DONE, "at": AT + 60, "removed": 5, "freed_bytes": int(1.25 * GB),
                "free_bytes": int(13.07 * GB), "request_id": asked["request_id"]}})
            assert r.is_success, r.text
            expect(air.locator(".machineCare .clean button:enabled")).to_have_text("立即清理", timeout=10000)
            expect(air.locator(".careSummary > *")).to_have_text(["释放 1.3 GB", "剩余 13.1 GB", "上次清理 11:35"])
            check_all(page, ((1280, 588),), results, issues, report, "admin-report-arrived-")
            assert not errors, errors
        finally:
            browser.close()
        assert not issues, "\n".join(issues)

    # a member cannot open the 终端池 (admin only), as before: the page falls back to 工作台 and the admin
    # entries are neither visible nor accepted by the server
    member = login(s, c, "member", ["default"])
    assert c.post("/v1/machines/mac-air/cleanup", headers=member).status_code == 403
    assert c.put("/v1/slots/mac-air/claude_code", headers=member, json={"slots": 1}).status_code == 403
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, member, "devices")
        page.set_default_timeout(15000)
        try:
            expect(page.locator('#app > .page[data-page="workbench"]')).to_be_visible(timeout=20000)
            expect(page.locator('#app > .page[data-page="devices"]')).to_be_hidden()
            expect(page.locator("#slotCard")).to_be_hidden()
            expect(page.locator("#slotRows .sgroup .gl button:visible")).to_have_count(0)
            assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
            assert not errors, errors
        finally:
            browser.close()

    if report:
        (report / "measure.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
        (report / "issues.json").write_text(json.dumps(issues, ensure_ascii=False, indent=1), encoding="utf-8")
    assert not issues, "\n".join(issues)
