"""Exercise the real task detail refresh and form handlers with a narrow phone viewport."""
from playwright.sync_api import expect
from test_task_append_ui import PAGE, app, browser, open_task  # noqa: F401


def test_ide_summary_has_no_detail_or_action_buttons(app):
    page = app.page
    html = PAGE.replace("window.ui = {", 'myRole = "admin"; window.ui = {feedItem,')
    page.route("https://append.invalid/admin", lambda route: route.fulfill(content_type="text/html", body=html))
    page.reload()
    page.evaluate("""() => {
      const row = ui.feedItem({id:"private", redacted:true, title:"IDE 对话", submitter:"Alice",
        project:"demo", worker_label:"W12", actual_model:"model-a", token_usage:{total_tokens:579},
        status:"succeeded", kind:"run", created_at:"2026-12-12T13:38:00Z"});
      document.querySelector("#feed").replaceChildren(row);
    }""")
    row = page.locator('[data-id="private"]')
    for text in ("IDE 对话", "Alice", "W12", "model-a", "579 Token", "已完成"):
        expect(row).to_contain_text(text)
    expect(page.locator("#feed button, #feed a")).to_have_count(0)


def test_phone_actions_and_switch(app):
    page = app.page
    page.set_viewport_size({"width": 390, "height": 800})
    app.tasks["a"].update(ide_live="chat", can_append=False)
    data = dict(online=False, state="ready", messages=[dict(role="assistant", text="<b>hello</b>")],
                approvals=[], operationStatus=None)
    posts = []

    def serve(route):
        if route.request.method == "POST":
            posts.append(route.request.post_data_json)
            data.update(approvals=[], operationStatus="received")
            return route.fulfill(status=202, json=dict(id=posts[-1]["id"], seq=len(posts)))
        route.fulfill(json=data)

    page.route("**/v1/live/chat/remote*", serve)
    open_task(page)
    panel = page.locator("#tdIde")
    text = page.locator("#tdIdeText")
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("<b>hello</b>")
    expect(panel).to_contain_text("电脑离线")
    expect(text).to_be_disabled()
    data.update(online=True, approvals=[dict(requestId="r", text="Allow reading a file?")])
    page.evaluate("ui.tdRefresh()")
    expect(text).to_be_editable()
    panel.get_by_text("允许一次").click()
    expect(panel).to_contain_text("电脑已收到")
    assert posts[0]["type"] == "remote.approval" and posts[0]["decision"] == "allow"
    text.fill("hello there")
    page.locator("#tdIdeSend").click()
    expect(text).to_have_value("")
    assert posts[1]["type"] == "remote.message" and posts[1]["text"] == "hello there"
    assert posts[0]["id"] != posts[1]["id"]
    assert panel.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
    open_task(page, "b")
    expect(panel).to_be_hidden()
    expect(page.locator("#tdIdeLog")).to_be_empty()
