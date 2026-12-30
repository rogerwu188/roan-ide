"""an earlier change + QUEUE-SPLIT: the 终端池 queue number and note open the queued runs; waiting for one's own
previous order is grey and separate; a previous order that delivered no code is actionable. Real admin HTML,
offline Chromium, synthetic data only (no live worker, account, e-mail or key)."""
import os

from playwright.sync_api import expect

from page_source import STATIC, serve_words

from test_admin_members_browser import browser, open_page, page  # noqa: F401
from test_case_38_member_scope import runtime  # noqa: F401

SHOTS = os.getenv("QUEUE_LIST_SHOTS")

SETUP = f"""
const mock = window.fetch;
window.requests = [];
const ago = s => new Date(Date.now() - s * 1000).toISOString().replace('Z', '000Z');
window.queue = [
  {{id:'t_queue_a1', kind:'run', status:'queued', title:'修复登录页样式', project:'default', submitter:'alpha-bot',
   queued_at:ago(5400), queue_reason:'parent_not_delivered', continued_from:'t_parent_failed',
   queue_reason_text:'前版未交付，缺少已确认推送的新代码提交，无法续接'}},
  {{id:'t_queue_b2', kind:'run', status:'queued', title:'补充导出接口测试', project:'default', submitter:'beta-desk',
   queued_at:ago(1260), queue_reason:'parent_not_delivered', continued_from:'t_parent_running',
   queue_reason_text:'前版未交付，缺少已确认推送的新代码提交，无法续接'}},
  {{id:'t_queue_c3', kind:'run', status:'queued', title:'整理另一个项目的发布说明', project:'other', submitter:'gamma-cli',
   queued_at:ago(300), queue_reason:'slots_full', queue_reason_text:'可用工位已满'}},
  {{id:'t_queue_d4', kind:'run', status:'queued', title:'补齐接口文档', project:'default', submitter:'delta-cli',
   queued_at:ago(5400), queue_reason:'slots_full', queue_reason_text:'可用工位已满'}},
];
data['me/merge-approvals'] = {{items:[]}};
data['tasks/t_parent_failed'] = {{id:'t_parent_failed', kind:'run', status:'failed', title:'前序'}};
data['tasks/t_parent_running'] = {{id:'t_parent_running', kind:'run', status:'running', title:'前序', worker_id:'w1'}};
data['tasks/t_queue_a1/rerun-previous'] = {{id:'t_rerun', created:true}};
data['tasks/t_queue_a1/start-from-latest'] = {{id:'t_queue_a1', started_from_latest:true}};
window.WAIT = {{
  t_queue_b2: {{predecessor_id:'t_parent_running', predecessor_title:'前序', predecessor_status:'running',
    predecessor_worker_id:'w1', predecessor_worker_label:'{3:d}#机 W1', predecessor_started_at:ago(125), predecessor_elapsed_s:125,
    message:'在等 t_parent_running 做完（{3:d}#机 W1 已跑 2m05s）',
    message_en:'Waiting for t_parent_running to finish (running on {3:d}#机 W1 for 2m05s)'}},
}};
window.BLOCK = {{
  t_queue_a1: {{predecessor_id:'t_parent_failed', predecessor_title:'前序', predecessor_status:'failed',
    message:'前序任务 t_parent_failed 未交付代码，无法继续',
    message_en:'Previous order t_parent_failed delivered no code; this order cannot continue'}},
}};
window.syncSlots = () => {{
  const isBlocked = t => t.queue_reason === 'parent_not_delivered' && t.continued_from === 't_parent_failed';
  const isWaiting = t => t.queue_reason === 'parent_not_delivered' && t.continued_from === 't_parent_running';
  const queued = queue.filter(t => !isBlocked(t) && !isWaiting(t));
  const waiting = queue.filter(isWaiting).map(t => ({{id:t.id, title:t.title, project:t.project, queued_at:t.queued_at,
    wait_s:1260, ...WAIT[t.id]}}));
  const blocked = queue.filter(isBlocked).map(t => ({{id:t.id, title:t.title, project:t.project, queued_at:t.queued_at,
    wait_s:5400, ...BLOCK[t.id]}}));
  const per = (list, p) => list.filter(t => !p || t.project === p);
  const reasons = p => Object.values(per(queued, p).reduce((g, t) =>
    ((g[t.queue_reason] ||= {{queue_reason:t.queue_reason, detail:'', count:0, longest_wait_s:300}}).count++, g), {{}}));
  data.slots = {{scoped:false, total:2, by_adapter:{{codex:2}}, running:0, queued:queued.length, longest_wait_s:5400,
    at:new Date().toISOString(), machines:[], queue_reasons:reasons(),
    waiting_previous:waiting.length, waiting_previous_tasks:waiting,
    blocked_previous:blocked.length, blocked_previous_tasks:blocked,
    projects:['default','other'].map(name => ({{name, queued:per(queued, name).length, running:0, reserved_slots:0,
      longest_wait_s:per(queued, name).length ? 5400 : null, queue_reasons:reasons(name),
      waiting_previous:per(waiting, name).length, blocked_previous:per(blocked, name).length}}))}};
}};
syncSlots();
window.fetch = async (path, opts={{}}) => {{
  requests.push([opts.method || 'GET', path]);
  const u = new URL(path, location.href);
  if (u.pathname === '/v1/tasks' && u.searchParams.get('status') === 'queued' && !u.searchParams.has('member')) {{
    const p = u.searchParams.get('project');
    data.queued = {{tasks:queue.filter(t => !p || t.project === p)}};
    return mock('/v1/queued', opts);
  }}
  const m = u.pathname.match(/^\\/v1\\/tasks\\/([^/]+)\\/cancel$/);
  if (m && opts.method === 'POST') {{ window.queue = queue.filter(t => t.id !== m[1]); syncSlots(); }}
  return mock(path, opts);
}};
for (const t of queue) {{ data['tasks/' + t.id] = {{...t}}; data['tasks/' + t.id + '/events/recent'] = {{events:[]}}; }}
"""


def start(p, extra="", view="devices", locale="zh-CN"):
    p.set_default_navigation_timeout(30000)  # Allow the full admin document to load on busy hosts.
    if locale == "en-US":
        # Use the actual tagged templates and English catalog for translated assertions.
        p.route("**/admin/i18n/en.json", serve_words)
        open_page(p, "localStorage.setItem('ar_lang', 'en');" + SETUP + extra,
                  html=(STATIC / "admin.html").read_text(encoding="utf-8"), view=view)
        expect(p.locator("html")).to_have_attribute("lang", "en")
        return
    open_page(p, f"Object.defineProperty(navigator, 'language', {{value:'{locale}'}});" + SETUP + extra, view=view)
    expect(p.locator("#updated")).to_contain_text("UTC")


def queued_reads(p):
    # The workbench badge separately reads this member's own queued tasks.
    return p.evaluate("""requests.map(r => r[1]).filter(url => {
      const u = new URL(url, location.href);
      return u.pathname === '/v1/tasks' && u.searchParams.get('status') === 'queued' && !u.searchParams.has('member');
    })""")


def fits(p, sel):
    return p.locator(sel).evaluate("e => e.scrollWidth <= e.clientWidth + 1 && e.getBoundingClientRect().right <= innerWidth + 1")


def test_number_opens_list_with_reasons(page):
    start(page)
    num = page.locator("#slotStats .qNum")
    expect(num).to_have_text("2")   # only the two waiting for a slot; not the waiting/blocked previous ones
    expect(page.locator("#slotQueue")).to_be_hidden()
    assert queued_reads(page) == []   # nothing extra until someone asks
    num.click()
    box = page.locator("#slotQueue")
    rows = box.locator(".qrow")
    expect(rows).to_have_count(2)
    expect(num).to_have_attribute("aria-expanded", "true")
    assert queued_reads(page) == ["/v1/tasks?kind=run&status=queued&limit=500"]   # no project: all this caller may see
    # longest wait first; title, project, wait, reason, submitter, id
    expect(rows.nth(0)).to_contain_text("补齐接口文档")
    expect(rows.nth(0)).to_contain_text("项目 ")
    expect(rows.nth(0)).to_contain_text("已等待 ")
    expect(rows.nth(0)).to_contain_text("提交人 delta-cli")
    expect(rows.nth(0)).to_contain_text("任务编号 t_queue_d4")
    expect(rows.nth(0)).to_contain_text("排队原因：可用工位已满")
    expect(rows.nth(1)).to_contain_text("t_queue_c3")
    expect(box).not_to_contain_text("t_queue_a1")
    expect(box).not_to_contain_text("t_queue_b2")
    expect(box.locator(".qnote")).to_have_count(0)   # same count as the 排队 number
    assert fits(page, "#slotQueue")
    if SHOTS:
        page.locator("#slotCard").screenshot(path=os.path.join(SHOTS, f"queue-list-{page.viewport_size['width']}.png"))
    assert page.evaluate("requests.every(([m]) => m === 'GET')")   # opening the list changes nothing
    box.get_by_role("button", name="收起").click()
    expect(box).to_be_hidden()
    expect(num).to_be_focused()
    expect(num).to_have_attribute("aria-expanded", "false")


def test_orange_note_and_keyboard_open_detail_and_cancel(page):
    start(page)
    note = page.locator("#slotWarn .qWarn")
    expect(note).to_contain_text("排队 2 个任务")
    expect(note).to_contain_text("可用工位已满 · 2 个任务")
    expect(note).not_to_contain_text("前序任务未推送新提交")
    note.focus()
    page.keyboard.press("Enter")
    rows = page.locator("#slotQueue .qrow")
    expect(rows).to_have_count(2)
    rows.nth(0).focus()
    page.keyboard.press("Enter")
    expect(page.locator("#detail")).to_have_attribute("aria-hidden", "false")
    expect(page.locator("#dTitle")).to_have_text("补齐接口文档")
    cancel = page.locator("#dCancel")
    expect(cancel).to_be_visible()
    cancel.click()
    cancel.click()   # the drawer's own two-step 取消任务
    expect(page.locator("#slotStats .qNum")).to_have_text("1")
    expect(rows).to_have_count(1)
    expect(page.locator("#slotQueue")).not_to_contain_text("t_queue_d4")
    writes = page.evaluate("requests.filter(([m]) => m !== 'GET')")
    assert writes == [["POST", "/v1/tasks/t_queue_d4/cancel"]]


def test_waiting_line_is_grey_not_counted_and_shows_predecessor(page):
    start(page)
    wait = page.locator("#slotWaiting")
    expect(wait).to_be_visible()
    expect(wait).to_contain_text("另有 1 个任务等待前序任务完成")
    expect(page.locator("#slotWarn")).not_to_contain_text("等待前序任务完成")
    expect(page.locator("#slotStats .qNum")).to_have_text("2")   # the waiting one is not in 排队
    expect(wait.locator("ul")).to_be_hidden()
    wait.locator("summary").click()
    expect(wait.locator("ul")).to_be_visible()
    expect(wait).to_contain_text("补充导出接口测试")
    expect(wait.locator("li")).to_contain_text("等待「前序」完成")
    assert "t_parent_running" in wait.locator("li").get_attribute("title")      # the numbers are one hover away
    expect(wait).to_contain_text(f"{3:d}#机 W1")
    expect(wait).to_contain_text("2 分 5 秒")
    assert fits(page, "#slotWaiting")
    # The overview also separates normal waiting from work that needs attention.
    page.evaluate("location.hash = 'overview'")
    expect(page.locator("#ovSlotWaiting")).to_contain_text("1 个任务等待前序任务完成")
    expect(page.locator("#ovSlotWarn")).not_to_contain_text("等待前序任务完成")


def test_blocked_previous_is_actionable(page):
    start(page)
    blocked = page.locator("#slotBlocked")
    expect(blocked).to_be_visible()
    expect(blocked).to_contain_text("前序任务 t_parent_failed 未交付代码，无法接续。")
    expect(page.locator("#slotWarn")).not_to_contain_text("未交付代码")
    rerun = blocked.get_by_role("button", name="重试前序任务")
    latest = blocked.get_by_role("button", name="从最新代码开始")
    expect(rerun).to_be_visible()
    expect(latest).to_be_visible()
    rerun.click()
    page.wait_for_function("() => requests.some(([m, p]) => m === 'POST' && p === '/v1/tasks/t_queue_a1/rerun-previous')")
    latest.click()
    page.wait_for_function("() => requests.some(([m, p]) => m === 'POST' && p === '/v1/tasks/t_queue_a1/start-from-latest')")
    writes = page.evaluate("requests.filter(([m]) => m !== 'GET')")
    assert ["POST", "/v1/tasks/t_queue_a1/rerun-previous"] in writes
    assert ["POST", "/v1/tasks/t_queue_a1/start-from-latest"] in writes
    assert fits(page, "#slotBlocked")


def test_project_scope_and_empty_queue(page):
    start(page)
    page.locator("#projSel").select_option("other")
    num = page.locator("#slotStats .qNum")
    expect(num).to_have_text("1")
    expect(page.locator("#slotWaiting")).to_be_hidden()
    expect(page.locator("#slotBlocked")).to_be_hidden()
    num.click()
    expect(page.locator("#slotQueue .qrow")).to_have_count(1)
    expect(page.locator("#slotQueue")).to_contain_text("t_queue_c3")
    assert queued_reads(page)[-1] == "/v1/tasks?kind=run&status=queued&limit=500&project=other"
    # cancel the last one: the number stops being a button, the open list says so
    page.evaluate("window.queue = []; syncSlots()")
    page.clock.run_for(16100)
    expect(page.locator("#slotStats .qNum")).to_have_count(0)
    expect(page.locator("#slotWarn .qWarn")).to_have_count(0)
    expect(page.locator("#slotQueue")).to_contain_text("暂无排队任务")


def test_only_waiting_is_not_counted_or_yellow(page):
    start(page, "window.queue = window.queue.filter(t => t.id === 't_queue_b2'); syncSlots();")
    expect(page.locator("#slotStats")).to_contain_text("排队0")
    expect(page.locator("#slotStats .qNum, #slotWarn .qWarn")).to_have_count(0)
    expect(page.locator("#slotWarn")).to_be_hidden()
    expect(page.locator("#slotWaiting")).to_contain_text("另有 1 个任务等待前序任务完成")
    expect(page.locator("#slotQueue")).to_be_hidden()


def test_no_queue_is_not_clickable(page):
    start(page, "window.queue = []; syncSlots();")
    expect(page.locator("#slotStats")).to_contain_text("排队0")
    expect(page.locator("#slotStats .qNum, #slotWarn .qWarn")).to_have_count(0)
    expect(page.locator("#slotQueue")).to_be_hidden()
    expect(page.locator("#slotWaiting")).to_be_hidden()
    expect(page.locator("#slotBlocked")).to_be_hidden()


def test_english_waiting_and_blocked(page):
    start(page, locale="en-US")
    expect(page.locator("#slotWaiting")).to_contain_text("1 more task waiting for its predecessor")
    expect(page.locator("#slotBlocked")).to_contain_text("Previous task t_parent_failed delivered no code. Cannot continue.")
    expect(page.locator("#slotBlocked").get_by_role("button", name="Retry previous task")).to_be_visible()
    expect(page.locator("#slotBlocked").get_by_role("button", name="Start from the latest code")).to_be_visible()
    expect(page.locator("#slotWarn .qWarn")).to_contain_text("2 tasks queued")


def test_overview_queue_number_and_actions(page):
    page.set_default_timeout(30_000)  # the full admin page can take more than 3 s to load
    start(page, view="overview")
    expect(page.locator("#ovKpis")).to_contain_text("排队")
    expect(page.locator("#ovKpis")).to_contain_text("2")
    expect(page.locator("#ovSlotWaiting")).to_contain_text("1 个任务等待前序任务完成")
    expect(page.locator("#ovNeed .ovNeedItem").filter(has_text="前序任务 t_parent_failed 未交付代码")).to_have_count(1)
    need = page.locator("#ovNeed")
    expect(need).to_contain_text("前序任务 t_parent_failed 未交付代码")
    expect(need.get_by_role("button", name="重试前序任务")).to_be_visible()
    expect(need.get_by_role("button", name="使用最新代码")).to_be_visible()
    need.get_by_role("button", name="重试前序任务").click()
    page.wait_for_function("() => requests.some(([m, p]) => m === 'POST' && p === '/v1/tasks/t_queue_a1/rerun-previous')")


def test_overview_queue_refreshes_with_incomplete_approval_reply(page):
    start(page, """data['me/merge-approvals'] = {items:[
      {task_id:'t_review', project:'default', title:'合并导出修复'}]};""", view="overview")
    need = page.locator("#ovNeed")
    expect(need).to_contain_text("合并导出修复")
    expect(page.locator("#ovCounts")).to_contain_text("排队 2")
    page.evaluate("calls.length = 0; data['me/merge-approvals'] = {}")
    page.clock.run_for(16100)
    assert page.evaluate("calls.includes('me/merge-approvals')")
    page.evaluate("window.queue = queue.filter(t => t.id !== 't_queue_d4'); syncSlots()")
    page.clock.run_for(4100)
    expect(page.locator("#ovCounts")).to_contain_text("排队 1")
    expect(page.locator("#ovSlotWaiting")).to_contain_text("1 个任务等待前序任务完成")
    expect(need).to_contain_text("合并导出修复")
    page.evaluate("data['me/merge-approvals'] = {items:[]}")
    page.clock.run_for(16100)
    expect(need).not_to_contain_text("合并导出修复")


def test_signout_clears_list(page):
    start(page)
    page.locator("#slotStats .qNum").click()
    expect(page.locator("#slotQueue .qrow")).to_have_count(2)
    page.evaluate("session.logout('')")
    expect(page.locator("#slotQueue")).to_be_hidden()
    expect(page.locator("#slotQueue .qrow")).to_have_count(0)


def test_member_list_is_scoped_by_server(runtime):  # noqa: F811
    c, member, _owner, _ids = runtime
    admin = {"Authorization": "Bearer std38-local-test"}
    queued = {p: c.post("/v1/tasks", headers=admin, json=dict(project=p, title="q-" + p, prompt="x")).json()["id"]
              for p in ("p1", "p2")}
    rows = c.get("/v1/tasks?kind=run&status=queued&limit=500", headers=member).json()["tasks"]
    assert [t["id"] for t in rows] == [queued["p1"]]
    assert all("queue_reason_text" in t for t in rows)
    assert c.get("/v1/slots", headers=member).json()["queued"] == len(rows)
    r = c.get("/v1/tasks?kind=run&status=queued&limit=500&project=p2", headers=member)
    assert r.status_code == 403
    every = c.get("/v1/tasks?kind=run&status=queued&limit=500", headers=admin).json()["tasks"]
    assert {t["id"] for t in every} == set(queued.values())
    assert c.get("/v1/slots", headers=admin).json()["queued"] == len(every)


MERGES = """
const slotsBefore = syncSlots;
window.syncSlots = () => {
  slotsBefore();
  const list = [1, 2].map(n => ({id:'t_merge_' + n, title:'合并 ' + n, project:'default', queued_at:ago(4140), wait_s:4140,
    ahead:n, current_task_id:'t_merge_now', message:`等前面的任务合并完，前面还有 ${n} 个`,
    message_en:`Waiting for the merges ahead to finish, ${n} ahead`}));
  Object.assign(data.slots, {queued:0, longest_wait_s:null, long_wait:false, queue_reasons:[],
    waiting_merge:2, waiting_merge_tasks:list, waiting_previous:0, waiting_previous_tasks:[]});
};
syncSlots();
data['tasks/t_merge_now'] = {id:'t_merge_now', kind:'run', status:'running', title:'正在合并的单', worker_id:'w1'};
data['tasks/t_merge_now/events/recent'] = {events:[]};
"""


def test_waiting_merges_have_their_own_line(page):
    start(page, MERGES)
    wait = page.locator("#slotWaiting")
    expect(wait.locator("summary")).to_have_text("等合并 2 个")
    expect(page.locator("#slotStats .qNum")).to_have_count(0)
    expect(page.locator("body")).not_to_contain_text("等待工位接收任务")
    wait.locator("summary").click()
    expect(wait.locator("li").nth(1)).to_contain_text("等前面的任务合并完，前面还有 2 个")
    assert fits(page, "#slotWaiting")
    wait.locator("li").nth(0).get_by_role("button", name="查看正在合并的任务").click()
    expect(page.locator("#dTitle")).to_have_text("正在合并的单")


def test_waiting_sections_keep_separate_state_only_within_project(page):
    start(page, MERGES + """
      Object.assign(data.slots, {waiting_previous:1, waiting_previous_tasks:[
        {id:'t_queue_b2', project:'default', title:'补充导出接口测试', ...WAIT.t_queue_b2}]});
    """)
    merge = page.locator("#slotWaiting .waitMerge")
    previous = page.locator("#slotWaiting .waitPrev")
    merge.locator("summary").click()
    page.evaluate("data.slots.waiting_merge_tasks.pop(); data.slots.waiting_merge = 1")
    page.clock.run_for(4100)
    expect(merge.locator("summary")).to_have_text("等合并 1 个")
    expect(merge.locator("ul")).to_be_visible()
    expect(previous.locator("ul")).to_be_hidden()
    page.locator("#projSel").select_option("default")
    expect(merge.locator("ul")).to_be_hidden()
    expect(merge.locator("summary")).to_have_text("等合并 1 个")
    expect(previous.locator("summary")).to_contain_text("1 个任务等待前序任务完成")
