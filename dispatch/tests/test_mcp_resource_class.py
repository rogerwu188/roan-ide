"""MCP submit_task resource_class: optional explicit light | heavy, passed to the server as given.

Synthetic only: isolated SQLite, generated test keys, fake registered worker; no real worker, executor,
repository, site, credential or user data.
Run: python -m pytest tests/test_mcp_resource_class.py
"""
import asyncio
import contextvars
import json

import pytest
from fastapi.testclient import TestClient

ADMIN = {"Authorization": "Bearer admin-mcp-rc"}
CURRENT_KEY = contextvars.ContextVar("current_key", default=None)
WORKER = {"Authorization": "Bearer worker-mcp-rc"}
ONE = "one:w"


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin-mcp-rc")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker-mcp-rc")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    from server import app as s

    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")), raising=False)
    c = TestClient(s.app)
    key = c.post("/v1/clients", headers=ADMIN, json={"name": "mcp-rc"}).json()["key"]
    headers = {"Authorization": "Bearer " + key}
    CURRENT_KEY.set(key)
    assert c.post("/w/register", headers=WORKER, json=dict(
        host="one", name="w", max_concurrency=1, adapters=["codex"], features=["attachments"])).is_success
    try:
        yield s, c, headers
    finally:
        c.close()
        s.db.conn.close()


def call(s, args, name="submit_task"):
    from server import mcp_app
    user = s.bearer_user(CURRENT_KEY.get())
    token = mcp_app.CURRENT_USER.set(user)
    try:
        res = asyncio.run(s.mcp_server.call_tool(name, args))
    finally:
        mcp_app.CURRENT_USER.reset(token)
    if getattr(res, "is_error", False) or getattr(res, "isError", False):
        raise RuntimeError(res.content[0].text)
    return getattr(res, "structured_content", None) or json.loads(res.content[0].text)


def lease(c, wid=ONE):
    return c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid}).json()["task"]


def test_tool_schema_lists_optional_resource_class(rt):
    s, _, headers = rt
    tools = asyncio.run(s.mcp_server.list_tools())
    tool = next(t for t in tools if t.name == "submit_task")
    schema = tool.input_schema
    prop = schema["properties"]["resource_class"]
    assert "resource_class" not in schema.get("required", [])
    enum = prop.get("enum") or next(x for x in prop.get("anyOf", []) if "enum" in x)["enum"]
    assert enum == ["light", "heavy"]
    # a new parameter comes after the ones that existed before it, so old argument positions are unchanged
    keys = list(schema["properties"])
    assert keys.index("prompt_prefix") < keys.index("resource_class") < keys.index("release_requested")
    desc = tool.description or ""
    # both parameter descriptions are present and attached to the right names
    assert "prompt_prefix: optional, run tasks only." in desc
    assert "\nprompt: optional" not in desc and "prompt: optional," not in desc
    assert "resource_class: optional, \"heavy\" or \"light\"." in desc
    assert "explicit" in desc and "continue_from" in desc
    assert "server's automatic rules decide the class" in desc
    assert "from its title and prompt" not in desc


def test_explicit_heavy_light_and_omitted_classification(rt):
    s, c, headers = rt
    # explicit heavy wins over light-looking text
    heavy = call(s, {"prompt": "整理文档", "title": "随便写写", "resource_class": "heavy"})
    assert (heavy["resource_class"], heavy["resource_class_from"]) == ("heavy", "explicit")
    assert heavy["created_by"] == "mcp"
    # explicit light wins over a clearly heavy task
    light = call(s, {"prompt": "请运行全量测试，然后打包发布新版本", "title": "发布新版本",
                     "resource_class": "light"})
    assert (light["resource_class"], light["resource_class_from"]) == ("light", "explicit")
    # omitted: the server's automatic rules classify; a real heavy task is heavy from automatic, not explicit
    auto = call(s, {"prompt": "请运行全量测试，然后打包发布新版本", "title": "全量测试与打包发布"})
    assert auto["resource_class"] == "heavy"
    assert auto["resource_class_from"] != "explicit"
    # omitted light task stays light and automatic
    plain = call(s, {"prompt": "改一行代码", "title": "普通编程"})
    assert plain["resource_class"] == "light" and plain["resource_class_from"] != "explicit"

    # persisted on the task, in the accepted receipt, and actually dispatched to the worker
    for t in (heavy, light, auto, plain):
        row = s.db.one("SELECT resource_class, resource_class_from FROM tasks WHERE id=?", t["id"])
        assert (row["resource_class"], row["resource_class_from"]) == (t["resource_class"], t["resource_class_from"])
        receipt = json.loads(s.db.one("SELECT payload FROM receipts WHERE task_id=? AND type='accepted'",
                                      t["id"])["payload"])
        assert receipt["resource_class"] == t["resource_class"]
        assert receipt["resource_class_from"] == t["resource_class_from"]
    got = lease(c)
    assert got["id"] == heavy["id"]
    leased = s.db.one("SELECT resource_class, resource_class_from, status FROM tasks WHERE id=?", got["id"])
    assert (leased["resource_class"], leased["resource_class_from"], leased["status"]) == \
        ("heavy", "explicit", "leased")


def test_explicit_on_continuation_and_old_call_idempotency(rt):
    s, c, headers = rt
    first = call(s, {"prompt": "改代码", "idempotency_key": "k-1", "resource_class": "light"})
    assert (first["resource_class"], first["resource_class_from"]) == ("light", "explicit")
    # same key returns the original task, unchanged
    again = call(s, {"prompt": "改代码", "idempotency_key": "k-1", "resource_class": "light"})
    assert again["id"] == first["id"] and again["created"] is False
    # old call without resource_class still works and lets the server classify automatically
    old = call(s, {"prompt": "继续改代码", "title": "普通任务"})
    assert old["created"] is True
    assert old["resource_class"] == "light" and old["resource_class_from"] != "explicit"
    # continuation: explicit resource_class is used as given
    cont = call(s, {"prompt": "请运行全量测试，然后打包发布新版本", "continue_from": first["id"],
                    "resource_class": "heavy"})
    assert cont["continued_from"] == first["id"]
    assert (cont["resource_class"], cont["resource_class_from"]) == ("heavy", "explicit")
    cont_light = call(s, {"prompt": "请运行全量测试，然后打包发布新版本", "continue_from": old["id"],
                          "resource_class": "light"})
    assert cont_light["continued_from"] == old["id"]
    assert (cont_light["resource_class"], cont_light["resource_class_from"]) == ("light", "explicit")


def test_invalid_resource_class_rejected(rt):
    s, c, headers = rt
    for bad in ("giant", "Heavy", "", 123):
        with pytest.raises(Exception) as exc:
            call(s, {"prompt": "x", "resource_class": bad})
        msg = str(exc.value).lower()
        assert "resource_class" in msg or "heavy" in msg or "validation" in msg, (bad, msg)
    # nothing was created by the rejected calls
    assert s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == 0
    # the server-side rule also refuses an invalid explicit value on the REST/op path
    r = c.post("/v1/tasks", headers=headers, json={"prompt": "x", "resource_class": "giant"})
    assert r.status_code == 400 and r.json()["error_code"] == "BAD_RESOURCE_CLASS"
