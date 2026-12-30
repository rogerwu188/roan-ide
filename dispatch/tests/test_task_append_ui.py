"""D24. Offline admin DOM and HTTP contract. No service, worker, login or persistent profile."""
import shutil
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from test_workbench_layout import launch_chrome
from page_source import chinese


HTML = chinese((Path(__file__).parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))
# Keep the shipped API, navigation, refresh and form handlers. Replace only account boot.
PAGE = HTML.split("  (async () => {  // boot:")[0] + """
  document.getElementById("bootStatus").remove();
  $("#login").hidden = true;
  myEmail = "author@example.invalid";
  board = {need:[], done:[], run:["a","b"].map(id => ({id, title:"任务 "+id, status:"running"}))};
  fetchedWorkers(); lastWorkers = [{heartbeat_age_s:0,adapters:["codex","claude_code"]}];
  window.ui = {openTask, openDetail, tdRefresh, renderSlots, clearTaskAccount, bDetails, taskDetail};
})();
</script></body></html>"""


def task(tid):
    return dict(id=tid, title="任务 " + tid, project="demo", kind="run", status="running",
                prompt="原始指令", session_key="session-" + tid, can_append=True, append_reason="", additions=[])


def addition(number, prompt, state="pending", reply="", reason=""):
    return dict(id=number, prompt=prompt, state=state, reply=reply, reason=reason)


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        executable = shutil.which("google-chrome") or shutil.which("chromium") or pw.chromium.executable_path
        options = {"args": ["--disable-background-networking"]}
        if Path(executable).is_file():
            instance = pw.chromium.launch(executable_path=executable, **options)
        else:
            instance = launch_chrome(pw, **options)
        try:
            yield instance
        finally:
            instance.close()


@pytest.fixture
def app(browser):
    page = browser.new_page(viewport={"width": 1280, "height": 820}, service_workers="block", locale="zh-CN")
    state = SimpleNamespace(page=page, tasks={i: task(i) for i in ("a", "b", "next")},
                            posts=[], held=[], mode="", receipts={}, read_error=False)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda msg: errors.append("prompt logged") if "合成指令" in msg.text else None)

    def handle(route):
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "append.invalid":
            return route.abort()
        if url.path == "/admin":
            return route.fulfill(content_type="text/html", body=PAGE)
        if request.method != "GET":
            state.posts.append((request.method, url.path, request.post_data_json))
        if url.path == "/v1/tasks" and request.method == "POST":
            return route.fulfill(json={"id": "next"})
        if not url.path.startswith("/v1/tasks/"):
            return route.abort()
        tid, _, action = url.path.removeprefix("/v1/tasks/").partition("/")
        t = state.tasks[tid]
        if not action:
            return route.fulfill(status=503 if state.read_error else 200, json={} if state.read_error else t)
        if action == "events/recent":
            return route.fulfill(json={"events": []})
        if action == "cancel":
            t.update(status="cancelled", can_append=False)
            return route.fulfill(json={"ok": True})
        if action == "messages":
            return route.fulfill(json={"id": "next"})
        assert action == "append"
        body = request.post_data_json
        assert set(body) == {"prompt", "idempotency_key"} and body["idempotency_key"]
        if state.mode == "sealed":
            t.update(can_append=False, append_reason="工位已结束接收")
            return route.fulfill(status=409, json={"detail": dict(error_code="SEALED", error_msg="已封口，不能追加")})
        if state.mode == "invalid":
            return route.fulfill(json={"task_id": "other", "created": True})
        key = (tid, body["idempotency_key"])
        created = key not in state.receipts
        if created:
            state.receipts[key] = addition(len(t["additions"]) + 1, body["prompt"])
            t["additions"].append(state.receipts[key])
        receipt = dict(task_id=tid, addition=state.receipts[key], created=created)
        if state.mode == "lost":
            return route.abort()
        if state.mode == "slow":
            state.held.append((route, receipt))
            return
        return route.fulfill(json=receipt)

    page.route("**/*", handle)
    page.goto("https://append.invalid/admin")
    yield state
    page.context.close()
    assert not errors


def open_task(page, tid="a"):
    page.evaluate("id => ui.openTask(id)", tid)
    expect(page.locator("#tdTitle")).to_have_text("任务 " + tid)


def test_multiple_explicit_appends_and_individual_receipts(app):
    page = app.page
    app.tasks["a"].pop("session_key")
    page.evaluate("ui.openDetail('a')")
    page.click("#dAppend")
    expect(page.locator("#tdSend")).to_be_hidden()
    field, send = page.locator("#tdAppendMsg"), page.locator("#tdAppendGo")
    expect(field).to_be_editable()
    field.fill("  \n")
    expect(send).to_be_disabled()
    field.fill("合成指令一")
    field.press("Enter")
    field.press_sequentially("A")
    assert app.posts == []
    send.dblclick()
    rows = page.locator("#tdAppendList li")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("等待工位接收")
    expect(rows.first).not_to_contain_text("完成")
    expect(field).to_have_value("")
    field.fill("合成指令二")
    send.click()
    expect(rows).to_have_count(2)
    assert [(method, path, body["prompt"]) for method, path, body in app.posts] == [
        ("POST", "/v1/tasks/a/append", "合成指令一\nA"), ("POST", "/v1/tasks/a/append", "合成指令二")]
    assert len(app.receipts) == 2
    first, second = app.tasks["a"]["additions"]
    first.update(state="received")
    second.update(state="failed", reason="工位失联")
    field.fill("尚未提交")
    page.evaluate("ui.tdRefresh()")
    expect(rows.first).to_contain_text("工位已接收，当前步骤结束后可处理")
    expect(rows.first).not_to_contain_text("完成")
    expect(rows.last).to_contain_text("追加 #2")
    expect(rows.last).to_contain_text("处理失败")
    expect(rows.last).to_contain_text("工位失联")
    expect(field).to_be_focused()
    first.update(state="done", reply="第一条的结果\n第二行")
    app.tasks["a"].update(status="succeeded", can_append=False, result={"final_text": "原单结果"})
    page.evaluate("ui.tdRefresh()")
    expect(rows.first).to_contain_text("追加 #1")
    expect(rows.first).to_contain_text("已完成")
    expect(rows.first).to_contain_text("第一条的结果")
    expect(rows.last).not_to_contain_text("第一条的结果")
    expect(page.locator("#tdResult")).to_have_text("原单结果")
    expect(field).to_have_value("尚未提交")
    expect(send).to_be_disabled()
    assert "合成指令" not in page.evaluate("JSON.stringify(localStorage)")
    assert "合成指令" not in page.evaluate("JSON.stringify([...ui.bDetails.values()])")
    assert "合成指令" not in page.locator("#tdSteps, #tdGroups, #tdAppendHint").evaluate_all(
        "nodes => nodes.map(n => n.textContent).join('')")


def test_lost_response_reload_and_idempotent_retry(app):
    page = app.page
    open_task(page)
    app.mode = "lost"
    page.fill("#tdAppendMsg", "合成指令")
    page.click("#tdAppendGo")
    expect(page.locator("#tdAppendHint")).to_contain_text("提交状态未知")
    app.mode = ""
    page.reload()
    open_task(page)
    expect(page.locator("#tdAppendMsg")).to_have_value("合成指令")
    expect(page.locator("#tdAppendGo")).to_have_text("重试追加")
    assert len(app.posts) == 1
    page.click("#tdAppendGo")
    expect(page.locator("#tdAppendHint")).to_contain_text("已跳过重复提交")
    expect(page.locator("#tdAppendList li")).to_have_count(1)
    expect(page.locator("#tdAppendMsg")).to_have_value("")
    assert app.posts[0] == app.posts[1]
    assert "合成指令" not in page.evaluate("JSON.stringify(sessionStorage)")
    # The same text after a confirmed receipt is a new, explicit instruction.
    page.fill("#tdAppendMsg", "合成指令")
    page.click("#tdAppendGo")
    expect(page.locator("#tdAppendList li")).to_have_count(2)
    assert app.posts[1] != app.posts[2]


def test_slow_post_switch_and_draft_isolation(app):
    page = app.page
    open_task(page)
    app.mode = "slow"
    page.fill("#tdAppendMsg", "合成指令甲")
    with page.expect_request("**/a/append"):
        page.evaluate("() => { const f = document.querySelector('#tdAppendForm'); f.requestSubmit(); f.requestSubmit(); }")
    expect(page.locator("#tdAppendGo")).to_be_disabled()
    page.locator("#tdGroups button", has_text="任务 b").click()
    field = page.locator("#tdAppendMsg")
    expect(field).to_be_editable()
    expect(field).to_have_value("")
    field.fill("乙的草稿")
    assert len(app.held) == len(app.posts) == 1
    route, receipt = app.held.pop()
    route.fulfill(json=receipt)
    page.wait_for_function("!JSON.stringify(sessionStorage).includes('合成指令甲')")
    expect(field).to_have_value("乙的草稿")
    expect(page.locator("#tdAppendList")).to_be_empty()
    expect(page.locator("#tdAppendHint")).to_be_empty()
    open_task(page)
    expect(field).to_have_value("")
    expect(page.locator("#tdAppendList")).to_contain_text("合成指令甲")
    field.fill("甲的新草稿")
    page.reload()
    open_task(page, "b")
    expect(field).to_have_value("乙的草稿")
    open_task(page)
    expect(field).to_have_value("甲的新草稿")
    page.evaluate("ui.clearTaskAccount()")
    expect(field).to_have_value("")
    assert "草稿" not in page.evaluate("JSON.stringify(sessionStorage)")


def test_refresh_can_overtake_receipt_without_regressing_progress(app):
    page = app.page
    open_task(page)
    app.mode = "slow"
    page.fill("#tdAppendMsg", "合成指令")
    with page.expect_request("**/a/append"):
        page.click("#tdAppendGo")
    route, receipt = app.held.pop()
    app.tasks["a"]["additions"] = [addition(1, "合成指令", "done", "单条结果")]
    page.evaluate("ui.tdRefresh()")
    rows = page.locator("#tdAppendList li")
    expect(rows.first).to_contain_text("单条结果")
    expect(page.locator("#tdAppendGo")).to_be_disabled()
    route.fulfill(json=receipt)  # earlier pending receipt arrived after the done snapshot
    expect(page.locator("#tdAppendMsg")).to_have_value("")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("单条结果")
    assert len(app.posts) == 1


def test_browser_storage_failure_keeps_receipts_and_prevents_unsafe_retry(app):
    page = app.page
    app.tasks["a"]["additions"] = [addition(1, "已处理", "done", "仍可读")]
    open_task(page)
    page.fill("#tdAppendMsg", "本地草稿")
    page.evaluate("""() => {
        const name = Object.keys(sessionStorage).find(k => k.startsWith('ar_task_append_v1:'));
        sessionStorage.setItem(name, '{');
    }""")
    page.reload()
    open_task(page)
    expect(page.locator("#tdAppendWhy")).to_contain_text("无法读取")
    expect(page.locator("#tdAppendGo")).to_be_disabled()
    expect(page.locator("#tdAppendList")).to_contain_text("仍可读")
    open_task(page, "b")
    page.evaluate("() => { Storage.prototype.setItem = () => { throw Error('quota'); }; }")
    page.fill("#tdAppendMsg", "新草稿")
    page.click("#tdAppendGo")
    expect(page.locator("#tdAppendHint")).to_contain_text("尚未发送")
    expect(page.locator("#tdAppendMsg")).to_have_value("新草稿")
    assert not app.posts


def test_rejection_preserves_draft_and_legacy_step_is_explicit(app):
    page = app.page
    open_task(page)
    app.mode = "sealed"
    page.fill("#tdAppendMsg", "追加草稿")
    page.click("#tdAppendGo")
    expect(page.locator("#tdAppendHint")).to_contain_text("已封口，不能追加")
    expect(page.locator("#tdAppendWhy")).to_have_text("工位已结束接收")
    expect(page.locator("#tdAppendMsg")).to_have_value("追加草稿")
    expect(page.locator("#tdAppendGo")).to_be_disabled()
    expect(page.locator("#tdMsg")).to_have_value("")
    assert len(app.posts) == 1
    legacy = app.tasks["b"]
    for key in ("can_append", "append_reason", "additions"):
        del legacy[key]
    open_task(page, "b")
    expect(page.locator("#tdAppendWhy")).to_contain_text("不支持追加指令")
    expect(page.locator("#tdAppendForm")).to_be_hidden()
    page.fill("#tdMsg", "明确新建续单")
    page.locator("#tdSend button").click()
    expect(page.locator("#tdTitle")).to_have_text("任务 next")
    assert app.posts[1:] == [("POST", "/v1/tasks/b/messages", {"prompt": "明确新建续单"})]
    open_task(page)
    expect(page.locator("#tdAppendMsg")).to_have_value("追加草稿")


def test_fail_closed_on_unreadable_data_or_missing_permission(app):
    page = app.page
    open_task(page)
    app.mode = "invalid"
    page.fill("#tdAppendMsg", "未确认的草稿")
    page.click("#tdAppendGo")
    expect(page.locator("#tdAppendHint")).to_contain_text("提交状态未知")
    app.read_error = True
    page.evaluate("ui.tdRefresh()")
    expect(page.locator("#tdAppendWhy")).to_contain_text("详情加载失败")
    expect(page.locator("#tdAppendGo")).to_be_disabled()
    app.read_error = False
    t = app.tasks["a"]
    for change in (dict(status="leased"), dict(status="queued"), dict(kind="inbox"),
                   dict(can_append="true"), dict(additions=None), dict(additions=[{}])):
        app.tasks["a"] = t | change
        page.evaluate("ui.tdRefresh()")
        expect(page.locator("#tdAppendGo")).to_be_disabled()
    app.tasks["a"] = {k: v for k, v in t.items() if k not in ("additions", "append_reason")} | {"can_append": False}
    page.evaluate("ui.tdRefresh()")
    expect(page.locator("#tdAppendForm")).to_be_hidden()
    expect(page.locator("#tdAppendMsg")).to_have_value("")
    app.tasks["a"] = t
    page.evaluate("ui.tdRefresh()")
    expect(page.locator("#tdAppendMsg")).to_have_value("未确认的草稿")
    assert len(app.posts) == 1


@pytest.mark.parametrize("width", [320, 375, 1280])
def test_text_only_limits_and_layout(app, width):
    page = app.page
    page.set_viewport_size({"width": width, "height": 780})
    app.tasks["a"].update(worker_label="演示工位", title="任务 a")
    markup = '<img src=x onerror="throw 1"><a href="javascript:alert(1)">链接</a>'
    app.tasks["a"]["additions"] = [addition("a-1", markup, "done", "x" * 16000),
                                   addition("a-2", "中文", "failed", markup, markup)]
    open_task(page)
    expect(page.locator("#tdAppendList img, #tdAppendList a")).to_have_count(0)
    expect(page.locator("#tdAppendList li").first).to_contain_text(markup)
    expect(page.locator(".appendReply").first).to_contain_text("x" * 16000)
    expect(page.locator(".appendReason")).to_have_text(markup)
    field, send = page.locator("#tdAppendMsg"), page.locator("#tdAppendGo")
    field.fill("中" * 7999 + "🌍")
    expect(send).to_be_enabled()
    expect(page.locator("#tdAppendCount")).to_contain_text("8000 / 8000")
    field.fill("中" * 8001)
    expect(send).to_be_disabled()
    assert page.locator("#tdView, .tdBody, #tdAppend, #tdAppendList, #tdSend").evaluate_all(
        "nodes => nodes.every(n => n.scrollWidth <= n.clientWidth + 1)")
    assert page.locator("#tdTitle").evaluate("title => title.scrollWidth <= title.clientWidth + 1")
    field.fill("保留")
    app.tasks["a"]["additions"] = [addition(i, "内容") for i in range(1, 33)]
    page.evaluate("ui.tdRefresh()")
    expect(send).to_be_disabled()
    expect(page.locator("#tdAppendWhy")).to_contain_text("32 条")
    assert not app.posts


def test_queue_labels_and_counts(app):
    # Compare the whole vocabulary, including the fault and fixed-admission tables merged into TEXT.
    from server import continuation, queue_view, site_plan

    reasons = [dict(queue_reason=k, count=1) for k in queue_view.TEXT if k]
    reasons += [dict(queue_reason="awaiting_lease", detail=k, count=1)
                for k in (queue_view.ORIGIN_NOT_CLAIMING, queue_view.CAPACITY_EXHAUSTED,
                          queue_view.CAPABILITY_MISSING, queue_view.NOT_TRANSFERABLE)]
    reasons += [dict(queue_reason="awaiting_lease", detail="handoff_" + key, count=1)
                for key in continuation.REASONS]
    # Match the additional localized labels supplied by slot_queue.summarize.
    for group in reasons:
        if group["queue_reason"] in site_plan.REASONS:
            zh, en = site_plan.words(group["queue_reason"], SimpleNamespace(plan=SimpleNamespace(limit=3)))
            group.update(label=zh, label_en=en)
    snapshot = dict(total=3, running=2, queued=len(reasons), queue_reasons=reasons, machines=[])
    page = app.page
    page.evaluate("s => ui.renderSlots(s)", snapshot)
    lines = page.locator("#slotWarn > .qWarn > span:not(.qHint)").all_text_contents()
    assert len(lines) == len(reasons) + 1 and "原因待确认" not in lines[0]
    by_code = {r.get("detail") or r["queue_reason"]: line for r, line in zip(reasons, lines[1:])}
    assert "前序任务未推送新提交" in by_code["parent_not_delivered"]
    assert "同会话顺序" in by_code["session_busy"]
    assert "等待工位接收任务" in by_code["awaiting_lease"]
    assert "可用工位已满" in by_code["slots_full"]
    assert queue_view.TEXT["checkout_unsupported"] in by_code["checkout_unsupported"]
    assert "已放宽" not in by_code["handoff_unclaimed"]
    assert not [code for code, line in by_code.items() if "原因待确认" in line]
    assert page.locator("#slotCount").text_content() == f"总 3 · 运行中 2 · 排队 {len(reasons)}"
    page.evaluate("s => ui.renderSlots(s)", snapshot | {"queued": 1})
    expect(page.locator("#slotWarn")).to_contain_text("排队原因暂不可用")
    page.evaluate("s => ui.renderSlots(s)", snapshot | {"queued": 1, "queue_reasons": [
        dict(queue_reason="future_reason", count=1)]})
    expect(page.locator("#slotWarn")).to_contain_text("原因待确认")


def test_private_fields_filtered_on_every_board_write_and_access_loss(app):
    page = app.page
    output = dict(id="file", name="报告.txt", size=3, status="ready")
    app.tasks["a"].update(outputs=[output], additions=[addition(1, "私密记录")], append_reason="私密原因")
    private = {"additions", "append_reason", "can_append"}

    def check_cache(name):
        cached = page.evaluate("ui.bDetails.get('a').t")
        assert private.isdisjoint(cached)
        assert cached["outputs"][0]["name"] == name

    assert private.isdisjoint(page.evaluate("ui.taskDetail('a')"))
    check_cache("报告.txt")
    output["name"] = "详情.txt"
    open_task(page)
    check_cache("详情.txt")
    page.fill("#tdAppendMsg", "保留草稿")
    output["name"] = "刷新.txt"
    page.locator("#tdOutputs .outputHead button").click()
    expect(page.locator("#tdOutputs")).to_contain_text("刷新.txt")
    check_cache("刷新.txt")
    page.evaluate("ui.openDetail('a')")
    expect(page.locator("#dOutBox")).to_contain_text("刷新.txt")
    page.route("**/v1/tasks/a", lambda route: route.fulfill(status=403, json={}), times=1)
    page.evaluate("ui.tdRefresh()")
    for selector in ("#tdAppendList", "#tdOutputs", "#dOutBox"):
        expect(page.locator(selector)).to_be_empty()
    expect(page.locator("#tdAppendMsg")).to_have_value("")
    expect(page.locator("#dAppend")).to_be_hidden()
    assert not page.evaluate("ui.bDetails.has('a')")
    page.evaluate("ui.tdRefresh()")
    expect(page.locator("#tdAppendMsg")).to_have_value("保留草稿")


def test_old_detail_cannot_restore_files_after_account_change(app):
    page = app.page
    old = dict(app.tasks["a"], additions=[addition(1, "旧账号记录")],
               outputs=[dict(id="file", name="旧账号.txt", size=3, status="ready")])
    open_task(page)
    held = []
    page.route("**/v1/tasks/a", held.append, times=3)
    page.evaluate("""() => {
        window.pending = Promise.allSettled([ui.openDetail('a'), ui.tdRefresh(), ui.taskDetail('a', 0)]);
    }""")
    for _ in range(100):
        if len(held) == 3:
            break
        page.wait_for_timeout(20)
    assert len(held) == 3
    page.evaluate("ui.clearTaskAccount()")
    open_task(page)
    page.evaluate("ui.openDetail('a')")
    for route in held:
        route.fulfill(json=old)
    page.evaluate("window.pending.then(() => true)")
    for selector in ("#tdAppendList", "#tdOutputs", "#dOutBox"):
        expect(page.locator(selector)).to_be_empty()
    assert "旧账号" not in page.evaluate("JSON.stringify(ui.bDetails.get('a'))")


def test_continue_from_finished_result_without_existing_session(app):
    app.tasks["a"].update(status="succeeded", session_key=None, can_append=False,
                          result={"final_text": "第一版"})
    page = app.page
    open_task(page)
    expect(page.locator("#tdResult")).to_have_text("第一版")
    page.locator("#tdNext").get_by_text("继续修改").click()
    expect(page.locator("#tdMsg")).to_be_focused()
    page.fill("#tdMsg", "更新第二版")
    page.click("#tdSend button")
    expect(page.locator("#tdTitle")).to_have_text("任务 next")
    assert app.posts == [("POST", "/v1/tasks", dict(continue_from="a", prompt="更新第二版", source="admin"))]


@pytest.mark.parametrize("change", [False, True])
def test_retry_with_same_or_other_adapter_in_detail(app, change):
    app.tasks["a"].update(status="failed", can_append=False, adapter="codex", repo="https://example.org/test.git")
    page = app.page
    open_task(page)
    page.locator("#tdNext button").filter(has_text="重试" if change else "重新提交").first.click()
    expect(page.locator("#askDlg")).to_be_visible()
    page.click("#askYes")
    expect(page.locator("#tdTitle")).to_have_text("任务 next")
    assert len(app.posts) == 1
    method, path, body = app.posts[0]
    assert (method, path) == ("POST", "/v1/tasks")
    assert body["adapter"] == ("claude_code" if change else "codex")
    assert body["prompt"] == "原始指令" and body["repo"] == app.tasks["a"]["repo"]


def test_cancel_from_detail_requires_confirmation(app):
    page = app.page
    open_task(page)
    page.click("#tdStop")
    page.click("#askNo")
    assert not app.posts
    page.click("#tdStop")
    page.click("#askYes")
    expect(page.locator("#tdStop")).to_be_hidden()
    assert [p[:2] for p in app.posts] == [("POST", "/v1/tasks/a/cancel")]


def test_task_notices_preserve_user_text(app):
    original = "任务已结束，不能追加到原单；请用 continue_from 续单"
    app.tasks["a"].update(
        status="failed", can_append=False, append_reason=original,
        prompt=original, result={"final_text": original}, error_code="RUN_TIMEOUT",
        failure={"code": "RUN_TIMEOUT", "text": "运行超时", "next": "可把任务拆小，或调大运行时限后重派"},
        task_type="coding", execution_route="工位 · 按派单策略（中转按量计费）",
        receipts=[
            dict(type="waiting", reason="heavy_limit", wait_reason_text="重任务名额已满（2/2）", waited_s=20),
            dict(type="waiting", reason="no_executor", waited_s=30,
                 wait_reason_text="终端 A 额度用尽，预计 15:00 恢复，恢复后自动接单"),
        ],
    )
    page = app.page
    open_task(page)
    expect(page.locator("#tdAppendWhy")).to_have_text("任务已结束，请新建后续任务。")
    expect(page.locator("#tdFacts")).to_contain_text("请拆分任务或延长运行时限后重试。")
    expect(page.locator("#tdRoute")).to_contain_text("按调度策略")
    for selector in ("#tdPrompt", "#tdResult"):
        expect(page.locator(selector)).to_have_text(original)
    page.click("#tdRaw")
    expect(page.locator("#dMeta")).to_contain_text("请拆分任务或延长运行时限后重试。")
    expect(page.locator("#dMeta")).to_contain_text("按调度策略")

    receipts = page.locator("#dReceipts")
    expect(receipts).to_contain_text("高负载任务已达上限（2/2）")
    expect(receipts).to_contain_text("终端 A 额度已用完，预计 15:00 恢复，恢复后自动接收任务")
    expect(receipts).to_contain_text("已等待 30 秒")
