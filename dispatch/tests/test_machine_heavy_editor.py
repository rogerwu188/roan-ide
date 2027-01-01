"""Offline browser tests of the actual machine controls, without starting the app or a server."""
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright
from page_source import chinese

from browser_env import CHROME, needs_chrome, patient  # noqa: F401

pytestmark = needs_chrome

HTML = chinese((Path(__file__).parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))
DEFAULT = dict(actions=["full_test", "build", "box_package", "video", "full_clone"],
               mem_mb_per_slot=2560, disk_mb_per_slot=32768, ceiling=8)
MACHINE = dict(host="demo/a", machine=dict(title="合成设备", mem_total_mb=8192, disk_total_mb=131072),
               slot_total=10, heavy_running=2, heavy_limit=3, heavy_limit_choice="inherit",
               heavy_limit_source="auto", heavy_limit_source_label="自动计算",
               heavy_rules=DEFAULT, heavy_rules_source="default")


def between(start, end):
    return HTML.split(start, 1)[1].split(end, 1)[0]


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROME)
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    context = browser.new_context(offline=True, viewport={"width": 320, "height": 640})
    p = context.new_page()
    p.set_default_timeout(30_000)
    p.set_content('<!doctype html><style>' + between("<style>", "</style>") + '</style>'
                  '<body class="signed v1"><div id="slotRows"></div><div id="demoActions" class="acts"></div>'
                  '<dialog id="heavyDlg"' + between('<dialog id="heavyDlg"', '</dialog>') + '</dialog>')
    p.evaluate("m => { window.defaults = m.heavy_rules; window.m = m }", MACHINE)
    p.add_script_tag(content="""
        const $ = s => document.querySelector(s);
        let myRole = "admin", lastWorkers = [], lastSlots = {machines:[m]}, calls = [], reply = "echo";
        const repoWarnings = () => [], machineName = () => null, leaseInfo = () => null;
        const cleanBox = () => null, canPin = () => false, OFFLINE_AFTER_S = 90;
        const poolLabel = s => s, dedicatedButton = () => null, machineTypeLabel = () => "";
        const poolHostText = (row, fallback = row.host) => fallback;
        async function api(path, opts) {
          calls.push({path, ...opts});
          if (reply === "error") throw Error("模拟失败");
          if (reply === "legacy") return {heavy_limit:3};
          return {heavy_rules:opts.body.heavy_rules ?? defaults,
                  heavy_rules_source:opts.body.heavy_rules ? "override" : "default"};
        }
        function refresh() {
          $("#slotRows").replaceChildren(machinePanel(m, myRole === "admin", null, new Set()));
          $("#demoActions").replaceChildren(...devActions({host:m.host, machine:{}}));
        }
    """ + "function el(" + between("function el(", "const dot =")
        + "let workersFetchedAt = 0;" + between("let workersFetchedAt = 0;", "const onlineSig =")
        + "const diskClass =" + between("const diskClass =", "const diskGB =")
        + "const liveTotal =" + between("const liveTotal =", "function publicTotal(")
        + "function machinePanel(" + between("function machinePanel(", "function renderSlots(")
        + "function devActions(" + between("function devActions(", "// ---- example-change")
        + "const heavyChecks =" + between("const heavyChecks =", "function editReserved(") + "refresh();")
    assert not p.page_errors(), p.page_errors()
    yield p
    context.close()


def test_machine_rules(page):
    p = page
    p.locator(".heavyOpen").press("Enter")
    expect(p.locator("#heavyDlgText")).to_contain_text("2 / 3 个任务")
    expect(p.locator("#heavyDlgText")).to_contain_text("跟随全局 · 自动计算")
    expect(p.locator("#heavyPreview")).to_contain_text("受限于内存")
    assert p.eval_on_selector("#heavyDlg", "d => d.scrollWidth <= d.clientWidth")
    for check in p.locator("#heavyActions input").all():
        check.press("Space")
    p.select_option("#heavyDlgMode", "auto")
    p.fill("#heavyMem", "1.0009765625")
    p.fill("#heavyDisk", "32.5")
    p.fill("#heavyCeiling", "3")
    p.evaluate("refresh()")
    expect(p.locator("#heavyCeiling")).to_be_focused()
    expect(p.locator("#heavyPreview")).to_contain_text("受限于磁盘、封顶值")
    p.click("#heavyDlg .primary")
    expect(p.locator("#heavyDlg")).not_to_be_visible()
    assert p.evaluate("calls") == [dict(path="/v1/machines/demo%2Fa/heavy-limit", method="PUT", body=dict(
        heavy_limit="auto", heavy_rules=dict(actions=[], mem_mb_per_slot=1025, disk_mb_per_slot=33280, ceiling=3)))]


def test_reset_and_legacy(page):
    p = page
    p.evaluate("""m.heavy_rules = {...m.heavy_rules, actions:[]}; m.heavy_rules_source="override";
                  m.heavy_limit_choice="override"; m.heavy_limit_override=m.heavy_limit=0;
                  m.heavy_limit_source="override"; m.machine.disk_total_mb=null""")
    p.get_by_text("高负载任务设置").click()
    expect(p.locator("#heavyPreview")).to_contain_text("缺少磁盘总量")
    p.click("#heavyReset")
    expect(p.locator("#heavyActions :checked")).to_have_count(5)
    expect(p.locator("#heavyDlgInput")).to_have_value("0")
    expect(p.locator("#heavyPreview")).to_contain_text("手动上限 0 个任务")
    p.click("#heavyDlg .primary")
    assert p.evaluate("calls[0].body") == dict(heavy_rules=None)
    expect(p.locator("#heavyDlg")).not_to_be_visible()
    p.evaluate("delete m.heavy_rules; delete m.heavy_rules_source; reply='legacy'")
    p.click(".heavyOpen")
    expect(p.locator("#heavyRules")).not_to_be_visible()
    expect(p.locator("#heavyLegacy")).to_be_visible()
    p.select_option("#heavyDlgMode", "inherit")
    p.click("#heavyDlg .primary")
    assert p.evaluate("calls[1].body") == dict(heavy_limit=None)
    expect(p.locator("#heavyDlg")).not_to_be_visible()


def test_validation_and_unconfirmed_response(page):
    p = page
    p.click(".heavyOpen")
    p.select_option("#heavyDlgMode", "override")
    p.fill("#heavyDlgInput", "0")
    for selector, value, valid in [("#heavyMem", "0.1", "2.5"), ("#heavyDisk", "0", "32"),
                                   ("#heavyCeiling", "9007199254740992", "8"), ("#heavyCeiling", "1.5", "8")]:
        p.fill(selector, value)
        p.click("#heavyDlg .primary")
        expect(p.locator("#heavyDlgErr")).to_contain_text("正整数")
        p.fill(selector, valid)
    assert p.evaluate("calls") == []
    p.evaluate("reply='error'")
    p.click("#heavyDlg .primary")
    assert p.evaluate("calls[0].body") == {"heavy_limit": 0}
    expect(p.locator("#heavyDlgErr")).to_contain_text("模拟失败")
    p.fill("#heavyMem", "4")
    p.evaluate("reply='legacy'")
    p.click("#heavyDlg .primary")
    expect(p.locator("#heavyDlgErr")).to_contain_text("未确认规则")
    expect(p.locator("#heavyMem")).to_have_value("4")
    p.evaluate("myRole='member'; refresh()")
    p.click("#heavyDlg .primary")
    assert p.evaluate("calls.length") == 2
    p.keyboard.press("Escape")
    p.evaluate("editHeavyLimit(m)")
    expect(p.locator("#heavyDlg")).not_to_be_visible()
    expect(p.locator(".heavyOpen")).to_have_count(0)
    expect(p.get_by_text("高负载任务设置")).to_have_count(0)


def test_zero_slots_and_unchanged_override(page):
    p = page
    p.evaluate("""m.slot_total=0; m.heavy_limit=0; m.machine.mem_total_mb=1;
                  m.heavy_rules_source="override"; m.heavy_rules.actions.reverse()""")
    p.click(".heavyOpen")
    expect(p.locator("#heavyPreview")).to_contain_text("0 个任务，受限于工位")
    expect(p.locator("#heavyPreview")).to_contain_text("内存 1")
    p.select_option("#heavyDlgMode", "auto")
    p.click("#heavyDlg .primary")
    assert p.evaluate("calls[0].body") == {"heavy_limit": "auto"}


def test_admin_script_syntax(browser):
    page = browser.new_page(offline=True)
    page.evaluate("script => { new Function(script); }", between("<script>", "</script>"))
    page.close()


def test_task_details_explain_the_machine_choice(page):
    note = f"{4:d}# 高负载任务已满 3/3，改用 GPT 订阅，{2:d}#"
    task = dict(resource_class="heavy", resource_class_from="code_change",
                dispatch_note=note, source_why=note, source_name="GPT 订阅账号")
    show = """([t, mirrorSite]) => {
      const meta = [], inbox = false;
      if (t.resource_class)""" + between("if (t.resource_class)", 'if (!inbox && t.kind !== "media")') + """
      return meta;
    }"""
    for mirror in (False, True):
        fields = page.evaluate(show, [task, mirror])
        assert ["资源等级", "高负载任务（修改仓库代码）"] in fields
        assert [row for row in fields if row[1] == note] == [["为什么在这台机器", note]]


def test_rules_only_after_concurrent_limit_change(page):
    p = page
    p.evaluate("m.heavy_limit_choice='override'; m.heavy_limit_override=3")
    p.click(".heavyOpen")
    p.uncheck('#heavyActions [value="video"]')
    p.evaluate("m.heavy_limit_override=m.heavy_limit=7; refresh()")
    expect(p.locator("#heavyPreview")).to_contain_text("手动上限 3 个任务")
    p.click("#heavyDlg .primary")
    expected = dict(DEFAULT, actions=[a for a in DEFAULT["actions"] if a != "video"])
    assert p.evaluate("calls.map(c => c.body)") == [{"heavy_rules": expected}]
    p.click(".heavyOpen")
    p.fill("#heavyDlgInput", "5")
    p.click("#heavyDlg .primary")
    assert p.evaluate("calls[1].body") == {"heavy_limit": 5}


def test_no_change_or_reverted_draft(page):
    p = page
    for edit in ("none", "reset", "revert", "legacy"):
        if edit == "legacy":
            p.evaluate("delete m.heavy_rules; delete m.heavy_rules_source; reply='legacy'")
        p.click(".heavyOpen")
        if edit == "reset":
            p.fill("#heavyDisk", "0")
            p.click("#heavyReset")
            expect(p.locator("#heavyDisk")).to_have_value("32")
        if edit == "revert":
            p.select_option("#heavyDlgMode", "auto")
            p.select_option("#heavyDlgMode", "inherit")
            p.fill("#heavyMem", "1")
            p.fill("#heavyMem", "2.50")
        p.click("#heavyDlg .primary")
        expect(p.locator("#heavyDlg")).not_to_be_visible()
        assert p.evaluate("calls") == []


def test_capacity_bounds_preview_and_save(page):
    p = page
    p.click(".heavyOpen")
    for selector, invalid, valid, message in [
        ("#heavyMem", ["2097152", "0.00097656249999999999"], "0.0009765625", "正整数 MB，最大 2147483647"),
        ("#heavyDisk", ["2097152", "0.0001", ""], "2097151.9990234375", "正整数 MB，最大 2147483647"),
        ("#heavyCeiling", ["0", "1000", ""], "999", "1 至 999"),
    ]:
        for value in invalid:
            p.fill(selector, value)
            expect(p.locator("#heavyPreview")).to_contain_text(message)
            p.click("#heavyDlg .primary")
            expect(p.locator("#heavyDlgErr")).to_contain_text(message)
            assert p.evaluate("calls") == []
        p.fill(selector, valid)
    assert p.eval_on_selector("#heavyDlg", "d => d.scrollWidth <= d.clientWidth")
    p.click("#heavyDlg .primary")
    assert p.evaluate("calls.map(c => c.body)") == [
        {"heavy_rules": dict(DEFAULT, mem_mb_per_slot=1, disk_mb_per_slot=2147483647, ceiling=999)}]


def test_manual_bounds_and_combined_reset(page):
    p = page
    p.evaluate("m.heavy_rules_source='override'")
    p.click(".heavyOpen")
    p.select_option("#heavyDlgMode", "override")
    p.click("#heavyReset")
    for value in ("-1", "1000", "1.5", ""):
        p.fill("#heavyDlgInput", value)
        expect(p.locator("#heavyPreview")).to_contain_text("0 至 999")
        p.click("#heavyDlg .primary")
        expect(p.locator("#heavyDlgErr")).to_contain_text("0 至 999")
        assert p.evaluate("calls") == []
    p.fill("#heavyDlgInput", "999")
    p.click("#heavyDlg .primary")
    assert p.evaluate("calls.map(c => c.body)") == [{"heavy_limit": 999, "heavy_rules": None}]
