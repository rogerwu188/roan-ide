"""what belongs to a member (their 称呼, their own computer's 接入, their 接入方 dispatch rules) is set
by that member only; an admin may look, not act for them. Temporary SQLite, synthetic sessions, no network."""
from pathlib import Path
import shutil
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from pool_helpers import join_public_worker
from page_source import chinese

KEY = "std64-local-test"
ADMIN_KEY = {"Authorization": "Bearer " + KEY}
LOCAL = {"Host": "127.0.0.1:8787"}
HTML = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text())
WB = "/v1/me/workbench"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", KEY)
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "")
    from server import app as s
    db = s.DB(str(tmp_path / "test.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    c = TestClient(s.app)
    auth = {}
    for role, projects in (("admin", None), ("owner", ["default"]), ("member", ["default"]), ("other", ["default"])):
        email = role + "@example.org"
        body = dict(email=email, role="member" if role == "other" else role, invite=False, name="Set By Admin")
        if projects:
            body["projects"] = projects
        r = c.post("/v1/members", headers=ADMIN_KEY, json=body)
        assert r.status_code == 201, r.text
        db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
               s.token_hash(role), s.project(), email, s.now(3600))
        auth[role] = {"Cookie": s.SESSION_COOKIE + "=" + role, "X-AR-Session": "1"}
    try:
        yield s, c, auth
    finally:
        c.close()
        if s.db is not db:
            s.db.conn.close()
        db.conn.close()


def err(r):
    return r.status_code, (r.json().get("error_code") if r.status_code >= 400 else None)


def stored_name(s, email):
    return s.db.one("SELECT name FROM members WHERE project=? AND email=?", s.project(), email)["name"]


# ---- 1. 称呼

def test_invites_ignore_name(runtime):
    s, c, h = runtime
    for email in ("admin", "owner", "member"):
        assert stored_name(s, email + "@example.org") is None   # the fixture sent name="Set By Admin"
    members = {m["email"]: m["name"] for m in c.get("/v1/members", headers=h["admin"]).json()["members"]}
    assert members["member@example.org"] == "member"             # not set: the part before @
    join_public_worker(c, h["admin"])   # inviting needs a machine in the public pool
    r = c.post("/v1/invitations", headers=h["admin"], json=dict(email="new@example.org", name="Admin Picked",
                                                                 invite=False, projects=["default"]))
    assert r.status_code == 201, r.text
    token = r.json()["invite_url"].split("#invite=")[1]
    joined = c.post("/v1/auth/accept-invite", json={"token": token})
    assert joined.status_code == 200 and joined.json()["name"] == "new"
    assert stored_name(s, "new@example.org") is None
    c.cookies.clear()


def test_profile_is_set_by_the_member(runtime):
    s, c, h = runtime
    wb = c.get(WB, headers=h["member"]).json()
    assert (wb["name"], wb["name_set"]) == ("member", False)
    for bad in ("", "   ", "字" * 41):
        assert err(c.post("/v1/me/profile", headers=h["member"], json={"name": bad})) == (400, "BAD_NAME"), bad
    assert c.post("/v1/me/profile", headers=h["member"], json={"name": "字" * 40}).is_success
    r = c.post("/v1/me/profile", headers=h["member"], json={"name": "  Jane <b>  "})
    assert r.status_code == 200 and r.json() == {"email": "member@example.org", "name": "Jane b", "name_set": True}
    assert stored_name(s, "member@example.org") == "Jane b"
    assert c.get("/v1/me", headers=h["member"]).json()["name"] == "Jane b"
    wb = c.get(WB, headers=h["member"]).json()
    assert (wb["name"], wb["name_set"]) == ("Jane b", True)
    # the admin sees it in the member's workbench, read only
    assert c.get(WB, headers=h["admin"], params={"email": "member@example.org"}).json()["name"] == "Jane b"
    # shown in the dispatch records
    task = c.post("/v1/tasks", headers=h["member"], json=dict(project="default", prompt="hello")).json()
    assert task["submitter"] == "Jane b"
    # only a signed-in member, for themselves
    assert c.post("/v1/me/profile", json={"name": "x"}).status_code == 401
    assert err(c.post("/v1/me/profile", headers=ADMIN_KEY, json={"name": "x"})) == (403, "SESSION_REQUIRED")
    key = c.post("/v1/me/agent-key", headers=h["member"], json={}).json()["key"]
    personal = {"Authorization": "Bearer " + key}
    assert err(c.post("/v1/me/profile", headers=personal, json={"name": "x"})) == (403, "SESSION_REQUIRED")
    assert stored_name(s, "member@example.org") == "Jane b"


def test_admin_cannot_rename_others(runtime):
    s, c, h = runtime
    path = "/v1/members/member@example.org"
    for who in (h["admin"], ADMIN_KEY):
        assert err(c.patch(path, headers=who, json={"name": "Renamed"})) == (403, "NAME_SELF_ONLY")
    # refused as a whole: the role in the same request is not applied either
    assert err(c.patch(path, headers=h["admin"], json={"role": "owner", "projects": ["default"], "name": "X"})) \
        == (403, "NAME_SELF_ONLY")
    assert s.db.one("SELECT role FROM members WHERE email='member@example.org'")["role"] == "member"
    assert stored_name(s, "member@example.org") is None
    # an existing 称呼 is kept; role and projects stay the admin's to change; an unchanged name is ignored
    s.db.run("UPDATE members SET name='Old Name' WHERE email='member@example.org'")
    r = c.patch(path, headers=h["admin"], json={"role": "owner", "projects": ["default"], "name": "Old Name"})
    assert r.status_code == 200 and r.json()["name"] == "Old Name" and r.json()["role"] == "owner"
    assert c.patch(path, headers=h["admin"], json={"projects": ["default"]}).json()["name"] == "Old Name"
    assert stored_name(s, "member@example.org") == "Old Name"
    # an admin's own 称呼 through the old route still works (it is their own row)
    assert c.patch("/v1/members/admin@example.org", headers=h["admin"], json={"name": "Boss"}).json()["name"] == "Boss"


# ---- 2. 接入方: an admin issues no 下单方 for a member's computer

def test_admin_cannot_issue_member_computer(runtime):
    s, c, h = runtime
    # an 接入方 issued earlier for the member stays as it is
    row, old_key = s.issue_client_key("old desk", "submitter", "desktop", None, "admin@example.org",
                                      project="default", owner_email="owner@example.org")
    for who in (h["admin"], ADMIN_KEY):
        body = dict(name="desk", owner_email="owner@example.org", project="default")
        assert err(c.post("/v1/clients", headers=who, json=body | {"client": "desktop"})) == (403, "CONNECTOR_SELF_ONLY")
        assert err(c.post("/v1/connect", headers=who | LOCAL, json=body | {"client_type": "claude_desktop"})) \
            == (403, "CONNECTOR_SELF_ONLY")
    # nobody issues one for a colleague either
    assert err(c.post("/v1/clients", headers=h["owner"], json=dict(
        name="desk", owner_email="member@example.org", project="default"))) == (403, "CONNECTOR_SELF_ONLY")
    assert not s.db.one("SELECT 1 FROM client_keys WHERE name='desk'")
    assert not s.db.one("SELECT 1 FROM connect_codes WHERE name='desk'")
    # what stays for the admin: 程序 REST keys and 员工 (inbox) keys, which belong to the company
    rest = c.post("/v1/clients", headers=h["admin"], json=dict(name="billing", client="program", project="default"))
    assert rest.status_code == 201 and rest.json()["owner_email"] is None and rest.json()["kind"] == "submitter"
    staff = c.post("/v1/clients", headers=h["admin"], json=dict(name="review", kind="session", project="default"))
    assert staff.status_code == 201 and staff.json()["kind"] == "session"
    staff_cmd = c.post("/v1/connect", headers=h["admin"] | LOCAL,
                       json=dict(name="desk-staff", kind="session", client_type="codex", project="default"))
    assert staff_cmd.status_code == 201, staff_cmd.text
    # the member connects their own computer (and the admin their own)
    own = c.post("/v1/connect", headers=h["owner"] | LOCAL, json=dict(
        name="my desk", owner_email="owner@example.org", project="default", client_type="codex"))
    assert own.status_code == 201, own.text
    assert c.post("/v1/clients", headers=h["admin"], json=dict(
        name="admin desk", owner_email="admin@example.org", project="default")).status_code == 201
    assert c.post("/v1/me/agent-key", headers=h["member"], json={}).status_code == 201
    # the earlier key: untouched and still working
    assert c.get("/v1/me", headers={"Authorization": "Bearer " + old_key}).status_code == 200
    listed = {k["id"]: k for k in c.get("/v1/clients", headers=h["admin"]).json()["clients"]}
    assert listed[row["id"]]["owner_email"] == "owner@example.org" and listed[row["id"]]["status"] == "active"


# ---- 3. 补充规则

def test_dispatch_rules_ownership(runtime):
    s, c, h = runtime
    rule = {"dispatch_extra": "视频剪辑留本机"}
    member_row, member_key = s.issue_client_key("member desk", "submitter", "desktop", None, "member@example.org",
                                                project="default", owner_email="member@example.org")
    company_row, _ = s.issue_client_key("company program", "submitter", "program", None, "admin@example.org",
                                        project="default")
    path = "/v1/projects/default/clients/{}/dispatch-extra"
    # only the key's owner: the member in their workbench, or the key itself
    for who in (h["admin"], ADMIN_KEY, h["owner"], h["other"]):
        assert c.put(path.format(member_row["id"]), headers=who, json=rule).status_code == 403
    assert c.put(path.format(member_row["id"]), headers=h["member"], json=rule).is_success
    assert c.put(path.format(member_row["id"]), headers={"Authorization": "Bearer " + member_key},
                 json=rule).is_success
    # an admin may look (the member's workbench), not change
    seen = c.get(WB, headers=h["admin"], params={"email": "member@example.org"}).json()["dispatch_clients"]
    assert {k["id"]: k["dispatch_extra"] for k in seen}[member_row["id"]] == rule["dispatch_extra"]
    # the agent key's per-project rules: the same
    agent = c.post("/v1/me/agent-key", headers=h["member"], json={}).json()["key"]
    agent_id = s.db.one("SELECT id FROM client_keys WHERE client_type='agent' AND revoked_at IS NULL")["id"]
    assert c.put(path.format(agent_id), headers=h["admin"], json=rule).status_code == 403
    assert c.put(path.format(agent_id), headers={"Authorization": "Bearer " + agent}, json=rule).is_success
    # a company key (no owner) is the admin's
    assert c.put(path.format(company_row["id"]), headers=h["admin"], json=rule).is_success
    assert c.put(path.format(company_row["id"]), headers=h["member"], json=rule).status_code == 403
    # 项目级规则: an admin or the project's 负责人, not a plain member
    prefs = "/v1/projects/default/prefs"
    assert c.patch(prefs, headers=h["admin"], json=rule).is_success
    assert c.patch(prefs, headers=h["owner"], json=rule).is_success
    assert c.patch(prefs, headers=h["member"], json=rule).status_code == 403
    assert c.post("/v1/projects", headers=h["member"], json={"name": "mine"}).status_code == 201
    assert c.patch("/v1/projects/mine/prefs", headers=h["member"], json=rule).is_success   # they created it
    assert c.patch("/v1/projects/mine/prefs", headers=h["other"], json=rule).status_code == 403


# ---- the page

def test_page_text():
    form = HTML[HTML.index('<form class="madd" id="mAdd"'):HTML.index("</form>", HTML.index('id="mAdd"'))]
    assert 'id="mName"' not in HTML and "称呼" not in form
    for field in ('id="mEmail"', 'id="mRole"', "共享项目（可选）", 'id="mInvite"', "发送邀请邮件"):
        assert field in form
    assert '<button class="primary" type="submit">邀请成员</button>' in form
    assert form.index('id="mEmail"') < form.index('>邀请成员</button>')
    setup = HTML[HTML.index('<details id="cSetup">'):HTML.index("</form>", HTML.index('id="cAdd"'))]
    assert "程序可提交任务，收件人仅可查收消息和回执。" in HTML
    assert "个人电脑请在「接入工具」中接入。" in setup and 'data-tip="client"' in HTML
    assert "所属成员" not in setup and "请先选实际使用人" not in HTML and "cOwner" not in HTML
    assert '<option value="submitter">程序 REST</option><option value="session">收件人</option>' in setup
    assert "添加接入方" in setup and "添加这台电脑" not in setup   # the entry stays (named for what it adds)
    for text in ("显示名称", "/v1/me/profile", "仅限本人操作", "跳过", "编辑",
                 'readonly && row.id ? " · 只读" : ""', 'textarea").title = row.id ? ONLY_SELF()', 'id="wbOnlySelf"'):
        assert text in HTML, text


def route(c, headers):
    def respond(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "testserver":
            return route.abort()
        response = c.request(req.method, url.path + "?" + url.query, content=req.post_data_buffer,
                             headers={**headers, "Content-Type": "application/json"})
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers.get("content-type", "text/plain"))
    return respond


def test_browser(runtime):
    sync_api = pytest.importorskip("playwright.sync_api")
    if not shutil.which("google-chrome") and not shutil.which("chrome"):
        pytest.skip("needs Chrome")
    expect = sync_api.expect
    s, c, h = runtime
    me = h["member"]
    assert c.post("/v1/projects", headers=me, json={"name": "studio"}).status_code == 201
    assert c.patch("/v1/projects/studio/prefs", headers=me, json={"dispatch_mode": "custom"}).is_success
    row, _ = s.issue_client_key("member desk", "submitter", "desktop", None, "member@example.org",
                                project="studio", owner_email="member@example.org")
    assert c.put(f"/v1/projects/studio/clients/{row['id']}/dispatch-extra", headers=me,
                 json={"dispatch_extra": "成员自己的规则"}).is_success
    with sync_api.sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        errors = []

        def open_page(headers, hash_):
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", route(c, headers))
            page.add_init_script("localStorage.setItem('ar_project','studio')")
            page.goto("http://testserver/admin#" + hash_)
            return page

        # the admin: first visit asks for a 称呼 in one line; it can be skipped and set later
        page = open_page(h["admin"], "workbench")
        expect(page.locator("#wbCallText")).to_have_text("设置显示名称")
        page.click("#wbCallSkip")
        expect(page.locator("#wbCallText")).to_have_text("显示名称：admin（默认使用邮箱前缀）")
        expect(page.locator("#wbCallName")).to_be_hidden()
        page.click("#wbClientsBtn")   # once answered, the 称呼 line is in 接入工具
        page.click("#wbCallEdit")
        page.fill("#wbCallName", "Boss")
        page.click("#wbCallSave")
        expect(page.locator("#wbCallText")).to_have_text("显示名称：Boss")
        assert stored_name(s, "admin@example.org") == "Boss"
        expect(page.locator("#wbOnlySelf")).to_be_hidden()
        page.keyboard.press("Escape")

        # someone else's workbench: look only
        page.select_option("#wbMember", "member@example.org")
        expect(page.locator("#wbCallText")).to_have_text("显示名称：member（默认使用邮箱前缀）")
        expect(page.locator("#wbCallEdit")).to_be_disabled()
        expect(page.locator("#wbCallEdit")).to_have_attribute("title", "仅限本人操作")
        expect(page.locator("#wbCallName")).to_be_hidden()
        # Another member's tools cannot be opened. The menu explains the same restriction.
        expect(page.locator("#wbClientsBtn")).to_be_hidden()
        page.click("#wbMenuBtn")
        expect(page.locator("#wbToolsOpen")).to_be_hidden()
        expect(page.locator("#wbKey")).to_be_visible()
        expect(page.locator("#wbKey")).to_have_attribute("aria-disabled", "true")
        expect(page.locator("#wbKey")).to_have_attribute("title", "仅本人可管理个人密钥。")
        page.locator("#wbKey").press("Enter")
        warning = page.locator("#keyPop .kpNote.warn")
        expect(warning).to_be_visible()
        expect(warning).to_have_text("仅本人可管理个人密钥。")
        expect(page.locator("#keyPop .kpKey")).to_have_count(0)
        page.keyboard.press("Escape")
        expect(page.locator("#wbClientsDrawer")).to_be_hidden()
        expect(page.locator("#wbOnlySelf")).to_have_js_property("hidden", False)
        expect(page.locator("#wbOnlySelf")).to_have_text("仅限本人生成密钥和接入工具。")
        expect(page.locator("#wbJoin")).to_be_hidden()
        expect(page.locator("#wbSetup")).to_be_hidden()
        page.click("#wbMenuBtn")
        page.click("#wbProjBtn")
        rule = page.locator("#wbExtras textarea[aria-label*='接入方']")
        expect(rule).to_be_visible()
        expect(rule).to_have_value("成员自己的规则")
        expect(rule).to_have_js_property("readOnly", True)
        expect(page.locator("#wbExtras")).to_contain_text(" · 只读")
        expect(rule).to_have_attribute("title", "仅限本人操作")

        # 成员与接入: the invite has no 称呼; 添加这台电脑 has no 所属成员
        page.goto("http://testserver/admin#members")
        expect(page.locator("#mAdd input:not([type=checkbox]):visible")).to_have_id("mEmail")
        expect(page.locator("#mAdd #mName")).to_have_count(0)
        expect(page.locator("#mAdd")).not_to_contain_text("称呼")
        page.locator("#cSetup").evaluate("d => { d.open = true; }")
        page.locator('#clientsCard [data-tip="client"]').click()
        expect(page.locator("#tip")).to_contain_text("程序可提交任务，收件人仅可查收消息和回执。")
        page.keyboard.press("Escape")
        expect(page.locator("#cSetup [aria-label=所属成员]")).to_have_count(0)
        expect(page.locator("#cType")).to_be_hidden()   # 程序 REST: nothing to choose
        page.fill("#cName", "billing")
        page.select_option("#cNewProject", "studio")
        page.locator("#cAdd button[type=submit]").click()
        expect(page.locator("#cKeyBox")).to_be_visible()
        made = s.db.one("SELECT * FROM client_keys WHERE name='billing'")
        assert (made["owner_email"], made["client"], made["kind"], made["project"]) == (None, "program", "submitter", "studio")
        page.select_option("#cKind", "session")
        expect(page.locator("#cType")).to_be_visible()
        expect(page.locator("#cNewProject")).to_be_hidden()

        # the member: their own rule is editable; they edit their 称呼 from the header
        assert c.post("/v1/tasks", headers=me, json=dict(project="studio", prompt="hello")).is_success
        page = open_page(me, "workbench")
        expect(page.locator("#accountButton .roleTag")).to_have_text("成员")
        page.click("#memberName")
        expect(page.locator("#accountInfo")).to_contain_text("studio")
        page.click("#accountInfo button")
        page.fill("#nameInput", "Jane")
        page.press("#nameInput", "Enter")
        expect(page.locator("#memberName")).to_have_text("Jane")
        own_rule = page.locator("#wbExtras textarea[aria-label*='已连接的工具']")
        expect(own_rule).to_have_value("成员自己的规则")
        expect(own_rule).to_have_js_property("readOnly", False)
        expect(page.locator("#wbOnlySelf")).to_be_hidden()
        assert stored_name(s, "member@example.org") == "Jane"
        assert not errors, errors
        browser.close()
