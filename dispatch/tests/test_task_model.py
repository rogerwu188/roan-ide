"""submit_task model / reasoning_effort, list_models, the lease, the executors' command lines,
MODEL_UNAVAILABLE and the queue reason.

Synthetic only: isolated SQLite, generated keys, fake registered workers, fake CLIs written to tmp_path; no real
worker, executor, account, repository or user data.
Run: python -m pytest tests/test_task_model.py
"""
import asyncio
import contextvars
import json
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from model_policy_kit import tick

ADMIN = {"Authorization": "Bearer admin-task-model"}
WORKER = {"Authorization": "Bearer worker-task-model"}
CURRENT_KEY = contextvars.ContextVar("current_key", default=None)
NEW, OLD, CLAUDE = "new:w", "old:w", "cc:w"
FEATURE = "task_model_v1"


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin-task-model")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker-task-model")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    from server import app as s

    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")), raising=False)
    c = TestClient(s.app)
    key = c.post("/v1/clients", headers=ADMIN, json={"name": "task-model"}).json()["key"]
    CURRENT_KEY.set(key)
    try:
        yield s, c, {"Authorization": "Bearer " + key}
    finally:
        c.close()
        s.db.conn.close()


def register(c, wid, adapters, features=("attachments", FEATURE)):
    host, name = wid.split(":")
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name=name, max_concurrency=1,
                                                         adapters=list(adapters), features=list(features)))
    assert r.is_success, r.text


def submit(c, headers, **body):
    return c.post("/v1/tasks", headers=headers, json={"prompt": "synthetic job", "title": "合成任务", **body})


def err(r):
    body = r.json()
    return body.get("detail", body) if isinstance(body.get("detail"), dict) else body


def lease(c, wid):
    return c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid}).json()["task"]


def complete(c, tid, wid, **body):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json={"worker_id": wid, **body})
    assert r.is_success, r.text
    return r.json()


def call(s, name, args):
    from server import mcp_app
    token = mcp_app.CURRENT_USER.set(s.bearer_user(CURRENT_KEY.get()))
    try:
        res = asyncio.run(s.mcp_server.call_tool(name, args))
    finally:
        mcp_app.CURRENT_USER.reset(token)
    if getattr(res, "is_error", False) or getattr(res, "isError", False):
        raise RuntimeError(res.content[0].text)
    return getattr(res, "structured_content", None) or json.loads(res.content[0].text)


# ---------------------------------------------------------------- submit


def test_without_model_the_site_default_is_sent(rt):
    s, c, h = rt
    register(c, NEW, ["codex"])
    r = submit(c, h)
    assert r.status_code == 201, r.text
    t = r.json()
    assert t["task_model"] is None and t["task_effort"] is None and t["adapter"] is None
    assert "model_note" not in t
    got = lease(c, NEW)
    assert got["id"] == t["id"] and got["requested_model_is_default"]
    assert (got["requested_model"], got["requested_effort"]) == ("gpt-6.3-astra", "ultra")
    card = c.get("/v1/tasks/" + t["id"], headers=ADMIN).json()["exec_model"]["card"]
    assert "model_mismatch" not in card


@pytest.mark.parametrize("model,adapter", [("claude-fable-5-2", "claude_code"), ("gpt-6.3-astra", "codex"),
                                           ("GPT-6.2-astra", "codex"), ("gemini-3-pro", "gemini")])
def test_model_decides_adapter(rt, model, adapter):
    s, c, h = rt
    if adapter == "gemini":   # GEM: a personal Gemini only; the inference itself is what is checked here
        tick(s, "gemini", model)
        body = s.task_models.prepare(s, s.TaskIn(prompt="x", model=model))
        assert body.adapter == "gemini" and body.model == model
        return
    t = submit(c, h, model=model).json()
    assert (t["adapter"], t["task_model"], t["policy_overridden"]) == (adapter, model, True)


def test_outside_catalog_refused_and_effort_note(rt):
    s, c, h = rt
    listed = submit(c, h, model="gpt-6.2-astra", reasoning_effort="High").json()
    assert "model_note" not in listed and (listed["task_effort"], listed["adapter"]) == ("high", "codex")
    other = submit(c, h, model="gpt-6.9-synthetic")
    assert other.status_code == 400 and err(other)["error_code"] == "MODEL_NOT_ALLOWED"
    assert err(other)["error_msg"] == "模型 gpt-6.9-synthetic 未启用。可用模型：gpt-6.3-astra（默认）、gpt-6.2-astra"
    claude = submit(c, h, model="claude-opus-5-5", reasoning_effort="high").json()
    assert "Codex" in claude["reasoning_effort_note"]
    effort_only = submit(c, h, adapter="codex", reasoning_effort="low").json()
    assert (effort_only["task_model"], effort_only["task_effort"]) == (None, "low")


@pytest.mark.parametrize("body,code", [
    ({"model": "claude-opus-5-5", "adapter": "codex"}, "MODEL_ADAPTER_CONFLICT"),
    ({"model": "gpt-6.3-astra", "adapter": "claude_code"}, "MODEL_ADAPTER_CONFLICT"),
    ({"model": "llama-9-synthetic"}, "MODEL_ADAPTER_UNKNOWN"),
    ({"model": "bad model!"}, "BAD_MODEL"),
    ({"model": "gpt-6.3-astra", "reasoning_effort": "很高"}, "BAD_REASONING_EFFORT"),
    ({"reasoning_effort": "high"}, "BAD_REASONING_EFFORT"),
    ({"model": "gpt-6.3-astra", "kind": "inbox", "target": "C21"}, "BAD_MODEL"),
])
def test_refused_without_task(rt, body, code):
    s, c, h = rt
    before = s.db.one("SELECT count(*) n FROM tasks")["n"]
    r = submit(c, h, **body)
    assert r.status_code == 400, r.text
    detail = err(r)
    assert detail["error_code"] == code
    if code == "MODEL_ADAPTER_UNKNOWN":
        assert "claude-fable-5-2" in detail["error_msg"] and "gpt-6.3-astra" in detail["error_msg"]
        assert "codex" in detail["models"]
    assert s.db.one("SELECT count(*) n FROM tasks")["n"] == before


def test_mcp_submit_list_models_and_rules(rt):
    s, c, h = rt
    tools = {t.name: t for t in asyncio.run(s.mcp_server.list_tools())}
    props = tools["submit_task"].input_schema["properties"]
    assert "model" in props and "reasoning_effort" in props
    assert "用户指定了模型就用 model 参数带上；没指定不要自己选" in tools["submit_task"].description
    assert "list_models" in tools
    rules = s.op_dispatch_rules(s.bearer_user(CURRENT_KEY.get()))["rules"]
    assert "用户指定了模型就用 model 参数带上；没指定不要自己选" in rules
    t = call(s, "submit_task", {"prompt": "x", "model": "gpt-6.3-astra", "reasoning_effort": "xhigh"})
    assert (t["adapter"], t["task_model"], t["task_effort"]) == ("codex", "gpt-6.3-astra", "xhigh")
    with pytest.raises(Exception, match="MODEL_ADAPTER_CONFLICT"):
        call(s, "submit_task", {"prompt": "x", "model": "gpt-6.3-astra", "adapter": "claude_code"})
    register(c, NEW, ["codex"])
    register(c, OLD, ["claude_code"], features=["attachments"])
    out = call(s, "list_models", {})
    by = {a["adapter"]: a for a in out["adapters"]}
    assert by["claude_code"]["models"][:4] == ["claude-fable-5-2", "claude-opus-5-6", "claude-opus-5-5",
                                               "claude-sonnet-5-6"]
    assert by["codex"]["models"] == ["gpt-6.3-astra", "gpt-6.2-astra"]
    assert (by["codex"]["default_model"], by["codex"]["default_effort"]) == ("gpt-6.3-astra", "ultra")
    assert by["codex"]["available"] is True and by["codex"]["supports_reasoning_effort"] is True
    assert by["claude_code"]["available"] is False   # only an older worker has it: it would ignore the model
    assert by["gemini"]["available"] is False
    assert c.get("/v1/models", headers=h).json() == out


def test_catalog_admin_edit(rt):
    s, c, h = rt
    assert c.put("/v1/settings/models", headers=h, json={"codex": ["gpt-x"]}).status_code in (401, 403)
    r = c.put("/v1/settings/models", headers=ADMIN, json={"claude_code": ["claude-opus-5-5", "claude-opus-5-5"],
                                                          "codex": ["gpt-6.3-astra", "gpt-7-synthetic"]})
    assert r.status_code == 200 and r.json()["claude_code"] == ["claude-opus-5-6", "claude-opus-5-5"]
    assert c.get("/v1/settings/models", headers=ADMIN).json()["codex"] == ["gpt-6.3-astra", "gpt-7-synthetic"]
    assert submit(c, h, model="gpt-7-synthetic").json()["task_model"] == "gpt-7-synthetic"
    assert err(submit(c, h, model="claude-fable-5-2"))["error_code"] == "MODEL_NOT_ALLOWED"
    bad = c.put("/v1/settings/models", headers=ADMIN, json={"codex": ["claude-opus-5-5"]})
    assert bad.status_code == 400 and err(bad)["error_code"] == "MODEL_ADAPTER_CONFLICT"


# ---------------------------------------------------------------- lease, queue, continuation


def test_only_capable_worker_leases_and_queue_reason(rt):
    s, c, h = rt
    register(c, OLD, ["codex"], features=["attachments"])
    t = submit(c, h, model="gpt-6.2-astra", reasoning_effort="high").json()
    assert lease(c, OLD) is None
    view = c.get("/v1/tasks/" + t["id"], headers=ADMIN).json()
    assert view["queue_reason"] == "no_matching_executor"
    assert view["queue_reason_text"] == "暂无支持 gpt-6.2-astra 的可用 Codex 执行器"
    row = next(x for x in c.get("/v1/tasks", headers=ADMIN).json()["tasks"] if x["id"] == t["id"])
    assert row["queue_reason_text"] == view["queue_reason_text"] and row["task_model"] == "gpt-6.2-astra"
    register(c, CLAUDE, ["claude_code"])   # capable, but of the wrong type
    assert lease(c, CLAUDE) is None
    register(c, NEW, ["codex"])
    got = lease(c, NEW)
    assert got["id"] == t["id"] and got["adapter"] == "codex"
    assert (got["requested_model"], got["requested_effort"]) == ("gpt-6.2-astra", "high")
    card = c.get("/v1/tasks/" + t["id"], headers=ADMIN).json()["exec_model"]["card"]
    assert card["requested_model"] == "gpt-6.2-astra"


def test_claude_lease_has_no_effort(rt):
    s, c, h = rt
    register(c, CLAUDE, ["claude_code"])
    t = submit(c, h, model="claude-fable-5-2", reasoning_effort="high").json()
    got = lease(c, CLAUDE)
    assert got["id"] == t["id"] and got["requested_model"] == "claude-fable-5-2" and "requested_effort" not in got


def test_continuation_keeps_or_replaces_model(rt):
    s, c, h = rt
    register(c, CLAUDE, ["claude_code"])
    first = submit(c, h, model="claude-fable-5-2").json()
    assert lease(c, CLAUDE)["id"] == first["id"]
    complete(c, first["id"], CLAUDE, status="succeeded", result={}, native_session_id="synthetic-native")
    kept = submit(c, h, continue_from=first["id"], prompt="接着改").json()
    assert (kept["task_model"], kept["adapter"]) == ("claude-fable-5-2", "claude_code")
    got = lease(c, CLAUDE)
    assert got["id"] == kept["id"] and got["requested_model"] == "claude-fable-5-2"
    complete(c, kept["id"], CLAUDE, status="succeeded", result={}, native_session_id="synthetic-native")
    changed = submit(c, h, continue_from=kept["id"], prompt="换模型", model="claude-opus-5-6").json()
    assert changed["task_model"] == "claude-opus-5-6"
    clash = submit(c, h, continue_from=kept["id"], prompt="换执行器", model="gpt-6.3-astra")
    assert clash.status_code == 400 and err(clash)["error_code"] == "ADAPTER_CONFLICT"


def test_model_unavailable_retries_once_then_fails(rt):
    s, c, h = rt
    register(c, CLAUDE, ["claude_code"])
    register(c, "cc2:w", ["claude_code"])
    t = submit(c, h, model="claude-opus-5-6").json()
    first = lease(c, CLAUDE) or lease(c, "cc2:w")
    wid = first["worker_id"] if "worker_id" in first else s.get_task(t["id"])["worker_id"]
    out = complete(c, t["id"], wid, status="failed", error_code="MODEL_UNAVAILABLE",
                   error_msg="There's an issue with the selected model (claude-opus-5-6).", result={})
    assert out["status"] == "queued"
    row = s.get_task(t["id"])
    stop = json.loads(row["stops"])[-1]
    assert stop["reason"] == "MODEL_UNAVAILABLE" and "claude-opus-5-6" in stop["detail"]
    assert wid in json.loads(row["avoid_workers"]) and row["adapter"] == "claude_code"
    other = "cc2:w" if wid == CLAUDE else CLAUDE
    again = lease(c, other)
    assert again["id"] == t["id"] and again["requested_model"] == "claude-opus-5-6"
    complete(c, t["id"], other, status="failed", error_code="MODEL_UNAVAILABLE", error_msg="model not found", result={})
    done = c.get("/v1/tasks/" + t["id"], headers=ADMIN).json()
    assert done["status"] == "failed" and done["error_code"] == "MODEL_UNAVAILABLE"
    msg = done["error_msg"]
    assert "claude-opus-5-6" in msg and "账号" in msg and "未改用默认模型" in msg and "model not found" in msg
    assert s.machine_label(other) in msg


def test_card_flags_a_different_actual_model(rt, monkeypatch):
    s, c, h = rt
    t = submit(c, h, model="gpt-6.3-astra", reasoning_effort="ultra").json()
    monkeypatch.setattr(s.run_models, "view", lambda row: {"card": {
        "requested_model": None, "actual_model": "gpt-6.2-astra", "text": {"requested_model": "默认(config)"}}})
    card = c.get("/v1/tasks/" + t["id"], headers=ADMIN).json()["exec_model"]["card"]
    assert card["requested_model"] == card["text"]["requested_model"] == "gpt-6.3-astra"
    assert card["requested_effort"] == "ultra" and card["model_mismatch"] is True


# ---------------------------------------------------------------- worker: command lines, fallback, failure


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    return tmp_path


def fake_cli(path, body):
    path.write_text(f"#!{sys.executable}\nimport json, sys\nargv = sys.argv[1:]\nif argv == ['--version']: sys.exit()\nsys.stdin.read()\n{body}\n")
    path.chmod(0o700)
    return str(path)


def run_worker(monkeypatch, name, cls, task):
    from worker import main
    monkeypatch.setattr(main, "resolve_programs", lambda: {})
    monkeypatch.setattr(main, "available", lambda _: [name])
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **kw: None)
    receipts = []

    async def post(path, body):
        if path.endswith("/complete"):
            receipts.append(body)
        return httpx.Response(200)

    monkeypatch.setitem(main.ADAPTERS, name, cls)
    w = main.Worker()
    w.post = post
    asyncio.run(w.run_task(dict(id="synthetic", adapter=name, prompt="test", trusted=True, **task)))
    return receipts


def test_worker_reports_feature():
    from worker.main import worker_features
    assert FEATURE in worker_features()


def test_claude_command_carries_task_model(work, monkeypatch):
    from adapters import claude_code
    argv_file = work / "argv.json"
    monkeypatch.setenv("AGENT_RUNTIME_CLAUDE_BIN", fake_cli(work / "fake-claude", f"""
open({str(argv_file)!r}, "w").write(json.dumps(argv))
print(json.dumps({{"type": "system", "subtype": "init", "model": argv[argv.index("--model") + 1]}}))
print(json.dumps({{"type": "result", "result": "done", "is_error": False, "num_turns": 1}}))
"""))
    receipts = run_worker(monkeypatch, "claude_code", claude_code.ClaudeCodeAdapter,
                          {"requested_model": "claude-fable-5-2"})
    argv = json.loads(argv_file.read_text())
    assert argv[argv.index("--model") + 1] == "claude-fable-5-2" and argv.count("--model") == 1
    assert receipts[-1]["status"] == "succeeded"


def test_codex_command_carries_task_model_and_effort(work, monkeypatch):
    from adapters import codex
    monkeypatch.setenv("AGENT_RUNTIME_CODEX_BIN", fake_cli(work / "fake-codex", """
print(json.dumps(dict(type='item.completed', item=dict(type='agent_message', text=json.dumps(argv)))))
print(json.dumps(dict(type='turn.completed')))
"""))
    seen = []

    class Seen(codex.CodexAdapter):
        def command(self, workdir, resume):
            cmd = super().command(workdir, resume)
            seen.append(cmd)
            return cmd

    receipts = run_worker(monkeypatch, "codex", Seen, {"codex_defaults_v1": True, "requested_model": "gpt-6.2-astra",
                                                       "requested_effort": "high"})
    assert seen[0][-4:] == ["--model", "gpt-6.2-astra", "-c", 'model_reasoning_effort="high"']
    assert "gpt-6.3-astra" not in seen[0] and receipts[-1]["status"] == "succeeded"


def test_claude_refused_model_fails_without_fallback(work, monkeypatch):
    from adapters import claude_code
    calls = work / "calls"
    monkeypatch.setenv("AGENT_RUNTIME_CLAUDE_BIN", fake_cli(work / "fake-claude", f"""
open({str(calls)!r}, "a").write(json.dumps(argv) + "\\n")
text = "There's an issue with the selected model (claude-opus-5-6). It may not exist or you may not have access to it."
print(json.dumps({{"type": "result", "result": text, "is_error": True, "num_turns": 0}}))
sys.exit(1)
"""))
    receipts = run_worker(monkeypatch, "claude_code", claude_code.ClaudeCodeAdapter,
                          {"requested_model": "claude-opus-5-6"})
    runs = [json.loads(x) for x in calls.read_text().splitlines()]
    assert len(runs) == 1 and runs[0][runs[0].index("--model") + 1] == "claude-opus-5-6"
    assert receipts[-1]["status"] == "failed" and receipts[-1]["error_code"] == "MODEL_UNAVAILABLE"
    assert "selected model" in receipts[-1]["error_msg"]


def test_claude_limit_never_swaps_task_model(work, monkeypatch):
    from adapters import claude_code
    seen = []

    class Limited(claude_code.ClaudeCodeAdapter):
        async def submit(self, prompt, cwd, resume=None):
            seen.append(self.requested_model)

        async def result(self):
            return dict(ok=False, exit_code=1, model_limited={"model": self.requested_model})

    receipts = run_worker(monkeypatch, "claude_code", Limited, {"requested_model": "claude-fable-5-2"})
    assert seen == ["claude-fable-5-2"] and receipts[-1]["error_code"] == "AGENT_FAILED"


def test_codex_selection_error_is_model_unavailable(work, monkeypatch):
    from adapters import codex

    class Refused(codex.CodexAdapter):
        async def submit(self, prompt, cwd, resume=None):
            self.command(cwd, resume)

        async def result(self):
            self.on_json({"type": "turn.failed", "error": {"message": "model gpt-6.2-astra is not supported"}})
            return dict(self.final_result(), exit_code=1)

    receipts = run_worker(monkeypatch, "codex", Refused, {"requested_model": "gpt-6.2-astra"})
    assert receipts[-1]["error_code"] == "MODEL_UNAVAILABLE"


def test_gemini_other_model_refused_on_machine(monkeypatch):
    from adapters import task_model
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_MODEL", "gemini-3-pro")

    class A:
        requested_model = None

    a = A()
    assert "gemini-3-pro" in task_model.apply("gemini", a, {"requested_model": "gemini-9-other"})
    assert task_model.apply("gemini", a, {"requested_model": "gemini-3-pro"}) is None and a.requested_model == "gemini-3-pro"
    assert task_model.apply("claude_code", a, {}) is None


@pytest.mark.parametrize("text,hit", [("Error: model 'x' not found", True), ("unknown model: gpt-x", True),
                                      ("You do not have access to model claude-x", True),
                                      ("tests failed: 3 errors", False), ("rate limited, retry later", False)])
def test_refusal_wording(text, hit):
    from adapters import task_model
    assert bool(task_model.refused({"final_text": text})) is hit


def test_the_cli_notice_about_a_new_model_is_no_refusal():
    """2026-12-24: runs that had worked for three hours were stopped as MODEL_UNAVAILABLE because of this line."""
    from adapters import task_model
    notice = '[claude-code:unrecognized_model] {"model":"claude-opus-5-6","query_source":"sdk"}'
    assert task_model.refused({"error": "exit 1"}, notice) is None
    assert task_model.claude_default_refusal({"num_turns": 1}, notice) is None
    said = task_model.refused({}, notice + "\nThere's an issue with the selected model (claude-opus-5-6). It may not exist.")
    assert said.startswith("There's an issue with the selected model")
