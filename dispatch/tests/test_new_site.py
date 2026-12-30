"""a site opened on an empty database shows none of our own names; one that already had data keeps what it
showed. Temp databases and made-up members only."""
import pytest
from playwright.sync_api import expect, sync_playwright

from site_origin import upgrade_existing
from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401
from test_workbench_layout import route

MAIN, CUSTOMER = "agents.roan.example.com", "tasks.customer.example"
OURS = ("example project", "maintainer", "agents.roan.example.com", "部署：")


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """Start (or restart) the server's database the way a deployment does."""
    from server import app as s
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "site.db"))
    monkeypatch.setenv("AGENT_RUNTIME_INITIAL_ADMINS", "admin@example.com")
    monkeypatch.delenv("AGENT_RUNTIME_INITIAL_ADMIN_NAME", raising=False)
    monkeypatch.delenv("AGENT_RUNTIME_PROJECT", raising=False)
    monkeypatch.setattr(s, "db", None, raising=False)

    def start(host=None):
        if s.db:
            s.db.conn.close()
        if host is not None:
            monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", host)
        s.init_db()
        return s
    yield start
    if s.db:
        s.db.conn.close()


def stored(s):
    return s.db.one("SELECT display_name FROM projects WHERE name='default'")["display_name"]


def before_upgrade(s, *sql):
    """The same database as an older version leaves it: rows, but no origin recorded."""
    for q in sql:
        s.db.run(q)
    s.db.run("DELETE FROM meta WHERE key=?", s.SITE_ORIGIN_KEY)


OLD_TASK = "INSERT INTO tasks(id,status,created_at,prompt) VALUES('t_1','succeeded','2026-01-01T00:00:00Z','x')"


@pytest.mark.parametrize("host", ["", CUSTOMER, MAIN])
def test_empty_database(boot, host):
    s = boot(host)
    for _ in range(2):   # the second start finds members and an order: still a new site
        assert s.project_label("default") == s.default_label() == "默认项目"
        assert stored(s) is None
        assert s.db.all("SELECT project,email,name,role FROM members") == [
            {"project": "default", "email": "admin@example.com", "name": None, "role": "admin"}]
        assert (s.ADMIN_SUBMITTER, s.project()) == ("管理员", "default")
        assert set(s.db.staff_map) <= {"Operations"}
        s.db.run(OLD_TASK.replace("INSERT", "INSERT OR IGNORE"))
        s = boot()


def test_empty_database_keeps_configured_values(boot, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "pool-acme")
    monkeypatch.setenv("AGENT_RUNTIME_INITIAL_ADMIN_NAME", "站长")
    s = boot(CUSTOMER)
    assert s.db.all("SELECT project,name FROM members") == [{"project": "pool-acme", "name": "站长"}]


@pytest.mark.parametrize("host", ["", MAIN, " Agents.roan.example.com ,alias.example"])
def test_main_site_with_data_is_unchanged(boot, host):
    s = boot(host)
    before_upgrade(s, "DELETE FROM members", OLD_TASK,
                   "INSERT INTO members(project,email,name,role) VALUES('roan','a@example.org','Maintainer','admin')",
                   "INSERT INTO members(project,email,name,role) VALUES('roan','b@example.org',NULL,'member')")
    members = s.db.all("SELECT * FROM members")
    for _ in range(2):
        s = boot()
        assert stored(s) == s.project_label("default") == s.default_label() == "Example Project"
        assert s.project_key("Example Project") == "default"
        assert s.db.all("SELECT * FROM members") == members
        assert (s.ADMIN_SUBMITTER, s.project()) == (s.EXISTING_SUBMITTER, "roan")
    # once only: a later name stays through restarts
    s.db.run("UPDATE projects SET display_name='直播间' WHERE name='default'")
    assert boot().project_label("default") == "直播间"


def test_main_site_named_or_duplicate(boot):
    s = boot(MAIN)
    before_upgrade(s, OLD_TASK, "UPDATE projects SET display_name='已命名' WHERE name='default'")
    s = boot()
    assert stored(s) == "已命名"
    # another project already called Example Project: default was shown with its key, and still is
    before_upgrade(s, "UPDATE projects SET display_name=NULL WHERE name='default'",
                   "INSERT INTO projects(name,display_name) VALUES('p2','Example Project')")
    s = boot()
    assert stored(s) == "Example Project（default）" and s.project_key("Example Project") == "p2"


def test_mirror_with_data_is_not_written(boot):
    s = boot(CUSTOMER)
    before_upgrade(s, OLD_TASK)
    s = boot()
    assert s.SITE_EXISTING and stored(s) is None and s.project_label("default") == "默认项目"
    assert s.project() == "roan"   # its members are stored under that name


def test_mail_names_this_site(boot):
    s = boot(CUSTOMER)

    def mails():
        return [part for mail in (s.mailer.code_mail("123456", 10), s.mailer.invite_mail("https://x.example/admin", "甲", "成员"),
                                  s.mailer.invitation_mail("https://x.example/i", "甲")) for part in mail]
    assert all(MAIN not in part for part in mails())
    assert all(CUSTOMER in part for part in mails()[:9])   # subject, text and html of each: a mirror's mails carry its name
    assert not any("3 Body Labs" in part or "ROAN" in part for part in mails())
    s = boot("")
    assert all(MAIN not in part and "https:///" not in part and "· \n" not in part for part in mails())
    before_upgrade(s, OLD_TASK)
    for host in ("", MAIN, MAIN + ",alias.example"):
        boot(host)
        assert sum(f"3 Body Labs · {MAIN}" in part for part in mails()) == 3
        assert sum(f'href="https://{MAIN}"' in part for part in mails()) == 3


# ---- the page

WATCH = """(() => { window.badKids = [];
  for (const [P, names] of [[Element.prototype, ["append", "prepend", "replaceChildren", "before", "after", "replaceWith"]],
                            [DocumentFragment.prototype, ["append", "prepend", "replaceChildren"]]])
    for (const n of names) { const f = P[n]; P[n] = function (...kids) {
      if (kids.some(k => k == null || k === false)) window.badKids.push(n + " " + (this.id || this.className) + new Error().stack);
      return f.apply(this, kids); }; } })()"""


@pytest.mark.parametrize("existing", [False, True], ids=["new", "existing"])
def test_pages(runtime, existing):
    s, c = runtime
    if existing:
        upgrade_existing(s)
    label = "Example Project" if existing else "默认项目"
    auth = login(s, c, "admin", [])
    create(c, "studio")
    task = c.post("/v1/tasks", headers=auth, json={"prompt": "写一段说明", "title": "说明", "source": "admin"})
    assert task.is_success, task.text
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.add_init_script(WATCH)
            page.add_init_script("localStorage.setItem('ar_project', 'default')")
            page.route("**/*", route(c, auth))
            page.goto("http://testserver/admin#workbench")
            expect(page.locator("#projSel option:checked")).to_have_text(label)
            # an admin, no repository request: 关联仓库 ends with its input row, the title with the name
            expect(page.locator("#wbRepos h3")).to_have_text("关联仓库")
            assert "null" not in page.locator("#wbRepos").evaluate("e => e.textContent")
            assert page.locator("#wbRepos > *").last.evaluate("e => e.className") == "wbLine"
            assert page.locator("#wbProjectTitle").evaluate("e => e.textContent") == "项目设置 · " + label
            seen = page.locator("body").inner_text()
            for view in ("members", "overview", "storage", "feed", "sessions", "devices"):
                page.goto("http://testserver/admin#" + view)
                page.wait_for_timeout(400)
                seen += page.locator("body").inner_text()
            assert page.evaluate("window.badKids") == []
            if not existing:
                assert not [w for w in OURS if w in seen.lower()]
            page.goto("http://testserver/admin#members")
            expect(page.locator("#mList")).to_contain_text("admin@example.org")
            expect(page.locator("#mproj")).to_have_text("邮件服务未配置，请复制邀请链接。")
        finally:
            browser.close()


def test_first_sign_in_asks_for_a_name(runtime):
    s, c = runtime
    auth = login(s, c, "admin", [])   # stored with no name, as the initial admin now is
    bench = c.get("/v1/me/workbench", headers=auth).json()
    assert (bench["name"], bench["name_set"]) == ("admin", False)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.route("**/*", route(c, auth))
            page.goto("http://testserver/admin#workbench")
            expect(page.locator("#wbCallText")).to_have_text("设置显示名称")
            page.fill("#wbCallName", "林晓")
            page.click("#wbCallSave")
            expect(page.locator("#wbCallText")).to_contain_text("林晓")
        finally:
            browser.close()
    assert s.db.one("SELECT name FROM members WHERE email='admin@example.org'")["name"] == "林晓"
