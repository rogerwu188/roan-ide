f"""example-change: the dispatch center's page never presents anything as a person (no AI 员工 / 员工 / 在岗 / 停岗 / 工号).

What things are called on the page, for an admin and a member:
  提交人      whoever sends an order (a member, an admin, a program); 提交程序 a program's key (kind submitter)
  固定会话    pinned to one machine and executor, each order continues the last one (project session)
  收件人      receives tickets and sends receipts, never sends orders (inbox target; kind session keys)
  会话与消息  the menu item and page that lists both; 编号 their AI-{1:03d} numbers; 活跃 / 不活跃 their groups
The API, its messages, the data and the flows are unchanged: the page rewords the few server messages that still say
员工 / 工号, by error_code, and names client kinds itself.

Against a throwaway scheduler (temp DB, made-up example.org accounts and keys; nothing real is read)."""
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from browser_env import needs_chrome, patient  # noqa: F401
from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from test_workbench_layout import route
from page_source import chinese

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "server/static/admin.html"
# 员工 inside 成员工作台 (a member's workbench) is not the word
FORBIDDEN = re.compile(r"AI ?员工|(?<!成)员工|在岗|停岗|工号|项目助手|下单人|下单方|具名")
STAFF = "/v1/projects/default/staff"
SESSIONS = "/v1/projects/default/sessions"


def page_source_without_comments(html: str) -> str:
    """The page as a user can meet it: HTML, CSS and JS with their comments taken out."""
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    html = re.sub(r"/\*.*?\*/", "", html, flags=re.S)
    # a // comment: at the start of a line or after code, never the // of a URL inside a string ("https://...")
    return "\n".join(re.sub(r"(^|[\s;{}),])//(?![^\"']*[\"'][,)\]}]).*$", r"\1", line) for line in html.split("\n"))


def test_page_source_has_no_staff_words():
    text = page_source_without_comments(chinese(HTML.read_text(encoding="utf-8")))
    rewording = text[text.index("const ERR_COPY = {"):text.index("function errText")]
    rest = text.replace(rewording, "")   # the patterns that match the server's old wording, and nothing else
    # 个人收件箱: a member is a real person with a member ID of their own; these two texts say so, and only these two
    for own in ('`我的工号 · ${inbox.member_id}`', '"姓名、登录名或工号"'):
        assert rest.count(own) == 1, own
        rest = rest.replace(own, "")
    found = sorted({m.group(0) for m in FORBIDDEN.finditer(rest)})
    assert not found, found
    needles = ('<span class="lbl">会话与消息</span>', 'textContent = "会话与消息";', "<h1>会话与消息</h1>",
                   '<option value="project">固定会话</option><option value="inbox">收件人</option>',
                   '<div class="thead roster"><span>编号</span>', '.poolrow .who::before { content: "提交人 "', '["提交人", t.submitter || t.created_by]',
                   'const staffKind = x => x.target ? "收件人" : "固定会话";', '"不活跃"', '>活跃<',
                   'KIND_COPY = { submitter: "提交程序", session: "收件人" }',
                   '收件人通过桌面会话查收消息并回执。', "程序可提交任务，收件人仅可查收消息和回执。",
                   't: "固定会话（可选）"', "!x.done && !x.optional",
                   "系统收件箱", "内部地址", f"AI-{1:03d}", "收件单")   # kept: the system inbox, addresses, the number style
    # not "assert needle in text": pytest compares a missing needle with the whole 1.6 MB page, for minutes
    missing = [n for n in needles if n not in text]
    assert not missing, missing
    # The team pages now call the sender 提交人. Shared navigation is unchanged.
    for start, end in (('<div class="page" data-page="sessions"', '</main>'),
                       ('<section id="membersView"', '<section id="modelAccessView"')):
        section = text.split(start, 1)[1].split(end, 1)[0]
        assert "提交人" in section and "派单人" not in section and "收件单" not in section
    # 收件人 / 固定会话 are never called the sender
    assert not re.search(r"(派单人|提交人)[^\"]{0,6}(收件人|固定会话)|(收件人|固定会话)[^\"]{0,6}(派单人|提交人)", text)


def server_messages():
    """Every server error a page can show that still says 员工 / 工号: (error_code, a sample message)."""
    src = (ROOT / "server/app.py").read_text(encoding="utf-8")
    out = []
    for code, msg in re.findall(r'"error_code": "(\w+)",\s*"error_msg":\s*\n?\s*f?"([^"]*)"', src):
        if re.search(r"员工|工号", msg):
            out.append((code, re.sub(r"\{[^}]*\}", f"AI-{99:03d}", msg)))
    return out


def test_every_staff_message_from_the_server_is_reworded():
    html = chinese(HTML.read_text(encoding="utf-8"))
    table = html[html.index("const ERR_COPY = {"):html.index("function errText")]
    rules = {}
    for code, body in re.findall(r"^\s*(\w+): (\[\[.*\]\]),$", table, flags=re.M):
        rules[code] = [(re.compile(p), t.replace("$1", r"\1")) for p, t in re.findall(r'\[/(.+?)/, "(.+?)"\]', body)]
    assert not server_messages()  # current messages can be displayed directly
    msgs = [
        ("ROLE_REQUIRED", "请补充 role（员工职责，一句话）"),
        ("STAFF_DISABLED", f"员工 AI-{99:03d} 已停用，恢复后才能接单"),
        ("UNKNOWN_STAFF_NO", f"没有工号为 AI-{99:03d} 的 AI 员工"),
        ("BAD_NAME", "AI-数字 是工号格式，不能用作内部编号"),
        ("BAD_STAFF_NO", "收件箱员工只收收件单"),
        ("BAD_STAFF_NO", f"AI-{99:03d} 是项目会话员工，不收收件单"),
        ("BAD_TARGET", "请填写有效的员工编号"),
        ("SESSION_EXISTS", "该员工编号已存在"),
        ("CONFIRM_REQUIRED", "请确认停用员工"),
    ]
    for code, msg in msgs:
        hits = [rx.sub(to, msg) for rx, to in rules.get(code, []) if rx.search(msg)]
        assert hits, f"{code}: the page shows the server's wording as is: {msg}"
        assert not FORBIDDEN.search(hits[0]) and f"AI-{99:03d}" in hits[0] or f"AI-{99:03d}" not in msg, (code, hits[0])
    # other messages under the same codes pass through untouched (only the fixed wording is matched)
    for rx, to in rules["BAD_NAME"]:
        assert not rx.search("内部编号只能用字母、数字")


VISIBLE = """() => {
  const body = document.body.cloneNode(true);
  body.querySelectorAll("script, style").forEach(n => n.remove());
  const attrs = [...document.querySelectorAll("[aria-label], [placeholder], [title], [data-tip]")]
    .flatMap(n => ["aria-label", "placeholder", "title"].map(a => n.getAttribute(a) || ""));
  return [body.textContent, ...attrs].join("\\n");
}"""


def seed(s, c):
    s.db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at)
                VALUES('w1','w1','studio-1','["codex"]',2,'online',?)""", s.now())
    assert c.post(STAFF + "/inbox", headers=ADMIN, json=dict(target="C21", role="查收", display_name="发布-查收")).is_success
    assert c.post(STAFF + "/inbox", headers=ADMIN, json=dict(target="OLD7", role="归档", display_name="旧收件")).is_success
    s.db.run("UPDATE inbox_staff SET created_at=? WHERE target='OLD7'", s.now(-30 * 24 * 3600))
    r = c.post(SESSIONS, headers=ADMIN, json=dict(name="dev1", role="开发", display_name="直播-开发-1"))
    assert r.is_success, r.text
    t = c.post("/v1/tasks", headers=ADMIN, json=dict(prompt="收件测试", kind="inbox", target="C21"))
    assert t.is_success, t.text
    assert c.post("/v1/tasks", headers=ADMIN, json=dict(prompt="池子测试")).is_success
    return t.json()["id"]


def words_on(page):
    # Only the personal inbox label refers to the actual member’s own number.
    found = sorted({m.group(0) for m in FORBIDDEN.finditer(page.evaluate(VISIBLE).replace("我的工号", ""))})
    assert not found, (page.url, found)
    if page.url.endswith(("#members", "#sessions")):
        view = page.locator("#membersView" if page.url.endswith("#members") else '[data-page="sessions"].page')
        assert not re.search("派单人|收件单", view.inner_text())


@needs_chrome
@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 590}, {"width": 390, "height": 844}], ids=["1280x590", "390x844"])
def test_admin_pages(runtime, viewport):
    s, c = runtime
    ticket = seed(s, c)
    auth = login(s, c, "admin", [])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(viewport=viewport)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", route(c, auth))
            page.goto("http://testserver/admin#sessions")
            expect(page.locator('#menu [data-v="sessions"] .lbl')).to_have_text("会话与消息")
            expect(page.get_by_role("heading", name="会话与消息", exact=True)).to_be_visible()
            expect(page.locator("#sessions [data-target=C21]")).to_be_visible()
            expect(page.locator("#sessions [data-ps]")).to_have_count(1)
            expect(page.locator("#psessCard .thead.roster span").first).to_have_text("编号")
            expect(page.locator("#staffStats .slabel")).to_have_text("活跃")
            expect(page.locator("#staffStats")).to_contain_text("不活跃")
            expect(page.locator("#idleStaff summary")).to_have_text("不活跃 · 1 个（48 小时无活动或已停用）")
            assert page.locator("#psKind option").all_text_contents() == ["固定会话", "收件人"]
            words_on(page)
            page.locator("#sessions [data-target=C21] .acts button", has_text="停用").click()
            expect(page.locator("dialog[open]")).to_contain_text("停用收件人 ")
            words_on(page)
            page.keyboard.press("Escape")
            for view in ("overview", "devices", "members", "workbench", "feed"):
                page.goto("http://testserver/admin#" + view)
                page.wait_for_timeout(400)
                words_on(page)
            page.goto("http://testserver/admin#sessions")
            page.click("#writeMessage")
            page.fill("#msgRecipient", f"AI-{99:03d}")
            page.fill("#msgText", "找一个不存在的编号")
            page.click("#msgSend")
            expect(page.locator("#msgHint")).to_contain_text(f"AI-{99:03d}")
            words_on(page)
            page.click("#msgCancel")
            page.goto("http://testserver/admin#feed")
            page.locator(f'#feed .item[data-id="{ticket}"]').click()
            page.click("#tdRaw")
            expect(page.locator("#dMeta").get_by_text("提交人", exact=True)).to_be_visible()
            expect(page.locator("#dMeta")).to_contain_text("发给")
            words_on(page)
            assert not errors, errors
        finally:
            browser.close()


@needs_chrome
def test_member_pages_and_detail(runtime):
    s, c = runtime
    seed(s, c)
    member = login(s, c, "member", ["default"])
    mine = c.post("/v1/tasks", headers=member, json={"project": "default", "prompt": "成员的单"})
    assert mine.is_success, mine.text
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 590})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", route(c, member))
            # the detail follows a queued order's live stream, which has no end: the in-process client would wait for it
            page.route("**/v1/tasks/*/events?*", lambda r: r.fulfill(content_type="text/event-stream", body=""))
            page.goto("http://testserver/admin#workbench")
            expect(page.locator("#wbTotals")).to_be_visible()
            page.click("#wbMenuBtn")
            expect(page.locator("#bProjNew")).to_have_text("新建项目")
            page.keyboard.press("Escape")
            expect(page.locator('#menu [data-v="sessions"] .lbl')).to_have_text("会话与消息")
            words_on(page)
            for view in ("sessions", "feed"):
                page.goto("http://testserver/admin#" + view)
                page.wait_for_timeout(400)
                words_on(page)
            page.goto("http://testserver/admin#workbench")
            row = page.locator(f'#bPanel .activityRow[data-id="{mine.json()["id"]}"]')
            row.click()   # the card in the drawer, then the full detail
            words_on(page)
            expect(page.locator("#tdMeta")).to_contain_text("提交人 ")
            words_on(page)
            assert not errors, errors
        finally:
            browser.close()
