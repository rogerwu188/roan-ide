"""Offline, synthetic sessions only. ADMIN_BASE_HTML optionally supplies a pre-change copy."""
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright
from page_source import chinese, serve_words

PAGE = (Path(__file__).parents[1] / "server/static/admin.html").read_text(encoding="utf-8")
HTML = chinese(PAGE)
URL = "https://admin.invalid/admin"
MOCK = """
window.calls = []; window.fail = {}; window.hold = {}; window.replies = {};
window.people = [{name:"甲",email:"a@example.invalid",role:"admin"},
                 {name:"乙",email:"b@example.invalid",role:"member",projects:["default"]}];
window.data = {
  me:{...people[0], via:"session"}, members:{members:people,project:"模拟站",pending_invites:[]},
  projects:{projects:[{name:"default"},{name:"other"}]}, dispatchers:{dispatchers:[]},
  clients:{clients:[]}, "connect/options":{client_types:[]}, "pool/summary":{public_total:1},
  "project-requests":{count:0,requests:[]},
  workers:{workers:[]}, tasks:{tasks:[]}, "stats/usage":{projects:[]}, slots:{machines:[]},
  "settings/mirrors":{sites:[],base_domain:"example.invalid"},
  "admin/trial":{enabled:true,expires_at:"2099-01-01T00:00:00Z",url:"https://admin.invalid/admin#trial=test",
    referrals:[],used:0,max_uses:5,allow_referrals:true},
  "trial/info":{enabled:true,expires_at:null}
};
window.fetch = async (url, opts={}) => {
  const k = new URL(url, location.href).pathname.slice(4);
  calls.push(k);
  if (opts.method && opts.method !== "GET") window.write = [opts.method, k, JSON.parse(opts.body || "null")];
  const status = fail[k] || 200, body = JSON.stringify(data[k] || {});
  if (hold[k]) await new Promise(resolve => (replies[k] ||= []).push(resolve));
  return {status, ok:status===200, json:async () => JSON.parse(body)};
};
window.release = k => { hold[k]=false; for (const resolve of replies[k] || []) resolve(); };
window.visibility = hidden => {
  Object.defineProperty(document, 'hidden', {configurable:true, value:hidden});
  document.dispatchEvent(new Event('visibilitychange'));
};
"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch(channel="chrome")
        yield b
        b.close()


@pytest.fixture(params=[1280, 390])
def page(browser, request):
    width = request.param
    ctx = browser.new_context(viewport={"width": width, "height": 844}, is_mobile=width == 390,
                              has_touch=width == 390, service_workers="block", offline=True, locale="zh-CN")
    p = ctx.new_page()
    errors = []
    p.on("pageerror", lambda e: errors.append(e.message))
    p.set_default_timeout(15000)  # The full admin shell may take several seconds on shared workers.
    p.clock.install()
    p.add_init_script(MOCK)
    p.route("**/*", lambda r: r.fulfill(content_type="text/html", body="<html></html>")
            if r.request.url == URL else serve_words(r) or r.abort())
    yield p
    ctx.close()
    assert not errors, errors


def open_page(p, setup="", html=None, view="members"):
    """html: the page as it reads in Chinese (HTML), or changed by a test; else the page itself, in the browser's language."""
    html = html or PAGE
    p.goto("about:blank")
    p.goto(URL + "#" + view)
    p.evaluate("() => {" + setup + "}")
    # Expose only test-local transitions, without submitting a login form.
    p.set_content(html.replace("  (async () => {  // boot:", "  window.session = {start,logout}; (async () => {  // boot:"))


def test_counts(page):
    for name, html in ([("before", Path(os.environ["ADMIN_BASE_HTML"]).read_text())]
                       if os.getenv("ADMIN_BASE_HTML") else []) + [("after", HTML)]:
        open_page(page, html=html)
        expect(page.locator("#mList .mrow")).to_have_count(2)
        expect(page.locator("#updated")).to_contain_text("UTC")
        first = page.evaluate("calls.splice(0)")
        page.clock.run_for(12100)
        bg = page.evaluate("calls.splice(0)")
        print(page.viewport_size["width"], name, len(first), first, len(bg), bg)
        if name == "after":
            # The four menu reads run every ten seconds. A collapsed QR card reuses projects
            # and must never fetch the applicant list or generate a QR code on this poll.
            badge = ["tasks", "tasks", "project-requests", "me/merge-approvals"]
            assert "admin/trial" not in first + bg
            assert first[-4:] == badge and len(first[:-4]) <= 10
            assert first.count("pool/summary") == 1
            assert not {"workers", "slots", "stats/usage"}.intersection(first) and first.count("tasks") == 2
            assert bg == ["pool/summary", "projects"] * 3 + badge
            page.clock.run_for(48500)
            assert page.evaluate("calls.filter(x=>x==='workers').length") == 1
            expect(page.locator("#updated")).to_contain_text("UTC")


def test_slow(page):
    page.goto(URL + "#members")
    page.evaluate("hold.me = hold.dispatchers = hold.projects = hold['pool/summary'] = true")
    page.evaluate("s => {document.open();document.write(s)}", HTML[:1500])
    expect(page.locator("#bootStatus")).to_be_visible()
    expect(page.get_by_text("重新加载", exact=True)).to_be_visible()
    page.evaluate("s => {document.write(s);document.close()}", HTML[1500:])
    expect(page.locator("#login")).to_be_hidden()
    expect(page.locator("#bootStatus")).to_contain_text("正在验证登录状态")
    page.evaluate("release('me')")
    expect(page.locator("#mList")).to_contain_text("乙")
    expect(page.locator("#login")).to_be_hidden()
    expect(page.locator("#mAdd button[type=submit]")).to_be_enabled()
    page.clock.run_for(12500)
    assert page.evaluate("calls.filter(k=>['pool/summary','projects'].includes(k)).length") == 2
    page.evaluate("['projects','dispatchers','pool/summary'].forEach(release)")
    expect(page.locator("#mAdd button[type=submit]")).to_be_enabled()
    expect(page.locator("#mList select").first).to_be_disabled()
    page.locator("#mList .mchips").last.click()
    expect(page.locator("#mList .mpop:visible input:checked")).to_have_count(1)


def test_failures(page):
    open_page(page, "fail.me=503")
    expect(page.locator("#bootStatus")).to_contain_text("加载失败")
    expect(page.locator("#login")).to_be_hidden()
    open_page(page, "fail.me=401")
    expect(page.locator("#login")).to_be_visible()
    open_page(page, "fail.members=fail['pool/summary']=503")
    expect(page.locator("#mAdd button[type=submit]")).to_be_enabled()
    page.evaluate("fail={}")
    page.locator("#mList .notice button").click()
    expect(page.locator("#mList")).to_contain_text("乙")
    page.evaluate("fail.projects=401")
    page.clock.run_for(4100)
    expect(page.locator("#login")).to_be_visible()
    expect(page.locator("#mList")).to_be_empty()


def test_switch(page):
    open_page(page, "hold.members=true")
    page.evaluate("location.hash='feed'")
    expect(page.locator("#app")).to_be_visible()
    page.wait_for_function("calls.includes('tasks')")
    page.evaluate("hold.members=false; data.members.members=[people[0]]; location.hash='members'")
    expect(page.locator("#mList .mrow")).to_have_count(1)
    page.evaluate("release('members')")
    expect(page.locator("#mList")).not_to_contain_text("乙")
    if page.viewport_size["width"] == 390:
        page.locator("#mobileMore").click()
    page.locator("#projSel").select_option("other")
    if page.locator("#mobileClose").is_visible():
        page.locator("#mobileClose").click()
    expect(page.locator("#cProj")).to_have_value("other")
    page.locator("#trialAdmin summary").click()
    expect(page.locator("#trialPublic canvas")).to_be_visible()
    page.evaluate("visibility(true); calls=[]")
    page.clock.run_for(12100)
    assert not page.evaluate("calls")
    page.evaluate("visibility(false)")
    resumed = page.evaluate("calls")
    assert resumed.count("admin/trial") == 1
    # The version check and global menu counts also refresh when this tab becomes visible.
    assert set(resumed) - {"version", "tasks", "me/merge-approvals", "project-requests"} == {
        "admin/trial", "projects", "pool/summary"}
    page.evaluate("hold.clients=true; fail.clients=401; document.querySelector('#navMembers').click()")
    page.evaluate("""session.logout(''); fail={}; hold.clients=false;
        data.members.members=[people[1]]; session.start({...data.me,email:people[1].email}); release('clients')""")
    expect(page.locator("#membersView")).to_be_visible()
    expect(page.locator("#mList")).not_to_contain_text("甲")
    expect(page.locator("#mList")).to_contain_text("乙")


def test_trial(page):
    open_page(page, "fail.me=401", view="trial=test")
    expect(page.locator("#trialEmail")).to_be_visible()
    expect(page.locator("#bootStatus")).to_have_count(0)


def test_permissions_and_retry(page):
    open_page(page, "fail.dispatchers=fail.projects=503")
    expect(page.locator("#mAccess")).to_contain_text("权限加载失败")
    expect(page.locator("#mList select")).to_have_count(0)
    page.evaluate("""fail={}; data.dispatchers.dispatchers=[{id:"demo", owner_email:people[1].email,
        label:"模拟派单人", projects:["default"],member_projects:["default"],configured:false}]""")
    page.locator("#mProjectError button").click()
    expect(page.locator("#mProjectError")).to_be_hidden()
    expect(page.locator("#mList select, #mList .mchips, #mList .mdisp")).to_have_count(0)
    page.locator("#mAccess button").click()
    page.locator("#mList .mdisp").click()
    page.get_by_role("button", name="撤销权限", exact=True).click()
    # ask() resolves on the asynchronous dialog close event. The old row is
    # still visible until send() starts the reload, so it cannot signal a PUT.
    page.evaluate("hold['dispatchers/demo/projects'] = true")
    page.locator("#askYes").click()
    page.wait_for_function("""() => window.write || document.querySelector('.dcard .err')?.textContent""")
    assert page.evaluate("window.write") == ["PUT", "dispatchers/demo/projects", {"projects": []}]
    page.evaluate("""Object.assign(data.dispatchers.dispatchers[0],
        {configured:true, granted:[], projects:[]}); release('dispatchers/demo/projects')""")
    expect(page.locator("#mList .mdisp .lim")).to_contain_text("受限 1")
    expect(page.locator("#mList .dcard .deff")).to_contain_text("无法提交任务")
    expect(page.locator("#mList .mdisp")).to_be_visible()
    page.evaluate("session.logout(''); session.start(people[1])")
    expect(page.locator("#membersView")).to_be_hidden()
    expect(page.locator("#navMembers")).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#mList")).to_be_empty()


def test_sites(page):
    open_page(page, """data['settings/sites']={sites:[{name:"主站",hostname:"admin.invalid",healthy:true}]};
        data['settings/mirrors'].sites=[{hostname:"mirror.invalid",status:"pending",email:people[0].email,
        created_at:"2026-01-01T00:00:00Z"}]""", view="settings")
    expect(page.locator("#siteRows")).to_contain_text("主站")
    expect(page.locator("#mirrorRows")).to_contain_text("mirror.invalid")
    page.evaluate("visibility(true); calls=[]")
    page.clock.run_for(11000)
    assert not page.evaluate("calls")
    page.evaluate("data['settings/mirrors'].sites[0].status='active'; visibility(false)")
    expect(page.locator("#mirrorRows")).to_contain_text("已开通")
