"""Exercise the dashboard against an isolated scheduler, including unassigned workers."""
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Error, expect, sync_playwright

from test_case_48_project_display_name import create, login, runtime  # noqa: F401


def launch_chrome(pw, **options):
    """Use real Chrome. A launch failure with the browser installed is a test failure."""
    try:
        return pw.chromium.launch(channel="chrome", **options)
    except Error as exc:
        if "distribution 'chrome' is not found" in str(exc) or "Executable doesn't exist" in str(exc):
            pytest.skip("Desktop Google Chrome is not installed for Playwright")
        raise


@pytest.fixture(scope="module")
def chrome():
    with sync_playwright() as pw:
        browser = launch_chrome(pw)
        try:
            yield browser
        finally:
            browser.close()


def route(c, headers):
    def respond(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "testserver":
            return route.abort()
        if url.path.endswith("/events"):        # a stream without an end: the test client would wait for it for ever
            return route.fulfill(status=200, body="", content_type="text/event-stream")
        response = c.request(req.method, url.path + "?" + url.query, content=req.post_data_buffer,
                             headers={**headers, "Content-Type": "application/json"})
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers.get("content-type", "text/plain"))
    return respond


def pick_project(page, label):
    """The project selector is shared by the sidebar and the task view."""
    if page.locator(".wbDrawer.on").count():
        page.locator(".wbDrawer.on [data-close]").click()
    select = page.locator("#projSel")
    value = select.locator("option", has_text=label).first.get_attribute("value")
    select.evaluate("(s,v) => { s.value = v; s.dispatchEvent(new Event('change')) }", value)
    expect(select).to_have_value(value)


def test_layout(runtime, monkeypatch):
    s, c = runtime
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "test-worker")
    auth = login(s, c, "admin", [])
    member = login(s, c, "member", ["default"])
    create(c, "studio")
    create(c, "empty")
    s.db.run("UPDATE projects SET reserved_slots=10 WHERE name='default'")
    keys = {}
    for name in ("Coordinator", "副Coordinator1", "multiagent"):
        key = c.post("/v1/clients", headers=auth, json=dict(
            name=name, owner_email="admin@example.org", client="program", project="default")).json()
        keys[name] = {"Authorization": "Bearer " + key["key"]}
        assert c.get("/v1/me", headers=keys[name]).is_success
    for project, prompt in [("studio", "整理素材清单"), ("default", "核对直播日程"), ("default", "生成本周直播回顾")]:
        assert c.post("/v1/tasks", headers=auth, json=dict(project=project, prompt=prompt)).is_success
    # Sent by a 接入方 the admin owns; older rows carry no submitter_email, only the key.
    sent = c.post("/v1/tasks", headers=keys["Coordinator"], json=dict(project="default", prompt="Coordinator回报直播数据"))
    assert sent.is_success, sent.text
    s.db.run("UPDATE tasks SET submitter_email=NULL WHERE id=?", sent.json()["id"])
    # Newer tickets of another project fill the global newest 20.
    for n in range(1, 22):
        assert c.post("/v1/tasks", headers=auth, json=dict(project="studio", prompt=f"素材批次 {n}")).is_success
    assert c.post("/v1/tasks", headers=member, json=dict(project="default", prompt="成员自己的单")).is_success
    assert c.post("/w/register", headers={"Authorization": "Bearer test-worker"}, json=dict(host="desk.local", name="w", adapters=["codex"])).is_success
    s.db.run("INSERT OR REPLACE INTO machines(host,num) VALUES('desk.local',7)")

    mine = c.get("/v1/tasks", headers=auth, params=dict(member="admin@example.org", project="default", limit=20)).json()
    assert [t["title"] for t in mine["tasks"]] == ["Coordinator回报直播数据", "生成本周直播回顾", "核对直播日程"]
    assert c.get("/v1/tasks", headers=member, params=dict(member="admin@example.org")).status_code == 403
    assert [t["title"] for t in c.get("/v1/tasks", headers=member, params=dict(
        member="member@example.org")).json()["tasks"]] == ["成员自己的单"]
    bench = c.get("/v1/me/workbench", headers=auth).json()
    assert not bench["machines"] and [m["host"] for m in bench["pool_machines"]] == ["desk.local"]
    assert c.get("/v1/me/workbench", headers=member).json()["pool_machines"] is None

    with sync_playwright() as pw:
        browser = launch_chrome(pw)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", route(c, auth))
        page.add_init_script("localStorage.setItem('ar_project','default')")
        page.goto("http://testserver/admin#workbench")
        orders = page.locator("#bPanel .activityRow .title")
        expect(orders).to_have_count(8)
        expect(orders.first).to_have_text("素材批次 21")
        dashboard = page.locator('.page[data-page="workbench"]')
        expect(dashboard.locator("#wbProjDrawer > .wbDrawerBody > section#wbProject")).to_have_count(1)
        expect(dashboard.locator("#wbClientsDrawer > .wbDrawerBody > section#wbClients")).to_have_count(1)
        expect(page.locator("#wbTotals strong")).to_have_count(4)
        expect(page.locator("#wbSetup")).to_be_hidden()
        expect(page.locator("#wbConnected")).to_contain_text("Coordinator")
        expect(page.locator("#wbNumbers b").first).to_have_text("已配置 10，当前可用 5")   # 10 reserved, 5 slots online
        expect(page.locator("#wbProject #wbRules")).to_have_count(1)
        page.click("#wbMenuBtn")
        page.click("#wbProjBtn")   # 项目设置 drawer
        segments = page.locator("#wbPrefs .seg")
        expect(segments).to_have_count(2)
        for segment in segments.all():
            expect(segment).to_be_visible()
            # Only connected executors are offered. Both rows fill their available width.
            sizes = segment.locator("button").evaluate_all(
                "els => els.map(e => [e.offsetWidth, e.offsetHeight, getComputedStyle(e).borderRadius])")
            assert sizes and all(abs(w - sizes[0][0]) <= 1 and [h, radius] == [28, "6px"]
                                 for w, h, radius in sizes)
            assert segment.evaluate("""e => Math.abs(e.getBoundingClientRect().right -
                e.lastElementChild.getBoundingClientRect().right - parseFloat(getComputedStyle(e).paddingRight)) <= 1""")
        page.locator("#wbPrefs button[value=custom]").click()
        expect(page.locator("#wbPrefs input[type=checkbox]")).to_have_count(3)
        expect(page.locator("#wbExtras textarea")).to_have_count(4)
        expect(page.locator("#wbExtras")).not_to_contain_text("ck_")
        expect(page.locator('#wbExtras span[title^="ck_"]')).to_have_count(3)
        expect(page.locator("#wbExtras")).to_contain_text("副Coordinator1")
        pick_project(page, "studio")
        expect(page.locator("#wbProjectTitle")).to_contain_text("studio")
        expect(orders).to_have_count(8)
        pick_project(page, "empty")
        expect(orders).to_have_count(8)  # activity spans all of this member's projects
        pick_project(page, "全部项目")
        page.click("#wbMenuBtn")
        page.click("#wbProjBtn")
        expect(page.locator("#wbSettingsProject")).to_be_visible()
        expect(page.locator("#wbDeleteRow")).to_be_hidden()
        expect(page.locator("#wbPrefs")).to_be_hidden()

        # 我的机器: no hostname to type; an admin owning no machine sees the whole pool.
        hosts = page.locator("#wbHosts")
        expect(page.locator("#wbClients input")).to_have_count(0)
        expect(hosts).to_contain_text("7#")
        expect(hosts).to_contain_text("在线 · 运行中 0")
        expect(hosts.locator("a[href='#devices']")).to_have_text("查看终端池")
        expect(hosts).not_to_contain_text("添加算力终端")
        s.db.run("UPDATE workers SET status='offline' WHERE host='desk.local'")
        page.reload()
        expect(hosts).to_contain_text("离线")
        expect(hosts).not_to_contain_text("添加算力终端")
        s.db.run("UPDATE workers SET owner_email='admin@example.org' WHERE host='desk.local'")
        page.reload()
        expect(hosts).to_contain_text("7#")
        expect(hosts.locator("a[href='#devices']")).to_have_count(0)
        assert not errors

        # A member with no machine of their own: an entry to add this computer, nothing to type.
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", route(c, member))
        page.add_init_script("localStorage.setItem('ar_project','default')")
        page.goto("http://testserver/admin#workbench")
        expect(page.locator("#bPanel .activityRow .title")).to_have_text(["成员自己的单"])
        hosts = page.locator("#wbHosts")
        expect(hosts).to_contain_text("暂无所属终端")
        expect(hosts).not_to_contain_text("7#")
        expect(page.locator("#wbClients input")).to_have_count(0)
        page.click("#wbClientsBtn")   # 接入工具 drawer
        hosts.get_by_role("button", name="接入工具").click()   # a member connects a tool here
        expect(page.locator("#wbJoinHere .wbTabs button").first).to_be_visible()   # tools at once
        assert not errors
        browser.close()
