"""概览「项目」表的今日 Token 是每个可见项目各自的数（一次不限项目的 /v1/stats/usage?days=7&overview=true，
服务端按账号限项目），KPI「今日 Token」仍是所选项目；加载中 / 加载失败 / 无记录 / 实报 0 分开显示，
切项目时迟到的旧答复不覆盖新项目。"""
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401


def put_tokens(s, project, adapter, tokens, n):
    s.db.run("""INSERT INTO task_tokens(task_id,part,project,day,host,adapter,account,tokens,orders)
                VALUES(?,?,?,?,?,?,?,?,1)""", f"t_{project}_{n}", 0, project, s.now()[:10], "h", adapter, "sub", tokens)

    s.db.run("""INSERT INTO project_token_days VALUES(?,?,?)
                ON CONFLICT(project,day) DO UPDATE SET tokens=tokens+excluded.tokens""", project, s.now()[:10], tokens or 0)


def seed(s, c):
    for name in ("multiagent", "zeroproj", "quiet", "nullproj", "secret"):
        assert create(c, name)["name"] == name
    put_tokens(s, "default", "claude_code", 2_100_000_000, 1)        # Example Project 2.1B
    put_tokens(s, "multiagent", "claude_code", 3_000_000, 1)
    put_tokens(s, "multiagent", "codex", 400_000, 2)                 # 3.4M
    put_tokens(s, "zeroproj", "codex", 0, 1)                         # reported zero
    put_tokens(s, "nullproj", "claude_code", None, 1)                # finished, nothing reported
    put_tokens(s, "secret", "claude_code", 5_500, 1)
    s.db.run("UPDATE projects SET reserved_slots=1 WHERE name='multiagent'")


def row(page, name):
    return page.locator(f'#ovProjects .ovProj[data-project="{name}"] .tn.muted')


def kpi_tokens(page):
    return page.locator("#ovTokens")


def test_server_scope(runtime):
    s, c = runtime
    seed(s, c)
    member = login(s, c, "member", ["multiagent", "zeroproj"])
    names = {p["project"] for p in c.get("/v1/stats/usage?days=1", headers=member).json()["projects"]}
    assert names == {"multiagent", "zeroproj"}                       # never the other projects
    assert c.get("/v1/stats/usage?days=1&project=secret", headers=member).status_code == 403
    names = {p["project"] for p in c.get("/v1/stats/usage?days=1", headers=ADMIN).json()["projects"]}
    assert {"default", "multiagent", "zeroproj", "nullproj", "secret"} == names


def test_overview_project_tokens(runtime):
    s, c = runtime
    seed(s, c)
    s.db.run("""INSERT INTO openai_usage_daily VALUES(?, 'k', 'm', 'api', 'codex',
                1, 1000000000, 0, 0, 0, NULL, NULL)""", s.now()[:10])
    admin = login(s, c, "admin", [])
    member = login(s, c, "member", ["multiagent", "zeroproj"])
    expect.set_options(timeout=30_000)
    try:
        browse(c, admin, member)
    finally:
        expect.set_options(timeout=5_000)


def browse(c, admin, member):
    usage_urls, held, member_channels = [], [], []
    mode = {"fail_all": False, "hold": None}

    def handler(auth):
        def respond(route):
            req = route.request
            url = urlsplit(req.url)
            if url.hostname != "testserver":
                return route.abort()
            if url.path == "/v1/model-channels" and auth == member:
                member_channels.append(url.path)
            if url.path == "/v1/stats/usage" and "overview=true" in url.query.split("&"):
                usage_urls.append(url.query)
                project = parse_qs(url.query).get("project", [None])[0]
                if mode["fail_all"] and project is None:
                    return route.fulfill(status=500, body="boom", content_type="text/plain")
                if mode["hold"] and project == mode["hold"]:
                    held.append((route, auth, url))
                    return None
            fulfill(route, auth, url)
        return respond

    def fulfill(route, auth, url, body=None):
        r = c.request(route.request.method, url.path + "?" + url.query, content=route.request.post_data_buffer,
                      headers={**auth, "Content-Type": "application/json"})
        route.fulfill(status=r.status_code, body=body if body is not None else r.content,
                      content_type=r.headers.get("content-type", "text/plain"))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        errors = []

        def open_page(auth, project):
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", handler(auth))
            page.add_init_script(f"localStorage.setItem('ar_project',{project!r})")
            page.goto("http://testserver/admin#overview")
            return page

        # ---- admin on Example Project: every row has its own number, the KPI stays on Example Project
        page = open_page(admin, "default")
        expect(row(page, "multiagent")).to_have_text("3.4M")
        expect(row(page, "default")).to_have_text("2.1B")
        expect(row(page, "zeroproj")).to_have_text("0")               # reported zero
        expect(row(page, "nullproj")).to_have_text("—")           # finished, nothing reported
        expect(row(page, "quiet")).to_have_text("—")              # no record today
        expect(row(page, "secret")).to_have_text("5500")
        expect(page.locator('#ovProjects .ovProj[data-project="multiagent"] .run')).to_have_attribute("title", "在用 0 · 预留工位 1")   # slots, not tokens
        expect(kpi_tokens(page)).to_have_text("2.1B")
        expect(page.locator("#ovRanking")).not_to_contain_text("对外 API")
        # one scoped + one unscoped request, never one per project
        assert set(usage_urls) <= {"days=7&overview=true", "days=7&overview=true&project=default"}, usage_urls
        assert "days=7&overview=true" in usage_urls and "days=7&overview=true&project=default" in usage_urls
        page.close()

        # ---- no project chosen: one request answers both
        usage_urls.clear()
        page = open_page(admin, "")
        expect(row(page, "multiagent")).to_have_text("3.4M")
        expect(kpi_tokens(page)).to_have_text("3.1B")
        expect(page.locator("#ovRanking")).to_contain_text("对外 API")
        assert set(usage_urls) == {"days=7&overview=true"}, usage_urls
        page.close()

        # The actual member session gets its two projects and never requests admin-only channels.
        page = open_page(member, "multiagent")
        expect(page.locator("#ovBoard")).to_be_visible()
        expect(page.locator("#ovChannels")).to_be_hidden()
        expect(page.locator("#ovChannels .ovRow")).to_have_count(0)
        expect(page.locator("#ovCost")).to_be_hidden()
        assert not member_channels
        expect(row(page, "zeroproj")).to_have_text("0")
        expect(row(page, "multiagent")).to_have_text("3.4M")
        expect(page.locator('#ovProjects .ovProj[data-project="secret"]')).to_have_count(0)
        expect(page.locator('#ovProjects .ovProj[data-project="default"]')).to_have_count(0)
        expect(kpi_tokens(page)).to_have_text("3.4M")
        page.close()

        # ---- the unscoped request fails: 加载失败 in the table, the project KPI unaffected
        mode["fail_all"] = True
        page = open_page(admin, "default")
        expect(row(page, "multiagent")).to_have_text("加载失败")
        expect(row(page, "quiet")).to_have_text("加载失败")
        expect(kpi_tokens(page)).to_have_text("2.1B")
        page.close()
        mode["fail_all"] = False

        # ---- loading, then switching project while the old answer is still on its way
        mode["hold"] = "default"
        page = open_page(admin, "default")
        expect(page.locator("#ovProjects .ovProj")).not_to_have_count(0)
        expect(row(page, "multiagent")).to_have_text("加载中")
        expect(kpi_tokens(page)).to_have_text("加载中…")
        page.wait_for_function("document.querySelector('#projSel option[value=\"multiagent\"]')")
        page.evaluate("""() => { const s = document.querySelector('#projSel'); s.value = 'multiagent';
                                 s.dispatchEvent(new Event('change')); }""")
        expect(kpi_tokens(page)).to_have_text("3.4M")
        expect(row(page, "default")).to_have_text("2.1B")
        expect(row(page, "multiagent")).to_have_text("3.4M")
        mode["hold"] = None
        assert held
        for route, auth, url in held:   # the late Example Project answer, made obviously wrong
            fulfill(route, auth, url, body=b'{"today_projects":[{"project":"default","tokens":7}],"daily":{"2026-12-25":7}}')
        page.wait_for_timeout(1500)
        expect(kpi_tokens(page)).to_have_text("3.4M")
        expect(row(page, "default")).to_have_text("2.1B")
        page.close()
        assert not errors, errors
        browser.close()
