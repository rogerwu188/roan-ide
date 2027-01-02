"""an earlier change, the scheduler's side: a real loopback server with a stand-in worker over HTTP. No CLI, no account."""
import json
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import uvicorn

ADMIN = {"Authorization": "Bearer admin-oe"}
WORKER = {"Authorization": "Bearer worker-oe"}
CODEX, CLAUDE = "gpt-6.3-astra", "claude-opus-5-6"
CHAT = "/openai/v1/chat/completions"
ASK = {"model": "codex/" + CODEX, "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture
def empty_db(tmp_path, server_db_bytes):
    path = tmp_path / "t.db"
    path.write_bytes(server_db_bytes)
    return path


@pytest.fixture
def live(monkeypatch, empty_db):
    for k, v in {"AGENT_RUNTIME_API_KEY": "admin-oe", "AGENT_RUNTIME_WORKER_TOKEN": "worker-oe",
                 "AGENT_RUNTIME_DB": str(empty_db), "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1",
                 "AGENT_RUNTIME_OPENAI_ENTRY_QUEUE_SECONDS": "0.6"}.items():
        monkeypatch.setenv(k, v)
    from server import app as s
    from server import openai_entry as oe
    monkeypatch.setattr(s, "db", s.DB(str(empty_db)), raising=False)
    for store in (oe.stations, oe.jobs, oe.key_load, oe.cooldown, oe.waiting_sessions):
        store.clear()
    srv = uvicorn.Server(uvicorn.Config(s.app, host="127.0.0.1", port=0, lifespan="off", log_level="error"))
    monkeypatch.setattr(s, "http_server", srv)          # shutting_down(): open polls end with the server
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    while not srv.started:
        time.sleep(0.01)
    port = srv.servers[0].sockets[0].getsockname()[1]
    c = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30)
    stand_ins = []

    def worker(host="one", num=3, **kw):
        w = StandIn(c, host, **kw)
        s.set_machine(host, {"num": num})
        stand_ins.append(w)
        return w.start()

    try:
        yield s, oe, c, worker
    finally:
        for w in stand_ins:
            w.stop = True
        srv.should_exit = True
        thread.join(15)
        c.close()
        s.db.conn.close()


class StandIn:
    """Polls the lane like worker/openai_entry.py and answers with `script` (a list of report bodies / pauses)."""

    def __init__(self, c, host, adapters=("codex", "claude_code"), models=None, script=None, slots=2, **can):
        self.can = can              # tools=True, images=True: what this version says it can do
        self.c, self.stop, self.got, self.cancelled = c, False, [], []
        self.adapters = {a: (models or {}).get(a) for a in adapters}
        self.script = script or [{"text": "Hel"}, {"text": "lo"}, {"done": True, "usage": {"input": 7, "output": 2}}]
        r = c.post("/w/register", headers=WORKER, json={"host": host, "name": "w", "max_concurrency": slots,
                                                       "adapters": ["claude_code", "codex"], "features": []})
        self.wid = r.json()["worker_id"]

    def start(self):
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()
        end = time.monotonic() + 5
        from server import openai_entry as oe
        while time.monotonic() < end and not (oe.stations.get(self.wid) and oe.stations[self.wid].waiter):
            time.sleep(0.01)
        return self

    def post(self, path, **body):
        return self.c.post(path, headers=WORKER, json={"worker_id": self.wid, **body}).json()

    def loop(self):
        checked = False
        while not self.stop:
            try:
                r = self.post("/w/openai/lease", checked=checked, adapters=self.adapters, **self.can)
            except (httpx.HTTPError, RuntimeError, ValueError):
                return
            checked = r.get("enabled", False)
            if r.get("request"):
                self.got.append(r["request"])
                threading.Thread(target=self.answer, args=(r["request"],), daemon=True).start()

    def answer(self, req):
        path = f"/w/openai/{req['id']}/events"
        attempt = {"restart": True} if req.get("restart") else {}
        try:
            self.post(path, seq=1, **attempt)
            for i, step in enumerate(self.script, 2):
                if isinstance(step, (int, float)):
                    time.sleep(step)
                elif self.post(path, seq=i, **attempt, **step)["cancel"]:
                    self.cancelled.append(req["id"])
                    return
        except (httpx.HTTPError, RuntimeError, ValueError):
            pass


def new_key(c, **kw):
    r = c.post("/v1/admin/openai-entry/keys", headers=ADMIN, json={"name": "gw", **kw})
    assert r.status_code == 201, r.text
    return r.json(), {"Authorization": "Bearer " + r.json()["key"]}


def records(s):
    return s.db.all("SELECT * FROM openai_requests ORDER BY rowid")


def code(r):
    return r.status_code, r.json()["error"]["code"]


def provider_error(rid):
    return {"error": {"message": f"Provider error (request id: {rid})", "type": "api_error", "code": "provider_error"}}


def test_x_api_key_is_accepted_like_bearer(live):
    s, oe, c, worker = live
    k, _ = new_key(c)
    worker()
    auth = {"x-api-key": k["key"]}
    assert c.get("/openai/v1/models", headers=auth).status_code == 200
    assert c.post(CHAT, headers=auth, json=ASK).status_code == 200
    assert code(c.post(CHAT, headers={"x-api-key": "admin-oe"}, json=ASK)) == (401, "authentication_error")
    assert c.get("/v1/tasks", headers=auth).status_code == 401
    c.patch(f"/v1/admin/openai-entry/keys/{k['id']}", headers=ADMIN, json={"disabled": True})
    assert code(c.post(CHAT, headers=auth, json=ASK)) == (401, "authentication_error")


def test_health_needs_no_key_and_tells_nothing(live):
    s, oe, c, worker = live
    assert c.get("/openai/v1/health").json() == {"ok": True}
    worker()
    r = c.get("/openai/v1/health")
    assert r.status_code == 200 and r.json() == {"ok": True} and not any(h.startswith("x-roan") for h in r.headers)


def test_the_callers_request_id_comes_back(live):
    s, oe, c, worker = live
    _, auth = new_key(c)
    worker()
    mine = {"X-Request-Id": "up-123/abc"}
    for body, status in ((ASK, 200), (ASK | {"stream": True}, 200), (ASK | {"n": 2}, 400)):
        r = c.post(CHAT, headers=auth | mine, json=body)
        assert r.status_code == status and r.headers["x-request-id"] == "up-123/abc"
        assert r.headers["x-roan-request-id"].startswith("oe_")
    assert c.post(CHAT, headers=mine, json=ASK).headers["x-request-id"] == "up-123/abc"
    assert "x-request-id" not in c.post(CHAT, headers=auth, json=ASK).headers


@pytest.mark.parametrize("fault", ["failed", "auth", "unsafe", "secret detail of account x@y"])
def test_pool_faults_are_one_neutral_424(live, fault):
    s, oe, c, worker = live
    _, auth = new_key(c)
    worker(script=[{"done": True, "error": fault}])
    r = c.post(CHAT, headers=auth, json=ASK)
    assert r.status_code == 424 and r.json() == provider_error(r.headers["x-roan-request-id"])
    assert records(s)[0]["error"] == "executor_" + (fault if fault in ("auth", "unsafe") else "failed")
    assert not s.db.one("SELECT 1 FROM safety_events")  # Includes old workers reporting only "failed".


@pytest.mark.parametrize("path", [CHAT, "/anthropic/v1/messages"])
def test_provider_report_stops_here(live, path):
    s, oe, c, worker = live
    key, auth = new_key(c)
    refusal = {"done": True, "error": "safety_provider", "category": "attack"}
    first, spare = worker(script=[refusal]), worker("two", num=4, script=[refusal])
    r = c.post(path, headers=auth, json=ASK | {"stream": True, "user": "example@example.org"})
    assert code(r) == (400, "safety_provider") and "retry-after" not in r.headers
    assert r.headers["x-roan-safety"] == "attack"
    assert (r.json().get("type") == "error") == (path != CHAT)
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert "服务商拦截了该请求，请修改内容。" in r.text and "provider blocked" in r.text
    assert len(first.got + spare.got) == 1 and not oe.cooldown
    assert "example@example.org" not in str(first.got + spare.got)
    event, = s.db.all("SELECT * FROM safety_events")
    assert (event["source"], event["model"], event["action"]) == ("one" if first.got else "two", CODEX, "provider")
    assert (event["key_id"], event["request_id"]) == (key["id"], r.headers["x-roan-request-id"])
    assert event["access_method"] == "api" and event["machine"] and event["worker_id"]
    assert event["account"] == "subscription"
    assert records(s)[0]["error"] == "safety_provider"


@pytest.mark.parametrize("path", [CHAT, "/anthropic/v1/messages"])
def test_streamed_provider_block_is_terminal(live, path):
    s, oe, c, worker = live
    _, auth = new_key(c)
    w = worker(script=[{"text": "partial"}, 0.1, {"done": True, "error": "safety_provider", "category": "illegal"}])
    r = c.post(path, headers=auth, json=ASK | {"stream": True})
    assert r.status_code == 200 and "partial" in r.text and "retry-after" not in r.headers
    assert "[DONE]" not in r.text and "message_stop" not in r.text and len(w.got) == 1
    body = json.loads(r.text.split("event: error\ndata: ")[1])
    assert (body.get("type") == "error") == (path != CHAT)
    assert body["error"]["code"] == "safety_provider" and body["error"]["category"] == "illegal"
    assert records(s)[0]["status"] == 400 and records(s)[0]["error"] == "safety_provider"
    assert len(s.db.all("SELECT * FROM safety_events WHERE action='provider'")) == 1


def test_an_unexpected_error_has_the_same_shape(live, monkeypatch):
    s, oe, c, worker = live
    _, auth = new_key(c)

    def broken(*a, **k):
        raise RuntimeError("inner text")
    monkeypatch.setattr(oe, "usable", broken)
    r = c.post(CHAT, headers=auth, json=ASK)
    assert r.status_code == 424 and r.json() == provider_error(r.headers["x-roan-request-id"])
    assert not any(oe.key_load.values())


def test_error_types(live, monkeypatch):
    s, oe, c, worker = live
    _, auth = new_key(c)
    err = lambda r: (r.status_code, r.json()["error"]["type"], sorted(r.json()["error"]))   # noqa: E731
    keys = ["code", "message", "type"]
    assert err(c.post(CHAT, json=ASK)) == (401, "authentication_error", keys)
    assert err(c.post(CHAT, headers=auth, json=ASK | {"n": 2})) == (400, "invalid_request_error", keys)
    assert err(c.post(CHAT, headers=auth, json=ASK)) == (503, "api_error", keys)
    monkeypatch.setenv("AGENT_RUNTIME_OPENAI_ENTRY_FIRST_TOKEN_SECONDS", "0.2")
    worker(script=[0.6, {"text": "late"}])
    assert err(c.post(CHAT, headers=auth, json=ASK)) == (504, "timeout_error", keys)


def test_model_names_of_the_gateway(live):
    s, oe, c, worker = live
    _, auth = new_key(c)
    path = "/v1/admin/openai-entry/models"
    put = lambda name, target, h=ADMIN: c.put(path, headers=h, json={"name": name, "target": target})   # noqa: E731
    assert put("up/gpt", "codex/" + CODEX).status_code == 200 and put("up-claude", "claude/" + CLAUDE).status_code == 200
    for bad in ("auto", "codex/nope", CODEX, "up-claude"):
        assert put("x", bad).json()["error_code"] == "BAD_TARGET"
    assert put("x", "codex/" + CODEX, auth).status_code == 401
    ids = lambda: [m["id"] for m in c.get("/openai/v1/models", headers=auth).json()["data"]]   # noqa: E731
    assert ids() == []                       # listed like any other model: only while something can answer it
    w = worker()
    assert {"up/gpt", "up-claude", "auto", "codex/" + CODEX} <= set(ids())
    r = c.post(CHAT, headers=auth, json=ASK | {"model": "up-claude"})
    assert r.json()["model"] == "up-claude" and (w.got[0]["adapter"], w.got[0]["model"]) == ("claude_code", CLAUDE)
    assert put("up-claude", "codex/" + CODEX).status_code == 200                       # edited
    assert '"model": "up-claude"' in c.post(CHAT, headers=auth, json=ASK | {"model": "up-claude", "stream": True}).text
    assert w.got[1]["adapter"] == "codex"
    put("codex/" + CODEX, "claude/" + CLAUDE)                                          # the table is asked first
    c.post(CHAT, headers=auth, json=ASK)
    assert w.got[2]["adapter"] == "claude_code" and len(ids()) == len(set(ids()))
    assert c.delete(path, headers=ADMIN, params={"name": "up/gpt"}).status_code == 200
    assert c.delete(path, headers=ADMIN, params={"name": "up/gpt"}).status_code == 404
    assert "up/gpt" not in ids()
    assert code(c.post(CHAT, headers=auth, json=ASK | {"model": "up/gpt"})) == (400, "model_not_found")


def test_closed_without_an_entry_key_and_keys_do_not_mix(live):
    s, oe, c, worker = live
    personal = c.post("/v1/clients", headers=ADMIN, json={"name": "Alice"}).json()["key"]
    for h in ({}, ADMIN, WORKER, {"Authorization": "Bearer " + personal}, {"Authorization": "Bearer roan-oe-nope"}):
        assert code(c.get("/openai/v1/models", headers=h)) == (401, "authentication_error")
        assert code(c.post(CHAT, headers=h, json=ASK)) == (401, "authentication_error")
    k, auth = new_key(c)
    assert c.get("/openai/v1/models", headers=auth).status_code == 200
    # an entry key opens nothing else
    for method, path in (("GET", "/v1/tasks"), ("GET", "/v1/models"), ("POST", "/v1/tasks"), ("GET", "/v1/admin/openai-entry"),
                         ("GET", "/openai/v1/responses/x"), ("POST", "/v1/openai/chat/completions")):
        assert c.request(method, path, headers=auth, json={"prompt": "x", "input": "x"}).status_code == 401, path
    assert k["key"] not in json.dumps([dict(r) for r in s.db.all("SELECT * FROM openai_entry_keys")])
    assert "key" not in c.get("/v1/admin/openai-entry", headers=ADMIN).json()["keys"][0]
    assert c.patch(f"/v1/admin/openai-entry/keys/{k['id']}", headers=ADMIN, json={"disabled": True}).json()["disabled_at"]
    assert code(c.get("/openai/v1/models", headers=auth)) == (401, "authentication_error")
    assert code(c.post(CHAT, headers=auth, json=ASK)) == (401, "authentication_error")
    assert c.get("/v1/admin/openai-entry", headers={"Authorization": "Bearer " + personal}).status_code in (401, 403)
    assert not records(s)


def test_models_lists_what_can_answer_now(live):
    s, oe, c, worker = live
    _, auth = new_key(c)
    ids = lambda: [m["id"] for m in c.get("/openai/v1/models", headers=auth).json()["data"]]   # noqa: E731
    assert ids() == []
    w = worker(models={"codex": [CODEX]})
    got = ids()
    assert got[0] == "auto" and "codex/" + CODEX in got and "claude/" + CLAUDE in got
    assert "codex/gpt-6.2-astra" not in got          # in the site's catalog, not offered by that machine's CLI
    w.adapters.pop("claude_code")                    # e.g. its CLI could not be shown to be locked
    oe.stations[w.wid].adapters.pop("claude_code")
    assert ids() == ["auto", "codex/" + CODEX]
    s.db.run("UPDATE workers SET status='offline'")
    assert ids() == []


def test_menu_switch_keeps_existing_key_and_requests(live, monkeypatch):
    s, _, c, worker = live
    monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "alpha.example.invalid")
    key, auth = new_key(c, concurrency=3, daily_tokens=5000)
    worker()
    for enabled in (True, False, True):
        monkeypatch.setattr(s.site_brand, "_current", s.site_brand.Brand(api_entry=enabled))
        assert c.get("/openai/v1/models", headers=auth).status_code == 200
        reply = c.post(CHAT, headers=auth, json=ASK)
        assert reply.status_code == 200 and reply.json()["choices"][0]["message"]["content"] == "Hello"
    saved = c.get("/v1/admin/openai-entry", headers=ADMIN).json()
    assert [(k["id"], k["concurrency"], k["daily_tokens"]) for k in saved["keys"]] == [(key["id"], 3, 5000)]
    assert [r["status"] for r in saved["requests"]] == [200, 200, 200]
    assert all(r["key_id"] == key["id"] for r in records(s))


def test_plain_answer(live):
    s, oe, c, worker = live
    _, auth = new_key(c)
    w = worker()
    r = c.post(CHAT, headers=auth, json=ASK | {"temperature": 0.2, "max_tokens": 5, "top_p": 1, "stop": ["x"],
                                               "messages": [{"role": "system", "content": "S"},
                                                            {"role": "user", "content": [{"type": "text", "text": "hi"}]}]})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["object"] == "chat.completion" and b["model"] == "codex/" + CODEX
    assert b["choices"][0]["message"] == {"role": "assistant", "content": "Hello"}
    assert b["usage"] == {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}
    assert r.headers["x-roan-worker"] == f"{3:d}#" and r.headers["x-roan-request-id"].startswith("oe_")
    assert r.headers["x-roan-ignored"] == "max_tokens, stop, temperature, top_p" and "x-roan-usage" not in r.headers
    assert w.got[0]["model"] == CODEX and w.got[0]["messages"][1] == {"role": "user", "content": "hi"}
    row = records(s)[0]
    assert (row["status"], row["adapter"], row["machine"], row["input_tokens"], row["output_tokens"]) == (200, "codex", f"{3:d}#", 7, 2)
    assert row["queue_ms"] <= row["first_ms"] <= row["total_ms"]
    assert not s.db.one("SELECT 1 FROM tasks") and not oe.jobs and not any(oe.key_load.values())


@pytest.mark.parametrize("path", [CHAT, "/anthropic/v1/messages"])
def test_release_count_includes_stream_until_last_send(live, path):
    s, oe, c, worker = live
    _, auth = new_key(c)
    worker(script=[{"text": "first"}, .4, {"done": True}])
    counts = oe.release_calls.calls.counts
    assert counts() == (0, 0)  # worker long poll
    with c.stream("POST", path, headers=auth, json=ASK | {"stream": True}) as response:
        assert response.status_code == 200
        lines = response.iter_lines()
        next(lines)
        time.sleep(.02)
        count, age = counts()
        assert count == 1 and age >= 10
        assert not s.draining() and not s.shutting_down()
        assert c.get("/openai/v1/health").json() == {"ok": True}
        assert c.post(path, json=ASK).status_code == 401
        assert counts()[0] == 1
        list(lines)
    until = time.monotonic() + 2     # the client can see the last byte just before the server's send returns
    while counts()[0] and time.monotonic() < until:
        time.sleep(.01)
    assert counts() == (0, 0)


def test_estimated_usage_is_marked(live):
    s, oe, c, worker = live
    _, auth = new_key(c)
    worker(script=[{"text": "你好"}, {"done": True}])
    r = c.post(CHAT, headers=auth, json=ASK)
    assert r.headers["x-roan-usage"] == "estimated" and r.json()["usage"]["completion_tokens"] == 2
    assert records(s)[0]["estimated"] == 1


@pytest.mark.parametrize("include", [False, True])
def test_stream_passes_increments_on(live, include):
    s, oe, c, worker = live
    _, auth = new_key(c)
    worker(script=[{"text": "Hel"}, 0.5, {"text": "lo"}, {"done": True, "usage": {"input": 7, "output": 2}}])
    body = ASK | {"stream": True} | ({"stream_options": {"include_usage": True}} if include else {})
    at, lines = [], []
    with c.stream("POST", CHAT, headers=auth, json=body) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["x-roan-worker"] == f"{3:d}#" and "x-roan-ignored" not in r.headers
        for line in r.iter_lines():
            if line:
                at.append(time.monotonic())
                lines.append(line.removeprefix("data: "))
    assert lines[-1] == "[DONE]"
    chunks = [json.loads(x) for x in lines[:-1]]
    assert {x["object"] for x in chunks} == {"chat.completion.chunk"} and len({x["id"] for x in chunks}) == 1
    texts = [x["choices"][0]["delta"].get("content") for x in chunks if x["choices"]]
    assert texts[:2] == ["Hel", "lo"] and at[1] - at[0] > 0.3        # the first piece did not wait for the second
    assert [x["choices"][0]["finish_reason"] for x in chunks if x["choices"]] == [None, None, "stop"]
    assert chunks[-1]["usage"]["total_tokens"] == 9 and (chunks[-1]["choices"] == []) is include
    assert records(s)[0]["status"] == 200


def test_failure_after_the_first_piece_ends_without_done(live):
    s, oe, c, worker = live
    _, auth = new_key(c)
    worker(script=[{"text": "Hel"}, 0.1, {"done": True, "error": "failed"}])
    r = c.post(CHAT, headers=auth, json=ASK | {"stream": True})
    row = records(s)[0]
    assert r.status_code == 200 and "[DONE]" not in r.text
    last = r.text.strip().split("\n\n")[-1].split("\n")
    assert last[0] == "event: error" and json.loads(last[1].removeprefix("data: ")) == provider_error(row["id"])
    assert (row["status"], row["error"]) == (424, "executor_failed")


@pytest.mark.parametrize("extra, wanted, word", [
    ({"tools": [{"type": "function"}]}, "invalid_request_error", "tools"),
    ({"functions": [{}]}, "invalid_request_error", "tools"),
    ({"tool_choice": "required"}, "unsupported_parameter", "tool_choice"),
    ({"tools": [{"type": "web_search"}], "tool_choice": {"type": "web_search"}}, "unsupported_parameter", "web_search"),
    ({"n": 2}, "unsupported_parameter", "n must"),
    ({"modalities": ["audio"]}, "unsupported_parameter", "modalities"),
    ({"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]},
     "unsupported_parameter", "image_url"),
    ({"messages": [{"role": "user", "content": [{"type": "input_audio", "input_audio": {}}]}]},
     "unsupported_parameter", "input_audio"),
    ({"messages": [{"role": "critic", "content": "x"}]}, "invalid_request_error", "messages[0].role"),
    ({"messages": [{"role": "tool", "tool_call_id": "c9", "content": "x"}]}, "invalid_request_error", "c9"),
    ({"messages": []}, "invalid_request_error", "messages"),
    ({"messages": [{"role": "system", "content": "x"}]}, "invalid_request_error", "user message"),
    ({"stream": "yes"}, "invalid_request_error", "stream"),
    ({"model": None}, "invalid_request_error", "model"),
])
def test_unsupported_input_is_refused(live, extra, wanted, word):
    s, oe, c, worker = live
    _, auth = new_key(c)
    r = c.post(CHAT, headers=auth, json=ASK | extra)
    assert code(r) == (400, wanted) and word in r.json()["error"]["message"]
    assert r.json()["error"]["type"] == "invalid_request_error" and records(s)[0]["status"] == 400


def test_bad_json_and_unknown_model(live):
    s, oe, c, worker = live
    _, auth = new_key(c)
    assert code(c.post(CHAT, headers=auth, content=b"{")) == (400, "invalid_request_error")
    for m in (CODEX, "codex/nope", "gemini/x"):
        assert code(c.post(CHAT, headers=auth, json=ASK | {"model": m})) == (400, "model_not_found")


def test_busy_pool_is_429_and_leaves_nothing_queued(live):
    s, oe, c, worker = live
    _, auth = new_key(c)
    w = worker(slots=1)
    c.post("/v1/tasks", headers=ADMIN, json={"prompt": "ordinary order"})
    assert c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": w.wid}).json()["task"]
    before = s.db.one("SELECT COUNT(*) n FROM tasks")["n"]
    t = time.monotonic()
    r = c.post(CHAT, headers=auth, json=ASK)
    assert code(r) == (429, "pool_busy") and int(r.headers["retry-after"]) > 0
    assert 0.5 < time.monotonic() - t < 3
    assert s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == before and not oe.jobs and not w.got


def test_an_ordinary_order_is_dispatched_as_before(live):
    """The entry only looks at the dispatch state: an order is leased the same way with the lane open."""
    s, oe, c, worker = live
    new_key(c)
    w = worker()
    tid = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "job", "adapter": "codex"}).json()["id"]
    assert c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": w.wid}).json()["task"]["id"] == tid


def test_offline_or_used_up_is_503(live):
    s, oe, c, worker = live
    _, auth = new_key(c)
    r = c.post(CHAT, headers=auth, json=ASK)
    assert code(r) == (503, "no_available_route") and "retry-after" in r.headers
    w = worker(script=[{"done": True, "error": "quota"}])
    assert code(c.post(CHAT, headers=auth, json=ASK)) == (503, "no_available_route")
    t = time.monotonic()    # and that executor is not asked again for a while
    assert code(c.post(CHAT, headers=auth, json=ASK)) == (503, "no_available_route") and time.monotonic() - t < 0.5
    assert len(w.got) == 1
    assert [r["status"] for r in records(s)] == [503, 503, 503]


def test_known_quota_is_503_through_the_dispatch_rules(live, monkeypatch):
    s, oe, c, worker = live
    _, auth = new_key(c)
    worker()
    monkeypatch.setattr(s, "blocked_adapters", lambda host: {"codex"})
    assert code(c.post(CHAT, headers=auth, json=ASK)) == (503, "no_available_route")
    r = c.post(CHAT, headers=auth, json=ASK | {"model": "auto"})
    assert r.status_code == 200 and r.json()["model"] == "claude/" + CLAUDE


def test_auto_follows_the_non_coding_policy(live):
    s, oe, c, worker = live
    _, auth = new_key(c)
    worker()
    assert c.post(CHAT, headers=auth, json=ASK | {"model": "auto"}).json()["model"].startswith("codex/")
    assert c.post(CHAT, headers=auth, json=ASK | {"model": "claude/" + CLAUDE}).json()["model"] == "claude/" + CLAUDE


def test_slow_first_piece_is_504_and_the_executor_is_told_to_stop(live, monkeypatch):
    s, oe, c, worker = live
    monkeypatch.setenv("AGENT_RUNTIME_OPENAI_ENTRY_FIRST_TOKEN_SECONDS", "0.4")
    _, auth = new_key(c)
    w = worker(script=[1.0, {"text": "late"}])
    assert code(c.post(CHAT, headers=auth, json=ASK | {"stream": True})) == (504, "first_token_timeout")
    time.sleep(1.0)
    assert len(w.cancelled) == 1 and records(s)[0]["status"] == 504


def test_concurrency_limit_per_key(live):
    s, oe, c, worker = live
    k, auth = new_key(c, concurrency=1)
    _, other = new_key(c)
    assert c.get("/v1/admin/openai-entry", headers=ADMIN).json()["keys"][0]["concurrency"] in (1, 5)
    worker(script=[{"text": "a"}, 0.8, {"done": True, "usage": {"input": 1, "output": 1}}], slots=5)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(c.post, CHAT, headers=auth, json=ASK)
        time.sleep(0.3)
        r = c.post(CHAT, headers=auth, json=ASK)
        assert code(r) == (429, "account_concurrency_limit") and "retry-after" in r.headers
        assert c.post(CHAT, headers=other, json=ASK).status_code == 200
        assert first.result().status_code == 200
    assert c.post(CHAT, headers=auth, json=ASK).status_code == 200      # the place is free again


def test_caller_that_hangs_up_frees_everything(live):
    s, oe, c, worker = live
    _, auth = new_key(c)
    w = worker(script=[{"text": "a"}, 0.5, *[x for _ in range(20) for x in ({"text": "b"}, 0.1)]])
    with c.stream("POST", CHAT, headers=auth, json=ASK | {"stream": True}) as r:
        next(r.iter_lines())
    end = time.monotonic() + 5
    while time.monotonic() < end and not w.cancelled:
        time.sleep(0.05)
    assert w.cancelled and records(s)[0]["status"] == 499 and not oe.jobs and not any(oe.key_load.values())
    assert oe.release_calls.calls.counts() == (0, 0)


def test_dead_poll_is_passed_over(live, monkeypatch):
    s, oe, c, worker = live
    monkeypatch.setattr(oe, "ACK_S", 0.3)
    _, auth = new_key(c)
    dead, good = worker("one", 1), worker("two", 2)
    dead.answer = lambda req: None
    oe.stations[good.wid].used = time.monotonic()       # the dead one is first in line
    r = c.post(CHAT, headers=auth, json=ASK)
    assert r.status_code == 200 and r.headers["x-roan-worker"] == f"{2:d}#" and len(dead.got) == 1


def test_another_worker_cannot_write_into_a_request(live):
    s, oe, c, worker = live
    _, auth = new_key(c)
    worker(script=[2, {"text": "mine"}, {"done": True}])
    with ThreadPoolExecutor(1) as pool:
        f = pool.submit(c.post, CHAT, headers=auth, json=ASK)
        until = time.monotonic() + 10
        while not oe.jobs and time.monotonic() < until:
            time.sleep(0.02)
        rid = next(iter(oe.jobs))
        assert c.post(f"/w/openai/{rid}/events", headers=WORKER,
                      json={"worker_id": "evil:w", "seq": 9, "text": "forged"}).json()["cancel"]
        assert f.result().json()["choices"][0]["message"]["content"] == "mine"


def test_admin_numbers_and_three_day_retention(live):
    s, oe, c, worker = live
    k, _ = new_key(c)
    hour = s.now(-7200)[:13]
    add = lambda i, at, status, first: s.db.run(   # noqa: E731
        "INSERT INTO openai_requests(id,at,key_id,model,status,first_ms,input_tokens,output_tokens,estimated) "
        "VALUES(?,?,?,?,?,?,10,2,0)", i, at, k["id"], "auto", status, first)
    for i, (status, first) in enumerate([(200, 100), (200, 300), (200, 900), (503, None), (400, None), (499, 5)]):
        add(f"r{i}", f"{hour}:1{i}:00.000Z", status, first)
    add("old", s.now(-4 * 86400), 200, 1)
    d = c.get("/v1/admin/openai-entry", headers=ADMIN).json()
    assert d["hours"] == [{"hour": hour + ":00:00.000Z", "requests": 6, "succeeded": 3, "success_rate": 0.75,
                           "first_ms_median": 300, "input_tokens": 60, "output_tokens": 12}]
    assert len(d["requests"]) == 6 and d["requests"][0]["key_name"] == "gw"
    oe.prune(force=True)
    assert not s.db.one("SELECT 1 FROM openai_requests WHERE id='old'") and len(records(s)) == 6


def test_admin_page(live, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import expect, sync_playwright
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        pytest.skip("requires Chromium or Google Chrome")
    s, oe, c, worker = live
    worker(num=2, script=[dict(done=True, error="silent", model_seen=False, max_event_gap_ms=20001)])
    good = worker("two", 3, script=[{"text": "ok"}, {"done": True, "usage": dict(input=7, output=5, reasoning=3)}])
    oe.stations[good.wid].used = time.monotonic()
    s.apply_usage_report("one", {"codex": {"account_type": "api"}})
    s.apply_usage_report("two", {"codex": {"account_type": "api"}})
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)", s.token_hash("oe-ui"),
             s.project(), "admin@example.org", s.now(3600))
    assert c.post("/v1/members", headers=ADMIN, json=dict(email="admin@example.org", role="admin", invite=False,
                                                          projects=["default"])).status_code == 201
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=chrome)
        try:
            ctx = b.new_context(viewport={"width": 1280, "height": 900}, service_workers="block")
            ctx.add_cookies([{"name": s.SESSION_COOKIE, "value": "oe-ui", "url": str(c.base_url)}])
            tab, errors = ctx.new_page(), []
            tab.on("pageerror", lambda e: errors.append(str(e)))
            tab.goto(str(c.base_url) + "/admin#apientry")
            expect(tab.locator("#aeKeys")).to_contain_text("暂无模型调用密钥", timeout=20000)
            tab.click("#aeOpenKey")
            tab.fill("#aeName", "gateway")
            tab.fill("#aeLimit", "2")
            tab.click("#aeCreate")
            token = tab.locator("#aeNew code").inner_text()
            expect(tab.locator("#aeKeys")).to_contain_text("gateway")
            end = time.monotonic() + 5
            while time.monotonic() < end and not oe.model_ids():
                time.sleep(0.05)
            assert c.post(CHAT, headers={"Authorization": "Bearer " + token}, json=ASK).status_code == 200
            tab.click("#aeRefresh")
            expect(tab.locator("#aeRequests")).to_contain_text("codex/" + CODEX)
            expect(tab.locator("#aeRequests")).to_contain_text(f"{2:d}# 无响应，已换 {3:d}#")
            expect(tab.locator("#aeRequests")).not_to_contain_text("最长事件间隔")
            expect(tab.locator("#aeRequests")).to_contain_text("推理 Token 3")
            expect(tab.locator("#aeRequests")).to_contain_text("正文 Token 2")
            expect(tab.locator("#aeHours")).to_contain_text("100.0%")
            import os
            if shots := os.environ.get("OPENAI_ENTRY_SHOTS"):
                tab.evaluate("document.querySelector('#aeNew').hidden = true; for (const i of ['who','memberName']) {"
                             "const e = document.getElementById(i); if (e) e.textContent = ''; }")
                tab.screenshot(path=shots + "/api-entry.png")
            tab.fill("#aeMapName", "up-model")
            targets = tab.locator("#aeMapTarget option").all_inner_texts()       # this site's own models, nothing to type
            assert "codex/" + CODEX in targets and "auto" not in targets and "gpt-5.2" not in tab.locator("#aeMapForm").inner_html()
            tab.select_option("#aeMapTarget", "codex/" + CODEX)
            tab.click("#aeMapForm button")
            expect(tab.locator("#aeMaps")).to_contain_text("up-model")
            assert oe.mappings()[0]["target"] == "codex/" + CODEX
            tab.locator("#aeMaps button", has_text="删除").click()
            expect(tab.locator("#aeMaps")).to_contain_text("暂无模型映射")
            tab.click("#aeKeys button")
            expect(tab.locator("#aeKeys")).to_contain_text("已停用")
            assert c.post(CHAT, headers={"Authorization": "Bearer " + token}, json=ASK).status_code == 401
            tab.click('#menu [data-v="storage"]')
            assert tab.locator("#aeNew").inner_text() == "" and not errors
        finally:
            b.close()


def test_final_snapshot_preserves_measured_cache(live):
    s, _, c, worker = live
    _, auth = new_key(c)
    worker(script=[dict(text="Hi", usage=dict(input=800, output=2, cache_read=230)),
                   dict(done=True, usage=dict(input=800, output=4))])
    assert c.post(CHAT, headers=auth, json=ASK).is_success
    row, = s.db.all("SELECT requests,input_tokens,cache_read,output_tokens FROM openai_usage_daily")
    assert row == dict(requests=1, input_tokens=570, cache_read=230, output_tokens=4)
