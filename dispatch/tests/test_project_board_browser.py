"""项目页 in /admin at 1280 and 390. Synthetic data, a local server thread on 127.0.0.1, headless
Chrome; no network. PROJECT_BOARD_SHOTS=<dir> also writes screenshots."""
import os
import threading
import time
from pathlib import Path

import pytest

from test_cont_quota_acceptance import ADMIN, PROJECT, rt  # noqa: F401
from test_project_board import filled  # noqa: F401

playwright = pytest.importorskip("playwright.sync_api")
HASH = "#project=" + PROJECT
PAGE = '.page[data-page="project"]'

LAYOUT = """(sel) => {
  const bad = [], root = document.documentElement;
  for (const n of [root, document.querySelector('#pages')])
    if (n.scrollWidth > n.clientWidth + 1) bad.push('scroll ' + (n.id || 'page') + ' ' + n.scrollWidth + '>' + n.clientWidth);
  const shown = (n) => n.offsetParent && n.getBoundingClientRect().width;
  for (const page of document.querySelectorAll(sel)) {
    const p = page.getBoundingClientRect();
    for (const n of page.querySelectorAll('*')) {
      if (!shown(n)) continue;
      const r = n.getBoundingClientRect();
      if (r.right > p.right + 1 || r.left < p.left - 1) bad.push('overflow ' + n.tagName + '.' + n.className);
      if (n.matches('button, .st, .n') && n.scrollWidth > n.clientWidth + 1) bad.push('clipped ' + n.className + ' ' + n.textContent);
      const kids = [...n.children].filter(shown);
      for (let i = 0; i < kids.length; i++) for (let j = i + 1; j < kids.length; j++) {
        const a = kids[i].getBoundingClientRect(), b = kids[j].getBoundingClientRect();
        if (a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1)
          bad.push('overlap ' + kids[i].textContent.slice(0, 20) + '/' + kids[j].textContent.slice(0, 20));
      }
    }
  }
  return bad;
}"""


@pytest.fixture
def served(filled):  # noqa: F811
    import uvicorn
    s, c, people, ids = filled
    s.db.run("UPDATE tasks SET title=? WHERE id=?", "导出报表支持 CSV 和 Excel 两种格式，并在列表页增加导出按钮" * 3
             + "UnbrokenEnglishTitle" * 6, ids["amy_bad"])
    assert c.post("/v1/projects", headers=ADMIN, json={"name": "空项目"}).is_success
    server = uvicorn.Server(uvicorn.Config(s.app, host="127.0.0.1", port=0, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    try:
        yield s, f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}", ids
    finally:
        server.should_exit = True
        thread.join(10)


@pytest.fixture
def chrome():
    # Chrome's singleton socket path must stay short; the run directory is the user's own runtime dir
    env = {**os.environ, "TMPDIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"}
    with playwright.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(channel="chrome", env=env)
        except Exception as e:   # no Chrome on this machine
            pytest.skip(f"chrome unavailable: {type(e).__name__}")
        try:
            yield browser
        finally:
            browser.close()


def opened(chrome, s, base, who, width, hash_):
    ctx = chrome.new_context(viewport={"width": width, "height": 900}, is_mobile=width == 390,
                             has_touch=width == 390, service_workers="block")
    ctx.add_cookies([{"name": s.SESSION_COOKIE, "value": f"{who}@example.invalid", "url": base}])
    p = ctx.new_page()
    p.problems = []
    p.on("pageerror", lambda e: p.problems.append(e.message))
    p.goto(base + "/admin" + hash_)
    return p


def on_board(p, name=PROJECT):
    p.wait_for_selector("#pbTop:not([hidden])", timeout=15000)
    assert p.evaluate("decodeURIComponent(location.hash)") == "#project=" + name
    assert p.inner_text("#pbTitle") == name


def shot(p, name):
    if os.environ.get("PROJECT_BOARD_SHOTS"):
        out = Path(os.environ["PROJECT_BOARD_SHOTS"])
        out.mkdir(parents=True, exist_ok=True)
        height = p.evaluate("document.querySelector('#pages').scrollHeight + 80")
        size = p.viewport_size
        p.set_viewport_size({"width": size["width"], "height": max(900, height)})
        # the closed detail drawer is parked below the phone's viewport, which a full-page picture would include
        p.add_style_tag(content='#detail[aria-hidden="true"] { visibility: hidden; }')
        p.wait_for_timeout(300)
        p.screenshot(path=str(out / f"{name}.png"), full_page=True)
        p.set_viewport_size(size)


@pytest.mark.parametrize("width", [1280, 390])
def test_blocks_and_layout(served, chrome, width):
    s, base, ids = served
    p = opened(chrome, s, base, "lead", width, HASH)   # a shared address opens the page for a member account too
    on_board(p)
    top = p.inner_text("#pbTop")
    assert "运行中" in top and "排队" in top and "待合并" in top and "编程任务默认值" in top
    assert "负责人 lead · 成员 3 人" in p.inner_text("#pbLead")
    active = p.inner_text("#pbActive")
    assert "在跑的单" in active and "已运行" in active and "排队原因：" in active
    p.locator("#pbMembers .pbWho", has_text="bob").click()
    assert p.locator("#pbMembers .pbOrders .pbRow").count() == 7
    assert "待合并 5" in p.inner_text("#pbMerge") and p.locator("#pbMerge button", has_text="已合并").count() == 5
    row = p.locator(f'#pbDone .pbRow[data-id="{ids["nochange"]}"]')
    assert "未交付改动" in row.inner_text() and "失败" not in row.inner_text() and row.locator(".bad").count() == 0
    assert "执行器运行失败" in p.locator(f'#pbDone .pbRow[data-id="{ids["amy_bad"]}"] .bad').last.inner_text()
    assert "@" not in p.inner_text(PAGE)
    assert p.evaluate(LAYOUT, PAGE) == []
    same = p.evaluate("""() => [...document.querySelectorAll('#pbWindow button')].map(b => {
        const c = getComputedStyle(b); return c.height + ' ' + c.borderRadius; })""")
    assert len(set(same)) == 1
    shot(p, f"project-{width}")
    # an open 退回 form survives a repaint
    merge = p.locator("#pbMerge .mrRow").first
    merge.get_by_role("button", name="退回").click()
    merge.locator("input").fill("缺少单元测试")
    assert p.evaluate(LAYOUT, PAGE) == []
    p.locator('#pbWindow button[value="7d"]').click()
    p.wait_for_function("() => document.querySelector('#pbMembers .pbWho .n b').textContent === '3' && [...document.querySelectorAll('#pbMembers .pbWho .n b')].some(b => b.textContent === '6')")
    assert merge.locator("input").input_value() == "缺少单元测试"
    merge.get_by_role("button", name="确认退回").click()
    p.wait_for_function("() => document.querySelector('#pbMerge h2').textContent === '待合并 4'")
    # a row opens the existing detail drawer
    p.locator("#pbActive .pbRow").first.click()
    p.wait_for_selector("#detail.on")
    p.wait_for_function("() => document.querySelector('#dTitle').textContent.includes('在跑的单')")
    assert not p.problems, p.problems


@pytest.mark.parametrize("width", [1280, 390])
def test_empty_states_and_refusal(served, chrome, width):
    s, base, _ = served
    name = next(x["name"] for x in s.db.all("SELECT name FROM projects WHERE display_name='空项目'"))
    p = opened(chrome, s, base, "boss", width, "#project=" + name)
    p.wait_for_selector("#pbTop:not([hidden])", timeout=15000)
    text = p.inner_text(PAGE)
    for words in ("暂无运行中或排队中的任务", "暂无提交记录", "暂无待合并任务", "暂无已结束任务", "未指定负责人"):
        assert words in text
    assert p.evaluate(LAYOUT, PAGE) == []
    p = opened(chrome, s, base, "bob", width, "#project=" + name)
    p.wait_for_function("() => document.querySelector('#pbNote').textContent.includes('无项目权限')", timeout=15000)
    assert p.locator("#pbTop").is_hidden()


@pytest.mark.parametrize("width", [1280, 390])
def test_three_entries(served, chrome, width):
    s, base, _ = served
    p = opened(chrome, s, base, "boss", width, "#overview")
    p.click("#ovMore > summary")
    p.locator(f'#ovProjects .ovProj[data-project="{PROJECT}"]').click(timeout=15000)
    on_board(p)
    p.reload()   # the address stands on its own
    on_board(p)
    p.click("#pbBack")
    p.wait_for_selector("#ovBoard", state="visible")
    assert p.locator("#pbTitle").is_hidden() and p.locator("#pbDone .pbRow").count() == 0

    p.goto(base + "/admin#members")
    tag = p.locator("#mList .pbTags .chip", has_text=PROJECT).first
    tag.wait_for(timeout=15000)
    assert p.evaluate(LAYOUT, "#mList .mrow .mpj") == []
    shot(p, f"members-{width}")
    p.locator("#mList .mchips:visible").first.click()   # assigning projects still opens from the same place
    assert p.locator("#mList .mpop:visible input:checked").count() == 1
    p.keyboard.press("Escape")
    tag.click()
    on_board(p)

    p = opened(chrome, s, base, "bob", width, "")   # 工作台
    p.wait_for_selector("#wbTotals strong", state="visible", timeout=15000)
    p.click("#wbMenuBtn")
    p.locator("#pbOpen").click(timeout=15000)
    p.locator("#pbMenu button", has_text=PROJECT).click()
    on_board(p)
    text = p.inner_text("#pbMerge")
    assert "我的任务 · 合并状态" in text and p.locator("#pbMerge button").count() == 0
    assert p.evaluate(LAYOUT, PAGE) == []
    p.go_back()
    p.wait_for_selector("#wbMenuBtn", state="visible")
    shot(p, f"workbench-{width}")
    assert not p.problems, p.problems


def test_refreshes_every_30s_only_while_open(served, chrome):
    s, base, _ = served
    p = opened(chrome, s, base, "lead", 1280, "#workbench")
    p.wait_for_selector("#wbTotals strong", state="visible", timeout=15000)
    p.clock.install()
    seen = []
    p.on("request", lambda r: seen.append(r.url) if "/board?" in r.url else None)
    p.evaluate("h => { location.hash = h; }", HASH)
    on_board(p)
    first = len(seen)
    p.clock.run_for(31000)
    p.wait_for_timeout(300)
    assert len(seen) == first + 1
    p.evaluate("() => { location.hash = '#workbench'; }")
    p.wait_for_selector("#wbMenuBtn", state="visible")
    count = len(seen)
    p.clock.run_for(65000)
    p.wait_for_timeout(300)
    assert len(seen) == count
