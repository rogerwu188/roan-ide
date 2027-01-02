"""The overview keeps the same actions on a mirror and leaves prices to the main site."""
from playwright.sync_api import expect

from page_source import STATIC, serve_words
from test_admin_members_browser import browser, open_page, page  # noqa: F401


def open_overview(page, setup, lang):
    """Load the real markup and dictionary with the offline admin's mocked API."""
    if lang == "en":
        page.route("**/admin/i18n/en.json*", serve_words)
    setup += f'\nlocalStorage.setItem("ar_lang", "{lang}");'
    open_page(page, setup, (STATIC / "admin.html").read_text(encoding="utf-8"), "overview")


def test_mirror_resources_and_backlog(page):
    page.set_default_timeout(30_000)  # loading the whole admin page can take longer than the fixture’s 3 s
    open_page(page, """
        data.me.mirror_plan = true;
        data["pool/summary"] = {public_total:1,public_online:1,public_usable:1};
        data.slots = {machines:[],projects:[],total:5,running:1,slot_available:4};
        data.inbox = {staff:[{target:"review",display_name:"校对",project:"default",state:"backlog",queued:2,overdue:2}]};
        data["model-channels"] = {channels:[
            {name:"一号通道",managed_by:"platform",status:"active",provider:" SampleAI ",amount:123456},
            {name:"二号通道",managed_by:"platform",status:"expired"}]};
        data["cloud-space"] = {state:"active",quota_bytes:5000000000,used_bytes:2000000000,reserved_bytes:1000000000};
        data["stats/usage"] = {projects:[],budget:{costs:{today:{confirmed_usd:123456,pending_orders:1}}},
            usage_warnings:[{day:"2026-01-01",reason:"missing_amount_over_1pct",completed:1,missing:1}]};
    """, view="overview")
    expect(page.locator("#ovChannels .ovRow")).to_have_count(2)
    expect(page.locator("#ovChannels")).to_contain_text("一号通道由 SampleAI 提供可用二号通道已到期")
    expect(page.locator("#ovChannels small")).to_have_text(["由 SampleAI 提供"])
    expect(page.locator("#ovAdd")).to_have_attribute("href", "#model-access")
    expect(page.locator("#ovCloud .q")).to_have_attribute("title", "可用 2 GB")
    expect(page.locator("#ovNeed .ovNeedItem")).to_have_count(1)
    expect(page.locator("#ovNeed")).to_contain_text("校对 · 2 条消息待查收")
    expect(page.locator("#ovNeed button")).to_have_text("查看收件人")
    expect(page.locator("#ovOk")).to_be_hidden()
    expect(page.locator("#ovTokens")).to_have_text("—")
    for text in ("123456", "已入账", "未入账", "单价", "金额", "派单比例", "平台提供"):
        expect(page.locator("#ovBoard")).not_to_contain_text(text)
    page.locator("#ovNeed button").click()
    expect(page.locator('.page[data-page="sessions"] #sessions [data-target="review"]')).to_be_visible()

def test_overview_copy_and_provider(page):
    page.set_default_timeout(30_000)
    setup = """
        const speed = {count:2,median_s:.08,p90_s:.4,max_s:.6,over_3s:0,slow:[]};
        data.stats = {lease_speed:{today:speed,week:speed}};
        data["pool/summary"] = {public_total:1,public_online:1,public_usable:1};
        data.slots = {machines:[{host:"desk",num:1,online:true,machine:{},slot_running:1,slot_total:13,slot_available:12,groups:[]}],projects:[],total:13,running:1,slot_available:12};
        data["model-channels"] = {channels:[
            {name:"Alpha",provider:"ExampleAI",enabled:true,usable:true},
            {name:"Beta",provider:"   ",enabled:true,usable:true},
            {name:"Gamma",enabled:true,usable:true}]};
        data["cloud-space"] = {state:"off",quota_bytes:0};
        data.workers = {workers:[{id:"w",host:"desk",status:"online",heartbeat_age_s:1,usage:[
            {adapter:"codex",account_type:"subscription",health:"ok",pct:82},
            {adapter:"claude_code",unused:true,health:"auth",health_label:"未登录",usable:false}]}]};
        data.tasks = {tasks:[{id:"q",status:"failed",error_code:"QUOTA",failure:{text:"执行器额度用尽"}}]};
    """
    for lang in ("zh", "en"):
        open_overview(page, setup, lang)
        zh = lang == "zh"
        expect(page.locator("#ovOk")).to_have_text(
            "运行正常" if zh else "Operational")
        expect(page.locator("#ovTerminals b")).to_have_text("GPT 订阅账号" if zh else "GPT subscriptions")
        expect(page.locator("#ovTerminals")).to_contain_text("1 个账号" if zh else "1 account")
        expect(page.locator("#ovCapacity")).to_contain_text("12 / 13")
        expect(page.locator("#ovChannels small")).to_have_text(
            ["由 ExampleAI 提供" if zh else "Provided by ExampleAI"])
        expect(page.locator("#ovSpeed h3")).to_have_text("响应时间" if zh else "Response time")
        expect(page.locator("#ovMetrics > div").first).to_have_text("中位数0.1 秒" if zh else "Median0.1 s")
        page.click('#ovFilter button[value="failed"]')
        expect(page.locator("#ovFails .bPill")).to_contain_text("执行器额度已用完" if zh else "Executor out of quota")
        expect(page.locator("#ovCloud")).to_be_hidden()
        expect(page.locator("#ovStorage")).to_have_text("开通云存储" if zh else "Get cloud storage")
        expect(page.locator("#ovNeedBox")).to_be_hidden()
        assert page.locator("#ovBoard").evaluate("b => b.scrollWidth <= b.clientWidth + 1")

def test_overview_retry_error(page):
    page.set_default_timeout(30_000)
    setup = """
        data.slots = {machines:[],projects:[],lease_attention:[
            {id:"retry",project:"default",reason:"领单请求正在核验输入文件",can_retry:true,retries:1}]};
        fail["tasks/retry/retry-lease"] = 409;
    """
    open_overview(page, setup, "zh")
    need = page.locator("#ovNeed")
    expect(need).to_contain_text("正在核验输入文件 · 已重试 1 次")
    retry = need.get_by_role("button", name="重试", exact=True)
    retry.click()
    expect(page.locator("#askTitle")).to_have_text("操作失败")
    expect(page.locator("#askText")).to_have_text("任务状态已变更，请刷新。")
    expect(page.locator("#askNo")).to_be_hidden()
    page.locator("#askDlg").get_by_role("button", name="确定").click()
    expect(page.locator("#askDlg")).to_be_hidden()
    expect(retry).to_be_enabled()


def test_usage_and_filters(page):
    page.set_default_timeout(30_000)
    open_overview(page, """
        data.stats = {done_since:26};
        data["pool/summary"] = {public_total:3,public_online:2,public_usable:2};
        data.slots = {machines:[],projects:[],total:15,running:3,queued:0,slot_available:12};
        data["stats/usage"] = {
            daily: {"2026-12-25":18400000, "2026-12-23":15400000, "2026-12-24":16400000,
                    "2026-12-19":9600000, "2026-12-20":14200000, "2026-12-21":11500000, "2026-12-22":17100000},
            today_projects: Array.from({length:7}, (_,i) => ({project:"p"+i, tokens:100+i})),
            today_members: [{member_id:"1",name:"测试成员",tokens:123}],
            budget: {costs:{today:{confirmed_usd:1.25}}}
        };
        data.tasks = {tasks:Array.from({length:7}, (_,i) => ({id:"t"+i,status:"running",title:"示例任务 "+i,running_s:75}))};
    """, "zh")
    expect(page.locator("#ovTokens")).to_have_text("18.4M")
    expect(page.locator("#ovTrend")).to_have_text("昨日 16.4M · 近 7 天 102.6M")
    expect(page.locator("#ovCost")).to_contain_text("今日费用 $1.25")
    expect(page.locator("#ovCapacity")).to_contain_text("1 台离线")
    expect(page.locator("#ovCounts")).to_contain_text("运行中 3 · 排队 0")
    for link, dest in (("ovUsage", "usage"), ("ovDetails", "usage"), ("ovDevices", "devices"), ("ovToday", "feed")):
        expect(page.locator("#"+link)).to_have_attribute("href", "#"+dest)
    expect(page.locator(".ovGrid")).to_have_count(3)
    expect(page.locator(".ovGrid").first).to_have_text("0")
    expect(page.locator(".ovBar b")).to_have_text("18.4M")
    expect(page.locator("#ovChart tbody tr")).to_have_count(7)
    expect(page.locator("#ovChart tbody td").last).to_have_text("18400000")
    yesterday = page.locator(".ovBar").nth(5)
    expect(yesterday).to_have_attribute("aria-label", "12/24 · 16.4M Token")
    page.keyboard.press("Tab")
    yesterday.focus()
    assert "16.4M Token" in yesterday.evaluate("e => getComputedStyle(e, '::after').content")
    expect(page.locator(".ovRank")).to_have_count(6)
    expect(page.locator(".ovRank").last).to_have_text("其他201")
    page.click('#ovBy button[value="member"]')
    expect(page.locator(".ovRank")).to_have_text("测试成员123")
    page.click('#ovFilter button[value="running"]')
    expect(page.locator(".ovTask")).to_have_count(5)
    expect(page.locator(".ovTask time").first).to_have_text("1 分钟")
    expect(page.locator("#ovMore")).not_to_have_attribute("open", "")


def test_yesterday_zero_and_empty_resources(page):
    page.set_default_timeout(30_000)
    open_overview(page, """
        data["stats/usage"] = {daily:{"2026-12-24":0, "2026-12-25":0}, today_projects:[]};
        data["model-channels"] = {channels:[]};
        data["cloud-space"] = {state:"off",quota_bytes:0};
    """, "zh")
    expect(page.locator("#ovTokens")).to_have_text("0")
    expect(page.locator("#ovTrend")).to_have_text("近 7 天 0")
    expect(page.locator("#ovChart")).to_have_text("暂无用量")
    expect(page.locator("#ovRanking")).to_have_text("暂无用量")
    expect(page.locator("#ovRes")).to_be_hidden()
    page.click("#ovMore > summary")
    expect(page.locator("#ovAdd")).to_be_visible()
    expect(page.locator("#ovStorage")).to_be_visible()


def test_overview_uses_pool_attention_and_connect(page):
    page.set_default_timeout(30_000)
    open_overview(page, """
        data["pool/summary"] = {public_total:8,public_online:7,public_usable:4};
        data.slots = {machines:[],projects:[],total:8,running:1,slot_available:4};
        const online = (host, machine={}, extra={}) =>
            ({id:host,host,status:"online",heartbeat_age_s:1,machine,...extra});
        data.workers = {workers:[
            online("cleanup",{disk_free_mb:2048,low_disk:false,cleanup:{reached:false},read_warning:"slow"}),
            online("slow",{}, {slow:{age_s:61}}),
            online("near-limit",{}, {usage:[{adapter:"codex",health:"ok",pct:3}]}),
            online("unused",{}, {usage:[{adapter:"claude_code",health:"auth",usable:false,unused:true}]}),
            online("work-drive",{}, {work_root_warning:"unmounted"}),
            online("disk",{disk_free_mb:1024,low_disk:true,resource_warn:["disk"]}),
            online("paused",{lease_paused:true}),
            online("away",{}, {heartbeat_age_s:720,request_age_s:720,status:"offline"})]};
    """, "zh")
    issues = page.locator("#ovNeed .ovNeedItem")
    expect(issues).to_have_count(3)                       # the list stays short, the number says how many there are
    expect(page.locator("#ovNeedN")).to_have_text("0")            # nobody's personal to-do
    expect(page.locator("#ovAlertN")).to_have_text("系统提醒 4")
    page.get_by_role("button", name="全部 4 项").click()
    expect(issues).to_have_count(4)
    expect(page.get_by_role("button", name="收起")).to_be_visible()
    assert sorted(issues.evaluate_all("items => items.map(e => e.dataset.host)")) == [
        "away", "disk", "paused", "work-drive"]
    for text in ("工作盘未挂载", "磁盘空间不足", "暂停接收任务", "离线"):
        expect(issues.filter(has_text=text).get_by_role("button", name="查看终端")).to_be_visible()
    page.click("#ovMore > summary")
    link = page.locator('#ovTools a[href="#connect"]')
    expect(link).to_have_text("接入工具")
    link.click()
    expect(page.locator('.page[data-page="connect"]')).to_be_visible()


def test_figures_first_and_one_row_for_a_backlog(page):
    """2026-12-25, 维护者: how much was used, whether the terminals are fine and how the tasks stand come first. Seven
    recipients with an unread message each used to push all of it off the first screen."""
    page.set_default_timeout(30_000)
    open_overview(page, """
        data["pool/summary"] = {public_total:1,public_online:1,public_usable:1};
        data.slots = {machines:[],projects:[],total:5,running:0,slot_available:5};
        data.inbox = {staff:Array.from({length:7}, (_, i) => ({target:"old-"+i,display_name:"旧会话 "+i,project:"default",
            state:"backlog",queued:1,overdue:1}))};
    """, "zh")
    row = page.locator("#ovNeed .ovNeedItem")
    expect(row).to_have_count(1)
    expect(row).to_contain_text("7 个收件人有消息待查收")
    expect(row).to_contain_text("共 7 条消息")
    expect(page.locator("#ovAlertN")).to_have_text("系统提醒 1")
    expect(page.locator("#ovNeedAll")).to_be_hidden()
    assert page.locator("#ovKpis").bounding_box()["y"] < page.locator("#ovNeedBox").bounding_box()["y"]
    assert 'pq("/v1/tasks?kind=run&limit=5")' in (STATIC / "admin.html").read_text(encoding="utf-8")   # messages between people are no tasks
    row.get_by_role("button", name="查看收件人").click()
    expect(page.locator('.page[data-page="sessions"]')).to_be_visible()


def test_a_signed_out_account_beside_a_working_one(page):
    """The terminal takes tasks on its other account: it is fine, and the lost sign-in is one line that says what to do."""
    page.set_default_timeout(30_000)
    machine = """
        const cells = (n) => Array.from({length:n}, () => ({state:"idle"}));
        const claude = {adapter:"claude_code",account_type:"subscription",health:"auth",health_label:"可用（通过 API）",pct:27,usable:true};
        const gemini = {adapter:"gemini",account_type:"subscription",advertised:false};
        data["pool/summary"] = {public_total:1,public_online:1,public_usable:1};
        data.workers = {workers:[{id:"w",host:"desk",num:3,status:"online",heartbeat_age_s:1,adapters:["codex","claude_code"],gemini_owner:true,
            usage:[{adapter:"codex",account_type:"subscription",health:"ok",pct:96,usable:true}, claude, gemini],
            onboard:{blocked:[{item:"claude_code",status:"needs_login",code:"LOGIN_MISSING"}]}}]};
        const free = FREE;
        data.slots = {projects:[],total:10,running:0,slot_available:free,machines:[{host:"desk",num:3,online:true,machine:{},slot_available:free,
            groups:[{adapter:"claude_code",slots:5,running:0,usable:true,installed:true,cells:cells(5)},
                    {adapter:"codex",slots:5,running:0,usable:true,installed:true,cells:cells(5)}]}]};
    """
    open_overview(page, machine.replace("FREE", "5"), "zh")
    need, row = page.locator("#ovNeed .ovNeedItem"), page.locator("#ovMachines .ovMach")
    expect(need).to_have_count(1)
    expect(need).to_contain_text("Claude")
    expect(need.locator(".bDot")).to_have_class("bDot amb")
    expect(row).to_contain_text("正常")
    expect(row).not_to_contain_text("异常")
    expect(row.locator(".ovBalance")).to_contain_text("Claude 登录失效")
    expect(row.locator(".ovBalance")).not_to_contain_text("27%")
    expect(row).not_to_contain_text("Gemini")             # nobody switched it on
    expect(page.locator("#ovCapacity")).to_contain_text("全部正常")


def test_the_account_of_an_offline_terminal_is_not_available(page):
    """2026-12-26, samplesite: its only terminal was offline, and the list said 「Claude 订阅账号 可用」."""
    page.set_default_timeout(30_000)
    machine = """
        data["pool/summary"] = {public_total:1,public_online:0,public_usable:0};
        data.workers = {workers:[{id:"w",host:"desk",num:1,status:"offline",heartbeat_age_s:90000,adapters:["codex","claude_code"],
            usage:[{adapter:"codex",account_type:"subscription",health:"ok",pct:0,stop_label:"额度用尽"},
                   {adapter:"claude_code",account_type:"subscription",health:"ok",usable:true}]}]};
        data.slots = {projects:[],total:0,running:0,slot_available:0,machines:[{host:"desk",num:1,online:false,machine:{},slot_available:0,groups:[]}]};
    """
    open_overview(page, machine, "zh")
    rows = page.locator("#ovTerminals .ovRow")
    expect(rows).to_have_count(2)
    for n, name in enumerate(("GPT", "Claude")):
        expect(rows.nth(n)).to_contain_text(name + " 订阅账号")
        expect(rows.nth(n).locator(".ovDot")).to_have_text("终端离线")
        expect(rows.nth(n).locator(".ovDot")).to_have_class("ovDot off")


def test_overview_usage_loading_and_failure(page):
    page.set_default_timeout(30_000)
    open_overview(page, """
        data["stats/usage"] = {projects:[{gpt:999}],daily:{"2026-12-25":999}};
        hold["stats/usage"] = true;
        fail["stats/usage"] = 503;
    """, "zh")
    for selector in ("#ovTokens", "#ovChart", "#ovRanking"):
        expect(page.locator(selector)).to_have_text("加载中…")
    page.evaluate('release("stats/usage")')
    for selector in ("#ovTokens", "#ovChart", "#ovRanking"):
        expect(page.locator(selector)).to_have_text("加载失败")
    expect(page.locator("#ovTrend")).to_be_empty()


def test_external_api_is_visible_even_below_top_five(page):
    page.set_default_timeout(30_000)
    open_overview(page, """
        data["stats/usage"] = {
          daily:{"2026-12-23":0,"2026-12-24":80,"2026-12-25":70}, assist_today:10,
          api_daily:{"2026-12-23":7,"2026-12-24":11,"2026-12-25":5},
          api_keys:[{name:"客服系统",tokens:5}],
          today_projects:Array.from({length:7},(_,i)=>({project:"p"+i,tokens:10})),
          today_members:[{name:"林晓",tokens:70}]
        };
    """, "zh")
    expect(page.locator("#ovTokens")).to_have_text("75")
    expect(page.locator("#ovTrend")).to_have_text("昨日 91 · 近 7 天 173")
    expect(page.locator("#ovChart tbody td")).to_have_text(["7", "91", "75"])
    expect(page.locator("#ovUsage")).to_have_attribute("title", "任务 60 Token · 对外 API 5 Token · 前台助手 10 Token")
    expect(page.locator("#ovRanking")).to_contain_text("对外 API5其他20")
    page.click('#ovBy button[value="member"]')
    expect(page.locator(".ovRank")).to_have_text(["林晓70", "对外 API · 客服系统5"])


def test_overview_gemini_requires_a_successful_call(page):
    page.set_default_timeout(30_000)
    for status, label in [("unverified", "未验证"), ("disabled", "不可用"), ("verified", "可用")]:
        open_overview(page, """
            data.workers = {workers:[{id:"w",host:"desk",num:1,status:"online",heartbeat_age_s:1,
                adapters:["gemini"],gemini_setup:true,usage:[{adapter:"gemini",account_type:"subscription",
                usable:true,health:"ok",pct:80,call_status:"STATE"}]}]};
        """.replace("STATE", status), "zh")
        expect(page.locator("#ovTerminals .ovDot")).to_have_text(label)

    open_overview(page, """
        data.workers = {workers:["ok","unverified"].map((status, i) => ({
            id:"w"+i, host:"desk", num:1, status:"online", heartbeat_age_s:1, adapters:[], usage:[],
            account_checks:{gemini:{status, worker_id:"w"+i, adapter:"gemini", mine:false}}
        }))};
    """, "zh")
    expect(page.locator("#ovTerminals .ovDot")).to_have_text("1/2 可用")


def test_admin_overview_includes_other_registrants_gemini_balance(page):
    page.set_default_timeout(30_000)
    open_overview(page, """
        data.workers = {workers:[{id:"w", host:"desk", num:1, status:"online", heartbeat_age_s:1,
            adapters:["codex"], usage:[], account_checks:{gemini:{status:"ok", worker_id:"w",
            adapter:"gemini", mine:false, enabled:true, connected:true, quota:{pct:65}}}}]};
    """, "zh")
    dot = page.locator("#ovTerminals .ovDot")
    expect(dot).to_have_text("可用")
    expect(dot).to_have_attribute("title", "平均剩余额度 65%")
