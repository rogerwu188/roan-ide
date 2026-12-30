"""项目设置 · 待合并 in /admin at 1280 and 390: nothing overflows or overlaps. Synthetic data, a local
server thread on 127.0.0.1, headless Chrome; no network."""
import os
import re
import threading
import time

import pytest

from test_cont_quota_acceptance import ADMIN, PROJECT, register, rt  # noqa: F401
from test_merge_queue import person, run

playwright = pytest.importorskip("playwright.sync_api")

LAYOUT = """() => {
  const bad = [], root = document.documentElement;
  if (root.scrollWidth > root.clientWidth + 1) bad.push('page ' + root.scrollWidth);
  for (const box of [document.querySelector('#wbMerge'), document.querySelector('#wbLead')]) {
    for (const n of box.querySelectorAll('*')) {
      if (!n.offsetParent) continue;
      const r = n.getBoundingClientRect(), p = (n.closest('.mrRow') || box).getBoundingClientRect();
      if (r.width && (r.right > p.right + 1 || r.left < p.left - 1)) bad.push('overflow ' + n.tagName);
    }
  }
  for (const act of document.querySelectorAll('#wbMerge .mrAct, #wbLead .wbLine, #wbLead .mrMember')) {
    const kids = [...act.children].filter(k => k.offsetParent);
    for (let i = 0; i < kids.length; i++) for (let j = i + 1; j < kids.length; j++) {
      const a = kids[i].getBoundingClientRect(), b = kids[j].getBoundingClientRect();
      if (a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1)
        bad.push('overlap ' + kids[i].textContent + '/' + kids[j].textContent);
    }
  }
  return bad;
}"""


MEMBERS = """() => {
  const bad = [], root = document.documentElement;
  if (root.scrollWidth > root.clientWidth + 1) bad.push('page ' + root.scrollWidth);
  for (const row of document.querySelectorAll('#mList .mrow')) {
    const b = row.getBoundingClientRect();
    for (const n of row.querySelectorAll('*')) {
      if (!n.offsetParent) continue;
      const x = n.getBoundingClientRect();
      if (x.width && (x.right > b.right + 1 || x.left < b.left - 1)) bad.push('overflow ' + n.tagName + '.' + n.className);
    }
  }
  return bad;
}"""


@pytest.fixture
def served(rt):
    import uvicorn
    s, c, _ = rt
    people = {n: person(c, s, f"{n}@example.invalid", "admin" if n == "boss" else "member") for n in ("lead", "bob", "boss")}
    s.project_roles.set_lead(s.db, PROJECT, "lead@example.invalid", "test", s.now())
    bob = people["bob"][1]
    run(c, bob, title="登录页加验证码")
    # bob creates his own project (he leads it) and shares it with the lead of the other one
    assert c.post("/v1/projects", headers=people["bob"][0], json={"name": "bob-own"}).status_code == 201
    assert c.post("/v1/projects/bob-own/members", headers=people["bob"][0],
                  json={"email": "lead@example.invalid"}).is_success
    run(c, bob, title="导出报表支持 CSV 和 Excel 两种格式，并在列表页增加导出按钮" * 2, head="c" * 40)
    server = uvicorn.Server(uvicorn.Config(s.app, host="127.0.0.1", port=0, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    try:
        yield s, f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(10)


def open_drawer(p):
    if p.locator("#wbProjBtn").is_visible():
        p.click("#wbProjBtn")
    else:
        p.click("#wbMenuBtn")
        p.locator("#wbMenu").get_by_text(re.compile("^(项目设置|Project settings)$")).click()


@pytest.mark.parametrize("who", ["lead", "bob", "boss"])
def test_merge_box_layout(served, who):
    s, base = served
    # Chrome's singleton socket path must stay short; the run directory is the user's own runtime dir
    env = {**os.environ, "TMPDIR": os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TMPDIR", "")}
    with playwright.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(channel="chrome", env=env)
        except Exception as e:   # no Chrome on this machine
            pytest.skip(f"chrome unavailable: {type(e).__name__}")
        try:
            for width in (1280, 390):
                ctx = browser.new_context(viewport={"width": width, "height": 900}, is_mobile=width == 390,
                                          has_touch=width == 390, service_workers="block")
                ctx.add_cookies([{"name": s.SESSION_COOKIE, "value": f"{who}@example.invalid", "url": base}])
                ctx.add_init_script(f"localStorage.setItem('ar_project', '{PROJECT}')")
                p = ctx.new_page()
                errors = []
                p.on("pageerror", lambda e: errors.append(e.message))
                p.goto(base + "/admin#workbench")
                p.wait_for_selector("#wbProjBtn, #wbMenuBtn", state="attached", timeout=15000)
                p.wait_for_timeout(1500)
                open_drawer(p)
                p.wait_for_selector("#wbMerge .mrRow", timeout=10000)
                assert p.locator("#wbMerge .mrRow").count() == 2
                assert p.evaluate(LAYOUT) == [], width
                text = p.inner_text("#wbMerge")
                assert "@" not in text and "@" not in p.inner_text("#wbLead")
                if who == "bob":
                    assert p.locator("#wbMerge h3").inner_text() == "我的任务 · 合并状态" and "待负责人合并" in text
                    assert p.locator("#wbMerge button").count() == 0
                else:
                    assert "待合并 2" in text
                    row = p.locator("#wbMerge .mrRow").first
                    row.get_by_role("button", name="退回").click()
                    row.get_by_role("button", name="确认退回").click()
                    assert "请填写退回原因" in row.inner_text()
                    row.locator("input").fill("缺少单元测试")
                    assert p.evaluate(LAYOUT) == [], width
                team = p.inner_text("#wbLead")
                assert "未设负责人" not in team
                assert "项目成员" in team
                if who == "lead":
                    assert p.locator("#wbLead .wbRoleTag").inner_text() == "项目负责人" and p.locator("#wbLead button", has_text="转让负责人").count() == 1
                    assert p.locator("#wbLead button", has_text="共享").count() == 1
                if who == "bob":
                    assert p.locator("#wbLead .wbRoleTag").count() == 0 and p.locator("#wbLead button", has_text="共享").count() == 0
                if who == "boss":
                    assert p.locator("#wbLead select").count() == 1
                    p.goto(base + "/admin#members")
                    p.wait_for_selector("#mList .mrow .chip", timeout=15000)
                    assert p.evaluate(MEMBERS) == [], width
                    text = p.inner_text("#mList")
                    assert "synth-cq · 负责人" in text and "bob-own · 负责人" in text
                    assert "系统角色" in p.inner_text("#membersCard .mthead") if width == 1280 else True
                    assert "项目创建者默认为负责人，可共享项目。" in p.inner_text("#membersCard .mroles")
                assert not errors, errors
                ctx.close()
        finally:
            browser.close()


PICK = """() => {
  const box = document.querySelector('#wbLead'), row = box.querySelector('.leadPick'), bad = [];
  const [sel, btn] = row.children, s = sel.getBoundingClientRect(), b = btn.getBoundingClientRect();
  if (Math.abs(s.height - b.height) > .5) bad.push('height ' + s.height + '/' + b.height);
  if (btn.scrollWidth > btn.clientWidth + 1 || btn.scrollHeight > btn.clientHeight + 1) bad.push('button text cut');
  // the longest option, measured in the select's own font, with room for the arrow
  const c = document.createElement('canvas').getContext('2d'); c.font = getComputedStyle(sel).font;
  const need = Math.max(...[...sel.options].map(o => c.measureText(o.text).width));
  if (need + 24 > s.width) bad.push('option cut ' + need + '/' + s.width);
  if (box.previousElementSibling.querySelector('#wbProjectTitle') === null) bad.push('not under the project name');
  return bad;
}"""
WORDS = {"zh": ("项目负责人", "选择负责人", "指定负责人", "更换负责人"),
         "en": ("Project lead", "Choose a lead", "Set lead", "Change lead"),
         "ko": ("프로젝트 책임자", "책임자 선택", "책임자 지정", "책임자 변경"),
         "es": ("Responsable", "Elegir responsable", "Asignar responsable", "Cambiar responsable")}


def test_no_lead_picks_nobody_and_same_names_show_the_email(served):
    s, base = served
    s.db.run("UPDATE members SET name='Maintainer' WHERE email IN ('lead@example.invalid','bob@example.invalid')")
    env = {**os.environ, "TMPDIR": os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TMPDIR", "")}
    shots = os.environ.get("LEAD_SHOTS")   # a directory: keep a picture of each state
    with playwright.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(channel="chrome", env=env)
        except Exception as e:   # no Chrome on this machine
            pytest.skip(f"chrome unavailable: {type(e).__name__}")
        try:
            for lang, (title, choose, assign, change) in WORDS.items():
                for width in (1280, 390):
                    at = f"{lang} {width}"
                    s.db.run("DELETE FROM project_leads WHERE project=?", PROJECT)
                    ctx = browser.new_context(viewport={"width": width, "height": 900}, is_mobile=width == 390,
                                              has_touch=width == 390, service_workers="block")
                    ctx.add_cookies([{"name": s.SESSION_COOKIE, "value": "boss@example.invalid", "url": base}])
                    ctx.add_init_script(f"localStorage.setItem('ar_project', '{PROJECT}');localStorage.setItem('ar_lang', '{lang}')")
                    p = ctx.new_page()
                    p.goto(base + "/admin#workbench")
                    p.wait_for_selector("#wbProjBtn, #wbMenuBtn", state="attached", timeout=15000)
                    p.wait_for_timeout(1500)
                    if p.locator("#wbProjBtn").is_visible():
                        p.click("#wbProjBtn")
                    else:
                        p.evaluate("document.querySelector('#wbProjBtn').click()")
                    p.wait_for_selector("#wbLead .leadPick", timeout=10000)
                    assert lang != "zh" or "未设负责人，合并提醒发给管理员" in p.inner_text("#wbLead")
                    sel, btn = p.locator("#wbLead select"), p.locator("#wbLead .leadPick button")
                    assert p.locator("#wbLead h3").first.inner_text() == title, at
                    options = sel.locator("option").all_inner_texts()
                    assert options[0] == choose and sel.input_value() == "", at
                    assert btn.inner_text() == assign and btn.is_disabled(), at
                    assert {"Maintainer · lead@example.invalid", "Maintainer · bob@example.invalid"} <= set(options), at
                    assert [o for o in options if "@" in o and not o.startswith("Maintainer")] == [], at
                    if lang != "zh":
                        assert not re.search("[一-鿿]", p.inner_text("#wbLead")), at
                    p.wait_for_timeout(300)
                    if shots:
                        p.screenshot(path=f"{shots}/{lang}-{width}-none.png")
                    assert p.evaluate(PICK) == [] and p.evaluate(LAYOUT) == [], (at, p.evaluate(PICK))
                    sel.select_option(label="Maintainer · bob@example.invalid")
                    assert btn.is_enabled(), at
                    sel.select_option("")
                    assert btn.is_disabled(), at
                    sel.select_option(label="Maintainer · bob@example.invalid")
                    btn.click()
                    p.wait_for_function("t => document.querySelector('#wbLead .leadPick button')?.textContent === t", arg=change)
                    assert s.project_roles.lead_email(s.db, PROJECT) == "bob@example.invalid", at
                    assert choose not in sel.locator("option").all_inner_texts() and btn.is_enabled(), at
                    assert sel.locator("option:checked").inner_text() == "Maintainer · bob@example.invalid", at
                    if shots:
                        p.screenshot(path=f"{shots}/{lang}-{width}-set.png")
                    assert p.evaluate(PICK) == [] and p.evaluate(LAYOUT) == [], (at, p.evaluate(PICK))
                    ctx.close()
        finally:
            browser.close()
