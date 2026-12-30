"""Isolated lease, command, wrapper and resume checks. No installed CLI or provider."""
import asyncio
import json
import sys

import httpx
import pytest

from adapters import codex
from test_backlog15_acceptance import A, pool  # noqa: F401
from worker import probe

FEATURE = "codex_defaults_v1"
ARGS = ["--model", "gpt-6.3-astra", "-c", 'model_reasoning_effort="ultra"']


@pytest.mark.parametrize("number", [0, 1, 2, 3, 4, 5, None])
@pytest.mark.parametrize("new", [False, True])
def test_first_lease_free_return_and_retry(pool, number, new):
    from server import app as s
    from worker.main import lease_payload
    pool.register(A)
    s.set_machine("alpha", {"num": number})
    tid = pool.submit(adapter="codex")
    payload = lease_payload(A)
    assert FEATURE in payload["features"]
    task = pool.request("/w/lease?wait=0", **payload) if new else {"task": pool.poll(A)}
    first = task["task"]
    assert first["id"] == tid
    assert first.get(FEATURE, False) is new   # a legacy poll cannot take the defaults
    s.unlease(tid, A)
    second = pool.request("/w/lease?wait=0", **payload)["task"]
    assert second["id"] == tid and second["attempt"] == first["attempt"]
    assert second[FEATURE] is True


def test_site_and_adapter_scope(pool, monkeypatch):
    from server import app as s

    def enabled(name):
        return s.codex_defaults_enabled({"_" + FEATURE: True}, name)

    assert enabled("codex") and not enabled("claude_code") and not enabled("gemini")
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "other.invalid")
    assert not enabled("codex")
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "")
    monkeypatch.setenv("AGENT_RUNTIME_PROJECT", "pool-synthetic")
    assert not enabled("codex")


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_CODEX_BIN", "synthetic")
    return str(tmp_path)


@pytest.mark.parametrize("trusted,dev,profile", [
    (True, True, True), (False, False, False), (False, True, False), (False, True, True)])
@pytest.mark.parametrize("resume", [None, "synthetic-thread"])
def test_only_selection_changes(work, monkeypatch, trusted, dev, profile, resume):
    monkeypatch.setattr(codex, "profiles_supported", lambda _: profile)
    a = codex.CodexAdapter(None)
    a.trusted = trusted
    a.dev_domains = ["example.invalid"] if dev else None
    original = a.command(work, None)
    a.requested_model, a.requested_effort = codex.task_selection({FEATURE: True})
    assert a.command(work, resume) == original + ARGS + (["resume", resume] if resume else [])
    assert "--model" not in original
    assert not any("reasoning_effort" in arg for arg in probe.command("codex", work))
    assert "--model" not in probe.command("codex", work)


def test_explicit_and_legacy():
    assert codex.task_selection({}) == (None, None)
    assert codex.task_selection({FEATURE: True, "model": "custom"}) == ("custom", "ultra")
    assert codex.task_selection({FEATURE: True, "reasoning_effort": "low"}) == ("gpt-6.3-astra", "low")
    assert codex.task_selection({"requested_model": "custom", "model_reasoning_effort": "high"}) == ("custom", "high")


@pytest.mark.parametrize("relay", [False, True])
def test_forwarding(work, tmp_path, monkeypatch, relay):
    binary = tmp_path / "fake-cli"
    binary.write_text(f"""#!{sys.executable}
import json, sys
assert sys.stdin.read() == 'synthetic'
print(json.dumps(dict(type='item.completed', item=dict(type='agent_message', text=json.dumps(sys.argv[1:])))))
print(json.dumps(dict(type='turn.completed')))
""")
    binary.chmod(0o700)
    wrapper = tmp_path / "fake-relay"
    wrapper.write_text('#!/bin/sh\nexec "$(dirname "$0")/fake-cli" -c model_provider=hops "$@"\n')
    wrapper.chmod(0o700)
    monkeypatch.setenv("AGENT_RUNTIME_CODEX_BIN", str(wrapper if relay else binary))

    async def emit(*args):
        pass

    async def run():
        a = codex.CodexAdapter(emit)
        a.requested_model, a.requested_effort = codex.task_selection({FEATURE: True})
        await a.submit("synthetic", work)
        return await a.result()

    result = asyncio.run(run())
    assert result["ok"] and "model" not in result
    argv = json.loads(result["final_text"])
    assert argv[-4:] == ARGS
    assert argv[:3] == (["-c", "model_provider=hops", "exec"] if relay else ["exec", "--json", "--sandbox"])


@pytest.mark.parametrize("error", ["model is not supported", "invalid value for model_reasoning_effort"])
def test_unsupported_and_missing_session(work, monkeypatch, error):
    from worker import main
    monkeypatch.setattr(main, "resolve_programs", lambda: {})
    monkeypatch.setattr(main, "available", lambda _: ["codex"])
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **kw: None)
    calls, receipts = [], []

    class Synthetic(codex.CodexAdapter):
        async def submit(self, prompt, cwd, resume=None):
            calls.append(self.command(cwd, resume))

        async def result(self):
            self.diagnostic = "no rollout found for thread id: fake" if len(calls) == 1 else error
            return dict(self.final_result(), exit_code=1)

    async def post(path, body):
        if path.endswith("/complete"):
            receipts.append(body)
        return httpx.Response(200)

    monkeypatch.setitem(main.ADAPTERS, "codex", Synthetic)
    w = main.Worker()
    w.post = post
    asyncio.run(w.run_task(dict(id="synthetic", adapter="codex", prompt="test", trusted=True,
                                native_session_id="fake", workbench_continuation=True, codex_defaults_v1=True)))
    assert len(calls) == 2 and calls[0] == calls[1] + ["resume", "fake"]
    assert calls[1][-4:] == ARGS
    assert receipts[0]["status"] == "failed" and "推理强度" in receipts[0]["error_msg"]


def test_json_rejection_is_not_usage_or_success():
    a = codex.CodexAdapter(None)
    a.requested_model, a.requested_effort = codex.task_selection({FEATURE: True})
    a.on_json({"type": "turn.failed", "error": {"message": "Unsupported value: reasoning.effort"}})
    result = a.final_result()
    assert not result["ok"] and result["error"] == "Unsupported value: reasoning.effort"
    assert "selection_error" in result
    assert not {"actual_model", "model", "model_limited"} & result.keys()


@pytest.mark.parametrize("selection", [{FEATURE: True}, {"model": "custom", "reasoning_effort": "low"}])
def test_selection_never_uses_claude_fallback(work, monkeypatch, selection):
    from worker import main
    monkeypatch.setattr(main, "resolve_programs", lambda: {})
    monkeypatch.setattr(main, "available", lambda _: ["codex"])
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **kw: None)
    calls = []

    class Limited(codex.CodexAdapter):
        async def submit(self, prompt, cwd, resume=None):
            calls.append(self.command(cwd, resume))

        async def result(self):
            return dict(ok=False, exit_code=1, model_limited={"model": self.requested_model})

    async def post(path, body):
        return httpx.Response(200)

    monkeypatch.setitem(main.ADAPTERS, "codex", Limited)
    w = main.Worker()
    w.post = post
    asyncio.run(w.run_task(dict(id="synthetic", adapter="codex", prompt="test", **selection)))
    assert len(calls) == 1
    assert calls[0][-4:] == (ARGS if FEATURE in selection else
                             ["--model", "custom", "-c", 'model_reasoning_effort="low"'])


@pytest.mark.parametrize("selection,expected", [
    ({"model": "custom"}, ("custom", "medium")),
    ({"reasoning_effort": "low"}, ("fable", "low")),
    ({FEATURE: True}, ("gpt-6.3-astra", "ultra")),
    ({FEATURE: True, "requested_model": "custom", "requested_effort": "high"}, ("custom", "high")),
])
def test_lost_then_limited_keeps_lease_selection(work, monkeypatch, selection, expected):
    """A missing session wins over a simultaneous limit. The next limit must not change model."""
    from worker import main
    monkeypatch.setattr(main, "resolve_programs", lambda: {})
    monkeypatch.setattr(main, "available", lambda _: ["codex"])
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **kw: None)
    calls, statuses = [], []

    class Synthetic(codex.CodexAdapter):
        def __init__(self, emit):
            super().__init__(emit)
            self.requested_model = "fable"
            self.requested_effort = "medium"

        async def submit(self, prompt, cwd, resume=None):
            calls.append((resume, self.requested_model, self.requested_effort))

        async def result(self):
            if len(calls) == 1:
                self.diagnostic = "no rollout found for thread id: fake"
            return dict(ok=False, exit_code=1, model_limited={"model": self.requested_model})

    async def post(path, body):
        if path.endswith("/complete"):
            statuses.append(body["status"])
        return httpx.Response(200)

    monkeypatch.setitem(main.ADAPTERS, "codex", Synthetic)
    w = main.Worker()
    w.post = post
    asyncio.run(w.run_task(dict(id="synthetic", adapter="codex", prompt="test", native_session_id="fake",
                                workbench_continuation=True, **selection)))
    assert calls == [("fake", *expected), (None, *expected)]
    assert statuses == ["failed"]
