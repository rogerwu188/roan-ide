"""Offline admin: an order that is done while its files still go up. Synthetic orders only."""
import os
import re

import pytest
from playwright.sync_api import expect

from test_overview_resources import open_overview
from page_source import serve_words
from test_admin_members_browser import browser, open_page, MOCK, URL  # noqa: F401

SETUP = f"""
const at = s => new Date(Date.now() - s * 1000).toISOString();
const base = {{project:"default", kind:"run", created_at:at(1200), started_at:at(1100), leased_at:at(1100), attempt:0,
  max_attempts:3, adapter:"codex", worker_id:"h:w", worker_label:"{1:d}#机 W1", status:"running", last_output_at:at(420),
  agent_done_at:at(420), prompt:"p", stall_suspected:true, stall_reasons:["self_query"],
  stall:{{suspected:true, state:"suspected", reasons:["self_query"], reason_text:"执行器反复查询本单", round:1, quiet_s:2000}}}};
const up = (ago, extra) => ({{stage:"upload", file:"index.html", n:2, of:2, done:121290122, size:282070053, pct:43,
  since:at(400), at:at(ago), ...extra}});
const rows = [
  {{...base, id:"t_{1:016x}", title:"上传单", finishing:up(4)}},
  {{...base, id:"t_{2:016x}", title:"推送单", finishing:{{stage:"push", file:null, n:null, of:null, done:null, size:null,
    pct:null, since:at(600), at:at(600)}}}},
  {{...base, id:"t_{3:016x}", title:"停住单", finishing:up(200)}},
  {{...base, id:"t_{4:016x}", title:"旧工位单", finishing:null, agent_done_at:null}}];
data.tasks = {{tasks: rows}};
for (const t of rows) {{
  data["tasks/"+t.id] = {{...t, result: t.finishing ? {{final_text:"结论在这里"}} : null, outputs:[], attachments:[]}};
  data["tasks/"+t.id+"/events/recent"] = {{events:[]}};
}}
data["projects/default/board"] = {{project:"default", display_name:"default", member_count:1, counts:{{running:4,queued:0,merge_pending:0}},
  code_defaults:{{summary:""}}, merge:{{count:0,items:[],can_resolve:false}}, members:[], finished:[], window:"24h",
  active: rows.map(t => ({{id:t.id, title:t.title, dispatcher:{{name:"甲"}}, mine:true, state:"running", state_text:"执行中",
    created_at:t.created_at, started_at:t.started_at, last_output_at:t.last_output_at, finishing:t.finishing}}))}};
data.stats = {{running:4}}; data.slots = {{projects:[],by_adapter:{{}}, machines:[{{
  online:true, host:"h", machine:{{title:"{1:d}#"}}, groups:[{{adapter:"codex", installed:true, usable:true, slots:4, running:4,
    cells:rows.map(t => ({{state:"busy",task:{{id:t.id,project:t.project,title:t.title,finishing:t.finishing}}}}))}}]}}]}};
"""
TEXT = {
    "zh-CN": ("已完成，正在上传文件 · 2/2 · 43%", "已完成，正在推送代码", "上传无进展"),
    "en-US": ("Task complete. Uploading files · 2/2 · 43%", "Task complete. Pushing code", "Upload stalled"),
}


@pytest.fixture(params=[("zh-CN", 1440), ("en-US", 1440), ("zh-CN", 390)], ids=lambda p: f"{p[0]}-{p[1]}")
def shown(browser, request):  # noqa: F811
    lang, width = request.param
    ctx = browser.new_context(viewport={"width": width, "height": 900}, offline=True, service_workers="block", locale=lang)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(e.message))
    page.set_default_timeout(20000)
    page.add_init_script(MOCK)
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body="<html></html>")
               if r.request.url == URL else serve_words(r) or r.abort())

    def shot(name):
        if where := os.environ.get("SHOTS"):
            page.screenshot(path=f"{where}/{name}-{lang}-{width}.png")
    yield page, *TEXT[lang], shot
    ctx.close()
    assert not errors, errors


def check(rows, upload, push, still):
    """The four orders wherever they are listed."""
    expect(rows.filter(has_text="上传单")).to_contain_text(upload)
    expect(rows.filter(has_text="推送单")).to_contain_text(push)
    expect(rows.filter(has_text="停住单")).to_contain_text(upload + " · " + still)
    for title in ("上传单", "推送单", "停住单"):
        row = rows.filter(has_text=title)
        expect(row).not_to_contain_text(re.compile("疑似卡住|Possibly stalled"))
        expect(row).not_to_contain_text(re.compile("最近输出|Last output"))
        if title != "停住单":
            expect(row).not_to_contain_text(still)


def above(page, first, second):
    """Once the drawer has finished drawing: the sections move while their content arrives."""
    page.wait_for_function("""([a, b]) => document.querySelector(a).getBoundingClientRect().y
                              < document.querySelector(b).getBoundingClientRect().y""", arg=[first, second])
    return True


def test_feed_and_detail(shown):
    page, upload, push, still, shot = shown
    open_page(page, SETUP, view="feed")
    rows = page.locator("#feed .item")
    expect(rows).to_have_count(4)
    shot("feed")
    # The list now displays status and elapsed time. The two detail views retain progress.
    for title, label in (("旧工位单", re.compile("疑似卡住|Possibly stalled")), ("推送单", push),
                         ("停住单", upload + " · " + still), ("上传单", upload)):
        row = rows.filter(has_text=title)
        expect(row.locator(".st")).to_contain_text(re.compile("运行中|Running"))
        row.click()
        expect(page.locator("#tdStatus")).to_contain_text(label)
        if title != "上传单":
            page.click("#tdClose")
    page.click("#tdRaw")
    expect(page.locator("#dStatus")).to_have_text(upload)
    expect(page.locator("#dResult")).to_contain_text("结论在这里")
    bar = page.locator("#dOutBox [role=progressbar]")
    expect(bar).to_have_attribute("aria-valuenow", "43")
    expect(page.locator("#dOutBox .finishing")).to_contain_text("index.html · 116 MB / 269 MB · 43%")
    expect(page.locator("#dMeta")).not_to_contain_text(re.compile("疑似卡住|Possibly stalled"))
    assert above(page, "#dResultBox", "#dOutBox")
    shot("drawer")


def test_overview_opens_task_detail(shown):
    page, upload, push, still, shot = shown
    zh = upload == TEXT["zh-CN"][0]
    open_overview(page, SETUP, "zh" if zh else "en")
    rows = page.locator("#ovMachines .ovFin")
    if zh:
        check(rows, "正在上传文件 · 2/2 · 43%", "正在推送代码", "上传停滞")
    else:
        check(rows, "Uploading files · 2/2 · 43%", "Pushing code", "Upload stalled")
    expect(rows).to_have_count(3)
    rows.filter(has_text="上传单").click()
    expect(page.locator("#tdStatus")).to_have_text(upload)
    expect(page.locator("#tdResult")).to_have_text("结论在这里")
    expect(page.locator("#tdOutputs .finishing")).to_contain_text("43%")
    expect(page.locator("#tdRun")).not_to_contain_text(re.compile("疑似卡住|Possibly stalled"))
    assert above(page, "#tdResultCard", "#tdOutputs")
    shot("detail")
    page.locator("#tdClose").click()
    rows.filter(has_text="停住单").click()
    expect(page.locator("#tdStatus")).to_have_text(upload + " · " + still)
    expect(page.locator("#tdOutputs .finishing")).to_contain_text(still)
    page.locator("#tdClose").click()
    rows.filter(has_text="推送单").click()
    expect(page.locator("#tdStatus")).to_have_text(push)
    expect(page.locator("#tdOutputs .finishing")).to_have_count(0)
    page.locator("#tdClose").click()
    # finished: the card is back below the files
    page.evaluate(f"""() => {{ const d = data["tasks/t_{1:016x}"]; Object.assign(d, {{status:"succeeded", finishing:null,
      stall:null, outputs:[{{id:"a1", name:"index.html", size:5, status:"uploading"}}]}}); }}""")
    rows.filter(has_text="上传单").click()
    expect(page.locator("#tdStatus")).to_have_text(re.compile("^(已完成|Done)$"))
    expect(page.locator("#tdOutputs .outputFile")).to_have_count(1)
    assert above(page, "#tdOutputs", "#tdResultCard")


def test_workbench_and_project_board(shown):
    page, upload, push, still, shot = shown
    open_page(page, SETUP + """
      // The same order cannot be in "failed", "running" and "succeeded" on the same board.
      const get = window.fetch;
      window.fetch = async (url, opts) => {
        const u = new URL(url, location.href), status = u.searchParams.get("status");
        if (u.pathname === "/v1/tasks" && status && !status.includes("running"))
          return {status:200, ok:true, json:async () => ({tasks:[]})};
        return get(url, opts);
      };
      const frozen = Date.now();
      Date.now = () => frozen;
      rows[0].finishing.at = at(179.999);
      rows[2].finishing.at = at(180);
      data["me/workbench"] = {email:"a@example.invalid", stats:{running:4,queued:0,done_since:0}, tasks:rows,
        projects:[{name:"default",repos:[]}], clients:[], machines:[], dispatch_clients:[],
        inbox:{items:[],system:[],preferences:{notify:false,ai_first:false}}};
    """, view="workbench")
    check(page.locator("#bPanel .activityRow"), upload, push, still)
    shot("workbench")
    page.locator("#bPanel .activityRow").filter(has_text="上传单").click()
    expect(page.locator("#tdResult")).to_contain_text("结论在这里")
    expect(page.locator("#tdOutputs [role=progressbar]")).to_have_count(1)
    assert above(page, "#tdResultCard", "#tdOutputs")
    shot("card")
    page.keyboard.press("Escape")
    page.evaluate("location.hash = 'project=default'")
    check(page.locator("#pbActive .pbRow"), upload, push, still)
    expect(page.locator("#pbActive .pbRow").filter(has_text="旧工位单")).to_contain_text(re.compile("最近输出|Last output"))
    shot("board")
