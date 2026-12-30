"""Offline admin page with a controllable fetch stream, no external login or server."""
from test_task_append_ui import HTML, browser, task  # noqa: F401

from playwright.sync_api import expect

PAGE = HTML.split("  (async () => {  // boot:")[0] + """
  document.getElementById("bootStatus").remove();
  $("#login").hidden = true;
  myEmail = "author@example.invalid";
  newUi = true;
  document.body.classList.add("v1");
  window.opened = [];
  window.recent = [];
  apiKey = "test-key";
  window.fetch = async (url, options) => {
    if (!url.includes("/events?")) return new Response(JSON.stringify(
      url.includes("/events/recent") ? {events:recent, live_v1:true, cursor:9} : window.sample));
    if (options.headers.Authorization !== "Bearer test-key") throw Error("bad auth");
    return new Response(new ReadableStream({start(ctrl) {
      opened.push({url,ctrl,signal:options.signal});
      options.signal.addEventListener('abort', () => ctrl.close());
    }}));
  };
  window.sendFrame = (event, data, id) => {
    const raw = (id ? "id: " + id + "\\r\\n" : "") + "event: " + event + "\\r\\ndata: " +
      JSON.stringify(data) + "\\r\\n\\r\\n";
    for (const b of new TextEncoder().encode(raw)) opened.at(-1).ctrl.enqueue(Uint8Array.of(b));
  };
  window.ui = {openTask, openDetail, closeTask, closeDetail, tdRefresh, refreshDetail,
    closeWbDrawers, renderSide, openSide, clearTaskAccount,
    init() {board = {data:{}, need:[], run:[window.sample], done:[]};}};
})();
</script></body></html>"""


def test_stream_in_place_and_cleanup(browser):
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body=PAGE)
               if r.request.url.endswith("/admin") else r.abort())
    page.goto("https://live.invalid/admin")
    page.evaluate("t => {window.sample=t; ui.init()}", task("a"))
    for i, (op, refresh, close, selector) in enumerate([
        ("openTask('a')", "tdRefresh()", "closeTask()", "#tdSteps"),
        ("openDetail('a')", "refreshDetail()", "closeDetail()", "#dEvents"),
        ("openSide('a','run')", "renderSide()", "closeWbDrawers()", "#wbTaskBody"),
    ]):
        page.evaluate("ui." + op)
        page.wait_for_function(f"opened.length === {i+1}")
        assert page.evaluate("opened.at(-1).url") == "/v1/tasks/a/events?after=9"
        row = page.locator(selector + " .liveLine")
        page.evaluate("sendFrame('live', {message_id:'3.1', text:'你好', at:new Date().toISOString()})")
        expect(row.locator(".m")).to_have_text("你好")
        page.evaluate(f"window.oldRow = document.querySelector('{selector} .liveLine')")
        page.evaluate("ui." + refresh)
        page.evaluate("sendFrame('live', {message_id:'3.1', text:'你好，<b>世界</b>🌏'})")
        expect(row.locator(".m")).to_have_text("你好，<b>世界</b>🌏")
        assert not row.locator("b").count()
        page.evaluate("""sendFrame('stdout', {payload:{type:'item.completed',message_id:'3.1',
                       item:{type:'agent_message',text:'你好，世界！'}}}, 10)""")
        expect(row.locator(".m")).to_have_text("你好，世界！")
        page.evaluate("sendFrame('live', {message_id:'3.1', text:'过期内容'})")
        assert row.evaluate("el => el === window.oldRow && !el.classList.contains('writing')")
        expect(row.locator(".m")).to_have_text("你好，世界！")
        if i < 2:
            page.evaluate("""window.recent=[{id:10,kind:'stdout',ts:new Date().toISOString(),payload:{
                type:'item.completed',message_id:'3.1',item:{type:'agent_message',text:'你好，世界！'}}}]""")
            page.evaluate("ui." + refresh)
            assert row.evaluate("el => el === window.oldRow")
            expect(row).to_have_count(1)
            page.evaluate("window.recent=[]")
        page.evaluate("ui." + close)
        assert page.evaluate("opened.at(-1).signal.aborted")
        expect(row).to_have_count(0)
    page.context.close()
    assert not errors


def test_addition_output_responsive_and_live(browser):
    page = browser.new_page()
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body=PAGE)
               if r.request.url.endswith("/admin") else r.abort())
    page.goto("https://live.invalid/admin")
    text = "测" * 39 + "🌿" + "未截断"
    sample = task("a") | dict(additions=[
        dict(id="one", prompt=text, state="done", reply="完成"),
        dict(id="two", prompt="<b>第二条</b>", state="received")])
    page.evaluate("""t => {
        window.sample=t; ui.init();
        const say = text => ({type:"item.completed", item:{type:"agent_message",text}});
        window.recent = [say("主任务"), {...say("检查"),append:1,append_id:"one"},
          {...say("x".repeat(800)),append:1,append_id:"one"}].map((payload,i) =>
          ({kind:"stdout", id:i+1, ts:new Date().toISOString(), payload}));
        ui.openTask("a")
    }""", sample)
    page.wait_for_function("opened.length === 1")
    page.evaluate("""sendFrame("live", {message_id:"5.1",append:2,append_id:"two",text:"已开始"})""")
    for width in (1440, 1024, 390):
        page.set_viewport_size(dict(width=width, height=860))
        headers = page.locator("#tdSteps .outputAppend")
        expect(headers).to_have_count(2)
        expect(headers.first.locator("strong")).to_have_text("追加 1")
        expect(headers.first.locator("span")).to_have_text(text[:40])
        expect(headers.last.locator("span")).to_have_text("<b>第二条</b>")
        expect(headers.locator("b")).to_have_count(0)
        assert page.locator("#tdView,.tdBody,#tdSteps,.outputAppend,.tdStep,.tdStep .m").evaluate_all(
            "nodes => nodes.every(n => n.scrollWidth <= n.clientWidth + 1)")
    page.evaluate("""sendFrame("stdout", {payload:{type:"item.completed",item:{type:"agent_message",text:"第二条已完成"},
        message_id:"5.1",append:2,append_id:"two"}},10)""")
    expect(page.locator("#tdSteps .liveLine .m")).to_have_text("第二条已完成")
    page.evaluate("""window.recent.push({id:10, kind:"stdout",payload:{type:"item.completed",
        item:{type:"agent_message",text:"第二条已完成"},message_id:"5.1",append:2,append_id:"two"}});
        ui.tdRefresh()""")
    expect(page.locator("#tdSteps .outputAppend")).to_have_count(2)
    expect(page.locator("#tdSteps .liveLine")).to_have_count(1)
    page.context.close()


def test_workbench_and_detail_pair_running_steps(browser):
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body=PAGE)
               if r.request.url.endswith("/admin") else r.abort())
    page.goto("https://live.invalid/admin")
    page.evaluate("""t => {
        window.sample=t; ui.init();
        window.recent = [
          {type:"item.started",item:{type:"command_execution"}},
          {type:"item.started",item:{type:"command_execution",id:"c",command:"git diff <b>src</b>"}}
        ].map((payload,i) => ({kind:"stdout", id:i+1, ts:new Date().toISOString(), payload}));
        ui.openSide("a","run")
    }""", task("a"))
    page.wait_for_function("opened.length === 1")
    card = page.locator("#wbTaskBody")
    expect(card).to_contain_text("命令运行中 · git diff <b>src</b>")
    page.evaluate("""sendFrame("stdout", {payload:{type:"item.completed",
        item:{type:"command_execution",id:"c",exit_code:0}}},10)""")
    expect(card).to_contain_text("命令已完成 · git diff <b>src</b>")
    page.evaluate("ui.closeWbDrawers()")
    for i, (op, close, selector) in enumerate([
        ("openTask('a')", "closeTask()", "#tdSteps"),
        ("openDetail('a')", "closeDetail()", "#dEvents"),
    ]):
        page.evaluate("ui." + op)
        page.wait_for_function(f"opened.length === {i+2}")
        area = page.locator(selector)
        rows = area.locator(".toolStep .m")
        expect(area).to_contain_text("item.started")
        expect(rows).to_have_text(["命令运行中 · git diff <b>src</b>"])
        expect(rows.locator("b")).to_have_count(0)
        page.evaluate("""sendFrame("stdout", {payload:{type:"assistant", message:{content:[
            {type:"tool_use",name:"Read",id:"one",path:"lib/a.py"},
            {type:"tool_use",name:"Bash",id:"two",command:"pytest -q"}]}}},10);
            sendFrame("stdout", {payload:{type:"user",message:{content:[
            {type:"tool_result",tool_use_id:"two",is_error:true}]}}},11);
            sendFrame("stdout", {payload:{type:"item.completed",item:{type:"command_execution",id:"c",exit_code:0}}},12);
            sendFrame("stdout", {payload:{append:1,append_id:"a",type:"item.started",
                item:{type:"command_execution",id:"c",command:"git log"}}},13)""")
        expect(rows).to_have_text(["命令已完成 · git diff <b>src</b>", "Read运行中 · lib/a.py",
                                   "命令失败 · pytest -q", "命令运行中 · git log"])
        page.evaluate("ui." + close)
    page.context.close()
    assert not errors
