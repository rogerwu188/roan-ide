"""an earlier change, against a throwaway scheduler (temp DB, made-up hosts and keys; nothing real is read).

an unnamed default is called Example Project on the main site that already had data (AGENT_RUNTIME_PUBLIC_HOST
agents.roan.example.com, or not set; test_new_site.py) and 默认项目 on every mirror and new site. Never decided from
a request's Host; nothing is written to a mirror's database; a name someone gave a project always wins, and an older mirror project explicitly
called 默认项目 keeps its orders.

「创建项目」 beside 「项目 选择项目」 in the workbench dispatch box (the old dialog and POST /v1/projects),
for an admin and a member, with and without projects, at 1280x590 and 390x844."""
import re

import pytest
from playwright.sync_api import expect, sync_playwright

from site_origin import upgrade_existing
from test_case_48_project_display_name import ADMIN, create, login, rename, runtime  # noqa: F401
from test_workbench_layout import route

MIRROR = "samplesite.roan.example.com"


def site(monkeypatch, host):
    if host is None:
        monkeypatch.delenv("AGENT_RUNTIME_PUBLIC_HOST", raising=False)
    else:
        monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", host)


def default_of(c, headers=ADMIN):
    r = c.get("/v1/projects", headers=headers)
    assert r.is_success, r.text
    return next(p for p in r.json()["projects"] if p["name"] == "default"), r.json()["default_label"]


# ---- the server

@pytest.mark.parametrize("host", [None, "", "agents.roan.example.com", " Agents.roan.example.com "])
def test_main_site_keeps_roan_live(runtime, monkeypatch, host):
    s, c = runtime
    site(monkeypatch, host)
    upgrade_existing(s)
    default, label = default_of(c)
    assert default["display_name"] == label == "Example Project" and s.project_label("default") == "Example Project"
    assert s.project_key("Example Project") == "default"
    assert create(c, "studio")["display_name"] is None
    r = c.post("/v1/projects", headers=ADMIN, json={"name": "Example Project"})
    assert r.status_code == 409 and r.json()["error_code"] == "PROJECT_EXISTS"
    # the main site never treated 默认项目 as default: a project of that name is still possible there
    made = create(c, "默认项目")
    assert made["display_name"] == "默认项目" and s.project_key("默认项目") == made["name"]
    assert default_of(c)[0]["display_name"] == "Example Project"
    assert 'content="Example Project"' in c.get("/admin").text


@pytest.mark.parametrize("host", [MIRROR, "blue.roan.example.com", "alpha.agents.roan.example.com"])
def test_mirror_shows_default_project(runtime, monkeypatch, host):
    s, c = runtime
    site(monkeypatch, host)
    default, label = default_of(c)
    assert default["display_name"] == label == "默认项目" and s.project_label("default") == "默认项目"
    # both the new label and the one a mirror showed before still reach default, and neither can be taken
    assert s.project_key("默认项目") == s.project_key("Example Project") == "default"
    for name in ("默认项目", "Example Project", " 默认项目 "):
        r = c.post("/v1/projects", headers=ADMIN, json={"name": name})
        assert r.status_code == 409 and r.json()["error_code"] == "PROJECT_EXISTS", name
    other = create(c, "studio")
    for name in ("默认项目", "Example Project"):
        assert rename(c, other["name"], name).status_code == 409
    t = c.post("/v1/tasks", headers=ADMIN, json={"project": "默认项目", "prompt": "hello"})
    assert t.is_success and t.json()["project"] == "default"
    # an order routed by the old label (scripts written while a mirror said Example Project) still lands in default
    t = c.post("/v1/tasks", headers=ADMIN, json={"project": "Example Project", "prompt": "hello"})
    assert t.is_success and t.json()["project"] == "default"
    # the stored row is untouched: the label is not written anywhere
    assert s.db.one("SELECT display_name FROM projects WHERE name='default'")["display_name"] is None
    page = c.get("/admin").text
    assert 'content="默认项目"' in page and "__DEFAULT_PROJECT_LABEL__" not in page


def test_host_header_is_not_trusted(runtime, monkeypatch):
    s, c = runtime
    site(monkeypatch, MIRROR)
    for host in ("agents.roan.example.com", MIRROR, "evil.example"):
        assert c.get("/v1/projects", headers={**ADMIN, "Host": host}).json()["default_label"] == "默认项目"
        assert 'content="默认项目"' in c.get("/admin", headers={"Host": host}).text
    site(monkeypatch, "agents.roan.example.com")
    upgrade_existing(s)
    for host in (MIRROR, "evil.example"):
        assert c.get("/v1/projects", headers={**ADMIN, "Host": host}).json()["default_label"] == "Example Project"
        assert 'content="Example Project"' in c.get("/admin", headers={"Host": host}).text


def test_named_default_wins_everywhere(runtime, monkeypatch):
    s, c = runtime
    for host in (MIRROR, "agents.roan.example.com"):
        site(monkeypatch, host)
        assert rename(c, "default", "直播间").is_success
        assert default_of(c)[0]["display_name"] == "直播间" and s.project_label("default") == "直播间"
        assert s.project_key("直播间") == "default"
        assert rename(c, "default", "Example Project").is_success   # the main site's name, set on purpose, stays
        assert default_of(c)[0]["display_name"] == "Example Project"
        s.db.run("UPDATE projects SET display_name=NULL WHERE name='default'")
    # once named, the built-in labels are free on a mirror
    site(monkeypatch, MIRROR)
    assert rename(c, "default", "直播间").is_success
    made = create(c, "默认项目")
    assert s.project_key("默认项目") == made["name"] and s.project_key("直播间") == "default"


def test_mirror_history_with_same_name(runtime, monkeypatch):
    """A mirror project explicitly called 默认项目 (possible while the mirror still said Example Project) keeps it."""
    s, c = runtime
    site(monkeypatch, "agents.roan.example.com")
    upgrade_existing(s)
    s.db.run("UPDATE projects SET display_name=NULL WHERE name='default'")
    old = create(c, "默认项目")   # what an old mirror could do: default was shown as Example Project there
    site(monkeypatch, MIRROR)
    assert s.project_key("默认项目") == old["name"]
    t = c.post("/v1/tasks", headers=ADMIN, json={"project": "默认项目", "prompt": "old route"})
    assert t.is_success and t.json()["project"] == old["name"]
    names = {p["name"]: p["display_name"] for p in c.get("/v1/projects", headers=ADMIN).json()["projects"]}
    assert names[old["name"]] == "默认项目" and names["default"] == "默认项目（default）"
    assert len(set(names.values())) == len(names)   # never two projects that look the same
    assert s.project_key("Example Project") == "default"
    # archive the old one: default is plain 默认项目 again, and the old one cannot come back under the same name
    assert c.post(f"/v1/tasks/{t.json()['id']}/cancel", headers=ADMIN).is_success
    assert c.post(f"/v1/projects/{old['name']}/archive", headers=ADMIN).is_success
    assert default_of(c)[0]["display_name"] == "默认项目" and s.project_key("默认项目") == "default"
    r = c.post(f"/v1/projects/{old['name']}/restore", headers=ADMIN)
    assert r.status_code == 409 and r.json()["error_code"] == "PROJECT_EXISTS"


def test_storage_workbench_and_messages(runtime, monkeypatch):
    s, c = runtime
    site(monkeypatch, MIRROR)
    member = login(s, c, "member", ["default"])
    rows = c.get("/v1/storage", headers=ADMIN).json()["projects"]
    zero = next(r for r in rows if r["project"] == "default")
    assert zero["bytes"] == 0 and zero["display_name"] == "默认项目"
    bench = c.get("/v1/me/workbench", headers=member).json()
    assert [p["display_name"] for p in bench["projects"]] == ["默认项目"]
    assert "默认项目" in s.disk_message("desk", 1024, ["default"], False)[0]
    site(monkeypatch, None)
    upgrade_existing(s)
    assert c.get("/v1/storage", headers=ADMIN).json()["projects"][0]["display_name"] == "Example Project"
    assert "Example Project" in s.disk_message("desk", 1024, ["default"], False)[0]


# ---- an earlier change + the page

DESKTOP, PHONE = {"width": 1280, "height": 590}, {"width": 390, "height": 844}


def open_page(pw, c, auth, viewport, project=""):
    browser = pw.chromium.launch(channel="chrome")
    page = browser.new_page(viewport=viewport)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", route(c, auth))
    if project:
        page.add_init_script(f"localStorage.setItem('ar_project', {project!r})")
    page.goto("http://testserver/admin#workbench")
    expect(page.locator("#wbTotals")).to_be_visible()
    return browser, page, errors


def no_overflow(page):
    assert page.evaluate("document.documentElement.scrollWidth") <= page.viewport_size["width"]


def create_flow(page, c, auth, name, taken):
    before = page.locator("#projSel").input_value()
    page.click("#wbMenuBtn")
    page.click("#bProjNew")
    expect(page.locator("#wbCreateDlg")).to_be_visible()
    page.click("#wbCancel")
    expect(page.locator("#projSel")).to_have_value(before)
    page.click("#wbMenuBtn")
    page.click("#bProjNew")
    page.fill("#wbName", taken)
    page.click("#wbCreate button[type=submit]")
    # the notice names the project; someone already in it is told so (with 打开该项目)
    expect(page.locator("#wbCreateError")).to_contain_text(re.compile(r"已有同名项目「.+」|已加入项目「.+」"))
    expect(page.locator("#wbCreateDlg")).to_be_visible()
    page.fill("#wbName", name)
    page.click("#wbCreate button[type=submit]")
    expect(page.locator("#wbCreateDlg")).to_be_hidden()
    key = next(p["name"] for p in c.get("/v1/projects", headers=auth).json()["projects"] if p["display_name"] == name)
    expect(page.locator("#projSel")).to_have_value(key)
    expect(page.locator("#projSel option[value='%s']" % key)).to_have_text(name)
    return key


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE])
@pytest.mark.parametrize("role", ["admin", "member"])
def test_creates_from_more(runtime, monkeypatch, viewport, role):
    s, c = runtime
    site(monkeypatch, MIRROR)
    auth = login(s, c, role, ["default"])
    create(c, "已有项目", auth)
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, viewport)
        try:
            key = create_flow(page, c, auth, "新建的项目", "已有项目")
            no_overflow(page)
            page.reload()
            expect(page.locator("#projSel")).to_have_value(key)
            assert not errors
        finally:
            browser.close()


def test_member_at_project_limit_recovers(runtime, monkeypatch):
    s, c = runtime
    site(monkeypatch, MIRROR)
    member = login(s, c, "member", [])
    assert c.put("/v1/settings/projects", headers=ADMIN, json={"project_limit": 1}).is_success
    only = create(c, "唯一项目", member)
    t = c.post("/v1/tasks", headers=member, json={"project": only["name"], "prompt": "第一张单"})
    assert t.is_success and c.post(f"/v1/tasks/{t.json()['id']}/cancel", headers=member).is_success
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, member, DESKTOP)
        try:
            page.click("#wbMenuBtn")
            page.click("#bProjNew")
            page.fill("#wbName", "第二个")
            page.click("#wbCreate button[type=submit]")
            expect(page.locator("#wbCreateError")).to_contain_text("每人最多创建 1 个")
            page.click("#wbCancel")
            assert s.db.one("SELECT COUNT(*) n FROM projects WHERE creator_email='member@example.org'")["n"] == 1
            # a failure on the way (network) is shown in the dialog too, and the next try works
            assert c.put("/v1/settings/projects", headers=ADMIN, json={"project_limit": 5}).is_success
            page.click("#wbMenuBtn")
            page.click("#bProjNew")
            page.fill("#wbName", "第二个")
            page.route("**/v1/projects", lambda r: r.abort() if r.request.method == "POST" else r.fallback())
            page.click("#wbCreate button[type=submit]")
            expect(page.locator("#wbCreateError")).not_to_be_empty()
            expect(page.locator("#wbCreateDlg")).to_be_visible()
            page.unroute("**/v1/projects")
            page.click("#wbCreate button[type=submit]")
            expect(page.locator("#wbCreateDlg")).to_be_hidden()
            expect(page.locator("#projSel option:checked")).to_have_text("第二个")
            assert not errors, errors
        finally:
            browser.close()


def test_no_create_on_someone_elses_board_or_bound_key(runtime, monkeypatch):
    s, c = runtime
    site(monkeypatch, MIRROR)
    auth = login(s, c, "admin", [])
    login(s, c, "member", ["default"])
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, auth, DESKTOP)
        try:
            for email, own in (("admin@example.org", True), ("member@example.org", False), ("admin@example.org", True)):
                page.select_option("#wbMember", email)
                expect(page.locator("#wbTotals strong")).to_have_count(4)
                page.click("#wbMenuBtn")
                expect(page.locator("#bProjNew")).to_have_js_property("hidden", not own)
                page.keyboard.press("Escape")
            assert not errors, errors
        finally:
            browser.close()
    # a key bound to one project: no create button, and the server refuses as it always did
    key = c.post("/v1/clients", headers=ADMIN, json=dict(name="Coordinator", client="program", project="default")).json()["key"]
    bound = {"Authorization": "Bearer " + key}
    assert c.post("/v1/projects", headers=bound, json={"name": "越权"}).status_code == 403


def test_storage_page_label(runtime, monkeypatch):
    s, c = runtime
    upgrade_existing(s)   # before signing in: it settles which deployment the members belong to
    auth = login(s, c, "admin", [])
    for host, label, other in ((None, "Example Project", "默认项目"), (MIRROR, "默认项目", "Example Project")):
        site(monkeypatch, host)
        if host:   # a mirror's own row was never named
            s.db.run("UPDATE projects SET display_name=NULL WHERE name='default'")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome")
            try:
                page = browser.new_page(viewport=DESKTOP)
                page.route("**/*", route(c, auth))
                page.goto("http://testserver/admin#storage")
                row = page.locator("#storageList details[data-name=default] summary b").first
                expect(row).to_have_text("› " + label)   # 0 B: no machine has reported anything yet
                expect(page.locator("#storageList")).not_to_contain_text(other)
            finally:
                browser.close()
