"""the two connector positions of a project are 派单人 1 / 派单人 2 on every site's 成员与接入.

Coordinator / 副Coordinator are one team's names for its own senders, not general ones. The API keeps its two values (PUT
/v1/projects/{p}/connector-role, role Coordinator / 副Coordinator) and every saved binding; the page names the positions by
their order, shows who holds each in the chosen project (the key's own name, as its owner wrote it, Coordinator included) or
未指定, and says the same in its save message, hint and labels. The entries are named for what they add: 添加接入方
on 成员与接入, 添加算力终端 (admin) / 接入工具 (member) in 我的机器.

Against a throwaway scheduler (temp DB, made-up keys and example.org accounts; nothing real is read)."""
import re

import pytest
from playwright.sync_api import expect, sync_playwright

from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401
from test_workbench_layout import route
from page_source import chinese

HTML_TEXT = """() => { const b = document.body.cloneNode(true); b.querySelectorAll("script, style").forEach(n => n.remove());
  return [b.textContent, ...[...document.querySelectorAll("[aria-label]")].map(n => n.getAttribute("aria-label"))].join("\\n"); }"""


def key(s, c, name, project="default"):
    """A connected program key (a submitter that has called once), named by whoever made it."""
    r = c.post("/v1/clients", headers=ADMIN, json={"name": name, "kind": "submitter", "client": "program", "project": project})
    assert r.status_code in (200, 201), r.text
    s.db.run("UPDATE client_keys SET last_used_at=? WHERE id=?", s.now(), r.json()["id"])
    return r.json()["id"]


def bindings(s):
    return {(r["project"], r["role"]): r["client_id"] for r in s.db.all("SELECT * FROM connector_roles")}


def test_confirm_and_entries_kept_in_page():
    """The grant confirmation, clearing with 未指定 and the add entry stay; only their words changed."""
    from pathlib import Path
    html = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))
    for needle in ('"授权"', "成员将获得项目权限，取消分配后仍保留权限。", 'el("option", { value: "" }, "未指定")',
                   '<details id="cSetup"><summary id="addClient">添加接入方</summary>', '>添加接入方</button>',
                   'myRole === "admin" ? "添加算力终端" : "接入工具"', '"/connector-role", { method: "PUT", body: { role, client_id, grant_owner } }'):
        assert needle in html, needle
    assert "Coordinator" not in html   # nothing on the page presets the name; it comes only from the data


def test_api_values_unchanged(runtime):
    s, c = runtime
    assert c.get("/v1/clients", headers=ADMIN).json()["roles"] == ["Coordinator", "副Coordinator"]
    kid = key(s, c, "构建机器人")
    assert c.put("/v1/projects/default/connector-role", headers=ADMIN, json={"role": "副Coordinator", "client_id": kid}).is_success
    assert c.put("/v1/projects/default/connector-role", headers=ADMIN, json={"role": "派单人 1", "client_id": kid}).status_code == 400
    assert bindings(s) == {("default", "副Coordinator"): kid}
    member = login(s, c, "member", ["default"])
    assert c.put("/v1/projects/default/connector-role", headers=member, json={"role": "Coordinator", "client_id": kid}).status_code == 403


@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 800}, {"width": 390, "height": 844}], ids=["1280x800", "390x844"])
def test_two_positions(runtime, viewport):
    s, c = runtime
    create(c, "studio")
    studio_bot = key(s, c, "工作室机器人", "studio")
    named = key(s, c, "Coordinator")              # a name its owner chose: shown as is
    bot = key(s, c, "构建机器人")
    auth = login(s, c, "admin", [])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(viewport=viewport)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.route("**/*", route(c, auth))
            page.goto("http://testserver/admin#members")
            role, who, hint = page.locator("#cRole"), page.locator("#cConnected"), page.locator("#cRoleHint")
            expect(role.locator("option")).to_have_text(["提交人 1：未指定", "提交人 2：未指定"])
            assert role.locator("option").evaluate_all("os => os.map(o => o.value)") == ["Coordinator", "副Coordinator"]
            expect(page.locator("#cAssign")).to_have_text("保存分配")
            for sel, label in (("#cProj", "项目"), ("#cRole", "提交人位置"), ("#cConnected", "提交任务的接入方")):
                expect(page.locator(sel)).to_have_attribute("aria-label", label)
            expect(page.locator("#addClient")).to_have_text("添加接入方")
            # position 2 first: no order is implied, each is saved on its own
            page.select_option("#cProj", "default")
            role.select_option("副Coordinator")
            who.select_option(bot)
            page.click("#cAssign")
            expect(hint).to_contain_text(f"提交人 2 已指定为 项目共享 · {s.project_display('default')} · 构建机器人 · 程序 REST")
            expect(role.locator("option")).to_have_text(["提交人 1：未指定", f"提交人 2：项目共享 · {s.project_display('default')} · 构建机器人 · 程序 REST"])
            role.select_option("Coordinator")
            who.select_option(named)
            page.click("#cAssign")
            expect(hint).to_contain_text(f"提交人 1 已指定为 项目共享 · {s.project_display('default')} · Coordinator · 程序 REST")
            expect(role.locator("option")).to_have_text([f"提交人 1：项目共享 · {s.project_display('default')} · Coordinator · 程序 REST", f"提交人 2：项目共享 · {s.project_display('default')} · 构建机器人 · 程序 REST"])
            assert bindings(s) == {("default", "Coordinator"): named, ("default", "副Coordinator"): bot}
            # another project: its own two positions
            page.select_option("#cProj", "studio")
            expect(role.locator("option")).to_have_text(["提交人 1：未指定", "提交人 2：未指定"])
            expect(who).to_have_value("")
            role.select_option("Coordinator")
            expect(who.locator(f'option[value="{bot}"]')).to_have_count(0)
            who.select_option(studio_bot)
            page.click("#cAssign")
            expect(hint).to_contain_text("提交人 1 已指定为 项目共享 · studio · 工作室机器人 · 程序 REST")
            # back, and clear position 2 with 未指定
            page.select_option("#cProj", "default")
            expect(role.locator("option")).to_have_text([f"提交人 1：项目共享 · {s.project_display('default')} · Coordinator · 程序 REST", f"提交人 2：项目共享 · {s.project_display('default')} · 构建机器人 · 程序 REST"])
            role.select_option("副Coordinator")
            expect(who).to_have_value(bot)
            who.select_option("")
            page.click("#cAssign")
            expect(hint).to_contain_text("提交人 2 已取消分配")
            assert bindings(s) == {("default", "Coordinator"): named, ("studio", "Coordinator"): studio_bot}
            # the page itself never names a position Coordinator / 副Coordinator; a key called Coordinator is still shown as itself
            text = page.evaluate(HTML_TEXT)
            assert "副Coordinator" not in text and not re.search(r"项目角色|电脑角色|添加这台电脑", text)
            expect(page.locator("#cList")).to_contain_text("Coordinator")
            assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"]
            assert not errors, errors
        finally:
            browser.close()


def test_owner_key_binding(runtime):
    """A 负责人's own key in their own project: bound without the grant question, the message names the key."""
    s, c = runtime
    create(c, "studio")
    owner = login(s, c, "owner", ["studio"])
    r = c.post("/v1/clients", headers=owner, json={"name": "负责人的电脑", "kind": "submitter", "client": "program", "project": "studio"})
    if r.status_code not in (200, 201):
        pytest.skip("an owner cannot make a program key here: " + r.text)
    kid = r.json()["id"]
    s.db.run("UPDATE client_keys SET last_used_at=?, owner_email='owner@example.org' WHERE id=?", s.now(), kid)
    auth = login(s, c, "admin", [])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.route("**/*", route(c, auth))
            page.goto("http://testserver/admin#members")
            page.select_option("#cProj", "studio")
            page.locator("#cRole").select_option("副Coordinator")
            page.locator("#cConnected").select_option(kid)
            page.click("#cAssign")
            expect(page.locator("#cRoleHint")).to_have_text("studio · 提交人 2 已指定为 owner@example.org · 负责人的电脑 · 程序 REST")
            assert bindings(s) == {("studio", "副Coordinator"): kid}
        finally:
            browser.close()


def test_my_machines_entries(runtime):
    s, c = runtime
    admin = login(s, c, "admin", [])
    member = login(s, c, "member", ["default"])
    t = c.post("/v1/tasks", headers=member, json={"project": "default", "prompt": "第一张单"})   # past the first-run guide
    assert t.is_success and c.post(f"/v1/tasks/{t.json()['id']}/cancel", headers=member).is_success
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            for auth, label, opens in ((admin, "添加算力终端", "#enroll"), (member, "接入工具", "#wbJoin")):
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                page.route("**/*", route(c, auth))
                page.add_init_script("localStorage.setItem('ar_project','default')")
                page.goto("http://testserver/admin#workbench")
                expect(page.locator("#wbTotals")).to_be_visible(timeout=30000)
                page.click("#wbClientsBtn")                       # 接入工具 drawer (personal connection: unchanged)
                expect(page.locator("#wbClientsBtn")).to_have_text("接入工具")
                page.locator("#wbHosts").get_by_role("button", name=label).click()
                if opens == "#enroll":
                    expect(page.locator("#enroll")).to_be_visible()
                else:
                    expect(page.locator("#wbJoinHere .wbTabs button").first).to_be_visible()   # an earlier change
                expect(page.locator("#wbHosts")).not_to_contain_text("添加这台电脑")
                page.close()
            # Members see their own team without administrative position bindings.
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.route("**/*", route(c, member))
            page.goto("http://testserver/admin#members")
            expect(page.locator("#navMembers")).to_be_visible()
            expect(page.locator("#memberTeam")).to_be_visible()
            expect(page.locator("#clientsCard")).to_be_hidden()
            expect(page.locator("#navMembers.locked")).to_have_count(0)
            expect(page.locator("#cAssign")).to_be_hidden()
        finally:
            browser.close()
