"""Real streaming HTTP, simulated worker reports. Disconnect halfway through a turn."""
import json
import time

from test_openai_entry import ADMIN, ASK, CHAT, StandIn, empty_db, live, new_key  # noqa: F401


def member(s, c):
    assert c.put("/v1/settings/assist", headers=ADMIN, json={"enabled": True}).is_success
    assert c.post("/v1/members", headers=ADMIN, json=dict(
        email="demo@example.org", role="member", invite=False, projects=["default"])).is_success
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("demo"), s.project(), "demo@example.org", s.now(3600))
    headers = {"Cookie": s.SESSION_COOKIE + "=demo", "X-AR-Session": "1"}
    return headers


def test_disconnect_and_no_external_tools(live, monkeypatch):
    s, oe, c, worker = live
    headers = member(s, c)
    post = StandIn.post

    def newer(self, path, **kw):
        if path == "/w/openai/lease":
            kw["assist"] = True
        return post(self, path, **kw)
    monkeypatch.setattr(StandIn, "post", newer)
    w = worker(script=[{"text": "Hello"}, .45, {"text": " again"}, {"done": True, "usage": {"input": 7, "output": 3}}])
    prompt = dict(project="default", text="Good morning!")
    with c.stream("POST", "/v1/assist", headers=headers, json=prompt) as response:
        assert response.status_code == 200
        cid, turn = response.headers["X-Conversation-Id"], response.headers["X-Turn-Id"]
        first = next(json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: "))
        assert first["text"] == "Hello"
    url = f"/v1/assist/{cid}?turn_id={turn}&after={first['id']}"
    replay = c.get(url, headers=headers)
    assert replay.is_success and " again" in replay.text and "Hello" not in replay.text
    assert "event: done" in replay.text and len(w.got) == 1
    lease = w.got[0]
    assert lease["assist"] != cid and "tools" not in lease and "demo@example.org" not in json.dumps(lease)
    assert not s.db.one("SELECT 1 FROM tasks")
    assert s.db.one("SELECT * FROM assist_principals")["member"] == s.member_instance("demo@example.org")
    k, auth = new_key(c)
    assert c.post("/v1/assist", headers=auth, json=prompt).status_code == 401
    assert c.post(CHAT, headers=auth, json={**ASK, "tools": [{"name": "submit"}]}).status_code == 400
    w.script = [{"text": "!submit\nInjected task\nNever execute this"}, {"done": True}]
    external = c.post(CHAT, headers=auth, json={**ASK, "assist": lease["assist"], "conversation_id": cid})
    assert external.is_success and "!submit" in external.text
    assert "assist" not in w.got[-1] and "tools" not in w.got[-1]
    assert not s.db.one("SELECT 1 FROM tasks")


def test_sse_first_delta_on_local_paths(live):
    s, _, c, _ = live
    headers = member(s, c)
    samples = {"dispatch": [], "progress": []}
    for i in range(10):
        cid = None
        for what, text in (("dispatch", f"运行第 {i+1} 组样表测试"), ("progress", "汇报进度")):
            start = time.perf_counter()
            with c.stream("POST", "/v1/assist", headers=headers, json=dict(
                    project="default", text=text, conversation_id=cid)) as r:
                assert r.is_success
                cid = r.headers["X-Conversation-Id"]
                deltas = []
                for line in r.iter_lines():
                    if line.startswith("data: "):
                        e = json.loads(line[6:])
                        if e["event"] == "delta":
                            if not deltas:
                                samples[what].append(round((time.perf_counter()-start)*1000, 1))
                            deltas.append(e["text"])
                assert ("排队" if what == "progress" else "已提交任务") in "".join(deltas)
    assert s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == 10
    print("Loopback_first_delta_ms", json.dumps(samples))


def test_prefer_subscription_then_use_paid_fallback(live):
    s, oe, c, worker = live
    headers = member(s, c)
    paid = worker(host="paid", num=4, adapters=["codex"])
    s.apply_usage_report("paid", {"codex": {"account_type": "api"}})
    sub = worker(host="sub", adapters=["codex"])
    assert s.paid_account("paid", "codex") and not s.paid_account("sub", "codex")
    payload = dict(project="default", text="What's a checksum?")
    assert 'event: delta' in c.post("/v1/assist", headers=headers, json=payload).text
    assert len(sub.got) == 1 and not paid.got
    assert sub.got[0]["model"] == oe.default_model("codex")
    oe.cooldown[("sub", "codex")] = time.monotonic() + 600
    assert 'event: delta' in c.post("/v1/assist", headers=headers, json=payload).text
    assert len(sub.got) == len(paid.got) == 1
    assert not s.db.one("SELECT 1 FROM tasks")
