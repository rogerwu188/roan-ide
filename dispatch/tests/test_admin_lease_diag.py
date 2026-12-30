"""Real admin HTML, offline Chromium, synthetic lease observations. No live worker or account."""
import json

from playwright.sync_api import expect

from browser_env import needs_chrome, patient  # noqa: F401
from server import lease_diag as ld
from test_admin_members_browser import browser, open_page, page  # noqa: F401


pytestmark = needs_chrome


def observations():
    at = ld.epoch("2026-01-02T12:00:00Z")
    diag = ld.LeaseDiagnostics()
    diag.start(ld.stamp(at - 900))
    full = dict(limit=2, running=2, phase="at_limit", waiting=False)
    diag.record_lease_request("old", ld.stamp(at - 527))
    diag.record_runtime("stale", full, ld.stamp(at - 61))
    diag.record_runtime("restart", full, ld.stamp(at - 20))
    diag.note_register("restart", ld.stamp(at - 10))
    diag.record_lease_request("poll", ld.stamp(at - 9))
    diag.record_runtime("poll", dict(limit=5, running=2, phase="waiting", waiting=True), ld.stamp(at - 7))
    diag.record_runtime("full", full, ld.stamp(at - 3))
    diag.record_heartbeat("full", ld.stamp(at - 3))
    rows = []
    for n, wid in enumerate(("offline", "old", "stale", "full", "poll", "restart", "missing")):
        rows.append(dict(id=wid, num=n, wnum=1, status="offline" if not n else "online",
                         running_tasks=[{"title": "PRIVATE"}], max_concurrency=777,
                         executor_capacity=[dict(adapter="codex", total=5, running=2, available=3)],
                         diagnostics=diag.worker_view(wid, features=[] if wid == "old" else ["lease_diag"],
                                                      active_long_polls=int(wid == "poll"), at=ld.stamp(at))))
    return dict(workers=rows, diagnostics=ld.meta_view(diag))


def start(p, view="devices", extra=""):
    setup = """
    const mock = window.fetch;
    window.requests = [];
    window.fetch = (path, opts) => {
      requests.push([opts.method || 'GET',path]);
      if (path === '/v1/workers?diagnostics=true') return mock('/v1/diag',opts);
      if (path.startsWith('/v1/tasks?limit=')) return mock('/v1/feed',opts);
      return mock(path,opts);
    };
    const reasons = ['worker_offline','parent_not_delivered','awaiting_lease'].map(queue_reason =>
      ({queue_reason, count:1, longest_wait_s:527, queue_reason_text:"PRIVATE"}));
    data.slots = {scoped:false, total:5, running:2, queued:3, longest_wait_s:527,
      at:'2026-01-02T12:00:00.000000Z', machines:[], queue_reasons:reasons,
      projects:['default','other'].map((name,i) => ({name, queued:i ? 1 : 2, running:0, reserved_slots:0,
        longest_wait_s:527, queue_reasons:i ? reasons.slice(2) : reasons.slice(0,2)}))};
    data.feed = {tasks:reasons.map((r,i)=>({...r,kind:'run',status:'queued',id:'PRIVATE'+i,title:'PRIVATE',
      project:i===2?'other':'default',pin_worker:['offline',null,'full'][i],expected_worker_id:'poll'}))};
    data.stats = {running:2, queued:3, done_since:0};
    data.diag = """ + json.dumps(observations()) + ";"
    p.set_default_timeout(30000)   # loading the 1 MB admin page took over 3 s on a busy machine
    open_page(p, "Object.defineProperty(navigator, 'language', {value:'zh-CN'});" + setup + extra, view=view)
    expect(p.locator("#updated")).to_contain_text("UTC")


def reads(p):
    return p.evaluate("requests.filter(([,u]) => u.startsWith('/v1/workers?') && u.includes('diagnostics'))")


def test_snapshot_only_on_click(page):
    start(page, "overview")
    page.clock.run_for(12100)
    assert reads(page) == []
    before = page.locator("#slotStats, #ovCounts, #stats, #wcount, #fcount").all_text_contents()
    page.click("#ovMore > summary")
    page.locator("#ovBoard .leaseOpen").click()
    facts = page.locator("#leaseFacts")
    expect(facts).to_contain_text("指定终端的任务 · 目标终端离线")
    expect(facts).to_contain_text("前序任务未推送新提交")
    expect(facts).to_contain_text("等待工位接收任务 · 1 个任务")
    expect(facts).to_contain_text("2026-01-02 11:45:00 UTC")
    expect(facts).not_to_contain_text("PRIVATE")
    expect(facts).not_to_contain_text("777")
    rows = facts.locator("section")
    expect(rows.nth(0)).to_contain_text(f"{0:d}#机 W1 · 离线")
    expect(rows.nth(0)).not_to_contain_text("有空位")
    expect(rows.nth(1)).to_contain_text("旧版或未上报")
    expect(rows.nth(1)).to_contain_text("最近领取请求在快照 527 秒前")
    expect(rows.nth(2)).to_contain_text("上报已过期")
    expect(rows.nth(3)).to_contain_text("Codex 在用 2/5")
    expect(rows.nth(3)).to_contain_text("有空位，观察期内无领取请求")
    expect(rows.nth(3)).to_contain_text("工位上报 · 已达到并发上限 · 运行 2 / 上限 2")
    expect(rows.nth(3)).to_contain_text("心跳 1")
    expect(rows.nth(4)).to_contain_text("当前长轮询 1")
    expect(rows.nth(4)).not_to_contain_text("无领取请求")
    expect(rows.nth(4)).not_to_contain_text("指定终端的任务")
    expect(rows.nth(5)).to_contain_text("重新注册后尚未上报")
    expect(rows.nth(6)).to_contain_text("暂无上报")
    for i in (1, 2, 5, 6):
        expect(rows.nth(i)).to_contain_text("当前并发未知")
        expect(rows.nth(i)).not_to_contain_text("上限")
    assert facts.evaluate("e => e.clientWidth > 0 && e.scrollWidth <= e.clientWidth + 1")
    assert page.locator("#leaseDiag").evaluate("""d => d.scrollWidth <= d.clientWidth + 1 &&
        d.getBoundingClientRect().bottom <= innerHeight && d.getBoundingClientRect().right <= innerWidth""")
    page.clock.run_for(12100)
    assert reads(page) == [["GET", "/v1/workers?diagnostics=true"]]
    assert page.locator("#slotStats, #ovCounts, #stats, #wcount, #fcount").all_text_contents() == before
    page.locator("#leaseClose").click()
    expect(facts).to_be_empty()
    assert page.evaluate("requests.every(([m]) => m === 'GET')")


def test_project_and_old_response_without_diagnostics(page):
    start(page, "overview", "data.diag = {workers:[{num:0,status:'online',running:2,max_concurrency:5}]};")
    page.locator("#projSel").select_option("other")
    expect(page.locator("#ovSlotWarn")).to_contain_text("当前项目排队 1 个任务")
    page.click("#ovMore > summary")
    page.locator("#ovBoard .leaseOpen").click()
    facts = page.locator("#leaseFacts")
    expect(facts).to_contain_text("当前项目排队 1 个任务")
    expect(facts).not_to_contain_text("前序任务未推送新提交")
    expect(facts).to_contain_text("无领取诊断数据 · 当前并发未知")
    expect(facts).not_to_contain_text("上限")
    page.keyboard.press("Escape")
    expect(facts).to_be_empty()
    expect(page.locator("#projSel")).to_have_value("other")


def test_manual_refresh_no_inference_from_partial_data_or_open_poll(page):
    start(page, extra="""fail.diag=503; data.diag.error_msg="PRIVATE";
        data.diag.workers[1].diagnostics.lease.active_long_polls=1;
        data.diag.workers[2].diagnostics.lease.requests=null;
        data.diag.workers[3].diagnostics.runtime.limit="2";
        delete data.diag.workers[5].executor_capacity[0].available;
        delete data.slots.queue_reasons;""")
    page.locator("#slotCard .leaseOpen").click()
    facts = page.locator("#leaseFacts")
    expect(facts).to_have_text("诊断加载失败，请刷新重试。")
    page.clock.run_for(12100)
    assert len(reads(page)) == 1
    page.evaluate("fail.diag=0")
    page.locator("#leaseRefresh").click()
    expect(facts).to_contain_text("排队原因暂不可用")
    rows = facts.locator("section")
    expect(rows.nth(1)).not_to_contain_text("527 秒前")
    expect(rows.nth(2)).to_contain_text("领取请求 未知")
    expect(rows.nth(2)).not_to_contain_text("无领取请求")
    expect(rows.nth(3)).to_contain_text("上限 未知")
    expect(rows.nth(3)).not_to_contain_text("达到并发上限")
    expect(rows.nth(5)).not_to_contain_text("有空位")
    assert len(reads(page)) == 2


def test_forbidden_never_retries(page):
    start(page, extra="fail.diag=403; data.diag={error_msg:'PRIVATE'}")
    page.locator("#slotCard .leaseOpen").click()
    expect(page.locator("#leaseFacts")).to_have_text("无排队诊断权限。")
    expect(page.locator("#leaseRefresh")).to_be_disabled()
    page.locator("#leaseClose").click()
    page.clock.run_for(16100)
    page.evaluate("document.querySelectorAll('.leaseOpen').forEach(b => b.click())")
    assert len(reads(page)) == 1
    expect(page.locator(".leaseOpen:visible")).to_have_count(0)
    expect(page.locator("#slotWarn")).to_contain_text("排队 3 个任务")


def test_scoped_admin_never_requests_diagnostics(page):
    start(page, extra="data.slots.scoped=true")
    expect(page.locator(".leaseOpen:not([hidden])")).to_have_count(0)
    page.evaluate("document.querySelectorAll('.leaseOpen, #leaseRefresh').forEach(b => b.click())")
    page.clock.run_for(8100)
    assert not reads(page)


def test_signout_discards_late_response_and_member_cannot_read(page):
    start(page, extra="hold.diag=true")
    page.locator("#slotCard .leaseOpen").click()
    expect(page.locator("#leaseRefresh")).to_be_disabled()
    page.evaluate("session.logout('');session.start({...people[1],via:'session'});release('diag')")
    page.clock.run_for(8100)
    expect(page.locator("#leaseDiag")).to_be_hidden()
    expect(page.locator("#leaseFacts")).to_be_empty()
    page.evaluate("document.querySelectorAll('.leaseOpen, #leaseRefresh').forEach(b => b.click())")
    assert len(reads(page)) == 1
    expect(page.locator(".leaseOpen:not([hidden])")).to_have_count(0)
