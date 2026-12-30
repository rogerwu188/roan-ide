"""Offline dashboard checks, with synthetic identities and no actual credentials."""
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from page_source import STATIC, serve_words
from test_admin_members_browser import MOCK, URL

# Keep the language runtime intact, including generated dialog and tooltip text.
HTML = (STATIC / "admin.html").read_text(encoding="utf-8")

DATA = f"""
const keys = [{{id:"samplesite", name:"Helpdesk", hint:"…0000", today_requests:128, today_tokens:43680,
               today_usd:0.3928, running:1, concurrency:5, last_used_at:"2026-12-23T13:55:00Z"}}];
data["admin/openai-entry"] = {{
  keys, models:["auto","codex/gpt-5","claude/claude-sonnet-4","support"],
  permitted_models:["auto","codex/gpt-5","codex/gpt-5-mini","claude/claude-sonnet-4","support"],
  mappings:[{{name:"support",target:"codex/gpt-5",updated_at:"2026-12-23T08:20:00Z"}}],
  hours:[{{hour:"2026-12-23T13:00:00Z",requests:128,success_rate:1,first_ms_median:565,input_tokens:32000,output_tokens:11680}}],
  requests:Array.from({{length:25}}, () => ({{at:"2026-12-23T13:55:00Z",key_name:"Helpdesk",model:"codex/gpt-5",
    adapter:"codex",machine:"{3:d}#",queue_ms:88,first_ms:410,total_ms:1230,input_tokens:132,output_tokens:42,status:200}}))
}};
data["admin/openai-entry/tasks"] = {{
  keys:[{{id:"demo2",name:"Automation",project:"demo",today_requests:27,today_tokens:103200,
         today_usd:1.0462,last_used_at:"2026-12-23T13:40:00Z"}}],
  models:["auto","claude-code","codex"],projects:[{{name:"demo",display_name:"Demo"}}]
}};
data["admin/openai-entry/try"] = {{choices:[{{message:{{content:"Hello!"}}}}]}};
data["admin/openai-entry/keys"] = {{...keys[0],key:"placeholder-only"}};
"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch(channel="chrome")
        yield b
        b.close()


def check_width(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.evaluate("""() => [...document.querySelectorAll('#aePage, #aePage *')]
        .filter(n => n.clientWidth && n.scrollWidth > n.clientWidth + 2).map(n => n.id || n.tagName)""") == []


@pytest.mark.parametrize("locale", ["zh-CN", "en-US"])
@pytest.mark.parametrize("width", [1440, 1024, 390, 360])
def test_public_api(browser, width, locale):
    ctx = browser.new_context(viewport={"width": width, "height": 844 if width <= 390 else 900},
                              locale=locale, offline=True, service_workers="block")
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(e.message))
    page.add_init_script(MOCK + DATA)
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body=HTML) if r.request.url == URL else serve_words(r) or r.abort())
    page.goto(URL + "#apientry")
    expect(page.locator('#menu [data-v="apientry"]')).to_have_text("Public API" if locale == "en-US" else "对外 API")
    english = locale == "en-US"
    expect(page.locator("#aeModes strong")).to_have_text(
        ["Model requests", "Task submission"] if english else ["模型调用", "任务提交"])
    expect(page.locator("#aeTest").locator("..").locator("h2")).to_have_text("Test a request" if english else "在线调试")
    banner = page.locator("#aeRisk")
    expect(banner.locator("strong")).to_have_text(
        "Before you use subscription accounts" if english else "使用订阅账号前请了解")
    expect(banner.locator("p")).to_have_text(
        "Serving an external API from Claude or ChatGPT subscription accounts may not comply with the provider’s terms, "
        "and the account may be restricted or banned. Prefer connecting with official desktop tools such as Codex and Claude."
        if english else "用 Claude、ChatGPT 订阅账号对外提供 API，可能不符合服务商的使用条款，账号有被限制或封号的可能。请优先使用 Codex、Claude 等官方桌面工具接入。")
    expect(banner.locator("button")).to_have_count(0)
    expect(page.locator("#aePage .mast + #aeRisk")).to_have_count(1)
    for mode in ("model", "task"):
        if mode == "task":
            page.locator(".aeMode[value=task]").click()
            expect(page.locator("#aeNew")).to_be_empty()
        expect(page.locator("#aeKeys")).to_contain_text("Helpdesk" if mode == "model" else "Automation")
        expect(banner).to_be_visible()
        check_width(page)
        if directory := os.environ.get("PUBLIC_API_SHOTS"):
            page.evaluate("document.querySelector('#pages').scrollTop=0;window.scrollTo(0,0)")
            page.screenshot(path=Path(directory) / f"{mode}-{width}-{locale}.png")
        for protocol in ("Anthropic", "OpenAI"):
            page.select_option("#aeProtocol", protocol)
            for lang in ("Node", "Python", "curl"):
                page.locator("#aeLang button", has_text=lang).click()
                example = page.inner_text("#aeCode")
                path = ("anthropic/v1/messages" if protocol == "Anthropic" else "openai/v1/chat/completions")
                if mode == "task":
                    path = "v1/" + path.replace("/v1/", "/")
                assert "YOUR_API_KEY" in example and "https://admin.invalid/" + path in example
                if lang == "Python":
                    compile(example, "sample", "exec")
        page.fill("#aePrompt", "Hello")
        page.click("#aeSend")
        expect(page.locator("#aeResult")).to_contain_text("Hello!")
        assert page.evaluate("write[2].mode") == mode and page.evaluate("!('key' in write[2])")
        if mode == "model":
            expect(page.locator("#aeRequests .aeRow")).to_have_count(20)
            page.click("#aeMore")
            expect(page.locator("#aeRequests .aeRow")).to_have_count(25)
            page.click("#aeOpenKey")
            expect(page.locator("#aeKeyDialog [role=switch]")).to_have_count(0)            # no 只走 API: the policy decides
            assert "封号" not in page.inner_text("#aeKeyDialog") and "banned" not in page.inner_text("#aeKeyDialog")
            expect(page.locator("#aeAllowedText")).to_have_text("All models" if english else "全部模型")
            page.click("#aeAllowed summary")
            check_width(page)
            if directory:
                page.screenshot(path=Path(directory) / f"create-{width}-{locale}.png")
            page.fill("#aeName", "Example")
            page.click("#aeCreate")
            expect(page.locator("#aeNew code")).to_be_visible()
            assert page.evaluate("[write[2].account, write[2].allowed_models]") == [None, []]
            check_width(page)
            assert "placeholder-only" not in page.inner_text("#aeCode")
        else:
            page.click("#aeOpenKey")
            expect(page.locator("#aeProject")).to_have_value("demo")
            expect(page.locator("#aeAllowed")).to_be_hidden()
            page.click("#aeCancel")
    ctx.close()
    assert not errors


def test_the_models_of_a_key_are_ticked_not_typed(browser):
    ctx = browser.new_context(viewport={"width": 360, "height": 800}, locale="zh-CN", offline=True, service_workers="block")
    page = ctx.new_page()
    page.add_init_script(MOCK + DATA + """
        keys[0].allowed_models = ["codex/gpt-5", "codex/gone"];
    """)
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body=HTML) if r.request.url == URL else serve_words(r) or r.abort())
    page.goto(URL + "#apientry")
    page.click("#aeOpenKey")
    text, ticks = page.locator("#aeAllowedText"), page.locator("#aeAllowedList label")
    expect(page.locator("#aeForm input[type=text]")).to_have_count(1)            # the name; no model is typed
    expect(text).to_have_text("全部模型")
    page.click("#aeAllowed summary")
    # every model the site may use, also one that no machine could answer this minute
    assert ticks.all_inner_texts() == ["全部模型", "自动选择（auto）", "codex/gpt-5", "codex/gpt-5-mini（现在不可用）", "claude/claude-sonnet-4", "support"]
    expect(ticks.nth(0).locator("input")).to_be_checked()
    ticks.nth(3).click(); ticks.nth(1).click()
    expect(ticks.nth(0).locator("input")).not_to_be_checked()
    expect(text).to_have_text("codex/gpt-5-mini（现在不可用）、自动选择（auto）")
    check_width(page)
    page.fill("#aeName", "Example")
    page.click("#aeCreate")
    expect(page.locator("#aeKeyDialog")).to_be_hidden()
    assert page.evaluate("write[2].allowed_models") == ["codex/gpt-5-mini", "auto"] and page.evaluate("'account' in write[2]") is False
    page.click("#aeOpenKey")
    expect(text).to_have_text("全部模型")                                         # the next key starts afresh
    page.click("#aeCancel")
    page.locator("#aeKeys .aeRow").first.get_by_role("button", name="编辑").click()
    expect(text).to_have_text("codex/gpt-5、codex/gone（本站已停用）")
    page.click("#aeAllowed summary")
    ticks.nth(0).click()                                                         # back to all of them
    expect(text).to_have_text("全部模型")
    assert [t.is_checked() for t in page.locator("#aeAllowedList input").all()] == [True] + [False] * 6
    page.click("#aeCreate")
    expect(page.locator("#aeKeyDialog")).to_be_hidden()
    assert page.evaluate("write[2].allowed_models") == []
    ctx.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_the_interface_test_has_a_window(browser, width):
    """2026-12-25 「测试页面没看见呢」: its card is far down the page. 2026-12-26 「我点击了开始测试，页面没有任何响应」:
    the results lay below the screen. Now a window, opened from the top; the test goes on when it is closed."""
    ctx = browser.new_context(viewport={"width": width, "height": 800}, locale="zh-CN", offline=True, service_workers="block")
    page, loads = ctx.new_page(), []

    def test_page(r):
        loads.append(1)
        r.fulfill(content_type="text/html", body="""<p>test</p><button onclick="parent.postMessage({type: 'api-test-new-key'}, location.origin)">new</button>
            <script>const say = o => parent.postMessage({type: 'api-test-progress', ...o}, location.origin)</script>""")
    page.add_init_script(MOCK + DATA)
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body=HTML) if r.request.url == URL
               else test_page(r) if "/admin/api-test" in r.request.url else serve_words(r) or r.abort())
    page.goto(URL + "#apientry")
    page.click('#aeModes [value="task"]')           # the card belongs to the other of the two
    expect(page.locator("#aeProbe")).to_be_hidden()
    window, top, card = (page.locator(x) for x in ("#aeProbeDlg", "#aeProbeTop", "#aeProbeOpen"))
    expect(top).to_have_text("接口测试")
    expect(window).to_be_hidden()
    assert top.bounding_box()["y"] < 200 and not loads
    top.click()
    expect(page.locator("#aeProbeFrame")).to_be_visible()
    inner = page.frame_locator("#aeProbeFrame").locator("p")
    expect(inner).to_have_text("test")
    box = page.locator("#aeProbeFrame").bounding_box()
    assert box["width"] >= min(1300, width) and box["y"] + box["height"] <= 801 and box["height"] > 600, box
    check_width(page)
    frame = next(f for f in page.frames if "/admin/api-test" in f.url)
    frame.evaluate("say({total: 9, done: 6, failed: 0, running: true})")
    page.click("#aeProbeClose")
    expect(window).to_be_hidden()
    expect(top).to_have_text("测试中 6 / 9")          # it goes on, and says so
    page.click('#aeModes [value="model"]')
    expect(card).to_have_text("查看进度")
    expect(page.locator("#aeProbeNote")).to_have_text("测试中 6 / 9")
    frame.evaluate("say({total: 9, done: 9, failed: 1, running: false})")
    expect(top).to_have_text("接口测试")
    expect(card).to_have_text("查看结果")
    expect(page.locator("#aeProbeNote")).to_have_text("已测试 9 / 9，失败 1 次")
    card.click()
    expect(inner).to_be_visible()
    assert len(loads) == 1                          # the same page, nothing started again
    page.keyboard.press("Escape")
    expect(window).to_be_hidden()
    page.click('#aeModes [value="task"]')
    top.click()
    page.frame_locator("#aeProbeFrame").locator("button").click()   # a site without a key: made from here
    expect(page.locator("#aeKeyDialog")).to_be_visible()
    ctx.close()
