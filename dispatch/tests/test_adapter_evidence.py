"""Isolated provider records only, no CLI, checkout, account or remote service."""
import json
import os
import subprocess
import sys

import pytest

from adapters.claude_code import ClaudeCodeAdapter
from adapters.codex import CodexAdapter
from adapters.evidence import public_event
from adapters.gemini import GeminiAdapter

PASS = "...  [100%]\n3 passed in 0.03s"
FAIL = "F..  [100%]\n1 failed, 2 passed in 0.03s"
EMPTY = dict(version=1, passed=0, failed=0, blocked=0)


def counts(adapter):
    return adapter.final_result()["test_evidence"]


def item(key="one", command="pytest -q", output=PASS, code=0, **extra):
    return dict(type="item.completed", item=dict(type="command_execution", id=key, command=command,
                aggregated_output=output, exit_code=code, **extra))


def test_codex_calls_and_task_outcome_are_independent():
    a = CodexAdapter(None)
    for record in (item(command="/bin/bash -lc 'python3 -m pytest -q tests'"), item(),
                   item("two", output=FAIL, code=1, status="failed"),
                   item("three", output="Permission denied", code=126),
                   dict(type="item.completed", item=dict(type="agent_message", text=PASS)),
                   dict(type="turn.completed", usage={"input_tokens": 33})):
        a.on_json(record)
    a.on_json(item("late"))
    assert a.final_result()["ok"]
    assert counts(a) == dict(version=1, passed=1, failed=1, blocked=1)
    assert counts(CodexAdapter(None)) == EMPTY


@pytest.mark.parametrize("cmd", [
    "echo pytest", "printf '3 passed in 0.03s'", "pip install pytest", "python -c pytest",
    "pytest --collect-only", "pytest --version", "pytest -h", "pytest --fixtures",
    "pytest || true", "pytest; echo ok", "pytest | cat", "pytest\necho ok", "pytest > out",
    "bash -lc 'echo pytest'", "bash -lc 'pytest && echo ok'", "bash -lc 'pytest $(echo ok)'",
    "python -m pytest --setup-only", "pytest -p fake", "./pytest", "/tmp/pytest", "pytest '",
    "pytest --help", "npm install", ["pytest", {}], None, 1,
])
def test_not_an_execution(cmd):
    a = CodexAdapter(None)
    a.on_json(item(command=cmd))
    assert counts(a) == EMPTY


@pytest.mark.parametrize("output,code", [
    ("", 0), ("3 passed", 0), ("0 passed in 0.1s", 0), ("no tests ran in 0.01s", 5),
    ("1 skipped in 0.01s", 0), ("1 passed, 2 skipped in 0.01s", 0), ("1 xpassed in 0.2s", 0),
    ("I ran 3 passed in 0.1s", 0), ("3 passed in 0.01s\nactually failed", 0),
    (PASS, False), (PASS, "0"), (PASS, None), (PASS, 1), (FAIL, 0), (PASS, -9), ({}, 0),
])
def test_requires_consistent_exit_and_summary(output, code):
    a = CodexAdapter(None)
    a.on_json(item(output=output, code=code))
    assert counts(a) == EMPTY


def test_codex_legacy_pair_and_isolation():
    a = CodexAdapter(None)
    a.on_json(dict(type="thread.started", thread_id="current"))
    a.on_json(dict(item(), thread_id="other"))
    a.on_json(dict(item(), type="item.started"))
    a.on_json(item("bad", status="in_progress"))
    end = dict(msg=dict(type="exec_command_end", call_id="u", stdout="Ran 2 tests in 0.100s\n\nOK",
                        exit_code=0))
    assert counts(a) == EMPTY
    a.on_json(dict(msg=dict(type="exec_command_begin", call_id="u", command=["python", "-m", "unittest"])))
    b = CodexAdapter(None)
    b.on_json(end)
    assert counts(b) == EMPTY
    a.on_json(end)
    a.on_json(end)
    assert counts(a) == dict(EMPTY, passed=1)


def claude(key, output=None, **flags):
    block = (dict(type="tool_use", name="Bash", input={"command": "pytest -q"}, id=key)
             if output is None else dict(type="tool_result", tool_use_id=key, content=output, **flags))
    return dict(type="assistant" if output is None else "user", message=dict(content=[block]))


def test_claude_pair_denials_replay_and_duplicates():
    a = ClaudeCodeAdapter(None)
    for e in (claude("a"), claude("a", PASS, is_error=False), claude("a", PASS, is_error=False),
              claude("b"), claude("b", FAIL, is_error=True), claude("c"),
              claude("d"), claude("d", PASS), claude("missing", PASS, is_error=False),
              dict(claude("old"), isReplay=True), claude("old", PASS, is_error=False),
              claude("interrupted"), dict(claude("interrupted", PASS, is_error=False),
                                          tool_use_result={"interrupted": True}),
              dict(type="result", result="100 passed", permission_denials=[
                  dict(tool_name="Bash", tool_use_id="c"), dict(tool_name="Read")])):
        a.on_json(e)
    assert a.final_result()["denied"] == ["Bash", "Read"]
    assert counts(a) == dict(version=1, passed=1, failed=1, blocked=1)


def step(idx, state="DONE", **info):
    return dict(event="step_update", conversation_id="main", step_update=dict(
        step_type="tool", state=state, step_index=idx, tool_name="run_command",
        tool_info=dict(parameters={"CommandLine": "pytest"}, **info)))


def test_gemini_main_delivered_steps_only():
    a = GeminiAdapter(None)
    a.session_id = "main"
    a.on_json(step(0, output=PASS, exit_code=0))
    a._prompt_delivered = a._prompt_written = True
    for e in (step(1, "ACTIVE"), step(2, output=PASS), step(3, output=PASS, exit_code=0),
              step(3, output=PASS, exit_code=0), step(4, output=FAIL, exit_code=1),
              step(5, output=PASS, exit_code=0, error={"type": "permission_denied"})):
        a.on_json(e)
    assert counts(a) == dict(version=1, passed=1, failed=1, blocked=1)
    a.on_json(dict(step(6, output=PASS, exit_code=0), conversation_id="other"))
    assert counts(a) == EMPTY


def test_projection_keeps_usage_and_only_command_previews():
    for record in [item(), claude("x"), dict(claude("x", PASS), tool_use_result={"stdout": PASS}),
                   dict(msg=dict(type="exec_command_end", stdout=PASS)),
                   dict(type="result", permission_denials=[dict(tool_name="Bash", tool_input="pytest")])]:
        projected = public_event(record)
        if record.get("type") == "assistant":
            assert projected["message"]["content"][0].pop("command") == "pytest -q"
        if record.get("type") == "item.completed":
            assert projected["item"].pop("command") == "pytest -q"
        safe = json.dumps(projected)
        assert "pytest" not in safe and "passed" not in safe
    usage = dict(type="turn.completed", usage={"input_tokens": 9})
    assert public_event(usage) == usage


@pytest.mark.parametrize("output", [
    "3 passed in 0.1s", "... [100%]\n999 passed in 0.1s", "... [50%]\n3 passed in 0.1s",
    "... [100%]\n3 passed, 1 skipped in 0.1s", "... [100%]\n3 passed, 3 passed in 0.1s",
])
def test_pytest_summary_alone_or_inconsistent_counts_are_not_proof(output):
    a = CodexAdapter(None)
    a.on_json(item(output=output))
    assert counts(a) == EMPTY


def test_codex_turn_boundary_denied_and_conflicting_terminal():
    a = CodexAdapter(None)
    a.on_json(dict(type="turn.started", turn_id="now"))
    a.on_json(dict(item("old"), turn_id="previous"))
    a.on_json(item("denied", error={"code": "permission_denied"}))
    a.on_json(item("conflict"))
    a.on_json(item("conflict", output=FAIL, code=1))
    assert counts(a) == dict(EMPTY, failed=1, blocked=1)


def test_worker_prepared_python_verbose_pytest_and_unittest_failure():
    a = CodexAdapter(None)
    a.test_bin = "/prepared/bin"
    a.on_json(item(command="/prepared/bin/python -m pytest -v", output=(
        "test_a.py::test_case PASSED [100%]\n=== 1 passed in 0.01s ===")))
    a.on_json(item("u", command="python3 -m unittest discover", code=1,
                   output="F\nRan 1 test in 0.001s\n\nFAILED (failures=1)"))
    assert counts(a) == dict(EMPTY, passed=1, failed=1)


def test_claude_explicit_null_exit_and_permission_override():
    a = ClaudeCodeAdapter(None)
    for e in (claude("a"), claude("a", PASS, is_error=False, exit_code=None),
              claude("b"), claude("b", PASS, is_error=False),
              dict(type="result", permission_denials=[dict(tool_name="Bash", tool_use_id="b")])):
        a.on_json(e)
    assert counts(a) == dict(EMPTY, blocked=1)


@pytest.mark.parametrize("flags", [
    {"skipped": True}, {"timed_out": True}, {"dry_run": True}, {"cancelled": True},
    {"interrupted": True}, {"status": "failed"}, {"status": "skipped"},
])
def test_incomplete_execution_overrides_zero_exit(flags):
    a = CodexAdapter(None)
    a.on_json(item(**flags))
    assert counts(a) == EMPTY


def test_gemini_split_step_and_late_completion():
    a = GeminiAdapter(None)
    a.session_id = "main"
    a._prompt_delivered = a._prompt_written = True
    a.on_json(step(7, "ACTIVE"))
    completed = step(7, output={"stdout": PASS, "exit_code": 0})
    del completed["step_update"]["tool_info"]["parameters"]
    a.on_json(completed)
    a.on_json(dict(event="result", conversation_id="main", result={"status": "SUCCESS"}))
    a.on_json(step(8, output=FAIL, exit_code=1))
    assert counts(a) == dict(EMPTY, passed=1)
    assert [e.get("command") for e in a._pending] == ["pytest", None]
    assert all(s not in json.dumps(a._pending) for s in ("tool_info", "CommandLine", "passed"))


@pytest.mark.parametrize("command,seen", [
    ("python -m pytest --tb=short tests/test_a.py", True), ("pytest -k 'a or (b and not c)' tests/test_a.py", True),
    ("pytest 'tests/test_a.py::test_b[a b-:x:]'", True), ("timeout 580 python -m pytest tests/test_a.py", True),
    ("timeout -k 5 9m pytest -q", True), ("bash -lc 'timeout 60 pytest -q --tb=line'", True),
    ("pytest -k 'a;b'", False), ("pytest 'tests/test_a.py::test_b[$(x)]'", False), ("pytest 'a b'", False),
    ("timeout pytest", False), ("timeout 60 echo pytest", False), ("timeout 60 pytest; true", False),
    ("pytest --tb=short | tail -5", False), ("pytest --tb=other", False), ("python -m 'pytest x'", False)])
def test_harmless_options_are_recognized(command, seen):
    a = CodexAdapter(None)
    a.on_json(item(command=command))
    assert counts(a) == dict(EMPTY, passed=int(seen))


@pytest.mark.parametrize("end,seen", [
    ("3 passed in 61.00s (0:01:01)", 1), ("3 passed, 4 deselected in 1.00s", 1), ("3 passed in 90061.0s (1 day, 1:01:01)", 1),
    ("3 passed in 61.00s (soon)", 0), ("4 passed in 61.00s (0:01:01)", 0)])
def test_long_runs_end_with_a_clock_time(end, seen):
    a = CodexAdapter(None)
    a.on_json(item(output=f"...  [100%]\n==== {end} ===="))
    assert counts(a) == dict(EMPTY, passed=seen)


def test_errors_of_real_pytest_runs(tmp_path):
    (tmp_path / "test_a.py").write_text('''import pytest
@pytest.fixture
def server():
    raise OSError(49, "Can't assign requested address " + "x" * 90)
def test_setup(server): pass
def test_long(): assert 1 == 2, "long " * 40 + "end"
def test_ok(): pass
@pytest.fixture
def after():
    yield
    raise OSError(3, "after")
def test_both(after): raise ValueError("own")
''')
    (tmp_path / "test_b.py").write_text("import not_here\n")
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "PYTEST_ADDOPTS")}

    def details(*args):
        r = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args], cwd=tmp_path, env=env,
                           capture_output=True, text=True)
        adapter = CodexAdapter(lambda _: None)
        adapter.evidence.codex(item(command="python -m pytest " + " ".join(args), output=r.stdout, code=r.returncode), "")
        return adapter.evidence

    for style in ("--tb=line", "--tb=short"):
        found = details(style, "test_a.py").details()
        setup, long, both = (found["test_a.py::test_" + n] for n in ("setup", "long", "both"))
        assert setup["error"].endswith("x" * 90) and "Can't assign requested address" in setup["error"], style
        assert (setup["phase"], long["phase"], both["phase"]) == ("setup", "call", "call")
        assert long["error"].startswith("AssertionError: long long") and both["error"] == "ValueError: own"
        assert setup["os"] == {"darwin": "macos"}.get(sys.platform, sys.platform) and setup["python"][0] == "3"
        assert "test_a.py::test_ok" not in found
    stopped = details("--tb=line", "test_a.py", "test_b.py")
    assert stopped.details() == {"test_b.py": {**stopped.details()["test_b.py"], "phase": "collect",
                                               "error": "ModuleNotFoundError: No module named 'not_here'"}}
    assert [r["targets"] for r in stopped.runs()] == [["test_b.py"]]      # test_a.py did not run at all
