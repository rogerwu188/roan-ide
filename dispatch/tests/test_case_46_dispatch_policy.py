"""an earlier change. Temporary SQLite and synthetic workers only."""
import json

import pytest
from fastapi.testclient import TestClient

from server import dispatch_policy as policy

PATH = "/v1/dispatch-policy"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "std46-test")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    from server import app as s
    db = s.DB(str(tmp_path / "policy.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at,features)
              VALUES('w','w','h','["codex","claude_code"]',10,'online',?,'["slots","prep"]')""", s.now())
    s.op_project_create(s.ProjectIn(name="studio"))
    c = TestClient(s.app, headers={"Authorization": "Bearer std46-test"})
    try:
        yield s, c
    finally:
        c.close()
        db.conn.close()


def submit(c, **kw):
    response = c.post("/v1/tasks", json={"prompt": "test", **kw})
    assert response.status_code == 201, response.text
    return response.json()


def lease(s, wid="w"):
    return s.try_lease(s.db.one("SELECT * FROM workers WHERE id=?", wid))


def reorder(c, project=None):
    row = c.get(PATH).json()["global"]["coding"]
    row["description"] = "Codex 优先"
    row["items"].sort(key=lambda i: i["adapter"] != "codex")
    response = c.put(PATH, json={"project": project, "rows": {"coding": row}})
    assert response.status_code == 200, response.text
    return response.json()


def test_policy_changed_receipts(runtime, monkeypatch):
    s, c = runtime
    clients = [s.issue_client_key(name, "submitter", "program", None, None, project=project)[0]
               for name, project in [("one", "studio"), ("two", "default"), ("old", "studio")]]
    s.db.run("UPDATE client_keys SET revoked_at=? WHERE id=?", s.now(), clients[2]["id"])

    def events(client):
        return s.op_list_events({"client_id": client["id"]})["events"]

    saved = reorder(c, "studio")
    for client, coding in zip(clients[:2], ["Codex 优先", policy.DESCRIPTIONS["coding"]]):
        event, = events(client)
        assert event["type"] == "policy_changed" and event["ts"] == saved["modified_at"]
        for field in ("version", "modified_by", "modified_at"):
            assert event[field] == saved[field]
        assert event["descriptions"] == {"coding": coding, "other": policy.DESCRIPTIONS["other"],
                                         "design": policy.DESCRIPTIONS["design"]}
    assert not events(clients[2])

    insert = s.receipts.insert

    def fail_after_insert(*args):
        insert(*args)
        raise RuntimeError("receipt failed")

    monkeypatch.setattr(s.receipts, "insert", fail_after_insert)
    with pytest.raises(RuntimeError, match="receipt failed"):
        policy.save(s.db, "admin", s.now, version=saved["version"])
    assert policy.current(s.db)["version"] == saved["version"]
    assert [len(events(client)) for client in clients] == [1, 1, 0]


def test_version_and_frozen_queue(runtime):
    s, c = runtime
    p = c.get(PATH).json()
    assert p["version"] == 1 and p["modified_at"] and p["modified_by"]
    for kind in policy.TYPES:
        assert p["global"][kind]["description"] == policy.DESCRIPTIONS[kind]
        assert [(i["adapter"], i["account_type"]) for i in p["global"][kind]["items"]] == policy.DEFAULT_ORDER[kind]
    assert p["effective"]["coding"]["items"] != p["effective"]["other"]["items"]
    old = submit(c)
    assert reorder(c)["version"] == 2
    new = submit(c, task_type="coding")
    assert new["task_type_from"] == "given" and old["task_type_from"] == "inferred"
    assert lease(s)["adapter"] == "claude_code"
    assert lease(s)["adapter"] == "codex"
    assert s.op_status(old["id"])["policy_version"] == 1
    assert s.op_status(new["id"])["policy_version"] == 2
    assert c.post(PATH + "/rollback?version=1").status_code == 409
    restored = c.post(PATH + "/rollback").json()
    assert restored["version"] == 3 and restored["global"] == p["global"]
    assert [v["version"] for v in c.get(PATH + "/history").json()["versions"]] == [3, 2, 1]


@pytest.mark.parametrize("case,reason", [
    ("full", "工位已满"), ("quota", "额度已用完"), ("auth", "健康检查未通过"),
    ("disabled", "已停用"), ("project", "项目执行器限制")])
def test_fallback(runtime, case, reason):
    s, c = runtime
    if case == "full":
        s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('h','claude_code',1)")
        submit(c, adapter="claude_code")
        assert lease(s)["adapter"] == "claude_code"
    elif case == "quota":
        assert c.put("/v1/usage/h/claude_code", json={"manual_pct": 0}).is_success
    elif case == "auth":
        s.apply_usage_report("h", {"claude_code": {"health": "auth"}})
    elif case == "project":
        assert c.patch("/v1/projects/default/prefs", json={"default_adapter": "codex"}).is_success
        assert not c.get(PATH + "?project=default").json()["effective"]["coding"]["items"][0]["enabled"]
    else:
        row = c.get(PATH).json()["global"]["coding"]
        row["items"][0]["enabled"] = False
        assert c.put(PATH, json={"rows": {"coding": row}}).is_success
    t = submit(c, pin_worker="w" if case == "auth" else None)
    assert lease(s)["adapter"] == "codex"
    result = c.get("/v1/tasks/" + t["id"]).json()
    assert result["policy_attempts"][0]["reason"] == reason
    assert result["policy_selected"] == dict(adapter="codex", account_type="subscription")
    assert not result["policy_overridden"]


def test_explicit(runtime):
    s, c = runtime
    assert submit(c, adapter="codex", source="admin")["policy_overridden"]
    assert lease(s)["adapter"] == "codex"
    reorder(c)
    assert submit(c, prefer="claude_code")["prefer_explicit"]
    assert lease(s)["adapter"] == "claude_code"


def test_project_scope_and_permissions(runtime):
    s, c = runtime
    reorder(c, "studio")
    key = s.issue_client_key("desk", "submitter", "program", None, None, project="studio")[1]
    headers = {"Authorization": "Bearer " + key}
    p = c.get(PATH, headers=headers).json()
    assert list(p["overrides"]) == ["coding"]
    assert c.get(PATH + "?project=default", headers=headers).status_code == 403
    assert c.put(PATH, headers=headers, json={"rows": p["global"]}).status_code == 403
    assert c.post(PATH + "/rollback", headers=headers).status_code == 403
    for project, prompt, adapter, scope in [("studio", "代码", "codex", "studio"),
                                             ("studio", "出片", "codex", "global"),
                                             ("default", "代码", "claude_code", "global")]:
        assert submit(c, project=project, prompt=prompt)["policy_scope"] == scope
        assert lease(s)["adapter"] == adapter
    assert c.put(PATH, json={"project": "studio", "rows": {"coding": None}}).json()["overrides"] == {}
    assert c.post(PATH + "/rollback").is_success
    assert c.get(PATH, headers=headers).json()["overrides"] == p["overrides"]


def test_cross_worker_rank(runtime, monkeypatch):
    s, c = runtime
    s.db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at)
              VALUES('b','b','b','["codex"]',2,'online',?)""", s.now())
    s.apply_usage_report("h", {a: {"account_type": "relay"} for a in ["claude_code", "codex"]})
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('h','claude_code',0)")
    monkeypatch.setitem(s.polling, "b", 1)
    t = submit(c)
    assert lease(s) is None
    assert lease(s, "b")["id"] == t["id"]
    row = c.get(PATH).json()["global"]["coding"]
    row["items"].reverse()
    assert c.put(PATH, json={"rows": {"coding": row}}).is_success
    t = submit(c)
    assert lease(s)["adapter"] == "codex"
    assert s.op_status(t["id"])["policy_selected"]["account_type"] == "relay"


def test_disabled_queue_and_validation(runtime):
    s, c = runtime
    row = c.get(PATH).json()["global"]["coding"]
    for i in row["items"]:
        i["enabled"] = False
    assert c.put(PATH, json={"rows": {"coding": row}}).is_success
    t = submit(c)
    assert lease(s) is None
    assert len(s.op_status(t["id"])["policy_attempts"]) == 4
    row["items"][0] = row["items"][1]
    assert c.put(PATH, json={"rows": {"coding": row}}).status_code == 422


@pytest.mark.parametrize("title,prompt,repo,push,expected", [
    ("example-change", "发布", None, None, "coding"), ("", "巡检", "a/b", None, "coding"),
    (None, "出片", None, True, "coding"), ("验收", "BUG", None, None, "other"),
    ("蒸馏", "", None, None, "other"), ("", "清盘", None, None, "other"),
    ("", "hello", None, None, "coding"),
    ("R-1216-24 盘点序号 102–111 单品备料（仅免费部分，Codex）", "", None, None, "other"),
    (f"{3:d}# 磁盘 14.6 GiB 低于 20 GiB 红线：按 {1:d}#/{2:d}#/{3:d}# 大胆清理标准清到 ≥30 GiB，并把规则固化进清理程序",
     "", None, None, "other"),
    (f"{3:d}# Ella 按新计划（蒸汽清洁机 c0c41ba36e91）出片：H3 人物段每段≤3 拍，商品段代码镜头，过逐段闸门，合审核版",
     "", None, None, "other"),
    (f"{3:d}# 老高续：修 2 项构图回归、查 {3:d}# 解析不了 example-bucket、建正式出片任务、合整片审核版上传 example-bucket；合并门绿后再挂房",
     "", None, None, "other"),
    ("发布 0a16966 成功", "", None, None, "other"),
    ("", "备料完成后跑测试", None, None, "other"),
    ("修复登录接口的合并冲突", "", None, None, "coding")])
def test_classify(title, prompt, repo, push, expected):
    assert policy.infer_task_type(title, prompt, repo, push) == expected


def test_default_policy_rows(runtime):
    s, c = runtime
    p = c.get(PATH).json()
    for kind in policy.TYPES:
        assert p["global"][kind]["description"] == policy.DESCRIPTIONS[kind]
        assert [(i["adapter"], i["account_type"]) for i in p["global"][kind]["items"]] == policy.DEFAULT_ORDER[kind]
    assert "非编程任务" in p["global"]["other"]["description"]
    assert "编程任务" in p["global"]["coding"]["description"]
    t = submit(c, title="出片")
    assert t["task_type"] == "other"
    got = lease(s)
    assert got["id"] == t["id"] and got["adapter"] == "codex"


def test_coding_waits_when_only_claude_relay_is_free(runtime):
    s, c = runtime
    s.apply_usage_report("h", {"claude_code": {"account_type": "relay"},
                               "codex": {"account_type": "subscription"}})
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('h','codex',1)")
    busy = submit(c, adapter="codex")
    assert lease(s)["id"] == busy["id"]
    t = submit(c, prompt="代码")
    assert lease(s) is None
    assert s.op_status(t["id"])["queue_reason"] == "slots_full"
    s.db.run("UPDATE tasks SET status='succeeded', finished_at=? WHERE id=?", s.now(), busy["id"])
    assert lease(s)["id"] == t["id"]
    assert s.op_status(t["id"])["policy_selected"] == {"adapter": "codex", "account_type": "subscription"}


def test_legacy_default_policy_is_migrated_once(runtime):
    s, c = runtime
    client, default_client = [s.issue_client_key(name, "submitter", "program", None, None, project=proj)[0]
                              for name, proj in [("desk", "studio"), ("desk2", "default")]]
    legacy = policy.legacy_snapshot()
    legacy["projects"]["studio"] = {"other": policy.legacy_snapshot()["global"]["other"]}
    s.db.run("UPDATE dispatch_policies SET snapshot=? WHERE version=1", json.dumps(legacy, ensure_ascii=False))
    s.db.run("DELETE FROM meta WHERE key=?", policy.MIGRATION_KEY)
    policy.init(s.db, s.now())
    p = c.get(PATH).json()
    assert p["version"] == 2 and p["modified_by"] == "系统" and p["modified_at"]
    for kind in policy.TYPES:
        assert p["global"][kind]["description"] == policy.DESCRIPTIONS[kind]
        assert [(i["adapter"], i["account_type"]) for i in p["global"][kind]["items"]] == policy.DEFAULT_ORDER[kind]
    assert policy.current(s.db, "studio")["overrides"] == {"other": legacy["projects"]["studio"]["other"]}
    event, = s.op_list_events({"client_id": default_client["id"]})["events"]
    assert event["type"] == "policy_changed" and event["version"] == 2
    assert event["descriptions"] == policy.DESCRIPTIONS
    event, = s.op_list_events({"client_id": client["id"]})["events"]
    assert event["descriptions"] == {"coding": policy.DESCRIPTIONS["coding"],
                                     "other": policy.LEGACY_DESCRIPTION,
                                     "design": policy.DESCRIPTIONS["design"]}
    assert c.post(PATH + "/rollback").json()["version"] == 3
    policy.init(s.db, s.now())
    assert policy.current(s.db)["version"] == 3


def test_edited_policy_is_not_migrated(runtime):
    s, c = runtime
    s.db.run("DELETE FROM meta WHERE key=?", policy.MIGRATION_KEY)
    policy.init(s.db, s.now())
    assert policy.current(s.db)["version"] == 1


def test_redirect_and_new_session(runtime):
    s, c = runtime
    ticket = submit(c, kind="inbox", target="Operations", project="studio")
    reorder(c, "studio")
    converted = c.post("/v1/tasks/" + ticket["id"] + "/redirect", json={"to_run": True}).json()
    assert converted["policy_version"] == 2 and converted["project"] == "studio"
    assert lease(s)["adapter"] == "codex"
    t = submit(c, project="studio", session="staff", role="review", create_session=True)
    assert t["adapter"] == "codex" and not t["policy_overridden"]
    assert lease(s)["adapter"] == "codex"


def test_compat_metadata(runtime):
    s, c = runtime
    t = c.post("/v1/openai/responses", json={"input": "发布", "background": True,
                                            "metadata": {"task_type": "coding"}}).json()
    assert t["metadata"]["task_type"] == "coding" and t["metadata"]["task_type_from"] == "given"
    assert s.op_status(t["metadata"]["task_id"])["task_type"] == "coding"


@pytest.mark.parametrize("mirror", [False, True])
def test_mcp_policy(runtime, mirror, monkeypatch):
    from contextlib import asynccontextmanager
    from fastapi import FastAPI
    from starlette.routing import Route

    s, c = runtime
    key = s.issue_client_key("desk", "submitter", "program", None, None, project="studio")[1]
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as client:
        def rpc(method, **params):
            headers = {"Authorization": "Bearer " + key, "Host": "127.0.0.1:8787",
                       "Accept": "application/json, text/event-stream"}
            return client.post("/mcp", headers=headers, json=dict(jsonrpc="2.0", id=1, method=method,
                                                                   params=params)).json()["result"]

        def call(name, **arguments):
            r = rpc("tools/call", name=name, arguments=arguments)
            assert not r.get("isError"), r
            return r.get("structuredContent") or json.loads(r["content"][0]["text"])

        assert call("get_dispatch_policy")["version"] == 1
        reorder(c, "studio")
        if mirror:
            monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", "alpha.example.invalid")
        data = call("get_dispatch_policy")
        rules = call("get_dispatch_rules")["rules"]
        assert "不必自己带 adapter / prefer，按策略自动选" in rules
        if mirror:
            assert set(data) == {"project", "version", "modified_at"}
            tools = str(rpc("tools/list"))
            assert "Codex 优先" not in rules and "Codex 优先" not in tools and "先用完各订阅账号" not in tools
        else:
            assert data["effective"]["coding"]["description"] == "Codex 优先" and "Codex 优先" in rules
        init = rpc("initialize", protocolVersion="2025-03-26", capabilities={}, clientInfo=dict(name="test", version="1"))
        assert rules in init["instructions"] and "list_events" in init["instructions"]
        change, = call("list_events")["events"]
        assert change["type"] == "policy_changed"
        if mirror:
            assert "descriptions" not in change and "image_priority" not in change
        else:
            assert change["descriptions"]["coding"] == "Codex 优先"
        t = call("submit_task", prompt="发布", task_type="coding", notify="desk")
        assert t["task_type"] == "coding" and t["notify"] == "desk"
        assert t["queue_position"] == 1 and t["expect"] == "任意可用机器"
        assert t["task_type_from"] == "given" and t["policy_version"] == 2
        assert lease(s)["adapter"] == "codex"
        started = call("list_events")["events"][-1]
        assert started["first_choice_unavailable"] is False and "first_choice_reason" not in started
