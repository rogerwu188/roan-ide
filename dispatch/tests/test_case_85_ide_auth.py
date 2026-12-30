"""ROAN IDE 网页授权 (/connect/ide -> one-time 授权码 -> /v1/connect/ide/exchange)."""
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401

LOCAL = {"Host": "127.0.0.1:8787"}
STATE = "s-Abc_123.xyz~"
AUTHZ = "/v1/connect/ide/authorize"
EXCHANGE = "/v1/connect/ide/exchange"


def authorize(c, web, redirect="roan://auth", state=STATE):
    r = c.post(AUTHZ, headers=web, json={"state": state, "redirect": redirect})
    assert r.status_code == 200, r.text
    return r.json()


def exchange(c, code):
    return c.post(EXCHANGE, headers=LOCAL, json={"code": code})


@pytest.mark.parametrize("redirect", [
    "https://evil.example", "roan://evil", "roan://auth.evil", "roan://auth/x", "ROAN://auth", "javascript:alert(1)",
    "//evil.example", "http://localhost:8080/cb", "http://127.0.0.1/cb", "http://127.0.0.1:0/cb",
    "http://127.0.0.1:99999/cb", "http://127.0.0.1.evil.example:80/cb", "http://u@127.0.0.1:80/cb",
    "http://127.0.0.1:80@evil.example/cb", "https://127.0.0.1:8080/cb", "http://127.0.0.1:8080/cb#x",
    "http://127.0.0.1:8080", "http://127.0.0.1:8080/c b", "", None])
def test_redirect_whitelist(runtime, redirect):
    s, c = runtime
    web = login(s, c, "member", ["default"])
    params = {"state": STATE} | ({"redirect": redirect} if redirect is not None else {})
    page = c.get("/connect/ide", params=params, headers=web, follow_redirects=False)
    assert page.status_code == 400 and "授权回调地址未获许可。" in page.text
    assert c.post(AUTHZ, headers=web, json={"state": STATE, "redirect": redirect or ""}).json()["error_code"] == "BAD_REDIRECT"
    assert not s.db.one("SELECT 1 FROM connect_codes")


def test_page_and_state(runtime):
    s, c = runtime
    q = {"state": STATE, "redirect": "roan://auth"}
    out = c.get("/connect/ide", params=q, follow_redirects=False)   # signed out: sign in, then back here
    assert out.status_code == 303 and out.headers["location"].startswith("/admin?next=%2Fconnect%2Fide%3F")
    web = login(s, c, "member", ["default"])
    page = c.get("/connect/ide", params=q, headers=web)
    assert page.status_code == 200 and "member@example.org" in page.text and "授权" in page.text
    for bad in ("short", "a" * 257, "has space!", ""):
        assert c.get("/connect/ide", params=q | {"state": bad}, headers=web).status_code == 400
        assert c.post(AUTHZ, headers=web, json={"state": bad, "redirect": "roan://auth"}).status_code == 400
    assert c.post(AUTHZ, headers={"Cookie": web["Cookie"]}, json=q).status_code == 403   # CSRF header required
    for redirect in ("roan://auth", "http://127.0.0.1:53682/callback?x=1"):
        r = authorize(c, web, redirect)
        u = urlsplit(r["redirect_url"])
        assert r["redirect_url"].startswith(redirect) and r["expires_in"] == 300
        assert parse_qs(u.query)["state"] == [STATE] and parse_qs(u.query)["code"] == [r["code"]]


def test_code_once_and_expiry(runtime, capsys):
    s, c = runtime
    web = login(s, c, "member", ["default"])
    code = authorize(c, web)["code"]
    assert code.startswith("eci_") and code not in str(s.db.all("SELECT * FROM connect_codes"))
    assert c.post("/v1/connect/claim", json={"code": code}).status_code == 401   # not a connect.sh code
    first = exchange(c, code)
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    assert exchange(c, code).json()["error_code"] == "IDE_CODE_USED"
    late = authorize(c, web)["code"]
    s.db.run("UPDATE connect_codes SET expires_at=? WHERE used_at IS NULL", s.now(-1))
    assert exchange(c, late).json()["error_code"] == "IDE_CODE_EXPIRED"
    assert exchange(c, "eci_nope").json()["error_code"] == "IDE_CODE_INVALID"
    # a connect.sh code is not an IDE 授权码
    cmd = c.post("/v1/connect", headers=ADMIN | LOCAL, json={"name": "box", "client_type": "codex"}).json()
    assert exchange(c, cmd["code"]).status_code == 401
    audit = s.db.all("SELECT email,action FROM ide_auth_audit ORDER BY id")
    assert [a["action"] for a in audit] == ["authorize", "exchange", "exchange_refused_used", "authorize",
                                            "exchange_refused_expired"]
    assert {a["email"] for a in audit} == {"member@example.org"}
    logged = capsys.readouterr().out + str(s.db.all("SELECT * FROM ide_auth_audit"))
    assert code not in logged and late not in logged and first.json()["key"] not in logged


def test_exchange_keeps_existing_key(runtime):
    s, c = runtime
    web = login(s, c, "member", ["default"])
    me = lambda key: c.get("/v1/projects", headers={"Authorization": "Bearer " + key})  # noqa: E731
    # no 个人接入密钥 yet: the exchange makes it
    first = exchange(c, authorize(c, web)["code"]).json()
    assert first["email"] == "member@example.org" and first["base_url"] == "http://127.0.0.1:8787"
    own = c.get("/v1/me/agent-key", headers=web).json()
    assert own["prefix"] == first["key"][:14] and own["labelled"] == []
    # it has one now: a second authorization adds a labelled key and leaves the first alone
    second = exchange(c, authorize(c, web)["code"]).json()
    assert second["key"] != first["key"]
    assert me(first["key"]).status_code == 200 and me(second["key"]).status_code == 200
    own = c.get("/v1/me/agent-key", headers=web).json()
    assert own["prefix"] == first["key"][:14] and len(own["labelled"]) == 1
    label = own["labelled"][0]
    assert label["label"].startswith("ROAN IDE · ") and label["prefix"] == second["key"][:14]
    row = s.db.one("SELECT client_type,owner_email,project FROM client_keys WHERE id=?", label["id"])
    assert row == {"client_type": "agent", "owner_email": "member@example.org", "project": None}
    # resetting the 个人接入密钥 replaces only it; the IDE key is revoked on its own
    reset = c.post("/v1/me/agent-key", headers=web, json={"reset": True}).json()
    assert me(first["key"]).status_code == 401 and me(reset["key"]).status_code == 200
    assert me(second["key"]).status_code == 200
    assert c.delete("/v1/me/agent-keys/" + label["id"], headers=web).json() == {"ok": True}
    assert me(second["key"]).status_code == 401
    assert c.get("/v1/me/agent-key", headers=web).json()["labelled"] == []
    assert first["key"] not in str(s.db.all("SELECT * FROM client_keys"))


def test_ide_creates_full_access_projects(runtime):
    s, c = runtime
    web = login(s, c, "member", ["default"])
    key = exchange(c, authorize(c, web)["code"]).json()["key"]
    headers = {"Authorization": "Bearer " + key}
    for body in ({"name": "ide"}, {"name": "ide-old", "trusted": False}):
        made = c.post("/v1/projects", headers=headers, json=body)
        assert made.status_code == 201 and made.json()["access_mode"] == "full"
        assert not made.json()["trust_pending"]
        assert s.project_get(body["name"])["creator_email"] == "member@example.org"


def test_index_upgrade(runtime, tmp_path):
    """A database from before an earlier change (one agent key per member, no label) takes labelled keys after the upgrade."""
    s, _ = runtime
    path = str(tmp_path / "old.db")
    db = s.DB(path)
    db.run("DROP INDEX agent_active")
    db.run("""CREATE UNIQUE INDEX agent_active ON client_keys(owner_email)
              WHERE client_type='agent' AND revoked_at IS NULL""")
    db.conn.close()
    db = s.DB(path)
    try:
        assert "client_label" in db.one("SELECT sql FROM sqlite_master WHERE name='agent_active'")["sql"]
    finally:
        db.conn.close()


@pytest.mark.skipif(not os.getenv("STD85_SHOTS"), reason="set STD85_SHOTS to regenerate design screenshots")
def test_screenshots(runtime):
    """docs/design/std85: the workbench with its 个人密钥 popover, and /connect/ide (synthetic email only)."""
    from playwright.sync_api import expect, sync_playwright

    s, c = runtime
    out = Path(os.environ["STD85_SHOTS"])
    out.mkdir(parents=True, exist_ok=True)
    # an admin (the view that used to have no way to its own key); a member with one IDE authorization
    for email, name, role in (("admin@example.com", "示例管理员", "admin"), ("dev@example.com", "示例成员", "member")):
        r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, name=name, role=role, invite=False,
                                                           projects=["default"]))
        assert r.status_code == 201, r.text
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("shot"), s.project(), "admin@example.com", s.now(3600))
    web = {"Cookie": s.SESSION_COOKIE + "=shot", "X-AR-Session": "1"}
    for _ in range(2):
        assert exchange(c, authorize(c, web)["code"]).status_code == 200
    base = "http://127.0.0.1:8787"

    def serve(route):
        req = route.request
        headers = {k: v for k, v in req.headers.items() if k.lower() not in ("host", "content-length")}
        resp = c.request(req.method, req.url[len(base):], headers=headers | LOCAL, content=req.post_data_buffer,
                         follow_redirects=False)
        route.fulfill(status=resp.status_code, headers=dict(resp.headers), body=resp.content)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        ctx.add_cookies([{"name": s.SESSION_COOKIE, "value": "shot", "url": base}])
        ctx.route(base + "/**", serve)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base + "/connect/ide?state=demo-state-123&redirect=roan%3A%2F%2Fauth")
        page.wait_for_selector("#allow")
        page.screenshot(path=out / "connect-ide-1440.png")
        page.click("#allow")   # roan:// is not handled in a headless browser: the page stays on 已授权
        page.wait_for_selector("#done", state="visible")
        page.screenshot(path=out / "connect-ide-done-1440.png")
        page.close()
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base + "/admin#workbench")
        # the key lives in 接入工具 (its 个人接入密钥 row and the ROAN IDE 网页授权 list)
        expect(page.locator("#wbTotals strong")).to_have_count(4)
        page.click("#wbMenuBtn")
        page.click("#wbToolsOpen")
        page.wait_for_selector("#wbJoinHere .wbIdeAuth .wbIdeAuthRow")
        page.locator("#wbJoinHere .wbFieldRow").filter(has_text="个人接入密钥").get_by_role("button", name="重置", exact=True).click()
        page.click("#askYes")
        page.wait_for_selector("#wbJoinHere .wbFieldRow output.fresh")
        page.evaluate("document.querySelector('#wbJoinHere .wbFieldRow output.fresh').textContent = 'ark_c_' + 'x'.repeat(43)")
        assert page.evaluate("document.documentElement.scrollWidth") == 1440
        page.screenshot(path=out / "workbench-key-1440.png")
        page.keyboard.press("Escape")
        page.select_option("#wbMember", "dev@example.com")
        expect(page.locator("#wbTotals strong")).to_have_count(4)
        page.click("#wbMenuBtn")
        expect(page.locator("#wbToolsOpen")).to_be_hidden()
        expect(page.locator("#wbClientsBtn")).to_be_hidden()
        expect(page.locator("#wbKey")).to_be_visible()
        expect(page.locator("#wbKey")).to_have_attribute("aria-disabled", "true")
        expect(page.locator("#wbKey")).to_have_attribute("title", "仅本人可管理个人密钥。")
        page.locator("#wbKey").press("Enter")
        warning = page.locator("#keyPop .kpNote.warn")
        expect(warning).to_be_visible()
        expect(warning).to_have_text("仅本人可管理个人密钥。")
        expect(page.locator("#keyPop .kpKey")).to_have_count(0)
        expect(page.locator("#wbClientsDrawer")).to_be_hidden()
        page.screenshot(path=out / "workbench-key-other-1440.png")
        browser.close()
    assert not errors


def test_admin_ide_key_uses_every_project(runtime):
    # 2026-12-17: an admin's IDE key said "你还没有可用项目" (the agent-key path only looked at member projects).
    s, c = runtime
    for name in ("alpha", "beta"):
        assert c.post("/v1/projects", headers=ADMIN, json={"name": name}).status_code in (200, 201)
    web = login(s, c, "admin", [])
    key = exchange(c, authorize(c, web)["code"]).json()["key"]
    bearer = {"Authorization": "Bearer " + key}
    u = s.bearer_user(key)
    assert {"alpha", "beta"} <= set(u["connector_projects"])
    r = c.post("/v1/tasks", headers=bearer, json={"prompt": "x"})        # several projects, none named
    assert r.status_code == 400 and r.json()["error_code"] == "CLIENT_PROJECT_UNSET"
    assert "你还没有可用项目" not in r.json()["error_msg"]
    r = c.post("/v1/tasks", headers=bearer, json={"prompt": "x", "project": "beta"})
    assert r.status_code in (200, 201), r.text


def test_case_90_ide_authorized_flag(runtime):
    """/v1/me and /v1/me/agent-key tell the page whether this member ever signed ROAN IDE in (网页授权);
    false until then (a 个人接入密钥 made on the page does not count), and still true after the IDE key is revoked."""
    s, c = runtime
    web = login(s, c, "member", ["default"])
    flag = lambda: (c.get("/v1/me", headers=web).json()["ide_authorized"],  # noqa: E731
                    c.get("/v1/me/agent-key", headers=web).json()["ide_authorized"])
    assert flag() == (False, False)
    assert c.post("/v1/me/agent-key", headers=web, json={}).status_code in (200, 201)   # connect.sh's key, not the IDE
    authorize(c, web)                                                          # asked, never exchanged
    assert flag() == (False, False)
    exchange(c, authorize(c, web)["code"])
    assert flag() == (True, True)
    label = c.get("/v1/me/agent-key", headers=web).json()["labelled"][0]
    assert c.delete("/v1/me/agent-keys/" + label["id"], headers=web).json() == {"ok": True}
    assert flag() == (True, True)
    other = login(s, c, "admin", [])
    assert c.get("/v1/me", headers=other).json()["ide_authorized"] is False
