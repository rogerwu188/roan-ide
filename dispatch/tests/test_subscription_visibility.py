"""The account shown on a terminal is distinct from the viewer's own trial allowance."""
import json

import pytest
from playwright.sync_api import expect

from server import page_marks
from test_admin_members_browser import PAGE, browser, open_page, page  # noqa: F401
from test_pool1_terminals import worker
from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401


@pytest.mark.parametrize("trial", [False, True])
def test_filtered_worker_usage(runtime, trial):
    s, c = runtime
    headers = login(s, c, "member", ["default"])
    if trial:
        email = "member@example.org"
        s.db.run("INSERT INTO trial_grants VALUES(?,?,?,?,NULL)", "demo", email, s.member_instance(email), s.now())
        create(c, "demo", headers)
    cases = {"ok": 73, "quota": 0, "auth": None, "error": None}
    for health, pct in cases.items():
        host = "studio-" + health
        worker(s, host, host)
        for adapter in ("codex", "claude_code"):
            s.db.run("""INSERT INTO adapter_usage(host,adapter,account_auto,health,health_at,auto_pct,auto_at,
                        auto_detail,auto_reset,account_raw,account_note)
                        VALUES(?,?,'subscription',?,?,?,?,?,?,?,?)""",
                     host, adapter, health, s.now(), pct, s.now() if pct is not None else None,
                     json.dumps({"5h": {"remaining": pct}}) if pct is not None else None,
                     s.now(300) if pct is not None else None, "secret-login@example.invalid", "private-account")
    workers = c.get("/v1/workers", headers=ADMIN).json()["workers"]
    admin = next(w["usage"] for w in workers if w["host"] == "studio-ok")
    assert len(admin) == 2 and all(u["pct"] == 73 and u["account_raw"] and u["windows"] for u in admin)
    for path in ("/v1/workers", "/v1/slots"):
        result = c.get(path, headers=headers)
        assert result.is_success, result.text
        for private in ('"pct"', '"windows"', '"reset"', '"account_raw"', '"account_note"',
                        "secret-login@example.invalid", "private-account", "73%"):
            assert private not in result.text
        if path == "/v1/workers":
            by_host = {w["host"]: w["usage"] for w in result.json()["workers"]}
            for health in cases:
                usage = by_host["studio-" + health]
                assert {u["adapter"] for u in usage} == {"codex", "claude_code"}
                assert all(u["health"] == health for u in usage)
                assert all(("account_label" not in u) == trial for u in usage)
                assert all(set(u) <= set(s.OWNER_USAGE_FIELDS) for u in usage)
                if health == "ok":
                    assert all(u["usable"] and not u["blocked"] for u in usage)
                if health in ("auth", "quota"):
                    assert all(u["blocked"] for u in usage)


BOOT = "  (async () => {  // boot:"
HOOK = """  window.subTest = {poolMachines, poolAccount, cellFor, usageBlock, subscriptionState,
    subscriptionQuota, aiTeamStatus, poolQuota, poolSpace, poolRest, machinePanel, readProblem};
"""
SETUP = """
    const admin = role === "admin";
    if (!admin) data.me = {...people[1],via:"session"};
    if (role === "trial") {
        data.me.mirror_plan = true;
        data["me/quota"] = {enabled:true,unlimited:false,price_basis:"official",limit_usd:"40.00",used_usd:"12.50",
            remaining_usd:"27.50",state:"ok",waiting_tasks:0,counted_from:"2027-01-01T01:02:03Z",
            trial_expires_at:"2099-01-15T08:00:00Z",by_vendor:[],days:[]};
    }
    const ago = mins => new Date(Date.now() - mins * 60000).toISOString();
    const probes = [
        [{health:"ok",usable:true}, {pct:73}],
        [{health:"quota",blocked:true,recovery_label:"5 小时额度已满，恢复时间未知"}, {pct:0}],
        [{health:"auth",blocked:true}, {}],
        [{health:"error",usable:false}, {health_reason:"读取超时",auto:{at:ago(12)}}],
        [{health:"ok",usable:true}, {reported_at:ago(1)}]
    ];
    const adapters = ["codex", "claude_code"];
    const names = ["云杉", "青竹", "银杏", "白桦", "雪松"];
    data.workers.workers = probes.map(([state,detail],i) => ({
        id:"w" + i, host:"studio-" + i, num:i+1, status:"online", heartbeat_age_s:1, adapters,
        machine:{title:names[i],pool_state:"public",...(admin ? {mem_avail_mb:8192,disk_free_mb:40960} : {})},
        usage:adapters.map(adapter => ({adapter,account_type:"subscription",usable:false,blocked:false,...state,
            ...(admin ? {...detail,account_raw:"hidden@example.invalid"} : {})}))
    }));
    data["stats/usage"] = {daily:{"2027-01-01":125},assist_today:5};
    data["pool/summary"] = {public_total:5,public_online:5,public_usable:2};
    data.slots = {projects:[],total:10,running:0,slot_available:4,
        machines:data.workers.workers.map(({host,num,machine,usage}) => ({host,num,machine,online:true,
            slot_total:2,slot_running:0,slot_available:usage[0].usable ? 2 : 0,
            groups:usage.map(u => ({adapter:u.adapter,installed:true,slots:1,running:0,usable:u.usable,
                stop_label:u.usable ? "" : u.health === "quota" ? "额度已用完" : u.health === "auth" ? "登录失效" : "环境检查失败",
                cells:[{state:u.usable ? "idle" : "na"}]}))}))};
"""


def show(page, role):
    html = PAGE if role != "trial" else page_marks.page(PAGE, page_marks.MIRROR).replace("__IS_MIRROR__", "1")
    open_page(page, f'const role = "{role}";' + SETUP, html.replace(BOOT, HOOK + BOOT), "overview")
    expect(page.locator("#ovMachines .ovMach")).to_have_count(5, timeout=20000)


@pytest.mark.parametrize("role", ["admin", "member", "trial"])
def test_subscription_visibility(page, role):
    show(page, role)
    table = page.locator("#ovMachines")
    admin = role == "admin"
    expected = ["剩余 73%", "额度已满", "登录失效", "暂时读不到额度", "额度读取中"] if admin else [
        "可用", "额度已用完", "未登录", "暂不可用", "可用"]
    assert table.locator(".ovRoom").count() == (6 if admin else 0)
    for i, label in enumerate(expected):
        row = table.locator(f'[data-host="studio-{i}"] .ovBalance')
        for name in ("GPT", "Claude"):
            expect(row).to_contain_text(name + " " + ("剩余 0%" if admin and i == 1 else label))
        if admin and i == 1:
            assert "5 小时额度已满" in row.locator("small").first.get_attribute("title")
        if admin and i in (3, 4):
            tip = row.locator("small").first.get_attribute("title")
            assert "原因" in tip
            assert ("上次读取" in tip and "UTC" in tip and "读取超时" in tip) if i == 3 else "暂无额度读取记录" in tip
    assert "额度未知" not in table.inner_text()
    assert ("对外 API" in page.locator("#ovUsage").get_attribute("title")) == admin
    assert table.evaluate("e => e.scrollWidth <= e.clientWidth")
    details = page.evaluate("""() => {
        const t = subTest;
        return t.poolMachines(data.workers.workers, data.slots).map(r => {
            const u = r.w.usage[0];
            const dialog = t.aiTeamStatus({workers:r.ws,online:r.online},u.adapter);
            return [t.poolAccount(r,u.adapter).label, t.cellFor(u,null,r.w).outerHTML,
                t.usageBlock(u,r.w).outerHTML, dialog];
        });
    }""")
    markup = table.inner_html()
    for i, (pool, cell, detail, dialog) in enumerate(details):
        assert expected[i] in pool and expected[i] in cell
        if not admin:
            assert expected[i] in detail and expected[i] == dialog["label"]
            assert not dialog["detail"]
            for hidden in ("%", "hidden@example.invalid", "未知"):
                assert hidden not in markup + pool + cell + detail
    if admin:
        result = page.evaluate("""() => {
            const t = subTest, u = {adapter:'codex',health:'ok'}, w = {id:'clock'};
            const now = Date.now;
            try {
                let time = now();
                Date.now = () => time;
                const first = t.subscriptionQuota(u,w);
                time += 600001;
                const delayed = t.subscriptionQuota({...u,reported_at:new Date(time).toISOString()},w);
                const ok = t.subscriptionQuota({...u,pct:81},w);
                return [first.label, delayed.label, ok.pct, t.subscriptionQuota(u,w).label];
            } finally { Date.now = now; }
        }""")
        assert result == ["额度读取中", "暂时读不到额度", 81, "额度读取中"]
    else:
        hidden = page.evaluate("""() => {
            const t = subTest, r = t.poolMachines(data.workers.workers, data.slots)[0];
            return [t.poolQuota(r).textContent, t.poolSpace(r, new Set()).textContent,
                t.poolRest(r).querySelector(".poolResources") === null,
                t.machinePanel(r.m, false).textContent, t.readProblem({status:403,code:"ADMIN_ONLY"}),
                t.readProblem({status:403,code:"PROJECT_FORBIDDEN"}), t.readProblem({status:503},"retry")];
        }""")
        assert hidden[:3] == ["仅管理员可见", "空间仅管理员可见", True]
        assert not any(k in hidden[3] for k in ("可用内存", "剩余磁盘"))
        assert hidden[4:] == ["仅管理员可见", "没有权限", "retry"]
        states = page.evaluate("""() => [
            {health:"quota",recovery_label:"5 小时额度已满，18:20 UTC 恢复，通过 test-channel"},
            {health:"ok",blocked:true,usable:true}, {health:"auth",unused:true},
            {health:"missing",blocked:true,usable:false}, {health:"timeout",usable:true},
            {health:"ok",usable:true,pct:73,account_raw:"secret"}
        ].map(u=>subTest.subscriptionState(u).label)""")
        assert states == ["额度已用完，18:20 UTC 恢复", "额度已用完", "未登录", "暂不可用", "可用", "可用"]


def test_member_usage_denial_is_not_a_load_failure(page):
    open_page(page, """
        data.me = {...people[1],via:"session"};
        fail["stats/usage"] = 403;
        fail["stats/usage/reconciliation"] = 403;
        data["stats/usage/reconciliation"] = {error_code:"ADMIN_ONLY"};
    """, view="overview")
    expect(page.locator("#ovTokens")).to_have_text("没有权限", timeout=20000)
    page.evaluate("location.hash='usage'")
    expect(page.locator("#usageReport")).to_contain_text("仅管理员可见", timeout=20000)
    expect(page.locator("#usageReport")).not_to_contain_text("加载失败")
