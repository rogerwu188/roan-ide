"""an earlier change ①: a terminal only counts after a *confirmed* delivery and only when it is bound to the main session
fixed by the verified init.  Premature / duplicate / foreign / unconfirmed-close terminals are never success,
never carry text out and are never metered; a delivered, bound failure keeps its provable usage.

Isolated fake `agy` (from test_gem1_adapter) and in-memory fake streams only: no real CLI, account or network.
"""
import asyncio
import json

import pytest

from adapters.gemini import GeminiAdapter
from test_gem1_adapter import (CONV, MODEL, USAGE, _stdin_logged, agy, init_action, run,  # noqa: F401
                               simple_actions, stdout_payloads)

LEAK = "PREMATURE-TEXT-must-not-leave"
OTHER = "conv-agy-99999999-aaaa-bbbb-cccc-dddddddddddd"


def _result(status="SUCCESS", response="ok", conv=CONV, usage=USAGE, top=True, **extra):
    res = {"status": status, "response": response, **({"usage": usage} if usage else {}), **extra}
    if conv is not None:
        res["conversation_id"] = conv
    return {"event": "result", **({"conversation_id": conv} if conv is not None and top else {}), "result": res}


def _turns(events):
    return [p for p in stdout_payloads(events) if p.get("type") == "turn.completed"]


def _blob(events, res):
    return json.dumps(events, ensure_ascii=False) + json.dumps(res, ensure_ascii=False)


class _Stream:
    """A stdin double whose drain / wait_closed are controlled by the test."""

    def __init__(self, wait_closed_exc=None, close_exc=None, drain_exc=None):
        self.data = b""
        self.closed = False
        self.drain_gate = asyncio.Event()
        self.close_gate = asyncio.Event()
        self.wait_closed_exc, self.close_exc, self.drain_exc = wait_closed_exc, close_exc, drain_exc

    def write(self, b):
        self.data += b

    async def drain(self):
        await self.drain_gate.wait()
        if self.drain_exc:
            raise self.drain_exc

    def close(self):
        self.closed = True
        if self.close_exc:
            exc, self.close_exc = self.close_exc, None
            raise exc

    async def wait_closed(self):
        await self.close_gate.wait()
        if self.wait_closed_exc:
            raise self.wait_closed_exc


def _ready(adapter, tmp_path, conv=CONV):
    adapter.workdir = str(tmp_path)
    adapter._reset_delivery()
    adapter._init_gate = asyncio.Event()
    adapter._model = None
    init = {"event": "init", "init": {"cwd": str(tmp_path), "permission_mode": "request-review", "model": MODEL}}
    if conv is not None:
        init["conversation_id"] = conv
    adapter.on_json(init)


async def _final(adapter):
    """Emit the gemini.result / turn.completed the way result() does, without a process."""
    events = []

    async def emit(kind, payload):
        events.append({"kind": kind, "payload": payload})
    adapter.emit = emit
    out = adapter.final_result()
    from adapters.gemini import turn_usage
    usage = turn_usage(adapter._last_usage_raw)
    if usage:
        await emit("stdout", {"type": "turn.completed", "usage": usage})
    return out, events


# ---- drain blocked: SUCCESS first, transport resumes later -> never success

@pytest.mark.parametrize("phase", ["drain", "close"])
def test_terminal_while_delivery_unconfirmed_is_irreversible(tmp_path, monkeypatch, phase):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)

    async def go():
        a = GeminiAdapter(lambda *_: None)
        _ready(a, tmp_path)
        s = _Stream()
        task = asyncio.create_task(a._feed(s, "hello"))
        await asyncio.sleep(0.01)
        if phase == "close":
            s.drain_gate.set()                # drain returned, close() issued, flush not yet confirmed
            await asyncio.sleep(0.01)
            assert a._close_pending
        assert a._prompt_written and not a._prompt_delivered
        a.on_json({"event": "step_update", "step_update": {
            "conversation_id": CONV, "step_index": 0, "state": "DONE", "step_type": "agent_response",
            "text_delta": LEAK}})
        a.on_json(_result(response=LEAK))     # same tick: step + terminal while blocked
        s.drain_gate.set()
        s.close_gate.set()                    # the transport resumes and the delivery completes
        await task
        assert a._prompt_delivered
        return a, await _final(a)

    a, (out, events) = asyncio.run(go())
    assert out["ok"] is False and out["subtype"] == "error" and "premature_result" in out["error"]
    assert out["final_text"] is None
    assert LEAK not in _blob(events, out) and LEAK not in json.dumps(a._pending)
    assert _turns(events) == []


def test_terminal_after_confirmed_delivery_succeeds_and_is_metered(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)

    async def go():
        a = GeminiAdapter(lambda *_: None)
        _ready(a, tmp_path)
        s = _Stream()
        s.drain_gate.set()
        s.close_gate.set()
        await a._feed(s, "hello")
        a.on_json(_result(response="answer"))
        return a, await _final(a)

    a, (out, events) = asyncio.run(go())
    assert out["ok"] is True and out["final_text"] == "answer"
    assert len(_turns(events)) == 1


@pytest.mark.parametrize("kw,code", [({"wait_closed_exc": BrokenPipeError()}, "close_BrokenPipeError"),
                                     ({"close_exc": OSError()}, "close_OSError"),
                                     ({"drain_exc": ConnectionResetError()}, "write_ConnectionResetError")])
def test_async_write_or_close_failure_is_never_success(tmp_path, monkeypatch, kw, code):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)

    async def go():
        a = GeminiAdapter(lambda *_: None)
        _ready(a, tmp_path)
        s = _Stream(**kw)
        s.drain_gate.set()
        s.close_gate.set()
        await a._feed(s, "hello")
        a.on_json(_result(response=LEAK))
        return a, await _final(a)

    a, (out, events) = asyncio.run(go())
    assert not a._prompt_delivered and a._prompt_write_error == code
    assert out["ok"] is False and out["subtype"] == "error" and code in out["error"]
    assert out["final_text"] is None and LEAK not in _blob(events, out)
    assert _turns(events) == []


def test_close_confirmation_cancelled_at_exit_is_never_success(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)

    async def go():
        a = GeminiAdapter(lambda *_: None)
        _ready(a, tmp_path)
        s = _Stream()
        s.drain_gate.set()
        a._input = asyncio.create_task(a._feed(s, "hello"))
        await asyncio.sleep(0.01)
        a.on_json(_result(response=LEAK))
        a.proc = None
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await a._settle_input()               # bounded wait, then cancelled
        assert loop.time() - t0 < 5
        return a

    a = asyncio.run(go())
    out = a.final_result()
    assert not a._prompt_delivered and out["ok"] is False and out["final_text"] is None


# ---- the main session is fixed by the verified init only

def test_init_without_conversation_id_cannot_be_rescued_by_result(agy):
    actions = [init_action(conv=None), _wrap(_result(response=LEAK))]
    adapter, res, events = run(agy, actions, exit_code=0, prompt="SECRET-first-run")
    assert res["ok"] is False and res["subtype"] == "error"
    assert "conversation_unverified" in res["error"]
    assert adapter.session_id is None and res["native_session_id"] is None
    assert _stdin_logged(agy) == ""                        # nothing unattributable is sent or billed
    assert LEAK not in _blob(events, res) and "SECRET-first-run" not in _blob(events, res)
    assert _turns(events) == []
    assert not any(p.get("type") == "gemini.init" for p in stdout_payloads(events))


def test_init_without_id_unit_result_never_sets_session(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)

    async def go():
        a = GeminiAdapter(lambda *_: None)
        _ready(a, tmp_path, conv=None)
        assert not a._init_ok and a.session_error == "conversation_unverified"
        a._prompt_written = a._prompt_delivered = True      # even if a prompt had somehow gone out
        a.on_json(_result(response=LEAK))
        return a

    a = asyncio.run(go())
    assert a.session_id is None and a._result_unbound and not a._bound_result
    out = a.final_result()
    assert out["ok"] is False and out["final_text"] is None and a._last_usage_raw is None


def test_resume_binds_only_the_continued_session(agy):
    expected = "conv-resume-expected-1234"
    actions = [init_action(conv=expected), _wrap(_result(response="continued", conv=expected))]
    adapter, res, events = run(agy, actions, exit_code=0, resume=expected, prompt="go-on")
    assert res["ok"] is True and res["final_text"] == "continued" and res["native_session_id"] == expected
    assert len(_turns(events)) == 1
    # a terminal from another conversation on a resumed run is unbound
    actions = [init_action(conv=expected), _wrap(_result(response=LEAK, conv=OTHER))]
    _, res2, events2 = run(agy, actions, exit_code=0, resume=expected)
    assert res2["ok"] is False and res2["final_text"] is None
    assert LEAK not in _blob(events2, res2) and _turns(events2) == []


# ---- unbound / child sessions / duplicates / delivered failures

def _wrap(event):
    return {"emit": event}


@pytest.mark.parametrize("conv,top", [(None, True), (OTHER, True), (OTHER, False)])
def test_unbound_terminal_has_no_text_and_no_usage(agy, conv, top):
    actions = [init_action(), _wrap(_result(response=LEAK, conv=conv, top=top))]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["ok"] is False and res["final_text"] is None
    assert LEAK not in _blob(events, res)
    assert _turns(events) == []


def test_child_session_step_text_is_not_forwarded(agy):
    child = {"event": "step_update", "step_update": {
        "conversation_id": OTHER, "step_index": 3, "state": "DONE", "step_type": "agent_response",
        "text_delta": LEAK}}
    actions = [init_action(), _wrap(child), _wrap(_result(response="main"))]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["ok"] is False and "conversation_mismatch" in res["error"]   # unchanged fail-closed rule
    assert LEAK not in _blob(events, res)
    assert len(_turns(events)) == 1          # the delivered main-session terminal's usage stays provable


def test_duplicate_terminal_meters_only_first_bound_and_never_replaces_it(agy):
    first = _result(response="first", usage={"input_tokens": 10, "output_tokens": 1})
    second = _result(status="CANCELED", response=LEAK, usage={"input_tokens": 999, "output_tokens": 999})
    _, res, events = run(agy, [init_action(), _wrap(first), _wrap(second)], exit_code=0)
    assert res["ok"] is False and res["subtype"] == "error" and "duplicate_result" in res["error"]
    assert res["final_text"] is None and LEAK not in _blob(events, res)
    assert _turns(events) == [{"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 1}}]


def test_unbound_terminal_then_bound_one_is_not_success(agy):
    actions = [init_action(), _wrap(_result(response=LEAK, conv=OTHER)), _wrap(_result(response="late"))]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["ok"] is False and res["final_text"] is None and LEAK not in _blob(events, res)


def test_delivered_bound_failure_keeps_provable_usage(agy):
    actions = simple_actions(status="ERROR", response="partial", error="tool crashed",
                             usage={"input_tokens": 50, "output_tokens": 4})
    _, res, events = run(agy, actions, exit_code=1)
    assert res["ok"] is False
    assert _turns(events) == [{"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 4}}]


def test_early_terminal_usage_is_never_metered(agy):
    actions = [_wrap(_result(response=LEAK, usage={"input_tokens": 77, "output_tokens": 7})), init_action()]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["ok"] is False and _turns(events) == [] and LEAK not in _blob(events, res)


# ---- real pipe: a prompt larger than the pipe buffer

BIG = "x" * (1024 * 1024)


def test_real_pipe_terminal_while_drain_blocked_then_resumed_is_not_success(agy):
    init_line = json.dumps(init_action()["emit"]).replace("{model}", MODEL).replace(
        "{cwd}", str(agy.work.resolve()))
    actions = [{"raw": init_line}, {"sleep": 0.4}, _wrap(_result(response=LEAK)), {"sleep": 0.2},
               {"wait_stdin": True}]
    adapter, res, events = run(agy, actions, exit_code=0, prompt=BIG)
    assert adapter._prompt_delivered                       # the transport did resume and finish
    assert res["exit_code"] == 0 and res["ok"] is False and "premature_result" in res["error"]
    assert res["final_text"] is None and LEAK not in _blob(events, res) and _turns(events) == []


def test_real_pipe_large_prompt_read_before_answer_succeeds(agy):
    adapter, res, events = run(agy, simple_actions(response="big-ok"), exit_code=0, prompt=BIG)
    assert res["ok"] is True and res["final_text"] == "big-ok" and adapter._prompt_delivered
    assert len(_turns(events)) == 1
    assert json.loads(_stdin_logged(agy))["message"]["content"] == BIG
