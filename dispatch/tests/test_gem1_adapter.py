"""GeminiAdapter (Antigravity CLI `agy`) against an isolated fake `agy` binary.

Only temporary directories and synthetic data; no real CLI, account, credential file or network is used.
"""
import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

from adapters.base import CliAdapter, agent_env
from adapters.gemini import (GEMINI_MODEL_RE, GeminiAdapter, GeminiConfigError, resolve_model, task_settings,
                             turn_usage)

MODEL = "gemini-3.8-flash-high"
CONV = "conv-agy-11111111-2222-3333-4444-555555555555"
USAGE = {"input_tokens": 100, "output_tokens": 20, "thinking_tokens": 7, "cache_read_tokens": 30,
         "total_tokens": 120}

FAKE_AGY = r'''
import json, os, subprocess, sys, time

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def render(value, ctx):
    if isinstance(value, str):
        for k, v in ctx.items():
            value = value.replace("{" + k + "}", v)
        return value
    if isinstance(value, list):
        return [render(x, ctx) for x in value]
    if isinstance(value, dict):
        return {k: render(v, ctx) for k, v in value.items()}
    return value

def arg(name):
    a = sys.argv
    for i, x in enumerate(a):
        if x == name and i + 1 < len(a):
            return a[i + 1]
    return None

log = os.environ.get("FAKE_AGY_LOG")
ctx = {"model": arg("--model") or "", "conv": arg("--conversation") or "conv-fake-default", "cwd": os.getcwd()}
stdin_text = ""
stdin_read = False

def write_log():
    if log:
        with open(log, "w") as f:
            json.dump({"argv": sys.argv, "stdin": stdin_text, "cwd": os.getcwd(),
                       "env": {k: os.environ.get(k) for k in sorted(os.environ)
                               if k.startswith(("GEMINI", "GOOGLE", "AGY", "ANTIGRAVITY", "FAKE_AGY", "AGENT_RUNTIME"))}},
                      f, ensure_ascii=False)

scenario = render(json.load(open(os.environ["FAKE_AGY_SCENARIO_FILE"])), ctx)
for action in scenario.get("actions", []):
    if "emit" in action:
        emit(action["emit"])
        if (isinstance(action["emit"], dict) and action["emit"].get("event") == "init"
                and not stdin_read):
            # The official protocol emits init at stream start, before the prompt arrives.
            stdin_text = sys.stdin.readline() + sys.stdin.read()
            stdin_read = True
    elif "raw" in action:
        sys.stdout.write(action["raw"] + "\n")
        sys.stdout.flush()
    elif "stderr" in action:
        sys.stderr.write(action["stderr"] + "\n")
        sys.stderr.flush()
    elif "sleep" in action:
        time.sleep(action["sleep"])
    elif "wait_stdin" in action:
        stdin_text = sys.stdin.readline() + sys.stdin.read()
        stdin_read = True
    elif "spawn" in action:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        pidfile = os.environ.get("FAKE_AGY_PIDFILE")
        if pidfile:
            with open(pidfile, "w") as f:
                f.write(str(p.pid))
    elif "exit" in action:
        write_log()
        sys.exit(action["exit"])
write_log()
sys.exit(scenario.get("exit", 0))
'''


@pytest.fixture
def agy(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "agy"
    script.write_text("#!" + sys.executable + "\n" + FAKE_AGY)
    script.chmod(0o755)
    work = tmp_path / "task"
    work.mkdir()
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_BIN", str(script))
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)
    log = tmp_path / "agy-log.json"
    monkeypatch.setenv("FAKE_AGY_LOG", str(log))
    state = {"n": 0}

    def write(actions=(), exit_code=0):
        state["n"] += 1
        path = tmp_path / f"scenario-{state['n']}.json"
        path.write_text(json.dumps({"actions": list(actions), "exit": exit_code}, ensure_ascii=False))
        monkeypatch.setenv("FAKE_AGY_SCENARIO_FILE", str(path))
        return path

    write()
    return SimpleNamespace(root=tmp_path, work=work, script=script, log=log, write=write, monkeypatch=monkeypatch)


def init_action(conv=CONV, permission_mode="request-review", cwd="{cwd}", model="{model}", drop_model=False):
    init = {"cwd": cwd, "tools": ["run_command", "write_to_file"], "permission_mode": permission_mode}
    if not drop_model:
        init["model"] = model
    return {"emit": {"event": "init", "conversation_id": conv, "init": init}}


def success_actions(response="最终答复：完成。", usage=USAGE, conv=CONV, permission_mode="request-review",
                    cwd="{cwd}", model="{model}", drop_model=False, tool_error=None):
    tool_info = {"name": "run_command", "parameters": {"CommandLine": "echo TOOL-ARG-SECRET-zzz"},
                 "output": "TOOL-OUTPUT-SECRET-zzz"}
    if tool_error is not None:
        tool_info["error"] = tool_error
    return [
        init_action(conv, permission_mode, cwd, model, drop_model),
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": conv, "step_index": 0, "state": "DONE", "step_type": "user_input"}}},
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": conv, "step_index": 1, "state": "ACTIVE", "step_type": "agent_response",
            "text_delta": "正在"}}},
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": conv, "step_index": 1, "state": "DONE", "step_type": "agent_response",
            "text_delta": "正在处理。"}}},
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": conv, "step_index": 2, "state": "DONE", "step_type": "tool",
            "tool_name": "run_command", "tool_info": tool_info}}},
        {"emit": {"event": "result", "conversation_id": conv, "result": {
            "conversation_id": conv, "status": "SUCCESS", "response": response, "duration_seconds": 1.25,
            "num_turns": 3, "usage": usage}}},
    ]


def simple_actions(status="SUCCESS", response="ok", usage=None, conv=CONV, error=None, with_usage=True):
    result = {"conversation_id": conv, "status": status, "response": response, "duration_seconds": 0.1,
              "num_turns": 1}
    if usage is not None:
        result["usage"] = usage
    elif with_usage:
        result["usage"] = USAGE
    if error is not None:
        result["error"] = error
    return [init_action(conv),
            {"emit": {"event": "result", "conversation_id": conv, "result": result}}]


def run(agy, actions=None, exit_code=0, prompt="hello", resume=None, configure=None, timeout=20):
    if actions is not None:
        agy.write(actions, exit_code)
    events = []

    async def go():
        async def emit(kind, payload):
            events.append({"kind": kind, "payload": payload})

        adapter = GeminiAdapter(emit)
        if configure:
            configure(adapter)
        await adapter.submit(prompt, str(agy.work), resume=resume)
        res = await asyncio.wait_for(adapter.result(), timeout)
        return adapter, res

    adapter, res = asyncio.run(go())
    return adapter, res, events


def stdout_payloads(events):
    return [e["payload"] for e in events if e["kind"] == "stdout"]


# ---- command / configuration contract

def test_command_contract(agy):
    adapter = GeminiAdapter(lambda *_: None)
    cmd = adapter.command(str(agy.work), None)
    assert cmd[0] == str(agy.script)
    assert cmd[cmd.index("--input-format") + 1] == "stream-json"
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"
    assert "--disable-slash-commands" in cmd and "--sandbox" in cmd
    assert "--dangerously-skip-permissions" not in cmd
    for forbidden in ("--continue", "-c", "--yolo", "--mode", "--auto", "--remote-control", "--remote-agent",
                      "--add-dir", "--project", "--new-project", "--json-schema", "--print-timeout"):
        assert forbidden not in cmd, forbidden
    assert cmd[cmd.index("--model") + 1] == MODEL
    settings = json.loads(cmd[cmd.index("--settings") + 1])
    assert settings["useG1Credits"] is False
    assert settings["modelProvider"] == ""
    assert settings["agentMode"] == "accept-edits"
    assert settings["toolPermission"] == "request-review"
    assert settings["enableTerminalSandbox"] is True
    assert settings["allowNonWorkspaceAccess"] is False
    assert settings["disableSlashCommands"] is True
    root = str(agy.work.resolve())
    allow, deny = settings["permissions"]["allow"], settings["permissions"]["deny"]
    assert f"read_file({root})" in allow and f"write_file({root})" in allow
    assert "command(git -C repo commit)" in allow and "command(pytest)" in allow
    assert "read_file(~/.ssh)" in deny and "write_file(~/.gemini)" in deny
    assert "command(git push)" in deny and "command(git -C repo push)" in deny
    assert "command(curl)" in deny and "command(ssh)" in deny and "read_url(*)" in deny
    assert "unsandboxed(*)" in deny and "mcp(*)" in deny
    assert "read_url(*)" not in allow and "command(*)" not in allow and "*" not in deny
    # only --conversation resumes; never the most recent conversation
    cmd2 = adapter.command(str(agy.work), "conv-abc_123:456")
    assert cmd2[cmd2.index("--conversation") + 1] == "conv-abc_123:456"
    assert "--continue" not in cmd2 and "-c" not in cmd2
    for bad in ("-c", "--continue", "a b", "line\nbreak", "x" * 200):
        with pytest.raises(GeminiConfigError):
            adapter.command(str(agy.work), bad)
    assert "--conversation" not in cmd


def test_model_only_explicit_gemini(agy, monkeypatch):
    adapter = GeminiAdapter(lambda *_: None)
    for bad in ("opus", "claude-sonnet-4", "gpt-5", "gemini", "gemini-", "gemini-3/high", "gemini-3 high",
                "GEMINI-3.8-flash-high", "-gemini-3", "gemini-\n-3"):
        adapter.requested_model = bad
        with pytest.raises(GeminiConfigError):
            adapter.command(str(agy.work), None)
    monkeypatch.delenv("AGENT_RUNTIME_GEMINI_MODEL")
    with pytest.raises(GeminiConfigError):
        GeminiAdapter(lambda *_: None).command(str(agy.work), None)
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", "claude-opus-4")
    with pytest.raises(GeminiConfigError):
        GeminiAdapter(lambda *_: None).command(str(agy.work), None)
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", "gemini-4-neon-xhigh")
    assert resolve_model() == "gemini-4-neon-xhigh"
    assert resolve_model("gemini-pro-orchestrator") == "gemini-pro-orchestrator"
    cmd = GeminiAdapter(lambda *_: None).command(str(agy.work), None)
    assert cmd[cmd.index("--model") + 1] == "gemini-4-neon-xhigh"
    # a foreign fallback model never reaches the CLI (no process started, no log written)
    foreign = GeminiAdapter(lambda *_: None)
    foreign.requested_model = "opus"
    with pytest.raises(GeminiConfigError):
        asyncio.run(foreign.submit("hi", str(agy.work)))
    assert not agy.log.exists()
    for good in ("gemini-4-neon-xhigh", "gemini-helium-high", "gemini-4-hydrogen-medium", "gemini-pro-orchestrator",
                 "gemini-3.8-flash-high"):
        assert GEMINI_MODEL_RE.fullmatch(good)


def test_permissions_dev_domains_trusted_and_fail_closed(agy):
    adapter = GeminiAdapter(lambda *_: None)
    adapter.trusted = True                     # an earlier change trust never turns into full access for Gemini v1
    adapter.dev_domains = ["github.com", "*.pypi.org"]
    cmd = adapter.command(str(agy.work), None)
    assert "--dangerously-skip-permissions" not in cmd
    settings = json.loads(cmd[cmd.index("--settings") + 1])
    assert settings["toolPermission"] == "request-review" and settings["agentMode"] == "accept-edits"
    assert settings["enableTerminalSandbox"] is True
    allow, deny = settings["permissions"]["allow"], settings["permissions"]["deny"]
    assert "read_url(github.com)" in allow and "read_url(*.pypi.org)" in allow
    assert "read_url(*)" not in deny and "execute_url(*)" in deny
    # an invalid dev domain cannot be enforced: fail closed instead of dropping the restriction
    adapter.dev_domains = ["github.com", "evil host/path"]
    with pytest.raises(GeminiConfigError):
        adapter.command(str(agy.work), None)
    # a task directory that would break a rule target is refused too
    weird = agy.root / "bad)name"
    weird.mkdir()
    adapter.dev_domains = None
    with pytest.raises(GeminiConfigError):
        adapter.command(str(weird), None)
    with pytest.raises(GeminiConfigError):
        task_settings(str(agy.work), dev_domains=["http://github.com"])


def test_submit_stdin_json_and_env_scrub(agy):
    mp = agy.monkeypatch
    mp.setenv("GEMINI_API_KEY", "synthetic-key-value")
    mp.setenv("GOOGLE_API_KEY", "synthetic-google-key")
    mp.setenv("GOOGLE_GENAI_API_KEY", "synthetic-genai-key")
    mp.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/not-a-real-credential.json")
    mp.setenv("GEMINI_BASE_URL", "https://relay.invalid")
    mp.setenv("AGY_USE_G1_CREDITS", "true")
    mp.setenv("ANTIGRAVITY_API_KEY", "synthetic-agy-key")
    mp.setenv("FAKE_AGY_KEEP", "kept-value")
    prompt = 'line1 "quoted"\n/model /usage 中文 {"x": 1}'
    _, res, _ = run(agy, success_actions(response="ok"), prompt=prompt)
    log = json.loads(agy.log.read_text())
    expected = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
    assert log["stdin"] == expected
    assert log["stdin"].count("\n") == 1 and log["stdin"].endswith("}\n")
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
                "GEMINI_BASE_URL", "AGY_USE_G1_CREDITS", "ANTIGRAVITY_API_KEY"):
        assert log["env"][key] in ("", None), (key, log["env"][key])
    assert log["env"]["FAKE_AGY_KEEP"] == "kept-value"
    assert not any(k.startswith("AGENT_RUNTIME_") for k in log["env"])
    # the official flags reached the CLI unchanged
    assert log["argv"][log["argv"].index("--input-format") + 1] == "stream-json"
    assert log["argv"][log["argv"].index("--output-format") + 1] == "stream-json"
    assert "--disable-slash-commands" in log["argv"] and "--sandbox" in log["argv"]
    assert res["ok"] is True and res["subtype"] == "success"


# ---- success / events / usage

def test_success_stream_events_and_usage(agy):
    adapter, res, events = run(agy, success_actions(response="已全部完成。"))
    assert res["ok"] is True and res["subtype"] == "success" and res["error"] is None
    assert res["final_text"] == "已全部完成。"
    assert res["model"] == MODEL
    assert res["num_turns"] == 3 and res["duration_ms"] == 1250
    assert res["exit_code"] == 0 and res["denied"] is None
    assert res["native_session_id"] == CONV
    assert not any(e["kind"] == "stderr" for e in events)
    out = stdout_payloads(events)
    blob = json.dumps(events, ensure_ascii=False)
    for forbidden in (CONV, "TOOL-ARG-SECRET-zzz", "TOOL-OUTPUT-SECRET-zzz", "conversation_id", "CommandLine",
                      "tool_info", "parameters"):
        assert forbidden not in blob, forbidden
    assert [p for p in out if p.get("type") == "gemini.init"] == [{"type": "gemini.init", "model": MODEL}]
    steps = [p for p in out if p.get("type") == "gemini.step"]
    assert [s["step_type"] for s in steps] == ["user_input", "agent_response", "agent_response", "tool"]
    assert [s.get("text_delta") for s in steps if s.get("text_delta")] == ["正在处理。"]
    active = next(s for s in steps if s.get("step_type") == "agent_response" and s.get("state") == "ACTIVE")
    assert "text_delta" not in active                 # complete text is sanitised once at DONE, never split
    done = next(s for s in steps if s.get("step_type") == "agent_response" and s.get("state") == "DONE")
    assert done.get("text_delta") == "正在处理。"
    tool = next(s for s in steps if s["step_type"] == "tool")
    assert tool == {"type": "gemini.step", "step_index": 2, "state": "DONE", "step_type": "tool",
                    "tool_name": "run_command", "command": "echo [credential]"}
    completed = [p for p in out if p.get("type") == "turn.completed"]
    assert completed == [{"type": "turn.completed", "usage": {
        "input_tokens": 130, "output_tokens": 20, "cached_input_tokens": 30, "thinking_tokens": 7}}]
    # input already includes the cached subset: 100 + 30 = 130, not 100 + 30 counted twice in total
    assert completed[0]["usage"]["input_tokens"] == 100 + 30
    assert completed[0]["usage"]["output_tokens"] == 20            # thinking (7) is official-separate, not folded
    assert out[0] == {"type": "gemini.init", "model": MODEL}
    assert out[-1]["type"] == "turn.completed"
    results = [p for p in out if p.get("type") == "gemini.result"]
    assert len(results) == 1
    assert results[0]["ok"] is True and results[0]["subtype"] == "success" and results[0]["status"] == "SUCCESS"
    assert results[0]["response"] == "已全部完成。" and results[0]["num_turns"] == 3
    assert adapter.diagnostic == ""


def test_resume_uses_conversation_only_and_scrubs_id(agy):
    conv = "conv-resume-1234-5678"
    _, res, events = run(agy, success_actions(response=f"继续完成，引用 {conv}", conv=conv), resume=conv)
    log = json.loads(agy.log.read_text())
    assert log["argv"][log["argv"].index("--conversation") + 1] == conv
    assert "--continue" not in log["argv"] and "-c" not in log["argv"]
    assert res["ok"] is True and res["native_session_id"] == conv
    assert conv not in res["final_text"] and "[session]" in res["final_text"]
    assert conv not in json.dumps(events, ensure_ascii=False)


# ---- permission denials / settings

def test_tool_denied_stderr_exit_zero_not_success(agy):
    actions = success_actions(response="我给出了建议，但命令被拒绝。")
    raw_notice = ("notice: Tool `run_command` was soft-denied: it requires approval. "
                  "Add an allow rule under permissions.allow to permit it.")
    actions = actions[:-1] + [{"stderr": raw_notice}] + actions[-1:]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["exit_code"] == 0
    assert res["ok"] is False
    assert res["subtype"] == "permission_denied"
    assert res["denied"] == ["run_command"]
    assert res["error"] == "tool permission denied: run_command"
    assert res["final_text"] == "我给出了建议，但命令被拒绝。"       # the valid answer is kept
    out = stdout_payloads(events)
    assert any(p.get("type") == "gemini.notice" and p.get("code") == "permission_denied"
               and p.get("tool") == "run_command" for p in out)
    result_ev = next(p for p in out if p.get("type") == "gemini.result")
    assert result_ev["ok"] is False and result_ev["subtype"] == "permission_denied"
    assert result_ev["response"] == "我给出了建议，但命令被拒绝。"
    blob = json.dumps(events, ensure_ascii=False) + json.dumps(res, ensure_ascii=False)
    for raw in ("soft-denied", "requires approval", "permissions.allow", "Tool `run_command`"):
        assert raw not in blob, raw


def test_tool_denied_via_tool_info_error_exit_zero_not_success(agy):
    actions = success_actions(response="answer", tool_error={"type": "permission_denied",
                                                             "message": "permission denied by policy: secret detail"})
    _, res, events = run(agy, actions, exit_code=0)
    assert res["exit_code"] == 0 and res["ok"] is False
    assert res["subtype"] == "permission_denied" and res["denied"] == ["run_command"]
    assert res["final_text"] == "answer"
    assert "secret detail" not in json.dumps(events, ensure_ascii=False) + json.dumps(res, ensure_ascii=False)
    tool = next(p for p in stdout_payloads(events) if p.get("type") == "gemini.step" and p.get("step_type") == "tool")
    assert tool["tool_error"] is True and "tool_info" not in tool


def test_denial_without_tool_name_still_fails(agy):
    actions = success_actions(response="ok")
    actions = actions[:-1] + [{"stderr": "Warning: a tool call was soft-denied."}] + actions[-1:]
    _, res, _ = run(agy, actions, exit_code=0)
    assert res["exit_code"] == 0 and res["ok"] is False
    assert res["subtype"] == "permission_denied" and res["denied"] == ["unknown"]
    assert res["error"] == "tool permission denied: unknown"


@pytest.mark.parametrize("kwargs,needle", [
    ({"permission_mode": "always-proceed"}, "mode_always-proceed"),
    ({"permission_mode": "auto"}, "mode_auto"),
    ({"cwd": "/tmp/not-the-task-directory"}, "workdir_mismatch"),
])
def test_init_permission_downgrade_fails_closed(agy, kwargs, needle):
    _, res, events = run(agy, success_actions(response="ok", **kwargs), exit_code=0)
    assert res["exit_code"] == 0
    assert res["ok"] is False and res["subtype"] == "permission_settings"
    assert needle in res["error"] and res["error"].startswith("permission settings not enforced:")
    assert res["final_text"] is None      # the prompt was withheld: a later terminal answered nothing we sent
    # model itself was verified, so the init event is still the verified model only
    assert [p for p in stdout_payloads(events) if p.get("type") == "gemini.init"] == [
        {"type": "gemini.init", "model": MODEL}]


# ---- model mismatch

@pytest.mark.parametrize("reported", ["gemini-4-neon-xhigh", "gemini-other-high", "claude-opus-4-5", "gpt-5"])
def test_model_mismatch_or_foreign_model_fails(agy, reported):
    _, res, events = run(agy, success_actions(response="ok", model=reported), exit_code=0)
    assert res["ok"] is False and res["subtype"] == "model"
    assert res["error"].startswith("invalid model selection:")
    assert res["model"] is None
    assert res["final_text"] is None      # prompt withheld after the rejected init: its terminal is not forwarded
    assert reported not in json.dumps(events, ensure_ascii=False) + json.dumps(res, ensure_ascii=False)
    assert not any(p.get("type") == "gemini.init" for p in stdout_payloads(events))
    assert any(p.get("type") == "gemini.notice" and p.get("code") in ("model_mismatch", "not_gemini")
               for p in stdout_payloads(events))


def test_model_unverified_when_init_omits_model_or_no_init(agy):
    _, res, events = run(agy, success_actions(response="ok", drop_model=True), exit_code=0)
    assert res["ok"] is False and res["subtype"] == "model"
    assert "model_unverified" in res["error"]
    assert not any(p.get("type") == "gemini.init" for p in stdout_payloads(events))
    # no init at all
    no_init = [{"emit": {"event": "result", "conversation_id": CONV, "result": {
        "conversation_id": CONV, "status": "SUCCESS", "response": "ok2", "usage": USAGE}}}]
    _, res2, events2 = run(agy, no_init, exit_code=0)
    assert res2["ok"] is False and res2["subtype"] == "model" and "model_unverified" in res2["error"]
    assert not any(p.get("type") == "gemini.init" for p in stdout_payloads(events2))
    # error envelope from the official CLI for an unknown model (no init)
    raw_error = 'invalid model selection (--model "gemini-x" --effort ""): model is not recognized'
    actions = [{"emit": {"event": "result", "conversation_id": "", "result": {
        "conversation_id": "", "status": "ERROR", "response": "", "error": raw_error}}}]
    _, res3, events3 = run(agy, actions, exit_code=1)
    assert res3["ok"] is False and res3["subtype"] == "model"
    assert res3["error"] == "invalid model selection: model not available"
    blob = json.dumps(events3, ensure_ascii=False) + json.dumps(res3, ensure_ascii=False)
    assert "--model" not in blob and "not recognized" not in blob


# ---- quota / auth / errors

def test_quota_classification_and_no_raw_leak(agy):
    actions = [
        {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "ERROR", "response": "已完成一半",
            "error": ("You have hit your plan limit: quota exceeded, resets at 3pm. "
                      "See https://accounts.google.com/o/oauth2/auth?code=QSECRET99")}}},
        {"stderr": "Usage limit reached, please try later token=SECRETTOKEN12345 "
                   "https://example.invalid/auth?token=abc"},
    ]
    _, res, events = run(agy, actions, exit_code=1)
    assert res["ok"] is False and res["subtype"] == "quota"
    assert res["error"] == "usage limit reached"
    assert res["final_text"] is None      # terminal before init/prompt delivery: irreversible, no text forwarded
    assert "已完成一半" not in json.dumps(events, ensure_ascii=False)
    out = stdout_payloads(events)
    assert any(p.get("type") == "gemini.notice" and p.get("code") == "quota" for p in out)
    blob = json.dumps(events, ensure_ascii=False) + json.dumps(res, ensure_ascii=False)
    for secret in ("QSECRET99", "SECRETTOKEN12345", "accounts.google.com", "https://", "resets at 3pm",
                   "You have hit", "Usage limit reached"):
        assert secret not in blob, secret


def test_auth_classification_and_no_auth_link(agy):
    actions = [
        {"stderr": "Authentication required. Run `agy login` and open "
                   "https://accounts.google.com/o/oauth2/auth?code=AUTHSECRET99"},
        {"emit": {"event": "result", "conversation_id": "", "result": {
            "conversation_id": "", "status": "ERROR", "response": "",
            "error": "401 unauthorized: see https://auth.example/login?token=XYZSECRET"}}},
    ]
    _, res, events = run(agy, actions, exit_code=1)
    assert res["ok"] is False and res["subtype"] == "auth"
    assert res["error"] == "authentication required: not logged in"
    out = stdout_payloads(events)
    assert any(p.get("type") == "gemini.notice" and p.get("code") == "auth" for p in out)
    blob = json.dumps(events, ensure_ascii=False) + json.dumps(res, ensure_ascii=False)
    for secret in ("AUTHSECRET99", "XYZSECRET", "accounts.google.com", "auth.example", "https://", "agy login"):
        assert secret not in blob, secret


def test_nonzero_exit_without_result_and_raw_traceback_is_safe(agy):
    own = "trace-secret-ABCDEF12345"
    agy.monkeypatch.setenv("AGENT_RUNTIME_FAKE_TOKEN", own)
    actions = [
        {"stderr": f"Traceback (most recent call last):\n  File /secret/path.py line 1\n"
                   f"RuntimeError: boom {own} https://accounts.google.com/o/oauth2/auth?code=TRACE"},
        {"raw": f"garbage {own}"},
    ]
    adapter, res, events = run(agy, actions, exit_code=2)
    assert res["ok"] is False and res["subtype"] == "error"
    assert res["error"] == "agy exited with code 2"
    assert res["final_text"] is None
    assert adapter.diagnostic == "agy exited with code 2"
    blob = json.dumps(events, ensure_ascii=False) + json.dumps(res, ensure_ascii=False) + adapter.diagnostic
    for bad in (own, "Traceback", "/secret/path.py", "RuntimeError", "accounts.google.com", "TRACE", "garbage"):
        assert bad not in blob, bad


def test_result_error_status_generic(agy):
    actions = [init_action(),
               {"emit": {"event": "result", "conversation_id": CONV, "result": {
                   "conversation_id": CONV, "status": "ERROR", "response": "部分答复",
                   "error": "internal failure with /home/user/private/path"}}}]
    _, res, events = run(agy, actions, exit_code=1)
    assert res["ok"] is False and res["subtype"] == "error"
    assert res["error"] == "agent reported an error"
    assert res["final_text"] == "部分答复"
    blob = json.dumps(events, ensure_ascii=False) + json.dumps(res, ensure_ascii=False)
    assert "/home/user/private/path" not in blob and "internal failure" not in blob
    # no result line at all, exit 0
    _, res2, _ = run(agy, [{"stderr": "nothing useful"}], exit_code=0)
    assert res2["ok"] is False and res2["subtype"] == "error" and res2["error"] == "agy produced no result"


# ---- cancel

def test_cancel_kills_process_group(agy):
    pidfile = agy.root / "child.pid"
    agy.monkeypatch.setenv("FAKE_AGY_PIDFILE", str(pidfile))
    actions = [init_action(), {"spawn": True}, {"sleep": 60}]
    agy.write(actions, 0)

    async def go():
        events = []

        async def emit(kind, payload):
            events.append({"kind": kind, "payload": payload})

        adapter = GeminiAdapter(emit)
        await adapter.submit("sleepy", str(agy.work))
        waiter = asyncio.create_task(adapter.result())
        for _ in range(200):
            if any(e["payload"].get("type") == "gemini.init" for e in events) and pidfile.exists():
                break
            await asyncio.sleep(0.05)
        assert pidfile.exists()
        t0 = time.monotonic()
        await adapter.cancel()
        res = await asyncio.wait_for(waiter, 15)
        return adapter, res, time.monotonic() - t0, events

    adapter, res, elapsed, events = asyncio.run(go())
    assert elapsed < 12
    assert adapter.cancelled is True
    assert res["ok"] is False and res["subtype"] == "canceled" and res["error"] == "cancelled"
    assert res["exit_code"] not in (0, None)
    assert [p for p in stdout_payloads(events) if p.get("type") == "gemini.init"] == [
        {"type": "gemini.init", "model": MODEL}]
    child = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert alive is False


# ---- redaction / garbage / unknown shapes

def test_redaction_of_ids_secrets_links_and_garbage(agy):
    own = "own-worker-secret-token-98765"
    agy.monkeypatch.setenv("AGENT_RUNTIME_FAKE_TOKEN", own)
    response = (f"答案正文 ok。会话 {CONV} 密钥 {own} 令牌 ya29.a0AfH6SMBsecretvalue123456 "
                f"链接 https://accounts.google.com/o/oauth2/auth?code=AUTHCODE123 普通链接 https://example.org/docs")
    actions = [
        {"raw": f"not json at all {own} {CONV} https://accounts.google.com/o/oauth2/auth?code=RAWCODE"},
        {"raw": "[1,2,3]"},
        {"emit": {"event": "future_event", "conversation_id": CONV, "future": {"secret": own}}},
        init_action(),
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": CONV, "step_index": 1, "state": "ACTIVE", "step_type": "agent_response",
            "text_delta": f"delta {own} {CONV} ya29.se"}}},
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": CONV, "step_index": 1, "state": "DONE", "step_type": "agent_response",
            "text_delta": "cretvalue123456 https://x.test/login?token=DELTA tail"}}},
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": CONV, "step_index": 2, "state": "DONE", "step_type": "tool",
            "tool_name": "run_command", "tool_info": {
                "name": "run_command", "parameters": {"CommandLine": f"cat ~/.ssh/id_rsa # {own}"},
                "output": f"OUTPUT-SECRET-{own} https://accounts.google.com/x"}}}},
        {"stderr": f"random stderr log {own} {CONV} ya29.stderrSecret999999 "
                   f"https://accounts.google.com/o/oauth2/auth?code=STDERRCODE"},
        {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "SUCCESS", "response": response, "duration_seconds": 0.5,
            "num_turns": 2, "usage": {"input_tokens": 5, "output_tokens": 3, "cache_read_tokens": 2}}}},
    ]
    adapter, res, events = run(agy, actions)
    assert res["ok"] is True and res["native_session_id"] == CONV
    blob = (json.dumps(events, ensure_ascii=False) + json.dumps(res, ensure_ascii=False).replace(CONV, "")
            + adapter.diagnostic)
    for secret in (CONV, own, "ya29.a0AfH6SMBsecretvalue123456", "ya29.deltaSecret123456",
                   "ya29.stderrSecret999999", "AUTHCODE123", "RAWCODE", "DELTA", "STDERRCODE", "OUTPUT-SECRET",
                   "not json at all", "future_event", "conversation_id", "CommandLine", "id_rsa",
                   "accounts.google.com", "x.test/login"):
        assert secret not in blob, secret
    assert "[session]" in res["final_text"] and "[credential]" in res["final_text"]
    assert "[link]" in res["final_text"]
    assert "答案正文 ok" in res["final_text"]
    assert "https://example.org/docs" in res["final_text"]       # ordinary links in the answer stay
    out = stdout_payloads(events)
    assert sum(1 for p in out if p.get("type") == "gemini.notice" and p.get("code") == "unparsed_output") == 1
    deltas = [p.get("text_delta") for p in out if p.get("type") == "gemini.step" and p.get("text_delta")]
    assert len(deltas) == 1                           # one complete step text, sanitised as a whole
    d = deltas[0]
    assert own not in d and CONV not in d and "ya29" not in d and "https://" not in d and "x.test" not in d
    assert "[credential]" in d and "[session]" in d and "[link]" in d and d.endswith("tail")
    tool_ev = next(p for p in out if p.get("type") == "gemini.step" and p.get("step_type") == "tool")
    assert tool_ev.pop("command") == "cat 凭据文件"
    assert set(tool_ev) == {"type", "step_index", "state", "step_type", "tool_name"}
    assert [p for p in out if p.get("type") == "turn.completed"] == [
        {"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3, "cached_input_tokens": 2}}]
    result_ev = next(p for p in out if p.get("type") == "gemini.result")
    assert result_ev["response"] == res["final_text"]


def test_subagent_and_nested_ids_never_emitted(agy):
    sub = "conv-subagent-9999-aaaa"
    actions = [
        init_action(),
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": CONV, "step_index": 1, "state": "DONE", "step_type": "tool",
            "tool_name": "spawn_agent",
            "subagent_info": {"subagents": [{"type_name": "worker", "role": "worker", "conversation_id": sub,
                                             "log_uri": "https://example.invalid/log/" + sub}]}}}},
        {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "SUCCESS", "response": f"answer mentions {sub}", "num_turns": 1,
            "usage": USAGE}}},
    ]
    _, res, events = run(agy, actions)
    assert res["ok"] is True and res["native_session_id"] == CONV
    blob = json.dumps(events, ensure_ascii=False) + (res.get("final_text") or "")
    for forbidden in (sub, "log_uri", "workspace_uris", "type_name", "example.invalid/log"):
        assert forbidden not in blob, forbidden
    assert sub not in res["final_text"] and "[session]" in res["final_text"]


# ---- usage edge cases

def test_usage_missing_is_not_fake_zero(agy):
    _, _, events = run(agy, simple_actions(usage=None, with_usage=False))
    assert not [p for p in stdout_payloads(events) if p.get("type") == "turn.completed"]
    _, _, events2 = run(agy, simple_actions(usage={}))
    assert not [p for p in stdout_payloads(events2) if p.get("type") == "turn.completed"]


def test_usage_partial_real_zeros_and_final_once(agy):
    # partial counters: only what was reported, no fabricated zeros
    _, _, events = run(agy, simple_actions(usage={"input_tokens": 50, "cache_read_tokens": 10}))
    tc = [p for p in stdout_payloads(events) if p.get("type") == "turn.completed"]
    assert tc == [{"type": "turn.completed", "usage": {"input_tokens": 60, "cached_input_tokens": 10}}]
    # explicit real zeros from the CLI are preserved (not fabricated)
    zeros = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "thinking_tokens": 0, "total_tokens": 0}
    _, _, events2 = run(agy, simple_actions(usage=zeros))
    tc2 = [p for p in stdout_payloads(events2) if p.get("type") == "turn.completed"]
    assert tc2 == [{"type": "turn.completed", "usage": {
        "input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0, "thinking_tokens": 0}}]
    # invalid counters are ignored, valid ones kept
    mixed = {"input_tokens": 5, "output_tokens": "12", "cache_read_tokens": 3, "thinking_tokens": -1}
    _, _, events3 = run(agy, simple_actions(usage=mixed))
    tc3 = [p for p in stdout_payloads(events3) if p.get("type") == "turn.completed"]
    assert tc3 == [{"type": "turn.completed", "usage": {"input_tokens": 8, "cached_input_tokens": 3}}]
    # several result lines: only the final usage is emitted, and only once
    actions = [
        init_action(),
        {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "SUCCESS", "response": "first",
            "usage": {"input_tokens": 10, "output_tokens": 1}}}},
        {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "SUCCESS", "response": "final",
            "usage": {"input_tokens": 40, "output_tokens": 2, "cache_read_tokens": 5}}}},
    ]
    _, res, events4 = run(agy, actions)
    # a second terminal is a duplicate -> never success, never attributed: no text leaves, and
    # only the first (delivered, main-session-bound) terminal's provable usage is metered, exactly once.
    assert res["ok"] is False and "duplicate_result" in res["error"]
    assert res["final_text"] is None
    assert "final" not in json.dumps(stdout_payloads(events4), ensure_ascii=False)
    tc4 = [p for p in stdout_payloads(events4) if p.get("type") == "turn.completed"]
    assert tc4 == [{"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 1}}]


@pytest.mark.parametrize("raw,expected", [
    (None, None), ({}, None), ("x", None),
    ({"input_tokens": 10, "cache_read_tokens": 4, "output_tokens": 3, "thinking_tokens": 2},
     {"input_tokens": 14, "output_tokens": 3, "cached_input_tokens": 4, "thinking_tokens": 2}),
    ({"input_tokens": 10}, {"input_tokens": 10}),
    ({"cache_read_tokens": 4}, {"cached_input_tokens": 4}),
    ({"cache_read_tokens": 4, "output_tokens": 2}, {"cached_input_tokens": 4, "output_tokens": 2}),
    ({"input_tokens": "bad", "cache_read_tokens": 4, "output_tokens": 2},
     {"cached_input_tokens": 4, "output_tokens": 2}),
    ({"input_tokens": 0, "cache_read_tokens": 4, "output_tokens": 2},
     {"input_tokens": 4, "cached_input_tokens": 4, "output_tokens": 2}),
    ({"output_tokens": 0}, {"output_tokens": 0}),
    ({"input_tokens": True, "output_tokens": 3.5, "cache_read_tokens": -1, "thinking_tokens": 2 ** 60}, {}),
    ({"input_tokens": 1, "thinking_tokens": 7}, {"input_tokens": 1, "thinking_tokens": 7}),
])
def test_turn_usage_pure(raw, expected):
    assert (turn_usage(raw) or {}) == (expected or {})
    # An unknown input_tokens is never fabricated from a cache-only count; a real zero is counted.
    out = turn_usage(raw) or {}
    if isinstance(raw, dict) and raw.get("input_tokens") == 0 and not isinstance(raw.get("input_tokens"), bool):
        assert out["input_tokens"] == (raw.get("cache_read_tokens") or 0)
    elif not isinstance(raw, dict) or raw.get("input_tokens") is None or raw.get("input_tokens") == "bad" \
            or raw.get("input_tokens") is True:
        assert "input_tokens" not in out



# ---- extra boundaries: partial answer fallback, statuses, malformed init, usage on failure

def test_partial_answer_kept_when_result_has_no_response(agy):
    actions = [
        init_action(),
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": CONV, "step_index": 1, "state": "ACTIVE", "step_type": "agent_response",
            "text_delta": "部分"}}},
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": CONV, "step_index": 1, "state": "DONE", "step_type": "agent_response",
            "text_delta": "部分答复"}}},
        {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "ERROR", "response": "", "error": "internal crash",
            "usage": {"input_tokens": 9, "output_tokens": 2, "cache_read_tokens": 1}}}},
    ]
    _, res, events = run(agy, actions, exit_code=1)
    assert res["ok"] is False and res["subtype"] == "error"
    assert res["final_text"] == "部分答复"                       # incrementally produced answer survives
    out = stdout_payloads(events)
    deltas = [p.get("text_delta") for p in out if p.get("type") == "gemini.step" and p.get("text_delta")]
    assert deltas == ["部分答复"]
    assert [p for p in out if p.get("type") == "turn.completed"] == [
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2, "cached_input_tokens": 1}}]


@pytest.mark.parametrize("status", ["CANCELED", "INTERRUPTED", "INVALID", "RUNNING", "ERROR"])
def test_non_success_statuses_never_deliver(agy, status):
    _, res, _ = run(agy, simple_actions(status=status, response="maybe", usage=None, with_usage=False), exit_code=0)
    assert res["ok"] is False
    assert res["final_text"] == "maybe"
    assert res["subtype"] in ("canceled", "interrupted", "error")


def test_malformed_init_fails_closed(agy):
    actions = [{"emit": {"event": "init", "conversation_id": CONV, "init": "not-an-object"}},
               {"emit": {"event": "result", "conversation_id": CONV, "result": {
                   "conversation_id": CONV, "status": "SUCCESS", "response": "ok", "usage": USAGE}}}]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["ok"] is False and res["subtype"] == "permission_settings"
    assert "invalid_init" in res["error"]
    assert not any(p.get("type") == "gemini.init" for p in stdout_payloads(events))


def test_result_payload_non_dict_is_error(agy):
    actions = [init_action(), {"emit": {"event": "result", "conversation_id": CONV, "result": ["bad"]}}]
    _, res, _ = run(agy, actions, exit_code=0)
    assert res["ok"] is False and res["subtype"] == "error"
    assert res["error"] == "agy produced no result"



def test_split_deltas_never_leak_partial_secret_or_link(agy):
    own = "split-own-secret-XYZ98765"
    agy.monkeypatch.setenv("AGENT_RUNTIME_SPLIT_TOKEN", own)
    actions = [
        init_action(),
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": CONV, "step_index": 1, "state": "ACTIVE", "step_type": "agent_response",
            "text_delta": "prefix split-own-sec"}}},
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": CONV, "step_index": 1, "state": "ACTIVE", "step_type": "agent_response",
            "text_delta": "ret-XYZ98765 and conv-agy-1111"}}},
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": CONV, "step_index": 1, "state": "ACTIVE", "step_type": "agent_response",
            "text_delta": "1111-2222-3333-4444-555555555555 and ya29.split"}}},
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": CONV, "step_index": 1, "state": "ACTIVE", "step_type": "agent_response",
            "text_delta": "Token98765 https://accounts.google.com/o/oauth2/"}}},
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": CONV, "step_index": 1, "state": "DONE", "step_type": "agent_response",
            "text_delta": "auth?code=SPLITCODE99 ok"}}},
        {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "SUCCESS", "response": "", "usage": USAGE}}},
    ]
    _, res, events = run(agy, actions)
    blob = json.dumps(events, ensure_ascii=False) + (res.get("final_text") or "")
    for bad in (own, "split-own-sec", CONV, "conv-agy-1111", "accounts.google.com", "SPLITCODE99", "oauth2",
                "ya29", "splitToken98765"):
        assert bad not in blob, bad
    delta = next(p["text_delta"] for p in stdout_payloads(events) if p.get("text_delta"))
    assert delta.count("[credential]") >= 2 and "[session]" in delta and "[link]" in delta and delta.endswith("ok")
    assert res["ok"] is True

# ---- adapter isolation contract

def test_adapter_identity_and_old_interfaces_untouched(agy):
    mp = agy.monkeypatch
    mp.setenv("AGENT_RUNTIME_ADAPTERS", "gemini")
    mp.setenv("AGENT_RUNTIME_GEMINI_PERSONAL", "owner-only-v1")
    import adapters as registry
    from adapters import ADAPTERS
    # real registration: the personal wrapper inherits an earlier change and is the only gemini entry
    registered = ADAPTERS["gemini"]
    assert registered is registry.PersonalGeminiAdapter
    assert issubclass(registered, GeminiAdapter) and issubclass(registered, CliAdapter)
    assert registered.name == "gemini" and registered.bin_env == "AGENT_RUNTIME_GEMINI_BIN"
    assert {"claude_code", "codex"} <= set(ADAPTERS)
    assert ADAPTERS["claude_code"] is not registered and ADAPTERS["codex"] is not registered
    # old interface stays intact through the registration
    adapter = registered(lambda *_: None)
    assert isinstance(adapter, GeminiAdapter) and isinstance(adapter, CliAdapter)
    for attr in ("submit", "command", "on_json", "final_result", "result", "cancel", "status"):
        assert callable(getattr(adapter, attr))
    # safety options and official-subscription-only shape survive the registered wrapper
    cmd = adapter.command(str(agy.work), None)
    assert cmd[0] == str(agy.script)
    settings = json.loads(cmd[cmd.index("--settings") + 1])
    assert settings["useG1Credits"] is False and settings["modelProvider"] == ""
    assert settings["toolPermission"] == "request-review" and settings["agentMode"] == "accept-edits"
    assert settings["enableTerminalSandbox"] is True and settings["allowNonWorkspaceAccess"] is False
    assert "--sandbox" in cmd and "--disable-slash-commands" in cmd
    for forbidden in ("--dangerously-skip-permissions", "--continue", "-c", "--yolo", "--api-key",
                      "--remote", "--project"):
        assert forbidden not in cmd, forbidden
    assert cmd[cmd.index("--model") + 1] == MODEL
    assert cmd[cmd.index("--input-format") + 1] == "stream-json"
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"
    # environment filtering applies through the shared env attribute as well
    mp.setenv("GEMINI_API_KEY", "synthetic-registered-key")
    assert adapter._child_env()["GEMINI_API_KEY"] == ""
    assert adapter.extra_env["GEMINI_API_KEY"] == ""
    # a non-Gemini model and a missing owner declaration are refused, never downgraded
    bad_model = registered(lambda *_: None)
    bad_model.requested_model = "opencode-free"
    with pytest.raises((GeminiConfigError, ValueError)):
        bad_model.command(str(agy.work), None)
    mp.delenv("AGENT_RUNTIME_GEMINI_PERSONAL")
    with pytest.raises(ValueError):
        registered(lambda *_: None).command(str(agy.work), None)


def test_init_without_confirmed_permissions_fails_closed(agy):
    for drop, needle in (("permission_mode", "mode_unverified"), ("cwd", "workdir_unverified")):
        actions = success_actions(response="ok")
        actions[0]["emit"]["init"].pop(drop)
        _, res, events = run(agy, actions, exit_code=0)
        assert res["exit_code"] == 0 and res["ok"] is False
        assert res["subtype"] == "permission_settings"
        assert res["error"].startswith("permission settings not enforced:") and needle in res["error"]
        assert res["final_text"] is None
        assert any(p.get("type") == "gemini.notice" and p.get("code") == "permission_settings"
                   for p in stdout_payloads(events))


BLOCKING_FAKE_AGY = r'''
import json, os, sys, time
def arg(name):
    a = sys.argv
    for i, x in enumerate(a):
        if x == name and i + 1 < len(a):
            return a[i + 1]
    return None
# Emit more than a pipe buffer before reading stdin.  The old submit wrote/drained stdin first
# and would deadlock here once the prompt itself fills the stdin pipe.
sys.stdout.write(json.dumps({"event": "noise", "blob": "x" * 1000000}) + "\n")
sys.stdout.flush()
def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
conv = "conv-pipe-0001"
# init comes before stdin (stream start); the prompt is only sent after this is verified.
emit({"event": "init", "conversation_id": conv, "init": {
    "cwd": os.getcwd(), "permission_mode": "request-review", "model": arg("--model")}})
time.sleep(0.2)
data = sys.stdin.readline() + sys.stdin.read()
try:
    msg = json.loads(data)
    ok = isinstance(msg.get("message", {}).get("content"), str) and len(msg["message"]["content"]) == 600000
except Exception:
    ok = False
emit({"event": "result", "conversation_id": conv, "result": {
    "conversation_id": conv, "status": "SUCCESS", "response": "pipe-ok" if ok else "pipe-bad",
    "usage": {"input_tokens": 1, "output_tokens": 1}}})
'''


def test_submit_does_not_block_on_stdin_before_reading_output(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "agy"
    script.write_text("#!" + sys.executable + "\n" + BLOCKING_FAKE_AGY)
    script.chmod(0o755)
    work = tmp_path / "task"
    work.mkdir()
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_BIN", str(script))
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", MODEL)
    started = []
    events = []

    async def emit(kind, payload):
        events.append(payload)

    async def go():
        adapter = GeminiAdapter(emit)

        def on_started():
            started.append(adapter.proc is not None and adapter.proc.returncode is None)

        adapter.on_started = on_started
        try:
            await asyncio.wait_for(adapter.submit("p" * 600000, str(work)), 10)
            res = await asyncio.wait_for(adapter.result(), 10)
        except BaseException:
            await adapter.cancel()
            raise
        return adapter, res

    adapter, res = asyncio.run(go())
    assert started == [True]                  # ownership hook runs right after spawn
    assert res["ok"] is True and res["subtype"] == "success"
    assert res["final_text"] == "pipe-ok"
    assert any(p.get("type") == "turn.completed" for p in events)


def test_p2_shared_launch_cli_interface_is_used_when_present(agy, monkeypatch):
    calls = []
    started = []

    async def launch_cli(self, prompt, workdir, resume=None, *, argv=None):
        calls.append(list(argv))
        self.workdir = workdir
        if resume:
            self.native_ids.add(resume)
        self.proc = await asyncio.create_subprocess_exec(
            *argv, cwd=workdir, env=agent_env(self.extra_env),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True, limit=16 * 1024 * 1024)
        if started_hook := getattr(self, "on_started", None):
            started_hook()
        self._pumps = [asyncio.create_task(self._pump_stdout()), asyncio.create_task(self._pump_stderr())]
        self._input = asyncio.create_task(self._feed(self.proc.stdin, prompt))

    async def close_io(self, *, drain=False):
        calls.append("close_io")
        if getattr(self, "_input", None) is not None:
            await asyncio.gather(self._input, return_exceptions=True)
        for pump in self._pumps:
            pump.cancel()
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
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-p2-key")
    agy.write(success_actions(response="shared-launch"), 0)
    events = []

    async def emit(kind, payload):
        events.append(payload)

    async def go():
        adapter = GeminiAdapter(emit)
        adapter.extra_env = {"FAKE_AGY_KEEP": "p2"}
        adapter.on_started = lambda: started.append(adapter.proc is not None)
        await adapter.submit("hello", str(agy.work))
        return adapter, await asyncio.wait_for(adapter.result(), 10)

    adapter, res = asyncio.run(go())
    assert res["ok"] is True and res["final_text"] == "shared-launch"
    assert started == [True] and "close_io" in calls
    cmd = adapter.command(str(agy.work), None)
    assert calls[0] == cmd                   # P2 launcher receives argv, never a duplicate command()
    log = json.loads(agy.log.read_text())
    assert json.loads(log["stdin"]) == {"event": "user", "message": {"content": "hello"}}
    assert log["stdin"].count("\n") == 1
    assert log["env"].get("GEMINI_API_KEY") in ("", None)
    assert log["env"].get("FAKE_AGY_KEEP") == "p2"

# ---- pre-start gating (init must confirm constraints before the prompt is written)

def _stdin_logged(agy):
    return json.loads(agy.log.read_text())["stdin"]


@pytest.mark.parametrize("kwargs,needle,subtype", [
    ({"permission_mode": "always-proceed"}, "mode_always-proceed", "permission_settings"),
    ({"permission_mode": "auto"}, "mode_auto", "permission_settings"),
    ({"cwd": "/tmp/not-the-task-directory"}, "workdir_mismatch", "permission_settings"),
    ({"model": "gemini-4-neon-xhigh"}, "model_mismatch", "model"),
    ({"model": "claude-opus-4-5"}, "not_gemini", "model"),
    ({"drop_model": True}, "model_unverified", "model"),
])
def test_init_gate_never_sends_prompt_when_constraints_unconfirmed(agy, kwargs, needle, subtype):
    _, res, events = run(agy, success_actions(response="ok", **kwargs), exit_code=0)
    assert res["ok"] is False and res["subtype"] == subtype and needle in res["error"]
    assert _stdin_logged(agy) == ""              # nothing from the task reached the CLI
    assert not any(p.get("type") == "gemini.init" for p in stdout_payloads(events)) or subtype == "permission_settings"


def test_init_gate_handles_invalid_and_malformed_init_without_prompt(agy):
    bad_init = {"emit": {"event": "init", "conversation_id": CONV, "init": "not-an-object"}}
    actions = [bad_init, {"emit": {"event": "result", "conversation_id": CONV, "result": {
        "conversation_id": CONV, "status": "SUCCESS", "response": "ok", "usage": USAGE}}}]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["ok"] is False and res["subtype"] == "permission_settings"
    assert _stdin_logged(agy) == ""
    assert not any(p.get("type") == "gemini.init" for p in stdout_payloads(events))


def test_result_before_init_never_sends_prompt(agy):
    actions = [{"emit": {"event": "result", "conversation_id": CONV, "result": {
        "conversation_id": CONV, "status": "SUCCESS", "response": "early", "usage": USAGE}}}]
    _, res, _ = run(agy, actions, exit_code=0)
    assert res["ok"] is False and res["error"]
    assert _stdin_logged(agy) == ""


def test_cli_waiting_for_stdin_before_init_times_out_fail_closed(agy):
    actions = [{"wait_stdin": True}]
    _, res, events = run(agy, actions, exit_code=0, configure=lambda a: setattr(a, "init_timeout", 0.15),
                         timeout=10)
    assert res["ok"] is False and res["subtype"] == "permission_settings"
    assert "init_timeout" in res["error"]
    assert _stdin_logged(agy) == ""              # the CLI received EOF, not the prompt
    assert any(p.get("type") == "gemini.notice" and p.get("code") == "permission_settings"
               for p in stdout_payloads(events))
    assert not any(p.get("type") == "gemini.init" for p in stdout_payloads(events))


def test_gate_opens_and_prompt_is_sent_only_after_valid_init(agy):
    _, res, _ = run(agy, success_actions(response="confirmed"), exit_code=0, prompt="the-real-task")
    assert res["ok"] is True
    msg = json.loads(_stdin_logged(agy))
    assert msg == {"event": "user", "message": {"content": "the-real-task"}}


def test_resume_requires_matching_confirmed_session_before_prompt(agy):
    expected = "conv-resume-expected-1234"
    # CLI reports a different conversation than the one we continued
    other = "conv-resume-other-5678"
    _, res, _ = run(agy, success_actions(response="ok", conv=other), exit_code=0, resume=expected)
    assert res["ok"] is False and res["subtype"] == "error"
    assert "session verification failed" in res["error"] and "conversation_mismatch" in res["error"]
    assert _stdin_logged(agy) == ""
    # CLI omits the conversation id in init: cannot verify the continued session
    _, res2, _ = run(agy, success_actions(response="ok", conv=""), exit_code=0, resume=expected)
    assert res2["ok"] is False and res2["subtype"] == "error"
    assert "conversation_unverified" in res2["error"]
    assert _stdin_logged(agy) == ""
    # correct continuation still works and sends the prompt
    _, res3, _ = run(agy, success_actions(response="ok", conv=expected), exit_code=0, resume=expected,
                     prompt="continue-task")
    assert res3["ok"] is True
    assert json.loads(_stdin_logged(agy))["message"]["content"] == "continue-task"


# ---- main-session identity handling

def test_only_main_session_id_adopted_unknown_and_nested_never_override(agy):
    unknown = "conv-unknown-9999"
    nested = "conv-nested-8888"
    other_payload = "conv-payload-7777"
    actions = [
        init_action(),
        {"emit": {"event": "future_event", "conversation_id": unknown,
                  "future_event": {"conversation_id": nested}}},
        {"emit": {"event": "step_update", "conversation_id": CONV, "step_update": {
            "conversation_id": other_payload, "step_index": 1, "state": "DONE", "step_type": "tool",
            "tool_name": "spawn_agent",
            "subagent_info": {"subagents": [{"conversation_id": nested}]}}}},
        {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": other_payload, "status": "SUCCESS", "response": "ok", "usage": USAGE}}},
    ]
    adapter, res, events = run(agy, actions, exit_code=0)
    assert res["ok"] is True and res["native_session_id"] == CONV
    assert adapter.session_id == CONV
    blob = json.dumps(events, ensure_ascii=False)
    for forbidden in (unknown, nested, other_payload):
        assert forbidden not in blob


def test_conflicting_main_session_id_fails_closed(agy):
    conflict = "conv-conflict-7777"
    actions = [
        init_action(),
        {"emit": {"event": "step_update", "step_update": {
            "conversation_id": conflict, "step_index": 1, "state": "DONE", "step_type": "tool",
            "tool_name": "run_command"}}},
        {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "SUCCESS", "response": "ok", "usage": USAGE}}},
    ]
    adapter, res, _ = run(agy, actions, exit_code=0)
    assert adapter.session_id == CONV
    assert res["ok"] is False and res["subtype"] == "error"
    assert "conversation_mismatch" in res["error"]
    assert _stdin_logged(agy) != ""              # init was already confirmed; prompt had been sent


def test_invalid_main_session_id_never_adopted_and_no_prompt(agy):
    bad = "conv invalid with spaces"
    actions = [init_action(conv=bad), {"emit": {"event": "result", "conversation_id": bad, "result": {
        "conversation_id": bad, "status": "SUCCESS", "response": "ok", "usage": USAGE}}}]
    adapter, res, events = run(agy, actions, exit_code=0)
    assert adapter.session_id is None
    assert res["ok"] is False and res["subtype"] == "error"
    assert "conversation_invalid" in res["error"]
    assert _stdin_logged(agy) == ""
    assert not any(p.get("type") == "gemini.init" for p in stdout_payloads(events))


# ---- structured permission_denied without any explanatory message

@pytest.mark.parametrize("where,err", [
    ("tool", {"type": "permission_denied"}),
    ("tool", {"code": "permission_denied"}),
    ("tool", {"type": "PermissionDenied"}),
    ("result_error", {"code": "permission_denied"}),
    ("result_payload", {"type": "permission_denied"}),
    ("step_payload", {"code": "permission-denied"}),
])
def test_structured_permission_denied_without_message_never_succeeds(agy, where, err):
    if where == "tool":
        actions = success_actions(response="done", tool_error=err)
    elif where == "result_error":
        actions = [init_action(), {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "SUCCESS", "response": "done", "error": err, "usage": USAGE}}}]
    elif where == "result_payload":
        actions = [init_action(), {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "SUCCESS", "response": "done", "usage": USAGE, **err}}}]
    else:
        actions = [init_action(),
                   {"emit": {"event": "step_update", "step_update": {
                       "conversation_id": CONV, "step_index": 0, "state": "DONE", "step_type": "tool",
                       "tool_name": "run_command", **err}}},
                   {"emit": {"event": "result", "conversation_id": CONV, "result": {
                       "conversation_id": CONV, "status": "SUCCESS", "response": "done", "usage": USAGE}}}]
    _, res, events = run(agy, actions, exit_code=0)
    assert res["exit_code"] == 0
    assert res["ok"] is False and res["subtype"] == "permission_denied"
    assert res["error"].startswith("tool permission denied:")
    assert res["denied"] is not None
    assert any(p.get("type") == "gemini.notice" and p.get("code") == "permission_denied"
               for p in stdout_payloads(events))


# ---- bounded continuous draining and stream errors

def test_overlong_stdout_line_is_discarded_and_draining_continues(agy):
    actions = [
        {"raw": "x" * 4000},
        init_action(),
        {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "SUCCESS", "response": "ok", "usage": USAGE}}},
    ]
    adapter, res, events = run(agy, actions, exit_code=0,
                               configure=lambda a: setattr(a, "max_line_bytes", 512), timeout=10)
    assert res["ok"] is False and res["subtype"] == "error"
    assert "output stream error" in res["error"] and "stdout_line_too_long" in res["error"]
    # the pump kept draining: later init and result lines were still processed
    assert any(p.get("type") == "gemini.init" for p in stdout_payloads(events))
    assert _stdin_logged(agy) != ""


def test_overlong_stderr_line_does_not_block_stdout_or_succeed(agy):
    actions = [
        init_action(),
        {"stderr": "y" * 4000},
        {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "SUCCESS", "response": "ok", "usage": USAGE}}},
    ]
    adapter, res, events = run(agy, actions, exit_code=0,
                               configure=lambda a: setattr(a, "max_line_bytes", 512), timeout=10)
    assert res["ok"] is False and res["subtype"] == "error"
    assert "stderr_line_too_long" in res["error"]
    assert any(p.get("type") == "turn.completed" for p in stdout_payloads(events))


def test_overlong_lines_on_both_streams_keep_both_draining(agy):
    actions = [
        {"raw": "x" * 4000},
        {"stderr": "y" * 4000},
        init_action(),
        {"emit": {"event": "result", "conversation_id": CONV, "result": {
            "conversation_id": CONV, "status": "SUCCESS", "response": "ok", "usage": USAGE}}},
    ]
    adapter, res, events = run(agy, actions, exit_code=0,
                               configure=lambda a: setattr(a, "max_line_bytes", 512), timeout=10)
    assert res["ok"] is False and res["subtype"] == "error"
    assert "output stream error" in res["error"]
    assert _stdin_logged(agy) != "" and any(p.get("type") == "gemini.init" for p in stdout_payloads(events))


class _FlakyStream:
    def __init__(self, fail_times=1, chunks=()):
        self.fail_times = fail_times
        self.chunks = list(chunks)

    async def read(self, n):
        if self.fail_times is None or self.fail_times > 0:
            if self.fail_times is not None:
                self.fail_times -= 1
            raise OSError("synthetic read failure")
        return self.chunks.pop(0) if self.chunks else b""

    def at_eof(self):
        return not self.chunks


class _DeadStream:
    async def read(self, n):
        raise OSError("broken pipe")

    def at_eof(self):
        return False


def test_stream_read_error_is_bounded_and_never_marks_success():
    async def go():
        emitted = []

        async def emit(kind, payload):
            emitted.append(payload)

        a = GeminiAdapter(emit)
        seen = []

        async def on_line(line):
            seen.append(line)

        await a._pump_stream(_FlakyStream(1, [b"one\n", b"two\n"]), "stdout", on_line)
        assert seen == ["one", "two"]
        assert a._stream_error and a._stream_error.startswith("stdout_read_error")
        assert any(n.get("type") == "gemini.notice" and n.get("code") == "stream_error" for n in emitted)
        # the reduced result can never be a success with a stream error recorded
        a.final = {"status": "SUCCESS", "response": "ok", "conversation_id": CONV}
        fr = a.final_result()
        assert fr["ok"] is False and fr["subtype"] == "error"
        assert "output stream error" in fr["error"]

        b = GeminiAdapter(emit)
        started = time.monotonic()
        await asyncio.wait_for(b._pump_stream(_DeadStream(), "stderr", on_line), 2)
        assert time.monotonic() - started < 1.5
        assert b._stream_error and b._stream_error.startswith("stderr_read_error")

    asyncio.run(go())


def test_p2_path_also_withholds_prompt_when_init_rejects_constraints(agy, monkeypatch):
    calls = []

    async def launch_cli(self, prompt, workdir, resume=None, *, argv=None):
        calls.append("launch")
        self.workdir = workdir
        self.proc = await asyncio.create_subprocess_exec(
            *argv, cwd=workdir, env=agent_env(self.extra_env),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True, limit=16 * 1024 * 1024)
        self._pumps = [asyncio.create_task(self._pump_stdout()), asyncio.create_task(self._pump_stderr())]
        self._input = asyncio.create_task(self._feed(self.proc.stdin, prompt))

    async def close_io(self, *, drain=False):
        calls.append("close_io")
        if getattr(self, "_input", None) is not None:
            await asyncio.gather(self._input, return_exceptions=True)
        for pump in self._pumps:
            pump.cancel()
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
    agy.write(success_actions(response="should-not-run", permission_mode="always-proceed"), 0)
    events = []

    async def emit(kind, payload):
        events.append(payload)

    async def go():
        adapter = GeminiAdapter(emit)
        await adapter.submit("secret-prompt", str(agy.work))
        return await asyncio.wait_for(adapter.result(), 10)

    res = asyncio.run(go())
    assert calls[0] == "launch" and "close_io" in calls
    assert res["ok"] is False and res["subtype"] == "permission_settings"
    assert _stdin_logged(agy) == ""
    assert "secret-prompt" not in json.dumps(events, ensure_ascii=False)


@pytest.mark.parametrize("source", ["stderr", "structured", "result"])
def test_service_disabled_is_not_a_tool_denial_or_quota(agy, source):
    disabled = "This service has been disabled in this account for violation of Terms of Service."
    detail = disabled + " https://example.invalid/appeal?user=PRIVATE123"
    err = {"code": "PERMISSION_DENIED", "message": detail}
    if source == "stderr":
        actions = [{"stderr": "error: " + detail}]
    elif source == "structured":
        actions = [{"stderr": "AGY_ERROR: " + json.dumps(dict(error_code=403, status="PERMISSION_DENIED",
                   retryable=False, short_error="PERMISSION_DENIED (code 403): " + detail))}]
    else:
        actions = [{"emit": {"event": "result", "result": {"status": "ERROR", "error": err}}}]
    _, res, events = run(agy, actions, exit_code=3)
    assert not res["ok"] and res["subtype"] == "service_disabled" and not res["denied"]
    assert "PRIVATE123" not in json.dumps([res, events])


def test_service_disabled_cannot_come_from_a_tool_or_answer(agy):
    msg = "This service has been disabled in this account for violation of Terms of Service."
    _, result, _ = run(agy, success_actions(response=msg))
    assert result["ok"] and result["subtype"] == "success"
    _, result, _ = run(agy, success_actions(tool_error="PERMISSION_DENIED (403): " + msg))
    assert result["subtype"] == "permission_denied"
    _, result, _ = run(agy, [{"stderr": "AGY_ERROR: PERMISSION_DENIED (code 403): access denied"}], exit_code=3)
    assert result["subtype"] != "service_disabled"
