"""Production main and mirror shells, local synthetic responses and no live services."""
import json
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from browser_env import needs_chrome, patient
from page_source import STATIC, serve_words
from server import page_marks
from test_admin_members_browser import browser, MOCK, PAGE
from test_member_quota_ui import MIRROR, BENCH, ADMIN

pytestmark = needs_chrome
URL = "https://demo.example.com/admin"
FIXTURES = """
people[0].email = data.me.email = "admin@example.com";
people[1].email = "alex@example.com";
people[0].name = "Jordan";
people[1].name = "Alex";
data.members.project = "Studio";
data.version = {version:"0.5.101",version_at:"2026-12-31T01:02:03Z"};
data["admin/trial"].url = location.origin + "/admin#trial=local";
const trial = {enabled:true, seats:100, opened:12, amount_usd:"50.00", days:14, revision:1, synced:true};
data["admin/trial"].auto_open = data["trial/info"].auto_open = trial;
data["trial/info"].site = "Studio";
data["trial/code"] = {ok:true, resend_after:60, expires_in:600};
data["trial/verify"] = {ok:true, status:"registered"};
"""
PRIMARY = """
data.me.mirrors = true;
data["settings/mirrors"] = {base_domain:"example.com",sites:[
  {prefix:"samplesite",hostname:"samplesite.example.com",email:"admin@example.com",status:"active",mode:"hosted",
   plan:{connected:3},link:{state:"local"},brand:{name:"Studio"}}]};
const mix = {hostname:"samplesite.example.com",site:"samplesite",channels:[],kinds:{},auto_open:trial};
data["settings/site-models"] = {sites:[mix]};
data["settings/site-models/samplesite/auto-open"] = mix;
"""
APPLICANT = BENCH + """
fail.me = 401;
data.me.name = "Alex";
data.me.email = data["me/workbench"].email = "alex@example.com";
data["me/workbench"].stats = {running:0,queued:0,done_since:0};
data["me/workbench"].tasks = [];
data["stats/usage"].members[0].tokens = 0;
data["me/quota"] = {enabled:true,unlimited:false,limit_usd:"50.00",used_usd:"0.00",remaining_usd:"50.00",
  trial_expires_at:"2027-01-20T12:00:00Z",by_vendor:[],days:[],state:"ok",waiting_tasks:0};
"""
CONTROL = ADMIN + """
Object.assign(data["member-quotas"],{default_usd:"unlimited",auto_open:trial});
Object.assign(data["member-quotas"].members[1], {trial_expires_at:"2027-01-20T12:00:00Z"});
"""
HANDLER = """
const fake = window.fetch;
window.fetch = async (url, opts={}) => {
  if (String(url).startsWith("/admin/i18n/")) return loadWords(url, opts);
  if (url === "/v1/trial/verify") delete fail.me;
  if (url.endsWith("/auto-open")) Object.assign(trial, JSON.parse(opts.body), {synced:false});
  return fake(url, opts);
};
"""


def shot(p, name, element=None):
    assert p.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    if folder := os.environ.get("AUTO_OPEN_SHOTS"):
        width = p.viewport_size["width"]
        locale = p.evaluate("localStorage.ar_lang")
        (element or p).screenshot(path=Path(folder) / f"{name}-{locale}-{width}.png", animations="disabled")


@pytest.fixture(params=[("zh", 1360), ("en", 1360), ("zh", 390), ("en", 390)])
def screen(browser, request):
    lang, width = request.param
    ctx = browser.new_context(viewport=dict(width=width, height=860), locale=lang, service_workers="block",
                              is_mobile=width == 390, has_touch=width == 390)
    errors = []

    def load(view, setup, html=MIRROR):
        p = ctx.new_page()
        p.on("pageerror", lambda e: errors.append(e.message))
        p.set_default_timeout(25000)
        p.add_init_script(f'localStorage.ar_lang="{lang}"; const loadWords=window.fetch.bind(window);'
                          + MOCK + FIXTURES + setup + HANDLER)
        p.route("**/*", lambda r: r.fulfill(content_type="text/html", body=html)
                if r.request.url == URL else serve_words(r) or r.abort())
        p.goto(URL + "#" + view)
        return p

    yield load, lang
    ctx.close()
    assert not errors, errors


@pytest.mark.parametrize("screen", [(lang, 1280) for lang in ("zh", "en", "ja", "es", "ko")], indirect=True)
def test_quota_explanation_and_history(screen):
    load, lang = screen
    words = {} if lang == "zh" else json.loads((STATIC / "i18n" / f"{lang}.json").read_text())

    def text(key):
        return words.get(key, key)

    def check(page, name, element):
        for width in (1280, 768, 390):
            page.set_viewport_size(dict(width=width, height=860))
            expect(element).to_be_visible()
            assert element.evaluate("""e => [e,...e.querySelectorAll('dt,dd,.quotaNote,.quotaLog,.quotaLog span')]
                .every(n=>n.scrollWidth<=n.clientWidth+1)""")
            if lang == "zh":
                shot(page, name, element)

    primary = load("mirrors", PRIMARY, page_marks.unmarked(PAGE).replace("__IS_MIRROR__", "0"))
    primary.locator(".openAuto").first.click()
    hint = "只发给自己注册的新成员。原有成员和邀请加入的成员，在本站『成员与接入』里设置。"
    expect(primary.locator("#autoOpenScope")).to_have_text(text(hint))
    check(primary, "auto-open", primary.locator("#autoOpenDlg"))
    primary.close()

    amount = "50.00" if lang == "zh" else "38.75"
    page = load("members", CONTROL + f'trial.amount_usd="{amount}";' + """
        data["member-quotas/a/log"]={entries:[{at:"2026-12-31T21:21:00Z",action:"keep_unlimited",
          before_usd:null,after_usd:null,amount_usd:null,actor:"系统",note:""}]};
    """)
    card = page.locator("#quotaDefault")
    expect(card.locator("dt")).to_have_text([text("自己注册的成员"), text("邀请加入的成员")])
    expect(card.locator("dd")).to_have_text([text("每人 {0}（官方计价）").replace("{0}", "$" + amount), text("不限额度")])
    expect(card.locator("button")).to_have_text(text("修改"))
    check(page, "member-defaults", card)
    page.locator(".quotaCell button").first.click()
    dialog = page.locator("#quotaDialog")
    expect(dialog.locator(".quotaLog > div").last.locator("span")).to_have_text(
        ["2026-12-31 21:21", text("开启额度时保持不限额度"), text("系统")])
    check(page, "quota-log", dialog)


def test_card_and_editor(screen):
    load, lang = screen
    p = load("mirrors", PRIMARY, page_marks.unmarked(PAGE).replace("__IS_MIRROR__", "0"))
    card = p.locator("#mirrorRows .siteBox").first
    row = card.locator(".siteLine").filter(has=p.locator(".openAuto"))
    expect(row).to_contain_text("12 / 100")
    expect(row).to_contain_text("自动开通" if lang == "zh" else "Automatic activation")
    shot(p, "01-site", card)
    row.locator("button").click()
    dlg = p.locator("#autoOpenDlg")
    expect(dlg.locator("input")).to_have_count(4)
    expect(dlg).to_contain_text("$5000")
    assert dlg.evaluate("e=>e.scrollWidth <= e.clientWidth+1")
    shot(p, "02-settings", dlg)
    dlg.locator("input[type=number]").first.fill("80")
    expect(dlg).to_contain_text("$4000")
    dlg.locator("input[type=number]").last.fill("")
    dlg.locator(".primary").click()
    expect(row).to_contain_text("12 / 80")
    assert p.evaluate("write[2]") == dict(enabled=True, days=None, seats=80, amount_usd="50.00")
    expect(row).to_contain_text("等待镜像站同步" if lang == "zh" else "Waiting")
    p.evaluate('Object.assign(data["settings/site-models"].sites[0].auto_open, {synced:true,paused:true})')
    expect(row).to_contain_text("该站已关闭成员额度，自动开通已暂停" if lang == "zh" else "is paused")


def test_registration_and_expiry(screen):
    load, lang = screen
    p = load("trial=local", APPLICANT)
    expect(p.locator("#trialSite")).to_contain_text("$50")
    expect(p.locator("#trialSite")).to_contain_text("14 天" if lang == "zh" else "14 days")
    p.locator("#trialEmail").fill("alex@example.com")
    shot(p, "03-trial", p.locator("#trialDialog"))
    p.locator("#trialGo").click()
    p.locator("#trialCode").fill("123456")
    p.locator("#trialGo").click()
    expect(p.locator("#wbQuota")).to_contain_text("$50.00")
    assert p.url.endswith("#workbench")
    if p.locator("#startToggle").get_attribute("aria-expanded") == "true":
        p.locator("#startToggle").click()
    shot(p, "04-workbench")
    p.evaluate('Object.assign(data["me/quota"], {state:"expired",trial_expires_at:"2026-01-20T12:00:00Z"})')
    expect(p.locator("#quotaStopped")).to_contain_text("试用已到期，请联系管理员" if lang == "zh" else "Your trial has expired")
    shot(p, "05-expired")


def test_member_admin(screen):
    load, lang = screen
    p = load("members", CONTROL)
    expect(p.locator("#trialTerms")).to_contain_text("由平台设置" if lang == "zh" else "Set by the platform")
    expect(p.locator("#quotaInviteFree")).to_be_checked()
    expect(p.locator(".quotaCell").last).to_contain_text("2027-01-20")
    shot(p, "07-trial-member", p.locator(".mrow[data-email]").last)
    p.locator(".extendTrial").click()
    dlg = p.locator("#quotaDialog")
    dlg.locator("input[type=checkbox]").check()
    dlg.locator(".primary").click()
    expect(dlg).not_to_be_visible()
    assert p.evaluate("write[2].add_days") is None
    shot(p, "06-members", p.locator("#trialAdmin"))


@pytest.mark.parametrize("screen", [("zh", 1280), ("zh", 390)], indirect=True)
def test_approval_status_and_master_switch(screen):
    load, _ = screen
    page = load("mirrors", PRIMARY + "Object.assign(trial,{approval_required:true,waiting:3});",
                page_marks.unmarked(PAGE).replace("__IS_MIRROR__", "0"))
    row = page.locator(".siteLine").filter(has=page.locator(".openAuto"))
    expect(row).to_contain_text("本站已打开审批 · 3 人等待")
    row.locator(".openAuto").click()
    dialog = page.locator("#autoOpenDlg")
    dialog.get_by_role("switch").uncheck()
    dialog.locator(".primary").click()
    expect(row).to_contain_text("未开启")
    assert page.evaluate("write[2].enabled") is False
    expect(row).to_contain_text("3 人等待")
    assert row.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
