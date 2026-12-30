"""CONTENT-BLOCK: a model-service content-policy refusal is not a model/effort selection error.

Covers first-request and midway blocks, explicit models, cooldown and the Claude-side refusal. Synthetic SQLite, synthetic workers, no network.
"""
import json

import pytest
from fastapi.testclient import TestClient

from adapters.claude_code import ClaudeCodeAdapter
from adapters.codex import CodexAdapter
from test_task_model import fake_cli, run_worker

ADMIN = {"Authorization": "Bearer admin-cb"}
WORKER = {"Authorization": "Bearer worker-cb"}
REPO = "acme/cb-repo"
OPENAI_MSG = "Invalid prompt: your prompt was flagged as potentially violating our usage policy"
CLAUDE_MSG = "Your request was rejected as a result of our safety system."
WID = "one:w"


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin-cb")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker-cb")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "cb.db"))
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "cb.db")), raising=False)
    c = TestClient(s.app, headers=ADMIN)
    s.project_repositories.grant(s.db, "default", REPO, REPO)
    r = c.post("/w/register", headers=WORKER, json=dict(
        host="one", name="w", max_concurrency=5, adapters=["codex", "claude_code"],
        features=["slots", "prep", "progress_notes", "task_model_v1"]))
    assert r.is_success, r.text
    row = c.get("/v1/dispatch-policy").json()["global"]["coding"]
    row["items"].sort(key=lambda i: i["adapter"] != "codex")
    assert c.put("/v1/dispatch-policy", json={"rows": {"coding": row}}).is_success
    try:
        yield s, c
    finally:
        c.close()
        s.db.conn.close()


def submit(c, **kw):
    r = c.post("/v1/tasks", json={"prompt": "synthetic job", **kw})
    assert r.is_success, r.text
    return r.json()["id"]


def lease(c, wid=WID):
    r = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid})
    assert r.is_success, r.text
    return r.json()["task"]


def complete(c, tid, wid=WID, **body):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json={"worker_id": wid, **body})
    assert r.is_success, r.text
    return r.json()


def block(service="openai", name="OpenAI", message=OPENAI_MSG, activity=False):
    return {"content_blocked": {"service": service, "name": name, "message": message},
            "activity": activity}


# ---------------------------------------------------------------- adapters


def test_codex_invalid_prompt_is_not_selection_error():
    a = CodexAdapter(None)
    a.requested_model, a.requested_effort = "gpt-6.3-astra", "ultra"
    # stderr from the CLI mentions the model/effort; that used to combine with "invalid" in the error.
    a.diagnostic = "model: gpt-6.3-astra\nreasoning effort: ultra"
    a.on_json({"type": "turn.failed", "error": {"message": OPENAI_MSG}})
    res = a.final_result()
    assert not res["ok"] and "selection_error" not in res
    assert res["content_blocked"]["service"] == "openai"
    assert res["content_blocked"]["name"] == "OpenAI"
    assert "flagged as potentially violating" in res["content_blocked"]["message"]


def test_codex_model_selection_error_still_reported():
    a = CodexAdapter(None)
    a.requested_model, a.requested_effort = "gpt-6.2-astra", "ultra"
    a.on_json({"type": "turn.failed", "error": {"message": "model gpt-6.2-astra is not supported"}})
    res = a.final_result()
    assert "selection_error" in res and "content_blocked" not in res


def test_claude_content_policy_is_content_blocked():
    a = ClaudeCodeAdapter(None)
    a.on_json({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}})
    a.on_json({"type": "result", "is_error": True, "result": CLAUDE_MSG, "num_turns": 2})
    res = a.final_result()
    assert not res["ok"] and "selection_error" not in res
    assert res["content_blocked"]["service"] == "anthropic"
    assert res["content_blocked"]["name"] == "Anthropic"
    assert res["activity"] is True


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    return tmp_path


def test_worker_reports_codex_block(work, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_CODEX_BIN", fake_cli(work / "fake-codex", f"""
print(json.dumps(dict(type='turn.failed', error=dict(message={OPENAI_MSG!r}))))
sys.exit(1)
"""))
    receipts = run_worker(monkeypatch, "codex", CodexAdapter, {"codex_defaults_v1": True})
    out = receipts[-1]
    assert out["status"] == "failed" and out["error_code"] == "CONTENT_BLOCKED"
    assert out["error_msg"] == "OpenAI 已拦截请求"
    assert out["result"]["content_blocked"]["service"] == "openai"
    assert "selection_error" not in out["result"]


def test_worker_reports_claude_block(work, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_CLAUDE_BIN", fake_cli(work / "fake-claude", f"""
print(json.dumps({{"type": "result", "is_error": True, "result": {CLAUDE_MSG!r}, "num_turns": 1}}))
sys.exit(1)
"""))
    receipts = run_worker(monkeypatch, "claude_code", ClaudeCodeAdapter, {})
    out = receipts[-1]
    assert out["status"] == "failed" and out["error_code"] == "CONTENT_BLOCKED"
    assert out["error_msg"] == "Anthropic 已拦截请求"
    assert out["result"]["content_blocked"]["service"] == "anthropic"
    assert out["result"]["activity"] is False


# ---------------------------------------------------------------- server handling


def test_first_request_block_fails_without_switch_or_retry(rt):
    s, c = rt
    tid = submit(c, max_attempts=3)
    got = lease(c)
    assert (got["id"], got["adapter"]) == (tid, "codex")
    out = complete(c, tid, status="failed", error_code="CONTENT_BLOCKED",
                   error_msg="OpenAI 拦下了这次请求", result=block())
    assert out["ok"]
    task = s.get_task(tid)
    assert task["status"] == "failed" and task["error_code"] == "CONTENT_BLOCKED"
    assert "OpenAI 已拦截请求" in task["error_msg"]
    assert not task["stops"]
    assert lease(c) is None   # no automatic retry or executor switch
    detail = c.get("/v1/tasks/" + tid).json()
    result = c.get(f"/v1/tasks/{tid}/result").json()
    listed = next(x for x in c.get("/v1/tasks").json()["tasks"] if x["id"] == tid)
    assert detail["failure"] == result["failure"] == listed["failure"]
    assert detail["failure"]["text"] == "OpenAI 已拦截请求"
    assert detail["failure"]["text_en"] == "OpenAI blocked this request"
    assert "修改" in detail["failure"]["next"] and detail["failure"]["next_en"]
    receipt = next(r for r in detail["receipts"] if r["type"] == "finished")
    assert receipt["error_code"] == "CONTENT_BLOCKED"
    assert "OpenAI 已拦截请求" in receipt["error_msg"]
    assert receipt["failure"] == detail["failure"]


def test_midway_block_is_terminal_even_with_checkpoint_and_notes(rt):
    s, c = rt
    tid = submit(c, repo=REPO, push=True)
    got = lease(c)
    assert (got["id"], got["adapter"]) == (tid, "codex")
    # a progress note from the first executor (a started event makes the lease active)
    r = c.post(f"/w/tasks/{tid}/events", headers=WORKER, json={
        "worker_id": WID, "events": [{"kind": "started", "payload": {}}]})
    assert r.is_success, r.text
    r = c.post(f"/w/tasks/{tid}/progress", headers=WORKER, json={
        "worker_id": WID, "attempt": got["attempt"], "leased_at": got["leased_at"],
        "progress_proof": got["progress_proof"], "text": "正在修复"})
    assert r.is_success, r.text
    base = "a" * 40
    head = "b" * 40
    branch = "ar/" + tid
    proof = {"pushed": True, "branch": branch, "commit_sha": head}
    r = c.post(f"/w/tasks/{tid}/events", headers=WORKER, json={
        "worker_id": WID, "events": [{"kind": "push", "payload": proof}]})
    assert r.is_success, r.text
    res = block(activity=True)
    res.update(branch=branch, commit_sha=head, base_commit=base, push=proof,
               code_changed=True, task_id=tid, repo=REPO)
    out = complete(c, tid, status="failed", error_code="CONTENT_BLOCKED",
                   error_msg="OpenAI 拦下了这次请求", result=res)
    assert out["ok"]
    task = s.get_task(tid)
    assert task["error_code"] == "CONTENT_BLOCKED"
    assert json.loads(task["result"])["commit_sha"] == head
    assert not task["stops"] and lease(c) is None
    event, = c.get("/v1/admin/safety/events").json()["events"]
    assert event["task_id"] == tid and event["action"] == "provider"
    assert event["worker_id"] == WID and event["account"] == "subscription"
    assert event["machine"] and event["access_method"] == "program"
    assert event["request_id"] in task["error_msg"]


def test_explicit_model_is_not_switched(rt):
    s, c = rt
    tid = submit(c, model="gpt-6.3-astra")
    got = lease(c)
    assert (got["id"], got["adapter"]) == (tid, "codex")
    out = complete(c, tid, status="failed", error_code="CONTENT_BLOCKED",
                   error_msg="OpenAI 拦下了这次请求", result=block(activity=True))
    assert out["ok"]
    task = s.get_task(tid)
    assert task["status"] == "failed" and task["error_code"] == "CONTENT_BLOCKED"
    assert "gpt-6.3-astra" in task["error_msg"] and "任务已指定" in task["error_msg"]
    assert "修改" in task["error_msg"]
    failure = c.get("/v1/tasks/" + tid).json()["failure"]
    assert failure["text"] == "OpenAI 已拦截请求"
    assert "已指定模型 gpt-6.3-astra" in failure["next"]
    assert lease(c) is None


def test_provider_cooldown_includes_queued_and_new_submissions(rt, monkeypatch):
    s, c = rt
    tid, duplicate = submit(c), submit(c)
    assert lease(c)["id"] == tid
    assert complete(c, tid, status="failed", error_code="CONTENT_BLOCKED",
                    result=block(activity=True))["ok"]
    assert s.get_task(tid)["status"] == "failed"
    assert lease(c) is None
    assert s.get_task(duplicate)["error_code"] == "CONTENT_BLOCKED"
    before = s.now
    monkeypatch.setattr(s, "now", lambda offset=0: before(3599 + offset))
    denied = c.post("/v1/tasks", json={"prompt": "synthetic job"})
    assert denied.status_code == 400 and denied.json()["error_code"] == "safety_provider"
    assert submit(c, prompt="different job")
    monkeypatch.setattr(s, "now", lambda offset=0: before(3601 + offset))
    assert submit(c)
