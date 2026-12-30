"""In-memory lease, adapter and transport. No CLI or network."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from worker import main, task_append as app

OWNER = dict(worker_id="station", attempt=2, leased_at=123)
SESSION = "synthetic-thread"


class Server:
    def __init__(self, items):
        self.items = list(items)
        self.files, self.reads = {}, []
        self.calls, self.public, self.replies = [], [], {}
        self.polled = asyncio.Event()
        self.uploads = []
        self.late = []
        self.drop = False
        self.errors = []

    async def post(self, path, body):
        if not path.endswith("/append"):
            self.public.append((path, body))
            return httpx.Response(200)
        self.calls.append(body)
        action = body["action"]
        if path != "/w/tasks/synthetic/append" or any(body.get(k) != v for k, v in OWNER.items()):
            self.errors.append(body)
        if action == "open":
            data = {"open": True}
        elif action == "reply":
            key = body["id"]
            if self.replies.setdefault(key, body) != body:
                self.errors.append(body)
            if self.drop:
                self.drop = False
                raise TimeoutError
            data = dict(ok=True)
        else:
            if action == "poll":
                self.polled.set()
            elif not self.items and self.late:
                self.items += self.late
                self.late.clear()
            items = [dict(id=k, prompt="private-" + k) for k in self.items if k not in self.replies]
            for item in items:
                if item["id"] in self.files:
                    item["attachments"] = self.files[item["id"]]
            data = dict(open=bool(items) or action == "poll", items=items[:8])
        return httpx.Response(200, json=data)


def simulate(tmp_path, monkeypatch, server, flag=True, failure=None, v2=False, adapter="codex",
             script=None, previews=True):
    launched, active = [], []
    worker = main.Worker.__new__(main.Worker)
    worker.__dict__.update(worker_id="station", work_root=tmp_path, stopping=False, post=server.post,
                           retrying={}, live_adapters={}, busy_dirs=set(), adapters=[adapter],
                           record=lambda *a: None, forget=lambda *a: None, task_residue=lambda *a: None)

    if script:
        worker.publisher = main.live_output.Publisher()
        worker.publisher.enabled = True

    class Synthetic(main.ADAPTERS[adapter]):
        async def submit(self, prompt, cwd, resume=None):
            self.item = json.loads(prompt.splitlines()[-1]) if resume else None
            assert self.output_seen == bool(resume)  # lease startup evidence survives each addition
            launched.append((cwd, resume, self.requested_model, getattr(self, "requested_effort", None), len(active)))
            active.append(self)
            if self.item:
                for file in self.item.get("attachments", []):
                    assert "url" not in file and "download_url" not in file
                    server.reads.append((file["path"], (Path(cwd) / file["path"]).read_bytes()))
                await self.emit("stdout", dict(type="item.completed", text=prompt))
                await self.emit("stderr", dict(text=prompt))
            if script:
                await script(self, prompt)
            await self.emit("stdout", dict(type="turn.completed", model="gpt-test",
                                           usage=dict(input_tokens=10, output_tokens=4)))

        async def result(self):
            if not self.item and flag is True:
                await asyncio.wait_for(server.polled.wait(), 1)
            active.remove(self)
            out = dict(ok=True, exit_code=0, final_text="original", native_session_id=SESSION,
                       test_evidence=dict(version=1, passed=2, failed=0, blocked=1))
            if not self.item:
                if failure == "missing":
                    out.pop("native_session_id")
                if failure == "original":
                    out.update(ok=False, exit_code=1)
                if failure == "stop":
                    worker.stopping = True
                return out
            key = self.item["id"]
            if failure == "unconfirmed":
                self.proc = SimpleNamespace(pid=123, returncode=None)
                raise OSError(self.item["prompt"])
            if failure == "raise":
                raise ValueError(self.item["prompt"])
            if failure == "foreign":
                out["native_session_id"] = "other"
            if key == "exit":
                out.update(ok=False, exit_code=1)
            out["final_text"] = json.dumps(dict(id="wrong" if key == "bad" else key, state="done", reply="R"+key))
            return out

    async def upload(*args, **kwargs):
        server.uploads.append((len(launched), len(server.replies), server.calls[-1]["action"] if server.calls else None))
        return []

    monkeypatch.setattr(main.att, "upload_outputs", upload)
    monkeypatch.setitem(main.ADAPTERS, adapter, Synthetic)
    monkeypatch.setattr(main, "own_secrets", set)
    task = dict(OWNER, id="synthetic", adapter=adapter, prompt="initial", executor_lease=7,
                task_append_v1=flag, task_append_v2=v2, attachments=[], tool_previews_v1=previews)
    if adapter == "codex":
        task.update(requested_model="gpt-test", requested_effort="high")
    elif adapter == "gemini":
        async def healthy(_):
            return dict(health="ok", account_type="subscription", active_model="gemini-test")

        monkeypatch.setattr(main.gemini, "gemini_enabled", lambda: True)
        monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", "gemini-test")
        monkeypatch.setattr(main.probes, "probe", healthy)
        task[main.gemini.FEATURE] = True
        task.update(requested_model="gemini-test")
    else:
        task.update(requested_model="claude-test")
    asyncio.run(asyncio.wait_for(worker.run_task(task), 4))
    assert not server.errors
    assert "private-" not in str(server.public)
    return launched


def test_serial_resume_and_seal(tmp_path, monkeypatch):
    assert app.FEATURE in main.worker_features()
    server = Server(["one", "bad", "exit", "two"])
    server.drop = True
    launched = simulate(tmp_path, monkeypatch, server)
    assert server.uploads == [(5, 4, "seal")]
    assert len(launched) == 5
    # All five turns belong to one lease. Only the initial launch reports prep time.
    timings = [e["payload"] for _, body in server.public for e in body.get("events", [])
               if e["kind"] == "prep_timing"]
    assert len(timings) == 1 and timings[0]["launched"]
    assert launched[1:] == [(launched[0][0], SESSION, "gpt-test", "high", 0)] * 4
    assert [r["state"] for r in server.replies.values()] == ["done", "failed", "failed", "done"]
    assert server.replies["two"]["reply"] == "Rtwo"
    assert server.calls[-1]["action"] == "seal"
    assert sum(b["action"] == "reply" for b in server.calls) == 5
    path, body = server.public[-1]
    assert path.endswith("/complete") and body["status"] == "succeeded"
    assert body["result"]["final_text"] == "original" and body["native_session_id"] == SESSION
    assert body["result"]["test_evidence"] == dict(version=1, passed=10, failed=0, blocked=5)
    assert sum(e["payload"].get("type") == "turn.completed" for _, b in server.public
               for e in b.get("events", [])) == 5


def test_late_arrival(tmp_path, monkeypatch):
    server = Server([])
    server.late = ["late"]
    assert len(simulate(tmp_path, monkeypatch, server)) == 2
    assert server.replies["late"]["reply"] == "Rlate"


@pytest.mark.parametrize("failure,count", [("missing", 1), ("original", 1), ("stop", 1),
                                           ("foreign", 2), ("raise", 2)])
def test_negative_receipts(tmp_path, monkeypatch, failure, count):
    server = Server(["a", "b"])
    assert len(simulate(tmp_path, monkeypatch, server, failure=failure)) == count
    assert len(server.replies) == 2
    assert all(r["state"] == "failed" and r["reason"] for r in server.replies.values())


@pytest.mark.parametrize("flag", [False, 1, "true", None])
def test_unnegotiated(tmp_path, monkeypatch, flag):
    server = Server(["a"])
    assert len(simulate(tmp_path, monkeypatch, server, flag)) == 1
    assert not server.calls and server.public[-1][1]["status"] == "succeeded"


def test_strict_mapping():
    for raw in ('{}', '[]', '{"id":"x","id":"a","state":"done","reply":"ok"}',
                json.dumps(dict(id="a", state="done", reply="x"*16001)),
                json.dumps(dict(id="a", state="done", reply="ok", reason="error"))):
        assert app.answer("a", raw)["state"] == "failed"
    assert app.answer("a", '{"id":"a","state":"failed","reason":"blocked"}')["reason"] == "blocked"


def test_limits_and_duplicate_poll(tmp_path, monkeypatch):
    server = Server([str(i) for i in range(32)])
    assert len(simulate(tmp_path, monkeypatch, server)) == 33
    assert list(server.replies) == server.items
    assert all(r["state"] == "done" for r in server.replies.values())
    inbox = app.Inbox(server.post, "synthetic", OWNER, lambda: False)
    assert not inbox.remember(dict(items=[dict(id=k, prompt=k) for k in server.items[:9]]))
    for k in server.items:
        assert inbox.remember(dict(items=[dict(id=k, prompt=k)]))
    assert not inbox.remember(dict(items=[dict(id="extra", prompt="extra")]))


@pytest.mark.parametrize("fault", ["conflict", "seal", "reply", "changed", "oversize"])
def test_ambiguous_transport_never_reexecutes(tmp_path, monkeypatch, fault):
    monkeypatch.setenv("AGENT_RUNTIME_DELIVERY_RETRY_SECONDS", "0")

    class Fault(Server):
        async def post(self, path, body):
            action = body.get("action")
            if action == "seal" and fault == "conflict":
                return httpx.Response(409)
            if action == fault:
                raise TimeoutError
            if action == "seal" and fault == "changed":
                return httpx.Response(200, json=dict(open=True, items=[dict(id="a", prompt="changed")]))
            if action in ("seal", "poll") and fault == "oversize" and "a" not in self.replies:
                return httpx.Response(200, json=dict(open=True, items=[dict(id="a", prompt="x"*8001)]))
            return await super().post(path, body)

    server = Fault(["a"])
    if fault == "oversize":
        server.polled.set()
    assert len(simulate(tmp_path, monkeypatch, server)) == (2 if fault == "reply" else 1)
    assert server.public[-1][1]["result"]["final_text"] == "original"
    if fault in ("seal", "changed", "oversize"):
        assert server.replies["a"]["state"] == "failed"
    else:
        assert not server.replies


def test_private_meter_and_evidence():
    from server.token_usage import gemini_turn
    usage = dict(input_tokens=7, output_tokens=2)
    payload = dict(type="turn.completed", usage=usage, text="private")
    seen = set()
    for n in (1, 2):
        event = app.meter("gemini", payload, n)
        assert "private" not in str(event)
        assert gemini_turn(event, seen)[-1] == 9
        assert gemini_turn(event, seen) is None
    payload = dict(type="result", usage=usage, modelUsage={"claude-test": dict(inputTokens=7)}, result="private")
    first = app.meter("claude_code", payload, 1)
    total = app.add_report(first, app.meter("claude_code", payload, 2))
    assert "private" not in str(total)
    assert total["usage"]["output_tokens"] == 4
    assert total["modelUsage"]["claude-test"]["inputTokens"] == 14
    original = dict(test_evidence=dict(version=1, passed=["a"], failed=[], blocked=[]))
    app.accumulate(original, dict(test_evidence=dict(version=1, passed=["b"], failed=["c"], blocked=["d"])))
    assert original["test_evidence"] == dict(version=1, passed=["a", "b"], failed=["c"], blocked=["d"])


def test_unconfirmed_exit_never_uploads(tmp_path, monkeypatch):
    server = Server(["a", "b"])
    assert len(simulate(tmp_path, monkeypatch, server, failure="unconfirmed")) == 2
    assert not server.uploads and server.public[-1][1]["status"] == "failed"
    assert server.public[-1][1]["result"]["final_text"] == "original"
    assert all(r["state"] == "failed" for r in server.replies.values())


def test_claude_model_evidence_excludes_transcript():
    msg = dict(id="private-id", model="claude-test", content="private-text",
               usage=dict(input_tokens=8, output_tokens=6))
    event = app.meter("claude_code", dict(type="assistant", message=msg), 1)
    assert "private" not in str(event)
    assert event["message"]["model"] == "claude-test"
    assert event["message"]["usage"] == msg["usage"]


@pytest.mark.parametrize("route", ["open", "poll", "seal", "reply"])
def test_append_gateway(tmp_path, monkeypatch, route):
    elapsed = 0

    async def advance(delay):
        nonlocal elapsed
        elapsed += delay

    monkeypatch.setattr(main.att, "retry_sleep", advance)
    monkeypatch.setattr(main.att, "retry_clock", lambda: elapsed)

    class Outage(Server):
        async def post(self, path, body):
            if body.get("action") == route and elapsed < 90:
                return httpx.Response(502)
            return await super().post(path, body)

    server = Outage(["a"])
    assert len(simulate(tmp_path, monkeypatch, server)) == 2
    assert elapsed >= 90 and server.replies["a"]["state"] == "done"


@pytest.mark.parametrize("failure", ["missing", "original", "stop", "raise"])
def test_v2_preserves_unhandled_messages(tmp_path, monkeypatch, failure):
    server = Server(["a", "b"])
    launched = simulate(tmp_path, monkeypatch, server, failure=failure, v2=True)
    assert len(launched) == (2 if failure == "raise" else 1)
    assert not server.replies


@pytest.mark.parametrize("name", ["codex", "claude_code", "gemini"])
def test_live_additions_keep_receipts_and_metering(tmp_path, monkeypatch, name):
    from server import verification

    class Negotiated(Server):
        async def post(self, path, body):
            response = await super().post(path, body)
            if body.get("action") == "seal":
                return httpx.Response(200, json=response.json() | {app.OUTPUT: {"one": 1, "two": 2}})
            return response

    frames = []
    secret = "sk-syntheticExample12345"

    async def script(a, prompt):
        if not a.item:
            await a.emit("stdout", dict(type="item.completed", item=dict(type="agent_message", text="main")))
            return
        key = a.item["id"]
        raw = json.dumps(dict(id=key, state="done", reply="R" + key))
        tick = len(frames)
        speech = "检查 " + secret + " " + SESSION
        a.native_ids.add(SESSION)
        if a.draft:
            a.draft.append("m", "检查 ")
            frames.append(a.draft.frame("synthetic", "ticket", tick + 1))
            a.draft.append("m", speech[3:])
            frames.append(a.draft.frame("synthetic", "ticket", tick + 2))
        if name == "claude_code":
            def message(text):
                return dict(type="assistant", message=dict(id="msg-" + key, model="claude-test",
                            usage=dict(input_tokens=10), content=[dict(type="text", text=text)]))
            tool = dict(type="assistant", message=dict(content=[dict(type="tool_use", name="Read", input=prompt)]))
        elif name == "gemini":
            def message(text):
                return dict(type="gemini.step", step_type="agent_response", state="DONE", text_delta=text)
            tool = dict(type="gemini.step", step_type="tool", tool_name="read_file", state="ACTIVE",
                        step_index=1, tool_info=prompt)
        else:
            def message(text):
                return dict(type="item.completed", item=dict(type="agent_message", text=text))
            tool = dict(type="item.started", item=dict(type="command_execution", command=prompt, id="command"))
        m = message(speech)
        if a.draft:
            a.draft.finish("m", m)
        await a.emit("stdout", m)
        await a.emit("stdout", tool)
        await a.emit("stdout", message(prompt))
        if a.draft:
            for n, d in enumerate([" ", "{", '"id":', raw[6:13], raw[13:], "x" * 9000]):
                a.draft.append("r", d)
                frames.append(a.draft.frame("synthetic", "ticket", tick + 3 + n))
        await a.emit("stdout", message(raw))
        if name == "claude_code":
            a.final = dict(type="result", result=raw, usage=dict(input_tokens=10, output_tokens=4))
            await a.emit("stdout", a.final)

    def run(server, directory):
        with monkeypatch.context() as patch:
            directory.mkdir()
            simulate(directory, patch, server, v2=True, adapter=name, script=script)
        assert server.public[-1][1]["status"] == "succeeded", server.public[-1][1].get("error_msg")
        assert [r["reply"] for r in server.replies.values()] == ["Rone", "Rtwo"]
        return [e["payload"] for _, b in server.public for e in b.get("events", []) if e["kind"] == "stdout"]

    old, new = Server(["one", "two"]), Negotiated(["one", "two"])
    before = run(old, tmp_path / "old")
    assert not frames and "检查" not in str(before)
    after = run(new, tmp_path / "new")
    assert len(frames) == 16 and all(f is None for i, f in enumerate(frames) if i % 8 >= 2)
    assert [f["append"] for f in frames if f] == [1, 1, 2, 2]
    assert frames[1]["text"] == "检查 [credential] [session]"
    assert frames[9]["message_id"] != frames[1]["message_id"]
    shown = [p for p in after if p.get("append") and not p.get("append_meter")]
    assert [p["append"] for p in shown] == [1, 1, 1, 2, 2, 2]
    assert [p["append_id"] for p in shown] == ["one"] * 3 + ["two"] * 3
    assert [shown[i]["item"]["text"] for i in (2, 5)] == ["Rone", "Rtwo"]
    assert shown[0]["message_id"] == frames[0]["message_id"]
    assert "检查 [credential] [session]" in str(shown)
    assert all(s not in str(after + frames) for s in (secret, SESSION, app.INTRO, '"state"', '"reply"'))
    for p in after:
        if p.get("type") == "result":
            assert p.get("append_meter") and "result" not in p and "message" not in p
    def counters(rows):
        return [(p["type"], p.get("usage"), p.get("message", {}).get("usage"), p.get("turn_id"))
                for p in rows if p.get("usage") or p.get("message", {}).get("usage")]
    assert counters(before) == counters(after)
    prior, current = [s.public[-1][1] for s in (old, new)]
    for k in ("final_text", "test_evidence"):
        assert prior["result"][k] == current["result"][k]
    assert prior.get("usage_report") == current.get("usage_report")
    assert verification.from_result(prior["result"]) == verification.from_result(current["result"])


def test_paired_steps_without_native_ids_or_arguments():
    for adapter, pair in [
        ("claude_code", [
            dict(type="assistant", message=dict(content=[dict(type="tool_use", name="Read", id="native",
                                                              input={"file_path": "repo/lib/sample.py", "extra": "private"})])),
            dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="native",
                                                        content="private")]))]),
        ("codex", [dict(type=kind, item=dict(type="command_execution", id="native", command="git status --token private"))
                   for kind in ("item.started", "item.completed")]),
        ("gemini", [dict(type="gemini.step", step_type="tool", tool_name="read_file", step_index=7, state=state,
                         tool_info={"parameters": "private"}) for state in ("ACTIVE", "DONE")]),
    ]:
        pairs = []
        for n in (1, 2):
            tag = dict(append=n, append_id=f"a{n}")
            start, end = [app.public_output(app.output(adapter, p, n, tag), tag) for p in pair]
            assert "native" not in str([start, end]) and "private" not in str([start, end])
            if adapter == "claude_code":
                first, last = [p["message"]["content"][0] for p in (start, end)]
                assert first["path"] == "lib/sample.py"
                assert first["id"] == last["tool_use_id"]
                pairs.append(first["id"])
            else:
                assert start["id"] == end["id"]
                if adapter == "codex":
                    assert start["item"]["command"] == "git status [credential]"
                    assert start["item"]["id"] == end["item"]["id"] == start["id"]
                pairs.append(start["id"])
        assert pairs[0] != pairs[1]


@pytest.mark.parametrize("previews", [True, False])
def test_preview_negotiation_and_buffer(tmp_path, monkeypatch, previews):
    """Exercise both initial and appended turns through the actual event queue."""
    class Negotiated(Server):
        async def post(self, path, body):
            response = await super().post(path, body)
            if body.get("action") == "seal":
                return httpx.Response(200, json=response.json() | {app.OUTPUT: {"one": 1}})
            return response

    buffered = []
    original = main.event_buffer.Events.append

    def record(self, event):
        if event["kind"] == "stdout":
            buffered.append(event["payload"])
        return original(self, event)

    async def script(a, prompt):
        a.native_ids.add(SESSION)
        for state in ("started", "completed"):
            item = dict(type="command_execution", id="tool-1", command=f"git diff {SESSION} --token fakeValue",
                        status="in_progress" if state == "started" else "completed", aggregated_output="fakeOutput")
            await a.emit("stdout", dict(type="item." + state, item=item))

    monkeypatch.setattr(main.event_buffer.Events, "append", record)
    server = Negotiated(["one"])
    simulate(tmp_path, monkeypatch, server, script=script, v2=True, previews=previews)
    calls = [p for p in buffered if p.get("item", {}).get("type") == "command_execution"]
    assert len(calls) == 4 and [p.get("append") for p in calls] == [None, None, 1, 1]
    # The separate completion packet binds the native session for future resumes.
    sent = [e["payload"] for _, body in server.public for e in body.get("events", [])]
    assert len([p for p in sent if p.get("item", {}).get("type") == "command_execution"]) == 4
    for records in (buffered, sent):
        for private in ("fakeValue", "fakeOutput", SESSION):
            assert private not in str(records)
        assert ("git diff" in str(records)) == previews
    if previews:
        assert calls[0]["item"]["id"] == calls[1]["item"]["id"] == "tool-1"
        assert calls[2]["item"]["id"] == calls[3]["item"]["id"] != "tool-1"
    else:
        assert all(p["item"] == {"type": "command_execution"} for p in calls)
