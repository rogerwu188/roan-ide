"""an earlier change ①: a terminal before the task reached the CLI is an irreversible failure; success needs a verified
init, a fully delivered prompt and then exactly one terminal bound to the main session.

Isolated fake `agy` (from test_gem1_adapter) and in-memory fake streams only: no real CLI, account or network.
"""
import asyncio
import json

import pytest

from adapters.base import CliAdapter, agent_env
from adapters.gemini import GeminiAdapter
from test_gem1_adapter import (CONV, MODEL, USAGE, _stdin_logged, agy, init_action, run,  # noqa: F401
                               simple_actions, stdout_payloads)

EARLY_TEXT = "EARLY-TERMINAL-TEXT-must-not-leave"


def _result(status="SUCCESS", response="ok", conv=CONV, **extra):
    res = {"status": status, "response": response, "usage": USAGE, **extra}
    if conv is not None:
        res["conversation_id"] = conv
    return {"event": "result", **({"conversation_id": conv} if conv is not None else {}), "result": res}


def _no_text(events, res, *needles):
    blob = json.dumps(events, ensure_ascii=False) + json.dumps(res, ensure_ascii=False)
    for n in needles:
        assert n not in blob
    assert not any(p.get("type") == "gemini.init" for p in stdout_payloads(events))
    assert res["final_text"] is None


# ---- early terminal: same batch / across batches, never reopened by a later valid init

def test_early_result_then_init_in_same_batch_never_sends_prompt(agy):
    raw = json.dumps(_result(response=EARLY_TEXT)) + "\n" + json.dumps(init_action()["emit"]).replace(
        "{model}", MODEL).replace("{cwd}", str(agy.work.resolve()))
    actions = [{"raw": raw}, {"wait_stdin": True}]
    _, res, events = run(agy, actions, exit_code=0, prompt="SECRET-PROMPT-same-batch")
    assert res["exit_code"] == 0 and res["ok"] is False and res["subtype"] != "success"
    assert _stdin_logged(agy) == ""                       # the task never reached the CLI
    _no_text(events, res, EARLY_TEXT, "SECRET-PROMPT-same-batch")


def test_early_result_then_init_across_batches_never_sends_prompt(agy):
    actions = [{"emit": _result(response=EARLY_TEXT)}, {"sleep": 0.3}, init_action(),
               {"emit": _result(response="late-ok")}]
    _, res, events = run(agy, actions, exit_code=0, prompt="SECRET-PROMPT-cross")
    assert res["exit_code"] == 0 and res["ok"] is False and res["subtype"] != "success"
    assert _stdin_logged(agy) == ""
    _no_text(events, res, EARLY_TEXT, "late-ok", "SECRET-PROMPT-cross")


def test_early_error_terminal_keeps_its_classification_without_text(agy):
    actions = [{"emit": _result(status="ERROR", response=EARLY_TEXT, error="quota exceeded")},
               init_action()]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["ok"] is False and res["subtype"] == "quota"
    assert _stdin_logged(agy) == ""
    _no_text(events, res, EARLY_TEXT)


def test_steps_before_prompt_are_not_forwarded(agy):
    step = {"event": "step_update", "step_update": {"conversation_id": CONV, "step_index": 0, "state": "DONE",
                                                    "step_type": "agent_response", "text_delta": EARLY_TEXT}}
    actions = [{"emit": step}, {"emit": _result(response=EARLY_TEXT)}, init_action()]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["ok"] is False
    _no_text(events, res, EARLY_TEXT)


# ---- duplicates, unbound terminals, missing terminal, exit codes

def test_duplicate_terminal_after_delivery_is_not_success(agy):
    actions = simple_actions(response="first") + [{"emit": _result(response="second")}]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["exit_code"] == 0 and res["ok"] is False
    assert res["subtype"] == "error" and "duplicate_result" in res["error"]
    summary = [p for p in stdout_payloads(events) if p.get("type") == "gemini.result"]
    assert len(summary) == 1 and summary[0]["ok"] is False


def test_repeated_init_never_reopens_or_passes(agy):
    actions = [init_action(), init_action(), {"emit": _result()}]
    _, res, _ = run(agy, actions, exit_code=0)
    assert res["ok"] is False and res["subtype"] != "success"


@pytest.mark.parametrize("conv", [None, "conv-agy-99999999-2222-3333-4444-555555555555"])
def test_terminal_not_bound_to_main_session_fails(agy, conv):
    actions = [init_action(), {"emit": _result(response="other-session", conv=conv)}]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["exit_code"] == 0 and res["ok"] is False and res["subtype"] != "success"
    assert res["final_text"] is None


def test_exit_zero_without_terminal_after_delivery_fails(agy):
    _, res, _ = run(agy, [init_action()], exit_code=0)
    assert res["exit_code"] == 0 and res["ok"] is False and res["subtype"] == "error"


def test_success_still_requires_and_reports_delivery(agy):
    adapter, res, _ = run(agy, simple_actions(response="fine"), exit_code=0, prompt="hello")
    assert res["ok"] is True and res["subtype"] == "success" and res["final_text"] == "fine"
    assert adapter._prompt_delivered and adapter._results_after == 1
    assert json.loads(_stdin_logged(agy)) == {"event": "user", "message": {"content": "hello"}}


def test_success_status_with_nonzero_exit_is_not_success(agy):
    _, res, _ = run(agy, simple_actions(response="fine"), exit_code=3)
    assert res["ok"] is False


def test_permission_rejection_after_delivery_still_fails(agy):
    actions = simple_actions(response="ok")
    actions = actions[:-1] + [{"stderr": "Warning: a tool call was soft-denied."}] + actions[-1:]
    _, res, _ = run(agy, actions, exit_code=0)
    assert res["ok"] is False and res["subtype"] == "permission_denied"


# ---- broken pipe / unfinished write (deterministic fake streams)

class _Stream:
    def __init__(self, drain_exc=None, write_exc=None, hang=False):
        self.data = b""
        self.closed = False
        self.drain_exc, self.write_exc, self.hang = drain_exc, write_exc, hang

    def write(self, b):
        if self.write_exc:
            raise self.write_exc
        self.data += b

    async def drain(self):
        if self.hang:
            await asyncio.sleep(3600)
        if self.drain_exc:
            raise self.drain_exc

    def close(self):
        self.closed = True


def _ready(adapter, tmp_path):
    adapter.workdir = str(tmp_path)
    adapter._reset_delivery()
    adapter._init_gate = asyncio.Event()
    adapter._model = None
    adapter.on_json({"event": "init", "conversation_id": CONV, "init": {
        "cwd": str(tmp_path), "permission_mode": "request-review", "model": MODEL}})
    assert adapter._init_ok


@pytest.mark.parametrize("kw", [{"drain_exc": BrokenPipeError()}, {"drain_exc": ConnectionResetError()},
                                {"write_exc": BrokenPipeError()}])
def test_broken_pipe_is_never_success(tmp_path, kw, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)

    async def go():
        a = GeminiAdapter(lambda *_: None)
        _ready(a, tmp_path)
        stream = _Stream(**kw)
        await a._feed(stream, "hello")
        a.on_json(_result(response="answer"))
        return a, stream

    a, stream = asyncio.run(go())
    assert stream.closed and not a._prompt_delivered and a._prompt_write_error
    out = a.final_result()
    # a failed write never hands the prompt over, so the later terminal is an early one
    expected = "early_result" if "write_exc" in kw else "prompt_write_"
    assert out["ok"] is False and out["subtype"] == "error" and expected in out["error"]
    assert out["final_text"] is None or "write_exc" not in kw


def test_unfinished_write_cancelled_at_exit_is_never_success(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)

    async def go():
        a = GeminiAdapter(lambda *_: None)
        _ready(a, tmp_path)
        task = asyncio.create_task(a._feed(_Stream(hang=True), "hello"))
        await asyncio.sleep(0.01)
        a.on_json(_result(response="answer"))   # written but drain never finished
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return a

    a = asyncio.run(go())
    assert a._prompt_written and not a._prompt_delivered
    out = a.final_result()
    assert out["ok"] is False and "prompt_undelivered" in out["error"]


def test_delivered_prompt_then_single_bound_terminal_succeeds(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)

    async def go():
        a = GeminiAdapter(lambda *_: None)
        _ready(a, tmp_path)
        s = _Stream()
        await a._feed(s, "hello")
        a.on_json(_result(response="answer"))
        return a, s

    a, s = asyncio.run(go())
    assert s.data.count(b"\n") == 1 and a._prompt_delivered
    out = a.final_result()
    assert out["ok"] is True and out["final_text"] == "answer"


# ---- P2 shared launcher simulation

def test_p2_path_early_terminal_same_batch_never_sends_prompt(agy, monkeypatch):
    async def launch_cli(self, prompt, workdir, resume=None, *, argv=None):
        self.workdir = workdir
        self.proc = await asyncio.create_subprocess_exec(
            *argv, cwd=workdir, env=agent_env(self.extra_env),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True, limit=16 * 1024 * 1024)
        self._pumps = [asyncio.create_task(self._pump_stdout()), asyncio.create_task(self._pump_stderr())]
        self._input = asyncio.create_task(self._feed(self.proc.stdin, prompt))

    async def close_io(self, *, drain=False):
        if getattr(self, "_input", None) is not None:
            await asyncio.gather(self._input, return_exceptions=True)
        await asyncio.gather(*self._pumps, return_exceptions=True)

    async def p2_result(self):
        await self.proc.wait()
        await self.close_io(drain=True)
        res = self.final_result()
        res["ok"] = bool(res.get("ok")) and self.proc.returncode == 0 and not self.cancelled
        res["exit_code"] = self.proc.returncode
        res["native_session_id"] = self.session_id
        return res

    monkeypatch.setattr(CliAdapter, "launch_cli", launch_cli, raising=False)
    monkeypatch.setattr(CliAdapter, "close_io", close_io, raising=False)
    monkeypatch.setattr(CliAdapter, "result", p2_result)
    raw = json.dumps(_result(response=EARLY_TEXT)) + "\n" + json.dumps(init_action()["emit"]).replace(
        "{model}", MODEL).replace("{cwd}", str(agy.work.resolve()))
    _, res, events = run(agy, [{"raw": raw}, {"wait_stdin": True}], exit_code=0, prompt="SECRET-P2")
    assert res["exit_code"] == 0 and res["ok"] is False
    assert _stdin_logged(agy) == ""
    _no_text(events, res, EARLY_TEXT, "SECRET-P2")
