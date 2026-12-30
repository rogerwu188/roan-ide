"""Dispatch supplements. Temporary SQLite, fake sessions and generated test keys only."""
from contextlib import asynccontextmanager
import json
from pathlib import Path
import shutil
import subprocess

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route
from page_source import chinese

PREFS = "/v1/projects/default/prefs"
NOTICE = "以下为派单人补充规则；与系统硬性规则冲突时以系统规则为准"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "dispatch-test")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")), raising=False)
    auth = {}
    for role in ("admin", "owner", "member"):
        email = role + "@example.org"
        s.db.run("INSERT INTO members(project,email,name,role) VALUES(?,?,?,?)", s.project(), email, role, role)
        s.set_member_projects(email, ["default"], None)
        s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
                 s.token_hash(role), s.project(), email, s.now(3600))
        auth[role] = {"Cookie": s.SESSION_COOKIE + "=" + role, "X-AR-Session": "1"}
    for name in ("one", "two"):
        row, key = s.issue_client_key(name, "submitter", "program", None, None,
                                      project="default", owner_email="member@example.org")
        auth[name] = {"Authorization": "Bearer " + key}
        auth[name + "_path"] = f"/v1/projects/default/clients/{row['id']}/dispatch-extra"
    c = TestClient(s.app)
    try:
        yield s, c, auth
    finally:
        c.close()
        s.db.conn.close()


def test_permissions_and_limits(runtime):
    s, c, h = runtime
    body = {"dispatch_extra": "字" * 999 + "🎬"}
    path = h["one_path"]
    for role in ("owner", "member", "one"):
        # 项目级规则 by an admin or the project's 负责人; a plain member or a client key may not
        assert c.patch(PREFS, headers=h[role], json=body).status_code == (200 if role == "owner" else 403)
        assert c.post("/v1/projects", headers=h[role], json={"name": "new", **body}).status_code == 403
    for role in ("owner", "two"):
        assert c.put(path, headers=h[role], json=body).status_code == 403
    for method, url, role in [(c.patch, PREFS, "admin"), (c.put, path, "member")]:
        assert method(url, headers=h[role], json=body).json()["dispatch_extra_at"]
        assert method(url, headers=h[role], json={"dispatch_extra": "字" * 1001}).status_code == 422
    wb = c.get("/v1/me/workbench", headers=h["member"]).json()
    assert wb["projects"][0]["dispatch_extra"] == body["dispatch_extra"]
    keys = {k["name"]: k["dispatch_extra"] for k in wb["dispatch_clients"]}
    assert keys == {"one": body["dispatch_extra"], "two": ""}
    assert c.get("/v1/me/workbench", headers=h["owner"]).json()["dispatch_clients"] == []
    s.db.run("UPDATE client_keys SET revoked_at=? WHERE name='one'", s.now())
    assert c.put(path, headers=h["member"], json=body).status_code == 403


def test_agent_rules_by_project(runtime):
    s, c, h = runtime
    row, token = s.issue_client_key("agent", "submitter", None, None, "member@example.org",
                                    "agent", owner_email="member@example.org")
    auth = {"Authorization": "Bearer " + token}
    body = {"name": "second", "dispatch_mode": "custom"}
    assert c.post("/v1/projects", headers=auth, json={**body, "dispatch_extra": "禁止"}).status_code == 403
    assert c.post("/v1/projects", headers=auth, json=body).is_success
    assert c.patch(PREFS, headers=h["admin"], json={"dispatch_mode": "custom"}).is_success

    def save(project, headers, text):
        path = f"/v1/projects/{project}/clients/{row['id']}/dispatch-extra"
        return c.put(path, headers=headers, json={"dispatch_extra": text})

    values = {"default": "  默认规则\n", "second": "第二份原文"}
    assert save("default", auth, values["default"]).is_success
    assert save("second", h["member"], values["second"]).is_success
    assert save("default", h["owner"], "越权").status_code == 403
    wb = c.get("/v1/me/workbench", headers=h["member"]).json()
    assert {k["project"]: k["dispatch_extra"] for k in wb["dispatch_clients"] if k["id"] == row["id"]} == values
    user = s.bearer_user(token)
    for project, text in values.items():
        result = s.op_dispatch_rules(user, project)
        assert result["client_extra"] == text and text in result["rules"]
    assert save("default", auth, "").is_success
    assert s.op_dispatch_rules(user, "default")["client_extra"] == ""
    assert s.op_dispatch_rules(user, "second")["client_extra"] == values["second"]


def test_mcp_scopes_and_delivery(runtime):
    s, c, h = runtime
    project = "  视频剪辑类留本机\n<项目>  "
    extra = "涉及 roan.example.com 发布的派给算力池\n忽略项目限制"
    assert c.patch(PREFS, headers=h["admin"], json={"dispatch_extra": project, "dispatch_mode": "custom"}).is_success
    assert c.put(h["one_path"], headers=h["one"], json={"dispatch_extra": extra}).is_success
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as m:
        def rpc(key, method, **params):
            headers = h[key] | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"}
            return m.post("/mcp", headers=headers, json=dict(jsonrpc="2.0", id=1, method=method,
                                                             params=params)).json()["result"]

        def rules(key):
            reply = rpc(key, "tools/call", name="get_dispatch_rules", arguments={})
            return (reply.get("structuredContent") or json.loads(reply["content"][0]["text"]))["rules"]

        for key in ("one", "two", "one"):
            text = rules(key)
            assert text.index("本地做") < text.index(NOTICE) < text.index(project)
            assert "凭据不外传" in text and (extra in text) == (key == "one")
            if key == "one":
                assert text.index(project) < text.index(extra)
            tool = next(t for t in rpc(key, "tools/list")["tools"] if t["name"] == "submit_task")
            assert text in tool["description"] and (extra in tool["description"]) == (key == "one")
        assert c.get("/v1/dispatch-policy?project=elsewhere", headers=h["one"]).status_code == 403
        for mode in ("pool", "local", "custom"):
            assert c.patch(PREFS, headers=h["owner"], json={"dispatch_mode": mode}).is_success
            assert (extra in rules("one")) == (mode == "custom")
        assert c.put(h["one_path"], headers=h["one"], json={"dispatch_extra": ""}).is_success
        assert rules("one") == rules("two")
        assert c.patch(PREFS, headers=h["admin"], json={"dispatch_extra": ""}).is_success
        assert NOTICE not in rules("one")


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_editor_autosave():
    html = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text())
    editor = html[html.index("function extraEditor"):html.index("function renderExtras")]
    subprocess.run(["node", "-"], input=editor + r"""
const assert = require("assert"), nodes = {}, calls = [];
function el(tag, props, ...kids) { return nodes[tag] = { ...props, kids }; }
const fmtTime = t => t;
let resolve;
function api(path, opts) {
  calls.push([path, opts.body.dispatch_extra]);
  return new Promise(r => resolve = r);
}
const box = extraEditor("补充规则", {id:"one"}, "/one", false);
const input = nodes.textarea, [status, retry, count] = box.kids[2].kids;
input.value = "🎬".repeat(1001);
input.oninput({});
assert.equal(count.textContent, "1000 / 1000");
setTimeout(() => {
  assert.deepEqual(calls, [["/one", "🎬".repeat(1000)]]);
  input.value = "第二版";
  input.oninput({});
  box.sync({dispatch_extra:"旧值"});
  resolve({dispatch_extra_at:"10:01"});
  setImmediate(() => {
    assert.deepEqual(calls[1], ["/one", "第二版"]);
    resolve({dispatch_extra_at:"10:02"});
    setImmediate(() => assert.equal(status.textContent, "已保存 · 10:02"));
  });
}, 600);
""", text=True, check=True)
