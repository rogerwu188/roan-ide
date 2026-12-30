"""HELP-Q: every help ? on the dispatch-center page (button.q, static or built by JS) is one quiet mark.

A thin 14-16px ring, no box and no fill; an invisible hit area (24px with a mouse, 44px on touch / narrow screens,
running text 24 / 32px); a card's ? sits in its title bar's top-right corner, a field's ? hugs the field's top-right,
a term's ? stays beside its word. Click, tap, keyboard, Escape, a click elsewhere and scrolling still open / close the
same help text, and the bubble stays inside the window. Local isolated data only (the std84 fixture).

HELPQ_SHOTS=<dir> also writes a crop around each ?."""
import json
import os
from pathlib import Path
import re

from test_case_70_board_ui import route
from test_case_84_pool_running import login, runtime, seed  # noqa: F401  (runtime is a fixture)
from page_source import chinese

HTML = Path(__file__).resolve().parents[1] / "server/static/admin.html"


def tips():
    src = chinese(HTML.read_text(encoding="utf-8"))
    block = src[src.index("const TIPS = {"):]
    block = block[:block.index("\n  };")]
    return {k: json.loads(v) for k, v in re.findall(r'^\s+(\w+): ("(?:[^"\\]|\\.)*"),?\s*$', block, re.M)}


# every help ? the page has; the views where they show (the rules' ? are built by JS)
EXPECTED = {
    "overview": {"project"},      # the rules of the slots are explained in 终端池, one link away
    "feed": {"project"},
    "devices": {"project", "slotmap", "dev", "rslot", "rpool", "reserve", "rqueue"},
    "sessions": {"project", "poolrun", "psess"},
    "members": {"project", "client", "memberRoles"},
}

GEOMETRY = r"""([touch, scope]) => {
  const out = [];
  const R = (e) => e.getBoundingClientRect();
  const hits = (a, b, pad = 0) => a.left < b.right - pad && b.left < a.right - pad && a.top < b.bottom - pad && b.top < a.bottom - pad;
  const vis = (e) => e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  if (document.documentElement.scrollWidth > innerWidth + 1) out.push({ tip: '-', bad: ['page scrolls sideways ' + document.documentElement.scrollWidth] });
  for (const q of document.querySelectorAll(scope + ' button.q')) {
    if (!vis(q) || !q.offsetParent) continue;
    q.scrollIntoView({ block: 'center', inline: 'nearest' });   // the phone menu scrolls sideways
    const bad = [], r = R(q), cs = getComputedStyle(q), ring = getComputedStyle(q, '::before');
    const after = getComputedStyle(q, '::after');
    const rw = parseFloat(ring.width), rl = r.left + parseFloat(ring.left), rt = r.top + parseFloat(ring.top);
    const rr = rl + rw, rb = rt + parseFloat(ring.height), rc = { x: (rl + rr) / 2, y: (rt + rb) / 2 };
    const ctx = q.closest('.head') ? 'head' : q.closest('#projBox') ? 'proj' : q.closest('li, p, summary, label, .note') ? 'inline'
      : q.closest('.wbLine, .mroles') ? 'line' : q.previousElementSibling && q.previousElementSibling.matches('select, input, textarea') ? 'field' : 'other';
    // look: a 14-16px thin ring, the ? inside it, no box, no fill, no visible text outside the ring
    if (!(rw >= 14 && rw <= 16)) bad.push('ring ' + rw);
    if (parseFloat(ring.borderTopWidth) > 1) bad.push('ring border ' + ring.borderTopWidth);
    if (ring.content !== '"?"') bad.push('ring content ' + ring.content);
    if (parseFloat(cs.borderTopWidth) || parseFloat(cs.borderLeftWidth)) bad.push('box border ' + cs.borderTopWidth);
    if (cs.backgroundColor !== 'rgba(0, 0, 0, 0)') bad.push('fill ' + cs.backgroundColor);
    if (cs.color !== 'rgba(0, 0, 0, 0)') bad.push('box text shows ' + cs.color);
    if (q.textContent !== '?' || !(q.getAttribute('aria-label') || '').trim()) bad.push('label/text');
    // hit area: the box itself, or (running text) the invisible ::after around it
    let hw = r.width, hh = r.height;
    if (ctx === 'inline') { hw = r.width - 2 * parseFloat(after.left); hh = r.height - 2 * parseFloat(after.top); }
    // the menu's project row: the ? keeps the size of its − neighbour (36px, 44px on narrow screens)
    const need = ctx === 'inline' ? (touch ? 32 : 24) : ctx === 'proj' ? (innerWidth <= 768 ? 44 : 36) : (touch ? 44 : 24);
    if (Math.round(hw) < need || Math.round(hh) < need) bad.push('hit ' + Math.round(hw) + 'x' + Math.round(hh) + ' < ' + need);
    const e = document.elementFromPoint(rc.x, rc.y);
    if (rc.y > 0 && rc.y < innerHeight && e !== q) bad.push('ring centre hits ' + (e && (e.id || e.className || e.tagName)));
    if (r.left < -0.5 || r.right > innerWidth + 0.5) bad.push('outside window');
    const card = q.closest('.card, #projBox, .composeBody, details, .wbDrawer');
    if (card) { const c = R(card); if (r.left < c.left - 0.5 || r.right > c.right + 0.5) bad.push('outside its card'); }
    if (ctx === 'head') {
      const head = q.closest('.head'), h = R(head), hs = getComputedStyle(head), h2 = head.querySelector('h2');
      const edge = h.right - parseFloat(hs.borderRightWidth) - (touch && innerWidth <= 768 ? 12 : 16);
      // The active sessions heading shares its row with filters. Its help mark follows the title.
      if (q.closest('#psessCard')) {
        const gap = r.left - R(h2).right;
        if (Math.abs(gap - 8) > 1) bad.push('not next to the sessions title ' + gap);
      } else if (Math.abs(rr - edge) > 2.5) bad.push('not at the bar corner ' + Math.round(rr) + ' vs ' + Math.round(edge));
      // level with the title's first line (its first word)
      const range = document.createRange(); range.selectNodeContents(h2.firstChild);
      const line = range.getClientRects()[0];
      const mid = line.top + line.height / 2;
      if (Math.abs(rc.y - mid) > 3) bad.push('not level with the title ' + Math.round(rc.y) + ' vs ' + Math.round(mid));
      for (const k of head.children) if (k !== q && vis(k) && R(k).width && hits(r, R(k))) bad.push('covers ' + (k.className || k.tagName));
      if (r.top < h.top - 0.5 || r.bottom > h.bottom + 0.5) bad.push('outside its bar');
    }
    if (ctx === 'field') {
      const f = R(q.previousElementSibling);
      if (rl - f.right < 0 || rl - f.right > 8) bad.push('not hugging the field ' + Math.round(rl - f.right));
      if (Math.abs(rt - f.top) > 3) bad.push('not at the field top ' + Math.round(rt - f.top));
      for (const k of q.parentElement.children) if (k !== q && vis(k) && R(k).width && getComputedStyle(k).position !== 'absolute' && hits(r, R(k), 0.5)) bad.push('covers ' + (k.id || k.tagName));
    }
    if (ctx === 'inline') {
      const word = q.previousElementSibling;
      if (!word) bad.push('no word');
      else {
        const w = [...word.getClientRects()].pop();
        if (Math.abs(r.left - w.right) > 5) bad.push('not beside its word ' + Math.round(r.left - w.right));
        if (r.top < w.top - 3 || r.top > w.top + w.height / 2) bad.push('not on the word line');
      }
    }
    if (ctx === 'proj') {
      const d = q.parentElement.querySelector('#projDelete');
      if (!d || !vis(d)) bad.push('no − beside ?');
      else {
        const n = R(d);
        if (Math.round(n.width) !== Math.round(r.width) || Math.round(n.height) !== Math.round(r.height) || Math.round(n.top) !== Math.round(r.top)) bad.push('not level with −');
      }
    }
    if (ctx === 'line') {
      const line = q.parentElement, last = [...line.children].filter(vis).pop();
      if (last !== q) bad.push('not last in its bar');
    }
    if (ctx === 'other') bad.push('unknown place');
    out.push({ tip: q.dataset.tip, ctx, bad });
  }
  return out;
}"""

TIP_OK = r"""() => {
  const t = document.querySelector('#tip'), r = t.getBoundingClientRect();
  return !t.hidden && r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight && t.scrollHeight <= t.clientHeight + 1;
}"""


def check_geometry(page, where, touch, scope="body"):
    rows = page.evaluate(GEOMETRY, [touch, scope])
    bad = [(where, x["tip"], x.get("ctx"), x["bad"]) for x in rows if x["bad"]]
    assert not bad, bad
    return rows


def open_view(page, v):
    page.goto("http://testserver/admin#" + v)
    page.wait_for_selector("body.signed")
    if v == "sessions":
        page.wait_for_selector("#poolRunRows .dev.poolrow")
    if v in ("overview", "devices"):
        page.wait_for_selector("button.q[data-tip=rslot]", state="attached")
        page.evaluate("() => document.querySelectorAll('#ovRules, #slotRules').forEach(d => d.open = true)")
    if v == "feed":
        page.wait_for_selector("#fSearch", state="visible")
    page.wait_for_timeout(300)


def exercise(page, q, text, touch, elsewhere=None):
    """Open by click / tap and by keyboard focus; close by Escape, a click / tap elsewhere.

    In a drawer Escape also closes the drawer (its own rule), so there the bubble is closed by a click on `elsewhere`."""
    tip = page.locator("#tip")

    def press(target=None):
        if target is not None:
            (target.tap if touch else target.click)()
        elif touch:
            page.touchscreen.tap(2, page.viewport_size["height"] - 2)
        else:
            page.mouse.click(2, page.viewport_size["height"] - 2)

    def close():
        if elsewhere is None:
            page.keyboard.press("Escape")
        else:
            press(elsewhere)
        assert tip.is_hidden()
        q.evaluate("e => e.blur()")

    q.scroll_into_view_if_needed()
    press(q)
    assert tip.text_content() == text
    assert page.evaluate(TIP_OK), "help bubble cut off"
    close()
    # keyboard: focus shows the bubble and a visible ring on the ?
    page.keyboard.press("Shift")
    q.focus()
    assert tip.is_visible() and tip.text_content() == text
    assert q.evaluate("e => e.matches(':focus-visible') && getComputedStyle(e, '::before').outlineStyle === 'solid'"), "no focus ring"
    close()
    # a click / tap elsewhere closes it
    press(q)
    assert tip.is_visible()
    press(elsewhere)
    assert tip.is_hidden()
    q.evaluate("e => e.blur()")


def test_help_marks_everywhere(runtime, tmp_path):  # noqa: F811
    from playwright.sync_api import expect, sync_playwright
    s, c = runtime
    seed(s, c)
    web = login(c, s)
    text = tips()
    shots = os.environ.get("HELPQ_SHOTS")
    expect.set_options(timeout=15_000)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome")
            errors = []
            cases = [("desktop", dict(viewport={"width": 1440, "height": 900}), False, False),
                     ("phone", dict(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True), True, False),
                     ("phone-big-text", dict(viewport={"width": 360, "height": 740}, has_touch=True, is_mobile=True), True, True),
                     ("touch-desktop", dict(viewport={"width": 1024, "height": 800}, has_touch=True), True, False)]
            for name, opts, touch, big in cases:
                ctx = browser.new_context(**opts)
                page = ctx.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.route("**/*", route(c, web))
                page.add_init_script("if (localStorage.getItem('ar_project') === null) localStorage.setItem('ar_project','')")
                if big:   # larger type (about 1.4x) on a narrow screen
                    page.add_init_script("""document.addEventListener('DOMContentLoaded', () => {
                      const r = document.documentElement.style;
                      r.setProperty('--title', '28px'); r.setProperty('--section', '22px');
                      r.setProperty('--body', '20px'); r.setProperty('--caption', '17px'); })""")
                for v, want in EXPECTED.items():
                    open_view(page, v)
                    rows = check_geometry(page, (name, v), touch)
                    seen = {x["tip"] for x in rows}
                    assert want <= seen, (name, v, want - seen)
                    if name == "touch-desktop" and v not in ("devices", "sessions"):
                        continue
                    qs = page.locator("button.q")
                    for i in range(qs.count()):
                        q = qs.nth(i)
                        if not q.is_visible():
                            continue
                        key = q.get_attribute("data-tip")
                        exercise(page, q, text[key], touch)
                        if shots:
                            box = q.locator("xpath=ancestor::*[contains(concat(' ',@class,' '),' head ') or "
                                            "contains(concat(' ',@class,' '),' cbar ') or @class='mroles' or self::li or @id='projBox'][1]")
                            box.screenshot(path=f"{shots}/{name}-{v}-{key}-{i}.png")
                    # scrolling closes an open bubble
                    q = page.locator("button.q:visible").last
                    q.scroll_into_view_if_needed()
                    (q.tap if touch else q.click)()
                    expect(page.locator("#tip")).to_be_visible()
                    page.evaluate("() => { const p = document.querySelector('#pages'); (p && p.scrollHeight > p.clientHeight ? p : document.scrollingElement).scrollBy(0, 40); "
                                  "window.dispatchEvent(new Event('scroll')); }")
                    expect(page.locator("#tip")).to_be_hidden()
                # 项目设置 keeps the project help (in the drawer's title bar, after 改名), without the menu row
                page.evaluate("localStorage.setItem('ar_project','default')")
                open_view(page, "workbench")
                page.reload()     # a hash change alone does not re-read the stored project
                page.wait_for_selector("body.signed")
                if page.locator("#wbProjBtn").is_visible():
                    page.click("#wbProjBtn")
                else:
                    page.click("#wbMenuBtn")
                    page.get_by_role("menuitem", name="项目设置").click()
                q = page.locator('#wbProjDrawer button.q[data-tip="project"]')
                expect(q).to_be_visible()
                page.wait_for_function("() => document.getAnimations().every(a => a.playState !== 'running')")
                check_geometry(page, (name, "project-settings"), touch, "#wbProjDrawer")
                exercise(page, q, text["project"], touch, elsewhere=page.locator("#wbProjDrawer .dhead h3"))
                if shots:
                    q.locator("xpath=..").screenshot(path=f"{shots}/{name}-project-settings.png")
                ctx.close()
            assert not errors, errors
            browser.close()
    finally:
        expect.set_options(timeout=5_000)
