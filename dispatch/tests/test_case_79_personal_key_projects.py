"""a project-bound key issued to a person has a default project and may name other projects that
person can use; a shared connector key (issued for a project, no owner) stays limited to its own project."""
from contextlib import asynccontextmanager
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401
from page_source import chinese

LOCAL = {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"}


def member(c, s, email, role="member", projects=()):
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role=role, invite=False, projects=list(projects)))
    assert r.status_code == 201, r.text
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(email), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + email, "X-AR-Session": "1"}


def issue(c, web, name, project, owner=None):
    body = {"name": name, "project": project, "client": "program"}
    if owner:
        body["owner_email"] = owner
    r = c.post("/v1/clients", headers=web, json=body)
    assert r.status_code == 201, r.text
    return r.json(), {"Authorization": "Bearer " + r.json()["key"]}


def send(c, auth, **body):
    return c.post("/v1/tasks", headers=auth, json={"prompt": "work", **body})


@asynccontextmanager
async def mcp_runtime(s):
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as c:
        yield c


def mcp_rpc(c, auth, method, **params):
    return c.post("/mcp", headers=auth | LOCAL, json=dict(jsonrpc="2.0", id=1, method=method,
                  params=params)).json()["result"]


def mcp_call(c, auth, tool, **args):
    r = mcp_rpc(c, auth, "tools/call", name=tool, arguments=args)
    if r.get("isError"):
        return r, True
    out = r.get("structuredContent")
    if out is not None:
        return out, False
    text = r["content"][0]["text"]
    try:
        return json.loads(text), False
    except ValueError:
        return text, False


def test_personal_key_default_and_other_projects(runtime):
    s, c = runtime
    lab = create(c, "lab")
    studio = create(c, "studio")
    vault = create(c, "vault")
    # a 项目负责人 may issue their own key from the workbench; a plain member uses /v1/me/key below
    web = member(c, s, "alice@example.org", "owner", ["lab", "studio"])
    row, auth = issue(c, web, "alice desk", "lab", "alice@example.org")

    # no project named: the bound project is the default (project_from=default)
    r = send(c, auth)
    assert r.is_success, r.text
    assert (r.json()["project"], r.json()["project_from"]) == (lab["name"], "default")

    # naming another project this member can use works
    r = send(c, auth, project="studio")
    assert r.is_success, r.text
    assert (r.json()["project"], r.json()["project_from"]) == (studio["name"], "explicit")

    # naming a project this member cannot use is refused with the projects they can use
    r = send(c, auth, project="vault")
    assert r.status_code == 403 and r.json()["error_code"] == "PROJECT_FORBIDDEN", r.text
    msg = r.json()["error_msg"]
    assert "可用项目" in msg and "lab" in msg and "studio" in msg and "vault" not in msg
    # default (not assigned to this member) is forbidden too, and is not listed as usable
    r = send(c, auth, project="default")
    assert r.status_code == 403 and r.json()["error_code"] == "PROJECT_FORBIDDEN"
    assert "可用项目" in r.json()["error_msg"] and "lab" in r.json()["error_msg"]
    assert "Example Project" not in r.json()["error_msg"]

    # repo and header matching
    assert c.put("/v1/projects/studio/repos", headers=ADMIN, json={"repos": ["acme/studio"]}).is_success
    assert c.put("/v1/projects/vault/repos", headers=ADMIN, json={"repos": ["acme/vault"]}).is_success
    r = send(c, auth, repo="acme/studio")
    assert r.is_success, r.text
    assert (r.json()["project"], r.json()["project_from"]) == (studio["name"], "repo")
    # explicit wins over repo
    r = send(c, auth, project="lab", repo="acme/studio")
    assert r.status_code == 403 and r.json()["error_code"] == "REPO_NOT_ASSOCIATED"
    # a repo of a project this member cannot use is no clue: fall back to the default project
    r = send(c, auth, repo="acme/vault")
    assert r.status_code == 403 and "acme/vault" not in r.json()["error_msg"]
    # header matching, and an unusable header ignored
    r = c.post("/v1/tasks", headers=auth | {"X-Roan-Project": "studio"}, json={"prompt": "work"})
    assert (r.json()["project"], r.json()["project_from"]) == (studio["name"], "workspace")
    r = c.post("/v1/tasks", headers=auth | {"X-Roan-Project": "vault"}, json={"prompt": "work"})
    assert r.is_success and (r.json()["project"], r.json()["project_from"]) == (lab["name"], "default")

    # list_my_projects / list_projects return every usable project; own stays the default project
    r = c.get("/v1/projects", headers=auth).json()
    assert r["own"] == lab["name"]
    assert [p["name"] for p in r["projects"]] == ["lab", "studio"]

    async def via_mcp():
        async with mcp_runtime(s) as m:
            init = mcp_rpc(m, auth, "initialize", protocolVersion="2025-03-26", capabilities={},
                           clientInfo=dict(name="test", version="1"))
            assert init["serverInfo"]
            mine, err = mcp_call(m, auth, "list_my_projects")
            assert not err and mine["own"] == lab["name"]
            assert [p["name"] for p in mine["projects"]] == ["lab", "studio"]
            listed, err = mcp_call(m, auth, "list_projects")
            assert not err and listed["own"] == lab["name"]
            assert [p["name"] for p in listed["projects"]] == ["lab", "studio"]
            only, err = mcp_call(m, auth, "list_projects", project="studio")
            assert not err and [p["name"] for p in only["projects"]] == ["studio"]
            _, err = mcp_call(m, auth, "list_projects", project="vault")
            assert err

            # get_dispatch_rules: default project when omitted, another usable project when named
            rules, err = mcp_call(m, auth, "get_dispatch_rules")
            assert not err and rules["project"] == "lab"
            rules, err = mcp_call(m, auth, "get_dispatch_rules", project="studio")
            assert not err and rules["project"] == "studio"
            res, err = mcp_call(m, auth, "get_dispatch_rules", project="vault")
            assert err and "PROJECT_FORBIDDEN" in str(res)

            # create_project with a key issued to a person: the owner becomes the project's owner
            made, err = mcp_call(m, auth, "create_project", name="alice-made")
            assert not err, made
            assert made["name"] == "alice-made"
            assert s.db.one("SELECT creator_email FROM projects WHERE name='alice-made'")["creator_email"] == "alice@example.org"
            assert "alice-made" in s.member_projects("alice@example.org")
    import asyncio
    asyncio.run(via_mcp())
    r = c.post("/v1/projects", headers=auth, json={"name": "alice-rest"})
    assert r.status_code == 201, r.text
    assert s.db.one("SELECT creator_email FROM projects WHERE name='alice-rest'")["creator_email"] == "alice@example.org"

    # a personal key (client_type=personal) follows the same rules (here for a plain member)
    bob = member(c, s, "bob@example.org", "member", ["lab", "studio"])
    pk = c.post("/v1/me/key", headers=bob, json={"project": "lab"}).json()
    pauth = {"Authorization": "Bearer " + pk["key"]}
    r = send(c, pauth)
    assert (r.json()["project"], r.json()["project_from"]) == (lab["name"], "default")
    r = send(c, pauth, project="studio")
    assert (r.json()["project"], r.json()["project_from"]) == (studio["name"], "explicit")
    r = send(c, pauth, project="vault")
    assert r.status_code == 403 and r.json()["error_code"] == "PROJECT_FORBIDDEN"


def test_admin_owned_key_can_use_any_project(runtime):
    s, c = runtime
    lab = create(c, "lab")
    vault = create(c, "vault")
    web = login(s, c, "admin", [])
    row, auth = issue(c, web, "boss desk", "lab", "admin@example.org")
    r = send(c, auth)
    assert r.is_success and (r.json()["project"], r.json()["project_from"]) == (lab["name"], "default")
    for name in ("vault", "default", "lab"):
        r = send(c, auth, project=name)
        assert r.is_success, r.text
        assert r.json()["project"] == name and r.json()["project_from"] == "explicit"
    r = c.get("/v1/projects", headers=auth).json()
    assert r["own"] == lab["name"]
    assert {"default", "lab", "vault"} <= {p["name"] for p in r["projects"]}


def test_shared_connector_key_stays_limited(runtime):
    s, c = runtime
    lab = create(c, "lab")
    studio = create(c, "studio")
    assert c.put("/v1/projects/studio/repos", headers=ADMIN, json={"repos": ["acme/studio"]}).is_success
    r = c.post("/v1/clients", headers=ADMIN, json={"name": "shared", "project": "lab", "client": "program"})
    assert r.status_code == 201, r.text
    assert r.json()["owner_email"] is None
    auth = {"Authorization": "Bearer " + r.json()["key"]}

    r = send(c, auth)
    assert r.is_success and (r.json()["project"], r.json()["project_from"]) == (lab["name"], "single")
    # another project is still PROJECT_MISMATCH, and repo / header do not move it
    r = send(c, auth, project="studio")
    assert r.status_code == 400 and r.json()["error_code"] == "PROJECT_MISMATCH"
    r = c.post("/v1/tasks", headers=auth | {"X-Roan-Project": "studio"}, json={"prompt": "work", "repo": "acme/studio"})
    assert r.status_code == 403 and r.json()["error_code"] == "REPO_NOT_ASSOCIATED"
    assert send(c, auth).json()["project"] == lab["name"]

    listed = c.get("/v1/projects", headers=auth).json()
    assert listed["own"] == lab["name"] and [p["name"] for p in listed["projects"]] == ["lab"]
    async def via_mcp():
        async with mcp_runtime(s) as m:
            mine, err = mcp_call(m, auth, "list_my_projects")
            assert not err and mine["own"] == lab["name"] and [p["name"] for p in mine["projects"]] == ["lab"]
            listed, err = mcp_call(m, auth, "list_projects")
            assert not err and [p["name"] for p in listed["projects"]] == ["lab"]
            res, err = mcp_call(m, auth, "create_project", name="shared-made")
            assert err and "ADMIN_ONLY" in str(res)
            res, err = mcp_call(m, auth, "get_dispatch_rules", project="studio")
            assert err and "PROJECT_FORBIDDEN" in str(res)
    import asyncio
    asyncio.run(via_mcp())


def test_mcp_descriptions_and_admin_label(runtime):
    s, c = runtime
    async def descriptions():
        async with mcp_runtime(s) as m:
            init_body = mcp_rpc(m, ADMIN, "initialize", protocolVersion="2025-03-26", capabilities={},
                                clientInfo=dict(name="test", version="1"))
            return init_body, {t["name"]: t for t in mcp_rpc(m, ADMIN, "tools/list")["tools"]}
    import asyncio
    init_body, tools = asyncio.run(descriptions())
    for text in (init_body["instructions"], tools["submit_task"]["description"]):
        assert "默认项目" in text and "点名" in text and "list_my_projects" in text
    for tool in ("list_my_projects", "list_projects", "get_dispatch_rules", "create_project"):
        assert "默认项目" in tools[tool]["description"] or "owner" in tools[tool]["description"], tool
    page = chinese((Path(__file__).resolve().parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))
    assert 'k.owner_email ? "默认项目 · " : "归属项目 · "' in page
