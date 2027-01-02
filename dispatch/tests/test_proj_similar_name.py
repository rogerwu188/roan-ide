"""同名提醒. A new project (web / REST POST /v1/projects / MCP create_project) or a new display name
whose name, with spaces dropped, full/half width unified and case ignored, equals an open project's key or display
name is held back once with 409 PROJECT_NAME_SIMILAR. The notice names that project only (no members, tasks or
owner); someone already in it is told so (and gets its key to open it). confirm_similar=true goes ahead. Archived
projects never count; existing projects are never merged, renamed or removed. Synthetic data only (temp DB)."""
import asyncio

import pytest

from test_dispatch_scope1 import agent_key
from test_case_48_project_display_name import ADMIN, create, rename, runtime  # noqa: F401
from test_case_79_personal_key_projects import mcp_call, mcp_rpc, mcp_runtime, member
from page_source import chinese

ALICE, BOB = "alice@example.org", "bob@example.org"
NOT_MEMBER = "项目「默认项目」已存在，请项目负责人添加您，或换一个名称新建。"


def post(c, auth, name, **extra):
    return c.post("/v1/projects", headers=auth, json={"name": name, **extra})


def open_names(s):
    return {(p["name"], p["display_name"]) for p in s.db.all("SELECT name, display_name FROM projects WHERE archived_at IS NULL")}


def leaks(body, *secrets):
    text = str(body)
    return [x for x in secrets if x in text]


@pytest.mark.parametrize("name", ["example project", "EXAMPLE PROJECT", "ExampleProject", " example  project ", "Example　Project", "ｅｘａｍｐｌｅ ｐｒｏｊｅｃｔ",
                                  "ＥＸＡＭＰＬＥＰＲＯＪＥＣＴ", "Example​Project"])
def test_rest_lookalike_of_default_for_a_non_member(runtime, name):
    s, c = runtime
    create(c, "lab")
    bob = member(c, s, BOB, "member", ["lab"])
    c.post("/v1/tasks", headers=ADMIN, json={"prompt": "secret plan", "project": "default"})
    before = open_names(s)
    r = post(c, bob, name)
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["error_code"] == "PROJECT_NAME_SIMILAR"
    assert body["error_msg"] == body["hint"] == NOT_MEMBER
    assert body["similar"] == {"display_name": "默认项目", "member": False}   # no key, members, tasks or owner
    assert body["can_confirm"] is True
    assert not leaks(body, "admin@", "@example.org", "secret plan", "default")
    assert open_names(s) == before
    # 继续创建: the second step creates it; default is untouched
    made = post(c, bob, name, confirm_similar=True)
    assert made.status_code == 201, made.text
    assert s.db.one("SELECT display_name FROM projects WHERE name='default'")["display_name"] is None
    assert len(open_names(s)) == len(before) + 1


def test_member_is_told_they_are_already_in(runtime):
    s, c = runtime
    lab = create(c, "Lab Two")
    alice = member(c, s, ALICE, "member", [lab["name"]])
    r = post(c, alice, "lab two")
    assert r.status_code == 409
    body = r.json()
    assert body["error_code"] == "PROJECT_NAME_SIMILAR"
    assert body["hint"] == "已加入项目「Lab Two」，可直接打开。"
    assert body["similar"] == {"display_name": "Lab Two", "member": True, "name": lab["name"]}
    # an admin may use every project: always 已经在
    r = post(c, ADMIN, "LABTWO")
    assert r.json()["similar"]["member"] is True


def test_matches_keys_too_and_exact_names_stay_project_exists(runtime):
    s, c = runtime
    create(c, "studio")
    alice = member(c, s, ALICE, "member", [])
    r = post(c, alice, "ＳＴＵＤＩＯ")   # the stored key, full width and upper case
    assert r.status_code == 409 and r.json()["error_code"] == "PROJECT_NAME_SIMILAR"
    assert r.json()["similar"] == {"display_name": "studio", "member": False}
    # exactly the same name: PROJECT_EXISTS as before (message unchanged), the hint added, no second step
    r = post(c, alice, "studio", confirm_similar=True)
    assert r.status_code == 409 and r.json()["error_code"] == "PROJECT_EXISTS"
    assert r.json()["error_msg"] == "已有同名项目" and r.json()["can_confirm"] is False
    assert "请项目负责人添加您，或换一个名称新建" in r.json()["hint"]
    assert post(c, alice, "ＳＴＵＤＩＯ", confirm_similar=True).status_code == 201


def test_archived_projects_do_not_count(runtime):
    s, c = runtime
    old = create(c, "Old Team")
    assert c.post(f"/v1/projects/{old['name']}/archive", headers=ADMIN).is_success
    assert post(c, ADMIN, "old team").status_code == 201
    # the archived one is left as it was
    row = s.db.one("SELECT display_name, archived_at FROM projects WHERE name=?", old["name"])
    assert row["display_name"] == "Old Team" and row["archived_at"]


def test_unrelated_names_and_confirm_type(runtime):
    s, c = runtime
    create(c, "我的项目")
    assert post(c, ADMIN, "我的项目二").status_code == 201
    assert post(c, ADMIN, "Example Project 2").status_code == 201
    r = post(c, ADMIN, "我的 项目")
    assert r.status_code == 409 and r.json()["error_code"] == "PROJECT_NAME_SIMILAR"
    assert post(c, ADMIN, "我的 项目", confirm_similar="yes").status_code == 422   # strictly a boolean
    assert post(c, ADMIN, "我的 项目", confirm_similar=True).status_code == 201


def test_rename_is_checked_too(runtime):
    s, c = runtime
    a = create(c, "Alpha")
    b = create(c, "beta")
    r = rename(c, b["name"], "ALPHA")
    assert r.status_code == 409 and r.json()["error_code"] == "PROJECT_NAME_SIMILAR"
    assert s.db.one("SELECT display_name FROM projects WHERE name=?", b["name"])["display_name"] is None
    # its own name in another case / width is fine (only other projects count)
    assert rename(c, a["name"], "ａｌｐｈａ").is_success
    assert c.put(f"/v1/projects/{b['name']}/display-name", headers=ADMIN,
                 json={"display_name": "Alpha", "confirm_similar": True}).is_success
    assert s.db.one("SELECT display_name FROM projects WHERE name=?", a["name"])["display_name"] == "ａｌｐｈａ"


def test_mcp_create_project(runtime):
    s, c = runtime
    create(c, "lab")
    member(c, s, BOB, "member", ["lab"])
    _, bob = agent_key(s, BOB)

    async def run():
        async with mcp_runtime(s) as m:
            mcp_rpc(m, bob, "initialize", protocolVersion="2025-03-26", capabilities={},
                    clientInfo=dict(name="test", version="1"))
            tools = {t["name"]: t for t in mcp_rpc(m, bob, "tools/list")["tools"]}
            spec = tools["create_project"]
            assert "confirm_similar" in spec["inputSchema"]["properties"]
            assert "必须先把返回的提示原样告诉用户" in spec["description"] and "明确说" in spec["description"]
            res, err = mcp_call(m, bob, "create_project", name="example project")
            assert err and "PROJECT_NAME_SIMILAR" in str(res) and NOT_MEMBER in str(res)
            assert "admin" not in str(res) and "@example.org" not in str(res)
            res, err = mcp_call(m, bob, "create_project", name="Lab")
            assert err and "已加入项目" in str(res)
            made, err = mcp_call(m, bob, "create_project", name="example project", confirm_similar=True)
            assert not err and made["display_name"] == "example project"
    asyncio.run(run())


def test_web_page_has_the_second_step():
    page = chinese(open("server/static/admin.html", encoding="utf-8").read())
    for text in ("function similarNotice", "继续创建", "打开项目", "confirm_similar: true", "继续使用"):
        assert text in page, text


# ---- the page: 新建项目 dialog (the same notice serves the first-run form, the old side form and 改名)

import os  # noqa: E402
from pathlib import Path  # noqa: E402

from playwright.sync_api import expect, sync_playwright  # noqa: E402

from test_proj_label_create import DESKTOP, PHONE, open_page  # noqa: E402

VIEWPORTS = pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["1280x590", "390x844"])
SHOTS = os.environ.get("PROJ_SIMILAR_SHOTS")


def shot(page, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SHOTS) / name))


def same_buttons(page):
    """The notice's buttons are the page's normal buttons: same height, radius and font as 取消."""
    ref = page.locator("#wbCancel")
    css = "e => [e.getBoundingClientRect().height, getComputedStyle(e).borderRadius, getComputedStyle(e).fontSize]"
    want = ref.evaluate(css)
    for b in page.locator("#wbCreateError button").all():
        assert b.evaluate(css) == want, (b.inner_text(), want)


def fits(page):
    assert page.evaluate("document.documentElement.scrollWidth") <= page.viewport_size["width"]
    dlg = page.locator("#wbCreateDlg").bounding_box()
    for b in page.locator("#wbCreateDlg button, #wbCreateError span").filter(visible=True).all():
        box = b.bounding_box()
        assert box["x"] >= dlg["x"] - 0.5 and box["x"] + box["width"] <= dlg["x"] + dlg["width"] + 0.5, b.inner_text()


@VIEWPORTS
def test_page_non_member_confirms(runtime, viewport):
    s, c = runtime
    bob = member(c, s, BOB, "member", [])
    tag = "desktop" if viewport is DESKTOP else "390"
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, bob, viewport)
        try:
            page.click("#wbMenuBtn")
            page.click("#bProjNew")
            page.fill("#wbName", "example project")
            page.click("#wbCreate button[type=submit]")
            note = page.locator("#wbCreateError .similarNote")
            expect(note).to_contain_text("名称与「默认项目」相似。请项目负责人添加您，或换一个名称新建。")
            expect(note.get_by_role("button", name="打开项目")).to_have_count(0)
            expect(note.get_by_role("button", name="继续创建")).to_be_visible()
            same_buttons(page)
            fits(page)
            shot(page, f"similar-not-member-{tag}.png")
            assert s.db.one("SELECT COUNT(*) n FROM projects WHERE creator_email=?", BOB)["n"] == 0
            note.get_by_role("button", name="继续创建").click()
            expect(page.locator("#wbCreateDlg")).to_be_hidden()
            expect(page.locator("#projSel option:checked")).to_have_text("example project")
            assert s.db.one("SELECT COUNT(*) n FROM projects WHERE creator_email=?", BOB)["n"] == 1
            assert not errors, errors
        finally:
            browser.close()


@VIEWPORTS
def test_page_member_opens_it(runtime, viewport):
    s, c = runtime
    lab = create(c, "Lab Two")
    create(c, "其他项目")
    alice = member(c, s, ALICE, "member", [lab["name"], "default"])
    tag = "desktop" if viewport is DESKTOP else "390"
    with sync_playwright() as pw:
        browser, page, errors = open_page(pw, c, alice, viewport)
        try:
            page.click("#wbMenuBtn")
            page.click("#bProjNew")
            page.fill("#wbName", "ＬＡＢ　ｔｗｏ")
            page.click("#wbCreate button[type=submit]")
            note = page.locator("#wbCreateError .similarNote")
            expect(note).to_contain_text("已加入项目「Lab Two」")
            expect(note.get_by_role("button", name="继续创建")).to_be_visible()
            same_buttons(page)
            fits(page)
            shot(page, f"similar-member-{tag}.png")
            note.get_by_role("button", name="打开项目").click()
            expect(page.locator("#wbCreateDlg")).to_be_hidden()
            expect(page.locator("#projSel option:checked")).to_have_text("Lab Two")
            # typing a new name clears the notice
            page.click("#wbMenuBtn")
            page.click("#bProjNew")
            page.fill("#wbName", "lab two")
            page.click("#wbCreate button[type=submit]")
            expect(note).to_be_visible()
            page.fill("#wbName", "实验二组")
            expect(page.locator("#wbCreateError")).to_be_empty()
            page.click("#wbCreate button[type=submit]")
            expect(page.locator("#wbCreateDlg")).to_be_hidden()
            assert s.db.one("SELECT COUNT(*) n FROM projects WHERE archived_at IS NULL")["n"] == 4   # nothing merged
            assert not errors, errors
        finally:
            browser.close()
