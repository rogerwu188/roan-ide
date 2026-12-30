"""概览「最近失败」行布局的离线回归（不启动服务、不联网）。

复现线上问题：`.ovFail` 横排时，长失败标签和不可换行的时间把标题 `.tt` 挤到 0–36px 宽，
文字逐字竖排、行高超高、卡片横向溢出。这里只用 admin.html 的真实样式和真实的
`#ovFails > button.ovFail > span.bPill + span.tt + span.tm` 结构，在 390/517/1024/1280/1440px
五个视口用合成长错误类型、连续英文、长中文标题和长时间验证：可读、可点、不溢出、不缩小字号、
不隐藏/省略/剪裁，并在「自动刷新」重新渲染后仍然成立。
"""
import math
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright
from page_source import chinese

from test_workbench_layout import launch_chrome

ROOT = Path(__file__).resolve().parents[1]
HTML = chinese((ROOT / "server/static/admin.html").read_text(encoding="utf-8"))
STYLE = HTML.split("<style>", 1)[1].split("</style>", 1)[0]

VIEWPORTS = (390, 517, 1024, 1280, 1440)

# (pill class, 失败标签, 标题, 时间)
FAILS = [
    ("red",
     "失败 · ERROR_CODE_WITH_A_VERY_LONG_DIAGNOSTIC_NAME_ABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789",
     "战斗结算接口改成批量提交并补充高并发幂等性回归测试以及跨区域部署后的数据一致性校验与回滚演练",
     "合成提交人 · worker-with-a-very-long-label-0123456789-ABCDEFGHIJ"),
    ("amb", "需人工确认",
     "A_VERY_LONG_CONTINUOUS_ENGLISH_TITLE_WITHOUT_ANY_SPACES_OR_BREAK_OPPORTUNITIES_ABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789_abcdefghijklmnopqrstuvwxyz",
     f"张三 · {1:d}#"),
    ("red", "交付未完成：远端在推送前拒绝了这次合并，需要重新确认分支与凭据后再试一次",
     "短标题", f"李四 · {2:d}# · 2026-12-20 23:59:59"),
    ("red", "失败 · RUN_TIMEOUT", "补全 replay 模块的类型标注", f"王五 · {3:d}#"),
]


def page_html():
    items = "".join(
        '<button type="button" class="ovTask ovFail" data-id="t%d">'
        '<span class="bPill %s">%s</span><span class="tt" title="%s">%s</span>'
        '<span class="tm">%s</span></button>' % (i, cls, pill, title, title, when)
        for i, (cls, pill, title, when) in enumerate(FAILS))
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<style>' + STYLE + '</style></head>'
        '<body class="signed v1"><header><div class="brand"><b>ROAN OS</b><span>调度中心</span></div></header>'
        '<div id="shell"><nav id="menu" aria-label="菜单"><div class="mgrp v1only">每天看</div>'
        '<button type="button" data-v="overview"><span class="lbl">概览</span></button></nav>'
        '<div id="pages"><main id="app"><div class="page" data-page="overview">'
        '<div id="ovBoard" class="v1only" aria-label="概览"><div class="ovCols">'
        '<section><div class="ovHd">最近失败</div><div class="card" id="ovFails" data-filter="failed">' + items + '</div></section>'
        '<section><div class="ovHd">响应时间</div><div class="card" id="ovSpeedBox"></div></section>'
        '</div></div></div></main></div></div>'
        '<script>document.querySelectorAll("#ovFails .ovFail").forEach(b => b.addEventListener("click", () => {'
        ' (window.__opens = window.__opens || []).push(b.textContent.slice(0, 12)); }));</script></body></html>')


RENDER_JS = """fails => {
  // 与 renderOvBoard 的最近失败段相同的结构：自动刷新时整块 replaceChildren
  const el = (tag, attrs, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) { if (k === "class") n.className = v; else n.setAttribute(k, v); }
    for (const kid of kids) n.append(kid);
    return n;
  };
  const nodes = fails.map(t => el("button", { type: "button", class: "ovTask ovFail" },
    el("span", { class: "bPill " + t.cls }, t.pill), el("span", { class: "tt", title: t.title }, t.title),
    el("span", { class: "tm" }, t.time)));
  document.querySelector("#ovFails").replaceChildren(...nodes);
  nodes.forEach(b => b.addEventListener("click", () => {
    (window.__opens = window.__opens || []).push(b.textContent.slice(0, 12)); }));
}"""

MEASURE_JS = """() => {
  const doc = document.documentElement;
  const card = document.querySelector("#ovFails");
  const cr = card.getBoundingClientRect();
  const cs = getComputedStyle(card);
  const rows = [...document.querySelectorAll("#ovFails .ovFail")].map(b => {
    const br = b.getBoundingClientRect();
    const bs = getComputedStyle(b);
    const kids = [...b.children].map(k => {
      const r = k.getBoundingClientRect(), s = getComputedStyle(k);
      return { cls: k.className, text: k.textContent, left: r.left, right: r.right, top: r.top, bottom: r.bottom,
               width: r.width, height: r.height, scrollW: k.scrollWidth, clientW: k.clientWidth,
               fontSize: parseFloat(s.fontSize), whiteSpace: s.whiteSpace, textOverflow: s.textOverflow,
               overflowX: s.overflowX, overflowY: s.overflowY, visibility: s.visibility, display: s.display };
    });
    return { left: br.left, right: br.right, top: br.top, bottom: br.bottom, width: br.width, height: br.height,
             scrollW: b.scrollWidth, clientW: b.clientWidth, clientH: b.clientHeight, scrollH: b.scrollHeight,
             text: b.innerText, fontSize: parseFloat(bs.fontSize), whiteSpace: bs.whiteSpace,
             textOverflow: bs.textOverflow, overflowX: bs.overflowX, overflowY: bs.overflowY,
             visibility: bs.visibility, display: bs.display, cursor: bs.cursor,
             padL: parseFloat(bs.paddingLeft), padR: parseFloat(bs.paddingRight), kids };
  });
  return { docScrollW: doc.scrollWidth, docClientW: doc.clientWidth, bodyScrollW: document.body.scrollWidth,
           card: { left: cr.left, right: cr.right, width: cr.width, scrollW: card.scrollWidth, clientW: card.clientWidth,
                   overflowX: cs.overflowX, paddingLeft: parseFloat(cs.paddingLeft), paddingRight: parseFloat(cs.paddingRight) },
           rows };
}"""


def assert_layout(m, viewport):
    tag = "viewport=%dpx" % viewport
    assert m["docScrollW"] <= m["docClientW"], "%s: page overflows horizontally (%s > %s)" % (
        tag, m["docScrollW"], m["docClientW"])
    assert m["bodyScrollW"] <= m["docClientW"], tag
    card = m["card"]
    assert card["scrollW"] <= card["clientW"] + 1, "%s: #ovFails overflows (%s > %s)" % (
        tag, card["scrollW"], card["clientW"])
    rows = m["rows"]
    assert len(rows) == len(FAILS), tag
    for i, (row, (_, pill, title, when)) in enumerate(zip(rows, FAILS)):
        where = "%s row=%d" % (tag, i)
        inner_w = row["width"] - row["padL"] - row["padR"]
        # 整行可读可点：不溢出、不隐藏、不裁剪、字号不变
        assert row["scrollW"] <= row["clientW"] + 1, "%s: row overflows (%s > %s)" % (where, row["scrollW"], row["clientW"])
        assert row["left"] >= card["left"] - 1 and row["right"] <= card["right"] + 1, where + ": row outside card"
        assert row["height"] >= 44, "%s: row too short to tap (%s)" % (where, row["height"])
        assert row["display"] != "none" and row["visibility"] != "hidden" and row["textOverflow"] != "ellipsis", where
        assert row["overflowX"] not in ("hidden", "clip") and row["overflowY"] not in ("hidden", "clip"), where
        assert row["scrollH"] <= row["clientH"] + 1, "%s: row clipped vertically (%s > %s)" % (
            where, row["scrollH"], row["clientH"])
        assert row["whiteSpace"] != "nowrap", where
        assert row["cursor"] == "pointer", where
        # 文案完整：标签、标题、时间一个字不少
        for text in (pill, title, when):
            assert text in row["text"], "%s: missing text %r" % (where, text[:30])
        kids = row["kids"]
        assert [k["cls"].split()[0] for k in kids] == ["bPill", "tt", "tm"], where
        pill_k, tt_k, tm_k = kids
        for k in kids:
            kname = where + " " + k["cls"]
            assert k["display"] != "none" and k["visibility"] != "hidden", kname
            assert k["scrollW"] <= k["clientW"] + 1, "%s: content overflows (%s > %s)" % (kname, k["scrollW"], k["clientW"])
            assert k["right"] <= row["right"] + 1 and k["left"] >= row["left"] - 1, kname + ": outside row"
            assert k["textOverflow"] != "ellipsis", kname + ": ellipsis"
            assert k["overflowX"] != "hidden" and k["overflowY"] != "hidden", kname + ": hidden/clipped"
            assert k["whiteSpace"] != "nowrap", kname + ": nowrap"
            assert k["fontSize"] >= 12, "%s: font shrunk to %s" % (kname, k["fontSize"])
            # 不是逐字竖排：长度超过 3 个字的内容，宽度至少要放得下 3 个字（短标签按自身宽度即可）
            if len(k["text"]) > 3:
                assert k["width"] >= min(k["fontSize"] * 3, inner_w), "%s: squeezed to %s" % (kname, k["width"])
            # 纵向高度只来自正常的逐行换行
            line_h = k["fontSize"] * 1.5
            assert k["height"] <= line_h * (math.ceil(len(k["text"]) / 3) + 1), "%s: text stacked vertically (h=%s)" % (
                kname, k["height"])
        # Three pieces share a row where they fit. Long text wraps with room for the title.
        assert tt_k["width"] >= min(120, inner_w) - 2, "%s: title squeezed to %s of %s" % (where, tt_k["width"], inner_w)
        lines = math.ceil(tt_k["height"] / (tt_k["fontSize"] * 1.5))
        assert 1 <= lines <= 8, "%s: title is %s lines high" % (where, lines)
        assert tt_k["fontSize"] == 14, where
        assert pill_k["fontSize"] == 13 and tm_k["fontSize"] == 12, where
        for j, a in enumerate(kids):
            for b in kids[j+1:]:
                assert a["right"] <= b["left"] + 1 or a["bottom"] <= b["top"] + 1, where + ": overlap"
        assert pill_k["left"] >= row["left"] and tm_k["left"] >= row["left"], where


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        browser = launch_chrome(pw)
        yield browser
        browser.close()


def render_again(page, fails):
    page.evaluate(RENDER_JS, fails)


def click_every_part(page, viewport):
    page.evaluate("window.__opens = []")
    rows = page.locator("#ovFails .ovFail")
    for i in range(len(FAILS)):
        for sel in (".bPill", ".tt", ".tm"):
            rows.nth(i).locator(sel).click()
    assert len(page.evaluate("window.__opens")) == len(FAILS) * 3, "viewport=%d: some failure row part is not clickable" % viewport


def test_css_keeps_rows_visible_and_whole():
    # 只改布局：不能靠隐藏、省略、剪裁或缩小字号
    start = STYLE.index("#ovFails[data-filter=failed] .ovTask")
    block = STYLE[start:STYLE.index("/* 响应时间", start)]
    assert ".ovFail .tt" in block and ".ovFail .bPill" in block
    for bad in ("display: none", "visibility: hidden", "overflow: hidden", "overflow: clip",
                "text-overflow: ellipsis", "line-clamp", "font-size: 0"):
        assert bad not in block, bad
    # 核对概览实际渲染的标签、标题和来源。
    render = HTML.split("function paintOvTasks(running)", 1)[1].split("\n  }", 1)[0]
    assert 'el("span", { class:"tt", title }, title)' in render
    assert 'class:"bPill " + failPill(t) }, status, ovFailure(t)' in render
    assert 'const failPill = (t) => t.error_code === "NEEDS_CONFIRM" ? "amb" : quiet(t) ? "" : "red"' in HTML
    assert "t.submitter || t.created_by" in render and "t.worker_label" in render and "t.finished_at" in render


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_failure_rows_readable_and_clickable(browser, viewport):
    context = browser.new_context(viewport={"width": viewport, "height": 900})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_content(page_html())
    try:
        m = page.evaluate(MEASURE_JS)
        assert_layout(m, viewport)
        click_every_part(page, viewport)

        # 自动刷新：用同样的结构整块 replaceChildren 重画，布局仍成立
        fails = [dict(cls=c, pill=p, title=t, time=w) for c, p, t, w in FAILS]
        render_again(page, fails)
        m2 = page.evaluate(MEASURE_JS)
        assert_layout(m2, viewport)
        click_every_part(page, viewport)

        # 再刷新一次，且换成数据里最窄/最长的组合仍不溢出
        render_again(page, [dict(cls="red", pill="失败 · " + "X" * 160, title="长中文标题" * 30, time="提交人" * 40)])
        m3 = page.evaluate(MEASURE_JS)
        assert m3["docScrollW"] <= m3["docClientW"]
        assert m3["card"]["scrollW"] <= m3["card"]["clientW"] + 1
        row = m3["rows"][0]
        assert row["scrollW"] <= row["clientW"] + 1
        assert row["kids"][1]["width"] >= row["clientW"] - row["padL"] - row["padR"] - 1
        assert not errors, errors
    finally:
        context.close()
