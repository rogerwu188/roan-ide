"""Local end-to-end onboarding, with synthetic credentials, SQLite and MCP."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from test_case_48_project_display_name import ADMIN, create, login, rename, runtime  # noqa: F401
from pool_helpers import join_public_worker

WEB = {"X-AR-Session": "1"}
EMAIL = "new@example.org"
KEY = "/v1/me/agent-key"
ACCEPT = "/v1/auth/accept-invite"


def invite(c):
    if not c.get("/v1/pool/summary", headers=ADMIN).json()["public_total"]:   # a real public machine first
        join_public_worker(c, ADMIN)
    result = c.post("/v1/invitations", headers=ADMIN, json=dict(email=EMAIL, name="Maintainer", invite=False))
    assert result.status_code == 201
    return {"token": result.json()["invite_url"].split("#invite=")[1]}


def test_five_steps(runtime, capsys):
    s, _ = runtime
    with TestClient(s.app) as c:
        create(c, "other")
        token = invite(c)
        assert not s.db.one("SELECT 1 FROM members WHERE email=?", EMAIL)
        assert c.post(ACCEPT, json=token).json()["role"] == "member"
        assert c.post(ACCEPT, json=token).status_code == 400
        assert c.get("/v1/projects").json()["projects"] == []
        issued = c.post(KEY, headers=WEB, json={})
        assert issued.headers["cache-control"] == "no-store"
        key = issued.json()["key"]
        assert c.post(KEY, headers=WEB, json={}).status_code == 409
        assert key not in c.get(KEY).text
        assert key not in str(s.db.all("SELECT * FROM client_keys"))
        auth = {"Authorization": "Bearer " + key}
        headers = auth | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"}

        def rpc(method, **params):
            return c.post("/mcp", headers=headers, json=dict(jsonrpc="2.0", id=1, method=method, params=params))

        def call(tool, error=None, **args):
            result = rpc("tools/call", name=tool, arguments=args).json()["result"]
            if error:
                assert result["isError"] and error in result["content"][0]["text"]
                return result["content"][0]["text"]
            assert not result.get("isError"), result
            return result.get("structuredContent") or json.loads(result["content"][0]["text"])

        init = rpc("initialize", protocolVersion="2025-03-26", capabilities={},
                   clientInfo=dict(name="claude-code", version="1"))
        headers["Mcp-Session-Id"] = init.headers["mcp-session-id"]
        assert call("list_my_projects")["projects"] == []
        assert c.get(KEY).json()["client_app"] == "Claude Code"
        assert c.get("/v1/me/workbench").json()["clients"][0]["label"] == "Claude Code"
        call("submit_task", "CLIENT_PROJECT_UNSET", prompt="zero")
        first = call("create_project", name="我的项目")
        p = first["name"]
        assert first["display_name"] == "我的项目"
        assert (first["concurrency_limit"], first["policy_scope"], first["policy_version"]) == (5, "global", 1)
        assert s.managed_projects(EMAIL) == [p]
        t = call("submit_task", prompt="one")
        assert (t["project"], t["client_app"], t["submitter"]) == (p, "Claude Code", "new"), "example-change: the inviter no longer names the member; unset name falls back to the address"
        assert s.db.one("SELECT policy_version FROM tasks WHERE id=?", t["id"])["policy_version"] == 1
        call("submit_task", "PROJECT_MISMATCH", prompt="other", project="other")
        assert rename(c, p, "一号", WEB).is_success
        create(c, "second", WEB)
        assert {x["name"] for x in call("list_my_projects")["projects"]} == {p, "second"}
        msg = call("submit_task", "CLIENT_PROJECT_UNSET", prompt="two")
        assert "一号" in msg and "second" in msg and "other" not in msg
        assert call("submit_task", prompt="choose", project="一号")["project"] == p
        assert c.post("/v1/tasks", headers=auth, json=dict(prompt="bad", project="second",
                      session="other/dev")).json()["error_code"] == "PROJECT_MISMATCH"
        assert c.delete("/v1/projects/other", headers=WEB).status_code == 403
        assert c.delete("/v1/projects/second", headers=WEB).is_success
        assert call("submit_task", prompt="only")["project"] == p
        assert c.post(KEY, headers=WEB, json={"reset": True}).is_success
        assert c.get("/v1/me", headers=auth).status_code == 401
        assert key not in str(capsys.readouterr())


def test_expiry_and_reissue(runtime):
    s, c = runtime
    old, latest = invite(c), invite(c)
    s.db.run("UPDATE invitations SET expires_at=? WHERE expires_at=(SELECT MAX(expires_at) FROM invitations)", s.now(-1))
    assert c.post(ACCEPT, json=latest).status_code == 400
    assert c.post(ACCEPT, json=old).status_code == 200
    assert c.post(ACCEPT, json=latest).status_code == 400
    assert not s.db.one("SELECT 1 FROM invitations WHERE email=?", EMAIL)
    assert not s.db.one("SELECT 1 FROM invitations WHERE email=?", EMAIL)


def test_limits_and_restart(runtime, tmp_path):
    s, c = runtime
    web = login(s, c, "member", [])
    key = c.post(KEY, headers=web, json={}).json()["key"]
    auth = {"Authorization": "Bearer " + key}
    path = "/v1/settings/projects"
    assert c.get(path, headers=ADMIN).json() == dict(project_limit=10, concurrency_limit=5)
    assert c.put(path, headers=web, json={"project_limit": 99}).status_code == 403
    assert c.put(path, headers=ADMIN, json=dict(project_limit=1, concurrency_limit=1)).is_success
    assert create(c, "first", auth)["concurrency_limit"] == 1
    assert c.post("/v1/projects", headers=web, json={"name": "two"}).json()["error_code"] == "PROJECT_LIMIT"
    reopened = s.DB(str(tmp_path / "test.db"))
    try:
        assert reopened.one("SELECT project FROM client_keys WHERE client_type='agent'")["project"] is None
    finally:
        reopened.conn.close()
    s.db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at,features)
              VALUES('w','w','h','["codex","claude_code"]',10,'online',?,'["slots","prep"]')""", s.now())
    worker = s.db.one("SELECT * FROM workers WHERE id='w'")
    s.db.run("UPDATE projects SET reserved_slots=0 WHERE name='default'")   # only the limit decides the order below
    for _ in range(4):
        assert c.post("/v1/tasks", headers=auth, json={"prompt": "work"}).is_success
    assert s.try_lease(worker)["work_subdir"].startswith("projects/first/")
    # The limit is no hard stop: at the limit a project waits behind every other project's order...
    roan = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "Example Project"}).json()
    assert s.try_lease(worker)["id"] == roan["id"]
    assert s.db.one("SELECT count(*) n FROM tasks WHERE project='first' AND status='queued'")["n"] == 3
    # ...and borrows a slot nobody else wants.
    assert s.try_lease(worker)["work_subdir"].startswith("projects/first/")
    url = "/v1/projects/first/concurrency"
    assert c.put(url, headers=web, json=dict(concurrency_limit=2)).status_code == 403
    assert c.put(url, headers=ADMIN, json=dict(concurrency_limit=3)).is_success
    # Below the limit again (2 of 3): queue order decides, so its older order goes before the newer one.
    late = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "Example Project"}).json()
    assert s.try_lease(worker)["work_subdir"].startswith("projects/first/")
    assert s.try_lease(worker)["id"] == late["id"]


def test_public_reserve(runtime):
    s, c = runtime
    web = login(s, c, "member", [])
    create(c, "new", web)
    s.db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at,features)
              VALUES('w','w','h','["codex","claude_code"]',10,'online',?,'["slots","prep"]')""", s.now())
    worker = s.db.one("SELECT * FROM workers WHERE id='w'")
    for _ in range(4):
        assert c.post("/v1/tasks", headers=web, json={"prompt": "new"}).is_success
    for _ in range(3):
        assert s.try_lease(worker)
    # 7 of 10 slots are Example Project's reserve: its order goes first although it was queued last. An idle slot is
    # still lent out (slots.py: "above the reserve a project borrows whatever is free").
    roan = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "Example Project"}).json()
    assert s.try_lease(worker)["id"] == roan["id"]
    assert s.try_lease(worker)["project"] == "new"


def test_grants_are_live(runtime):
    s, c = runtime
    create(c, "shared")
    web = login(s, c, "member", ["shared"])
    key = c.post(KEY, headers=web, json={}).json()["key"]
    auth = {"Authorization": "Bearer " + key}
    assert c.post("/v1/tasks", headers=auth, json={"prompt": "ok"}).json()["project"] == "shared"
    assert c.delete("/v1/projects/shared", headers=web).status_code == 403
    create(c, "mine", web)
    assert c.patch("/v1/members/member@example.org", headers=ADMIN, json={"projects": []}).is_success
    assert [p["name"] for p in c.get("/v1/projects", headers=auth).json()["projects"]] == ["mine"]
    denied = c.post("/v1/tasks", headers=auth, json={"prompt": "no", "project": "shared"})
    assert denied.json()["error_code"] == "PROJECT_MISMATCH"


@pytest.mark.parametrize("client", ["codex", "claude_desktop", "claude_code"])
def test_one_client(tmp_path, client):
    fake = "ark_c_" + "x" * 32
    script = Path(__file__).parents[1] / "server/static/connect.sh"
    # Keep the isolated PATH, but run the real JSON writer even when Node is installed by Homebrew.
    node = shutil.which("node")
    assert node, "connect.sh requires Node.js for Claude Desktop"
    # A supported version (>= 18) for the probe, so connect.sh uses it and installs nothing.
    (tmp_path / "node").write_text(
        f'#!/bin/sh\nif [ "$1" = --version ]; then echo v20.11.1; exit 0; fi\nexec "{Path(node).resolve()}" "$@"\n')
    (tmp_path / "node").chmod(0o755)
    for cmd in ["claude", "codex", "npx"]:
        stub = tmp_path / cmd
        stub.write_text('#!/bin/sh\ntouch "$HOME/' + cmd + '-called"\n')
        stub.chmod(0o755)
    run = subprocess.run(["bash", str(script), "--server", "https://example.org", "--client", client],
                         env=dict(HOME=str(tmp_path), PATH=str(tmp_path) + os.pathsep + "/usr/bin:/bin", ROAN_KEY=fake,
                                  ROAN_NODE_DIST_URL=(tmp_path / "no-download").as_uri()),
                         text=True, capture_output=True, check=True)
    assert fake not in run.stdout + run.stderr
    desktop_dir = "Library/Application Support" if sys.platform == "darwin" else ".config"
    desktop = f"{desktop_dir}/Claude/claude_desktop_config.json"
    for app, path in dict(codex=".codex/config.toml", claude_desktop=desktop,
                          claude_code="claude-called").items():
        assert (tmp_path / path).exists() == (app == client)
    if client == "claude_desktop":
        servers = json.loads((tmp_path / desktop).read_text())["mcpServers"]
        # an absolute npx and a PATH: Claude desktop does not read the shell PATH
        assert [entry["command"] for entry in servers.values()] == [str(tmp_path / "npx")]
        assert [entry["env"]["PATH"].split(":")[0] for entry in servers.values()] == [str(tmp_path)]


def test_email_invitation(runtime, monkeypatch):
    s, c = runtime
    sent = []
    monkeypatch.setattr(s.mailer, "configured", lambda: True)
    monkeypatch.setattr(s, "mail_later", lambda to, kind, message: sent.append((to, kind, message)))
    join_public_worker(c, ADMIN)   # an earlier change
    r = c.post("/v1/invitations", headers=ADMIN, json={"email": EMAIL})
    assert r.json()["invited"] and r.headers["cache-control"] == "no-store"
    recipient, kind, (_, plain, html) = sent.pop()
    assert (recipient, kind) == (EMAIL, "invite")
    link = r.json()["invite_url"]
    assert link in plain and link in html
    token = link.split("#invite=")[1]
    assert token not in str(s.db.all("SELECT * FROM invitations"))
    assert c.post(ACCEPT, json={"token": token}).is_success


def test_default_ten_and_restore(runtime):
    s, c = runtime
    web = login(s, c, "member", [])
    for n in range(10):
        create(c, f"project-{n}", web)
    assert c.post("/v1/projects", headers=web, json={"name": "extra"}).status_code == 409
    assert c.delete("/v1/projects/project-0", headers=web).is_success
    create(c, "extra", web)
    restore = "/v1/projects/project-0/restore"
    assert c.post(restore, headers=ADMIN).json()["error_code"] == "PROJECT_LIMIT"
    assert c.delete("/v1/projects/extra", headers=web).is_success
    assert c.post(restore, headers=ADMIN).is_success
    assert len(c.get("/v1/projects", headers=web).json()["projects"]) == 10
