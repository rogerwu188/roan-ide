"""The page languages in a real browser: every page in English at 1440, 1280 and 390 (no Chinese left, nothing cut off
or running over), a switch in place that keeps the page and what was typed, and the choice kept with the member.
Synthetic data, a local server, no network. I18N_SHOTS=<dir> also writes a picture of every page."""
import json
import os
import re
import threading
import time
from pathlib import Path

import pytest

from playwright.sync_api import expect

from page_source import serve_longer
from server import i18n
from test_cont_quota_acceptance import ADMIN, PROJECT, rt  # noqa: F401
from test_project_board import filled  # noqa: F401
from test_project_board_browser import chrome  # noqa: F401

CJK = re.compile("[㐀-鿿]")
PAGES = {"boss": ("overview", "workbench", "connect", "feed", "devices", "sessions", "storage", "members", "model-access",
                  "apientry", "usage", "settings", "project=" + PROJECT, "docs"),
         "lead": ("workbench", "connect", "feed", "usage", "project=" + PROJECT)}

# Chinese that is on screen, and text that is cut off or runs out of its box or the window.
LOOK = """() => {
  const seen = (n) => { if (!n.checkVisibility()) return false; const r = n.getBoundingClientRect(), c = getComputedStyle(n);
    return r.width > 1 && r.height > 1 && c.visibility !== 'hidden' && c.opacity !== '0' && n.getClientRects().length; };
  const said = [], bad = [], root = document.documentElement;
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n; (n = walk.nextNode());) {
    if (n.parentElement?.closest('#docsIndex, #docsView article')) continue;   // the manual itself is in Chinese only
    const p = n.parentElement;
    if (!n.data.trim() || !p || p.closest('script,style,#langSel,#maLang,#aiLang,.wbRuleText,[aria-hidden=true],option') || !seen(p)) continue;
    if (/[\\u3400-\\u9fff]/.test(n.data)) said.push(n.data.trim().slice(0, 90) + ' <' + p.tagName + '.' + p.className + '#' + (p.closest('[id]')?.id || ''));
  }
  for (const n of document.querySelectorAll('select:not(#langSel) option')) if (seen(n.closest('select')) && /[\\u3400-\\u9fff]/.test(n.textContent))
    said.push('option=' + n.textContent + ' <#' + (n.closest('[id]')?.id || ''));
  for (const n of document.querySelectorAll('[title],[aria-label],[placeholder]')) if (seen(n) && !n.closest('#langSel, .repoAccess'))   // checks run on their own time
    for (const a of ['title', 'aria-label', 'placeholder']) if (/[\\u3400-\\u9fff]/.test(n.getAttribute(a) || ''))
      said.push(a + '=' + n.getAttribute(a).slice(0, 90) + ' <' + n.tagName + '#' + (n.closest('[id]')?.id || ''));
  for (const n of [root, document.querySelector('#pages')])
    if (n && n.scrollWidth > n.clientWidth + 1) bad.push('page scrolls sideways ' + n.scrollWidth + '>' + n.clientWidth);
  const scrolls = (n) => { for (let p = n.parentElement; p && p !== document.body; p = p.parentElement)
    if (p.id !== 'pages' && /auto|scroll|hidden/.test(getComputedStyle(p).overflowX)) return true; return false; };
  for (const n of document.querySelectorAll('button,a,label,th,td,h1,h2,h3,p,span,b,select,summary,small')) {
    if (!seen(n) || n.closest('svg,[aria-hidden=true]') || n.closest('thead')?.clientHeight <= 1) continue;
    const r = n.getBoundingClientRect(), c = getComputedStyle(n), name = n.tagName + '.' + n.className + '#' + (n.closest('[id]')?.id || '') + ' ' + n.textContent.trim().slice(0, 40);
    if ((r.right > root.clientWidth + 1 || r.left < -1) && !scrolls(n) && c.position !== 'fixed') bad.push('outside ' + name);
    const words = document.createRange(); words.selectNodeContents(n);        // a badge may stick out of a button, its words may not
    if (c.overflowX === 'visible' && words.getBoundingClientRect().right <= r.right + 1) continue;
    if (n.matches('button,summary,th') && !n.title && n.scrollWidth > n.clientWidth + (n.matches('summary') ? 6 : 1)) bad.push('cut off ' + name);
  }
  return { said: [...new Set(said)], bad: [...new Set(bad)] };
}"""


@pytest.fixture
def site(filled):  # noqa: F811
    import uvicorn
    s, c, people, ids = filled
    # what people write is in English here, so any Chinese on a page is the page's own
    for t in s.db.all("SELECT id, result FROM tasks WHERE result IS NOT NULL"):
        s.db.run("UPDATE tasks SET result=? WHERE id=?",
                 json.dumps(json.loads(t["result"]) | {"final_text": "Build failed: see the log"}), t["id"])
    for n, t in enumerate(s.db.all("SELECT id FROM tasks")):
        s.db.run("UPDATE tasks SET title=?, prompt=? WHERE id=?", f"Sample task {n + 1}: export the weekly report",
                 "Add an export button to the report page.", t["id"])
    s.db.run("UPDATE merge_requests SET title='Sample merge' WHERE title IS NOT NULL")
    server = uvicorn.Server(uvicorn.Config(s.app, host="127.0.0.1", port=0, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until = time.time() + 30
    while not server.started and time.time() < until:
        time.sleep(0.05)
    try:
        yield s, c, f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}", ids
    finally:
        server.should_exit = True
        thread.join(10)


def opened(browser, site, who, width, route="", locale="en-US", words=None):
    s, _, base, _ = site
    ctx = browser.new_context(viewport={"width": width, "height": 900}, locale=locale, is_mobile=width == 390,
                              has_touch=width == 390, service_workers="block")
    if who:
        ctx.add_cookies([{"name": s.SESSION_COOKIE, "value": f"{who}@example.invalid", "url": base}])
    if words:
        ctx.route("**/admin/i18n/*.json*", words)
    p = ctx.new_page()
    p.set_default_timeout(20000)
    p.problems, p.asked = [], []
    p.on("pageerror", lambda e: p.problems.append(e.message))
    p.on("request", lambda r: p.asked.append(r.url))
    p.goto(base + "/admin" + ("#" + route if route else ""))
    return p


def settled(p, ms=1200):
    p.wait_for_selector("#bootStatus", state="detached")
    try:
        p.wait_for_load_state("networkidle", timeout=6000)
    except Exception:
        pass
    p.wait_for_timeout(ms)


def shot(p, name):
    if os.environ.get("I18N_SHOTS"):
        out = Path(os.environ["I18N_SHOTS"])
        out.mkdir(parents=True, exist_ok=True)
        p.screenshot(path=str(out / f"{name}.png"))


@pytest.mark.parametrize("width", [1440, 1280, 390])
@pytest.mark.parametrize("who", ["boss", "lead"])
def test_every_page_in_english(site, chrome, who, width):  # noqa: F811
    p = opened(chrome, site, who, width, PAGES[who][0])
    wrong = []
    for route in PAGES[who]:
        p.evaluate("(h) => { location.hash = h; }", route)
        settled(p)
        found = p.evaluate(LOOK)
        wrong += [f"{route}: {t}" for t in found["said"] + found["bad"]]
        shot(p, f"{who}-{re.sub('[^a-z]', '', route.split('=')[0])}-{width}")
    assert p.problems == []
    assert wrong == [], "\n" + "\n".join(wrong)
    p.context.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_room_for_longer_words(site, chrome, width):  # noqa: F811
    p = opened(chrome, site, "boss", width, PAGES["boss"][0], words=serve_longer)
    wrong = []
    for route in PAGES["boss"]:
        p.evaluate("(h) => { location.hash = h; }", route)
        settled(p, 600)
        if route == "settings":
            # Disk settings arrive separately. Check the machine type even on a slow load.
            buttons = p.locator("#diskLimits .sl > button")
            buttons.first.wait_for(state="visible")
            assert buttons.evaluate_all("all => all.every(b => b.scrollHeight <= b.clientHeight + 1)")
        wrong += [f"{route}: {t}" for t in p.evaluate(LOOK)["bad"]]
        shot(p, f"longer-{re.sub('[^a-z]', '', route.split('=')[0])}-{width}")
    assert p.problems == []
    assert wrong == [], "\n" + "\n".join(wrong)
    p.context.close()


@pytest.mark.parametrize("width", [1440, 1280, 390])
def test_home_and_sign_in_in_english(site, chrome, width):  # noqa: F811
    p = opened(chrome, site, None, width)
    p.wait_for_selector("#emailForm:not([hidden])")
    settled(p, 400)
    found = p.evaluate(LOOK)
    shot(p, f"home-{width}")
    p.evaluate("document.querySelector('#login .lgSteps')?.scrollIntoView()")
    shot(p, f"home-steps-{width}")
    assert p.evaluate("document.documentElement.lang") == "en" and p.title() == "ROAN OS · Task dispatch for a distributed agent compute pool"
    assert found == {"said": [], "bad": []}, found
    assert p.problems == []
    p.context.close()


# These actions now live in the workbench's More menu at all widths.
SETTINGS = """const menu = document.querySelector('#wbMenu');
  if (menu.hidden) document.querySelector('#wbMenuBtn').click();
  [...menu.querySelectorAll('button')].find(b => b.getClientRects().length && b.textContent.trim() === '%s').click();"""


DIALOGS = {   # name: (page, how to open it)
    "rename-member": ("workbench", "document.querySelector('#nameDialog').showModal()"),
    "ai-account": ("model-access", "document.querySelector('#maAccounts').click()"),
    "api-channel": ("model-access", "document.querySelector('#maAdd').click()"),
    "queue": ("devices", "[...document.querySelectorAll('button')].find(b => b.getClientRects().length && b.textContent === 'Queue diagnostics').click()"),
    "releases": ("overview", "document.querySelector('#releaseOpen').click()"),
    "add-terminal": ("devices", "document.querySelector('#addDevice').click()"),
    "slots": ("devices", "document.querySelector('#poolMode [data-view=map]').click(); document.querySelector('#slotRows button.editNum').click()"),
    "reserve": ("devices", "document.querySelector('#slotProjects button.editNum').click()"),
    "heavy": ("devices", "document.querySelector('#poolMode [data-view=map]').click(); document.querySelector('.heavyOpen').click()"),
    "device": ("devices", "document.querySelector('#workers .mname, #workers button').click()"),
    "connector": ("members", "document.querySelector('#addClient').click()"),
    "task": ("feed", "document.querySelector('#feed .item').click()"),
    "api-key": ("apientry", "document.querySelector('#aeNew, #aePage .aeKeys button, #aePage button.primary')?.click()"),
    "project-settings": ("workbench", SETTINGS.replace('%s', 'Project settings')),
    "personal-settings": ("workbench", SETTINGS.replace('%s', 'Personal settings')),
    "new-project": ("workbench", SETTINGS.replace('%s', 'New project')),
}


@pytest.mark.parametrize("width", [1440, 1280, 390])
def test_dialogs_in_english(site, chrome, width):  # noqa: F811
    wrong = []
    for name, (route, script) in DIALOGS.items():
        p = opened(chrome, site, "boss", width, route)
        settled(p, 300)
        if name == "device":
            p.wait_for_selector("#workers button", state="attached")
        until = time.time() + 15                        # on a busy machine the button comes with a later answer
        while True:
            try:
                p.evaluate("() => { " + script + " }")
                break
            except Exception as e:
                if time.time() < until:
                    p.wait_for_timeout(500)
                    continue
                wrong.append(f"{name}: not opened: {str(e)[:120]}")
                break
        settled(p, 500)
        found = p.evaluate(LOOK)
        wrong += [f"{name}: {t}" for t in found["said"] + found["bad"]] + [f"{name}: {e}" for e in p.problems]
        shot(p, f"dialog-{name}-{width}")
        p.context.close()
    assert wrong == [], "\n" + "\n".join(wrong)


def same(one, other, words):
    """Both pages say the same once their answers are in."""
    until = time.time() + 20
    while (diff := set(one.evaluate(words)) ^ set(other.evaluate(words))) and time.time() < until:
        one.wait_for_timeout(500)
    assert not diff


def test_switch_in_place_keeps_page_and_typed_text(site, chrome):  # noqa: F811
    s, _, base, _ = site
    p = opened(chrome, site, "lead", 1280, "workbench", locale="zh-CN")
    settled(p)
    assert not [u for u in p.asked if "/admin/i18n/" in u]          # a page in Chinese asks for no other language
    assert p.evaluate("document.documentElement.lang") == "zh-CN" and p.inner_text("#menu button.on .lbl") == "工作台"
    p.click("#wbMenuBtn")
    p.click("#wbEditName")
    p.fill("#nameInput", "已完成 任务 half typed")
    p.keyboard.press("Escape")
    p.select_option("#langSel", "en")
    expect(p.locator("html")).to_have_attribute("lang", "en")
    settled(p, 3000)
    assert p.evaluate("location.hash") == "#workbench" and p.inner_text("#menu button.on .lbl") == "Workbench"
    expect(p.locator("#nameInput")).to_have_value("已完成 任务 half typed")
    left = [t for t in p.evaluate(LOOK)["said"]]
    assert left == [], left
    assert s.db.one("SELECT ui_lang FROM members WHERE email='lead@example.invalid'")["ui_lang"] == "en"
    # the same as a page opened in English
    ways = """() => [...document.querySelectorAll('button,h1,h2,h3,label')].filter(n => n.checkVisibility() && !n.closest('#langSel'))
              .map(n => n.textContent.replace(/[0-9:.]+/g, '#').trim()).filter(Boolean)"""
    fresh = opened(chrome, site, "lead", 1280, "workbench", locale="zh-CN")   # another computer: the profile decides
    settled(fresh, 2000)
    assert fresh.evaluate("document.documentElement.lang") == "en"
    same(p, fresh, ways)
    p.select_option("#langSel", "zh")
    expect(p.locator("html")).to_have_attribute("lang", "zh-CN")
    settled(p, 3000)
    plain = opened(chrome, site, "lead", 1280, "workbench", locale="zh-CN")
    settled(plain, 2000)
    same(p, plain, ways)
    assert p.problems + fresh.problems + plain.problems == []


def test_switch_on_every_page_leaves_nothing_behind(site, chrome):  # noqa: F811
    p = opened(chrome, site, "boss", 1440, PAGES["boss"][0], locale="zh-CN")
    wrong = []
    for route in PAGES["boss"]:
        p.evaluate("(h) => { location.hash = h; }", route)
        settled(p, 500)
        for lang, tag in (("en", "en"), ("zh", "zh-CN")):
            p.select_option("#langSel", lang)
            expect(p.locator("html")).to_have_attribute("lang", tag)
            until = time.time() + 12                    # what the server says again comes with its next answers
            while lang == "en" and (left := p.evaluate(LOOK)["said"]) and time.time() < until:
                p.wait_for_timeout(500)
            wrong += [f"{route}: {t}" for t in left] if lang == "en" else []
    assert p.problems == []
    assert wrong == [], "\n" + "\n".join(wrong)


def test_signed_out_choice_is_kept_here(site, chrome):  # noqa: F811
    p = opened(chrome, site, None, 1280, locale="fr-FR")
    p.wait_for_selector("#emailForm:not([hidden])")
    assert p.evaluate("document.documentElement.lang") == "en"      # a language we do not have
    p.fill("#emailInput", "someone@example.invalid")
    p.select_option("#langSel", "zh")
    expect(p.locator("html")).to_have_attribute("lang", "zh-CN")
    assert p.input_value("#emailInput") == "someone@example.invalid"
    p.reload()
    p.wait_for_selector("#emailForm:not([hidden])")
    assert p.evaluate("[document.documentElement.lang, localStorage.ar_lang, document.querySelector('#langSel').value]") == [
        "zh-CN", "zh", "zh"]
    offered = p.eval_on_selector_all("#langSel option", "els => els.map(e => e.value)")
    assert offered == ["zh", *(lang for lang in ("en", "ko", "es") if lang == "en" or i18n.ready(lang))]   # one still in work is not offered
    p.select_option("#langSel", "en")
    expect(p.locator("html")).to_have_attribute("lang", "en")
    assert p.evaluate(LOOK)["said"] == [] and p.problems == []


def test_what_people_wrote_is_never_translated(site, chrome):  # noqa: F811
    s, _, _, ids = site
    s.db.run("UPDATE tasks SET title='已完成', prompt='取消' WHERE id=?", ids["ok"])
    s.db.run("UPDATE projects SET display_name='存储' WHERE name=?", PROJECT)
    s.db.run("UPDATE members SET name='管理员' WHERE email='bob@example.invalid'")
    p = opened(chrome, site, "boss", 1440, "feed")
    settled(p)
    assert p.locator("#feed .item", has_text="已完成").count() == 1
    p.evaluate("location.hash = 'members'")
    settled(p)
    page = p.inner_text("#membersView")
    assert "存储" in page and "管理员" in page
    assert p.problems == []


@pytest.mark.parametrize("width", [1280, 390])
def test_connect_and_download_pages_in_english(site, chrome, width, monkeypatch):  # noqa: F811
    s, c, base, _ = site
    monkeypatch.setenv("ROAN_IDE_DOWNLOADS", json.dumps({
        "mac": {"url": "https://example.invalid/a.dmg", "x64_url": "https://example.invalid/b.dmg", "version": "1.2.3"},
        "win": {"url": "https://example.invalid/c.exe", "version": "1.2.3"}}))
    phone = ("/admin/connect/mobile?state=abcdefgh12345678&code_challenge=" + "a" * 43
             + "&code_challenge_method=S256&redirect=life.roan.ide.mobile://auth")
    wrong = []
    for name, address in {"connect-ide": "/admin/connect/ide?state=abcdefgh&redirect=roan://auth", "connect-mobile": phone,
                          "ide-downloads": "/v1/ide/downloads", "ide-site": None}.items():
        p = opened(chrome, site, "lead", width) if address else chrome.new_page(viewport={"width": width, "height": 900})
        if address:
            assert p.goto(base + address, wait_until="networkidle").status == 200, name
        else:
            p.set_content(c.get("/", headers={"Host": "ide.roan.example.com", "Accept-Language": "en-US,en"}).text)
        p.wait_for_timeout(400)
        found = p.evaluate(LOOK)
        shot(p, f"{name}-{width}")
        assert p.evaluate("document.documentElement.lang") == "en", name
        wrong += [f"{name}: {t}" for t in found["said"] + found["bad"]]
        p.close()
    assert wrong == [], "\n" + "\n".join(wrong)
