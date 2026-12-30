"""the 第三方 API section of 「接入模型订阅号」 and a media task's detail, in a real Chromium page against the
real scheduler (temp DB, local fake S3 and local fake upstream; synthetic names and keys; no network, no billing).

Set MEDIA1_SHOTS=<dir> to also save the screenshots used in the delivery receipt.
"""
import asyncio
import os
import sys
import threading
import time
from pathlib import Path

import pytest

pw = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_s3 import FakeS3  # noqa: E402
from test_ai_account_window import browser  # noqa: E402,F401
from test_d23_outputs_verification import ACCESS, SECRET  # noqa: E402
from test_media1 import KEY, FakeUpstream  # noqa: E402
from test_workbench_layout import route  # noqa: E402

ADMIN = {"Authorization": "Bearer admin-media1-ui"}
SHOTS = os.environ.get("MEDIA1_SHOTS")


@pytest.fixture
def live(tmp_path, monkeypatch):
    fake, up = FakeS3(ACCESS, SECRET), FakeUpstream()
    creds = tmp_path / "s3.env"
    creds.write_text(f"- AccessKey: {ACCESS}\n- SecretKey: {SECRET}\n")
    for k, v in {"AGENT_RUNTIME_ENV_FILE": str(tmp_path / "none"), "AGENT_RUNTIME_API_KEY": "admin-media1-ui",
                 "AGENT_RUNTIME_DB": str(tmp_path / "test.db"), "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1",
                 "AGENT_RUNTIME_S3_ENDPOINT": fake.endpoint, "AGENT_RUNTIME_S3_CREDS": str(creds),
                 "AGENT_RUNTIME_PROJECT": "testproj"}.items():
        monkeypatch.setenv(k, v)
    from fastapi.testclient import TestClient
    from server import app as s
    from server import media
    monkeypatch.setattr(s, "_storage", None)
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")))
    for name, value in (("POLL_S", 0.0), ("TRUST_ENV", False)):
        monkeypatch.setattr(media, name, value)
    media._inflight.clear()
    c = TestClient(s.app)
    try:
        yield s, c, up, media
    finally:
        c.close()
        s.db.conn.close()
        fake.close()
        up.close()


def session(s, c, role):
    email = role + "-ui@example.org"
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role=role, invite=False, projects=["default"]))
    assert r.status_code == 201, r.text
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(role + "-ui"), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + role + "-ui", "X-AR-Session": "1"}


def open_tab(browser, c, auth, width, path="/admin#devices"):
    tab = browser.new_page(viewport={"width": width, "height": 900}, service_workers="block", locale="zh-CN")
    errors = []
    tab.on("pageerror", lambda e: errors.append(str(e)))
    tab.route("**/*", route(c, auth))
    tab.goto("http://testserver" + path)
    return tab, errors


def shot(tab, name):
    """A receipt screenshot with no e-mail address in it (the header's account line is replaced first)."""
    tab.evaluate("""for (const id of ['who', 'memberName']) {
      const e = document.getElementById(id); if (e && e.textContent) e.textContent = '管理员（账号已隐去）'; }""")
    assert "@" not in tab.evaluate("document.body.innerText")
    tab.screenshot(path=str(Path(SHOTS) / name), full_page=False)


def no_overflow(tab, dlg="#mediaApiDlg"):
    box = tab.locator(dlg).evaluate(
        "e => ({w: e.getBoundingClientRect().width, sw: e.scrollWidth, cw: e.clientWidth, vw: innerWidth})")
    assert box["w"] <= box["vw"] and box["sw"] <= box["cw"] + 1, box
    for sel in ("#mediaApiList", "#mApiResult", "#mediaApiForm"):
        assert tab.locator(sel).evaluate("e => e.scrollWidth <= e.clientWidth + 1"), sel
    bad = tab.locator(dlg + " *").evaluate_all(
        "els => els.filter(e => { const r = e.getBoundingClientRect(); return r.width && r.right > innerWidth + 1; }).length")
    assert bad == 0
    # the form's controls never overlap each other
    rects = tab.locator("#mediaApiForm input, #mediaApiForm button:not([hidden])").evaluate_all(
        "els => els.map(e => { const r = e.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom]; })")
    for i, a in enumerate(rects):
        for b in rects[i + 1:]:
            assert a[2] <= b[0] + 0.5 or b[2] <= a[0] + 0.5 or a[3] <= b[1] + 0.5 or b[3] <= a[1] + 0.5, (a, b)


@pytest.mark.parametrize("width", [1280, 390])
def test_admin_configures_third_party_api(live, browser, width):
    s, c, up, media = live
    auth = session(s, c, "admin")
    tab, errors = open_tab(browser, c, auth, width, "/admin#model-access")
    try:
        expect(tab.locator("#maAccounts")).to_be_visible(timeout=20000)
        tab.locator("#maAccounts").click()
        expect(tab.locator("#mediaApiSec")).to_be_visible(timeout=5000)
        expect(tab.locator("#mediaApiSummary")).to_contain_text("暂无通道")
        assert tab.locator("#gemGuide input:visible").count() == 0      # 接入模型订阅号 itself never asks for a credential
        tab.locator("#mediaApiOpen").click()
        expect(tab.locator("#mediaApiDlg")).to_be_visible()
        assert tab.locator("#mApiUrl").get_attribute("placeholder") == "例如 relay.example.com"
        tab.fill("#mApiName", "TeamRelay")
        tab.fill("#mApiUrl", up.url + "/admin")     # the admin page's own address, pasted whole
        tab.fill("#mApiKey", KEY)
        tab.click("#mApiTest")
        expect(tab.locator("#mApiResult")).to_contain_text("已连通", timeout=10000)
        expect(tab.locator("#mApiResult")).to_contain_text(f"已改用 {up.url} 作为接口地址")
        assert tab.locator("#mApiUrl").input_value() == up.url
        text = tab.locator("#mApiResult").inner_text()
        assert "图像 2" in text and "视频 3" in text and "gpt-image-2" in text and "seedance-2.0" in text
        no_overflow(tab)
        if SHOTS:
            shot(tab, f"media-api-form-{width}.png")
        tab.click("#mApiSave")
        expect(tab.locator("#mediaApiList .mApiRow")).to_have_count(1, timeout=10000)
        row = tab.locator("#mediaApiList .mApiRow").inner_text()
        assert "已设置" in row and "TeamRelay" in row and KEY not in row and up.url + " · " in row
        assert tab.locator("#mApiKey").input_value() == ""
        # the first channel opens one model of each kind; the others wait until an administrator ticks them
        video = tab.locator('#mediaApiList select[aria-label="视频默认模型"]')
        assert video.is_enabled() and video.locator("option").count() == 2 and "kling-v2-6" not in video.inner_text()
        tab.locator("#mApiClose").click()
        tab.locator("#aiClose").click()
        tab.locator("#mediaApiList .maAddModels summary").click()
        # Picking it removes it from the search results and adds it to the enabled rows.
        tab.locator('#mediaApiList .maMatches [data-model="kling-v2-6"] input[type=checkbox]').click()
        expect(tab.locator('#mediaApiList .maTable > [data-model="kling-v2-6"] input')).to_be_checked()
        tab.locator("#maModelsSave").click()
        expect(tab.locator("#maModelResult")).to_contain_text("已保存", timeout=5000)
        tab.locator("#maAccounts").click()
        tab.locator("#mediaApiOpen").click()
        tab.select_option('#mediaApiList select[aria-label="视频默认模型"]', "kling-v2-6")
        expect(tab.locator("#mApiResult")).to_contain_text("默认模型已保存", timeout=5000)
        assert c.get("/v1/media/providers", headers=ADMIN).json()["providers"][0]["default_video"] == "kling-v2-6"
        no_overflow(tab)
        if SHOTS:
            tab.locator("#mediaApiList").scroll_into_view_if_needed()
            shot(tab, f"media-api-saved-{width}.png")
        assert KEY not in tab.content()
        tab.locator("#mApiClose").click()
        expect(tab.locator("#gemGuide")).to_be_visible()       # back in the window, over the same page
        assert tab.evaluate("document.activeElement.id") == "mediaApiOpen"
        expect(tab.locator("#mediaApiSummary")).to_contain_text("已接入 1 条：TeamRelay")
        no_overflow(tab, "#gemGuide")
        tab.locator("#aiClose").click()
        expect(tab.locator("#gemGuide")).to_be_hidden()
        expect(tab.locator("#maAccounts")).to_be_focused()
        assert tab.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    finally:
        tab.context.close()
    assert not errors, errors


@pytest.mark.parametrize("width", [1280, 390])
def test_settings_page_opens_the_same_window(live, browser, width):
    s, c, up, media = live
    r = c.post("/v1/media/providers", headers=ADMIN, json={"name": "TeamRelay", "base_url": up.url, "api_key": KEY})
    assert r.status_code == 201, r.text
    tab, errors = open_tab(browser, c, session(s, c, "admin"), width, "/admin#settings")
    try:
        tab.locator('#setNav a[href="#settings/media"]').click()
        expect(tab.locator("#mediaApiCardSummary")).to_have_text(
            "1 条通道（TeamRelay）· 图像模型 2 个 · 视频模型 3 个", timeout=20000)
        tab.locator("#mediaApiCardOpen").click()
        expect(tab.locator("#mediaApiDlg")).to_be_visible()
        expect(tab.locator("#mediaApiList .mApiRow")).to_have_count(1)
        no_overflow(tab)
        tab.locator("#mApiClose").click()
        expect(tab.locator("#mediaApiDlg")).to_be_hidden()
        assert tab.evaluate("document.activeElement.id") == "mediaApiCardOpen"
        assert tab.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
        if SHOTS:
            tab.locator("#mediaApiCard").scroll_into_view_if_needed()
            shot(tab, f"media-api-settings-{width}.png")
    finally:
        tab.context.close()
    assert not errors, errors


def test_member_never_sees_the_section(live, browser):
    s, c, up, media = live
    auth = session(s, c, "member")
    tab, errors = open_tab(browser, c, auth, 1280, "/admin#workbench")
    try:
        tab.wait_for_timeout(1500)
        tab.evaluate("document.getElementById('gemGuide').showModal()")
        tab.wait_for_timeout(800)
        assert tab.locator("#mediaApiSec").is_hidden() and tab.locator("#mediaApiDlg").is_hidden()
        tab.evaluate("document.getElementById('gemGuide').close(); location.hash = 'settings'")
        tab.wait_for_timeout(500)
        assert tab.locator("#mediaApiCard").is_hidden()
    finally:
        tab.context.close()


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize("kind,model,category,quantity", [
    pytest.param("video", "MiniMax-H3", "视频", "1 段 · 5 秒", id="video"),
    pytest.param("image", "gpt-image-2", "图像", "1 张", id="image"),
])
def test_media_task_detail(live, browser, width, kind, model, category, quantity):
    s, c, up, media = live
    r = c.post("/v1/media/providers", headers=ADMIN, json={"name": "TeamRelay", "base_url": up.url, "api_key": KEY})
    assert r.status_code == 201, r.text
    up.plans[model] = ([0, 1, 2], "video" if kind == "video" else "url")
    options = {"duration": 5, "resolution": "480p"} if kind == "video" else {"aspect_ratio": "1:1"}
    out = c.post(f"/v1/media/{kind}", headers=ADMIN,
                 json={"prompt": "海边日落，镜头缓慢推进", "submitter": "设计组", **options})
    assert out.status_code == 201, out.text
    tid = out.json()["task_id"]
    end = time.monotonic() + 10
    while s.db.one("SELECT status FROM tasks WHERE id=?", tid)["status"] == "running" and time.monotonic() < end:
        step = threading.Thread(target=lambda: asyncio.run(media.run_due()))   # playwright owns this thread's loop
        step.start()
        step.join()
    auth = session(s, c, "admin")
    tab, errors = open_tab(browser, c, auth, width, "/admin#feed")
    try:
        item = tab.locator(f'#feed .item[data-id="{tid}"]')
        expect(item).to_be_visible(timeout=20000)
        expect(item.locator(".title")).to_have_text(f"媒体生成 · {category}：海边日落，镜头缓慢推进")
        item.click()

        def field(panel, label):
            term = tab.locator(panel).get_by_text(label, exact=True)
            return term.locator("xpath=following-sibling::dd[1]")

        expect(tab.locator("#tdLayer")).to_be_visible()
        expect(field("#tdRun", "执行线路")).to_be_visible()
        expect(field("#tdRun", "模型")).to_be_visible()
        expect(tab.locator("#tdResult")).to_be_visible()
        expect(field("#tdRun", "执行线路")).to_have_text("第三方 API · TeamRelay（按量计费）")
        expect(field("#tdRun", "模型")).to_have_text(model)
        generated = "1 段视频（5 秒）" if kind == "video" else "1 张图片"
        expect(tab.locator("#tdResult")).to_have_text(f"已生成 {generated}：TeamRelay · {model}")
        operation = "Txt2Video" if kind == "video" else "Txt2Img"
        created = f"第三方 API 已创建任务 tsk_0001（TeamRelay · {model} · {operation}）"
        expect(tab.locator("#tdSteps").get_by_text(created, exact=True)).to_be_visible()
        assert tab.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
        # The full media record is one click away from the task's running details.
        tab.locator("#tdLayer").get_by_role("button", name="原始记录", exact=True).click()
        expect(tab.locator("#detail #dMeta")).to_be_visible(timeout=10000)
        for label, value in (("任务编号", tid), ("终端", "第三方 API · TeamRelay"), ("类型", "媒体生成"),
                             ("接入", "TeamRelay"), ("模型", model), ("生成类别", category),
                             ("数量", quantity), ("上游任务", "tsk_0001 · 已完成")):
            expect(field("#dMeta", label)).to_be_visible()
            expect(field("#dMeta", label)).to_have_text(value)
        expect(field("#dMeta", "计费信息")).to_be_visible()
        billing = 'cost=1.33，usage={"total_tokens":1000}' if kind == "video" else "cost=1.33"
        expect(field("#dMeta", "计费信息")).to_have_text(billing)
        assert tab.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
        if SHOTS:
            tab.wait_for_timeout(400)
            shot(tab, f"media-{kind}-task-detail-{width}.png")
    finally:
        tab.context.close()
    assert not errors, errors
