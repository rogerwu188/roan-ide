"""the real ovLoadExtra (cut from admin.html) under a fake clock and a fake api():
a failing 最近失败 request (/v1/tasks?status=failed) is retried with a back-off, never in a loop with the redraw it
triggers; its Token answers are still kept; a dropped late answer frees `busy`; project and account switches never
show another choice's numbers."""
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright
from page_source import chinese

HTML = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))
START = "  // usage / all: undefined = loading, null = the request failed, else the server's answer.\n"
SNIPPET = HTML[HTML.index(START):HTML.index("  let ovLast = null;\n")]

HARNESS = """(() => {
  let view = "overview", myRole = "admin", planAdmin = false, myEmail = "a@x", curProject = "default", now = 1000000;
  Date.now = () => now;
  const calls = [], pending = [], mode = { failed: false, hold: false };
  let ovLast = [1], renders = 0;
  function paintOvUsage() {}
  const pq = (path) => curProject ? path + (path.includes("?") ? "&" : "?") + "project=" + encodeURIComponent(curProject) : path;
  const todayStart = () => "2026-01-01T00:00:00.000Z", parseTs = (s) => Date.parse(s) || 0;
  function answer(path, who) {
    if (path.startsWith("/v1/tasks")) { if (mode.failed) throw new Error("503"); return { tasks: [] }; }
    return { projects: [], daily: {}, tag: who + "|" + path };
  }
  async function api(path) {
    calls.push(path);
    const who = myEmail;
    if (mode.hold) return new Promise((res, rej) => pending.push(() => { try { res(answer(path, who)); } catch (e) { rej(e); } }));
    return answer(path, who);
  }
  function renderOvBoard() { renders++; if (renders > 50) throw new Error("render loop"); ovLoadExtra(false); }
  %s
  const settle = () => new Promise((r) => setTimeout(r, 30));
  window.h = {
    calls, mode, settle,
    load: async (force) => { ovLoadExtra(!!force); await settle(); },
    release: async () => { pending.splice(0).forEach((f) => f()); await settle(); },
    set: (k, v) => { if (k === "email") myEmail = v; else if (k === "project") curProject = v; else if (k === "now") now = v; },
    get now() { return now; },
    get ex() { return JSON.parse(JSON.stringify(ovExtra)); },
    get renders() { return renders; },
    failedCalls: () => calls.filter((c) => c.startsWith("/v1/tasks?status=failed")).length,
  };
})();"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch(channel="chrome")
        yield b
        b.close()


@pytest.fixture
def page(browser):
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_content("<html><body></body></html>")
    page.add_script_tag(content=HARNESS % SNIPPET)
    yield page
    assert not errors, errors
    page.close()


def tick(page, ms):   # the page redraws the overview every 4 s; each redraw calls ovLoadExtra(false)
    page.evaluate("ms => h.set('now', h.now + ms)", ms)
    page.evaluate("h.load(false)")


def test_failed_list_503_no_loop_backoff_and_tokens_kept(page):
    page.evaluate("h.mode.failed = true")
    page.evaluate("h.load(false)")
    page.wait_for_timeout(200)
    assert page.evaluate("h.failedCalls()") == 1              # one request, not a loop with renderOvBoard
    assert page.evaluate("h.calls.length") == 5               # recent and failed tasks, costs and two scoped token requests
    ex = page.evaluate("h.ex")
    assert ex["usage"]["tag"] == "a@x|/v1/stats/usage?days=7&overview=true&project=default"
    assert ex["all"]["tag"] == "a@x|/v1/stats/usage?days=7&overview=true"   # Token answers shown though the list failed
    assert ex["busy"] is None and ex["errors"] == 1 and ex["at"] == 0
    # two minutes of redraws every 4 s while the list keeps failing: back-off 5, 10, 20, 40, 60 s
    for _ in range(30):
        tick(page, 4000)
    n = page.evaluate("h.failedCalls()")
    assert 3 <= n <= 6, n                                     # still retrying, never every redraw (31 redraws)
    assert page.evaluate("h.ex.errors") == n
    gap = page.evaluate("h.ex.next - h.now")
    assert 0 < gap <= 60000
    # it recovers: the next allowed try succeeds and the normal 20 s refresh comes back
    page.evaluate("h.mode.failed = false")
    tick(page, 61000)
    ex = page.evaluate("h.ex")
    assert ex["at"] > 0 and ex["errors"] == 0 and ex["fails"] == []
    before = page.evaluate("h.failedCalls()")
    tick(page, 4000)
    assert page.evaluate("h.failedCalls()") == before
    assert page.evaluate("h.renders") < 50


def test_dropped_answer_frees_busy_after_switching_back(page):
    page.evaluate("h.mode.hold = true; h.set('project', 'multiagent')")
    page.evaluate("h.load(false)")
    assert page.evaluate("h.ex.busy") == "a@x\nmultiagent"
    page.evaluate("h.set('project', 'default')")             # switched while multiagent is loading, no redraw yet
    page.evaluate("h.mode.hold = false")
    page.evaluate("h.release()")                             # multiagent's late answer: dropped
    ex = page.evaluate("h.ex")
    assert ex["busy"] is None and "usage" not in ex          # freed; nothing of multiagent stored
    page.evaluate("h.set('project', 'multiagent')")          # back again: loads, not stuck on 加载中
    n = page.evaluate("h.calls.length")
    page.evaluate("h.load(false)")
    assert page.evaluate("h.calls.length") == n + 5
    ex = page.evaluate("h.ex")
    assert ex["key"] == "a@x\nmultiagent" and ex["busy"] is None
    assert ex["usage"]["tag"] == "a@x|/v1/stats/usage?days=7&overview=true&project=multiagent"


def test_project_and_account_switches_never_mix(page):
    page.evaluate("h.mode.hold = true")
    page.evaluate("h.load(false)")                           # a@x, default: held
    page.evaluate("h.set('project', 'multiagent')")
    page.evaluate("h.load(false)")                           # a@x, multiagent: held
    page.evaluate("h.set('email', 'b@x')")
    page.evaluate("h.load(false)")                           # b@x, multiagent: held
    ex = page.evaluate("h.ex")
    assert ex["key"] == "b@x\nmultiagent" and "usage" not in ex   # loading (undefined), nothing carried over
    page.evaluate("h.mode.hold = false")
    page.evaluate("h.release()")                             # all three answer; only the last one counts
    ex = page.evaluate("h.ex")
    assert ex["key"] == "b@x\nmultiagent" and ex["busy"] is None
    assert ex["usage"]["tag"] == "b@x|/v1/stats/usage?days=7&overview=true&project=multiagent"
    assert ex["all"]["tag"] == "b@x|/v1/stats/usage?days=7&overview=true"
    assert ex["billing"]["tag"] == "b@x|/v1/stats/usage?days=1&project=multiagent"
    assert len([url for url in page.evaluate("h.calls") if "overview=true" in url]) == 6
    # a failing list for one choice does not hold back another: the back-off belongs to its project and account
    page.evaluate("h.mode.failed = true")
    tick(page, 21000)
    assert page.evaluate("h.ex.errors") == 1
    page.evaluate("h.mode.failed = false; h.set('project', 'default')")
    n = page.evaluate("h.failedCalls()")
    page.evaluate("h.load(false)")
    assert page.evaluate("h.failedCalls()") == n + 1
    ex = page.evaluate("h.ex")
    assert ex["key"] == "b@x\ndefault" and ex["errors"] == 0 and ex["at"] > 0
