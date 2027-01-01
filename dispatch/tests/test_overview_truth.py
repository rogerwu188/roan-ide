"""The overview, the menu and the terminal pool judge a terminal alike, and name what is really wrong with it."""
import json
import os
import re

import pytest
from playwright.sync_api import expect

from page_source import STATIC, serve_words
from test_admin_members_browser import browser, open_page, page  # noqa: F401

BOOT = "  (async () => {  // boot:"
HOOK = "  window.rescueTest = renderOutputs; window.tdOpen = () => tdId;\n"
SETUP = """
    const packet = (n, copy = 0) => ({path:"/.task-recovery/" + "a".repeat(16) + "/t_" + String(n).padStart(16, "0") + "/" + String(copy).repeat(64),
        bytes:9, action:"补传授权失败 HTTP 409（无法确认这台终端执行过任务）。文件：\\nout.txt（9 B）"});
    const stuck = (...rows) => ({cleanup:{at:1798124280,removed:0,freed_bytes:0,free_bytes:62 * 2 ** 30,goal_met:false,below_red_line:false,
        accounting:{exhausted:true},deep:{id:"d",needs_confirm:rows,uploading:0}}});
    const list = LIST;
    data["pool/summary"] = {public_total:list.length,public_online:list.filter(x => x.online !== false).length,public_usable:list.length};
    data.workers = {workers:list.map((x, i) => ({id:"w" + i,host:"h" + i,num:i,status:x.online === false ? "offline" : "online",
        heartbeat_age_s:x.online === false ? 900 : 1,slot_available:5,machine:x.machine,...x.worker}))};
    data.slots = {projects:[],total:5 * list.length,running:0,slot_available:5,machines:list.map((x, i) => ({host:"h" + i,num:i,
        online:x.online !== false,slot_available:x.online === false ? 0 : 5,groups:[],
        machine:{disk_free_mb:62 * 1024,low_disk:false,resource_warn:[],pool_state:"public",...x.machine}}))};
"""


def show(page, machines, lang="zh", view="overview"):
    page.set_default_timeout(30_000)
    page.set_default_navigation_timeout(120_000)     # loading the large page on a busy machine is not what is tested
    page.route("**/admin/i18n/*.json*", serve_words)
    open_page(page, SETUP.replace("LIST", machines) + f'\nlocalStorage.setItem("ar_lang", "{lang}");',
              (STATIC / "admin.html").read_text(encoding="utf-8").replace(BOOT, HOOK + BOOT), view)


@pytest.mark.parametrize("machine,state,note,need,condition", [
    ("{}", "正常", "", None, "全部正常"),
    ("{machine:stuck(packet(1), packet(1, 1), packet(2))}", "正常", "2 个任务的文件还没保存到云端",
     ("旧任务文件待保存", "2 个旧任务的文件还没保存到云端（共 27 B）。原因：无法确认这台终端执行过任务。系统会自动处理，不影响接单。"), "全部正常"),
    ('{machine:{low_disk:true,disk_free_mb:1024,resource_warn:["disk"]}}', "异常", "", ("磁盘空间不足", "剩余 1 GB"), "设备异常"),
    ('{worker:{upgrade_wait:"local_changes"}}', "正常", "", ("版本过旧", "本地更改阻止升级"), "全部正常"),
    ("{online:false}", "离线", "", ("离线", "上次心跳"), "1 台离线"),
], ids=["fine", "results-waiting", "disk", "old-version", "offline"])
def test_five_states(page, machine, state, note, need, condition):
    show(page, f"[{{}}, {machine}]")
    row = page.locator('#ovMachines .ovMach[data-host="h1"]')
    expect(row.locator(".ovDot").first).to_have_text(state)
    expect(row.locator(".nm small")).to_have_text(note)
    expect(page.locator("#ovCapacity .ovCond")).to_have_text(condition)
    items = page.locator("#ovNeed .ovNeedItem")
    expect(items).to_have_count(1 if need else 0)
    expect(page.locator("#mnDevBad")).to_have_text("1" if need else "")
    if need:
        for text in need:
            expect(items).to_contain_text(text)
        if need[0] != "磁盘空间不足":
            expect(items).not_to_contain_text("磁盘")


def test_memory_fallback_does_not_add_an_action(page):
    show(page, """[{worker:{memory_protection:{state:"min"}}}, {worker:{memory_protection:{state:"basic"}}},
        {worker:{memory_protection:{state:"unavailable"},upgrade_wait:"local_changes"}}]""")
    expect(page.locator("#ovCapacity .ovCond")).to_have_text("全部正常")
    items = page.locator("#ovNeed .ovNeedItem")
    expect(items).to_have_count(1)
    expect(items).to_contain_text("版本过旧")
    expect(page.locator("#ovBoard")).not_to_contain_text("工位内存保护")
    expect(page.locator("#mnDevBad")).to_have_text("1")
    page.evaluate('location.hash = "#devices"')
    expect(page.locator("#workers .poolHint")).to_have_count(1)
    expect(page.locator("#workers .poolHint b")).to_have_text("版本过旧")
    page.locator('#devSeg [data-d="bad"]').click()
    expect(page.locator("#workers .dev")).to_have_count(1)


def test_the_upgrade_that_lacks_room_is_a_disk_shortage_but_no_fault(page):
    show(page, '[{worker:{upgrade_wait:"low_disk"}}]')
    expect(page.locator("#ovNeed .ovNeedItem")).to_contain_text("磁盘空间不足")
    expect(page.locator("#ovMachines .ovMach .ovDot").first).to_have_text("正常")


@pytest.mark.parametrize("worker,title", [("upgrade_blocked:true", "版本过旧"), ('upgrade_wait:"low_disk"', "磁盘空间不足"),
                                          ('pending_host:"name"', "主机名已变更")])
def test_the_pool_and_the_overview_give_the_same_state_and_reason(page, worker, title):
    show(page, "[{worker:{%s}}]" % worker)
    expect(page.locator("#ovMachines .ovMach .ovDot").first).to_have_text("正常")
    expect(page.locator("#ovNeed .ovNeedItem")).to_contain_text(title)
    page.evaluate('location.hash = "#devices"')
    card = page.locator('#workers .dev[data-host="h0"]')
    expect(card.locator(".poolStatus")).to_contain_text("正常")
    expect(card.locator(".poolHint b")).to_have_text(title)


def test_a_fault_comes_before_what_changes_nothing_for_now(page):
    show(page, "[{machine:stuck(packet(1))}, {machine:stuck(packet(2))}, {machine:stuck(packet(3))}, {machine:{low_disk:true}}]")
    expect(page.locator("#ovNeed .ovNeedItem").first).to_contain_text("磁盘空间不足")


def test_several_reasons_are_listed_apart_and_the_numbers_agree(page):
    """2026-12-29: five terminals taking tasks, each with results still to upload, all said 异常 and 磁盘空间不足."""
    show(page, """[{machine:stuck(packet(1))}, {machine:stuck(packet(2), packet(3))}, {machine:{cleanup:{deep:{needs_confirm:[],uploading:3}}}},
        {machine:{...stuck(packet(4)),low_disk:true}}, {}]""")
    page.get_by_role("button", name="全部 4 项").click()
    items = page.locator("#ovNeed .ovNeedItem")
    assert sorted(items.evaluate_all("rows => rows.map(r => r.dataset.host)")) == ["h0", "h1", "h3", "h3"]
    expect(items.filter(has_text="磁盘空间不足")).to_have_count(1)
    expect(items.filter(has_text="旧任务文件待保存")).to_have_count(3)
    expect(page.locator('#ovMachines .ovMach[data-host="h2"] .nm small')).to_have_text("3 个任务的文件还没保存到云端")
    assert page.locator("#ovMachines .ovMach").filter(has_text="异常").count() == 1
    expect(page.locator("#mnDevBad")).to_have_text("3")
    page.evaluate('location.hash = "#devices"')
    expect(page.locator("#devSeg button").nth(1)).to_contain_text("3")
    card = page.locator('#workers .dev[data-host="h0"]')
    expect(card.locator(".poolStatus")).to_contain_text("正常")
    expect(card.locator(".poolHint")).to_have_count(0)
    expect(card.locator(".poolFiles > p")).to_contain_text("1 个旧任务的文件还没保存到云端")
    expect(page.locator('#workers .dev[data-host="h3"] .poolFiles')).to_contain_text("1 个旧任务")
    expect(page.locator('#workers .dev[data-host="h3"] .poolHint')).to_contain_text("磁盘空间不足")


FILES = """[{machine:stuck(
    {...packet(1),bytes:2 * 2 ** 20,action:"补传授权失败 HTTP 409（任务不归本机）。未保存，确认后将永久删除。\\n\\"outputs/a.txt\\" (1 B)",
     files:[["outputs/报告.txt",2 ** 20],["outputs/data/b.csv",2 ** 20]],total:5,next_retry:4102444800,
     task:{title:"整理报告",status:"succeeded",moved:true}},
    {...packet(2),bytes:7 * 2 ** 20 / 10,action:"救援分支推送或回读失败。未保存，确认后将永久删除。\\n\\"code.bundle\\" (9 B)",
     files:[["code.bundle",7 * 2 ** 20 / 10]],total:1,next_retry:1,task:{title:"修复登录",status:"failed",moved:false}},
    {...packet(3),bytes:0,action:"补传授权失败 HTTP 409（任务不归本机）。未保存，确认后将永久删除。\\n\\"outputs/c.txt\\" (0 B)",
     files:[["outputs/c.txt",0]],total:1,next_retry:1,task:{title:"查资料",status:"cancelled",moved:false}})}]"""


def test_the_notice_says_which_files_where_why_and_when(page):
    show(page, FILES, view="devices")
    card = page.locator('#workers .dev[data-host="h0"]')
    expect(card.locator(".poolStatus")).to_contain_text("正常")
    note = card.locator(".poolFiles")
    expect(note.locator("> p")).to_have_text(
        "3 个旧任务的文件还没保存到云端（共 2.7 MB）。原因：任务后来换了机器，服务器拒绝接收 / 代码没能推送到代码仓库的救援分支"
        " / 任务已取消，服务器拒绝接收。系统会自动处理，不影响接单。")
    rows = note.locator(".fileTasks > li")
    expect(rows.first).to_be_hidden()
    note.locator("summary").click()
    expect(rows).to_have_count(3)
    for text in ("报告.txt · 1", "data/b.csv", "还有 3 个文件", "云存储", "任务后来换了机器，服务器拒绝接收", "2100"):
        expect(rows.first).to_contain_text(text)
    expect(rows.nth(1)).to_contain_text("代码仓库的救援分支")
    expect(rows.nth(1)).to_contain_text("马上重试")
    page.set_viewport_size(dict(width=390, height=800))
    page.wait_for_timeout(500)      # the pool is painted again after a change of width
    expect(note.locator("details")).to_have_js_property("open", True)    # "" when clicked, "true" when painted again
    assert note.evaluate("n => n.scrollWidth <= n.clientWidth + 1")
    if shots := os.environ.get("AR_SHOTS"):
        note.screenshot(path=shots + "/notice-390.png")
        page.set_viewport_size(dict(width=1280, height=900))
        card.screenshot(path=shots + "/notice-1280.png")
    rows.first.get_by_role("button", name="整理报告").click()
    expect(page.locator("#tdView")).to_be_visible()
    assert page.evaluate("tdOpen()") == "t_" + "1".zfill(16)


def test_older_workers_and_files_no_longer_retried(page):
    show(page, """[{machine:stuck(packet(1), {...packet(2),final:true,task:{deleted:true},
        action:"救援区授权失败 HTTP 409（文件不属于这个项目）。未保存，确认后将永久删除。\\n\\"outputs/x.txt\\" (9 B)"})}]""", view="devices")
    note = page.locator('#workers .dev[data-host="h0"] .poolFiles')
    expect(note.locator("> p")).to_contain_text("其中 1 个不能自动上传，文件留在这台终端上。不影响接单。")
    note.locator("summary").click()
    rows = note.locator(".fileTasks > li")
    for text in ("out.txt · 9 B", "自动重试中，终端未上报时间"):
        expect(rows.first).to_contain_text(text)
    for text in ("x.txt · 9 B", "任务已删除", "文件不属于这个项目", "不会自动重试"):
        expect(rows.nth(1)).to_contain_text(text)


@pytest.mark.parametrize("lang", ["en", "ko", "es"])
def test_the_notice_in_other_languages(page, lang):
    show(page, FILES.replace("整理报告", "A").replace("修复登录", "B").replace("查资料", "C").replace("报告", "r"), lang, "devices")
    note = page.locator('#workers .dev[data-host="h0"] .poolFiles')
    note.locator("summary").click()
    text = note.inner_text()
    assert "3" in text and "2.7 MB" in text and not re.search("[一-鿿–—{}]", text), text


@pytest.mark.parametrize("lang", ["en", "ko", "es"])
def test_other_languages(page, lang):
    words = json.loads((STATIC / f"i18n/{lang}.json").read_text(encoding="utf-8"))
    show(page, "[{machine:stuck(packet(1), packet(2))}]", lang)
    note = page.locator("#ovMachines .ovMach .nm small")
    expect(note).to_contain_text("2")
    expect(page.locator("#ovNeed .ovNeedItem")).to_contain_text(words["旧任务文件待保存"])
    for text in (note.inner_text(), page.locator("#ovNeed").inner_text()):
        assert not re.search("[一-鿿—–]", text)


BATCH = f"""{{id:"b_1",machine:"{3:d}#",saved_at:"2026-12-29T15:02:00Z",deleted:DELETED,
    files:[{{id:"a_1",name:"报告.txt",size:5,sha256:"0",ready_at:"2026-12-29T15:02:00Z",expires_at:"2027-01-28T15:02:00Z"}}]}}"""


def catch_download(page):
    page.evaluate("""() => {
      window.fetched = [];
      const before = window.fetch;
      window.fetch = async (url, options) => {
        if (!String(url).includes("/rescue-files/")) return before(url, options);
        fetched.push(String(url));
        return new Response("hello", {status:200, headers:{"Content-Disposition":"attachment", "Content-Type":"text/plain"}});
      };
    }""")


def test_rescued_files_in_the_task_details(page):
    show(page, "[{}]")
    catch_download(page)
    page.evaluate("""batch => {
      const box = document.createElement("div");
      box.id = "rescueBox"; document.body.prepend(box);
      window.rescueTest(box, {id:"t_1",status:"succeeded",outputs:[],rescue_files:[batch]});
    }""", page.evaluate("() => (" + BATCH.replace("DELETED", "false") + ")"))
    box = page.locator("#rescueBox")
    expect(box).to_contain_text("救援文件 · 1")
    expect(box).to_contain_text("未计入正式输出")
    expect(box).to_contain_text(f"{3:d}#")
    box.locator(".rescueFile button").click()
    expect(box.locator(".rescueFile [role=status]")).to_have_text("已开始保存，请查看下载列表")
    assert page.evaluate("fetched") == ["/v1/tasks/t_1/rescue-files/a_1/download"]


def test_rescued_files_of_a_deleted_task(page):
    show(page, "[{}]", view="feed")
    page.evaluate("""batch => {
      const before = window.fetch;
      window.fetch = async (url, options) => {
        const answer = body => new Response(JSON.stringify(body), {status:200, headers:{"Content-Type":"application/json"}});
        const path = String(url);
        if (path.endsWith("/v1/rescue-files")) return answer({tasks:[{task_id:"t_gone",project:"default",files:1,bytes:5}]});
        if (path.endsWith("/v1/tasks/t_gone/rescue-files")) return answer({task_id:"t_gone",deleted:true,batches:[batch]});
        if (path.includes("/v1/task-deletions")) return answer({records:[]});
        return before(url, options);
      };
    }""", page.evaluate("() => (" + BATCH.replace("DELETED", "true") + ")"))
    page.locator("#deletionsOpen").click()
    row = page.locator("#deletions .rescued")
    expect(row).to_contain_text("t_gone · 救援文件 · 1")
    row.locator("summary").click()
    expect(row).to_contain_text("任务已删除")
    expect(row.locator(".rescueFile button")).to_have_text("下载")
