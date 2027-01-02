"""算力终端 在线/总台数 of this site's public pool, beside the workbench's dispatch box, for everyone signed in.

GET /v1/pool/summary: counts only (public_total, public_online, public_usable, private_usable, at), for any signed-in
caller, a member with no project included (whose /v1/workers and /v1/slots stay empty, as before). Machines are hosts,
as in the 工位图: several worker processes on one machine count once; revoked workers, removed machines and machines
not in the public pool (私用 / 已下线) are not counted. Busy or queued is capacity in use, never "no terminal".

The page: 「算力终端 3/5 在线」; 「算力终端 0/0 在线 · 没有算力终端，任务无法执行」 with 添加终端 (the old dialog) for an
admin and 请联系管理员 for anyone else; 「0/N 在线 · 终端全部离线，任务暂时无法执行」 (admin: 查看终端); online but no
executor able to take an order is said apart; a failed or malformed answer is 「算力状态暂不可用」, never 0. Nothing is
disabled, opened or redirected by it, and the draft and 创建项目 / 选择项目 stay.

Against a throwaway scheduler (temp DB, made-up hosts, example.org accounts, random keys; nothing real is read)."""
import json
import re

import pytest
from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401
from test_workbench_layout import route

DESKTOP, PHONE = {"width": 1280, "height": 590}, {"width": 390, "height": 844}
KEYS = {"public_total", "public_online", "public_usable", "private_usable", "at"}
LISTS = {"api_channels", "terminals"}     # tests/test_pool_summary_access.py


def worker(s, wid, host, adapters=("codex", "claude_code"), online=True, status="online"):
    s.db.run("INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at) VALUES(?,?,?,?,?,?,?)",
             wid, wid, host, json.dumps(list(adapters)), 2, status, s.now() if online else s.now(-3600))


def second_member(s, c, name):
    email = name + "@example.org"
    assert c.post("/v1/members", headers=ADMIN, json=dict(email=email, role="member", invite=False, projects=[])).status_code == 201
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(name), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + name, "X-AR-Session": "1"}


def summary(c, headers=ADMIN):
    r = c.get("/v1/pool/summary", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == KEYS | LISTS, body
    return {k: v for k, v in body.items() if k != "at" and k not in LISTS}


def counts(total, online, usable, private=0):
    return {"public_total": total, "public_online": online, "public_usable": usable, "private_usable": private}


# ---------------------------------------------------------------- server

def test_empty_site_is_zero_for_every_role(runtime):
    s, c = runtime
    create(c, "studio")
    people = {"admin": login(s, c, "admin", []), "member": login(s, c, "member", []),
              "owner": login(s, c, "owner", ["studio"])}
    assert summary(c) == counts(0, 0, 0)
    for who, h in people.items():
        assert summary(c, h) == counts(0, 0, 0), who
    assert c.get("/v1/pool/summary").status_code == 401   # signed in only


def test_counts_hosts_of_the_public_pool_only(runtime):
    s, c = runtime
    member = login(s, c, "member", [])            # no project: /v1/workers and /v1/slots show it nothing
    other = second_member(s, c, "other")
    worker(s, "w1", "studio-1")
    worker(s, "w1b", "studio-1")                   # a second process on the same machine: still one machine
    worker(s, "w2", "studio-2", online=False)      # public, offline
    worker(s, "w3", "studio-3")                    # revoked: not a machine any more
    s.db.run("INSERT INTO worker_tokens(token_hash,worker_id,created_at,revoked_at) VALUES('h3','w3',?,?)", s.now(), s.now())
    worker(s, "w4", "studio-4")                    # removed below
    worker(s, "w5", "studio-5")                    # private to the member
    worker(s, "w6", "studio-6")                    # taken out of the pool (已下线)
    assert c.put("/v1/machines/studio-4/pool", headers=ADMIN, json={"state": "removed", "confirm_host": "studio-4"}).is_success
    assert c.put("/v1/machines/studio-5/pool", headers=ADMIN,
                 json={"state": "private", "members": ["member@example.org"]}).is_success
    assert c.put("/v1/machines/studio-6/pool", headers=ADMIN, json={"state": "offline"}).is_success
    assert summary(c) == counts(2, 1, 1)
    assert summary(c, other) == counts(2, 1, 1)
    assert summary(c, member) == counts(2, 1, 1, private=1)   # may still send to their own private machine
    # the restricted lists stay as they were: the summary is not derived from them
    assert c.get("/v1/workers", headers=member).json()["workers"] == []
    assert c.get("/v1/slots", headers=member).json()["machines"] == []
    # nothing identifying in the answer
    text = c.get("/v1/pool/summary", headers=member).text
    assert not re.search(r"studio|w1|example\.org|default", text), text


def test_offline_busy_and_unusable_are_told_apart(runtime):
    s, c = runtime
    worker(s, "w1", "studio-1", online=False)
    worker(s, "w2", "studio-2", online=False)
    assert summary(c) == counts(2, 0, 0)                     # all offline
    s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id='w1'", s.now())
    assert summary(c) == counts(2, 1, 1)                     # back
    # busy: every slot taken and more queued is capacity in use, not "no terminal"
    for i in range(12):
        assert c.post("/v1/tasks", headers=ADMIN, json={"prompt": f"busy {i}"}).is_success
    s.db.run("""UPDATE tasks SET status='running', worker_id='w1', adapter='codex', leased_at=?, started_at=?
                WHERE rowid IN (SELECT rowid FROM tasks ORDER BY rowid LIMIT 5)""", s.now(), s.now())
    assert summary(c) == counts(2, 1, 1)
    # online, but nothing there can take an order: no executor, 0 slots, or its leases paused
    s.db.run("UPDATE workers SET adapters='[]' WHERE id='w1'")
    assert summary(c) == counts(2, 1, 0)
    s.db.run("UPDATE workers SET adapters='[\"codex\"]' WHERE id='w1'")
    s.op_set_slots("studio-1", "codex", 0)
    assert summary(c) == counts(2, 1, 0)
    s.op_set_slots("studio-1", "codex", 3)
    assert summary(c) == counts(2, 1, 1)
    s.db.run("INSERT INTO machine_leases(host, paused_at) VALUES('studio-1', ?)", s.now())
    assert summary(c) == counts(2, 1, 0)


def test_nothing_else_changes(runtime):
    """Read-only: no row is written, and the old answers are the same before and after."""
    s, c = runtime
    worker(s, "w1", "studio-1")
    before = (c.get("/v1/slots", headers=ADMIN).json(), c.get("/v1/workers", headers=ADMIN).json())
    tables = {r["name"]: s.db.one(f'SELECT COUNT(*) n FROM "{r["name"]}"')["n"]
              for r in s.db.all("SELECT name FROM sqlite_master WHERE type='table'")}
    for _ in range(3):
        summary(c)
    after = (c.get("/v1/slots", headers=ADMIN).json(), c.get("/v1/workers", headers=ADMIN).json())
    assert {k: v for k, v in before[0].items() if k != "at"} == {k: v for k, v in after[0].items() if k != "at"}
    assert [w["id"] for w in before[1]["workers"]] == [w["id"] for w in after[1]["workers"]]
    assert tables == {r["name"]: s.db.one(f'SELECT COUNT(*) n FROM "{r["name"]}"')["n"]
                      for r in s.db.all("SELECT name FROM sqlite_master WHERE type='table'")}


# ---------------------------------------------------------------- the workbench

def open_bench(pw, c, auth, viewport, fail=None, view="workbench"):
    browser = pw.chromium.launch(channel="chrome")
    page = browser.new_page(viewport=viewport)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", route(c, auth))
    if fail is not None:   # the summary's request fails while fail["on"] is set
        page.route("**/v1/pool/summary", lambda r: r.abort() if fail["on"] else route(c, auth)(r))
    page.goto("http://testserver/admin#" + view)
    if view == "devices":
        page.click('#poolMode [data-view="map"]')
    return browser, page, errors


def no_overflow(page, box="#slotTerm"):
    width = page.viewport_size["width"]
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    b = page.locator(box).bounding_box()
    assert b and b["x"] >= 0 and b["x"] + b["width"] <= width + 0.5, b


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["1280x590", "390x844"])
def test_admin_zero_then_add_terminal(runtime, viewport):
    s, c = runtime
    auth = login(s, c, "admin", [])
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, auth, viewport, view="devices")
        try:
            line = page.locator("#slotTerm")
            expect(line).to_have_text("算力终端 0/0 在线 · 暂无可用终端 添加终端")
            no_overflow(page)
            expect(page.locator("dialog[open]")).to_have_count(0)        # nothing opens by itself
            assert page.url.endswith("#devices")                       # nor goes anywhere
            line.get_by_role("button", name="添加终端").click()
            expect(page.locator("#enroll")).to_be_visible()               # the old dialog, as on 终端池
            page.keyboard.press("Escape")
            # a machine comes online: the line follows the regular refresh
            worker(s, "w1", "studio-1")
            worker(s, "w2", "studio-2", online=False)
            expect(line).to_have_text("算力终端 1/2 在线", timeout=10000)
            s.db.run("UPDATE workers SET last_heartbeat_at=?", s.now(-3600))
            expect(line).to_contain_text("算力终端 0/2 在线 · 终端全部离线，任务暂时无法执行 查看终端", timeout=10000)
            expect(line.get_by_role("button", name="查看终端")).to_be_visible()
            no_overflow(page)
            assert not errors, errors
        finally:
            browser.close()


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["1280x590", "390x844"])
def test_member_without_project_sees_connect_action(runtime, viewport):
    """New members see the tool connection guide and their own activity."""
    s, c = runtime
    member = login(s, c, "member", [])
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, member, viewport)
        try:
            expect(page.locator("#startCard")).to_be_visible()
            expect(page.locator("#wbClientsBtn")).to_be_visible()
            assert summary(c, member)["public_online"] == 0
            worker(s, "w1", "studio-1")
            worker(s, "w1b", "studio-1")      # same machine, two processes
            worker(s, "w2", "studio-2")
            worker(s, "w3", "studio-3", online=False)
            assert summary(c, member)["public_online"] == 2
            assert c.get("/v1/slots", headers=member).json()["machines"] == []   # what it could see before
            no_overflow(page, "#wbTotals")
            assert not errors, errors
        finally:
            browser.close()


@pytest.mark.parametrize("role", ["member", "owner"])
def test_non_admins_see_only_personal_activity(runtime, role):
    s, c = runtime
    who = login(s, c, role, ["default"])
    worker(s, "w1", "studio-1", adapters=())
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, who, DESKTOP)
        try:
            expect(page.locator("#wbTotals strong")).to_have_count(4)
            expect(page.locator('#menu [data-v="devices"]:not(.locked)')).to_be_visible()
            expect(page.locator("#mnDev")).to_be_empty()
            assert summary(c, who)["public_usable"] == 0 and not errors
        finally:
            browser.close()


def test_busy_queue_private_and_failure(runtime):
    s, c = runtime
    member = login(s, c, "member", ["default"])
    t = c.post("/v1/tasks", headers=member, json={"project": "default", "prompt": "第一张单"})
    assert t.is_success
    worker(s, "w1", "studio-1", adapters=("codex",))
    for i in range(6):   # every slot busy, more waiting
        assert c.post("/v1/tasks", headers=ADMIN, json={"prompt": f"busy {i}"}).is_success
    s.db.run("UPDATE tasks SET status='running', worker_id='w1', adapter='codex', leased_at=?, started_at=? "
             "WHERE rowid IN (SELECT rowid FROM tasks ORDER BY rowid LIMIT 5)", s.now(), s.now())
    admin = login(s, c, "admin", [])
    fail = {"on": False}
    with sync_playwright() as pw:
        browser, page, errors = open_bench(pw, c, admin, PHONE, fail, view="devices")
        try:
            line = page.locator("#slotTerm")
            expect(line).to_have_text("算力终端 1/1 在线")                    # busy is not "no terminal"
            fail["on"] = True                                                  # the request fails: never 0
            expect(line).to_have_text("算力状态暂不可用", timeout=10000)
            fail["on"] = False
            expect(line).to_have_text("算力终端 1/1 在线", timeout=10000)      # and comes back
            # the public machine goes private to this admin: an explicit order to it can still run
            assert c.put("/v1/machines/studio-1/pool", headers=ADMIN,
                         json={"state": "private", "members": ["admin@example.org"]}).is_success
            expect(line).to_have_text("算力终端 0/0 在线（公共池） · 公共池暂无终端，可指定私用终端提交任务。", timeout=10000)
            expect(line).not_to_contain_text("任务无法执行")
            no_overflow(page)
            assert not errors, errors
        finally:
            browser.close()


def test_malformed_answer_is_unavailable(runtime):
    s, c = runtime
    auth = login(s, c, "admin", [])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(viewport=DESKTOP)
            page.route("**/*", route(c, auth))
            page.route("**/v1/pool/summary", lambda r: r.fulfill(status=200, content_type="application/json",
                                                                 body=json.dumps({"public_total": 2})))
            page.goto("http://testserver/admin#devices")
            page.click('#poolMode [data-view="map"]')
            expect(page.locator("#slotTerm")).to_have_text("算力状态暂不可用")
        finally:
            browser.close()
