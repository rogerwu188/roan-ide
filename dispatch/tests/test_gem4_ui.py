"""an earlier change browser contract. No service, login, worker or real browser profile."""
import json
import shutil
from pathlib import Path

import pytest

from sources_util import demo_sources
from page_source import chinese
from test_devices2_layout import open_rows

pw = pytest.importorskip("playwright.sync_api")
HTML = chinese((Path(__file__).parents[1] / "server/static/admin.html").read_text())
# Leave the page's handlers intact. Replace boot and transport with fixtures.
HARNESS = """
  document.getElementById("bootStatus").remove();
  myEmail = "owner@example.invalid"; curProject = "demo";
  const items = ["codex", "claude_code"].flatMap(adapter =>
    ["subscription", "relay"].map(account_type => ({adapter, account_type, enabled:true})));
  const row = {items, description:"fixture"};
  const policy = {version:3, modified_at:"2026-01-01T00:00:00Z", global:{coding:row, other:structuredClone(row)},
                  effective:{coding:row, other:structuredClone(row)}, overrides:{}};
  window.writes = [];
  window.task = null;
  api = async (path, opts = {}) => {
    if (opts.body) { writes.push(opts.body); throw Error("captured"); }
    if (path.startsWith("/v1/stats/usage?by=member")) {
      const members = report.projects.map(p => ({...p, member_id:"sample", state:"active", email:myEmail, daily:[]}));
      return {members, price_info:report.price_info};
    }
    if (path.startsWith("/v1/stats/usage?")) { window.usagePath = path; return window.report; }
    if (window.task && path === "/v1/tasks/" + encodeURIComponent(window.task.id)) return window.task;
    if (window.task && path.startsWith("/v1/tasks/" + encodeURIComponent(window.task.id) + "/events/recent")) return {events:[]};
    if (path.startsWith(AE + "?") && window.catalog) return window.catalog;
    if (path === "/v1/settings/model-policy" && window.groups) return {groups:window.groups};
    if (path.startsWith(policyURL + "/sources") && window.sources)
      return {kinds:{coding:{sources:window.sources}}};
    if (path === policyURL) return policy;
    if (path === policyURL + "/sources") return structuredClone(SOURCES);
    if (path === policyURL + "/history") return {versions:[]};
    if (path === "/v1/projects") return {projects:[]};
    throw Error(path);
  };
  window.draw = (setup, enabled, health = "ok", own = true, probe = null, available = undefined) => {
    const g = {adapter:"gemini", installed:enabled, usable:health==="ok", running:1, slots:2, cells:[]};
    const machine = {title:"Fixture", pool_label:"私用"};
    const m = {machine, online:true, host:"test", groups:[g]};
    const u = {adapter:"gemini", account_type:"subscription", active_model:"gemini-test-long-model-name",
               health, pct:27, quota_recovery_at:"2099-01-01T00:00:00Z"};
    const w = workerView({id:"w", host:"test", machine, status:"online", heartbeat_age_s:1,
       gemini_setup:setup, gemini_available:available, adapters:enabled ? ["gemini"] : ["codex"], usage:probe ? [{...u, ...probe}] : enabled ? [u] : [],
       executor_capacity:[{adapter:"gemini", total:2, running:1}], gemini_site:setup === true ? window.site : undefined});
    renderWorkers([w]);
    const visible = filterGemGroups({...m}, lastWorkers);
    $("#slotRows").replaceChildren(...visible.groups.map(group => slotGroup(visible, group, true)),
       ...[gemSlotControl(visible, true)].filter(Boolean));
    renderHosts({email:own ? myEmail : "other@example.invalid", machines:[m]});
    prefsEditor($("#wbPrefs"), {}, x => window.saved = x);
  };
  window.reloadChoices = async (groups, sources) => {
    window.groups = groups; window.sources = sources;
    lastWorkers[0].adapters = ["codex", "claude_code", "gemini"];
    prefsEditor($("#wbCreatePrefs"), {});
    $("#psProj").replaceChildren(new Option("demo", "demo"));
    $("#psKind").value = "project";
    taskConnections.clear();
    await loadTaskConnections();
    psFill();
    return otherAdapters({adapter:"gemini"});
  };
  window.showCatalog = () => {
    view = "apientry"; signedIn = true; myRole = "admin";
    window.groups = [{kind:"gemini", connected:false}];
    window.sources = [{id:"sub:codex", connected:false}, {id:"sub:claude_code", connected:true}];
    const names = ["auto","gemini/test","codex/test","claude/test","demo"];
    window.catalog = {models:names, permitted_models:names, keys:[], hours:[], requests:[],
      mappings:[{name:"demo", target:"codex/test"}]};
    ae.open(false);
  };
  window.info = gemInfo;
  window.multi = (ids, model) => {
    const machine = {title:"fixture", pool_label:"私用"};
    const worker = (id, slots, pct, mine=true) => workerView({id, host:"same", machine,
      status:"online", heartbeat_age_s:1, gemini_setup:mine, adapters:["gemini"],
      slots:[{adapter:"gemini", slots, running:0}],
      usage:[{adapter:"gemini", active_model:"gemini-"+id, health:"ok", usable:true, pct}]});
    const ws = [worker("a",0,14),worker("b",1,52),worker("c",1,91,false)];
    renderWorkers(ws);
    const group = {adapter:"gemini", installed:true, usable:true, slots:1, running:0, cells:[], active_model:model};
    const m = {host:"same", machine, online:true, groups:[group], workers:ids};
    renderHosts({email:myEmail, machines:[m]});
    const visible = filterGemGroups({...m}, ws);
    $("#slotRows").replaceChildren(...visible.groups.map(g => slotGroup(visible,g,true)),
      ...[gemSlotControl(visible,true)].filter(Boolean));
  };
  window.diagnostic = probe => {
    const u = {adapter:"gemini", ...probe};
    const g = {adapter:"gemini", usable:false, health_label:"额度用尽", gemProbe:u};
    return [gemInfo(u,g), quotaOut(u), gemAlert(u), groupStopLabel(g),
      slotCell({state:"na",why:"private-fixture"},0,g,true).title];
  };
  window.taskModel = execModel;
  window.isQuota = quotaOut;
  window.stopLabel = groupStopLabel;
  window.permission = (own, manage) => {
    wbCurrent = {name:"demo", manage};
    wbData = {email:own ? myEmail : "other@example.invalid"};
    prefsEditor($("#wbPrefs"), wbCurrent, savePrefs, prefsReadonly());
    return savePrefs({default_adapter:"gemini"});
  };
  window.loadMyUsageForTest = loadMyUsage;
  window.loadUsage = async () => {
    view = "usage"; signedIn = true; myRole = "admin";
    const legacy = $("#usageLegacy");
    legacy.ontoggle = null;
    legacy.open = true;
    tokenScope = {project:curProject};
    await loadTokens();
    // Source links still belong to personal usage. Keep the security checks there.
    await loadMyUsage();
  };
  window.stats = async projects => {
    window.report = {daily:{"2026-01-01":12}, projects};
    await loadUsage();
    board = {need:[],run:[],done:[],activity:[],expired:[],returned:[],
             data:{stats:{running:0,queued:0,done_since:0},projects:[]},tokens:12,access:[],merges:[]};
    view = "workbench"; renderBoard();
    newUi = true; view = "overview"; ovLoadExtra = () => {};
    const counts = {today_projects:projects.map(p => ({...p, tokens:tokenSum([p])})), daily:{"2026-01-01":tokenSum(projects)}};
    ovExtra = {usage:counts, all:counts, key:myEmail + String.fromCharCode(10) + curProject, failedToday:0, fails:[]};
    renderOvBoard([], {machines:[], projects:[{name:"demo",running:0,reserved_slots:0}]}, {});
  };
  window.editor = () => openEdit({ ...lastWorkers[0], usage:[...lastWorkers[0].usage, {adapter:"codex"}] });
  window.policyEdit = loadPolicy;
  window.statusOnly = (text, check) => {
    const machine = {title:"Fixture", pool_label:"在池"};
    const w = workerView({id:"w", host:"test", machine, status:"online", heartbeat_age_s:1, gemini_setup:false,
      gemini_status:{code:check?.status || "no_enrollment", text}, adapters:["codex", "gemini"],
      account_checks:check && {gemini:check},
      usage:[{adapter:"gemini", health:"ok"}]});
    renderWorkers([w]);
    renderHosts({email:myEmail, machines:[{machine, online:true, host:"test", groups:[]}]});
    prefsEditor($("#wbPrefs"), {}, x => window.saved = x);
  };
  const tokenField = dl => {
    const dt = [...dl.querySelectorAll("dt")].find(x => x.textContent === "Token 用量");
    return dt && dt.nextElementSibling ? dt.nextElementSibling.textContent : "";
  };
  // Render a task's 用量 through the page's own renderers (the same paths users see); no function is exported.
  window.detailUsage = async usage => {
    window.task = {id:"fixture-detail", kind:"run", status:"succeeded", project:"demo", adapter:"gemini",
                   title:"fixture", token_usage: usage};
    await openDetail(window.task.id);
    return tokenField($("#dMeta"));
  };
  window.tdUsage = async usage => {
    window.task = {id:"fixture-td", kind:"run", status:"succeeded", project:"demo", adapter:"gemini",
                   title:"fixture", token_usage: usage};
    tdId = window.task.id; tdAll = false;
    await tdRefresh();
    return tokenField($("#tdRun"));
  };
  const main = el("main");
  document.body.append(main);
  for (const id of ["wbHosts","wbPrefs","policyHead","policyBody","policyFoot","devCard","tokenRows","myUsageRows"]) {
    const node = $("#" + id); node.hidden = false; main.append(node);
  }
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


@pytest.fixture(params=[(1280, "main.invalid"), (375, "mirror.invalid")])
def page(request, browser):
    width, host = request.param
    tab = browser.new_page(viewport={"width": width, "height": 812}, service_workers="block")
    errors = []
    tab.on("pageerror", lambda e: errors.append(str(e)))
    html = HTML.split("  (async () => {  // boot:")[0] + HARNESS.replace("SOURCES", json.dumps(demo_sources()))
    tab.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html)
              if route.request.is_navigation_request() else route.abort())
    tab.goto(f"https://{host}/admin")
    assert not errors
    yield tab
    tab.context.close()
    assert not errors


def gemini_text(page, selector):
    # In the opened row of the table the private diagnostic is the account's tooltip.
    if selector == "#workers":
        open_rows(page, selector)
    node = page.locator(selector)
    text = node.text_content()
    if selector == "#workers":
        text += node.locator('.poolColumn[data-adapter="gemini"]').get_attribute("title") or ""
    return text


def unused_gemini(page):
    open_rows(page, "#workers")
    col = page.locator('#workers .poolColumn[data-adapter="gemini"]')
    assert col.locator(".poolNone").text_content() == "未接入"
    assert not col.locator(".poolUse,.poolBalance,.poolMeter").count()
    assert not col.get_attribute("title")


def test_setup_and_privacy(page):
    page.evaluate("site = {supported:true, enabled:true, own_settings:false, model:'gemini-fixture', models:[]}; draw(true,false)")
    page.locator("#wbHosts .gemSetup").click(timeout=2000)
    guide = page.locator("#gemGuide")
    assert guide.is_visible() and guide.locator("input:visible").count() == 1        # the owner's tick, no field to fill in
    assert guide.locator("#aiPersonalCheck").is_checked()
    guide.locator("summary").first.click()
    assert guide.locator("a").get_attribute("href") == "https://antigravity.google/download"
    for expected in ["agy login", "agy --version", "https://antigravity.google/cli/install.sh", "确认这是我的账号"]:
        assert expected in guide.inner_text()
    assert "AGENT_RUNTIME" not in guide.text_content()          # nothing to set on the machine
    assert guide.evaluate("e => e.scrollWidth <= e.clientWidth")
    page.keyboard.press("Escape")
    for value in ["undefined", "false", "'true'"]:
        page.evaluate(f"draw({value},true)")
        assert not page.locator(".gemSetup").count()
        for selector in ["#wbHosts"]:
            assert "Gemini" not in page.locator(selector).text_content()
        assert page.locator('#wbPrefs [value="gemini"]').is_hidden()
        assert not page.locator("#slotRows .gemInfo").count()
        assert page.locator("#slotRows button").count() == 1
        unused_gemini(page)
    # Dispatch permission makes the subscription selectable without granting account setup.
    page.evaluate("draw(false,true,'ok',false,null,true)")
    assert page.locator('#wbPrefs [value="gemini"]').is_visible()
    assert not page.locator(".gemSetup").count()
    page.evaluate("draw(true,true,'ok',false)")
    assert "gemini-test" not in page.locator("#wbHosts").inner_text()
    assert not page.evaluate("writes.length")


def test_status_and_choices(page):
    for health, label in [("auth", "登录失效"), ("quota", "预计"), ("ok", "剩余 27%")]:
        page.evaluate(f"draw(true,true,'{health}')")
        for selector in ["#wbHosts", "#workers"]:
            node = page.locator(selector)
            assert "仅本人" not in gemini_text(page, selector)
            for word in [label, "占用 1/2", "gemini-test-long-model-name"]:
                assert word in gemini_text(page, selector)
            assert node.evaluate("e => e.scrollWidth <= e.clientWidth")
    assert "gemini-test" in page.locator("#slotRows").text_content()
    assert page.locator("#slotRows button").count() == 1
    assert "剩余 12.5%" in page.evaluate("info({windows:[{pct:12.5,label:'primary'}]})")
    assert "额度读取中" in page.evaluate("info({pct:100,stale:true})")
    assert "额度读取中" in page.evaluate("info({pct:100,source:'manual'})")
    assert "恢复时间未知" in page.evaluate("info({health:'quota',reset:'2099-01-01T00:00:00Z'})")
    assert page.evaluate("info({})") == "额度读取中"
    assert "剩余 0%" not in page.evaluate("info({pct:0})")
    page.locator('#wbPrefs [value="gemini"]').click(timeout=2000)
    assert page.evaluate("saved.default_adapter") == "gemini"
    assert not page.locator("#bExecMenu,#tbTo").count()
    page.evaluate("editor()")
    assert not page.locator('#eUsage [data-adapter="gemini"]').count()
    assert page.locator('#eUsage [data-adapter="codex"] .uMode').count() == 1


def test_policy(page):
    page.evaluate("draw(undefined,false)")
    page.evaluate("policyEdit()")
    assert page.locator(".gemPolicy").is_hidden()
    save = page.locator("#policyFoot .primary")
    assert save.is_disabled()   # nothing changed yet
    page.locator(".psrc .grip").first.press("ArrowDown")
    save.click(timeout=2000)
    first = page.evaluate("writes.filter(x => !x.n).pop().plans.coding.sources")
    assert len(first) == 5 and first[0]["id"] == "sub:codex"
    page.evaluate("writes.length = 0; draw(true,true)")
    page.evaluate("policyEdit()")
    page.locator(".gemPolicy").click(timeout=2000)
    page.locator('.psrc tr[data-source="sub:gemini"] .grip').press("ArrowUp")
    save.click(timeout=2000)
    plans = page.evaluate("writes.filter(x => !x.n).pop().plans")
    assert list(plans) == ["coding"]   # the other kinds stay as they were
    assert plans["coding"]["sources"][1] == dict(id="sub:gemini", enabled=True, weight=0)


def test_connected_choices_across_project_and_session_controls(page):
    page.evaluate("draw(true,true)")

    def choices(groups, sources):
        retries = page.evaluate("([g, s]) => reloadChoices(g, s)", [groups, sources])
        values = page.evaluate("""() => ["#wbPrefs", "#wbCreatePrefs", "#startForm"].map(id =>
            [...document.querySelectorAll(id + " .seg button")].filter(b => !b.hidden &&
                ["claude_code", "codex", "gemini"].includes(b.value)).map(b => b.value))""")
        assert values[0] == values[1] == values[2]
        options = page.locator("#psAdapter option").evaluate_all("opts => opts.map(o => o.value)")
        assert sorted(options) == sorted(values[0])
        assert sorted(retries) == sorted(a for a in options if a != "gemini")
        return values[0]

    off = [{"id": "sub:codex", "connected": False}]
    assert choices([{"kind": "claude", "connected": False}], off) == ["gemini"]
    # A connected channel can provide the same model family as an absent subscription.
    mixed = off + [{"id": "ch:7:gpt", "connected": True}]
    assert choices([{"kind": "gemini", "connected": False}], mixed) == ["claude_code", "codex"]
    assert choices([{"kind": "gpt", "connected": False}], mixed) == ["claude_code", "gemini"]
    assert choices([], [{"id": "sub:codex"}]) == ["claude_code", "codex", "gemini"]
    assert not page.evaluate("writes.length")


def test_api_hides_disconnected_models_and_aliases(page):
    page.evaluate("showCatalog()")
    page.wait_for_selector("#aeOptions option", state="attached")
    assert page.locator("#aeOptions option").evaluate_all("opts => opts.map(o => o.value)") == ["auto", "claude/test"]
    targets = page.locator("#aeMapTarget option")
    assert targets.evaluate_all("opts => opts.map(o => o.value)") == ["claude/test"]
    # An existing mapping is still editable, even after its target disconnects.
    assert "codex/test" in page.locator("#aeMaps").text_content()
    page.evaluate("""() => [...document.querySelectorAll('#aeMaps .aeRow')].find(r => r.textContent.includes('codex/test')).querySelector('button').click()""")
    assert page.evaluate("document.querySelector('#aeMapTarget').value") == "codex/test"


def test_no_dispatch_when_executor_availability_changes(page):
    page.evaluate("draw(true,true)")
    page.evaluate("draw(true,false)")
    assert not page.locator("#bSend,#composer").count()
    assert not page.evaluate("writes.length")


def test_project_permissions(page):
    page.evaluate("draw(true,true)")
    for own, manage in [(False, True), (True, False)]:
        page.evaluate("args => permission(...args)", [own, manage])
        assert page.locator('#wbPrefs [value="gemini"]').is_disabled()
        assert not page.evaluate("writes.length")


def test_diagnostics_before_advertising(page):
    for health, reason, label in [
        ("missing", "", "缺少组件"), ("model", "", "模型错误"),
        ("auth", "未登录", "未接入"), ("auth", "认证失败", "登录失效"),
        ("timeout", "", "环境检查超时"), ("error", "", "环境检查失败")]:
        probe = dict(blocked=True, usable=False, health_reason=reason + " private-fixture")
        page.evaluate("a => draw(...a)", [True, False, health, True, probe])
        for selector in ["#wbHosts", "#slotRows", "#workers"]:
            text = gemini_text(page, selector)
            assert label in text and "额度已用完" not in text and "占用 1/2" not in text
            assert "private-fixture" not in text
        page.evaluate("a => draw(...a)", [False, False, health, True, probe])
        for selector in ["#wbHosts", "#slotRows"]:
            assert label not in gemini_text(page, selector)
        unused_gemini(page)
    assert not page.evaluate("isQuota({adapter:'gemini',blocked:true,health:'error'})")
    assert page.evaluate("stopLabel({adapter:'gemini',health_label:'可用',usable:false})") == "未就绪"
    assert "恢复时间未知" in page.evaluate("stopLabel({adapter:'gemini',health_label:'额度用尽'})")
    assert "未就绪" in page.evaluate("info({adapter:'gemini',blocked:true,health:'ok'})")
    assert "环境检查未知" in page.evaluate("info({adapter:'gemini'})")
    assert "环境检查通过" in page.evaluate("info({adapter:'gemini',health:'ok'})")
    assert "配置模型 gemini-config" in page.evaluate("info({active_model:'gemini-config'})")
    assert page.evaluate("taskModel({active_model:'gemini-config'})") == "未上报"
    assert page.evaluate("taskModel({exec_model:{models:['gemini-run']}})") == "gemini-run"


def test_usage_tokens_and_personal_price_sources(page):
    sources = ["https://platform.claude.com/docs/en/about-claude/pricing", "https://openai.com/api/pricing/"]
    unsafe = ["javascript:alert(1)", "https://openai.com.invalid/", "https://user@openai.com/",
              "http://openai.com/", "https://openai.com@evil.invalid", "https://openai.com:8443/",
              '<img src=x onerror="alert(1)">', None]
    info = dict(as_of="2026-10-01", stale=True, sources=sources + unsafe)
    machine = dict(host="one", adapter="claude_code", account="subscription", tokens=45, tasks=2, missing=0,
                   confirmed=dict(claude=0.0000003, gpt=None, total=0.0000003, pending_orders=1, reasons=["no_model"]))
    other = dict(machine, host="two", adapter="codex", tokens=0, tasks=1,
                 confirmed=dict(claude=None, gpt=0, total=0, pending_orders=0, reasons=[]))
    project = dict(project="demo", tasks=3, missing=0, claude=45, gpt=0, relay=0, details=[machine, other],
                   confirmed=dict(claude=0.0000003, gpt=0, total=0.0000003, pending_orders=1, reasons=["no_model"]))
    page.evaluate("data => { window.report = data; return loadUsage(); }", dict(projects=[project], price_info=info))
    rows = page.locator("#tokenRows")
    info_box = page.locator("#myUsageRows .priceInfo")
    note = info_box.inner_text()
    assert all(x in note for x in ["官方 API", "含缓存", "不实际扣款", "2026-10-01", "含过期报价"])
    assert info_box.locator("a").evaluate_all("links => links.map(a => a.href)") == sources
    assert info_box.locator('a[rel="noopener noreferrer"]').count() == 2
    assert not info_box.locator("img").count()
    assert not rows.locator(".priceInfo, a, img").count()
    assert page.locator("#myUsageRows summary .usd").all_text_contents()[:2] == ["USD <0.01", "USD 0.00"]
    rows.locator("summary").click(timeout=2000)
    for selector in ["summary", "details .cols"]:
        assert not rows.locator(selector + " .usd").count()
        assert rows.locator(selector + " .priceWarning").all_text_contents() == ["未入账 1 个任务"]
        assert rows.locator(selector + " .priceWarning").get_attribute("title") == "未记录模型"
    assert rows.evaluate("e => e.scrollWidth <= e.clientWidth")
    page.evaluate("""async () => {
        report.projects[0].confirmed = {claude:null, gpt:1.2345, total:1.2345, pending_orders:1};
        delete report.price_info;
        const days = document.querySelector('#tokenDays');
        days.value = '30';
        await days.onchange();
        await loadMyUsageForTest();
    }""")
    assert page.evaluate("usagePath") == "/v1/stats/usage?days=30&project=demo"
    assert "45" in rows.locator("details[open] summary").inner_text()
    assert "USD" not in rows.inner_text()
    assert "所选时段 · 部分入账" in info_box.inner_text()
    assert "过期" not in info_box.inner_text()
    assert not info_box.locator("a").count()


def test_usage_price_links_gemini_source_only(page):
    sources = ["https://ai.google.dev/gemini-api/docs/pricing",
               "https://platform.claude.com/docs/en/about-claude/pricing",
               "https://openai.com/api/pricing/"]
    rejected = ["https://aistudio.google.com/docs/pricing", "https://google.dev/pricing",
                "https://ai.google.dev.evil.invalid/gemini-api/docs/pricing",
                "http://ai.google.dev/gemini-api/docs/pricing",
                "https://user@ai.google.dev/gemini-api/docs/pricing",
                "https://ai.google.dev:8443/gemini-api/docs/pricing",
                "javascript:alert(1)", None]
    info = dict(as_of="2026-10-01", stale=False, sources=sources + rejected)
    machine = dict(host="one", adapter="gemini", account="subscription", tokens=45, tasks=2, missing=0,
                   confirmed=dict(gemini=0.001, claude=None, gpt=None, total=0.001, pending_orders=0))
    project = dict(project="demo", tasks=2, missing=0, claude=0, gpt=0, gemini=45, relay=0,
                   details=[machine], confirmed=dict(gemini=0.001, claude=None, gpt=None, total=0.001, pending_orders=0))
    page.evaluate("data => { window.report = data; return loadUsage(); }", dict(projects=[project], price_info=info))
    links = page.locator("#myUsageRows .priceInfo a")
    assert links.evaluate_all("items => items.map(a => a.href)") == [
        "https://ai.google.dev/gemini-api/docs/pricing",
        "https://platform.claude.com/docs/en/about-claude/pricing",
        "https://openai.com/api/pricing/"]
    assert links.all_text_contents() == ["ai.google.dev", "platform.claude.com", "openai.com"]
    assert links.evaluate_all("items => items.every(a => a.rel === 'noopener noreferrer' && a.target === '_blank')")


def test_usage_catalog_and_scope(page):
    source = "https://openai.com/api/pricing/"
    catalog = dict(status="ready", as_of="2026-12-20", sources=[
        source, source + "?duplicate", "https://openai.com.evil.invalid", "javascript:alert(1)"])
    info = dict(as_of=None, sources=[], stale=True, catalog=catalog)
    reasons = ["no_usage", "no_model", "no_rate", "no_context", "pending", "future_code"]
    posted = dict(claude=None, gpt=None, total=None, pending_orders=21, reasons=reasons)
    machine = dict(adapter="codex", host="fixture", tokens=123, tasks=1, missing=0,
                   confirmed=dict(gpt=None, total=None, pending_orders=21))
    project = dict(project="demo", tasks=1, missing=0, gpt=123, claude=0, relay=0, confirmed=posted, details=[machine])
    rows = page.locator("#tokenRows")
    note = page.locator("#myUsageRows .priceInfo")

    def render():
        page.evaluate("data => { window.report = data; return loadUsage(); }", dict(projects=[project], price_info=info))
        assert rows.evaluate("e => e.scrollWidth <= e.clientWidth")
        return note.inner_text()

    text = render()
    assert "官方报价 · 已获取 2026-12-20" in text and "所选时段 · 未入账" in text
    assert "过期" not in text and "未知" not in text
    assert note.locator("a").evaluate_all("links => links.map(a => a.href)") == [source]
    rows.locator("summary").click(timeout=2000)
    summary = rows.locator("summary").inner_text()
    assert "123" in summary and "未入账 21 个任务" in summary
    assert rows.locator("summary .priceWarning").get_attribute("title") == (
        "无用量记录 · 未记录模型 · 缺少可用单价 · 缺少每次请求的输入量 · 待补算 · 其他")
    assert not rows.locator("summary .usd").count()
    assert "未入账 21 个任务" in rows.locator("details[open] .cols").inner_text()
    info.update(as_of="2026-12-15", sources=["https://platform.openai.com/docs/pricing"])
    assert "过期" not in render()  # Nothing posted, even with a date.
    posted.update(gpt=0, total=0)
    text = render()
    assert "部分入账 · 报价日期 2026-12-15（含过期报价）" in text
    assert "USD" not in rows.locator("summary").inner_text()
    assert note.locator("a").all_text_contents() == ["openai.com", "platform.openai.com"]
    info.update(as_of=None)
    for status, label in [("partial", "部分已获取"), ("pending", "待获取"), ("unavailable", "暂不可用"),
                          ("stale", "状态未知")]:
        catalog.update(status=status, as_of=None, sources=[])
        text = render()
        assert label in text and "过期" not in text
    catalog.update(as_of="2026-12-10")
    assert "报价已过期 2026-12-10" in render()
    del info["catalog"]
    posted.update(gpt=None, total=None)
    assert "所选时段 · 未入账" in render()
    assert "过期" not in note.inner_text()


def test_usage_breakdown(page):
    old = dict(project="demo", tasks=1, missing=0, claude=7, gpt=0, relay=0,
               details=[dict(adapter="claude_code", tokens=7, host="one", tasks=1, missing=0)])
    page.evaluate("stats", [old])
    assert "Gemini" not in page.locator("#tokenRows").inner_text()
    assert page.locator("#tokenRows summary span").count() == 6
    detail = dict(adapter="gemini", host="two", account="subscription", tasks=1, missing=0, tokens=5)
    mixed = dict(old, tasks=2, gemini=5, details=old["details"] + [detail])
    missing = dict(old, project="other", gemini=0, details=old["details"] + [dict(detail, tokens=None)])
    zero = dict(old, project="zero", claude=0, gemini=0, details=[dict(detail, tokens=0)])
    page.evaluate("stats", [mixed, missing, zero])
    page.locator("#tokenRows summary").first.click()
    assert page.locator("#tokenRows summary span:nth-child(4)").all_text_contents() == ["5", "无记录", "0"]
    assert page.locator("#tokenRows details[open] .cols span:nth-child(4)").all_text_contents() == ["无记录", "5"]
    assert page.locator("#tokenRows").evaluate("e => e.scrollWidth <= e.clientWidth")
    assert "12" in page.locator("#wbTotals").text_content()
    assert page.locator("#ovTokens").text_content() == "19"
    assert page.locator("#ovProjects .muted").first.text_content() == "12"


def test_quota_windows_and_reset(page):
    past, future = "2001-01-01T00:00:00.000000Z", "2099-01-01T00:00:00.000000Z"
    expired = dict(pct=0, reset=past, window="primary")
    current = dict(pct=38, reset=future, window="secondary")
    base = dict(health="ok", usable=True, blocked=False, health_label="可用")
    for data in [expired, dict(pct=0, reset="invalid"), dict(windows=[expired]),
                 dict(pct=0, reset_passed=True, usable=False), dict(pct=None), dict(pct=0, stale=True)]:
        result = page.evaluate("diagnostic", {**base, **data})
        assert not result[1] and "额度读取中" in result[0]
        assert all("额度已用完" not in x for x in result if isinstance(x, str))
    mixed = dict(**base, **expired, windows=[expired, current])
    page.evaluate("p => draw(true,true,'ok',true,p)", mixed)
    for selector in ("#slotRows", "#wbHosts", "#workers"):
        text = gemini_text(page, selector)
        assert "剩余 38%" in text and "额度已用完" not in text and "剩余 0%" not in text
    for n in (1, 4):
        low = dict(mixed, blocked=True, usable=False, health_label="额度用尽", windows=[expired, dict(current, pct=n)])
        info, out, alert, stop, tip = page.evaluate("diagnostic", low)
        assert not out and f"剩余 {n}%" in info and info.count("额度偏低") == 1
        for text in (info, alert, stop, tip):
            assert "额度偏低" in text and "未就绪" not in text and "额度已用完" not in text
    for data in [dict(health="quota", quota_recovery_at=future, windows=[expired]),
                 dict(health="ok", blocked=True, usable=False, windows=[expired, dict(current, pct=0)]),
                 dict(health="quota", recovery_label="预计 2099-01-01 00:00 UTC 恢复")]:
        info, out, alert, stop, tip = page.evaluate("diagnostic", data)
        assert out
        for text in (info, alert, stop, tip):
            assert "额度已用完" in text and "预计" in text and "恢复" in text
    assert "恢复时间未知" in page.evaluate("info", dict(health="quota", quota_recovery_at=past))


def test_local_setup_copy(page):
    for hint, expected in [
        ("未开通，请本人在「接入模型订阅号」窗口确认", "中确认"),
        ("已关闭", "已关闭"),
        ("开通已失效，请重新启用", "重新确认"),
        ("已确认，等待执行机启用", "等待执行机启用"),
        ("管理员还没有设置 Gemini 的默认型号", "模型错误"),
        ("未识别官方用量格式，请本人运行 python -m worker.gemini 自检", "用量格式异常"),
        ("官方用量查询失败，请本人检查 agy 版本和个人账号权限", "用量查询失败"),
        ("需升级执行端以支持 Gemini", "升级执行端"),
        ("未找到 Antigravity CLI（agy ≥ 1.5.22），请本人在终端安装", "缺少组件"),
        ("本人账号没有当前的 Gemini 型号，请管理员在「可用模型」换一个", "模型错误"),
        ("未启用，请本人在「接入模型订阅号」窗口开启", "未启用"),
        ("等待有效探测", "等待环境检查结果"),
        ("private-fixture", "环境检查无结果"),
    ]:
        page.evaluate("hint => draw(true,false,null,true,{setup_hint:hint,blocked:true,usable:false})", hint)
        for selector in ("#slotRows", "#wbHosts", "#workers"):
            text = gemini_text(page, selector)
            assert expected in text and "private-fixture" not in text and "环境检查通过" not in text
    page.locator("#wbHosts .gemSetup").click(timeout=2000)
    guide = page.locator("#gemGuide").inner_text()
    assert "仅运行本人任务" not in guide and "团队使用" not in guide
    for health in ("quota", "ok", "unsupported"):
        probe = dict(health=health, recovery_label="private-fixture", health_label="private-fixture",
                     active_model="gemini-test private-fixture", windows=[dict(pct=26, label="private-fixture")])
        assert "private-fixture" not in page.evaluate("info", probe)


def test_same_host_membership(page):
    for ids, model, expected in [
        (["a", "b", "c"], None, "52%"), (["a", "b"], "gemini-a", "14%"),
        (["a"], None, "14%"), (["c"], None, None), (["a"], "gemini-b", None),
        (None, None, None),
    ]:
        page.evaluate("a => multi(...a)", [ids, model])
        for selector in ("#wbHosts", "#slotRows"):
            text = page.locator(selector).text_content()
            assert "91%" not in text and "gemini-c" not in text
            assert [x for x in ("52%", "14%") if x in text] == ([expected] if expected else [])


def test_count_reset_and_freshness(page):
    data = dict(health="quota", pct=None, health_at="2026-11-23T13:21:00.000000Z",
                quota_recovery_at="2099-01-01T00:00:00Z")
    fresh = page.evaluate("info", data)
    assert "上次环境检查" in fresh and "预计" in fresh and "%" not in fresh
    stale = page.evaluate("info", dict(data, stale=True))
    assert "已过期" in stale and "预计" not in stale and "额度已用完" not in stale
    for hint in ["未启用，请本人在「接入模型订阅号」窗口开启",
                 "未识别官方用量格式，请本人运行 python -m worker.gemini 自检"]:
        info = page.evaluate("info", dict(health="auth", setup_hint=hint))
        expected = "未启用" if hint.startswith("未启用") else "用量格式异常"
        assert "未登录" not in info and expected in info


def test_pool_uses_admin_account_status_without_activating_setup(page):
    page.evaluate("""() => statusOnly("可用", {adapter:"gemini", worker_id:"w", enabled:true,
        connected:true, mine:false, status:"ok", quota:{pct:65}})""")
    open_rows(page, "#workers")
    col = page.locator('#workers .poolColumn[data-adapter="gemini"]')
    assert "65%" in col.inner_text() and "可用" in col.get_attribute("title")
    assert not page.locator(".gemSetup").count()


def test_entry_status_is_text_only(page):
    page.evaluate("statusOnly('请重新登记终端。')")
    assert not page.locator(".gemSetup").count()
    page.locator("#workers .dev > .r").click()
    page.locator('#workers [data-tab="quota"]').click()
    assert not page.locator(".gemSetup").count()
    unused_gemini(page)
    status = page.locator("#workers .gemStatus")
    assert status.count() >= 1 and "请重新登记终端。" in status.first.inner_text()
    assert page.locator('#wbPrefs [value="gemini"]').is_hidden()
    assert not page.evaluate("writes.length")


def test_unknown_token_usage_displayed_as_unreported(page):
    # The server's task_summary shapes; render them through the page's own task detail views (desktop #dMeta
    # and the task detail panel #tdRun) instead of calling the closure-internal formatter directly.
    partial_usage = dict(state="partial", input_tokens=None, output_tokens=2, cache_read_tokens=4,
                         cache_write_tokens=None, total_tokens=None, cache_hit_rate=None,
                         note="部分执行只上报了总量或缺少输入/输出")
    unreported_usage = dict(state="unreported", input_tokens=None, output_tokens=None, cache_read_tokens=None,
                            cache_write_tokens=None, total_tokens=None, cache_hit_rate=None, note=None)
    real_zero_usage = dict(state="reported", input_tokens=0, output_tokens=0, cache_read_tokens=None,
                           cache_write_tokens=None, total_tokens=0, cache_hit_rate=None, note=None)
    full_usage = dict(state="reported", input_tokens=4, output_tokens=2, cache_read_tokens=4,
                      cache_write_tokens=None, total_tokens=6, cache_hit_rate=1, note=None)
    for renderer in ("detailUsage", "tdUsage"):
        def rendered(usage):
            return page.evaluate("a => window[a[0]](a[1])", [renderer, usage])

        partial = rendered(partial_usage)
        for piece in ("输入 未上报", "输出 2", "缓存读 4", "命中率 未上报", "部分统计"):
            assert piece in partial, partial
        assert "缓存写" not in partial and "输入 6" not in partial and "100%" not in partial, partial
        assert "部分执行只上报了总量或缺少输入/输出" in partial, partial

        missing = rendered(unreported_usage)
        assert missing.strip() == "未上报", missing
        assert not any(ch.isdigit() for ch in missing), missing

        real_zero = rendered(real_zero_usage)
        for piece in ("输入 0", "输出 0", "缓存读 未上报", "命中率 未上报"):
            assert piece in real_zero, real_zero
        assert "输入 未上报" not in real_zero and "输出 未上报" not in real_zero, real_zero
        assert "部分统计" not in real_zero, real_zero

        full = rendered(full_usage)
        for piece in ("输入 4", "输出 2", "缓存读 4", "命中率 100%"):
            assert piece in full, full
        assert "未上报" not in full and "部分统计" not in full, full
        assert "输入 6" not in full, full
