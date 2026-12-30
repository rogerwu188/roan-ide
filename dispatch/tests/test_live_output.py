"""Isolated CLI pipes, in-process HTTP/SQLite and the production SSE generator."""
import asyncio
import json
from types import SimpleNamespace

from adapters import codex_stream
from adapters.claude_code import ClaudeCodeAdapter
from adapters.codex import CodexAdapter
from adapters.gemini import GeminiAdapter
from server import live
from test_progress_notes import ADMIN, WORKER, claim, runtime  # noqa: F401
from worker.live import Draft, Publisher


def pump(cls, events):
    sent, snapshots = [], []

    async def emit(kind, obj):
        sent.append(obj)

    class Stream:
        def __init__(self):
            self.data = iter(("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events)).encode())

        async def read(self, n):
            b = next(self.data, None)
            return bytes([b]) if b is not None else b""

    a = cls(emit)
    a.draft = Draft(42, set, lambda: snapshots.append(a.draft.text))
    a.proc = SimpleNamespace(stdout=Stream())
    asyncio.run(a._pump_stdout())
    return sent, snapshots, a


def test_claude_split_codepoints_and_mixed_content(tmp_path, monkeypatch):
    def delta(kind, text):
        return dict(type="stream_event", event=dict(type="content_block_delta", delta=dict(type=kind, text=text)))

    def answer(text):
        return dict(type="assistant", message=dict(content=[dict(type="text", text=text)]))

    out, frames, a = pump(ClaudeCodeAdapter, [
        delta("text_delta", "早"), delta("thinking_delta", "private"), delta("input_json_delta", "args"),
        delta("text_delta", "安🌅"), answer("早安🌅"),
        dict(type="assistant", message=dict(content=[dict(type="tool_use", name="Read")])),
        dict(type="stream_event", event=dict(type="message_start")),
        delta("text_delta", "世界"), answer("世界"), dict(type="result", result="世界", usage={"input_tokens": 12})])
    assert frames == ["早", "早安🌅", "世界"]
    assert [e.get("message_id") for e in out] == ["42.1", None, "42.2", None]
    assert a.final_result()["final_text"] == "世界" and a.final["usage"] == {"input_tokens": 12}
    assert not a.diagnostic
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    for a.trusted in (True, False):
        assert "--include-partial-messages" in a.command(str(tmp_path), None)


def test_codex_legacy_and_native():
    out, frames, a = pump(CodexAdapter, [
        dict(msg=dict(type="agent_message_delta", delta="甲")),
        dict(msg=dict(type="agent_message", message="甲")),
        dict(method="item/agentMessage/delta", params=dict(itemId="m", delta="乙")),
        dict(type="item.completed", item=dict(type="command_execution", exit_code=0)),
        dict(method="item/agentMessage/delta", params=dict(itemId="m", delta="丙")),
        dict(type="item.completed", item=dict(type="agent_message", id="m", text="乙丙")),
        dict(type="turn.completed", usage={"input_tokens": 3, "output_tokens": 2})])
    assert frames == ["甲", "乙", "乙丙"]
    assert [e.get("message_id") for e in out] == ["42.1", None, "42.2", None]
    assert a.completed and a.final_result()["final_text"] == "乙丙"
    assert out[-1]["usage"] == {"input_tokens": 3, "output_tokens": 2}


def test_codex_rpc_keeps_tool_and_meter_and_filters_other_threads():
    out = []

    async def emit(kind, event):
        out.append(event)

    async def run():
        a = CodexAdapter(emit)
        a.draft = Draft(55, set, lambda: None)
        args = ["bin", "exec", "--json", "--sandbox", "workspace-write", "-c", "sandbox_workspace_write.network_access=false"]
        rpc = codex_stream.Turn(a, args, "thread")
        assert rpc.options["threadId"] == "thread" and rpc.options["approvalPolicy"] == "never"
        assert codex_stream.command(args)[-2:] == args[-2:]
        rpc.thread = "thread"

        async def notify(method, thread="thread", **fields):
            return await rpc.receive(dict(method=method, params=dict(threadId=thread, **fields)))

        await notify("turn/started")
        await notify("item/agentMessage/delta", "other", delta="private", itemId="m")
        assert not a.draft.text
        await notify("item/started", item=dict(type="commandExecution", id="t", command="pytest"))
        await notify("item/completed", item=dict(type="commandExecution", id="t", exitCode=0, aggregatedOutput="3 passed"))
        await notify("item/agentMessage/delta", delta="你好", itemId="m")
        assert a.draft.text == "你好"
        await notify("item/completed", item=dict(type="agentMessage", id="m", text="你好！"))
        for n in (20, 42):
            await notify("thread/tokenUsage/updated", tokenUsage=dict(total=dict(
                inputTokens=n, cachedInputTokens=3, outputTokens=4, reasoningOutputTokens=1)))
        assert await notify("turn/completed", turn=dict(status="completed"))
        assert a.last_text == "你好！" and a.completed
    asyncio.run(run())
    assert [o["type"] for o in out] == ["turn.started", "item.started", "item.completed", "item.completed", "turn.completed"]
    assert out[2]["item"]["aggregated_output"] == "3 passed"
    assert out[3]["message_id"] == "55.1"
    assert out[-1]["usage"] == dict(input_tokens=42, cached_input_tokens=3, output_tokens=4, reasoning_output_tokens=1)


def test_gemini_only_verified_main_and_sanitized():
    a = GeminiAdapter(None)
    a.draft = Draft(91, set, lambda: None)
    a._set_session("main-session")
    step = dict(step_index=2, step_type="agent_response", state="ACTIVE", text_delta="答案 main-session")
    a.on_json(dict(event="step_update", conversation_id="main-session", step_update=step))
    assert not a.draft.text
    a._prompt_written = a._prompt_delivered = True
    a.on_json(dict(event="step_update", conversation_id="foreign", step_update=step))
    assert not a.draft.text
    a.on_json(dict(event="step_update", conversation_id="main-session", step_update=step))
    assert a.draft.frame("t", "watch", 0)["text"] == "答案 [session]"
    a.on_json(dict(event="step_update", conversation_id="main-session", step_update=dict(step, state="DONE")))
    assert a._pending[-1]["message_id"] == "91.1" and not a.draft.text


def test_no_viewer_throttle_expiry_retry_and_old_server():
    p = Publisher()
    a = p.start("t", 21, lambda: {"native-123"})
    a.append("m", "甲" + "中文" * 4000)
    assert not p.frames(0)
    p.note({"live_tasks": {"other": "x"}}, 1)
    assert not p.frames(1)
    p.note({"live_tasks": {"t": "x"}}, 2)
    assert p.frames(2)[0]["text"] == "中文" * 4000
    a.append("m", "native-123")
    assert not p.frames(2.399)
    assert p.frames(2.4)[0]["text"].endswith("[session]")
    assert not p.frames(3)
    a.append("m", "再")
    assert not p.frames(7)
    p.note({"live_tasks": {"t": "y"}}, 8)
    a.reset()
    a.append("m", "新")
    assert p.frames(8)[0]["message_id"] == "21.2"
    b = p.start("t", 22, set)
    b.append("m", "新机")
    assert p.frames(9)[0]["message_id"] == "22.1"
    p.note({}, 10)
    p.note({"live_tasks": {"t": "y"}}, 9.5)
    assert not p.enabled and not p.frames(11)


def register(c, host):
    return c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", adapters=["claude_code"],
        features=["live_v1", "executor_view", "progress_notes"])).json()


def test_memory_only_fanout_auth_retry_and_completion(runtime, monkeypatch):
    s, c = runtime
    assert register(c, "one")["live_tasks"] == {}
    register(c, "two")
    task, _ = claim(c)
    tid = task["id"]
    url = f"/v1/tasks/{tid}/events"
    assert c.get(url).status_code == 401
    other = s.issue_client_key("other", "submitter", "program", None, None, project="other")[1]
    assert c.get(url, headers={"Authorization": "Bearer " + other}).status_code == 404
    hub = s.db.live
    assert not hub.rooms
    subs = [live.Listener() for _ in range(10)]
    for sub in subs:
        hub.watch(sub, s.get_task(tid, watching=True))
    assert not hub.watched("two:w", s.now())
    tickets = c.post("/w/heartbeat", headers=WORKER, json=dict(worker_id="one:w")).json()["live_tasks"]
    assert list(tickets) == [tid]
    mid = str(task["executor_lease"]) + ".1"
    frame = dict(task_id=tid, ticket=tickets[tid], message_id=mid, text="实时")
    body = dict(worker_id="one:w", frames=[frame])
    assert c.post("/w/live", headers=ADMIN, json=body).status_code == 401
    assert c.post("/w/live", headers=WORKER, json=dict(body, worker_id="two:w")).json()["live_tasks"] == {}
    assert not subs[0].ready.is_set()
    with monkeypatch.context() as mp:
        def forbidden(*a, **kw):
            raise AssertionError("live touched SQLite")
        mp.setattr(s.db.conn, "execute", forbidden)
        assert c.post("/w/live", headers=WORKER, json=body).is_success
        for sub in subs:
            line = hub.take(tid, sub, s.now())
            assert line.startswith(b"event: live\r\ndata: ") and len(line.splitlines()) == 3
            obj = json.loads(line.splitlines()[1][6:])
            assert obj["at"].endswith("Z") and obj["message_id"] == mid and obj["text"] == "实时"
    assert "实时" not in c.get(url+"/recent", headers=ADMIN).text
    assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(worker_id="one:w", events=[
        dict(kind="stdout", payload=dict(message_id=mid, type="assistant", message=dict(content=[])))])).is_success
    hub.publish("one:w", dict(frame, text="晚到"), s.now())
    assert not hub.take(tid, subs[0], s.now())
    assert c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id="one:w", status="failed", error_code="NO_PROGRESS")).is_success
    task2, _ = claim(c, "two", tid)
    assert not hub.watched("one:w", s.now())
    hub.watch(subs[0], s.get_task(tid, watching=True))
    hub.publish("one:w", frame, s.now())
    assert not hub.take(tid, subs[0], s.now())
    hub.publish("two:w", dict(frame, ticket=hub.watched("two:w", s.now())[tid],
                message_id=str(task2["executor_lease"])+".1"), s.now())
    assert hub.take(tid, subs[0], s.now()) and not hub.take(tid, subs[1], s.now())
    for sub in subs:
        hub.leave(tid, sub)
    assert not hub.rooms


def test_stream_disconnect_and_resume(runtime):
    s, c = runtime
    register(c, "one")
    task, _ = claim(c)
    tid = task["id"]
    cursor = c.get(f"/v1/tasks/{tid}/events/recent", headers=ADMIN).json()["cursor"]

    async def run():
        async def connected():
            return False
        req = SimpleNamespace(state=SimpleNamespace(), is_disconnected=connected)
        res = await s.task_events(tid, req, last_event_id=str(cursor))
        stream = res.body_iterator
        event = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        hub = s.db.live
        ticket = hub.watched("one:w", s.now())[tid]
        hub.publish("one:w", dict(task_id=tid, ticket=ticket,
                    message_id=str(task["executor_lease"])+".1", text="字"), s.now())
        first = await asyncio.wait_for(event, 2)
        assert first.startswith(b"event: live") and b"id: " not in first
        await stream.aclose()
        assert not hub.rooms
        eid = s.db.event(tid, "stdout", {"text": "完整"})
        stream = (await s.task_events(tid, req, last_event_id=str(cursor))).body_iterator
        assert (await anext(stream))["id"] == str(eid)
        await stream.aclose()
    asyncio.run(run())


def test_streaming_upload_chunk_boundaries_and_disconnect(runtime):
    from starlette.datastructures import Headers
    from starlette.requests import ClientDisconnect
    s, c = runtime
    register(c, "one")
    task, _ = claim(c)
    tid = task["id"]
    sub = live.Listener()
    hub = s.db.live
    hub.watch(sub, s.get_task(tid, watching=True))
    mid = str(task["executor_lease"]) + ".1"
    ticket = hub.watched("one:w", s.now())[tid]
    headers = WORKER | {"Content-Type": "application/x-ndjson"}

    class Incoming:
        async def stream(self):
            for text in ["中", "中文🌏"]:
                packet = dict(worker_id="one:w", frames=[
                    dict(task_id=tid, ticket=ticket, message_id=mid, text=text)])
                line = (json.dumps(packet, ensure_ascii=False) + "\n").encode()
                for b in line:
                    yield bytes([b])
            raise ClientDisconnect()

    async def run():
        req = Incoming()
        req.state = SimpleNamespace()
        req.headers = Headers(headers)
        assert (await s.live_heartbeat(req)).status_code == 204
        data = hub.take(tid, sub, s.now())
        assert json.loads(data.splitlines()[1][6:])["text"] == "中文🌏"
        hub.leave(tid, sub)
        waiting = asyncio.create_task(hub.wait_for_viewer("one:w"))
        await asyncio.sleep(0)
        hub.watch(sub, s.get_task(tid, watching=True))
        await asyncio.wait_for(waiting, 1)
        assert hub.watched("one:w", s.now())[tid] != ticket
        hub.publish("one:w", dict(task_id=tid, ticket=ticket, message_id=mid, text="迟到"), s.now())
        assert hub.take(tid, sub, s.now()) is None
        hub.leave(tid, sub)
    asyncio.run(run())
    assert not hub.rooms and not hub.waiters


def test_old_worker_and_no_durable_live(runtime):
    s, c = runtime
    task, _ = claim(c, "old")
    assert "executor_lease" not in task
    assert "live_tasks" not in c.post("/w/heartbeat", headers=WORKER, json=dict(worker_id="old:w")).json()
    url = f"/w/tasks/{task['id']}/events"
    assert c.post(url, headers=WORKER, json=dict(worker_id="old:w", events=[
        dict(kind="live", payload=dict(text="草稿"))])).status_code == 400
    assert c.post(url, headers=WORKER, json=dict(worker_id="old:w", events=[
        dict(kind="stdout", payload=dict(text="完整"))])).is_success
    recent = c.get(f"/v1/tasks/{task['id']}/events/recent", headers=ADMIN)
    assert "完整" in recent.text and "草稿" not in recent.text
