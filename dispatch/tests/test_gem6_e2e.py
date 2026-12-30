"""GEM end-to-end: real worker + real server (in-process ASGI) + real PersonalGeminiAdapter with a synthetic agy.

Only the CLI executable is a fake (a local Python script); the production probe/decoder, registry
adapter, worker task lifecycle and server endpoints are the real ones.  No external network, account,
credential file or real CLI is used.
"""
import asyncio
import json
import os
import sys

import httpx
import pytest

FLAG = "gemini_personal_v1"
MODEL = "gemini-3-pro-preview"
ADMIN_KEY = "gem6-admin"
URL = "http://127.0.0.1:8787"

FAKE_AGY = r'''
import json, os, sys

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

args = sys.argv[1:]
def arg(name):
    for i, x in enumerate(args):
        if x == name and i + 1 < len(args):
            return args[i + 1]
    return None

if args == ["--version"]:
    print("agy version 1.5.22"); sys.exit(0)
if args == ["login", "--status"]:
    print("signed in"); sys.exit(0)
if args == ["models"]:
    print(__MODEL__ + " Synthetic model"); sys.exit(0)
if args == ["usage", "--json"]:
    left = "0%" if __QUOTA__ else "80%"
    text = "\n".join(["Model group | Limit | Remaining | Resets at",
                      "Gemini | 5-hour | " + left + " | 2034-01-01T00:00:00Z",
                      "Gemini | weekly | 70% | 2034-01-08T00:00:00Z"])
    print(json.dumps({"status": "SUCCESS", "response": text})); sys.exit(0)

conv = arg("--conversation") or "conv-e2e-0001"
model = arg("--model")

def result(status="SUCCESS", response="", error=None, usage=None):
    body = {"conversation_id": conv, "status": status, "response": response, "num_turns": 2,
            "duration_seconds": 0.5,
            "usage": usage or {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 30,
                               "thinking_tokens": 7}}
    if error:
        body["error"] = error
    emit({"event": "result", "conversation_id": conv, "result": body})

# Official stream shape: init at stream start, before the prompt is consumed.
emit({"event": "init", "conversation_id": conv, "init": {
    "cwd": os.getcwd(), "permission_mode": "request-review",
    "tools": ["run_command", "write_to_file"], "model": model}})
raw = sys.stdin.readline() + sys.stdin.read()
log = os.environ.get("FAKE_AGY_LOG")
if log:
    env = {k: os.environ.get(k) for k in sorted(os.environ)
           if k.startswith(("GEMINI", "GOOGLE", "ANTIGRAVITY", "AGY", "AGENT_RUNTIME", "FAKE_AGY"))}
    with open(log, "a") as f:
        f.write(json.dumps({"argv": sys.argv, "stdin": raw, "cwd": os.getcwd(), "env": env},
                           ensure_ascii=False) + "\n")
try:
    prompt = json.loads(raw)["message"]["content"]
except Exception:
    prompt = ""
if "E2E-NOINPUT" in prompt:
    usage = {"output_tokens": 2, "cache_read_tokens": 4}
elif "E2E-BADINPUT" in prompt:
    usage = {"input_tokens": "bad", "output_tokens": 2, "cache_read_tokens": 4}
elif "E2E-ZEROINPUT" in prompt:
    usage = {"input_tokens": 0, "output_tokens": 2, "cache_read_tokens": 4}
else:
    usage = {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 30, "thinking_tokens": 7}
if "E2E-DISABLED" in prompt:
    sys.stderr.write('AGY_ERROR: {"status":"PERMISSION_DENIED","error_code":403,"retryable":false,'
                     '"short_error":"This service has been disabled in this account for violation of Terms of Service."}\n')
    result(status="ERROR")
    sys.exit(3)
if "E2E-DENY" in prompt:
    emit({"event": "step_update", "step_update": {
        "conversation_id": conv, "step_index": 0, "state": "DONE", "step_type": "tool",
        "tool_name": "run_command",
        "tool_info": {"name": "run_command", "parameters": {"CommandLine": "curl SYNTHETIC-ARG"},
                      "error": {"type": "permission_denied",
                                "message": "Tool `run_command` requires approval"}}}})
    sys.stderr.write("notice: Tool `run_command` was soft-denied: it requires approval. "
                     "Add an allow rule under permissions.allow.\n")
    sys.stderr.flush()
    result(response="E2E-DENY-ANSWER", usage=usage)
else:
    emit({"event": "step_update", "step_update": {
        "conversation_id": conv, "step_index": 0, "state": "DONE", "step_type": "agent_response",
        "text_delta": "E2E-OK-ANSWER"}})
    result(response="E2E-OK-ANSWER", usage=usage)
sys.exit(0)
'''


def make_agy(tmp_path, folder, quota=False):
    bindir = tmp_path / folder
    bindir.mkdir()
    script = bindir / "agy"
    body = FAKE_AGY.replace("__MODEL__", json.dumps(MODEL)).replace("__QUOTA__", "True" if quota else "False")
    script.write_text("#!" + sys.executable + "\n" + body)
    script.chmod(0o755)
    return script


@pytest.fixture
def site(tmp_path, monkeypatch):
    for key, value in dict(DB=str(tmp_path / "site.db"), API_KEY=ADMIN_KEY, WORKER_TOKEN="gem6-shared",
                           ALLOW_ADMIN_KEY_TASKS="1", PROJECT="lab", WORK_ROOT=str(tmp_path),
                           PUBLIC_HOST="").items():
        monkeypatch.setenv("AGENT_RUNTIME_" + key, value)
    for key in list(os.environ):
        if key.startswith(("GEMINI_", "GOOGLE_", "ANTIGRAVITY_", "AGY_", "CLOUDSDK_")):
            monkeypatch.delenv(key, raising=False)
    from fastapi.testclient import TestClient
    from server import app as ar
    monkeypatch.setattr(ar, "db", ar.DB(str(tmp_path / "site.db")), raising=False)
    c = TestClient(ar.app)
    users = {}
    try:
        for name in ("alice", "bob"):
            email = name + "@example.org"
            ar.db.run("INSERT INTO members(project,email,name,role) VALUES(?,?,?,'member')", ar.project(), email, name)
            ar.set_member_projects(email, ["default"], None)
            ar.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
                      ar.token_hash(name), ar.project(), email, ar.now(3600))
            users[name] = {"Cookie": ar.SESSION_COOKIE + "=" + name, "X-AR-Session": "1"}
        yield ar, c, users
    finally:
        c.close()
        ar.db.conn.close()


def enroll(site, host, name):
    _, c, users = site
    ar = site[0]
    ar.db.run("UPDATE members SET role='admin' WHERE name='alice'")
    try:
        issued = c.post("/v1/enroll", headers=users["alice"], json={})
        assert issued.is_success, issued.text
    finally:
        ar.db.run("UPDATE members SET role='member' WHERE name='alice'")
    redeemed = c.post("/w/enroll", json=dict(code=issued.json()["code"], host=host, name=name))
    assert redeemed.is_success, redeemed.text
    body = redeemed.json()
    assert body["worker_id"] == f"{host}:{name}"
    return body


def make_worker(site, tmp_path, monkeypatch, script, token, name):
    from worker import main
    import adapters
    work_root = tmp_path / ("work-" + name)
    work_root.mkdir()
    for key, value in {
        "AGENT_RUNTIME_SERVER_URL": URL, "AGENT_RUNTIME_GEMINI_BIN": str(script),
        "AGENT_RUNTIME_GEMINI_MODEL": MODEL, "AGENT_RUNTIME_ADAPTERS": "gemini",
        "AGENT_RUNTIME_GEMINI_PERSONAL": "owner-only-v1",
        "AGENT_RUNTIME_WORKER_NAME": name, "AGENT_RUNTIME_WORK_ROOT": str(work_root),
        "AGENT_RUNTIME_STATE_DIR": str(tmp_path / ("state-" + name)),
        "AGENT_RUNTIME_AUTO_UPGRADE": "0", "AGENT_RUNTIME_MAX_CONCURRENCY": "1",
        "AGENT_RUNTIME_CLAUDE_BIN": str(tmp_path / "absent-claude"),
        "AGENT_RUNTIME_CODEX_BIN": str(tmp_path / "absent-codex"),
        "AGENT_RUNTIME_REPOS": "", "FAKE_AGY_LOG": str(tmp_path / "agy.log"),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(adapters, "_resolved", None)
    ar = site[0]
    w = main.Worker()
    w.host = "desk"                    # socket.gethostname() is the machine's own name; this test uses its fixture
    # The server shares this process's env in tests: use the enrolled per-worker token on the client only
    # (AGENT_RUNTIME_WORKER_TOKEN stays the server's legacy shared value, as in a real deployment).
    w.headers = {**w.headers, "Authorization": "Bearer " + token}
    asyncio.run(w.http.aclose())
    w.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=ar.app), base_url=URL,
                               headers=w.headers, timeout=30)
    asyncio.run(w.register())
    return w


@pytest.fixture
def e2e(site, tmp_path, monkeypatch):
    ar, c, users = site
    script_quota = make_agy(tmp_path, "bin-quota", quota=True)
    script_ok = make_agy(tmp_path, "bin-ok", quota=False)
    first = enroll(site, "desk", "w")
    second = enroll(site, "desk", "peer")
    wa = make_worker(site, tmp_path, monkeypatch, script_quota, first["worker_token"], "w")
    wb = make_worker(site, tmp_path, monkeypatch, script_ok, second["worker_token"], "peer")
    # keep the healthy fake active for the task phase (the manager switches env per process in reality)
    monkeypatch.setenv("AGENT_RUNTIME_GEMINI_BIN", str(script_ok))
    yield dict(ar=ar, c=c, users=users, wa=wa, wb=wb, token_a=first["worker_token"],
               token_b=second["worker_token"], script_ok=script_ok, log=tmp_path / "agy.log")
    asyncio.run(wa.http.aclose())
    asyncio.run(wb.http.aclose())


def wh(token):
    return {"Authorization": "Bearer " + token}


def lease(c, worker_id, token):
    r = c.post("/w/lease?wait=0", headers=wh(token), json={"worker_id": worker_id})
    assert r.is_success, r.text
    return r.json()["task"]


def submit(c, headers, prompt, **extra):
    r = c.post("/v1/tasks", headers=headers, json={"prompt": prompt, "project": "default",
                                                  "adapter": "gemini", **extra})
    return r


def test_register_selfcheck_and_member_access(e2e):
    ar, c, users = e2e["ar"], e2e["c"], e2e["users"]
    wa, wb = e2e["wa"], e2e["wb"]
    assert wa.worker_id == "desk:w" and wb.worker_id == "desk:peer"
    row_a, row_b = ar.require_worker("desk:w"), ar.require_worker("desk:peer")
    # registration bound both workers on the same host to the declared owner, with the feature and adapter
    assert row_a["host"] == row_b["host"] == "desk"
    assert row_a["owner_email"] == row_b["owner_email"] == "alice@example.org"
    for row in (row_a, row_b):
        assert FLAG in (row.get("features") or "")
        assert "gemini" in (row.get("adapters") or "")
    # real self-check through the fake agy: one quota-blocked, one healthy on the same host
    assert wa.last_probe["gemini"]["health"] == "quota"
    assert wb.last_probe["gemini"]["health"] == "ok"
    assert wa.last_probe["gemini"]["account_type"] == "subscription"
    assert wb.last_probe["gemini"]["active_model"] == MODEL
    assert ar.gemini_ready(row_a) is False
    assert ar.gemini_ready(row_b) is True
    # same host isolation: the blocked sibling is not offered the task, the healthy one is
    assert lease(c, "desk:w", e2e["token_a"]) is None
    ok = submit(c, users["alice"], "E2E-OWNER")
    assert ok.is_success, ok.text
    tid = ok.json()["id"]
    task = lease(c, "desk:peer", e2e["token_b"])
    assert task and task["id"] == tid and task["adapter"] == "gemini" and task[FLAG] is True
    # The running order uses the shared account slot, even when the next caller is different.
    other = submit(c, users["bob"], "E2E-BOB", worker_id="desk:peer", submitter="alice@example.org")
    assert other.is_success and lease(c, "desk:peer", e2e["token_b"]) is None
    assert ar.get_task(other.json()["id"])["submitter_email"] == "bob@example.org"
    ar.db.run("UPDATE tasks SET status='succeeded', finished_at=? WHERE id=?", ar.now(), tid)
    assert lease(c, "desk:peer", e2e["token_b"])["id"] == other.json()["id"]


def test_real_worker_server_generation_events_and_denial(e2e):
    ar, c, users = e2e["ar"], e2e["c"], e2e["users"]
    wb = e2e["wb"]
    ok = submit(c, users["alice"], "E2E-OK")
    assert ok.is_success, ok.text
    tid = ok.json()["id"]
    task = lease(c, "desk:peer", e2e["token_b"])
    assert task["id"] == tid and task[FLAG] is True
    asyncio.run(wb.run_task(task))
    detail = c.get("/v1/tasks/" + tid, headers=users["alice"]).json()
    assert detail["status"] == "succeeded"
    assert detail["exec_model"]["models"] == [MODEL]
    res = c.get("/v1/tasks/" + tid + "/result", headers=users["alice"]).json()
    assert res["result"]["final_text"] == "E2E-OK-ANSWER"
    assert res["result"]["model"] == MODEL and res["result"]["subtype"] == "success"
    assert ar.gemini_usage(ar.require_worker("desk:peer"))["call_status"] == "verified"
    # input is inclusive of cache (100 + 30 = 130), output 20, total 150; cache rate 30/130
    usage = res["token_usage"]
    assert usage["input_tokens"] == 130 and usage["output_tokens"] == 20
    assert usage["cache_read_tokens"] == 30 and usage["total_tokens"] == 150
    assert usage["cache_hit_rate"] == round(30 / 130, 4)
    stats, = c.get("/v1/stats/usage", headers=users["alice"]).json()["projects"]
    assert stats["gemini"] == 150 and stats["details"][0]["host"] == "desk"
    # stored events never carry the native conversation id, tool arguments or stdout internals
    blob = "\n".join(r["payload"] for r in ar.db.all("SELECT payload FROM events WHERE task_id=?", tid))
    assert "conv-e2e-0001" not in blob and "conversation_id" not in blob
    # tool denied with CLI exit 0 / status SUCCESS is still a failed delivery, valid answer preserved
    deny = submit(c, users["alice"], "E2E-DENY")
    assert deny.is_success, deny.text
    tid2 = deny.json()["id"]
    task2 = lease(c, "desk:peer", e2e["token_b"])
    assert task2["id"] == tid2 and task2[FLAG] is True
    asyncio.run(wb.run_task(task2))
    detail2 = c.get("/v1/tasks/" + tid2, headers=users["alice"]).json()
    assert detail2["status"] == "failed"
    res2 = c.get("/v1/tasks/" + tid2 + "/result", headers=users["alice"]).json()
    assert res2["result"]["subtype"] == "permission_denied"
    assert res2["result"]["denied"] == ["run_command"]
    assert res2["result"]["error"] == "tool permission denied: run_command"
    assert res2["result"]["final_text"] == "E2E-DENY-ANSWER"
    blob2 = "\n".join(r["payload"] for r in ar.db.all("SELECT payload FROM events WHERE task_id=?", tid2))
    for raw in ("soft-denied", "requires approval", "permissions.allow", "SYNTHETIC-ARG", "conv-e2e-0001",
                "conversation_id"):
        assert raw not in blob2, raw
    # the two generations used the official stream-json invocation only; no paid/API/fallback path
    records = [json.loads(line) for line in e2e["log"].read_text().splitlines() if line.strip()]
    assert len(records) == 2
    for rec in records:
        argv = rec["argv"]
        assert os.path.realpath(argv[0]) == os.path.realpath(e2e["script_ok"])
        assert argv[argv.index("--input-format") + 1] == "stream-json"
        assert argv[argv.index("--output-format") + 1] == "stream-json"
        assert "--sandbox" in argv and "--disable-slash-commands" in argv
        assert argv[argv.index("--model") + 1] == MODEL
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert settings["useG1Credits"] is False and settings["modelProvider"] == ""
        assert settings["toolPermission"] == "request-review" and settings["agentMode"] == "accept-edits"
        assert settings["enableTerminalSandbox"] is True and settings["allowNonWorkspaceAccess"] is False
        for forbidden in ("--dangerously-skip-permissions", "--continue", "-c", "--yolo", "--api-key",
                          "--remote", "--remote-agent", "--project", "--add-dir", "--use-credits"):
            assert forbidden not in argv, forbidden
        assert rec["stdin"].count("\n") == 1 and rec["stdin"].endswith("}\n")
        line = json.loads(rec["stdin"])
        marker = "E2E-OK" if rec is records[0] else "E2E-DENY"
        assert line["event"] == "user" and marker in line["message"]["content"]
        assert not any(k.startswith("AGENT_RUNTIME_") for k in rec["env"])
        assert "AGENT_RUNTIME_WORKER_TOKEN" not in rec["env"]
    # server stays consistent for the owner's next task and the healthy sibling remains usable
    assert ar.gemini_ready(ar.require_worker("desk:peer")) is True
    assert ar.gemini_ready(ar.require_worker("desk:w")) is False


def test_service_disabled_stops_admission_even_after_a_good_usage_report(e2e):
    ar, c, users = e2e["ar"], e2e["c"], e2e["users"]
    worker_id = "desk:peer"
    assert submit(c, users["alice"], "E2E-DISABLED").is_success
    task = lease(c, worker_id, e2e["token_b"])
    asyncio.run(e2e["wb"].run_task(task))
    state = ar.gemini_usage(ar.require_worker(worker_id))
    assert state["call_status"] == "disabled" and not state["usable"]
    ar.apply_usage_report("desk", {"gemini": dict(health="ok", account_type="subscription", active_model=MODEL,
                                                   probed_at=ar.now())}, worker_id)
    assert not ar.gemini_ready(ar.require_worker(worker_id))
    assert ar.gemini_usage(ar.require_worker("desk:w"))["call_status"] != "disabled"


def test_unknown_input_usage_stays_unknown_and_real_zero_counts(e2e):
    """an earlier change review ③: missing/invalid input_tokens with cache_read 4 and output 2 must stay unknown through
    the fake CLI, adapter emission, server recording and display, while a real input_tokens=0 counts fully."""
    ar, c, users = e2e["ar"], e2e["c"], e2e["users"]
    wb = e2e["wb"]

    def run(prompt):
        ok = submit(c, users["alice"], prompt)
        assert ok.is_success, ok.text
        tid = ok.json()["id"]
        task = lease(c, "desk:peer", e2e["token_b"])
        assert task and task["id"] == tid and task["adapter"] == "gemini"
        asyncio.run(wb.run_task(task))
        detail = c.get("/v1/tasks/" + tid, headers=users["alice"]).json()
        assert detail["status"] == "succeeded"
        res = c.get("/v1/tasks/" + tid + "/result", headers=users["alice"]).json()
        assert detail["token_usage"] == res["token_usage"]
        return res["token_usage"]

    for prompt in ("E2E-NOINPUT", "E2E-BADINPUT"):
        u = run(prompt)
        assert (u["state"], u["input_tokens"], u["output_tokens"], u["cache_read_tokens"],
                u["cache_write_tokens"], u["total_tokens"], u["cache_hit_rate"]) == (
            "partial", None, 2, 4, None, None, None)
        assert len(u["attempts"]) == 1
        a = u["attempts"][0]
        assert (a["adapter"], a["reported"], a["input_tokens"], a["output_tokens"],
                a["cache_read_tokens"], a["cache_hit_rate"]) == ("gemini", True, None, 2, 4, None)
        assert "缺少输入/输出" in (u["note"] or "")

    # A genuine input_tokens=0 is a known counter: inclusive input 0+4=4, total 6, cache hit 100%.
    z = run("E2E-ZEROINPUT")
    assert (z["state"], z["input_tokens"], z["output_tokens"], z["cache_read_tokens"],
            z["total_tokens"], z["cache_hit_rate"]) == ("reported", 4, 2, 4, 6, 1.0)
    assert z["note"] is None and z["attempts"][0]["cache_hit_rate"] == 1.0

    stats, = c.get("/v1/stats/usage", headers=users["alice"]).json()["projects"]
    assert (stats["tasks"], stats["missing"], stats["gemini"]) == (3, 2, 6)
