"""Live snapshots with a deliberately stale settled response, no external services."""
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from browser_env import needs_chrome
from test_member_quota_ui import BENCH, MIRROR, TASKS, browser, open_page, page, control_polling  # noqa: F401

pytestmark = needs_chrome

LIVE = """
Object.assign(data.me, {name:"林晓",email:"lin@example.invalid"});
Object.assign(data["me/workbench"], data.me);
data["me/workbench"].stats.done_since = 0;
Object.assign(orders[0], {title:"整理新品发布会的采访提纲", created_at:new Date(Date.now()-340000).toISOString()});
const day = new Date().toISOString().slice(0,10);
const model = {model:"claude-sonnet-4-6", running:true, input:12000, output:2400,
               cache_read:10000, cache_write:8000, tokens:32400, official:"0.105",
               costs:{input:"0.036",output:"0.036",cache_read:"0.003",cache_write:"0.030"}};
const today = {...model, day, running:1, pending:0, tasks:1, models:[model], vendors:{claude:32400}};
Object.assign(data["me/quota"], {used_usd:"0.11",remaining_usd:"49.89",limit_usd:"50.00",
  by_vendor:[{vendor:"claude",usd:"0.11"}], days:[{day,tasks:1,claude:"0.11",gpt:"0.00",other:"0.00",total:"0.11"}],
  token_display:{today, total:today, daily:[today]}});
data["stats/usage"].members=[];
orders[0].token_usage = {state:"pending",display:structuredClone(today)};
"""


def test_live_to_final(page):
    control_polling(page)
    open_page(page, BENCH + TASKS + LIVE, MIRROR, "workbench")
    total = page.locator("#wbTotals button").filter(has_text="今日用量")
    expect(total).to_contain_text("32,400")
    expect(total).to_contain_text("运行中")
    expect(page.locator("#wbQuota")).to_contain_text("$49.89")
    for part in ("输入 12,000 ($0.036)", "输出 2,400 ($0.036)", "缓存读 10,000 ($0.003)",
                 "缓存写 8,000 ($0.030)", "$0.105"):
        assert part in total.get_attribute("title")
    expect(page.locator("#bPanel .activityRow").first).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if shots := os.getenv("LIVE_USAGE_SHOTS"):
        width = page.viewport_size["width"]
        page.screenshot(path=Path(shots) / f"workbench-{width}.png")
    total.click()
    model = page.locator("#myUsageRows .usageModel")
    expect(model).to_contain_text("claude-sonnet-4-6")
    expect(model).to_contain_text("运行中")
    expect(model).to_contain_text("32,400")
    expect(model).to_contain_text("缓存写 8,000")
    expect(page.locator("#quotaDaily tbody")).to_contain_text("运行中")
    assert page.evaluate("myUsageRows.scrollWidth <= myUsageRows.clientWidth + 1")
    page.evaluate("""const d=data["me/quota"].token_display.today; d.running=0; d.models[0].running=false""")
    page.clock.run_for(4100)
    expect(model).not_to_contain_text("运行中")
    expect(total).not_to_contain_text("运行中")
    expect(total).to_contain_text("32,400")
    page.locator("#myUsageClose").click()
    page.locator("#bPanel .activityRow").first.click()
    expect(page.locator("#tdRun")).to_contain_text("32,400 Token")


def test_wait_for_report(page):
    control_polling(page)
    open_page(page, BENCH + TASKS + LIVE + """
      Object.assign(today, {tokens:null,pending:1,models:[],vendors:{},official:"0"});
    """, MIRROR, "workbench")
    total = page.locator("#wbTotals button").filter(has_text="今日用量")
    expect(total).to_contain_text("统计中")
    expect(total).not_to_contain_text("0 Token")
    total.click()
    expect(page.locator("#myUsageRows .usageModel")).to_contain_text("统计中")


def test_admin_overview(page):
    control_polling(page)
    open_page(page, """
        const day = new Date().toISOString().slice(0, 10);
        data["stats/usage"] = {
          daily:{[day]:100}, api_daily:{[day]:10}, api_keys:[{name:"API",tokens:10}],
          today_projects:[{project:"default",tokens:100}], today_members:[{member_id:"b",name:"林晓",tokens:100}],
          token_display:{today:{day,running:1,pending:0,input:100,output:30,cache_read:60,cache_write:10,
            tokens:200,official:"0.0008"}, running:[{day,member_id:"b",project:"default",tokens:90}]}
        };
    """, view="overview")
    expect(page.locator("#ovTokens")).to_have_text("200")
    expect(page.locator("#ovTrend")).to_contain_text("含运行中")
    expect(page.locator(".ovBar b")).to_have_text("200")
    expect(page.locator(".ovRank").first).to_contain_text("190")
    assert "$0.0008" in page.locator("#ovUsage").get_attribute("title")
    page.click('#ovBy button[value="member"]')
    expect(page.locator(".ovRank").first).to_have_text("林晓190")


def test_admin_collecting(page):
    control_polling(page)
    open_page(page, """
        const day = new Date().toISOString().slice(0, 10);
        const yesterday = new Date(Date.now()-86400000).toISOString().slice(0, 10);
        data["stats/usage"] = {
          daily:{[yesterday]:120, [day]:0}, today_projects:[], today_members:[],
          token_display:{today:{day,running:1,pending:1,tokens:null},
            running:[{day,member_id:"b",project:"default",tokens:null}]}
        };
    """, view="overview")
    expect(page.locator("#ovTokens")).to_have_text("统计中")
    expect(page.locator(".ovBar.today b")).to_have_text("统计中")
    expect(page.locator("#ovRanking")).to_have_text("统计中")
