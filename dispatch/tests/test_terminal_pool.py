"""Terminal cards and map, synthetic fixtures only. POOL_SHOTS writes review images."""
import json
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from page_source import serve_words
from test_admin_members_browser import MOCK, URL, browser, open_page  # noqa: F401

STATIC = Path(__file__).resolve().parents[1] / "server/static"
HTML = (STATIC / "admin.html").read_text(encoding="utf-8")

HOOK = """
  window.poolTest = {
    receipt(c, state) {
      const machine = state === "reader" ? null : {online: state !== "offline", host: "example"};
      const tasks = new Map([["t_001", {title:"检查全站失效链接", finished_at:"2026-12-24T23:47:00Z"}]]);
      const box = el("div", {class:"machineCare"}, cleanupReport(c, {machine, opened: new Set(["care"]), tasks}));
      document.querySelector("#testCare")?.remove();
      box.id = "testCare";
      document.body.prepend(box);
      return box.textContent;
    },
    column(w, m, adapter) {
      workersFetchedAt = performance.now();
      return poolColumn(poolMachines([workerView({id:"one",host:"one",heartbeat_age_s:0,...w})],
        {machines:[{host:"one",online:true,machine:{},...m}]})[0], adapter).textContent;
    },
    lowQuota(u) {
      return [usageBlock(u), cellFor(u, {free: 1})].map(node =>
        [node.textContent, node.matches(".bad,.warn") || !!node.querySelector(".bad,.warn")]);
    },
    loadChannels() {return poolChannels.load(true);},
    fault: poolFault,
    logins: () => [AI_CLI.claude_code.login, AI_CLI.codex.login],
    status(w, m) {
      const worker = {id:"one",host:"one",heartbeat_age_s:0,...w};
      workersFetchedAt = performance.now();
      const row = poolMachines([workerView(worker)], {machines:[{host:"one",groups:[],online:true,
        slot_available:8, machine:{pool_state:"public"},...m}]})[0];
      return [row.text, !!row.attention, !!row.quota];
    },
    draw(n, offline=false) {
      seedPool(n, offline);
      const start = performance.now();
      workersFetchedAt = start;
      renderWorkers(data.workers.workers.map(workerView), true);
      renderSlots(data.slots, data.stats.project_usage);
      document.querySelector("#slotCard").getBoundingClientRect();
      return performance.now() - start;
    },
    slow(slow) {
      seedPool(1);
      data.workers.workers[0].slow = data.slots.machines[0].slow = slow;
      this.overview();
    },
    overview() {
      const rows = data.workers.workers.map(workerView);
      renderWorkers(rows, true);
      renderSlots(data.slots, data.stats.project_usage);
      const previous = view;
      view = "overview";
      try { renderOvBoard(rows, data.slots, data.stats); }
      finally { view = previous; }
    },
    account(email) {myEmail=email;paintTerminalPool();},
    role(role) {myRole=role;paintTerminalPool();},
    reasons(codes) {
      const queue_reasons = codes.map(code => ({count:1,queue_reason:"awaiting_lease",detail:code}));
      const s = {queued:codes.length,queue_reasons};
      return queueLines(s);
    },
    queue() {
      const s = {...data.slots, queued:2, longest_wait_s:89,
        queue_reasons:[{count:2,queue_reason:"project_concurrency",longest_wait_s:89}]};
      renderSlots(s,data.stats.project_usage);
      return queueLines(s);
    },
    redraw(summary=false) {
      if (summary) { termLast = data["pool/summary"]; paintTerm(); }
      renderWorkers(data.workers.workers.map(workerView), true);
      renderSlots(data.slots, data.stats.project_usage);
    },
    multi() {
      const w = {...data.workers.workers[0],id:"second-worker",worker_label:"Second worker"};
      renderWorkers([w,...data.workers.workers].map(workerView));
    }
  };
"""
SETUP = """
window.seedPool = (n,offline=false) => {
  const gb=2**30, machines=[], workers=[], project_usage=[];
  for (let i=1;i<=n;i++) {
    const host="test-"+i, id="w-"+i;
    const account=(adapter,pct)=>({adapter,health:"ok",usable:true,health_label:"可用",account_type:"subscription",
      pct, windows:[{label:"5 小时",pct},{label:"7 天",pct:90}]});
    const machine={title:i+"# "+host, model_label:"Mini PC", os_label:"Linux", name:host, pool_label:"在池", pool_state:"public",
      note:["办公室主机","机房 A","机房 B","测试终端名称很长用于验证在小屏幕上自动换行的情况超级超级长名称","备用主机"][i-1],
      mem_avail_mb:(i===2?.7:i===1?21:24)*1024, disk_free_mb:(i===2?379:i===1?402:197)*1024,
      disk_total_mb:256*1024, mem_total_mb:32*1024,
      space:{tasks:12.4*gb,mirrors:7*gb,code:1.1*gb,other:1.2*gb,disk_total:256*gb,disk_free:197*gb},
      cleanup:{at:1798124280,removed:3,freed_bytes:3.2*gb,free_bytes:197*gb}};
    if(i!==3){machine.disk_total_mb=512*1024;delete machine.space;delete machine.cleanup;}
    const groups=["claude_code","codex"].map(adapter=>{
      const running=offline?0:i===2?5:i===1&&adapter==="claude_code"?2:0;
      return {adapter,installed:true,usable:true,slots:5,running,free:5-running,
        cells:Array.from({length:5},(_,k)=>({state:offline?"off":k<running?"busy":"idle",task:{id:"sample",project:"default",
          session:k===0?"demo":null,title:"整理测试文档",color:"#4f46e5"}}))};
    });
    const slot_running=groups.reduce((r,g)=>r+g.running,0);
    const slot_available=offline?0:10-slot_running;
    const memory=i===2?{mem_short:true,mem_status_label:"内存不足",mem_status_label_en:"Low memory"}:{};
    machines.push({host,num:i,workers:[id],heavy_limit:3,heavy_limit_source:"auto",online:!offline,machine,groups,slot_running,slot_total:10,slot_available,...memory});
    workers.push({id,host,num:i,status:offline?"offline":"online",heartbeat_age_s:offline?300:1,machine,token:"own",
      remote:{rustdesk:{installed:true,id:"123456"}},slot_running,slot_total:10,slot_available,...memory,
      adapters:["claude_code","codex"],usage:[account("claude_code",[52,31,88][i-1]??74),account("codex",[67,18,94][i-1]??91)]});
    project_usage.push({project:"default",host,adapter:"codex",tasks:4,tokens:10000});
  }
  const running=machines.reduce((r,m)=>r+m.slot_running,0);
  data.slots={machines,total:n*10,running,queued:0,slot_available:offline?0:n*10-running,by_adapter:{codex:5*n,claude_code:5*n},
    projects:[{name:"default",color:"#4f46e5",reserved_slots:2,running,queued:0}]};
  data.workers={workers}; data.stats={running,queued:0,project_usage};
  data["pool/summary"]={public_total:n,public_online:offline?0:n,public_usable:offline?0:n,private_usable:0};
};
seedPool(3);
"""


def pool_page(browser, locale):
    ctx = browser.new_context(locale=locale, offline=True, viewport=dict(width=1440, height=1050))
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(e.message))
    page.add_init_script("const loadWords = window.fetch;" + MOCK + """
      const mockApi = window.fetch;
      window.fetch = (url, opts) => String(url).startsWith("/admin/i18n/") ? loadWords(url, opts) : mockApi(url, opts);
    """)
    def respond(r):
        if r.request.url == URL:
            return r.fulfill(content_type="text/html", body="<html></html>")
        return serve_words(r) or r.abort()

    page.route("**/*", respond)
    page.set_default_timeout(60000)
    boot = "  (async () => {  // boot:"
    open_page(page, SETUP, HTML.replace(boot, HOOK + boot), "devices")
    expect(page.locator("#workers .dev")).to_have_count(3, timeout=20000)
    page.set_default_timeout(8000)
    page.evaluate("visibility(true)")  # freeze scheduled reads during synthetic draws
    yield page
    ctx.close()
    assert not errors


@pytest.fixture(scope="module")
def pool(browser):
    yield from pool_page(browser, "zh-CN")


@pytest.fixture(scope="module")
def english_pool(browser):
    yield from pool_page(browser, "en-US")


@pytest.mark.parametrize("worker,machine,text,action,quota", [
    ({}, {}, "正常，还能接 8 个", False, False),
    ({"status":"revoked"}, {}, "已吊销", False, False),
    ({}, {"machine":{"pool_state":"offline"}}, "已下线", False, False),
    ({"maintenance":True}, {}, "维护中", False, False),
    ({"heartbeat_age_s":300}, {}, "离线 5 分钟", True, False),
    ({"heartbeat_age_s":None}, {}, "终端离线", True, False),
    ({}, {"online":False}, "离线不足 1 分钟", True, False),
    ({"heartbeat_age_s":300,"request_age_s":200}, {}, "工位程序失联", True, False),
    ({"heartbeat_age_s":900,"request_age_s":620}, {}, "离线 15 分钟", True, False),
    ({}, {"machine":{"lease_paused":True}}, "任务多次超时", True, False),
    ({}, {"machine":{"low_disk":True}}, "磁盘空间不足", True, False),
    # 15.7 GB free and a clean-up that missed its own target: no shortage, nothing to do (Maintainer, 2026-12-25)
    ({}, {"machine":{"disk_free_mb":16025,"cleanup":{"goal_met":False,"deep":{"needs_confirm":[{}]*5},
                                                     "accounting":{"exhausted":True}}}}, "正常，还能接 8 个", False, False),
    # An external drive that is slow to answer, the engine's own tools, one account used up: the terminal goes on
    # taking tasks, so its line says that (Maintainer, 2026-12-25: nine tasks ran under 「工作盘异常」).
    ({}, {"machine":{"read_warning":"disk"}}, "正常，还能接 8 个", False, False),
    ({"onboard":{"blocked":[{"item":i,"status":"failed","fix_state":"manual"} for i in ("engine", "blender", "age", "whisper_model")]}},
     {}, "正常，还能接 8 个", False, False),
    ({"usage":[{"adapter":"claude_code","health":"quota"}]}, {}, "正常，还能接 8 个", False, True),
    ({"work_root_warning":"工作目录回落到系统盘"}, {}, "工作盘未挂载", True, False),
    # Something to handle, while the terminal goes on taking tasks: its state stays 正常 (2026-12-29).
    ({"pending_host":"name"}, {}, "正常，还能接 8 个", True, False),
    ({"upgrade_blocked":True}, {}, "正常，还能接 8 个", True, False),
    ({"upgrade_wait":"low_disk"}, {}, "正常，还能接 8 个", True, False),
    ({"usage":[{"adapter":"codex","health":"auth","usable":False}]}, {}, "GPT 登录失效", True, False),
    ({"usage":[{"adapter":"codex","health":"model","usable":False}]}, {}, "正常，还能接 8 个", False, False),
    ({"onboard":{"blocked":[{"item":"python","status":"failed"}]}}, {}, "终端环境检查未通过", True, False),
    ({"mem_short":True}, {"slot_available":0}, "内存不足，暂停接收任务", False, False),
    ({"usage":[{"adapter":"claude_code","health":"quota"}]}, {"slot_available":0}, "Claude 额度已用完，恢复时间未知", False, True),
    ({"usage":[{"adapter":"claude_code","health":"quota","quota_recovery_at":"2099-01-01T12:00:00Z"}]}, {"slot_available":0}, "Claude 额度已用完，1/", False, True),
    ({"upgrade_wait":"handover"}, {}, "升级中", False, False),
    ({"upgrade_wait":"handover","old_running":1}, {}, "升级中", False, False),
    # The new program already takes tasks; the old one only finishes what it holds.
    ({"old_running":1,"upgrade_wait":None,"upgrade_error":None}, {}, "正常，还能接 8 个", False, False),
    ({"upgrade_error":{"code":"UPGRADE_START_FAILED"}}, {}, "升级失败", False, False),
    ({}, {"machine":{"pool_state":"private"}}, "私用", False, False),
    ({"no_usable_executor":True}, {"slot_available":0}, "暂无可用账号", False, False),
    ({}, {"slot_available":None}, "在线，工位数未知", False, False),
    ({"running":5}, {"slot_available":0}, "工位已满", False, False),
    ({}, {"slot_available":0}, "暂停接收任务", False, False),
    ({"onboard":{"blocked":[{"item":"python","fix_state":"fixing"}]}}, {}, "正常", False, False),
])
def test_terminal_status(pool, worker, machine, text, action, quota):
    message, needs_action, depleted = pool.evaluate("args=>poolTest.status(...args)", [worker, machine])
    assert text in message
    assert (needs_action, depleted) == (action, quota)


@pytest.mark.parametrize("health,reason,label,manual", [
    ("api_balance", None, "API 余额不足", True),
    ("error", "API 余额不足", "API 余额不足", True),
    ("missing", None, "缺少组件", True),
    ("model", None, "模型不可用", True),
    ("error", "命令退出码 7", "命令退出码 7", True),
    ("timeout", None, "环境检查超时", False),
    ("startup_timeout", None, "启动超时", False),
    ("api_temporary", None, "API 临时故障", False),
])
def test_account_reason_stays_in_column_while_other_slots_are_free(pool, health, reason, label, manual):
    account = dict(adapter="codex", health=health, health_reason=reason, usable=False, blocked=True)
    worker = dict(usage=[account, dict(adapter="claude_code", health="ok", usable=True)])
    if health == "missing":
        worker["onboard"] = {"blocked": [{"item": "codex", "status": "failed", "fix_state": "manual"}]}
    machine = dict(slot_available=2, groups=[dict(adapter="codex", installed=health != "missing", slots=3)])
    assert pool.evaluate("a=>poolTest.status(...a)", [worker, machine]) == ["正常，还能接 2 个", False, False]
    assert label in pool.evaluate("a=>poolTest.column(...a)", [worker, machine, "codex"])
    worker["usage"].pop()
    machine["slot_available"] = 0
    title = label if label == "API 余额不足" else "GPT " + label
    assert pool.evaluate("a=>poolTest.status(...a)", [worker, machine]) == [title, manual, False]


def test_action_count_follows_the_headline(pool):
    # API balance, alternate route, lost API login, never signed in, transient failure.
    pool.evaluate("""() => {
      seedPool(5);
      for (const [i, w] of data.workers.workers.entries()) {
        const m = data.slots.machines[i];
        const free = i === 0 || i === 4 ? 0 : 3;
        w.slot_available = m.slot_available = free;
        const gpt = {adapter:"codex", account_type:"relay", platform:"TeamRelay",
          health:i === 4 ? "startup_timeout" : "api_balance", usable:false, blocked:true};
        w.usage = [gpt];
        if (free) w.usage.push({adapter:"claude_code", health:"ok", usable:true});
        if (i === 2) w.usage[1] = {adapter:"claude_code", health:"api_auth", usable:false, unused:false};
        if (i === 3) w.usage[0] = {adapter:"codex", health:"auth", usable:false, unused:true};
      }
      poolTest.redraw();
    }""")
    try:
        rows = pool.locator("#workers .dev")
        expect(rows.first.locator(".poolStatus")).to_have_text("API 余额不足")
        expect(rows.first.locator(".poolHint b")).to_have_text("API 余额不足")
        expect(rows.first.locator(".poolHint span")).to_have_text("充值后自动恢复。")
        # The table says the state in one word; how many more it takes stands in its own column.
        expect(rows.nth(1).locator(".poolStatus")).to_have_text("在池")
        expect(rows.nth(1).locator(".poolStatus")).to_have_attribute("title", "正常，还能接 3 个")
        expect(rows.nth(1).locator(".poolFree")).to_have_text("空闲 3 个")
        expect(rows.nth(1).locator(".poolHint")).to_have_count(0)
        rows.nth(1).locator(".r").click()       # what each account has left stands in the opened row
        expect(rows.nth(1).locator("[data-adapter=codex] .poolBalance .full")).to_have_text("API 余额不足")
        rows.nth(1).locator(".r").click()
        expect(rows.nth(2).locator(".poolHint b")).to_have_text("Claude 登录失效")
        rows.nth(3).locator(".r").click()
        expect(rows.nth(3).locator("[data-adapter=codex] .poolNone")).to_have_text("未接入")
        rows.nth(3).locator(".r").click()
        expect(pool.locator("#slotStats .badNum")).to_have_text("2")
        expect(pool.locator("#devSeg [data-d=bad]")).to_have_text("待处理 2")
        pool.locator("#slotStats .badNum").click()
        expect(rows).to_have_count(2)
        expect(rows.locator(".poolStatus")).to_have_text(["API 余额不足", "登录失效"])
    finally:
        pool.locator("#devSeg [data-d=all]").click()
        pool.evaluate("poolTest.draw(3)")


def test_long_account_reason_wraps_on_mobile_and_desktop(pool):
    message = "配置文件无法读取，缺少项目工作目录的访问权限"
    try:
        pool.evaluate("""reason => {
          seedPool(1);
          const w = data.workers.workers[0];
          w.slot_available = data.slots.machines[0].slot_available = 0;
          w.usage = [{adapter:"codex", health:"error", usable:false, blocked:true, health_reason:reason}];
          poolTest.redraw();
        }""", message)
        expect(pool.locator("#workers .poolStatus")).to_have_text(message)
        for width in (390, 1024, 1440):
            pool.set_viewport_size({"width": width, "height": 960})
            assert pool.locator("#workers .dev").evaluate("""e => [e, ...e.querySelectorAll(
              '.poolStatus,.poolBalance.bad,.poolHint,.poolHint b')].every(n => n.scrollWidth <= n.clientWidth + 1)""")
    finally:
        pool.set_viewport_size({"width": 1440, "height": 1050})
        pool.evaluate("poolTest.draw(3)")


def test_pool_queue_balance_and_quota_waits(pool, english_pool):
    draw = """() => {
      const when = h => new Date(Date.UTC(2099, 0, 1, h, 7)).toISOString();
      const s = {...data.slots, queued:6, longest_wait_s:120, queue_reasons:[
        {queue_reason:"no_matching_executor",detail:"adapter_api_balance",count:1},
        {queue_reason:"adapter_quota_exhausted",detail:"session_quota",count:2,quota_recovery_at:when(15)},
        {queue_reason:"adapter_quota_exhausted",count:3,quota_recovery_at:when(9)}]};
      poolTest.draw(3);
      data.slots = s;
      poolTest.redraw();
      return [...document.querySelectorAll("#slotWarn .qWarn > span:not(.qHint)")].slice(1).map(e=>e.textContent);
    }"""
    try:
        assert pool.evaluate(draw) == ["1 个任务等待充值", "5 个任务等待额度恢复，最早 09:07"]
        assert english_pool.evaluate(draw) == ["1 task waiting for a top-up", "5 tasks waiting for quota to reset, earliest at 09:07"]
        pool.evaluate("""() => {
          for (const g of data.slots.queue_reasons) g.quota_recovery_at="2001-01-01T01:01:00Z";
          poolTest.redraw();
        }""")
        expect(pool.locator("#slotWarn")).to_contain_text("5 个任务等待额度恢复")
        expect(pool.locator("#slotWarn")).not_to_contain_text("最早")
    finally:
        for tab in (pool, english_pool):
            tab.evaluate("poolTest.draw(3)")


def test_available_account_with_low_quota_is_neutral(pool):
    report = {"adapter": "codex", "health": "ok", "pct": 3, "level": "red", "blocked": False}
    for windows in ([], [{"label": "5h", "pct": 3}]):
        details, seat = pool.evaluate("u => poolTest.lowQuota(u)", dict(report, windows=windows))
        for text, flagged in (details, seat):
            assert "剩余 3%" in text and not flagged


def test_paid_by_use_has_no_unknown_allowance(pool):
    f"""{1:d}# Claude goes through TeamRelay: nothing is unknown about its allowance, it has none."""
    text = pool.evaluate("""poolTest.column({usage:[{adapter:"claude_code",health:"ok",usable:true,account_type:"relay",
        platform:"TeamRelay"}]}, {slot_available:1,groups:[{adapter:"claude_code",slots:5,running:4}]}, "claude_code")""")
    assert "TeamRelay · 按量计费" in text and "额度未知" not in text and "4 / 5" in text
    # 示例工位: an older worker still reports 100 % for an account that is paid by use.
    text = pool.evaluate("""poolTest.column({usage:[{adapter:"codex",health:"ok",usable:true,account_type:"relay",
        platform:"TeamRelay",pct:100}]}, {slot_available:4,groups:[{adapter:"codex",slots:5,running:1}]}, "codex")""")
    assert "TeamRelay · 按量计费" in text and "剩余" not in text and "1 / 5" in text


def test_cleanup_tables_and_permissions(pool):
    gb = 2**30
    receipt = dict(at=5940, removed=0, freed_bytes=0, free_bytes=3 * gb, target_bytes=20 * gb, goal_met=False,
                   accounting={"timed_out": True}, breakdown=[dict(name="用户文档", bytes=None, cleanable=False, timeout=True)],
                   finished_dirs=dict(removed=0, freed_bytes=0, kept=3, retention_days=3,
                                      kept_by_reason={"future_code": dict(n=1, bytes=gb), "not_reached": dict(n=2, bytes=9 * gb)},
                                      kept_top=[dict(task="t_002", reason="not_reached", bytes=gb),
                                                dict(task="t_001", reason="not_reached", bytes=8 * gb)]),
                   deep=dict(id="a" * 32, needs_confirm=[dict(path="/Users/test/Downloads", bytes=gb, mtime=5940,
                                                             action="核对内容并备份后删除"),
                                                        dict(path="/Library", inspect_only=True, command="du -h -d 1 /Library")]),
                   eviction=dict(kept_total=1, kept=[dict(task="t_001", bytes=gb, reason="outputs_not_uploaded",
                                                         detail="outputs/ holds files the server does not have")]))
    box = pool.locator("#testCare")
    try:
        text = pool.evaluate("r => poolTest.receipt(r, 'admin')", receipt)
        for raw in ("future_code", "not_reached", "outputs/", "t_001", "undefined", "NaN"):
            assert raw not in text
        expect(box.locator(".careSummary > *")).to_have_text(["清理超时，下轮继续", "释放 0 GB", "剩余 3 GB",
                                                              "目标 20 GB", "上次清理 01:39"])
        expect(box.locator("h4")).to_have_text(["保留的任务文件", "占用分布", "待确认删除2 项"])
        expect(box.locator(".careReason summary")).to_have_text(["本轮时间用完了。下轮会接着检查这些目录。", "其他原因"])
        expect(box.locator(".careReason").last).to_have_attribute("title", "future_code")
        expect(box.locator(".careTop")).to_be_hidden()
        box.locator(".careReason").first.locator("td").last.evaluate("e => e.click()")
        expect(box.locator(".careTop")).to_be_visible()
        expect(box.locator(".careTop .careTask")).to_have_text(["检查全站失效链接", "t_002"])
        assert "t_001" in box.locator(".careTask").first.get_attribute("title")
        expect(box.locator(".careTop")).to_contain_text("23:47")
        expect(box.locator(".diskBreakdown .num")).to_have_text("未测出")
        expect(box.locator(".diskBreakdown .warn")).to_have_text("需人工处理")
        assert not box.locator('[data-care="record"]').evaluate("e => e.open")
        assert "部分输出文件尚未上传" in text and "保留期3 天" in text
        expect(box.locator(".deepCare button")).to_have_text(["删除", "查看命令", "已处理"])
        expect(box.locator(".deepCare code")).to_be_hidden()
        box.locator(".deepCare button").nth(1).evaluate("e => e.click()")
        expect(box.locator(".deepCare code")).to_be_visible()
        pool.evaluate("r => poolTest.receipt(r, 'reader')", receipt)
        expect(box.locator(".deepCare button")).to_have_count(0)
        pool.evaluate("r => poolTest.receipt(r, 'offline')", receipt)
        expect(box.locator(".deepCare button:disabled")).to_have_count(2)
        receipt["confirmed"] = {"path": "/Library", "status": "等待机器执行"}
        pool.evaluate("r => poolTest.receipt(r, 'admin')", receipt)
        expect(box.locator(".careSummary strong")).to_have_text("清理中")
        expect(box.locator(".deepCare button:disabled")).to_have_count(2)
    finally:
        pool.evaluate("document.querySelector('#testCare')?.remove()")


CLEAN_API = "machines/test-3/cleanup"
BUSY_TIP = "清理进行中，完成后可以再次清理。"


@pytest.fixture
def clean_card(pool):
    """The opened card of test-3, which has a finished cleanup and is online."""
    pool.evaluate("""k => { seedPool(3); poolTest.redraw(); hold[k] = false; delete fail[k]; delete data[k]; calls.length = 0; }""",
                  CLEAN_API)
    card = pool.locator('#workers .dev[data-host="test-3"]')
    if not card.locator(".dd").count():
        card.locator("button.r").click()
    yield card
    pool.evaluate("k => { release(k); release('workers'); delete fail[k]; delete data[k]; visibility(true); seedPool(3); poolTest.redraw(); }",
                  CLEAN_API)
    if card.locator(".dd").count():
        card.locator("button.r").click()


def clean_buttons(card, name):
    """The one in the space block and the one in the menu."""
    menu = card.locator(".poolMore")
    if not menu.evaluate("e => e.open"):
        menu.locator("summary").click()
    return [card.locator(".machineCare .clean button"), menu.get_by_role("button", name=name, exact=True)]


def both_busy(card):
    for button in clean_buttons(card, "清理中"):
        expect(button).to_have_count(1)
        expect(button).to_be_disabled()
        expect(button).to_have_attribute("title", BUSY_TIP)
    expect(card.locator(".machineCare .clean")).to_have_text("清理中")
    expect(card).not_to_contain_text("等待终端清理")


def both_ready(card):
    for button in clean_buttons(card, "立即清理"):
        expect(button).to_have_count(1, timeout=15000)
        expect(button).to_be_enabled()


@pytest.mark.parametrize("change", [
    "m.cleanup_request = {requested_at: '2026-12-29T01:00:00Z'}",
    "m.cleanup.confirmed = {path: '/x', status: '等待机器执行'}",
    "m.cleanup.goal_met = false",
    "delete m.cleanup; m.cleanup_request = {requested_at: '2026-12-29T01:00:00Z'}",
])
def test_clean_button_is_off_while_cleaning(pool, clean_card, change):
    both_ready(clean_card)
    pool.evaluate("change => { new Function('m', change)(data.slots.machines[2].machine); poolTest.redraw(); }", change)
    both_busy(clean_card)
    expect(clean_card.locator(".machineCare > :first-child")).to_contain_text("清理中")


@pytest.mark.parametrize("place", [0, 1])
def test_clean_button_sends_one_request_and_comes_back(pool, clean_card, place):
    button = clean_buttons(clean_card, "立即清理")[place].element_handle()
    pool.evaluate("k => { hold[k] = true; }", CLEAN_API)
    # quick clicks in one go: on the pressed button, and on whatever stands there after each of them
    pool.evaluate("""b => { for (let i = 0; i < 5; i++) { b.click();
      document.querySelectorAll('.dev[data-host="test-3"] .clean button').forEach(x => x.click()); } }""", button)
    both_busy(clean_card)
    pool.evaluate("poolTest.redraw()")               # a refresh from before the answer
    both_busy(clean_card)
    # answered, but the page is not read again yet
    pool.evaluate("""k => { hold.workers = true; data[k] = {requested_at: "2026-12-29T01:00:00Z"}; release(k); }""", CLEAN_API)
    pool.wait_for_function("(replies.workers || []).length > 0")
    both_busy(clean_card)
    pool.evaluate("""() => { data.slots.machines[2].machine.cleanup_request = {requested_at: "2026-12-29T01:00:00Z"};
                             release("workers"); }""")
    both_busy(clean_card)
    assert pool.evaluate("k => calls.filter(x => x === k).length", CLEAN_API) == 1
    # the report arrives with the page's own timed read
    pool.evaluate("""() => { const m = data.slots.machines[2].machine; delete m.cleanup_request; m.cleanup.at += 60;
                             visibility(false); }""")
    both_ready(clean_card)


def test_clean_button_comes_back_after_a_failure(pool, clean_card):
    pool.evaluate("k => { fail[k] = 500; data[k] = {error_code: 'X', error_msg: '服务器暂时不可用'}; }", CLEAN_API)
    clean_card.locator(".machineCare .clean button").click()
    expect(pool.locator("#askTitle")).to_have_text("清理请求失败")
    expect(pool.locator("#askText")).to_have_text("服务器暂时不可用")
    pool.locator("#askYes").click()
    both_ready(clean_card)


def test_clean_button_stays_off_when_the_next_read_fails(pool, clean_card):
    pool.evaluate("() => { fail.slots = fail.workers = 500; }")
    try:
        clean_card.locator(".machineCare .clean button").click()
        expect(pool.locator("#updated")).to_have_text("连接失败")
        both_busy(clean_card)
    finally:
        pool.evaluate("() => { delete fail.slots; delete fail.workers; }")


def test_clean_button_offline(pool, clean_card):
    pool.evaluate("() => { seedPool(3, true); poolTest.redraw(); }")
    for button in clean_buttons(clean_card, "立即清理"):
        expect(button).to_be_disabled()
        expect(button).to_have_attribute("title", "终端离线，上线后再清理")
    expect(clean_card.locator(".machineCare .clean span")).to_have_text("终端离线，不能清理")


def test_clean_button_words():
    for lang in ("en", "ko", "es"):
        words = json.loads((STATIC / f"i18n/{lang}.json").read_text(encoding="utf-8"))
        assert words["清理中"] and words[BUSY_TIP] and "等待终端清理" not in words


@pytest.mark.parametrize("width,mode", [(1440, "simple"), (390, "map")])
def test_delete_terminal_offline(pool, width, mode):
    path = "machines/test-1/pool"
    pool.set_viewport_size(dict(width=width, height=844))
    pool.evaluate("""() => {
        seedPool(3, true);
        Object.assign(data.workers.workers[0], {heartbeat_age_s:null, cloud_upload:true});
        poolTest.redraw();
        calls.length = 0;
    }""")
    pool.locator(f'#poolMode [data-view="{mode}"]').click()
    card = pool.locator('#devCard .dev[data-host="test-1"]')
    menu, hint = card.locator(".poolMore"), card.locator(".poolHint")
    dialog = pool.get_by_role("dialog", name=f"删除终端 {1:d}# test-1？")
    try:
        expect(hint.locator("b")).to_have_text("终端离线")
        hint.get_by_role("button", name="删除终端").click()
        expect(dialog).to_contain_text("删除后从列表消失并释放台数，任务记录保留。再次使用需要重新添加。")
        expect(dialog).not_to_contain_text("正在运行")
        dialog.get_by_role("button", name="取消").click()
        assert pool.evaluate("k => !calls.includes(k)", path)
        menu.locator("summary").click()
        remove = menu.locator("hr + button:last-child")
        expect(remove).to_have_text("删除终端")
        expect(menu.get_by_text("移出算力池")).to_be_visible()
        assert menu.locator(":scope > div").evaluate("""e => {
            const r = e.getBoundingClientRect(), area = document.querySelector('#pages').getBoundingClientRect();
            return r.left >= 0 && r.right <= innerWidth && r.top >= Math.max(0,area.top) &&
              r.bottom <= Math.min(innerHeight,area.bottom) &&
              e.scrollWidth <= e.clientWidth && e.lastChild.offsetHeight === e.querySelector('button').offsetHeight;
        }""")
        remove.click()
        expect(dialog).to_be_visible()
        confirm = dialog.get_by_role("button", name="删除", exact=True)
        pool.evaluate("k => {fail[k]=409; data[k]={error_msg:'示例错误'};}", path)
        confirm.click()
        expect(dialog.get_by_role("alert")).to_have_text("示例错误")
        expect(confirm).to_be_enabled()
        pool.evaluate("""k => {
            delete fail[k]; delete data[k]; calls.length=0; hold[k]=true;
            data.workers.workers.shift(); data.slots.machines.shift();
        }""", path)
        confirm.evaluate("e => {e.click();e.click()}")
        expect(confirm).to_be_disabled()
        assert pool.evaluate("window.write") == ["PUT", path, {"state": "removed", "confirm_host": "test-1"}]
        assert pool.evaluate("k => calls.filter(x=>x===k).length", path) == 1
        pool.evaluate("release", path)
        expect(dialog).to_have_count(0)
        expect(card).to_have_count(0)
        expect(pool.get_by_text("已删除", exact=True)).to_be_in_viewport()
    finally:
        pool.evaluate("""k => {
            release(k); delete fail[k]; delete data[k]; poolDeleteDlg.close(); poolTest.draw(3);
        }""", path)
        pool.locator('#poolMode [data-view="simple"]').click()
        pool.set_viewport_size(dict(width=1440, height=1050))


def test_delete_terminal_running_and_permissions(pool):
    pool.evaluate(f"""() => {{
        seedPool(1);
        const w = data.workers.workers[0];
        w.running = 1;
        w.machine.title = "{1:d}# office-0421";
        data.workers.workers.push({{...w, id:"second", running:2}});
        poolTest.redraw();
    }}""")
    menu = pool.locator("#devCard .poolMore")
    try:
        menu.locator("summary").click()
        menu.get_by_role("button", name="删除终端").click()
        dialog = pool.get_by_role("dialog")
        expect(dialog).to_have_accessible_name(f"删除终端 {1:d}# office-0421？")
        expect(dialog).to_contain_text("有 3 个任务正在运行。删除不会中断这些任务，终端仍可回传结果，但不再接收新任务。")
        pool.keyboard.press("Escape")
        pool.evaluate("poolTest.draw(1,true)")
        for role in ("member", "owner"):
            pool.evaluate("poolTest.role", role)
            menu.locator("summary").click()
            expect(pool.locator("#devCard").get_by_text("删除终端")).to_have_count(0)
            pool.keyboard.press("Escape")
    finally:
        pool.evaluate("poolDeleteDlg.close(); poolTest.role('admin'); poolTest.draw(3)")


def test_pool_menu_take_offline_keeps_history_and_states(pool):
    path = "machines/test-1/pool"
    pool.evaluate("""k => {
        poolTest.draw(3);
        data[k] = {actor:"admin", history:[{state:"public", label:"公共", actor:"admin", members:[], at:"2026-12-25T00:00:00Z"}]};
    }""", path)
    menu = pool.locator("#workers .poolMore").first
    menu.locator("summary").click()
    menu.get_by_role("button", name="移出算力池").click()
    try:
        expect(pool.locator("#poolState")).to_have_value("offline")
        assert pool.locator("#poolState option").evaluate_all("opts => opts.map(o=>o.value)") == [
            "public", "private", "offline", "removed"]
        expect(pool.locator("#poolHistory")).to_contain_text("admin · 公共")
    finally:
        pool.evaluate("k => {poolDlg.close(); delete data[k]}", path)


@pytest.mark.parametrize("locale,label", [("en-US", "Delete terminal"), ("ko-KR", "단말 삭제"), ("es-ES", "Eliminar terminal")])
def test_delete_terminal_words(browser, locale, label):
    for page in pool_page(browser, locale):
        page.set_viewport_size(dict(width=390, height=844))
        menu = page.locator("#workers .poolMore").first
        menu.locator("summary").click()
        expect(menu.locator(".poolDelete")).to_be_in_viewport(ratio=1)
        menu.get_by_role("button", name=label, exact=True).click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text(f"{1:d}# test-1")
        expect(dialog).to_contain_text("2")
        assert not any("\u4e00" <= char <= "\u9fff" for char in dialog.inner_text())
        assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth")


def test_layout_refresh_keyboard_and_scale(pool):
    p = pool
    path = os.environ.get("POOL_SHOTS")

    def shot(name):
        if path:
            p.screenshot(path=str(Path(path, name + ".png")))

    expect(p.locator("#poolSentence")).to_have_text("3 台终端在线，可再运行 18 个任务")
    expect(p.locator("#slotRows")).to_be_empty()
    assert "未上报" not in p.locator("#workers").inner_text()
    for width, height in [(1440, 1050), (1280, 960), (1024, 940), (390, 844)]:
        p.set_viewport_size(dict(width=width, height=height))
        assert p.evaluate("document.documentElement.scrollWidth<=innerWidth && devCard.scrollWidth<=devCard.clientWidth")
        expect(p.locator("#detail")).to_be_hidden()
        if width == 390:
            p.evaluate("scrollTo(0,0)")
            # Phone actions are 36–44 px. Each segment sits in a 36 px control with 4 px padding.
            assert p.evaluate("""[...document.querySelectorAll('.page[data-page=devices] button')].filter(b => {
              if (!b.offsetParent) return false;
              const h = b.getBoundingClientRect().height;
              return b.closest('#poolMode') ? h !== 28 || b.parentElement.offsetHeight !== 36 : h < 36 || h > 44;
            }).map(b=>b.outerHTML)""") == []
        shot("pool-" + str(width))
    rules = p.locator("#slotRules > summary")
    rules.click()
    terms = p.locator("#slotRules .qterm button.q")
    expect(terms).to_have_count(4)
    assert terms.evaluate_all("""buttons => buttons.every(button => {
      button.scrollIntoView({block: "center"});
      const r = button.getBoundingClientRect(), word = button.previousElementSibling.getBoundingClientRect();
      return r.height >= 44 && r.width >= 44 && Math.abs(word.top - r.top) <= 3 &&
        Math.abs(r.left - word.right) <= 5 && r.right <= innerWidth &&
        document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === button;
    })""")
    rules.click()
    p.set_viewport_size(dict(width=1280, height=960))
    card = p.locator("#workers .dev").nth(2)
    card.locator(".r").click()
    card.evaluate("e => { document.activeElement.blur(); e.scrollIntoView({block:'center'}); }")
    shot("pool-space")
    card.locator('[role=tab]').first.focus()
    p.keyboard.press("ArrowRight")
    expect(card.locator(".machineUsage")).to_be_visible()
    card.locator(".machineUsage summary").click()
    p.evaluate("poolTest.draw(3)")
    expect(card.locator(".machineUsage details")).to_have_js_property("open", True)
    expect(card.locator(".machineUsage summary")).to_be_focused()
    card.locator("[data-tab=quota]").click()
    expect(card.locator(".exs")).to_contain_text("7 天")
    card.locator("[data-tab=run]").click()
    expect(card.locator(".poolSlots")).to_have_count(2)
    card.locator(".r").click()
    card.locator(".poolMore summary").click()
    expect(card.locator(".poolMore a")).to_have_attribute("href", "rustdesk://123456")
    p.keyboard.press("Escape")
    expect(card.locator(".poolMore summary")).to_be_focused()
    p.locator("#poolMode [data-view=map]").click()
    expect(p.locator("#workers")).to_be_empty()
    expect(p.locator("#slotRows .slrow")).to_have_count(3)
    p.evaluate("document.getElementById('pages').scrollTop=0;scrollTo(0,0)")
    shot("pool-map")
    p.evaluate("poolTest.account('second@example.invalid')")
    expect(p.locator("#slotRows")).to_be_empty()
    p.evaluate("poolTest.account('a@example.invalid')")
    expect(p.locator("#slotRows .slrow")).to_have_count(3)
    p.locator("#poolMode [data-view=simple]").click()
    for n in (1, 5, 0, 50):
        ms = p.evaluate("poolTest.draw", n)
        expect(p.locator("#workers .dev")).to_have_count(n)
        assert p.evaluate("devCard.scrollWidth<=devCard.clientWidth")
        if n == 5:
            expect(p.locator(".poolName h2").nth(3)).to_have_text(f"{4:d}# test-4")      # the number and the machine, its note below
            expect(p.locator(".poolName small").nth(3)).to_contain_text("超级超级长名称")
        if n == 50:
            if path:
                Path(path, "timing.json").write_text(json.dumps({"terminals": n,"render_ms": ms}))
            expect(p.locator("#workers .poolBody")).to_have_count(50, timeout=15000)
            last = p.locator("#workers .dev").last
            expect(last.locator(".poolRun")).to_be_visible()
            last.locator(".r").click()
            expect(last.locator(".poolSquares i")).to_have_count(10)
            expect(last.locator('[data-tab="space"]')).to_be_focused()
            last.locator(".r").click()
            assert ms < 300
    p.evaluate("poolTest.draw(5,true)")
    expect(p.locator("#devSeg [data-d=bad]")).to_have_text("待处理 5")
    p.locator("#devSeg [data-d=quota]").click()
    expect(p.locator("#workers .dev")).to_have_count(0)
    p.locator("#devSeg [data-d=all]").click()
    p.evaluate("poolTest.draw(3)")

def test_one_card_per_host_and_queue(pool, english_pool):
    p = pool
    p.locator('#poolMode [data-view="simple"]').click()
    p.evaluate("poolTest.draw(3)")
    p.evaluate("poolTest.multi()")
    expect(p.locator("#workers .dev")).to_have_count(3)
    card = p.locator('#workers .dev[data-host="test-1"]')
    card.locator(".r").click()
    expect(card.locator('[data-tab="space"]')).to_be_focused()
    card.locator('[data-tab="run"]').click()
    expect(card.locator(".poolWorker")).to_have_count(2)
    expect(card.locator(".poolWorker").first).to_contain_text("Second worker")
    expect(card.locator(".poolWorker").last).to_contain_text("w-1")
    card.locator(".r").click()
    p.evaluate("poolTest.queue()")
    english = english_pool.evaluate("poolTest.queue()")
    assert "2 tasks queued" in english[0] and "Project limit reached" in english[1]
    expect(p.locator("#poolSentence")).to_be_hidden()
    expect(p.locator("#slotWarn")).to_contain_text("项目并发已满 · 2 个任务")
    expect(p.locator("#slotWarn .qHint")).to_have_text("查看排队任务")
    expect(p.locator("#slotCard .leaseOpen")).to_be_visible()
    if path := os.environ.get("POOL_SHOTS"):
        p.evaluate("document.getElementById('pages').scrollTop=0;scrollTo(0,0)")
        p.screenshot(path=str(Path(path, "pool-queue.png")))
    p.evaluate("poolTest.draw(3)")

def test_checkpoint_and_memory_reasons(pool, english_pool):
    codes = ["handoff_published_checkpoint", "handoff_memory_pressure", "handoff_memory_short"]
    zh = pool.evaluate("poolTest.reasons", codes)
    en = english_pool.evaluate("poolTest.reasons", codes)
    for i, (label, english) in enumerate([
        ("检查点已发布", "Checkpoint published"),
        ("原机器内存压力高", "under memory pressure"),
        ("原机器可用内存不足", "short of memory"),
    ], 1):
        assert label in zh[i] and "等待工位接收任务" in zh[i]
        assert english in en[i] and "Waiting for a slot to accept the task" in en[i]


def test_slow_heartbeat_card_and_overview(pool):
    pool.locator('#poolMode [data-view="simple"]').click()
    pool.evaluate("poolTest.slow({since:'2026-12-25T04:52:43Z', stall_s:77, why:'内存吃紧'})")
    status, overview = pool.locator("#workers .poolStatus"), pool.locator("#ovMachines .nm small")
    expect(status).to_contain_text("在线 · 响应缓慢")
    expect(status).to_have_attribute("title", "主程序无响应 77 秒（内存不足），恢复后自动接收任务。")
    expect(overview).to_contain_text("在线 · 响应缓慢")
    expect(overview).to_have_attribute("title", "内存不足，终端已 77 秒未响应。")
    pool.evaluate("poolTest.slow(null)")
    expect(status).not_to_contain_text("响应缓慢")
    expect(overview).not_to_contain_text("响应缓慢")
    pool.evaluate("poolTest.draw(3)")


def test_cloud_switch(pool):
    pool.evaluate("""() => {
        seedPool(3);
        data.workers.workers[0].cloud_upload = true;
        poolTest.multi();
    }""")
    cards = pool.locator("#workers .dev")
    first = cards.locator(".poolMore").first
    first.locator("summary").click()
    toggle = first.get_by_role("switch", name="存到云端")
    expect(toggle).to_have_attribute("aria-checked", "true")
    if shots := os.getenv("CLOUD_UPLOAD_SHOTS"):
        pool.screenshot(path=str(Path(shots) / "terminal-pool.png"))
    pool.evaluate("data.workers.workers[0].cloud_upload = false")
    toggle.click()
    assert pool.evaluate("window.write") == ["PATCH", "machines/test-1", {"cloud_upload": False}]
    first.locator("summary").click()
    expect(toggle).to_have_attribute("aria-checked", "false")
    first.locator("summary").click()
    cards.nth(1).locator(".poolMore summary").click()
    expect(cards.nth(1).get_by_role("switch")).to_have_count(0)


def test_connected_and_unused_columns(pool):
    pool.evaluate("""() => {
      seedPool(1);
      const w = data.workers.workers[0], m = data.slots.machines[0];
      Object.assign(w.usage[0], {unused:true, health:'auth', usable:false, blocked:true});
      w.gemini_setup = true;
      w.adapters.push('gemini');
      w.usage.push({adapter:'gemini', health:'ok', usable:true, pct:84, reset:'2099-01-01T12:00:00Z'});
      m.groups.push({adapter:'gemini', installed:true, usable:true, slots:4, running:1, cells:[]});
      poolTest.redraw();
    }""")
    row = pool.locator("#workers .dev")
    row.locator(".poolName").click()             # the accounts stand in the opened row, one line per tool
    expect(row.locator(".sgroup .poolColumn")).to_have_count(3)
    expect(row.locator("[data-adapter=claude_code] .poolNone")).to_have_text("未接入")
    expect(row.locator("[data-adapter=gemini] .poolCount")).to_have_text("1 / 4")
    expect(row.locator("[data-adapter=gemini] .poolMeter i")).to_have_attribute("style", "width:84%")
    expect(pool.locator("#devSeg [data-d=bad]")).to_have_text("待处理 0")
    expect(pool.locator("#workers .dd")).to_be_visible()
    row.locator(".machineHead .mt").click()
    expect(pool.locator("#workers .dd")).to_have_count(0)
    pool.evaluate("poolTest.draw(3)")


def test_provider_copy_and_absent_provider(pool):
    pool.evaluate("""async () => {
      const channel = {status: 'active', serves: {gpt: ['demo']}, running: 1};
      data['model-channels'] = {channels: [
        {...channel, id:'a', name:'通道 A', provider:'TeamRelay', managed:true},
        {...channel, id:'b', name:'通道 B'},
        {...channel, id:'c', name:'通道 C', provider:'  '},
      ]};
      await poolTest.loadChannels();
    }""")
    rows = pool.locator("#channelRows a.chRow")
    expect(rows).to_have_count(3)
    expect(rows.first.locator("small")).to_have_text("由 TeamRelay 提供")
    for index in (1, 2):
        expect(rows.nth(index).locator("small")).to_have_count(0)
    expect(pool.locator("#channelCard .poolLink")).to_have_text("管理通道")
    expect(pool.locator("#poolAccount")).to_have_text("接入订阅账号")
    expect(pool.locator("#poolProjects summary b")).to_have_text("项目分配")
    expect(pool.locator("#devSeg [data-d=quota]")).to_contain_text("额度已用完")
    expect(pool.locator("#slotStats")).to_contain_text("运行中")


def test_preparation_only_during_initial_ten_minutes(pool):
    cases = [
        ({"running": True}, True),
        ({"checked_at": 1, "blocked": [{"item": "python", "status": "installing"}]}, True),
        ({"checked_at": 1, "blocked": [{"item": "codex", "status": "failed", "fix_state": "fixing"}]}, True),
        ({"checked_at": 1, "blocked": [{"item": "mirror", "code": "MIRROR_MISSING"}]}, True),
        ({"checked_at": 1, "blocked": []}, False),
    ]
    for onboard, pending in cases:
        worker = dict(onboard=onboard, usage=[dict(adapter="codex", health="ok", usable=True)])
        for age in (599, 600):
            state = pool.evaluate("""([w, age]) => poolTest.status(
                {...w, created_at:new Date(Date.now()-age*1000).toISOString()}, {})""", [worker, age])
            assert (state[0] == "正在准备") == (pending and age < 600)
            assert not state[1]
    for patch, machine, reason in [
        ({}, {"online": False}, "离线"),
        ({"usage": [{"adapter": "codex", "health": "auth", "usable": False}]}, {}, "登录失效"),
        ({"mem_short": True}, {}, "内存不足"),
        ({}, {"machine": {"lease_paused": True}}, "暂停接收任务"),
    ]:
        state = pool.evaluate("""([w, m]) => poolTest.status({created_at:new Date().toISOString(),
            onboard:{running:true}, ...w}, {slot_available:0, ...m})""", [patch, machine])
        assert reason in state[0]


def test_fresh_cloud_pool(browser):
    folder = os.environ.get("FRESH_POOL_SHOTS")
    for page in pool_page(browser, "zh-CN"):
        page.evaluate("""() => {
          seedPool(2);
          for (const [i, w] of data.workers.workers.entries()) {
            const m = data.slots.machines[i], host = "cloud-" + (i ? "d" : "a").repeat(32);
            const name = "ip-172-31-26-" + (15+i);
            const machine = {pool_label:"在池", pool_state:"public", icon:"ti-server", os:"linux", os_label:"Linux",
              name, title:(i+1)+"# "+name, model_label:i ? null : "AWS 云主机 · t3.large", note:i ? null : "AWS",
              disk_free_mb:23552, disk_total_mb:30720, mem_total_mb:7686, mem_avail_mb:6200,
              machine_type:"dedicated",contact_age_s:1};
            const counts = {slot_running:0, slot_available:8, slot_total:i ? 10 : 8};
            const shared = {host, machine, ...counts, mem_short:false, mem_status_label:null, mem_status_label_en:null};
            Object.assign(w, shared, {id:host+":ubuntu", name:"ubuntu", worker_label:(i+1)+"#机 W1",
              created_at:new Date(Date.now()-120000).toISOString(), remote:null, trust_mode:"internal",
              onboard:i ? {running:true, blocked:[{item:"python", status:"missing"}]} : {checked_at:1,blocked:[],
                items:{python:{ok:true,version:"3.12"},git:{ok:true},claude_code:{ok:true},codex:{ok:true}}},
              memory_protection:i ? {state:"min", command:"sudo systemctl set-property user.slice MemoryMin=512M"} :
                  {state:"ok",command:""}, usage:w.adapters.map(adapter => ({adapter, health:"ok", usable:true,
                    health_label:"可用", account_type:"api"}))});
            Object.assign(m, shared, {workers:[w.id], heavy_limit:2, heavy_limit_source_label:"自动"});
            for (const g of m.groups) Object.assign(g, {running:0,slots:i ? 5 : 4,free:i ? 5 : 4,
              cells:Array.from({length:i ? 5 : 4}, () => ({state:"idle"}))});
          }
          Object.assign(data.slots,{running:0,total:18,slot_available:16,by_adapter:{claude_code:9,codex:9}});
          data.slots.projects[0].running=0;
          data.stats.running=0;
          poolTest.redraw(true);
        }""")
        rows = page.locator("#workers .dev")
        expect(rows.locator(".poolName small")).to_have_text(["AWS 云主机 · t3.large", "AWS 云主机"])
        expect(rows.locator(".poolRun")).to_have_text(["0 / 8", "0 / 8"])
        expect(rows.locator(".poolFree")).to_have_text(["空闲 8 个", "空闲 8 个"])
        expect(rows.locator(".poolPreparing")).to_have_text("正在准备")
        expect(rows.locator(".poolHint, .warn, .bad")).to_have_count(0)
        expect(page.locator("#mnDevBad")).to_have_text("")
        expect(page.locator('#devSeg [data-d="bad"] span')).to_have_text("0")
        expect(page.locator("#poolFacts .total b")).to_have_text("16")
        expect(page.locator("#poolFacts .idle b")).to_have_text("16")
        for width in (1280, 390):
            for detail in (False, True):
                page.set_viewport_size(dict(width=width, height=(1710 if width > 500 else 2530) if detail else (960 if width > 500 else 1470)))
                if detail:
                    rows.first.locator(".r").click()
                    rows.first.locator('[data-tab="run"]').click()
                    expect(rows.first.locator(".memoryGuard")).to_have_text("工位内存保护已生效")
                    expect(rows.first.locator(".ms")).to_have_text("AWS 云主机 · t3.large")
                assert "cloud-" not in page.locator("#workers").inner_text()
                assert page.locator("#workers").evaluate("""e => !Array.from(e.querySelectorAll('[title],[aria-label]'))
                    .some(el => [el.title,el.getAttribute('aria-label')].some(s => s?.includes('cloud-')))""")
                assert page.locator("#workers").evaluate("e=>e.scrollWidth <= e.clientWidth + 1")
                if folder:
                    page.evaluate("document.querySelector('#pages').scrollTop=0; window.scrollTo(0,0)")
                    page.screenshot(path=str(Path(folder, f"terminal-{'detail' if detail else 'list'}-{width}.png")),
                                    animations="disabled")
                if detail:
                    rows.first.locator(".r").click()
        page.locator('#poolMode [data-view="map"]').click()
        expect(page.locator("#slotRows .ms")).to_have_text(["AWS 云主机 · t3.large", "AWS 云主机"])
        expect(page.locator("#slotRows")).not_to_contain_text("cloud-")
        # A partial report may have only the enrollment ID, including in the server's suggested title.
        page.evaluate(f"""() => {{
          const w=data.workers.workers[1];
          Object.assign(w.machine,{{name:w.host,title:"{2:d}# "+w.host}});
          poolTest.redraw();
        }}""")
        expect(page.locator("#slotRows")).not_to_contain_text("cloud-")
        page.locator('#poolMode [data-view="simple"]').click()
        rows.last.locator(".poolMore summary").click()
        rows.last.get_by_role("button", name="备注", exact=True).click()
        expect(page.locator("#editTitle")).to_have_text(f"编辑 {2:d}# ubuntu")
        page.locator("#editCancel").click()
