"""CAP-VIEW: REST /v1/workers and MCP list_workers show the capacity a worker can really take.

- a worker that follows server slots (feature "slots") reports max_concurrency = its effective slot_total;
  the workers row keeps the registered value, and an older worker keeps its own max_concurrency (never inflated)
- every worker view carries, at the top level: executor_capacity (per executor total / running / free /
  available = how many new orders it can really take), slot_free, slot_available, heavy_running, heavy_limit
  (read from host_heavy_running / host_heavy_limit) and a short capacity_summary
- quota pause (blocked executor), offline, revoked, maintenance, lease pause, global drain and no access to a
  private machine never show free slots as available; existing permission and privacy filters stay in place
- several worker processes on one machine share its slots and heavy count (never counted twice)
- isolated in-process FastAPI TestClient, throwaway SQLite, synthetic data only
"""
import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from sources_util import subscriptions_first  # noqa: F401

ADMIN_TOKEN = "admin-cap-view"
WORKER_TOKEN = "worker-cap-view"
ADMIN = {"Authorization": "Bearer " + ADMIN_TOKEN}


@pytest.fixture(scope="module")
def server_client(tmp_path_factory):
    """One lifespan for the module (the MCP session manager runs once per process), with a throwaway DB."""
    tmp = tmp_path_factory.mktemp("capview")
    mp = pytest.MonkeyPatch()
    mp.setenv("AGENT_RUNTIME_API_KEY", ADMIN_TOKEN)
    mp.setenv("AGENT_RUNTIME_WORKER_TOKEN", WORKER_TOKEN)
    mp.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    mp.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp / "none"))
    mp.setenv("AGENT_RUNTIME_DB", str(tmp / "boot.db"))
    from server import app as s
    with TestClient(s.app, headers=ADMIN) as c:
        yield s, c
    mp.undo()


@pytest.fixture
def rt(tmp_path, monkeypatch, server_client):
    s, c = server_client
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", ADMIN_TOKEN)
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", WORKER_TOKEN)
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "db"))
    old = s.db
    s.db = s.DB(str(tmp_path / "db"))
    yield s, c
    s.db.conn.close()
    s.db = old


def register(c, host, name="w", adapters=("claude_code", "codex"), maxc=2, features=("slots",)):
    code = c.post("/v1/enroll", headers=ADMIN, json={}).json()["code"]
    tok = c.post("/w/enroll", json={"code": code, "name": name, "host": host}).json()["worker_token"]
    h = {"Authorization": "Bearer " + tok}
    r = c.post("/w/register", headers=h, json={"name": name, "host": host, "adapters": list(adapters),
                                              "max_concurrency": maxc, "features": list(features)})
    assert r.status_code == 200, r.text
    return r.json()["worker_id"], h


def submit(c, **kw):
    r = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "job", **kw})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def lease(c, w):
    r = c.post("/w/lease?wait=0", headers=w[1], json={"worker_id": w[0]})
    assert r.status_code == 200, r.text
    return r.json()["task"]


def workers(c, headers=None):
    r = c.get("/v1/workers", headers=headers or ADMIN)
    assert r.status_code == 200, r.text
    return {w["id"]: w for w in r.json()["workers"]}


def one(c, headers=None, **kw):
    ws = workers(c, headers)
    return next(w for w in ws.values() if w["host"] == kw.get("host", "a"))


def mcp(c, token, name, **args):
    r = c.post("/mcp", headers={"Authorization": "Bearer " + token, "Host": "127.0.0.1:8787",
                                 "Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
               json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert not res.get("isError"), res
    return res.get("structuredContent") or json.loads(res["content"][0]["text"])


def cap(w, adapter):
    return next(e for e in w["executor_capacity"] if e["adapter"] == adapter)


def test_slot_worker_max_concurrency_and_per_executor_capacity(rt):
    s, c = rt
    wid, _ = register(c, "a", adapters=("claude_code", "codex"), maxc=2)
    w = one(c, host="a")
    # default 5 slots per executor x 2 = 10; the view says what really applies, the row keeps the old number
    assert w["slot_aware"] is True and w["slot_total"] == 10
    assert w["max_concurrency"] == 10
    assert s.db.one("SELECT max_concurrency FROM workers WHERE id=?", wid)["max_concurrency"] == 2
    assert [(e["adapter"], e["name"], e["total"], e["running"], e["free"], e["available"])
            for e in w["executor_capacity"]] == [("claude_code", "Claude", 5, 0, 5, 5), ("codex", "Codex", 5, 0, 5, 5)]
    assert w["slot_free"] == 10 and w["slot_available"] == 10
    assert w["heavy_running"] == 0 and w["heavy_limit"] == 3
    assert w["capacity_summary"] == "Claude 空闲 5/5 · 可用 · Codex 空闲 5/5 · 可用 · 轻任务 0 · 高负载任务 0/3"
    # manual slot limits change the view and max_concurrency, never the workers row
    assert c.put("/v1/slots/a/claude_code", headers=ADMIN, json={"slots": 3}).status_code == 200
    assert c.put("/v1/slots/a/codex", headers=ADMIN, json={"slots": 2}).status_code == 200
    w = one(c, host="a")
    assert w["slot_total"] == 5 and w["max_concurrency"] == 5
    assert (cap(w, "claude_code")["total"], cap(w, "codex")["total"]) == (3, 2)
    assert w["capacity_summary"] == "Claude 空闲 3/3 · 可用 · Codex 空闲 2/2 · 可用 · 轻任务 0 · 高负载任务 0/3"
    assert s.db.one("SELECT max_concurrency FROM workers WHERE id=?", wid)["max_concurrency"] == 2


def test_busy_full_multiple_executors_and_heavy_limit(rt):
    s, c = rt
    wa = register(c, "a", adapters=("claude_code", "codex"), maxc=2)
    c.put("/v1/slots/a/claude_code", headers=ADMIN, json={"slots": 3})
    c.put("/v1/slots/a/codex", headers=ADMIN, json={"slots": 2})
    # two claude orders, one of them heavy; one codex order
    t1 = submit(c, pin_worker=wa[0], adapter="claude_code", resource_class="heavy")
    t2 = submit(c, pin_worker=wa[0], adapter="claude_code")
    t3 = submit(c, pin_worker=wa[0], adapter="codex")
    assert lease(c, wa)["id"] == t1 and lease(c, wa)["id"] == t2 and lease(c, wa)["id"] == t3
    w = one(c, host="a")
    assert (cap(w, "claude_code")["running"], cap(w, "claude_code")["free"], cap(w, "claude_code")["available"]) == (2, 1, 1)
    assert (cap(w, "codex")["running"], cap(w, "codex")["free"], cap(w, "codex")["available"]) == (1, 1, 1)
    assert w["slot_free"] == 2 and w["slot_available"] == 2
    assert w["heavy_running"] == 1 and w["heavy_limit"] == 3
    assert w["capacity_summary"] == "Claude 空闲 1/3 · 可用 · Codex 空闲 1/2 · 可用 · 轻任务 2 · 高负载任务 1/3"
    # manual heavy limit on the machine -> full -> "已用"; slots untouched by it
    r = c.put("/v1/machines/a/heavy-limit", headers=ADMIN, json={"heavy_limit": 1})
    assert r.status_code == 200 and r.json()["heavy_limit"] == 1
    w = one(c, host="a")
    assert w["heavy_running"] == 1 and w["heavy_limit"] == 1
    assert w["capacity_summary"].endswith("高负载任务 1/1 名额已满")
    # fill every slot -> available 0 and no "空闲" in the summary
    t4 = submit(c, pin_worker=wa[0], adapter="claude_code")
    t5 = submit(c, pin_worker=wa[0], adapter="codex")
    assert lease(c, wa)["id"] == t4 and lease(c, wa)["id"] == t5
    w = one(c, host="a")
    assert w["slot_free"] == 0 and w["slot_available"] == 0
    assert all(e["free"] == 0 and e["available"] == 0 for e in w["executor_capacity"])
    assert "Claude 空闲" not in w["capacity_summary"] and "Codex 空闲" not in w["capacity_summary"]
    assert "Claude 已满（余位 0/3）" in w["capacity_summary"] and "Codex 已满（余位 0/2）" in w["capacity_summary"]


def test_quota_pause_does_not_show_free_slots_as_available(rt):
    s, c = rt
    register(c, "a", adapters=("claude_code", "codex"), maxc=2)
    r = c.put("/v1/usage/a/claude_code", headers=ADMIN, json={"manual_pct": 1})
    assert r.status_code == 200, r.text
    w = one(c, host="a")
    e = cap(w, "claude_code")
    assert (e["total"], e["running"], e["free"], e["available"]) == (5, 0, 5, 0)
    assert e["reason"] == "blocked"
    # the other executor still takes orders
    assert cap(w, "codex")["available"] == 5
    assert w["slot_free"] == 10 and w["slot_available"] == 5
    assert "Claude 空闲" not in w["capacity_summary"] and "Claude 额度已用完，恢复时间未知（余位 5/5）" in w["capacity_summary"]
    assert "Codex 空闲 5/5" in w["capacity_summary"]
    # clear the pause -> free slots are available again
    r = c.put("/v1/usage/a/claude_code", headers=ADMIN, json={"manual_pct": None, "manual_credits": None})
    assert r.status_code == 200, r.text
    w = one(c, host="a")
    assert cap(w, "claude_code")["available"] == 5 and "Claude 空闲 5/5" in w["capacity_summary"]


def test_offline_revoked_maintenance_and_paused_take_no_new_orders(rt):
    s, c = rt
    wid, _ = register(c, "a", adapters=("claude_code",), maxc=2)
    # offline: heartbeat too old
    s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id=?", s.now(-7200), wid)
    w = one(c, host="a")
    assert w["status"] == "offline" and w["slot_free"] == 5 and w["slot_available"] == 0
    assert w["executor_capacity"][0]["available"] == 0 and w["executor_capacity"][0]["reason"] == "offline"
    assert "空闲" not in w["capacity_summary"]
    # back online, maintenance on
    s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id=?", s.now(0), wid)
    assert c.put(f"/v1/workers/{wid}/maintenance", headers=ADMIN, json={"on": True}).status_code == 200
    w = one(c, host="a")
    assert w["maintenance"] is True and w["executor_capacity"][0]["available"] == 0
    assert w["executor_capacity"][0]["reason"] == "maintenance" and "空闲" not in w["capacity_summary"]
    group = next(g for g in c.get("/v1/slots").json()["machines"][0]["groups"] if g["installed"])
    assert group["available"] == 0 and group["status_label"] == "维护中"
    assert c.put(f"/v1/workers/{wid}/maintenance", headers=ADMIN, json={"on": False}).status_code == 200
    assert one(c, host="a")["slot_available"] == 5
    # lease-paused machine
    s.db.run("INSERT INTO machine_leases(host, paused_at) VALUES(?,?) ON CONFLICT(host) DO UPDATE SET paused_at=excluded.paused_at",
             "a", s.now(0))
    w = one(c, host="a")
    assert w["executor_capacity"][0]["available"] == 0 and w["executor_capacity"][0]["reason"] == "paused"
    assert "空闲" not in w["capacity_summary"]
    s.db.run("UPDATE machine_leases SET paused_at=NULL WHERE host=?", "a")
    assert one(c, host="a")["slot_available"] == 5
    # global drain (cutover): workers keep polling, no new order
    assert c.put("/v1/drain", headers=ADMIN, json={"on": True}).status_code == 200
    w = one(c, host="a")
    assert w["executor_capacity"][0]["available"] == 0 and w["executor_capacity"][0]["reason"] == "draining"
    assert c.put("/v1/drain", headers=ADMIN, json={"on": False}).status_code == 200
    # revoked worker: status revoked, no free slots shown as available
    assert c.post(f"/v1/workers/{wid}/revoke", headers=ADMIN).status_code == 200
    w = one(c, host="a")
    assert w["status"] == "revoked" and w["executor_capacity"][0]["available"] == 0
    assert w["executor_capacity"][0]["reason"] == "revoked" and "空闲" not in w["capacity_summary"]


def test_old_worker_keeps_its_real_limit_without_inflation(rt):
    s, c = rt
    wid, h = register(c, "old", adapters=("claude_code",), maxc=2, features=("attachments", "prep"))
    # server slots say 0 and default is 5: an older worker follows neither, only its own max_concurrency (2)
    c.put("/v1/slots/old/claude_code", headers=ADMIN, json={"slots": 0})
    w = one(c, host="old")
    assert w["slot_aware"] is False and w["max_concurrency"] == 2
    e = cap(w, "claude_code")
    assert (e["total"], e["running"], e["free"], e["available"]) == (2, 0, 2, 2)
    assert w["slot_free"] == 2 and w["slot_available"] == 2
    # it really runs with max_concurrency even though the server slots are 0
    t1 = submit(c, pin_worker=wid, adapter="claude_code")
    t2 = submit(c, pin_worker=wid, adapter="claude_code")
    t3 = submit(c, pin_worker=wid, adapter="claude_code")
    assert lease(c, (wid, h))["id"] == t1 and lease(c, (wid, h))["id"] == t2 and lease(c, (wid, h)) is None
    w = one(c, host="old")
    assert (cap(w, "claude_code")["running"], cap(w, "claude_code")["free"], cap(w, "claude_code")["available"]) == (2, 0, 0)
    assert w["max_concurrency"] == 2 and w["slot_total"] == 0       # old fields stay; new view is not inflated
    assert w["slot_available"] == 0 and w["capacity_summary"] == "Claude 已满（余位 0/2） · 轻任务 2 · 高负载任务 0/3"
    assert s.db.one("SELECT max_concurrency FROM workers WHERE id=?", wid)["max_concurrency"] == 2
    # older worker with two executors: the shared cap is never doubled at the top level
    register(c, "old2", name="w2", adapters=("claude_code", "codex"), maxc=2, features=())
    w = one(c, host="old2")
    assert w["max_concurrency"] == 2 and w["slot_available"] == 2 and w["slot_free"] == 2
    assert all(e["total"] == 2 and e["available"] <= 2 for e in w["executor_capacity"])
    assert s.db.one("SELECT max_concurrency FROM workers WHERE id=?", "old2:w2")["max_concurrency"] == 2


def test_same_machine_multiple_workers_not_counted_twice(rt):
    s, c = rt
    w1, h1 = register(c, "shared", name="w1", adapters=("claude_code",), maxc=2)
    w2, h2 = register(c, "shared", name="w2", adapters=("claude_code",), maxc=99)
    ws = workers(c)
    a, b = ws[w1], ws[w2]
    for w in (a, b):
        assert w["slot_aware"] is True
        assert w["slot_total"] == 5 and w["max_concurrency"] == 5       # one machine's slots, not 10 / not 99
        assert [(e["total"], e["free"], e["available"]) for e in w["executor_capacity"]] == [(5, 5, 5)]
        assert w["heavy_running"] == 0 and w["heavy_limit"] == 3
    t1 = submit(c, pin_worker=w1, adapter="claude_code", resource_class="heavy")
    assert lease(c, (w1, h1))["id"] == t1
    ws = workers(c)
    for w in (ws[w1], ws[w2]):
        e = cap(w, "claude_code")
        assert (e["running"], e["free"], e["available"]) == (1, 4, 4)
        assert w["heavy_running"] == 1 and w["heavy_limit"] == 3
    # a manual slot change on the machine is seen by both, never summed
    c.put("/v1/slots/shared/claude_code", headers=ADMIN, json={"slots": 3})
    ws = workers(c)
    assert ws[w1]["max_concurrency"] == 3 and ws[w2]["max_concurrency"] == 3
    assert ws[w1]["slot_total"] == 3 and ws[w2]["slot_total"] == 3
    assert s.db.one("SELECT max_concurrency FROM workers WHERE id=?", w1)["max_concurrency"] == 2
    assert s.db.one("SELECT max_concurrency FROM workers WHERE id=?", w2)["max_concurrency"] == 99


def test_private_machine_permissions_and_rest_mcp(rt):
    s, c = rt
    wid, _ = register(c, "priv", adapters=("claude_code",), maxc=2)
    # a project client key with no owner: not a member of the private machine
    key = c.post("/v1/clients", headers=ADMIN, json={"name": "bot", "kind": "submitter", "client": "program"}).json()["key"]
    ck = {"Authorization": "Bearer " + key}
    # public first: REST and MCP agree
    rest = one(c, headers=ADMIN, host="priv")
    via_mcp = {w["id"]: w for w in mcp(c, ADMIN_TOKEN, "list_workers")["workers"]}[wid]
    for k in ("max_concurrency", "slot_total", "slot_free", "slot_available", "heavy_running", "heavy_limit",
              "capacity_summary", "executor_capacity"):
        assert via_mcp[k] == rest[k], k
    assert one(c, headers=ck, host="priv")["slot_available"] == 5
    mcp_client = {w["id"]: w for w in mcp(c, key, "list_workers")["workers"]}[wid]
    assert mcp_client["slot_available"] == 5 and mcp_client["max_concurrency"] == 5
    # private to admin-key only: admin may use it, the client key has no access and sees 0 available
    r = c.put("/v1/machines/priv/pool", headers=ADMIN, json={"state": "private"})
    assert r.status_code == 200, r.text
    w_admin = one(c, headers=ADMIN, host="priv")
    w_client = one(c, headers=ck, host="priv")
    m_client = {w["id"]: w for w in mcp(c, key, "list_workers")["workers"]}[wid]
    assert w_admin["slot_free"] == 5 and w_admin["slot_available"] == 5
    for w in (w_client, m_client):
        assert w["executor_capacity"][0]["free"] == 5 and w["executor_capacity"][0]["available"] == 0
        assert w["executor_capacity"][0]["reason"] == "no_access"
        assert w["slot_available"] == 0 and "空闲" not in w["capacity_summary"]
    # pool offline: nobody, admin included, sees free slots as available
    assert c.put("/v1/machines/priv/pool", headers=ADMIN, json={"state": "offline"}).status_code == 200
    w = one(c, headers=ADMIN, host="priv")
    assert w["executor_capacity"][0]["available"] == 0 and w["slot_available"] == 0
    assert "空闲" not in w["capacity_summary"]


def test_project_owner_privacy_filter_kept(rt):
    s, c = rt
    register(c, "a", adapters=("claude_code", "codex"), maxc=2)
    email = "owner@example.org"
    r = c.post("/v1/members", headers=ADMIN, json={"email": email, "role": "owner", "invite": False, "projects": ["default"]})
    assert r.status_code == 201, r.text
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("owner-session"), s.project(), email, s.now(3600))
    oc = TestClient(s.app, headers={"Cookie": s.SESSION_COOKIE + "=owner-session", "X-AR-Session": "1"})
    ws = oc.get("/v1/workers").json()["workers"]
    assert len(ws) == 1
    w = ws[0]
    for k in ("max_concurrency", "executor_capacity", "slot_free", "slot_available", "heavy_running", "heavy_limit",
              "capacity_summary"):
        assert k in w, k
    assert w["max_concurrency"] == 10 and w["slot_available"] == 10
    assert w["capacity_summary"] == "Claude 空闲 5/5 · 可用 · Codex 空闲 5/5 · 可用 · 轻任务 0 · 高负载任务 0/3"
    blob = str(ws)
    for word in ("token", "account_raw", "base_host", "platform", "note", "code_sha", "version", "quota", "auto", "manual",
                 "owner_email", "maintenance_by", "repo_denials", "onboard"):
        assert word not in blob, word
    # a member with no project still sees no workers at all
    email2 = "nobody@example.org"
    assert c.post("/v1/members", headers=ADMIN, json={"email": email2, "role": "member", "invite": False, "projects": []}).status_code == 201
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("none-session"), s.project(), email2, s.now(3600))
    nc = TestClient(s.app, headers={"Cookie": s.SESSION_COOKIE + "=none-session", "X-AR-Session": "1"})
    assert nc.get("/v1/workers").json() == {"workers": []}
    # owner named in the private machine's members may use it; admin key (not named) sees 0 available
    assert c.put("/v1/machines/a/pool", headers=ADMIN, json={"state": "private", "members": [email]}).status_code == 200
    w_owner = oc.get("/v1/workers").json()["workers"][0]
    w_admin = one(c, headers=ADMIN, host="a")
    assert w_owner["slot_available"] == 10 and w_admin["slot_available"] == 0
    oc.close()
    nc.close()


@pytest.mark.parametrize("via", ["rest", "mcp"])
def test_e62e_submit_through_lease(rt, via):
    s, c = rt
    worker = register(c, "a", adapters=("codex",))
    s.op_set_heavy_limit(1)
    key = c.post("/v1/clients", json={"name": "synthetic"}).json()["key"]

    def send(prompt, **fields):
        body = dict(prompt=prompt, pin_worker=worker[0], adapter="codex", **fields)
        if via == "mcp":
            return mcp(c, key, "submit_task", **body)
        r = c.post("/v1/tasks", json=body, headers={"Authorization": "Bearer " + key})
        assert r.status_code == 201
        return r.json()

    def take(t, level, source):
        got = lease(c, worker)
        assert got["id"] == t["id"]
        for item in (got, t):
            assert (item["resource_class"], item["resource_class_from"]) == (level, source)

    take(send("只读核对发布迁移记录", resource_class="heavy"), "heavy", "explicit")
    for prompt in ("跑全量测试", "执行构建", "打盒子包", "生成视频", "完整克隆仓库"):
        # Exercise worker slots even for video prompts (normally sent to a media provider).
        t = send(prompt, task_type="other")
        assert (t["resource_class"], t["resource_class_from"]) == ("heavy", "keyword")
        assert t["queue_reason"] == "heavy_cap_full"
    take(send("跑全量测试", resource_class="light"), "light", "explicit")
    take(send("只读查看构建日志和发布迁移状态", title="生成视频、执行构建"), "light", "default")
    take(send("发布和迁移"), "light", "default")
    assert lease(c, worker) is None
    assert c.put("/v1/slots/a/codex", json={"slots": 4}).is_success
    wait = s.waiting_reason(s.get_task(t["id"]), s.online_executors())
    assert wait["reason"] == "heavy_limit" and "高负载任务名额已满" in wait["wait_reason_text"]
    slots = c.get("/v1/slots").json()
    assert {g["queue_reason"] for g in slots["queue_reasons"]} == {"heavy_cap_full"}
    for row in (slots["machines"][0], one(c), mcp(c, key, "list_workers")["workers"][0]):
        assert (row["light_running"], row["heavy_running"]) == (3, 1)


@pytest.mark.parametrize("role", ["member", "owner"])
def test_3a2d_effective_status_for_restricted_views(rt, role):
    s, c = rt
    worker = register(c, "a")
    for level in ("heavy", "light", "light"):
        tid = submit(c, pin_worker=worker[0], adapter="codex", resource_class=level)
        assert lease(c, worker)["id"] == tid
    email = role + "@example.org"
    assert c.post("/v1/members", json=dict(email=email, role=role, invite=False, projects=["default"])).is_success
    s.apply_usage_report("a", {"claude_code": {"health": "ok"}})      # it worked here, then lost its login
    s.apply_usage_report("a", {"codex": {"health": "ok"}, "claude_code": {"health": "auth"}})
    until = s.now(7200)
    s.db.run("""UPDATE adapter_usage SET quota_until=?,quota_confirmed_until=?,account_raw='hidden-fixture'
                WHERE host='a' AND adapter='codex'""", until, until)
    admin = one(c)
    assert cap(admin, "codex")["quota_recovery_at"] == until
    assert admin["no_usable_executor"] and admin["slot_available"] == 0
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(email), s.project(), email, s.now(3600))
    with closing(TestClient(s.app, headers={"Cookie": s.SESSION_COOKIE + "=" + email, "X-AR-Session": "1"})) as web:
        _, key = s.issue_client_key("fixture", "submitter", "program", None, email,
                                    project="default", owner_email=email)
        auth = {"Authorization": "Bearer " + key}
        views = [one(web, headers={"X-AR-Session": "1"}), one(c, headers=auth),
                 mcp(c, key, "list_workers")["workers"][0]]
        group = next(g for g in web.get("/v1/slots").json()["machines"][0]["groups"] if g["adapter"] == "codex")
        assert group["status_label"] == "额度已用完" and not group["usable"]
        for w in views:
            assert w["capacity_summary"] == admin["capacity_summary"]
            assert (w["light_running"], w["heavy_running"]) == (2, 1)
            assert cap(w, "codex")["free"] == 2 and cap(w, "codex")["available"] == 0
            assert cap(w, "codex")["recovery_label"] == group["recovery_label"]
            assert until[:16].replace("T", " ") in w["capacity_summary"]
            assert "可用" not in w["capacity_summary"] and "认证失败" in w["capacity_summary"]
            assert all(not u["usable"] and u["health_label"] != "可用" for u in w["usage"])
            for private in ("hidden-fixture", "account_raw", "base_host", "health_reason", "quota_recovery_at",
                            "manual_pct", "owner_email", "token", until):
                assert private not in str(w)
    s.db.run("UPDATE adapter_usage SET quota_confirmed_until=NULL WHERE host='a'")
    assert "恢复时间未知" in one(c)["capacity_summary"]
    s.apply_usage_report("a", {"codex": {"health": "quota"}})
    past = s.now(-300)
    s.db.run("UPDATE adapter_usage SET quota_until=?, quota_confirmed_until=? WHERE adapter='codex'", past, past)
    assert cap(one(c), "codex")["recovery_label"] == "恢复时间未知"


def test_startup_admission_card_and_recovery(rt, subscriptions_first):
    s, c = rt
    a = register(c, "a")
    s.set_machine("a", {"num": 1})
    message = f"{1:d}# Codex 启动无响应，暂停接收任务"

    def beat(**item):
        assert c.post("/w/heartbeat", headers=a[1], json={"worker_id": a[0], "usage": {"codex": item}}).is_success

    stamp = s.now()
    beat(health="timeout", probed_at=stamp)
    beat(health="timeout", probed_at=stamp)  # replay, not an independent timeout
    assert one(c)["slot_available"] == 10
    beat(health="error")
    beat(health="timeout")
    assert not s.blocked_adapters("a")
    beat(health="timeout")
    assert s.blocked_adapters("a") == {"codex"} and not s.blocked_adapters("b")
    beat(health="error")
    for w in (one(c), mcp(c, ADMIN_TOKEN, "list_workers")["workers"][0]):
        assert w["startup_warnings"] == [message]
        assert w["slot_free"] == 10 and w["slot_available"] == 5
        assert cap(w, "codex")["available"] == 0 and cap(w, "claude_code")["available"] == 5
        assert "启动无响应，暂停接收任务" in w["capacity_summary"] and "额度已用完" not in w["capacity_summary"]
    slots = c.get("/v1/slots", headers=ADMIN).json()["machines"][0]["groups"]
    assert next(g for g in slots if g["adapter"] == "codex")["available"] == 0
    tid = submit(c, adapter="codex", pin_worker=a[0], source="admin")
    named = submit(c, adapter="codex", pin_worker=a[0])
    other = submit(c, adapter="claude_code")
    for want in ([named, other] if subscriptions_first else [other]):
        got = lease(c, a)
        assert (got["id"], got["adapter"]) == (want, "claude_code")
    assert lease(c, a) is None
    task = c.get("/v1/tasks/" + tid, headers=ADMIN).json()
    assert task["queue_reason_text"] == message
    row = next(t for t in c.get("/v1/tasks", headers=ADMIN).json()["tasks"] if t["id"] == tid)
    assert row["wait_reason_text"] == message and row["executor_fault"] == "adapter_startup_timeout"
    # Completing an older task does not prove the next launch can succeed.
    s.db.run("UPDATE adapter_usage SET task_ok_at=?, health_at=? WHERE host='a'", s.now(), s.now(-7200))
    assert lease(c, a) is None
    beat(health="ok")
    assert one(c)["slot_available"] == (8 if subscriptions_first else 9)
    for want in ([tid] if subscriptions_first else [tid, named]):
        got = lease(c, a)
        assert (got["id"], got["adapter"]) == (want, "codex")


def test_worker_exclusion_and_bundled_timeout(rt, subscriptions_first):
    from worker.main import lease_payload
    s, c = rt
    a = register(c, "a")
    tid = submit(c, adapter="codex", source="admin")
    named = submit(c, adapter="codex")
    other = submit(c, adapter="claude_code")
    payload = lease_payload(a[0], {"codex"})
    # A local exclusion still works if the health heartbeat hasn't reached the server.
    for want in ([named, other] if subscriptions_first else [other]):
        got = c.post("/w/lease?wait=0", headers=a[1], json=payload).json()["task"]
        assert (got["id"], got["adapter"]) == (want, "claude_code")
    assert c.post("/w/lease?wait=0", headers=a[1], json=payload).json()["task"] is None
    for _ in range(2):
        s.apply_usage_report("a", {"codex": dict(health="timeout", resource_pressure=True)})
    assert not s.blocked_adapters("a")
    s.apply_usage_report("a", {"codex": dict(health="timeout", timeout_streak=2)})
    assert lease(c, a) is None
    s.apply_usage_report("a", {"codex": dict(health="ok")})
    for want in ([tid] if subscriptions_first else [tid, named]):
        got = lease(c, a)
        assert (got["id"], got["adapter"]) == (want, "codex")


def test_disk_warning_read_only_and_recovery(rt):
    s, c = rt
    a = register(c, "a")

    def beat(os, volume):
        machine = dict(os=os, read_volume=volume)
        assert c.post("/w/heartbeat", headers=a[1], json=dict(worker_id=a[0], machine=machine)).is_success
        return one(c)["machine"].get("read_warning")

    assert beat("macos", "ExtData") == "外接盘无响应：ExtData。请在本机确认可移除宗卷的访问授权。"
    assert one(c)["slot_available"] == 10
    assert beat("linux", "ExtData") == "外接盘无响应：ExtData"
    assert beat("linux", "") is None
    assert beat("macos", "/Volumes/ExtData/private") is None
    html = c.get("/admin").text
    assert "w.machine.read_warning" in html and "w.startup_warnings" in html


@pytest.mark.parametrize("total,each", [(7686, 4), (8192, 4), (16384, 5)])
def test_first_linux_install_uses_memory_budget_once(rt, total, each):
    s, c = rt
    host = "cloud-" + "d" * 32
    body = {"host": host, "name": "aws", "version": "install-check", "adapters": ["claude_code", "codex"],
            "machine": {"name": "ubuntu", "model": "AWS 云主机 · t3.large", "os": "linux",
                        "mem_avail_mb": total - 1024, "mem_total_mb": total}}
    auth = {"Authorization": "Bearer " + WORKER_TOKEN}

    def check():
        response = c.post("/w/register", headers=auth, json=body)
        assert response.is_success, response.text
        return response.json()["slots"]

    assert check() == {"codex": each, "claude_code": each}
    body.update(version="next", features=["slots"])
    assert check() == {"codex": each, "claude_code": each}
    machine = c.get("/v1/slots", headers=ADMIN).json()["machines"][0]
    # No account and no channel yet: the configured counts stay, none of them counts as capacity.
    assert {g["adapter"]: g["slots"] for g in machine["groups"]} == {"claude_code": each, "codex": each}
    assert machine["slot_total"] == machine["slot_available"] == 0
    assert c.put(f"/v1/slots/{host}/codex", headers=ADMIN, json={"slots": 7}).is_success
    body["machine"]["mem_total_mb"] = 4096
    assert check() == {"codex": 7, "claude_code": each}
    body["name"] = "second"
    assert check() == {"codex": 7, "claude_code": each}
