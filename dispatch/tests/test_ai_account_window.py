"""AI-ACCOUNT: the unified 「接入模型订阅号」 window (Claude Code / Codex / Gemini on one terminal).

Synthetic only: the page's own renderers and event handlers run in an isolated Chromium page against fixtures
stubbed at the transport (no service, login, worker, CLI or real account). It covers:
- the 终端池 #devices button (members and project owners; an admin has 模型接入 → 订阅号 instead) and the 工位图 Gemini line (reported and unreported, mouse and
  keyboard) opening the same window, locked/preselected to that machine and Gemini; 改 keeps its own action
- the original gemSetup / 我的机器 entry opening the same window
- step 1 terminal + service choice (Claude Code / Codex / Gemini), step 2 real reported state and copyable
  secret-free commands / official install link / real model field, step 3 refresh result
- offline, unauthorized (reason only, no private state), connected, unreported (never asserted as 未安装),
  polling keeping focus and choices, refresh, fallback after a machine disappears / account switch, close refocus
- narrow and desktop widths without overflow
"""
import re
import shutil
from pathlib import Path

import pytest
from page_source import chinese

pw = pytest.importorskip("playwright.sync_api")

from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: E402,F401
from test_devices2_layout import open_rows  # noqa: E402

PAGE = (Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text(encoding="utf-8")
HTML = chinese(PAGE)

HARNESS = r"""
  document.getElementById("bootStatus").remove();
  myEmail = "owner@example.invalid"; curProject = "demo"; view = "devices"; signedIn = true;
  const main = el("main"); document.body.append(main);
  const devPage = document.querySelector('.page[data-page="devices"]');
  devPage.hidden = false; main.append(devPage);
  const hostsBox = $("#wbHosts"); hostsBox.hidden = false; main.append(hostsBox);
  window.writes = [];
  const EMPTY_SLOTS = () => ({ total: 0, by_adapter: {}, running: 0, queued: 0, longest_wait_s: null,
    reserved_sum: 0, reserved_total: 0, projects: [], machines: [], scoped: false });
  window.stub = { workers: [], slots: EMPTY_SLOTS(), projects: [{ name: "demo", display_name: "演示", archived_at: null,
    reserved_slots: 0, color: "#3b82f6", trusted: false }] };
  api = async (path, opts = {}) => {
    const method = (opts.method || "GET").toUpperCase();
    if (method !== "GET") {
      window.writes.push([method, path, opts.body || null]);
      const own = path.endsWith("/gemini") && window.stub.workers.find((w) => path === "/v1/workers/" + w.id + "/gemini")?.gemini_site;
      if (own && !window.stub.refuse) return Object.assign(own, { enabled: opts.body.enabled });
      throw Error("captured");
    }
    if (path === "/v1/pool/summary") return { public_total: 0, public_online: 0, public_usable: 0, private_usable: 0 };
    if (path === "/v1/projects") return { projects: window.stub.projects };
    if (path === "/v1/project-sessions") return { sessions: [] };
    if (path === "/v1/workers") return { workers: window.stub.workers, shared_token: {}, server: {} };
    if (path.startsWith("/v1/facets")) return { me: myEmail, submitters: [], clients: [], targets: [] };
    if (path.startsWith("/v1/stats/usage")) return { daily: {}, projects: [] };
    if (path.startsWith("/v1/stats")) return { project_usage: [], running: 0, queued: 0, done_since: 0 };
    if (path.startsWith("/v1/inbox")) return { staff: [], targets: [] };
    if (path === "/v1/slots") return window.stub.slots;
    if (path.startsWith("/v1/tasks")) return { tasks: [] };
    if (path === "/v1/members") return { members: [] };
    if (path.startsWith("/v1/projects/")) return { version: 3, global: {}, effective: {}, overrides: {} };
    const extra = window.stub.extra?.[path];
    if (extra?.status) throw Object.assign(Error("refused"), extra);
    if (extra) return extra;
    throw Error("unstubbed " + path);
  };
  window.mkWorker = (o) => ({
    id: o.id || ("w-" + o.host), host: o.host, name: o.name || ("w-" + o.host), worker_label: o.label || o.host,
    num: o.num ?? null, wnum: null, status: o.status || "online", heartbeat_age_s: o.age ?? 1,
    adapters: o.adapters || ["claude_code", "codex"], usage: o.usage || [],
    slots: o.slots || [], executor_capacity: o.capacity || [],
    machine: { title: o.title || o.host, pool_label: "在池", pool_state: "public", icon: "ti-server" },
    gemini_setup: o.gemini_setup, gemini_status: o.gemini_status, gemini_site: o.gemini_site,
  });
  window.mkGroup = (adapter, o = {}) => ({ adapter, installed: o.installed !== false, usable: o.usable !== false,
    slots: o.slots ?? 5, running: o.running ?? 0, free: o.free ?? ((o.slots ?? 5) - (o.running ?? 0)),
    cells: [], stop_label: o.stop_label, health_label: o.health_label, status_label: o.status_label });
  window.mkMachine = (host, workers, groups, o = {}) => ({
    host, num: o.num ?? null, online: o.online !== false, workers: workers.map((w) => w.id),
    machine: { title: o.title || host, pool_label: "在池", pool_state: "public", icon: "ti-server" },
    groups, slot_total: 0, heavy_slot_total: 0, slot_running: 0, heavy_running: 0, heavy_limit: 0,
  });
  window.slotsOf = (machines) => ({ ...EMPTY_SLOTS(), machines });
  window.paint = (workers, slots, opts = {}) => {
    window.stub.workers = workers;
    window.stub.slots = slots || EMPTY_SLOTS();
    const ws = workers.map(workerView);
    workersFetchedAt = performance.now();
    renderWorkers(ws);
    (window.stub.slots.machines || []).forEach((m) => filterGemGroups(m, ws));
    renderSlots(window.stub.slots, []);
    renderHosts({ email: opts.wbEmail || myEmail,
      machines: (window.stub.slots.machines || []).filter((m) => !opts.wbHosts || opts.wbHosts.includes(m.host)) });
    return ws;
  };
  window.aiNow = () => ({ open: $("#gemGuide").open, host: ai.host, service: ai.service, lockHost: ai.lockHost,
    lockService: ai.lockService, msg: ai.msg });
  window.refreshNow = () => refresh();
  window.syncNow = () => aiSync();
  window.setRole = (role) => { myRole = role;
    document.body.classList.toggle("member", role === "member"); document.body.classList.toggle("owner", role === "owner"); };
  window.setEmail = (email) => { myEmail = email; };
})();
</script></body></html>"""


@pytest.fixture(scope="module")
def browser(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("downloads")
    with pw.sync_playwright() as playwright:
        candidates = [shutil.which(name) for name in ("google-chrome", "chromium", "chromium-browser")]
        candidates += ["/usr/bin/google-chrome", "/opt/google/chrome/chrome",
                       "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
        candidates = [p for p in candidates if p and Path(p).exists()]
        if Path(playwright.chromium.executable_path).exists():
            candidates.append(playwright.chromium.executable_path)
        launched = None
        for path in candidates:
            try:
                launched = playwright.chromium.launch(executable_path=path, downloads_path=tmp_path,
                                                      args=["--disable-background-networking"])
                break
            except Exception:
                continue
        if launched is None:
            pytest.skip("requires Chromium or Google Chrome")
        yield launched
        launched.close()


@pytest.fixture
def page(browser):
    tab = browser.new_page(viewport={"width": 1280, "height": 860}, service_workers="block", locale="zh-CN")
    errors = []
    tab.on("pageerror", lambda e: errors.append(str(e)))
    html = PAGE.split("  (async () => {  // boot:")[0] + HARNESS
    tab.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html)
              if route.request.is_navigation_request() else route.abort())
    tab.goto("https://main.invalid/admin")
    assert not errors
    yield tab
    tab.context.close()
    assert not errors, errors


def fixture_workers():
    """Two machines: a connected personal Gemini worker (owner), and an older shared worker without Gemini."""
    ok = dict(health="ok", account_type="subscription", active_model="gemini-fixture-1", exec_mode="cli")
    connected = dict(
        id="w-a", host="a-host", gemini_setup=True, adapters=["claude_code", "codex", "gemini"],
        usage=[dict(adapter="claude_code", health="ok", usable=True, health_label="可用"),
               dict(adapter="codex", health="auth", usable=False, health_label="未登录"),
               dict(adapter="gemini", **ok)],
        slots=[dict(adapter="gemini", slots=5, running=1)],
        capacity=[dict(adapter="claude_code", total=5, running=0, free=5, usable=True),
                  dict(adapter="codex", total=5, running=0, free=5, usable=False),
                  dict(adapter="gemini", total=5, running=1, free=4, usable=True)],
    )
    connected["gemini_site"] = dict(supported=True, enabled=None, own_settings=True, model="gemini-site-default", models=["gemini-account-1"])
    plain = dict(id="w-b", host="b-host", gemini_setup=True, adapters=["claude_code", "codex"], usage=[],
                 gemini_site=dict(supported=True, enabled=None, own_settings=False, model="gemini-site-default", models=[]))
    return connected, plain


def paint_standard(page):
    page.evaluate("""([a, b]) => {
      const wa = mkWorker(a), wb = mkWorker(b);
      const ga = [mkGroup('claude_code'), mkGroup('codex'), mkGroup('gemini', { slots: 5, running: 1, free: 4 })];
      const gb = [mkGroup('claude_code'), mkGroup('codex')];
      window.paint([wa, wb], slotsOf([mkMachine('a-host', [wa], ga, { num: 1 }),
                                      mkMachine('b-host', [wb], gb, { num: 2 })]));
    }""", list(fixture_workers()))


def test_markup_and_endpoints():
    dev = HTML.split('<div class="page" data-page="devices" hidden>', 1)[1].split('<div class="page"', 1)[0]
    assert re.search(r'id="poolAccount" class="adminOnly">接入订阅账号</button>', dev)
    assert re.search(r'id="aiAccountBtn" class="readonly"[^>]*>接入订阅账号</button>', dev)
    assert dev.index('id="poolAccount"') < dev.index('id="addDevice"')
    assert re.search(r'id="addDevice"[^>]*>.*<span>添加终端</span></button>', dev)
    dlg = HTML.split('<dialog id="gemGuide"', 1)[1].split("</dialog>", 1)[0]
    for step in ("1 / 4", "2 / 4", "3 / 4", "4 / 4"):
        assert step in dlg
    assert 'id="aiMachine"' in dlg and 'id="aiService"' in dlg and 'id="gemRefresh"' in dlg and 'id="aiClose"' in dlg
    for value in ("claude_code", "codex", "gemini"):
        assert f'<option value="{value}"' in dlg
    # one endpoint, the owner's own Gemini switch, and no credential field
    window = HTML.split("const AI_NAMES", 1)[1].split("function gemSlotControl", 1)[0]
    assert window.count("/v1/") == 1 and '"/v1/workers/" + encodeURIComponent(w.id) + "/gemini"' in window
    assert "AGENT_RUNTIME_GEMINI" not in window and "localStorage" not in window and "sessionStorage" not in window
    assert "gemini_personal_v1" not in window
    assert 'type: "password"' not in window
    for official in ("https://antigravity.google/download", "https://docs.claude.com/en/docs/claude-code/setup",
                     "https://github.com/openai/codex"):
        assert official in window
    # the 工位图 Gemini line opens the same window on the same machine and Gemini, without a nested <button>
    js = HTML.split("const RESERVED_GROUPS", 1)[1].split("function slotGroup(", 1)[0]
    assert "button" not in js and "gemEntryProps" in js


def slot_map(page):
    """终端池 opens in the simple view; the per-machine Gemini lines are in the 工位图 view."""
    page.locator('#poolMode [data-view="map"]').click()
    open_rows(page)


def quota_details(page, wid):
    """The machine's own Gemini entry sits in 详情 → 额度."""
    card = page.locator(f'#workers .dev[data-wid="{wid}"]')
    if not card.locator('[data-tab="quota"]').count():
        card.locator("button.r").click()
    card.locator('[data-tab="quota"]').click()


def test_devices_button_by_role(page):
    paint_standard(page)
    btn = page.locator("#aiAccountBtn")
    assert btn.is_hidden() and page.locator("#addDevice").is_visible()      # admin
    for role in ("member", "owner"):
        page.evaluate("role => setRole(role)", role)
        assert btn.is_visible() and page.locator("#addDevice").is_hidden(), role
    page.evaluate("setRole('admin')")
    assert btn.is_hidden()
    # the machine card keeps its own entry in either role
    quota_details(page, "w-b")
    assert page.locator('#workers .dev[data-wid="w-b"] .gemSetup').is_visible()


@pytest.mark.parametrize("role", ["admin", "member"])
def test_machine_card_refocus(page, role):
    """Closing goes back to the control that opened the window, never to the hidden 终端池 button."""
    page.evaluate("role => setRole(role)", role)
    paint_standard(page)
    entry = page.locator('#workers .dev[data-wid="w-b"] .gemSetup')
    quota_details(page, "w-b")
    focused = "document.activeElement.className + '@' + document.activeElement.closest('.dev')?.dataset.wid"
    entry.click()
    page.locator("#aiClose").click()
    page.wait_for_function(focused + ' === "gemSetup@w-b"', timeout=5000)
    # a poll redraws the card while the window is open: its new entry takes the focus
    entry.click()
    paint_standard(page)
    page.keyboard.press("Escape")
    page.wait_for_function(focused + ' === "gemSetup@w-b"', timeout=5000)
    # Gemini got connected meanwhile, so the entry is gone: the same card keeps the focus
    entry.click()
    page.evaluate("""a => window.paint([mkWorker({ ...a, id: "w-b", host: "b-host" })])""", fixture_workers()[0])
    assert entry.count() == 0
    page.keyboard.press("Escape")
    page.wait_for_function(focused + ' === "r@w-b"', timeout=5000)
    # the whole machine is gone: a button this role can see in the page header
    paint_standard(page)
    entry.click()
    page.evaluate("window.paint([])")
    page.keyboard.press("Escape")
    # The dialog reports its close in a later turn of the event loop.
    page.wait_for_function("id => document.activeElement.id === id", timeout=5000,
                           arg="addDevice" if role == "admin" else "aiAccountBtn")


def test_workbench_refocus_after_machine_cards_redraw(page):
    page.evaluate("""plain => {
      const workers = ["a-host", "b-host"].map(host => mkWorker({...plain, host, id: "w-" + host}));
      window.paint(workers, slotsOf(workers.map(w => mkMachine(w.host, [w], []))));
    }""", fixture_workers()[1])
    entry = page.locator("#wbHosts .wbHost", has_text="b-host").locator(".gemSetup")
    entry.click()
    page.evaluate("window.paint(stub.workers, stub.slots)")
    page.keyboard.press("Escape")
    pw.expect(entry).to_be_focused()


def test_devices_button_and_service_switch(page):
    page.evaluate("setRole('member')")
    paint_standard(page)
    btn = page.locator("#aiAccountBtn")
    assert btn.is_visible() and btn.inner_text() == "接入订阅账号"
    btn.click(timeout=2000)
    dlg = page.locator("#gemGuide")
    assert dlg.is_visible()
    assert page.evaluate("aiNow().open") is True
    assert page.evaluate("aiNow().host") == ""
    assert page.locator("#aiMachine").input_value() == ""
    assert page.locator("#aiMachine option").count() == 3           # placeholder + two machines
    assert page.locator("#aiPickNote").inner_text() == "请选择终端。"
    assert page.locator("#aiState").inner_text() == "" and page.locator("#aiGuide").inner_text() == ""
    assert page.locator("#aiService option").all_text_contents() == ["Claude", "Codex（GPT）", "Gemini"]
    assert page.locator("#aiService").input_value() == "claude_code"
    assert "Claude" in page.locator("#gemTitle").inner_text()
    assert "仅本人" not in dlg.inner_text()
    page.locator("#aiService").select_option("gemini")
    # Gemini follows the same steps
    page.locator("#aiMachine").select_option("a-host")
    assert "Gemini" in page.locator("#aiState").inner_text()
    assert "未验证" in page.locator("#aiState").inner_text()
    assert page.locator("#aiPersonalCheck").is_checked()            # this terminal already runs this person's Gemini
    assert page.locator("#aiGuide").inner_text().find("agy login") >= 0
    page.locator("#aiService").select_option("claude_code")
    guide = page.locator("#aiGuide")
    guide.locator(".aiChecks summary").click()
    assert "Claude Code" in guide.inner_text() and "claude --version" in guide.inner_text()
    assert guide.locator("a").get_attribute("href") == "https://docs.claude.com/en/docs/claude-code/setup"
    assert "可接收任务" in page.locator("#aiState").inner_text()
    page.locator("#aiService").select_option("codex")
    guide.locator(".aiChecks summary").click()
    assert "codex login" in guide.inner_text() and "codex --version" in guide.inner_text()
    assert "登录失效" in page.locator("#aiState").inner_text() and "暂停接收任务" in page.locator("#aiResult").inner_text()
    assert guide.locator("a").get_attribute("href") == "https://github.com/openai/codex"
    page.locator("#aiService").select_option("gemini")
    guide.locator(".aiChecks summary").click()
    assert "agy --version" in guide.inner_text()
    assert guide.locator("a").count() == 1
    assert guide.locator("a").get_attribute("href") == "https://antigravity.google/download"
    # closing returns focus to the button that opened the window
    page.locator("#aiClose").click()
    assert not dlg.is_visible()
    assert page.evaluate("document.activeElement && document.activeElement.id") == "aiAccountBtn"
    assert not page.evaluate("writes.length")


def test_slot_map_entries_mouse_and_keyboard(page):
    paint_standard(page)
    slot_map(page)
    dlg = page.locator("#gemGuide")
    row_a = page.locator('#slotRows .slrow[data-host="a-host"]')
    gem_a = row_a.locator('.sgroup[data-adapter="gemini"]')
    assert gem_a.get_attribute("role") == "button" and gem_a.get_attribute("tabindex") == "0"
    # clicking the 改 control keeps its own action and does not open the AI window
    gem_a.locator(".gl > button").click()
    assert not dlg.is_visible()
    page.keyboard.press("Escape")
    gem_a.click()
    assert dlg.is_visible()
    state = page.evaluate("aiNow()")
    assert state["host"] == "a-host" and state["service"] == "gemini"
    assert state["lockHost"] is True and state["lockService"] is True
    assert page.locator("#aiMachine").input_value() == "a-host"
    assert page.locator("#aiMachine").is_disabled() and page.locator("#aiService").is_disabled()
    assert "已选择" in page.locator("#aiPickNote").inner_text()
    assert "未验证" in page.locator("#aiState").inner_text()
    assert "可接收任务" in page.locator("#aiResult").inner_text()
    assert "占用 1/5" in page.locator("#aiState").inner_text()
    assert "gemini-fixture-1" not in page.locator("#aiGuide").inner_text()
    # Escape closes and returns focus to the Gemini line of that machine
    page.keyboard.press("Escape")
    assert not dlg.is_visible()
    page.wait_for_function("document.activeElement?.dataset.adapter === 'gemini'", timeout=5000)     # the close event comes a turn later
    # the unreported Gemini line is keyboard reachable and opens the same window locked to its machine
    ph = page.locator('#slotRows .slrow[data-host="b-host"] .sgroup.unreported[data-reserved="gemini"]')
    assert ph.get_attribute("role") == "button" and ph.get_attribute("tabindex") == "0"
    ph.focus()
    page.keyboard.press("Enter")
    assert dlg.is_visible() and page.evaluate("aiNow().host") == "b-host"
    assert page.locator("#aiMachine").input_value() == "b-host"
    page.locator("#aiPersonalCheck").check()
    said(page, "已启用")                                             # saved and the page read again
    state_text = page.locator("#aiState").inner_text()
    assert "未上报" in state_text and "未安装" not in state_text
    assert "缺少组件" not in state_text and "未启用 · 工位 0" not in state_text
    page.keyboard.press("Escape")
    page.wait_for_function("document.activeElement?.dataset.reserved === 'gemini'", timeout=5000)
    # the workbench 我的机器 gemSetup opens the same window on that machine and Gemini (here the one needing setup)
    assert page.locator("#wbHosts .gemSetup").count() == 1
    page.locator("#wbHosts .gemSetup").first.click()
    assert dlg.is_visible() and page.evaluate("aiNow().host") == "b-host"
    assert page.locator("#aiService").input_value() == "gemini"
    page.keyboard.press("Escape")


def test_offline_unauthorized_and_private_state(page):
    ok = dict(health="ok", account_type="subscription", active_model="gemini-secret-model", exec_mode="cli")
    unauthorized = dict(
        id="w-u", host="u-host", gemini_setup=False, adapters=["codex", "gemini"],
        gemini_status={"code": "no_enrollment", "text": "请重新登记终端。"},
        usage=[dict(adapter="codex", health="ok", usable=True, health_label="可用"),
               dict(adapter="gemini", **ok, pct=66)],
        capacity=[dict(adapter="gemini", total=5, running=0, free=5, usable=True)],
    )
    offline = dict(
        id="w-o", host="o-host", gemini_setup=True, adapters=["gemini"],
        usage=[dict(adapter="gemini", **dict(ok, health="quota"), quota_recovery_at="2099-01-01T00:00:00Z")],
        capacity=[dict(adapter="gemini", total=2, running=0, free=2, usable=False)],
    )
    page.evaluate("""([u, o]) => {
      const wu = mkWorker(u), wo = mkWorker(o);
      window.paint([wu, wo], slotsOf([
        mkMachine('u-host', [wu], [mkGroup('codex')], { num: 1 }),
        mkMachine('o-host', [wo], [mkGroup('gemini', { slots: 2, usable: false, stop_label: '额度用尽' })], { num: 2, online: false }),
      ]));
    }""", [unauthorized, offline])
    dlg = page.locator("#gemGuide")
    slot_map(page)
    page.locator('#slotRows .slrow[data-host="u-host"] .sgroup.unreported[data-reserved="gemini"]').click()
    note = page.locator("#aiPickNote").inner_text()
    assert "请重新登记终端。" in note
    assert page.locator("#aiPersonal").is_hidden() and page.locator("#gemRefresh").is_disabled()
    assert page.locator("#aiState").inner_text() == page.locator("#aiGuide").inner_text() == ""
    for secret in ("gemini-secret-model", "环境检查通过", "占用", "剩余 66%", "额度", "gemini-fixture"):
        assert secret not in page.locator("#gemGuide").inner_text(), secret
    # no private group/usage drawn for the unauthorized caller either
    assert page.locator('#slotRows .slrow[data-host="u-host"] .sgroup[data-adapter="gemini"]').count() == 0
    page.keyboard.press("Escape")
    # offline machine: the last report is shown, but it is clearly offline and not taking orders
    page.locator('#slotRows .slrow[data-host="o-host"] .sgroup[data-adapter="gemini"]').click()
    state = page.locator("#aiState").inner_text()
    assert "离线" in state and "终端离线" in state
    assert "终端离线" in page.locator("#aiResult").inner_text()
    page.keyboard.press("Escape")


def open_gemini(page, worker):
    page.evaluate("setRole('member')")
    page.evaluate("stub.extra = {'/v1/settings/model-policy': {status: 403}, '/v1/models': {adapters: []}}")
    page.evaluate("w => window.paint([mkWorker(w)], slotsOf([mkMachine(w.host, [mkWorker(w)], [])]))", worker)
    page.locator("#aiAccountBtn").click()
    page.locator("#aiMachine").select_option(worker["host"])
    assert page.locator("#aiPersonal").is_hidden()                 # only Gemini asks
    page.locator("#aiService").select_option("gemini")


def said(page, text, where="#aiResult"):
    page.wait_for_function("([where, text]) => document.querySelector(where).innerText.includes(text)", arg=[where, text], timeout=5000)


def test_gemini_same_steps_after_enabling(page):
    open_gemini(page, fixture_workers()[1])
    guide, tick, check = page.locator("#aiGuide"), page.locator("#aiPersonalCheck"), page.locator("#gemRefresh")
    assert page.locator("#aiPersonal").inner_text().split("\n")[0] == "确认这是我的账号"
    assert "团队使用" not in page.locator("#gemGuide").inner_text()
    assert page.locator("#aiPersonal button").count() == 0         # a member cannot add a channel
    assert not tick.is_checked() and check.is_disabled() and guide.inner_text() == ""
    tick.check()
    said(page, "已启用，约 1 分钟后生效")
    assert page.evaluate("writes") == [["POST", "/v1/workers/w-b/gemini", {"enabled": True, "own_account": True}]]
    assert tick.is_checked() and check.is_enabled()
    assert page.locator("#aiGuide pre:visible").all_text_contents() == ["agy login"]
    assert "启用后约 1 分钟可查看结果" in page.locator("#aiResult").inner_text()
    guide.locator("summary").click()
    assert "curl -fsSL https://antigravity.google/cli/install.sh | bash" in guide.inner_text()
    # commands are copyable and hold no secret; nothing is stored in the browser
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin="https://main.invalid")
    guide.locator(".aiLoginCommands button").first.click()
    assert page.evaluate("navigator.clipboard.readText()") == "agy login"
    assert not page.evaluate("Object.keys(localStorage).some(k => /gemini|model|ai/i.test(k))")
    # the check says it is not installed: the install command comes first, unfolded
    page.evaluate("""() => { stub.workers = [mkWorker({ id: "w-b", host: "b-host", gemini_setup: true, adapters: ["claude_code", "codex", "gemini"],
      usage: [{ adapter: "gemini", health: "missing" }], gemini_site: { supported: true, enabled: true, own_settings: false, model: "gemini-x", models: [] } })];
      return refreshNow(); }""")
    page.wait_for_function("document.querySelector('#aiGuide .aiInstall')", timeout=5000)
    assert page.locator("#aiGuide pre:visible").all_text_contents() == [
        "curl -fsSL https://antigravity.google/cli/install.sh | bash", "agy --version", "agy login"]
    assert page.locator("#aiModelsSec").is_hidden()
    for service in ("gemini", "claude_code", "codex"):
        page.locator("#aiService").select_option(service)
        assert "AGENT_RUNTIME" not in page.locator("#gemGuide").text_content() and "worker.gemini" not in page.locator("#gemGuide").text_content()
    # another terminal has its own answer
    page.locator("#aiService").select_option("gemini")
    page.evaluate("""() => { stub.workers.push(mkWorker({ host: 'c-host', gemini_setup: true, adapters: ['codex'],
      gemini_site: { supported: true, enabled: null, own_settings: false, model: null, models: [] } })); return refreshNow(); }""")
    page.wait_for_function("document.querySelectorAll('#aiMachine option').length === 3", timeout=5000)
    assert tick.is_checked()
    page.locator("#aiMachine").select_option("c-host")
    assert not tick.is_checked() and guide.inner_text() == ""
    assert page.evaluate("writes.length") == 1
    page.locator("#aiClose").click()


def test_the_switch_when_refused_on_old_and_set_on_the_machine(page):
    connected, plain = fixture_workers()
    tick, note, guide = page.locator("#aiPersonalCheck"), page.locator("#aiPickNote"), page.locator("#aiGuide")
    open_gemini(page, plain)                 # the server says no: nothing looks switched on
    page.evaluate("stub.refuse = true")
    tick.click()
    said(page, "保存失败：captured", "#aiPickNote")
    assert not tick.is_checked() and tick.is_enabled() and guide.inner_text() == ""
    page.evaluate("stub.refuse = false; writes.length = 0")
    page.locator("#aiClose").click()
    open_gemini(page, dict(plain, gemini_site=dict(plain["gemini_site"], enabled=True, models=["gemini-account-1", "<b>"])))
    assert tick.is_checked() and "agy login" in guide.inner_text()
    assert page.locator("#aiGemModels").count() == 0 or "gemini-account-1" in page.locator("#aiGemModels").inner_text()
    tick.click()                             # off at once: no new tasks
    said(page, "已停用", "#aiPickNote")
    assert page.evaluate("writes") == [["POST", "/v1/workers/w-b/gemini", {"enabled": False, "own_account": False}]]
    assert not tick.is_checked() and guide.inner_text() == "" and page.locator("#aiState").inner_text() == ""
    page.locator("#aiClose").click()
    open_gemini(page, dict(plain, gemini_site=dict(plain["gemini_site"], supported=False)))
    assert tick.is_disabled() and not tick.is_checked() and "自动升级" in note.inner_text()
    page.locator("#aiClose").click()
    open_gemini(page, connected)             # set up on the machine itself: still counts, and may be turned off here
    assert tick.is_checked() and tick.is_enabled() and "agy login" in guide.inner_text()
    assert page.locator("#aiGemModels").inner_text() == "可用模型：gemini-account-1"
    page.locator("#aiClose").click()


def test_polling_keeps_focus_and_choice_and_refresh(page):
    paint_standard(page)
    page.evaluate("document.querySelector('#aiAccountBtn').click()")   # admins open it from 模型接入
    page.locator("#aiService").select_option("gemini")
    page.locator("#aiMachine").select_option("a-host")
    page.locator("#aiGuide summary").click()
    page.locator("#aiGuide summary").focus()
    # a poll arrives with a new real report (Gemini quota exhausted, Codex signed in): the open window updates,
    # keeps the open fold with its focus and the machine/service choice
    a, b = fixture_workers()
    a = dict(a, usage=[dict(u, **({"health": "quota", "usable": False, "health_label": "额度用尽"} if u["adapter"] == "gemini" else {}))
                       for u in a["usage"]])
    page.evaluate("""([a, b]) => {
      const wa = mkWorker(a), wb = mkWorker(b);
      window.stub.workers = [a, b];
      window.stub.slots = slotsOf([
        mkMachine('a-host', [wa], [mkGroup('claude_code'), mkGroup('codex'),
          mkGroup('gemini', { slots: 5, running: 1, free: 4, usable: false, stop_label: '额度用尽' })], { num: 1 }),
        mkMachine('b-host', [wb], [mkGroup('claude_code'), mkGroup('codex')], { num: 2 }),
      ]);
      return refreshNow();
    }""", [a, b])
    page.wait_for_function("document.querySelector('#aiState').innerText.includes('额度已用完')", timeout=5000)
    assert page.locator("#aiState").inner_text().find("额度已用完") >= 0
    assert page.evaluate("document.activeElement.tagName") == "SUMMARY"
    assert page.locator("#aiGuide details").get_attribute("open") is not None
    assert page.locator("#aiMachine").input_value() == "a-host"
    assert page.locator("#aiService").input_value() == "gemini"
    assert page.locator("#aiResult").inner_text().find("暂停接收任务") >= 0
    # choose Codex; refresh keeps that choice too
    page.locator("#aiService").select_option("codex")
    page.locator("#aiService").focus()
    page.evaluate("() => refreshNow()")
    assert page.locator("#aiService").input_value() == "codex"
    assert page.evaluate("document.activeElement.id") == "aiService"
    assert "登录失效" in page.locator("#aiState").inner_text()
    # step 3: 刷新自检结果 re-reads the server without closing the window and reports the result
    a2 = dict(a, usage=[dict(u, health="ok", usable=True) if u["adapter"] in ("gemini", "codex") else u for u in a["usage"]])
    page.evaluate("""([a, b]) => {
      const wa = mkWorker(a);
      window.stub.workers = [a, b];
      window.stub.slots = slotsOf([
        mkMachine('a-host', [wa], [mkGroup('claude_code'), mkGroup('codex'),
          mkGroup('gemini', { slots: 5, running: 1, free: 4 })], { num: 1 }),
        mkMachine('b-host', [mkWorker(b)], [mkGroup('claude_code'), mkGroup('codex')], { num: 2 }),
      ]);
    }""", [a2, b])
    page.locator("#gemRefresh").click()
    page.wait_for_function("document.querySelector('#aiResult').innerText.includes('已刷新')", timeout=5000)
    assert page.locator("#gemGuide").is_visible()
    assert "额度已用完" not in page.locator("#aiState").inner_text()
    assert page.evaluate("document.activeElement.id") == "gemRefresh"
    page.locator("#aiService").select_option("gemini")
    assert "未验证" in page.locator("#aiState").inner_text()
    assert "可接收任务" in page.locator("#aiResult").inner_text()


def test_machine_gone_and_account_switch_never_misbind(page):
    page.evaluate("setRole('member')")
    paint_standard(page)
    slot_map(page)
    page.locator('#slotRows .slrow[data-host="a-host"] .sgroup[data-adapter="gemini"]').click()
    assert page.evaluate("aiNow().host") == "a-host"
    # the machine disappears from the latest data: the window stays open, unlocks and clears the choice instead
    # of binding another machine; the user is told why
    page.evaluate("""() => {
      const wb = mkWorker({ id: "w-b", host: "b-host", gemini_setup: true, adapters: ["claude_code", "codex"], usage: [] });
      window.stub.workers = [wb];
      window.stub.slots = slotsOf([mkMachine('b-host', [wb], [mkGroup('claude_code'), mkGroup('codex')], { num: 2 })]);
      return refreshNow();
    }""")
    page.wait_for_function("document.querySelector('#aiPickNote').innerText.includes('终端不可用')", timeout=5000)
    assert page.evaluate("aiNow().host") == "" and page.evaluate("aiNow().lockHost") is False
    assert page.locator("#aiMachine").input_value() == "" and not page.locator("#aiMachine").is_disabled()
    assert page.locator("#aiState").inner_text() == ""
    # the user picks another machine explicitly: that binds
    page.locator("#aiMachine").select_option("b-host")
    assert page.evaluate("aiNow().host") == "b-host"
    # account switch while open: the window closes and does not refocus a stale opener
    page.evaluate("() => { setEmail('other@example.invalid'); syncNow(); }")
    assert not page.locator("#gemGuide").is_visible()
    assert page.evaluate("aiNow().open") is False and page.evaluate("aiNow().host") == ""
    # an unlocked selection that vanishes is also cleared, never silently moved to the remaining machine
    page.evaluate("() => { setEmail('owner@example.invalid'); }")
    paint_standard(page)
    page.locator("#aiAccountBtn").click()
    page.locator("#aiMachine").select_option("a-host")
    page.evaluate("""() => {
      const wb = mkWorker({ id: "w-b", host: "b-host", gemini_setup: true, adapters: ["claude_code", "codex"], usage: [] });
      window.stub.workers = [wb];
      window.stub.slots = slotsOf([mkMachine('b-host', [wb], [mkGroup('claude_code'), mkGroup('codex')], { num: 2 })]);
      return refreshNow();
    }""")
    page.wait_for_function("document.querySelector('#aiPickNote').innerText.includes('终端不可用')", timeout=5000)
    assert page.locator("#aiMachine").input_value() == ""
    assert page.evaluate("aiNow().host") == ""


@pytest.mark.parametrize("width", [1280, 375])
def test_layout_and_close_refocus(browser, width):
    tab = browser.new_page(viewport={"width": width, "height": 760}, service_workers="block")
    errors = []
    tab.on("pageerror", lambda e: errors.append(str(e)))
    html = PAGE.split("  (async () => {  // boot:")[0] + HARNESS
    tab.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html)
              if route.request.is_navigation_request() else route.abort())
    tab.goto("https://mirror.invalid/admin")
    try:
        paint_standard(tab)
        assert tab.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0      # admin: no button
        tab.evaluate("setRole('member')")
        assert tab.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
        tab.locator("#aiAccountBtn").click()
        tab.locator("#aiService").select_option("gemini")
        tab.locator("#aiMachine").select_option("a-host")
        dlg = tab.locator("#gemGuide")
        box = dlg.evaluate("e => ({w: e.getBoundingClientRect().width, sw: e.scrollWidth, cw: e.clientWidth, vw: innerWidth})")
        assert box["w"] <= box["vw"] and box["sw"] <= box["cw"] + 1, box
        for sel in ("#aiGuide", "#aiState", "#aiResult", "#aiPickNote"):
            assert tab.locator(sel).evaluate("e => e.scrollWidth <= e.clientWidth + 1"), sel
        for sel in ("#aiGuide pre", "#aiGuide .aiCmd", "#aiPicks"):
            bad = tab.locator(sel).evaluate_all("els => els.filter(e => e.getBoundingClientRect().right > innerWidth + 1).length")
            assert bad == 0, sel
        tab.locator("#aiClose").click()
        assert tab.evaluate("document.activeElement.id") == "aiAccountBtn"
        assert tab.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    finally:
        tab.context.close()
        assert not errors, errors


def test_live_server_owner_and_other_callers(runtime, monkeypatch, browser):
    """Shared subscription visibility is independent of the permission to manage its switch."""
    from playwright.sync_api import expect
    from test_gemini_row import ALL3, GEM_OK, add_personal_worker, owner_auth
    from test_slot_quota_label import add_worker, beat
    from test_workbench_layout import route

    s, c = runtime
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_ACCOUNT_SLOTS", "10")
    owner = owner_auth(s, c)
    ok = {a: {"health": "ok"} for a in ALL3}
    ok["gemini"] = dict(GEM_OK)
    wg, tg = add_personal_worker(c, owner, "g-1")
    beat(c, wg, tg, ok)
    ws, ts = add_worker(c, "s-2")
    beat(c, ws, ts, {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}})
    # a personal worker the owner enrolled but has not enabled/reported Gemini on at all (no gemini adapter)
    r = c.post("/v1/enroll", headers=owner, json={})
    assert r.is_success, r.text
    r = c.post("/w/enroll", json={"code": r.json()["code"], "name": "w-u-3", "host": "u-3"})
    assert r.is_success, r.text
    tu = r.json()["worker_token"]
    r = c.post("/w/register", headers={"Authorization": "Bearer " + tu}, json={
        "name": "w-u-3", "host": "u-3", "adapters": ["claude_code", "codex"], "max_concurrency": 5,
        "features": ["slots"], "usage": {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}}})
    assert r.is_success, r.text
    wu = r.json()["worker_id"]
    beat(c, wu, tu, {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}})
    assert c.put("/v1/slots/g-1/gemini", headers=ADMIN, json={"slots": 5}).is_success
    owner_slots = c.get("/v1/slots", headers=owner).json()
    m_u = next(m for m in owner_slots["machines"] if m["host"] == "u-3")
    assert not any(g["adapter"] == "gemini" for g in m_u["groups"])
    other = login(s, c, "admin", [])          # another site admin, not the owner of g-1

    tab = browser.new_page(viewport={"width": 1280, "height": 900}, service_workers="block", locale="zh-CN")
    errors = []
    tab.on("pageerror", lambda e: errors.append(str(e)))
    tab.route("**/*", route(c, owner))
    tab.goto("http://testserver/admin#devices")
    try:
        expect(tab.locator("#workers .dev")).to_have_count(3, timeout=20000)
        slot_map(tab)
        expect(tab.locator("#slotRows .slrow")).to_have_count(3, timeout=20000)
        expect(tab.locator('#slotRows .slrow[data-host="g-1"] .sgroup[data-adapter="gemini"]')).to_have_count(1)
        # u-3 is the owner's own personal worker with no Gemini enabled/reported yet: its Gemini line is an entry
        expect(tab.locator('#slotRows .slrow[data-host="u-3"] .sgroup.gemEntry')).to_have_count(1)
        # entry 1: an admin has no button on 终端池; 模型接入 → 订阅号 opens the same window, unlocked
        expect(tab.locator("#addDevice")).to_be_visible()
        expect(tab.locator("#aiAccountBtn")).to_be_hidden()
        tab.locator("#navModelAccess").click()
        expect(tab.locator("#maAccounts")).to_have_text("接入订阅账号")
        tab.locator("#maAccounts").click()
        expect(tab.locator("#gemGuide")).to_be_visible()
        assert tab.locator("#aiMachine option").count() == 4
        assert tab.locator("#aiMachine").input_value() == ""
        tab.locator("#aiService").select_option("gemini")
        tab.locator("#aiMachine").select_option("g-1")
        state = tab.locator("#aiState").inner_text()
        assert "未验证" in state and "占用 0/5" in state
        assert "可接收任务" in tab.locator("#aiResult").inner_text()
        tab.locator("#aiService").select_option("codex")
        assert "可接收任务" in tab.locator("#aiState").inner_text()
        tab.locator("#aiService").select_option("claude_code")
        tab.locator(".aiChecks summary").click()
        assert "claude --version" in tab.locator("#aiGuide").inner_text()
        tab.locator("#aiService").select_option("gemini")
        assert "agy login" in tab.locator("#aiGuide").inner_text()
        tab.locator("#aiClose").click()
        expect(tab.locator("#gemGuide")).to_be_hidden()
        assert tab.evaluate("document.activeElement && document.activeElement.id") == "maAccounts"
        tab.evaluate("location.hash = 'devices'")

        # entry 2: the 工位图 Gemini line opens the same window locked to g-1 · Gemini; step 3 follows a real report
        row_gem = tab.locator('#slotRows .slrow[data-host="g-1"] .sgroup[data-adapter="gemini"]')
        assert row_gem.get_attribute("role") == "button" and row_gem.get_attribute("tabindex") == "0"
        row_gem.click()
        expect(tab.locator("#gemGuide")).to_be_visible()
        assert tab.locator("#aiMachine").input_value() == "g-1"
        assert tab.locator("#aiMachine").is_disabled() and tab.locator("#aiService").is_disabled()
        assert "已选择" in tab.locator("#aiPickNote").inner_text()
        assert "未验证" in tab.locator("#aiState").inner_text()
        beat(c, wg, tg, ok | {"gemini": dict(GEM_OK, health="auth")})
        tab.locator("#gemRefresh").click()
        expect(tab.locator("#aiState")).to_contain_text("登录失效", timeout=5000)
        expect(tab.locator("#aiResult")).to_contain_text("已刷新", timeout=5000)
        assert tab.locator("#gemGuide").is_visible()
        assert "暂停接收任务" in tab.locator("#aiResult").inner_text()
        assert tab.locator("#aiMachine").input_value() == "g-1"
        tab.keyboard.press("Escape")
        expect(tab.locator("#gemGuide")).to_be_hidden()

        # entry 3: the owner's own machine without Gemini enabled, via keyboard: the real server reason, never 未安装
        ph = tab.locator('#slotRows .slrow[data-host="u-3"] .sgroup.gemEntry')
        assert ph.get_attribute("role") == "button" and ph.get_attribute("tabindex") == "0"
        ph.focus()
        tab.keyboard.press("Enter")
        expect(tab.locator("#gemGuide")).to_be_visible()
        assert tab.locator("#aiMachine").input_value() == "u-3"
        assert "" == tab.locator("#aiState").inner_text()
        tick = tab.locator("#aiPersonalCheck")
        assert tick.is_disabled() and "自动升级" in tab.locator("#aiPickNote").inner_text()
        # the worker upgraded itself: now the owner's tick is kept by the server, and the terminal hears of it
        r = c.post("/w/register", headers={"Authorization": "Bearer " + tu}, json={
            "name": "w-u-3", "host": "u-3", "adapters": ["claude_code", "codex"], "max_concurrency": 5,
            "features": ["slots", "gemini_personal_v1", "gemini_site_v1"],
            "usage": {"claude_code": {"health": "ok"}, "codex": {"health": "ok"}}})
        assert r.is_success and r.json()["gemini"] is None
        upgraded = next(w for w in c.get("/v1/workers", headers=owner).json()["workers"] if w["id"] == wu)
        assert upgraded["gemini_site"]["supported"] and not upgraded["account_checks"]["gemini"]["enabled"]
        expect(tick).to_be_enabled(timeout=25000)
        tick.check()
        expect(tab.locator("#aiResult")).to_contain_text("已启用，约 1 分钟后生效", timeout=10000)
        expect(tab.locator("#aiResult")).to_contain_text("需要升级终端程序")
        assert tick.is_checked() and "agy login" in tab.locator("#aiGuide").inner_text()
        r = c.post("/w/heartbeat", headers={"Authorization": "Bearer " + tu}, json={"worker_id": wu})
        assert r.is_success and r.json()["gemini"] == {"enabled": True, "model": "gemini-test"}      # the site's default
        state = tab.locator("#aiState").inner_text()
        assert "缺少组件" not in state and "未安装" not in state
        assert "可接收任务" not in tab.locator("#aiResult").inner_text()
        tick.uncheck()
        expect(tab.locator("#aiPickNote")).to_contain_text("已停用", timeout=10000)
        assert c.post("/w/heartbeat", headers={"Authorization": "Bearer " + tu}, json={"worker_id": wu}).json()["gemini"]["enabled"] is False
        tab.keyboard.press("Escape")
        expect(tab.locator("#gemGuide")).to_be_hidden()
        # not the caller's own worker (shared machine): the window shows no private state
        tab.locator('#slotRows .slrow[data-host="s-2"] .sgroup.unreported[data-reserved="gemini"]').click()
        expect(tab.locator("#gemGuide")).to_be_visible()
        assert tab.locator("#aiMachine").input_value() == "s-2"
        assert "未启用" in tab.locator("#aiPickNote").inner_text()
        expect(tab.locator("#aiPersonal")).to_be_hidden()
        tab.keyboard.press("Escape")
        expect(tab.locator("#gemGuide")).to_be_hidden()
        assert not errors, errors
    finally:
        tab.context.close()

    tab = browser.new_page(viewport={"width": 1280, "height": 900}, service_workers="block")
    errors = []
    tab.on("pageerror", lambda e: errors.append(str(e)))
    tab.route("**/*", route(c, other))
    tab.goto("http://testserver/admin#devices")
    try:
        expect(tab.locator("#workers .dev")).to_have_count(3, timeout=20000)
        slot_map(tab)
        expect(tab.locator("#slotRows .slrow")).to_have_count(3, timeout=20000)
        phg = tab.locator('#slotRows .slrow[data-host="g-1"] .sgroup[data-adapter="gemini"]')
        expect(phg).to_have_count(1)
        phg.click()
        expect(tab.locator("#gemGuide")).to_be_visible()
        assert tab.locator("#aiMachine").input_value() == "g-1"
        expect(tab.locator("#aiPersonal")).to_be_hidden()
        assert "登录失效" in phg.inner_text() and "登录失效" in tab.locator("#aiPickNote").inner_text()
        assert tab.locator("#aiState").inner_text() == "" and tab.locator("#gemRefresh").is_disabled()
        shown = tab.locator("#gemGuide").inner_text()
        for secret in ("环境检查通过", "占用", "gemini-test", "额度", "可接收任务", "未登录"):
            assert secret not in shown, secret
        tab.keyboard.press("Escape")
        expect(tab.locator("#gemGuide")).to_be_hidden()
        assert not errors, errors
    finally:
        tab.context.close()


def test_member_reports_only_on_own_workbench(runtime, browser):
    from playwright.sync_api import expect
    from test_slot_quota_label import add_worker, beat
    from test_workbench_layout import route

    s, c = runtime
    member = login(s, c, "member", ["default"])
    wid, tok = add_worker(c, "mine")
    add_worker(c, "other")
    assert c.put("/v1/machines/mine/owner", headers=ADMIN, json={"owner_email": "member@example.org"}).is_success
    beat(c, wid, tok, {"codex": {"health": "auth", "account_type": "subscription"}})
    machines = c.get("/v1/me/workbench", headers=member).json()["machines"]
    assert [m["host"] for m in machines] == ["mine"]
    probe = next(g for g in machines[0]["groups"] if g["adapter"] == "codex")["login_report"]
    assert probe["health"] == "auth" and probe["health_at"] and probe["reported_at"]
    assert set(probe) == {"adapter", "health", "health_at", "reported_at", "account_type", "blocked", "usable", "stale"}
    assert "login_report" not in c.get("/v1/slots", headers=member).text
    assert "owner_email" not in c.get("/v1/workers", headers=member).text

    tab = browser.new_page(locale="zh-CN", service_workers="block")
    tab.route("**/*", route(c, member))
    try:
        tab.goto("http://testserver/admin#workbench")
        tab.locator("#wbClientsBtn").click()
        tab.locator("#wbAiAccount").click()
        expect(tab.locator("#aiService")).to_have_value("claude_code")
        for service in ("claude_code", "codex"):
            tab.locator("#aiService").select_option(service)
            assert tab.locator("#aiMachine option").evaluate_all("os => os.map(o => o.value)") == ["", "mine"]
        tab.locator("#aiMachine").select_option("mine")
        expect(tab.locator("#aiState")).to_contain_text("登录失效")
        expect(tab.locator("#aiState")).not_to_contain_text("上报时间：暂无")
        expect(tab.locator("#mediaApiOpen")).to_be_hidden()
        expect(tab.locator('#gemGuide a[href^="rustdesk:"]')).to_have_count(0)
        beat(c, wid, tok, {"codex": {"health": "ok", "account_type": "subscription"}})
        tab.locator("#gemRefresh").click()
        expect(tab.locator("#aiState")).to_contain_text("已登录", timeout=10000)
    finally:
        tab.context.close()


def test_team_terminal_scope_and_switches(page):
    page.evaluate("""() => {
      const ws = ["mine", "shared", "private", "removed", "revoked"].map(host => mkWorker({host}));
      ws[2].machine.pool_state = "private";
      ws[3].machine.pool_state = "removed";
      ws[4].status = "revoked";
      const ms = ws.slice(0,4).map(w => ({...mkMachine(w.host, [w], []), machine:w.machine}));
      window.paint(ws, slotsOf(ms), {wbHosts:["mine"]});
    }""")
    hosts = page.locator("#aiMachine")
    service = page.locator("#aiService")
    page.evaluate("document.querySelector('#aiAccountBtn').click()")   # admins open it from 模型接入
    for adapter in ("claude_code", "codex"):
        service.select_option(adapter)
        assert hosts.locator("option").evaluate_all("opts=>opts.map(o=>o.value)") == ["", "mine", "shared"]
        assert "仅本人" not in page.locator("#gemGuide").inner_text()
    service.select_option("gemini")
    hosts.select_option("private")
    assert "本人" not in page.locator("#aiPickNote").inner_text()
    service.select_option("claude_code")
    assert hosts.input_value() == ""
    page.locator("#aiClose").click()
    page.evaluate("""() => {
      setRole("member");
      window.paint(stub.workers, stub.slots, {wbHosts:["mine"]});
    }""")
    page.locator("#wbAiAccount").click()
    for adapter in ("claude_code", "codex"):
        service.select_option(adapter)
        assert hosts.locator("option").evaluate_all("opts=>opts.map(o=>o.value)") == ["", "mine"]
    hosts.select_option("mine")
    page.evaluate('window.paint(stub.workers, stub.slots, {wbHosts:[]})')
    assert hosts.input_value() == ""
    assert hosts.locator("option").count() == 1
    assert not page.locator("#aiGuide").inner_text()


def test_team_commands_and_rustdesk(page):
    paint_standard(page)
    page.evaluate('stub.workers[0].remote = {rustdesk:{installed:true,id:"123456789"}}; refreshNow()')
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin="https://main.invalid")
    page.evaluate("document.querySelector('#aiAccountBtn').click()")   # admins open it from 模型接入
    page.locator("#aiMachine").select_option("a-host")
    for service, commands in (("claude_code", ["claude", "/login"]), ("codex", ["codex login", "codex login --device-auth"])):
        page.locator("#aiService").select_option(service)
        assert page.locator('#aiGuide a.abtn').get_attribute("href") == "rustdesk://123456789"
        assert page.locator("#gemGuide :is(input,textarea):visible").count() == 0
        assert "仅本人" not in page.locator("#gemGuide").inner_text()
        assert page.locator("#aiGuide pre:visible").all_text_contents() == commands
        for row, command in zip(page.locator("#aiGuide .aiCmd:visible").all(), commands, strict=True):
            row.locator("button").click()
            assert page.evaluate("navigator.clipboard.readText()") == command
    page.locator("#aiMachine").select_option("b-host")
    assert page.locator("#aiGuide .abtn").count() == 0
    assert "RustDesk" in page.locator("#aiGuide").inner_text()
    assert not page.evaluate("writes.length")


def test_cloud_login_guide_and_device_commands(page):
    host = "cloud-" + "a" * 32
    page.evaluate("""host => {
      const usage = ["claude_code", "codex"].map(adapter => ({adapter, health:"auth", unused:true}));
      const worker = mkWorker({id:"vm", host, usage});
      window.paint([worker], slotsOf([mkMachine(host, [worker], usage.map(u => mkGroup(u.adapter)))]));
    }""", host)
    quota_details(page, "vm")
    guide = page.locator(".poolLogin")
    assert guide.locator("pre").all_text_contents() == ["claude", "codex login --device-auth"]
    assert "粘贴回终端" in guide.first.inner_text() and "一次性代码" in guide.last.inner_text()
    page.evaluate("document.querySelector('#aiAccountBtn').click()")
    page.locator("#aiMachine").select_option(host)
    assert page.locator('#aiService option[value="gemini"]').is_disabled()
    for service, command in (("claude_code", "claude"), ("codex", "codex login --device-auth")):
        page.locator("#aiService").select_option(service)
        assert page.locator("#aiGuide .aiLoginCommands pre").all_text_contents() == [command]
        text = page.locator("#aiGuide").inner_text()
        assert "同一个用户" in text and "RustDesk" not in text
    assert not page.evaluate("writes.length")


def test_windows_login_follows_selected_computer(page):
    page.evaluate("""() => {
      const win = mkWorker({host:"demo-pc"}), mac = mkWorker({host:"demo-mac"});
      win.machine.os = "wsl";
      mac.machine.os = "macos";
      window.paint([win, mac]);
      document.querySelector('#aiAccountBtn').click();
    }""")
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin="https://main.invalid")
    page.locator("#aiService").select_option("codex")
    pick = page.locator("#aiMachine")
    pick.select_option("demo-pc")
    guide = page.locator("#aiGuide")
    login = guide.locator(".aiLoginCommands")
    default = 'wsl -d Ubuntu -u roan -- bash -lc "BROWSER=/usr/local/bin/winopen codex login"'
    assert "在这台 Windows 电脑的 PowerShell 中运行" in guide.inner_text() and "RustDesk" not in guide.inner_text()
    assert login.locator("pre").all_text_contents() == [default]
    login.locator("button").click()
    assert page.evaluate("navigator.clipboard.readText()") == default
    page.evaluate("""() => {
      Object.assign(stub.workers[0].machine, {wsl_distro:'Ubuntu-24.04', wsl_user:'demo', wsl_opener:'~/.local/bin/winopen'});
      window.paint(stub.workers);
      syncNow();
    }""")
    prefix = 'wsl -d Ubuntu-24.04 -u demo -- bash -lc "'

    def check_commands(*commands):
        assert guide.locator("pre").all_text_contents() == [prefix + c + '"' for c in commands]
        assert "$" not in guide.text_content()

    check_commands("BROWSER=~/.local/bin/winopen codex login", "codex login --device-auth", "codex login status",
                   "npm install -g --prefix ~/.local @openai/codex", "codex --version")
    page.locator("#aiService").select_option("claude_code")
    check_commands("BROWSER=~/.local/bin/winopen claude auth login", "claude auth login", "claude auth status",
                   "curl -fsSL https://claude.ai/install.sh | bash", "claude --version")
    assert "/login" not in guide.inner_text()
    pick.select_option("demo-mac")
    assert guide.locator("pre:visible").all_text_contents() == ["claude", "/login"]
    page.locator("#aiService").select_option("codex")
    assert guide.locator("pre:visible").all_text_contents() == ["codex login", "codex login --device-auth"]
    assert "PowerShell" not in guide.inner_text() and "RustDesk" in guide.inner_text()


def test_reports_follow_probe_not_page_clock(page):
    from playwright.sync_api import expect

    paint_standard(page)
    page.evaluate("document.querySelector('#aiAccountBtn').click()")   # admins open it from 模型接入
    page.locator("#aiMachine").select_option("a-host")
    check = page.locator("#gemRefresh")
    expect(check).to_have_text("检查登录状态")
    for index, (health, mode, status) in enumerate([
        ("auth", "subscription", "登录失效"), ("ok", "subscription", "已登录"),
        ("quota", "subscription", "额度已用完"), ("ok", "api", "使用 API"),
        ("ok", "relay", "使用 API"), ("ok", "bedrock", "使用 API"),
    ], 1):
        page.evaluate('''([health, account_type, health_at]) => {
          const w = stub.workers[0];
          stub.workers = [w, {...w, id:"new-worker", usage:[{adapter:"claude_code", health, account_type, health_at}]}];
        }''', [health, mode, f"2024-01-0{index}T12:35:00Z"])
        check.click()
        expect(page.locator("#aiState")).to_contain_text(status)
        expect(page.locator("#aiState")).to_contain_text(f"上报时间：01-0{index}")
        expect(page.locator("#aiResult")).to_contain_text("已刷新")
    page.locator("#aiMachine").select_option("b-host")
    expect(page.locator("#aiState")).to_contain_text("未上报")
    expect(page.locator("#aiState")).to_contain_text("上报时间：暂无")
    assert not page.evaluate("writes.length")


@pytest.mark.parametrize("readable", [True, False])
def test_member_sees_usable_models_read_only(page, readable):
    """MODEL-POLICY: the last step lists what may be used, from the policy or, when a member may not read it, from the
    list the dispatch box uses. Nothing to change, nothing is sent."""
    page.evaluate("""readable => {
      const group = { kind: "claude", label: "Claude", backup: null, efforts: [], allowed_efforts: [], default_effort: null, models: [
        { id: "claude-fable-5-2", state: "named" }, { id: "claude-opus-5-6", state: "default" }, { id: "claude-sonnet-5-5", state: "off" }] };
      setRole("member"); setEmail("member@example.invalid");
      const w = mkWorker({ host: "a-host", num: 1, usage: [{ adapter: "claude_code", health: "ok", account_type: "subscription" }] });
      w.owner_email = "member@example.invalid";
      stub.extra = { "/v1/settings/model-policy": readable ? { version: 1, groups: [group] } : { status: 403 },
        "/v1/models": { adapters: [{ adapter: "claude_code", models: ["claude-fable-5-2", "claude-opus-5-6"], default_model: "claude-opus-5-6" }] } };
      paint([w], slotsOf([mkMachine("a-host", [w], [mkGroup("claude_code")], { num: 1 })]));
    }""", readable)
    page.locator("#aiAccountBtn").click()
    assert page.locator("#aiModelsSec").is_hidden() and page.locator("#aiDone").is_hidden()
    page.locator("#aiMachine").select_option("a-host")
    rows = page.locator("#aiModels [data-model]")
    rows.first.wait_for()
    assert rows.evaluate_all("n => n.map(e => [e.dataset.model, e.querySelector('.mpTag').textContent])") == \
        [["claude-opus-5-6", "默认"], ["claude-fable-5-2", "可选"]]
    assert "适用于所有 Claude 订阅账号" in page.locator("#aiModels").inner_text()
    assert page.locator("#aiModels :is(input, button)").count() == 0
    page.locator("#aiDone").click()
    assert page.locator("#gemGuide").is_hidden()
    assert page.evaluate("window.writes") == []


def test_gemini_disabled_shows_only_unavailable(page):
    worker = fixture_workers()[0]
    worker.update(status="offline", age=3600)
    worker["usage"][2].update(call_status="disabled", health="quota", pct=0, stale=True, usable=False,
                               blocked=True, health_at="2026-12-26T12:00:00Z")
    open_gemini(page, worker)
    assert page.locator("#aiState").inner_text() == "不可用"
    assert not page.locator("#aiGuide").inner_text() and not page.locator("#aiResult").inner_text()
    assert page.locator("#aiGemModels").count() == 0
    page.locator("#aiClose").click()
    page.evaluate("""w => {
      setRole("admin");
      const worker = mkWorker(w), g = mkGroup("gemini", { usable:false, slots:3, free:3,
        health_label:"额度已用完", stop_label:"额度已用完" });
      g.cells = [{state:"off"}];
      paint([worker], slotsOf([mkMachine(w.host, [worker], [g], {online:false})]));
    }""", worker)
    open_rows(page, "#workers")
    column = page.locator('#workers .poolColumn[data-adapter="gemini"]')
    assert column.locator(".poolBalance .full").all_text_contents() == ["不可用"]
    assert not column.locator(".poolCount, .poolMeter").count()
    slot_map(page)
    row = page.locator('#slotRows .sgroup[data-adapter="gemini"]')
    assert row.locator(".chip").text_content() == "不可用"
    assert row.locator(".slot").get_attribute("title") == "不可用"
    assert not row.locator(".gl").locator(".gf, .gc, .gemInfo").count()
    assert row.locator(".gq .cell").text_content() == "Gemini 不可用"
    assert page.locator("#wbHosts .gemInfo").first.text_content() == "不可用"


def test_disabled_gemini_admin_without_private_report(page):
    page.evaluate("""() => {
      const worker = mkWorker({host:"desk", gemini_setup:false, gemini_status:{code:"unavailable",text:"不可用"}});
      paint([worker], slotsOf([mkMachine("desk", [worker], [])]));
    }""")
    open_rows(page, "#workers")
    column = page.locator('#workers .poolColumn[data-adapter="gemini"]')
    assert column.locator(".poolBalance .full").all_text_contents() == ["不可用"]
    slot_map(page)
    row = page.locator("#slotRows .sgroup.gemEntry").filter(has_text="Gemini")
    assert row.locator(".chip").all_text_contents() == ["不可用"]
    assert not row.locator(".cells, .gc, .gemInfo").count()
    row.click()
    assert page.locator("#aiPickNote").inner_text() == "不可用"
    assert page.locator("#aiState").inner_text() == page.locator("#aiGuide").inner_text() == ""


def test_enable_gemini_from_own_workbench(page):
    page.evaluate("""o => {
      window.setRole("member");
      const w = mkWorker(o), m = mkMachine(w.host, [w], []);
      m.account_checks = [{mine:true, worker_id:w.id, adapter:"gemini", status:"disabled",
                           enabled:false, connected:false, reason:"disabled"}];
      window.paint([w], slotsOf([m]));
    }""", fixture_workers()[1])
    panel = page.locator("#wbHosts .ownChecks")
    assert "未启用" in panel.inner_text()
    assert not panel.locator(".accountTest,.accountTestAll").count()
    panel.locator(".enableGemini").click()
    assert page.locator("#aiMachine").input_value() == "b-host"
    assert page.locator("#aiService").input_value() == "gemini"
    page.locator("#aiPersonalCheck").check()
    said(page, "已启用，约 1 分钟后生效")
    assert page.evaluate("writes") == [["POST", "/v1/workers/w-b/gemini", {"enabled": True, "own_account": True}]]


def test_owner_checks_on_own_workbench(page):
    page.evaluate("""() => {
      window.setRole("member");
      const m = mkMachine("demo", [], []);
      m.account_checks = [{mine:true,worker_id:"w-demo",adapter:"gemini",status:"unverified"}];
      window.paint([], slotsOf([m]));
    }""")
    panel = page.locator("#wbHosts .ownChecks")
    assert "0/1 可用" in panel.inner_text()
    panel.locator(".accountTest").click()
    assert page.evaluate("writes") == [["POST", "/v1/workers/w-demo/account-test/gemini", None]]
    assert "网络不通" in panel.inner_text()
    page.evaluate('window.paint([],window.stub.slots,{wbEmail:"peer@example.invalid"})')
    assert not panel.count()
