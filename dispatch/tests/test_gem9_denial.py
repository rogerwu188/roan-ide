"""an earlier change ④: a main-session tool refusal in a step_update is remembered even while delivery is not yet
confirmed (drain / wait_closed blocked), without ever forwarding its text; foreign conversations are never
mixed in; and a step_update after any terminal (early, unbound, duplicate or failed) never leaks text,
changes the result or usage.

Isolated in-memory streams and a synthetic fake `agy` only: no real CLI, account or network.
"""
import asyncio
import json

import pytest

from adapters.gemini import GeminiAdapter
from test_gem1_adapter import CONV, MODEL, USAGE, agy, init_action, run, stdout_payloads  # noqa: F401
from test_gem9_delivery import _Stream, _blob, _final, _ready, _result, _turns

LEAK = "DENIAL-TEXT-must-not-leave"
OTHER = "conv-agy-99999999-aaaa-bbbb-cccc-dddddddddddd"
DENY = {"code": "permission_denied", "message": "tool write_file not allowed"}


def _step(conv=CONV, text=None, tool="write_file", err=None, idx=0, state="DONE", top=False):
    step = {"step_index": idx, "state": state}
    if conv is not None:
        step["conversation_id"] = conv
    if text is not None:
        step.update(step_type="agent_response", text_delta=text)
    elif tool is not None or err is not None:
        step["step_type"] = "tool"
        info = {}
        if tool is not None:
            step["tool_name"] = tool
            info["name"] = tool
        if err is not None:
            info["error"] = err
        step["tool_info"] = info
    event = {"event": "step_update", "step_update": step}
    if top and conv is not None:
        event["conversation_id"] = conv
    return event


def _emit(obj):
    return {"emit": obj}


def _start(a, tmp_path):
    s = _Stream()
    task = asyncio.create_task(a._feed(s, "hello"))
    return s, task


def _blob_all(a, events, out):
    return _blob(events, out) + json.dumps(a._pending, ensure_ascii=False)


# ---- refusal before delivery is confirmed

@pytest.mark.parametrize("phase", ["drain", "close"])
@pytest.mark.parametrize("late_result", [False, True], ids=["same-batch", "split-batch"])
def test_denial_while_delivery_unconfirmed_is_remembered_not_success(tmp_path, monkeypatch, phase, late_result):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)

    async def go():
        a = GeminiAdapter(lambda *_: None)
        _ready(a, tmp_path)
        s, task = _start(a, tmp_path)
        await asyncio.sleep(0.01)
        if phase == "close":
            s.drain_gate.set()
            await asyncio.sleep(0.01)
            assert a._close_pending
        assert a._prompt_written and not a._prompt_delivered
        # a refusal of the main session, carrying text that must never be forwarded
        a.on_json(_step(text=LEAK))
        a.on_json(_step(tool="write_file", err=DENY))
        if not late_result:
            a.on_json(_result(response="ok", usage=USAGE))        # same batch, still unconfirmed
        s.drain_gate.set()
        s.close_gate.set()
        await task
        assert a._prompt_delivered
        if late_result:
            a.on_json(_result(response="ok", usage=USAGE))
        return a, await _final(a)

    a, (out, events) = asyncio.run(go())
    assert out["ok"] is False and out["subtype"] == "permission_denied"
    assert "permission denied" in out["error"] and out["denied"] == ["write_file"]
    assert LEAK not in _blob_all(a, events, out)
    # split-batch: the terminal came after confirmed delivery, so its provable usage stays;
    # same-batch: the terminal itself was premature and is never metered.
    assert (a._last_usage_raw is not None) is late_result
    assert (len(_turns(events)) == 1) is late_result


def test_denial_with_no_tool_name_still_fails_as_permission_denied(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)

    async def go():
        a = GeminiAdapter(lambda *_: None)
        _ready(a, tmp_path)
        s, task = _start(a, tmp_path)
        await asyncio.sleep(0.01)
        a.on_json(_step(conv=None, tool=None, err={"type": "permission_denied"}))
        s.drain_gate.set()
        s.close_gate.set()
        await task
        a.on_json(_result(response="ok"))
        return a, await _final(a)

    a, (out, events) = asyncio.run(go())
    assert out["ok"] is False and out["subtype"] == "permission_denied"
    assert out["denied"] == ["unknown"] and LEAK not in _blob_all(a, events, out)


def test_denial_after_legitimate_init_write_real_pipe_is_not_success(agy):
    """End-to-end fake agy: init, prompt written, main-session refusal arrives while stdin is still unread."""
    init_line = json.dumps(init_action()["emit"]).replace("{model}", MODEL).replace(
        "{cwd}", str(agy.work.resolve()))
    actions = [{"raw": init_line}, {"sleep": 0.2}, _emit(_step(tool="write_file", err=DENY)),
               {"sleep": 0.1}, _emit(_result(response="ok", usage=USAGE)), {"sleep": 0.2},
               {"wait_stdin": True}]
    big = "x" * (1024 * 1024)
    adapter, res, events = run(agy, actions, exit_code=0, prompt=big)
    assert adapter._prompt_delivered
    assert res["ok"] is False and res["subtype"] == "permission_denied"
    assert res["denied"] == ["write_file"] and LEAK not in _blob(events, res)


# ---- foreign conversations are never mixed in

def test_foreign_step_denial_before_delivery_is_not_remembered(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)

    async def go():
        a = GeminiAdapter(lambda *_: None)
        _ready(a, tmp_path)
        s, task = _start(a, tmp_path)
        await asyncio.sleep(0.01)
        a.on_json(_step(conv=OTHER, tool="write_file", err=DENY))
        a.on_json(_step(conv=OTHER, text=LEAK))
        s.drain_gate.set()
        s.close_gate.set()
        await task
        a.on_json(_result(response="ok"))
        return a, await _final(a)

    a, (out, events) = asyncio.run(go())
    assert not a.is_denied() and a.denied_list() is None
    assert out["ok"] is False and out["subtype"] != "permission_denied"
    assert "conversation_mismatch" in out["error"]
    assert LEAK not in _blob_all(a, events, out)
    notices = [p for p in stdout_payloads(events) if p.get("type") == "gemini.notice"
               and p.get("code") == "permission_denied"]
    assert notices == []


def test_foreign_step_denial_after_delivery_is_not_remembered(agy):
    actions = [init_action(), _emit(_step(conv=OTHER, tool="write_file", err=DENY)),
               _emit(_result(response="ok"))]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["subtype"] != "permission_denied" and res["denied"] is None


# ---- step_update after a terminal: never text, never a denial, never a result change

def _delivered(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)
    a = GeminiAdapter(lambda *_: None)
    _ready(a, tmp_path)
    a._prompt_written = a._prompt_delivered = True
    return a


def test_late_step_after_bound_success_does_not_leak_or_change_result(tmp_path, monkeypatch):
    a = _delivered(monkeypatch, tmp_path)
    a.on_json(_result(response="ok", usage=USAGE))
    a.on_json(_step(text=LEAK, idx=5))
    a.on_json(_step(tool="write_file", err=DENY, idx=6))
    out = a.final_result()
    assert out["ok"] is True and out["final_text"] == "ok" and out["denied"] is None
    assert all(LEAK not in json.dumps(p, ensure_ascii=False) for p in a._pending)
    assert not any(p.get("type") == "gemini.step" for p in a._pending)


def test_late_step_after_terminal_without_response_does_not_become_the_answer(tmp_path, monkeypatch):
    a = _delivered(monkeypatch, tmp_path)
    a.on_json(_result(response=None, usage=USAGE))
    a.on_json(_step(text=LEAK, idx=5))
    out = a.final_result()
    assert out["ok"] is True and out["final_text"] is None
    assert all(LEAK not in json.dumps(p, ensure_ascii=False) for p in a._pending)


def test_late_step_after_early_terminal_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)
    a = GeminiAdapter(lambda *_: None)
    a._reset_delivery()
    a._init_gate = asyncio.Event()
    a._model = None
    a.on_json(_result(response="early", usage=USAGE))
    assert a._early_terminal
    a.on_json(_step(text=LEAK, idx=1))
    a.on_json(_step(tool="write_file", err=DENY, idx=2))
    out = a.final_result()
    assert out["ok"] is False and "early_result" in out["error"]
    assert not a.is_denied()
    assert all(LEAK not in json.dumps(p, ensure_ascii=False) for p in a._pending)
    assert a._last_usage_raw is None


def test_late_step_after_unbound_terminal_is_ignored(tmp_path, monkeypatch):
    a = _delivered(monkeypatch, tmp_path)
    a.on_json(_result(response=LEAK, conv=OTHER, usage=USAGE))
    a.on_json(_step(text=LEAK, idx=1))
    a.on_json(_step(tool="write_file", err=DENY, idx=2))
    out = a.final_result()
    assert out["ok"] is False and out["final_text"] is None
    assert not a.is_denied()
    assert all(LEAK not in json.dumps(p, ensure_ascii=False) for p in a._pending)
    assert all(p.get("type") != "gemini.step" for p in a._pending)


def test_late_step_after_duplicate_terminal_is_ignored(tmp_path, monkeypatch):
    a = _delivered(monkeypatch, tmp_path)
    a.on_json(_result(response="first", usage={"input_tokens": 10, "output_tokens": 1}))
    a.on_json(_result(status="CANCELED", response="second", usage={"input_tokens": 99, "output_tokens": 9}))
    a.on_json(_step(text=LEAK, idx=1))
    a.on_json(_step(tool="write_file", err=DENY, idx=2))
    out = a.final_result()
    assert out["ok"] is False and "duplicate_result" in out["error"]
    assert not a.is_denied()
    assert all(LEAK not in json.dumps(p, ensure_ascii=False) for p in a._pending)
    assert a._last_usage_raw == {"input_tokens": 10, "output_tokens": 1}


def test_late_step_after_failed_terminal_is_ignored(tmp_path, monkeypatch):
    a = _delivered(monkeypatch, tmp_path)
    a.on_json(_result(status="ERROR", response="partial", error="tool crashed", usage=USAGE))
    a.on_json(_step(text=LEAK, idx=1))
    a.on_json(_step(tool="write_file", err=DENY, idx=2))
    out = a.final_result()
    assert out["ok"] is False and not a.is_denied()
    assert all(LEAK not in json.dumps(p, ensure_ascii=False) for p in a._pending)
    assert all(p.get("type") != "gemini.step" for p in a._pending)


def test_late_step_after_failed_terminal_fake_cli(agy):
    fail = {"status": "ERROR", "response": "partial", "error": "tool crashed", "conversation_id": CONV,
            "usage": USAGE}
    actions = [init_action(), _emit({"event": "result", "conversation_id": CONV, "result": fail}),
               {"sleep": 0.05},
               _emit(_step(text=LEAK, idx=1)),
               _emit(_step(tool="write_file", err=DENY, idx=2))]
    _, res, events = run(agy, actions, exit_code=1)
    assert res["ok"] is False and res["denied"] is None
    assert LEAK not in _blob(events, res)
    assert not any(p.get("type") == "gemini.step" and p.get("text_delta") for p in stdout_payloads(events))
    assert len(_turns(events)) == 1 and _turns(events)[0]["usage"]["input_tokens"] == 130


def test_same_batch_terminal_then_step_update_is_ignored_e2e(agy):
    actions = [init_action(), _emit(_result(response="ok", usage=USAGE)),
               _emit(_step(text=LEAK, idx=1))]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["ok"] is True and res["final_text"] == "ok"
    assert LEAK not in _blob(events, res)
    assert not any(p.get("type") == "gemini.step" and p.get("text_delta") == LEAK
                   for p in stdout_payloads(events))
    assert len(_turns(events)) == 1


# ---- late step claiming another conversation id after a bound terminal changes nothing

@pytest.mark.parametrize("top", [True, False], ids=["top-level-id", "payload-only-id"])
@pytest.mark.parametrize("resume", [None, CONV], ids=["first-run", "resume"])
def test_late_foreign_step_after_bound_success_keeps_success(tmp_path, monkeypatch, top, resume):
    """A step_update after the confirmed bound SUCCESS that names another conversation (top-level or
    payload-only) must not flip the run to conversation_mismatch, nor alter session, usage, denial
    flags or the result text."""
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)
    a = GeminiAdapter(lambda *_: None)
    conv = resume or CONV
    if resume:
        a._expected_session = resume
        a.native_ids.add(resume)
    _ready(a, tmp_path, conv=conv)
    a._prompt_written = a._prompt_delivered = True
    a.on_json(_result(response="ok", usage=USAGE, conv=conv))
    a.on_json(_step(conv=OTHER, text=LEAK, idx=5, top=top))
    a.on_json(_step(conv=OTHER, tool="write_file", err=DENY, idx=6, top=top))
    out = a.final_result()
    assert out["ok"] is True and out["final_text"] == "ok" and out["denied"] is None
    assert a.session_error is None and a.session_id == conv
    assert a._last_usage_raw == USAGE
    assert not a.is_denied() and a.denied_list() is None
    assert all(LEAK not in json.dumps(p, ensure_ascii=False) for p in a._pending)
    assert not any(p.get("type") == "gemini.step" for p in a._pending)
    assert not any(p.get("type") == "gemini.notice" and p.get("code") == "permission_denied"
                   for p in a._pending)


@pytest.mark.parametrize("top", [True, False], ids=["top-level-id", "payload-only-id"])
def test_late_foreign_step_before_terminal_still_fails_conversation_mismatch(tmp_path, monkeypatch, top):
    """Pre-terminal session validation stays strict: a foreign step still fails the run."""
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)
    a = GeminiAdapter(lambda *_: None)
    _ready(a, tmp_path)
    a._prompt_written = a._prompt_delivered = True
    a.on_json(_step(conv=OTHER, text=LEAK, idx=1, top=top))
    a.on_json(_result(response="ok", usage=USAGE))
    out = a.final_result()
    assert out["ok"] is False and "conversation_mismatch" in out["error"]
    assert a.session_error == "conversation_mismatch" and a.session_id == CONV
    assert all(LEAK not in json.dumps(p, ensure_ascii=False) for p in a._pending)


@pytest.mark.parametrize("top", [True, False], ids=["top-level-id", "payload-only-id"])
def test_late_foreign_step_after_duplicate_result_keeps_duplicate_failure(tmp_path, monkeypatch, top):
    """Duplicate-result protection stays strict; a late foreign step never changes the failure."""
    a = _delivered(monkeypatch, tmp_path)
    a.on_json(_result(response="first", usage={"input_tokens": 10, "output_tokens": 1}))
    a.on_json(_result(status="CANCELED", response="second", usage={"input_tokens": 99, "output_tokens": 9}))
    a.on_json(_step(conv=OTHER, text=LEAK, idx=1, top=top))
    out = a.final_result()
    assert out["ok"] is False and "duplicate_result" in out["error"]
    assert a.session_error is None and a.session_id == CONV
    assert a._last_usage_raw == {"input_tokens": 10, "output_tokens": 1}
    assert not a.is_denied()
    assert all(LEAK not in json.dumps(p, ensure_ascii=False) for p in a._pending)


def test_foreign_duplicate_result_still_fails_strict_session_check(tmp_path, monkeypatch):
    """A result from another conversation is still checked strictly after a bound terminal."""
    a = _delivered(monkeypatch, tmp_path)
    a.on_json(_result(response="first", usage={"input_tokens": 10, "output_tokens": 1}))
    a.on_json(_result(status="CANCELED", response="second", conv=OTHER,
                      usage={"input_tokens": 99, "output_tokens": 9}))
    out = a.final_result()
    assert out["ok"] is False and "conversation_mismatch" in out["error"]
    assert a._last_usage_raw == {"input_tokens": 10, "output_tokens": 1}
