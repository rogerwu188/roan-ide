"""Mirror quotas in the real admin page, using only synthetic API replies."""
import pytest
from playwright.sync_api import expect

from browser_env import needs_chrome
from server import page_marks
from test_admin_members_browser import PAGE, browser, open_page, page  # noqa: F401

pytestmark = needs_chrome


@pytest.fixture(autouse=True)
def page_timeout(page):
    page.set_default_timeout(20000)


MIRROR = page_marks.page(PAGE, page_marks.MIRROR).replace("__IS_MIRROR__", "1").replace(
    "<head>", '<head><meta name="ar-brand" content="云帆工作室">')
ADMIN = """
people[0].name="陆青"; people[1].name="苏墨";
data.members.mail_configured=true;
data["member-quotas"]={available:true,enabled:true,default_usd:"62.40",members:[
 {member_id:"a",email:people[0].email,unlimited:true,state:"unlimited",used_usd:"22.17",limit_usd:null,remaining_usd:null},
 {member_id:"b",email:people[1].email,unlimited:false,state:"low",used_usd:"55.08",limit_usd:"62.40",remaining_usd:"7.32"}]};
data["member-quotas/b/log"]={entries:[{at:"2026-12-23T02:11:00Z",action:"grant",amount_usd:"62.40",
  before_usd:null,after_usd:"62.40",actor:"系统",note:"加入团队"}]};
data["member-quotas/a/log"]={entries:[]};
"""


def test_main_no_quota(page):
    open_page(page, ADMIN)
    expect(page.locator("#mList .mrow")).to_have_count(2)
    expect(page.locator("#membersView")).not_to_contain_text("官方计价", use_inner_text=True)
    assert not page.evaluate('calls.some(c=>c.includes("quota"))')


def test_disabled_admin(page):
    open_page(page, ADMIN + 'data["member-quotas"].enabled=false', MIRROR)
    expect(page.locator("#quotaDefault")).to_have_text("新成员默认额度未开启设置")
    expect(page.locator("#quotaInitial")).to_be_hidden()
    expect(page.locator(".quotaCell")).to_have_count(0)
    page.locator("#quotaDefault button").click()
    dialog = page.locator("#quotaDialog")
    dialog.get_by_role("switch").check()
    dialog.locator("input[inputmode]").fill("75")
    dialog.get_by_role("radio").last.check()
    dialog.locator(".primary").click()
    assert page.evaluate("write") == ["PUT", "member-quotas/default",
                                      dict(enabled=True, default_usd="75.00", apply_to_existing=True)]


def test_adjust_and_conflict(page):
    open_page(page, ADMIN, MIRROR)
    expect(page.locator(".quotaSummary.low")).to_contain_text("$7.32")
    expect(page.locator(".quotaSummary.unlimited")).to_contain_text("不限额度")
    page.locator(".quotaCell button").last.click()
    dialog = page.locator("#quotaDialog")
    expect(dialog.locator(".quotaLog")).to_contain_text("加入团队")
    dialog.locator("input[inputmode]").fill("10.2")
    dialog.locator('input[type=text]').fill("追加计划")
    expect(dialog.locator(".quotaSplit")).to_contain_text("总额度 $72.60，剩余 $17.52")
    page.evaluate("""fail["member-quotas/b"]=409;
      Object.assign(data["member-quotas"].members[1],{limit_usd:"80.00",remaining_usd:"24.92",state:"ok"})""")
    dialog.locator(".primary").click()
    expect(dialog).to_contain_text("请重新确认")
    expect(dialog.locator(".quotaSplit")).to_contain_text("总额度 $90.20，剩余 $35.12")
    assert page.evaluate('calls.filter(k=>k==="member-quotas/b").length') == 1
    assert page.evaluate("write[2].expected_limit_usd") == "62.40"
    page.evaluate("fail={}")
    dialog.locator(".primary").click()
    assert page.evaluate("write") == ["PATCH", "member-quotas/b", dict(
        action="add", amount_usd="10.20", note="追加计划", expected_limit_usd="80.00")]


def test_set_and_unlimited(page):
    open_page(page, ADMIN, MIRROR)
    page.locator(".quotaCell button").first.click()
    dialog = page.locator("#quotaDialog")
    expect(dialog.get_by_text("增加额度", exact=True)).to_be_disabled()
    dialog.locator("input[inputmode]").fill("1000000.01")
    dialog.locator(".primary").click()
    assert not page.evaluate("window.write")
    dialog.locator("input[inputmode]").fill("0")
    expect(dialog.locator(".quotaSplit")).to_contain_text("剩余 $0.00")
    dialog.locator(".primary").click()
    assert page.evaluate("write[2]") == dict(action="set", amount_usd="0.00", expected_limit_usd=None, note="")
    page.locator(".quotaCell button").last.click()
    dialog.locator(".quotaTabs button").last.click()
    dialog.locator(".primary").click()
    assert page.evaluate("write[2]") == dict(action="unlimited", expected_limit_usd="62.40", note="")


def test_invite_and_add(page):
    open_page(page, ADMIN + 'data.invitations={email:"c@example.invalid",invite_url:"https://admin.invalid/#invite=test"}', MIRROR)
    expect(page.locator("#quotaInviteAmount")).to_have_value("62.40")
    page.locator("#mEmail").fill("c@example.invalid")
    page.locator("#quotaInviteAmount").fill("96")
    page.locator("#mAdd button[type=submit]").click()
    assert page.evaluate("write.slice(1)") == ["invitations", dict(email="c@example.invalid", role="member",
                                                                invite=True, projects=[], quota_usd="96.00")]
    page.locator("#mEmail").fill("d@example.invalid")
    page.locator("#mRole").select_option("admin")
    expect(page.locator("#quotaInviteFree")).to_be_checked()
    page.locator("#mAdd button[type=submit]").click()
    assert page.evaluate("write.slice(1)") == ["members", dict(email="d@example.invalid", role="admin",
                                                            invite=True, quota_usd="unlimited")]


BENCH = """
data.me={...people[1],via:"session"};
data["me/workbench"]={...data.me,stats:{running:1,queued:0,done_since:2},projects:[{name:"default",manage:false}],
  has_connected_tool:true,clients:[],tasks:[{id:"run"}],inbox:null,machines:[],profile:{}};
data["me/merge-approvals"]={items:[]};
data["projects/default/members"]={members:[]}; data["projects/default/merge-requests"]={items:[]};
data["stats/usage"]={members:[{...data.me,state:"active",member_id:"b",claude:8620,gpt:1340,tokens:9960,
  tasks:8,daily:[{day:"2026-12-28",claude:8620,gpt:1340,tokens:9960,tasks:8}]}]};
data["me/quota"]={enabled:true,unlimited:false,price_basis:"official",limit_usd:"68.00",used_usd:"28.14",
 remaining_usd:"39.86",state:"ok",waiting_tasks:0,counted_from:"2026-12-25T01:02:03Z",
 by_vendor:[{vendor:"claude",label:"Claude",usd:"17.00"},{vendor:"gpt",label:"GPT",usd:"11.14"}],
 days:[{day:"2026-12-28",tasks:3,claude:"4.00",gpt:"3.22",other:"0.00",total:"7.22"},
       {day:"2026-12-27",tasks:1,claude:"3.00",gpt:"1.90",other:"0.00",total:"4.90"},
       {day:"2026-12-26",tasks:2,claude:"5.10",gpt:"4.12",other:"0.00",total:"9.22"},
       {day:"2026-12-25",tasks:2,claude:"4.90",gpt:"1.90",other:"0.00",total:"6.80"}]};
const mockApi=window.fetch;
window.paths=[];
window.fetch=(url,opts={})=>{
  paths.push(url);
  const u=new URL(url,location.href);
  if(u.pathname==="/v1/tasks" && !opts.method?.match(/POST/)){
    const statuses=u.searchParams.get("status")?.split(",");
    const tasks=(window.orders||[]).filter(t=>!statuses||statuses.includes(t.status));
    return Promise.resolve({ok:true,status:200,json:async()=>({tasks})});
  }
  return mockApi(url,opts);
};
"""


@pytest.mark.parametrize("disabled", ['fail["me/quota"]=404', 'data["me/quota"]={enabled:false}'])
def test_no_quota_for_member(page, disabled):
    open_page(page, BENCH + disabled, MIRROR, "workbench")
    expect(page.locator("#wbTotals strong")).to_have_count(4)
    expect(page.locator("#wbTotals > *").first).to_contain_text("今日用量")
    expect(page.locator("#wbQuota")).to_have_count(0)
    expect(page.locator("#quotaStopped")).to_be_hidden()
    page.locator("#wbMenuBtn").click()
    page.locator("#myUsageBtn").click()
    expect(page.locator("#myUsageRows")).to_contain_text("Token")
    expect(page.locator("#myUsageDlg")).not_to_contain_text("额度", use_inner_text=True)
    expect(page.locator("#myUsageDlg .head #myUsageDays")).to_be_visible()


def test_trial_identity_and_project_role(page):
    open_page(page, BENCH + """
        data["me/quota"].trial_expires_at="2027-01-15T08:00:00Z";
        data.projects.projects[0].my_role = "owner";
        data["me/workbench"].projects[0].my_role = "owner";
    """, MIRROR, "workbench")
    expect(page.locator("#accountButton .trialMark")).to_have_attribute("title", "试用到期：2027-01-15 08:00 UTC，剩余额度：$39.86")
    expect(page.locator("#accountButton .roleTag")).to_have_text("成员")
    if page.viewport_size["width"] == 390:
        page.click("#mobileAccount")
    else:
        page.hover("#memberName")
    info = page.locator("#accountInfo")
    expect(info).to_be_visible()
    for item in ("乙", "b@example.invalid", "成员", "负责项目", "默认项目", "2027-01-15 08:00 UTC", "$39.86"):
        expect(info).to_contain_text(item)
    page.keyboard.press("Escape")
    expect(info).to_be_hidden()
    assert "member-quotas" not in page.evaluate("calls")


def test_my_quota(page):
    open_page(page, BENCH + 'Object.assign(data["stats/usage"].members[0],{own_source:true,own_source_tokens:4567})',
              MIRROR, "workbench")

    expect(page.locator("#wbTotals > *").first).to_contain_text("$39.86")
    assert "member-quotas" not in page.evaluate("calls")
    page.locator("#wbQuota").click()
    expect(page.locator("#quotaSummary")).to_contain_text("Claude $17.00")
    expect(page.locator("#quotaSummary")).to_contain_text("GPT $11.14")
    expect(page.locator("#quotaSummary")).not_to_contain_text("其他")
    expect(page.locator("#quotaDaily tfoot")).to_contain_text("$28.14")
    expect(page.locator("#myUsageRows")).to_contain_text("9,960")
    expect(page.locator("#myUsageRows")).to_contain_text("自己的订阅，不扣额度 · 4,567 Token")
    page.locator("#myUsageRows summary").click()
    expect(page.locator("#myUsageRows [data-day]")).to_be_visible()
    page.evaluate("""data["me/quota"].by_vendor.push({vendor:"other",label:"其他",usd:"1.00"});
                   Object.assign(data["me/quota"].days[0],{other:"1.00",total:"8.22"})""")
    page.locator("#quotaDays").select_option("30")
    expect(page.locator("#quotaSummary")).to_contain_text("其他 $1.00")
    expect(page.locator("#quotaDaily tfoot")).to_contain_text("$29.14")
    assert "/v1/me/quota?days=30" in page.evaluate("paths")
    page.evaluate('Object.assign(data["me/quota"],{state:"unlimited",unlimited:true,limit_usd:null,remaining_usd:null})')
    page.clock.run_for(4100)
    expect(page.locator("#quotaSummary")).to_contain_text("不限额度")
    expect(page.locator("#wbQuota")).to_contain_text("不限额度")
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth && quotaUsage.scrollWidth<=quotaUsage.clientWidth")


def control_polling(page):
    # Freeze the fixture's browser clock before the page schedules its first poll.
    # A poll can then replace the retry button only when we advance the clock.
    page.clock.pause_at(page.evaluate("Date.now() / 1000 + 60"))


@pytest.fixture
def quota_retry_button(page):
    control_polling(page)
    open_page(page, BENCH + 'fail["me/quota"]=503', MIRROR, "workbench")
    retry = page.locator("#wbQuota button")
    expect(retry).to_have_text("读取失败，重试")
    page.evaluate('delete fail["me/quota"]; calls.length = 0')
    return retry


def test_quota_retry(page, quota_retry_button):
    quota_retry_button.click()
    expect(page.locator("#wbQuota")).to_contain_text("$39.86")
    assert page.evaluate('calls.filter(k=>k==="me/quota").length') == 1


def test_quota_auto_recovery(page, quota_retry_button):
    page.clock.run_for(4100)
    expect(quota_retry_button).to_have_count(0)
    expect(page.locator("#wbQuota")).to_contain_text("$39.86")
    assert page.evaluate('calls.filter(k=>k==="me/quota").length') == 1


TASKS = """
window.orders = [{id:"job", kind:"run", project:"default", title:"会议纪要", prompt:"摘要", session_key:"demo",
   created_at:"2026-12-28T03:45:00Z", status:"running", can_append:true, additions:[]}];
data["tasks/job"]=orders[0];
data["tasks/job/events/recent"]={events:[]};
"""
STOPPED = TASKS + """
Object.assign(orders[0],{status:"queued",waiting_reason:"member_quota",can_append:false});
Object.assign(data["me/quota"],{state:"exhausted",remaining_usd:"0.00",used_usd:"69.99",waiting_tasks:1});
Object.assign(data["me/workbench"].stats,{running:0,queued:1});
"""


def test_stopped_then_resumed(page):
    open_page(page, BENCH + STOPPED, MIRROR, "workbench")
    expect(page.locator("#quotaStopped")).to_contain_text("公共终端已停用，仍可在自己的终端上使用自己的订阅")
    expect(page.locator("#quotaStopped")).to_be_visible()
    expect(page.locator("#wbQuota")).to_contain_text("$0.00")
    expect(page.locator("#bPanel .st")).to_have_text("等待额度")
    page.locator("#quotaStopped button").click()
    page.evaluate("""Object.assign(data["me/quota"],{state:"ok",limit_usd:"99.99",remaining_usd:"30.00",waiting_tasks:0});
        Object.assign(orders[0],{status:"running",waiting_reason:null});
        Object.assign(data["me/workbench"].stats,{running:1,queued:0})""")
    page.clock.run_for(4100)
    expect(page.locator("#quotaStopped")).to_be_hidden()
    expect(page.locator("#wbQuota")).to_contain_text("$30.00")
    expect(page.locator("#quotaSummary")).to_contain_text("$30.00")
    expect(page.locator("#bPanel .st")).to_have_text("运行中")


def test_feed_and_detail(page):
    open_page(page, BENCH + STOPPED, MIRROR, "feed")
    expect(page.locator("#feed .st")).to_have_text("等待额度")
    page.locator("#feed .item").click()
    expect(page.locator("#tdStatus")).to_have_text("等待额度")


def test_402_preserves_prompt(page):
    message = "额度已用完。总额度 $68.00（官方计价），请联系管理员增加额度。"
    mock = """const rejection = {error_code:"MEMBER_QUOTA_EXHAUSTED",error_msg:"%s"};
        for(const key of ["tasks","tasks/job/messages","tasks/job/append"]) {
          fail[key]=402;
          data[key]=key==="tasks" ? rejection : {detail:rejection};
        }""" % message
    open_page(page, BENCH + TASKS + mock, MIRROR, "workbench")
    page.evaluate("location.hash='sessions'")
    page.locator("#writeMessage").click()
    page.locator("#msgRecipient").fill("staff")
    page.locator("#msgText").fill("初稿内容")
    page.locator("#msgSend").click()
    expect(page.locator("#msgHint")).to_have_text(message)
    expect(page.locator("#msgText")).to_have_value("初稿内容")
    page.locator("#msgCancel").click()
    page.evaluate("location.hash='workbench'")
    page.locator("#bPanel .activityRow").click()
    page.locator("#tdMsg").fill("后续内容")
    page.locator("#tdSend").evaluate("form=>form.requestSubmit()")
    expect(page.locator("#tdHint")).to_have_text(message)
    expect(page.locator("#tdMsg")).to_have_value("后续内容")
    page.locator("#tdAppendMsg").fill("追加内容")
    page.locator("#tdAppendGo").click()
    expect(page.locator("#tdAppendHint")).to_have_text(message)
    expect(page.locator("#tdAppendMsg")).to_have_value("追加内容")
    expect(page.locator("#tdAppendGo")).to_be_enabled()


def test_main_workbench_does_not_request_quota(page):
    open_page(page, BENCH, PAGE, "workbench")
    expect(page.locator("#wbTotals > *").first).to_contain_text("今日用量")
    page.locator("#wbTotals button").first.click()
    expect(page.locator("#myUsageRows")).to_contain_text("Token")
    expect(page.locator("#quotaUsage")).to_be_hidden()
    assert "me/quota" not in page.evaluate("calls")


def test_owner_only_sees_own_quota(page):
    open_page(page, ADMIN + BENCH + 'data.me.role="owner"', MIRROR, "workbench")
    expect(page.locator("#wbQuota")).to_contain_text("$39.86")
    page.evaluate("location.hash='members'")
    page.clock.run_for(4200)
    expect(page.locator("#quotaDefault")).to_be_hidden()
    expect(page.locator("#quotaInitial")).to_be_hidden()
    assert "member-quotas" not in page.evaluate("calls")


def test_admin_poll_and_failures(page):
    control_polling(page)
    open_page(page, ADMIN + 'fail["member-quotas"]=503', MIRROR)
    expect(page.locator("#quotaDefault button")).to_have_text("读取失败，重试")
    page.evaluate('delete fail["member-quotas"]; calls.length = 0')
    page.locator("#quotaDefault button").click()
    expect(page.locator("#quotaInviteAmount")).to_have_value("62.40")
    assert page.evaluate('calls.filter(k=>k==="member-quotas").length') == 1
    page.locator("#quotaInviteAmount").fill("19.65")
    page.evaluate("""Object.assign(data["member-quotas"].members[1],
        {state:"exhausted",used_usd:"66.01",remaining_usd:"0.00"})""")
    page.clock.run_for(4100)
    expect(page.locator("#quotaInviteAmount")).to_have_value("19.65")
    row = page.locator(".quotaSummary.exhausted")
    expect(row).to_contain_text("平台额度已用完")
    assert row.locator("i").evaluate("bar=>bar.style.width") == "100%"
    page.evaluate('fail["member-quotas"]=404')
    page.clock.run_for(4100)
    expect(page.locator("#quotaDefault")).to_be_hidden()
    expect(page.locator("#quotaInitial")).to_be_hidden()
    expect(page.locator(".quotaCell")).to_have_count(0)
    page.locator("#mEmail").fill("demo@example.invalid")
    page.locator("#mAdd button[type=submit]").click()
    assert "quota_usd" not in page.evaluate("write[2]")


def test_conflict_failed_reload_keeps_save_disabled(page):
    open_page(page, ADMIN, MIRROR)
    page.locator(".quotaCell button").last.click()
    dialog = page.locator("#quotaDialog")
    dialog.locator(".quotaPresets button").first.click()
    page.evaluate('fail["member-quotas/b"]=409; fail["member-quotas"]=503')
    dialog.locator(".primary").click()
    expect(dialog.locator(".primary")).to_be_disabled()
    page.evaluate('fail={}; data["member-quotas"].members[1].limit_usd="85.00"')
    dialog.locator(".err button").click()
    expect(dialog).to_contain_text("请重新确认")
    expect(dialog.locator(".primary")).to_be_enabled()
    expect(dialog.locator(".quotaSplit")).to_contain_text("$95.00")
    assert page.evaluate('calls.filter(k=>k==="member-quotas/b").length') == 1
