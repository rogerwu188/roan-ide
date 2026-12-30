"""an earlier change. Offline format tests plus TestClient/real SQLite and simulated workers."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import compat_formats as fmt

OA = "/openai/v1"
ANT = "/anthropic/v1"
MSG = dict(model="claude-test", max_tokens=1, system="rules", messages=[dict(role="user", content="hello")])


def test_translation():
    assert [fmt.adapter(x) for x in ("auto", "gpt-x", "claude-x", "codex-x")] == [None, "codex", "claude_code", "codex"]
    with pytest.raises(ValueError):
        fmt.adapter("unknown")
    assert fmt.prompt(MSG)[0] == "rules\n\nhello"
    content = [dict(type="input_file", file_id="a_1"), dict(type="input_text", text="read")]
    assert fmt.prompt(dict(instructions="rules", input=[dict(role="user", content=content)]), True)[:2] == (
        "rules\n\nread", ["a_1"])
    assert fmt.error(True, 503, "busy")["error"]["type"] == "overloaded_error"
    assert fmt.error(False, 403, "no")["error"]["code"] == "PROJECT_FORBIDDEN"
    assert fmt.event_text(dict(type="item.completed", item=dict(type="agent_message", text="yes"))) == "yes"
    assert fmt.event_text(dict(type="assistant", message=dict(content=[dict(type="text", text="ok")]))) == "ok"


@pytest.mark.parametrize("kind", ["messages", "responses", "chat"])
def test_wire(kind):
    t = dict(id="t_1", project="p", created_at="2026-12-01T00:00:00.000000Z", status="queued")
    tokens = dict(input_tokens=3, output_tokens=4)
    stream = fmt.Stream(kind, fmt.render(t, kind, tokens))
    timeout = fmt.render(t, kind, tokens, True)
    t.update(status="succeeded", adapter="codex", result=dict(final_text="ok", branch="test"))
    r = fmt.render(t, kind, tokens)
    lines = [*stream.start(), stream.delta("ok"), *stream.finish(r)]
    assert all(line.endswith("\n\n") for line in lines)
    names = [line.splitlines()[0].removeprefix("event: ") for line in lines]
    if kind == "messages":
        assert names == ["message_start", "content_block_start", "content_block_delta", "content_block_stop",
                         "message_delta", "message_stop"]
        assert timeout["stop_reason"] is None and r["stop_reason"] == "end_turn"
    elif kind == "responses":
        assert timeout["status"] == "in_progress" and r["usage"]["total_tokens"] == 7
        assert names[:2] == ["response.created", "response.in_progress"] and names[-1] == "response.completed"
        assert [json.loads(line.split("data: ")[1])["sequence_number"] for line in lines] == list(range(len(lines)))
    else:
        assert lines[-1] == "data: [DONE]\n\n" and r["choices"][0]["message"]["content"] == "ok"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "std36-test-only")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from server import app as s
    db = s.DB(str(tmp_path / "test.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at,features)
              VALUES('w','w','test','["codex","claude_code"]',2,'online',?,'["attachments","prep"]')""", s.now())
    s.op_project_create(s.ProjectIn(name="other"))
    key = s.issue_client_key("desk", "submitter", "desktop", "desktop", None, project="default")[1]
    client = TestClient(s.app)
    try:
        yield s, client, {"Authorization": "Bearer " + key}, {"x-api-key": key, "anthropic-version": "anything"}
    finally:
        client.close()
        db.conn.close()


def finish(s):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        task = s.try_lease(s.db.one("SELECT * FROM workers"))
        if task:
            tid = task["id"]
            s.db.event(tid, "stdout", dict(type="turn.completed", usage=dict(input_tokens=3, output_tokens=2)))
            s.db.event(tid, "stdout", dict(type="item.completed", item=dict(type="agent_message", text="ok")))
            asyncio.run(s.complete(tid, s.CompleteIn(worker_id="w", status="succeeded", result=dict(final_text="ok"),
                                                    native_session_id="native36")))
            return task
        time.sleep(.02)
    pytest.fail("No task leased")


def test_background(runtime):
    s, c, auth, ant = runtime
    url = OA + "/responses"
    headers = auth | {"Idempotency-Key": "retry"}
    body = dict(model="gpt-test", input="hello", background=True)
    r = c.post(url, headers=headers, json=body).json()
    assert r["status"] == "queued"
    assert c.post(url, headers=headers, json=body).json()["id"] == r["id"]
    path = url + "/" + r["id"]
    assert c.get(path + "/input_items", headers=auth).json()["data"][0]["content"][0]["text"] == "hello"
    first = finish(s)
    assert s.get_task(first["id"])["client"] == "program"
    done = c.get(path, headers=auth).json()
    assert done["status"] == "completed" and done["usage"]["total_tokens"] == 5
    c.post(url, headers=auth, json=dict(input="next", previous_response_id=r["id"], background=True))
    second = finish(s)
    assert first["session_key"] == second["session_key"] and second["native_session_id"] == "native36"
    r = c.post(url, headers=auth, json=dict(body, conversation={"id": r["id"]})).json()
    assert c.post(url + "/" + r["id"] + "/cancel", headers=auth).json()["status"] == "cancelled"
    old = c.post("/v1/tasks", headers=auth, json=dict(prompt="legacy", project="default"))
    assert old.status_code == 201 and old.json()["client"] == "desktop" and old.json()["session_key"] is None


def test_permissions(runtime):
    s, c, auth, ant = runtime
    assert c.get(OA + "/models").status_code == 401
    assert len(c.get(ANT + "/v1/models", headers=auth).json()["data"]) == 3
    for path, headers, body in [(OA + "/responses", auth, dict(input="x")), (ANT + "/messages", ant, MSG)]:
        r = c.post(path, headers=headers, json=dict(body, metadata=dict(project="other")))
        assert r.status_code == 400 and r.json()["error"]["type"] == "invalid_request_error"
        if headers == auth:
            assert r.json()["error"]["code"] == "PROJECT_MISMATCH"
        else:
            assert r.json()["type"] == "error"
    key = s.issue_client_key("all", "submitter", None, None, None)[1]
    r = c.post(ANT + "/messages", headers={"x-api-key": key}, json=dict(MSG, metadata={"project": "other"}))
    assert r.status_code == 400 and r.json()["error"]["code"] == "PROJECT_MISMATCH"
    s.db.run("UPDATE workers SET status='offline'")
    r = c.post(ANT + "/messages", headers=ant, json=MSG)
    assert r.status_code == 503 and r.json()["error"]["type"] == "overloaded_error"
    assert not s.db.one("SELECT * FROM tasks")


def test_sync_stream(runtime, monkeypatch):
    s, c, auth, ant = runtime
    monkeypatch.setattr(s.compat_api, "WAIT", 5)
    for path, headers, body in [(OA + "/responses", auth, dict(input="hi")),
                                (ANT + "/messages", ant, MSG),
                                # an earlier change took /openai/v1/chat/completions; the published path is unchanged
                                ("/v1/openai/chat/completions", auth, MSG)]:
        for stream in (False, True):
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(c.post, path, headers=headers, json=dict(body, stream=stream))
                finish(s)
                r = future.result(timeout=6)
            assert r.status_code == 200 and '"ok"' in r.text
            if stream:
                names = [line[7:] for line in r.text.splitlines() if line.startswith("event: ")]
                if path.endswith("responses"):
                    assert names[:2] == ["response.created", "response.in_progress"]
                    assert names.count("response.output_text.delta") == 1 and names[-1] == "response.completed"
                elif path.endswith("messages"):
                    assert names == ["message_start", "content_block_start", "content_block_delta",
                                     "content_block_stop", "message_delta", "message_stop"]
                else:
                    assert "chat.completion.chunk" in r.text and "[DONE]" in r.text


def test_batches(runtime):
    s, c, _, ant = runtime
    url = ANT + "/messages/batches"
    req = dict(requests=[dict(custom_id=x, params=MSG) for x in ["one", "two"]])
    bad = c.post(url, headers=ant, json=dict(requests=req["requests"] * 2))
    assert bad.status_code == 400 and not s.db.one("SELECT * FROM tasks")
    b = c.post(url, headers=ant, json=req).json()
    path = url + "/" + b["id"]
    assert b["request_counts"]["processing"] == 2
    assert finish(s)["id"] != finish(s)["id"]
    assert c.get(path, headers=ant).json()["processing_status"] == "ended"
    rows = [json.loads(x) for x in c.get(path + "/results", headers=ant).text.splitlines()]
    assert [x["custom_id"] for x in rows] == ["one", "two"]
    assert all(x["result"]["message"]["stop_reason"] == "end_turn" for x in rows)
    b = c.post(url, headers=ant, json=req).json()
    assert c.post(url + "/" + b["id"] + "/cancel", headers=ant).json()["request_counts"]["canceled"] == 2


def test_member_timeout_and_session(runtime, monkeypatch):
    s, c, _, _ = runtime
    monkeypatch.setattr(s.compat_api, "WAIT", 0)
    email = "test@example.org"
    s.db.run("INSERT INTO members(project,email,role) VALUES(?,?,'owner')", s.project(), email)
    s.set_member_projects(email, ["default", "other"], None)
    key = s.issue_client_key("member", "submitter", "desktop", None, None, owner_email=email, project="other")[1]
    headers = {"x-api-key": key}
    path = ANT + "/messages"
    # a key issued to a person may name another project they can use; one they cannot use is forbidden
    s.op_project_create(s.ProjectIn(name="hidden"))
    r = c.post(path, headers=headers, json=dict(MSG, metadata={"project": "hidden"}))
    assert r.status_code == 403 and r.json()["error"]["type"] == "permission_error"
    assert "可用项目" in r.json()["error"]["message"]
    r = c.post(path, headers=headers, json=dict(MSG, metadata={"project": "default"}))
    assert r.status_code == 200, r.text
    # finish that task so the session flow below starts clean
    first = finish(s)
    assert s.get_task(first["id"])["project"] == "default"
    s.set_member_projects(email, ["other"], None)
    body = dict(MSG, metadata=dict(session="review", create_session=True, role="review"))
    r = c.post(path, headers=headers, json=body).json()
    assert r["stop_reason"] is None and r["metadata"]["task_id"]
    t = finish(s)
    assert t["session_key"] == s.ps_key("other", "review")
    assert c.get(path + "/" + r["id"], headers=headers).json()["stop_reason"] == "end_turn"
    body = dict(MSG, metadata=dict(previous_message_id=r["id"]))
    assert c.post(path, headers=headers, json=body).status_code == 200
    assert finish(s)["native_session_id"] == "native36"
    s.set_member_projects(email, ["default"], None)
    assert c.get(path + "/" + r["id"], headers=headers).status_code == 403


def test_gemini_personal_session_does_not_block_compat(runtime, monkeypatch):
    """Only a Gemini personal named session exists: personal_allowed=False APIs must ignore it,
    open their own std36 first turn and support OpenAI/Anthropic follow-ups."""
    s, c, auth, ant = runtime
    monkeypatch.setattr(s.compat_api, "WAIT", 0)
    s.db.run("""INSERT INTO project_sessions(project,name,worker_id,adapter,created_at)
                VALUES(?,?,?,?,?)""", s.project(), "gemini-mine", "w", "gemini", s.now())
    r = c.post(OA + "/responses", headers=auth, json=dict(input="hello", background=True))
    assert r.status_code == 200, r.text
    first = finish(s)
    assert first["session_key"].startswith("std36-") and first["adapter"] in ("codex", "claude_code")
    r2 = c.post(OA + "/responses", headers=auth, json=dict(
        input="next", previous_response_id=r.json()["id"], background=True))
    assert r2.status_code == 200, r2.text
    second = finish(s)
    assert second["session_key"] == first["session_key"] and second["native_session_id"] == "native36"
    m = c.post(ANT + "/messages", headers=ant, json=MSG)
    assert m.status_code == 200, m.text
    first = finish(s)
    assert first["session_key"].startswith("std36-") and first["adapter"] in ("codex", "claude_code")
    m2 = c.post(ANT + "/messages", headers=ant, json=dict(MSG, metadata=dict(previous_message_id=m.json()["id"])))
    assert m2.status_code == 200, m2.text
    second = finish(s)
    assert second["session_key"] == first["session_key"] and second["native_session_id"] == "native36"
    # The Gemini personal session is untouched and no task was placed into it.
    row = s.db.one("SELECT * FROM project_sessions WHERE project=? AND name=?", s.project(), "gemini-mine")
    assert row and row["adapter"] == "gemini" and row["closed_at"] is None
    assert not any((t["session_key"] or "").startswith("ps:") for t in s.db.all("SELECT session_key FROM tasks"))


def test_file(runtime, monkeypatch):
    s, c, auth, _ = runtime
    objects = {}

    class Store:
        def presign(self, *args):
            return "https://example.invalid/object"

        def request(self, method, key, query, data, mime):
            assert method == "PUT"
            objects[key] = data

        def head_size(self, key):
            return len(objects[key])

    monkeypatch.setattr(s, "storage", Store)
    file = c.post(OA + "/files", headers=auth, files={"file": ("note.txt", b"abc")},
                  data={"purpose": "anything"}).json()
    assert c.get(OA + "/files/" + file["id"], headers=auth).json()["bytes"] == 3
    content = [dict(type="input_text", text="read"), dict(type="input_file", file_id=file["id"])]
    body = dict(input=[dict(role="user", content=content)], background=True)
    assert c.post(OA + "/responses", headers=auth, json=body).status_code == 200
    assert finish(s)["attachments"][0]["id"] == file["id"]
    assert c.post(OA + "/responses", headers=auth, json=body).status_code == 400


def test_subscription_first(runtime, monkeypatch):
    s, c, auth, _ = runtime
    s.db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at)
              VALUES('sub','sub','sub','["codex"]',2,'online',?)""", s.now())
    s.apply_usage_report("test", {"codex": {"account_type": "api"}})
    s.apply_usage_report("sub", {"codex": {"account_type": "subscription"}})
    monkeypatch.setitem(s.polling, "sub", 1)
    r = c.post(OA + "/responses", headers=auth, json=dict(input="hello", model="codex", background=True))
    assert r.status_code == 200
    assert s.try_lease(s.db.one("SELECT * FROM workers WHERE id='w'")) is None
    assert s.try_lease(s.db.one("SELECT * FROM workers WHERE id='sub'"))["id"] == r.json()["metadata"]["task_id"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "-rs"]))


def test_official_sdks(runtime):
    """The real openai / anthropic Python SDKs, pointed at the compat base URLs (the TestClient is the transport)."""
    openai = pytest.importorskip("openai")
    anthropic = pytest.importorskip("anthropic")
    s, c, auth, ant = runtime
    key = auth["Authorization"].split()[1]
    oa = openai.OpenAI(api_key=key, base_url="http://testserver/v1/openai", http_client=c)
    r = oa.responses.create(model="codex", input="hello sdk", background=True)
    assert r.status == "queued" and r.id.startswith("resp_")
    finish(s)
    got = oa.responses.retrieve(r.id)
    assert got.status == "completed" and got.output_text == "ok"
    ac = anthropic.Anthropic(api_key=key, base_url="http://testserver/v1/anthropic", http_client=c)
    b = ac.messages.batches.create(requests=[{"custom_id": "a", "params": {"model": "claude-code", "max_tokens": 10,
                                   "messages": [{"role": "user", "content": "hi"}]}}])
    assert b.id and b.processing_status in ("in_progress", "ended")
    finish(s)
    try:
        oa.responses.create(model="codex", input="x", background=True, metadata={"project": "other"})
        raise AssertionError("expected 400")
    except openai.BadRequestError:
        pass
