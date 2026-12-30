"""one personal key, one connector per working directory, the project decided per task."""
import json
import os
from pathlib import Path
import subprocess

import pytest

from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401

WEB = {"X-AR-Session": "1"}


def agent(s, c, role="member", assigned=("default",), email=None):
    email = email or role + "@example.org"
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role=role, invite=False, projects=list(assigned)))
    assert r.status_code == 201, r.text
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(email), s.project(), email, s.now(3600))
    web = {"Cookie": s.SESSION_COOKIE + "=" + email, "X-AR-Session": "1"}
    key = c.post("/v1/me/agent-key", headers=web, json={}).json()["key"]
    return web, {"Authorization": "Bearer " + key}


def send(c, headers, **body):
    return c.post("/v1/tasks", headers=headers, json={"prompt": "work", **body})


def project(c, web, name, repos=None):
    body = {"name": name}
    if repos:
        body["repos"] = repos
    r = c.post("/v1/projects", headers=web, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_order(runtime):
    s, c = runtime
    web, auth = agent(s, c)
    lab = project(c, web, "lab", ["https://github.com/Acme/Lab.git"])
    studio = project(c, web, "studio")
    count = len(s.db.all("SELECT id FROM tasks"))

    # 1. an explicit project still wins, but must itself have a confirmed association
    rid = lab["repo_requests"][0]["id"]
    assert c.post(f"/v1/project-requests/{rid}/decision", headers=ADMIN, json={"decision": "approve"}).is_success
    r = send(c, auth, project="studio", repo="acme/lab")
    assert r.status_code == 403 and r.json()["error_code"] == "REPO_NOT_ASSOCIATED"
    r = send(c, auth, project="studio")
    assert r.is_success, r.text
    assert (r.json()["project"], r.json()["project_from"]) == (studio["name"], "explicit")

    # 2. the repo, normalized (case, .git, clone URL)
    r = send(c, auth, repo="ACME/lab.git")
    assert r.is_success, r.text
    assert (r.json()["project"], r.json()["project_from"]) == (lab["name"], "repo")
    receipt = r.json()
    assert receipt["project_from"] == "repo"

    # the repo wins over the directory header
    r = c.post("/v1/tasks", headers=auth | {"X-Roan-Project": studio["name"]},
               json={"prompt": "work", "repo": "https://github.com/acme/lab"})
    assert (r.json()["project"], r.json()["project_from"]) == (lab["name"], "repo")

    # 3. the working directory's header
    r = c.post("/v1/tasks", headers=auth | {"X-Roan-Project": studio["name"]}, json={"prompt": "work"})
    assert r.is_success, r.text
    assert (r.json()["project"], r.json()["project_from"]) == (studio["name"], "workspace")

    # 4. several projects and no clue: no task, an error naming them
    r = send(c, auth)
    assert r.status_code == 400 and r.json()["error_code"] == "CLIENT_PROJECT_UNSET"
    assert "请用 project 指定项目" in r.json()["error_msg"]
    for label in ("默认项目", "lab", "studio"):
        assert label in r.json()["error_msg"]
    assert {p["name"] for p in r.json()["projects"]} == {"default", lab["name"], studio["name"]}
    after = len(s.db.all("SELECT id FROM tasks"))
    assert after == count + 4, "a refused routing never creates a task"

    # a repo claimed by two projects is ambiguous and does not fall back to the header either
    assert c.put(f"/v1/projects/{studio['name']}/repos", headers=ADMIN, json={"repos": ["acme/lab"]}).is_success
    r = c.post("/v1/tasks", headers=auth | {"X-Roan-Project": studio["name"]},
               json={"prompt": "work", "repo": "acme/lab"})
    assert r.status_code == 400 and r.json()["error_code"] == "CLIENT_PROJECT_UNSET"

    # a repo of a project the caller cannot use is no clue at all
    vault = create(c, "vault")
    assert c.put(f"/v1/projects/{vault['name']}/repos", headers=ADMIN, json={"repos": ["secret/repo"]}).is_success
    r = send(c, auth, repo="secret/repo")
    assert r.status_code == 400 and r.json()["error_code"] == "CLIENT_PROJECT_UNSET"
    assert "vault" not in r.json()["error_msg"]


def test_single_project_and_ignored_header(runtime):
    s, c = runtime
    web, auth = agent(s, c, "member", [], email="solo@example.org")
    mine = project(c, web, "solo-work")
    other = create(c, "elsewhere")

    r = send(c, auth)
    assert r.is_success, r.text
    assert (r.json()["project"], r.json()["project_from"]) == (mine["name"], "single")

    # a header for a project this key cannot use is ignored: the only project is used
    r = c.post("/v1/tasks", headers=auth | {"X-Roan-Project": other["name"]}, json={"prompt": "work"})
    assert r.is_success, r.text
    assert (r.json()["project"], r.json()["project_from"]) == (mine["name"], "single")


def test_shared_bound_key_unchanged(runtime):
    """a key issued for a project with no owner (shared connector key) still goes only there."""
    s, c = runtime
    bound = create(c, "bound")
    other = create(c, "other")
    assert c.put(f"/v1/projects/{other['name']}/repos", headers=ADMIN, json={"repos": ["acme/other"]}).is_success
    key = c.post("/v1/clients", headers=ADMIN,
                 json={"name": "legacy", "project": bound["name"], "client": "program"}).json()["key"]
    auth = {"Authorization": "Bearer " + key}

    # repo and header point at another project; a project-bound shared key still goes to its own project
    r = c.post("/v1/tasks", headers=auth | {"X-Roan-Project": other["name"]},
               json={"prompt": "work", "repo": "acme/other"})
    assert r.status_code == 403 and r.json()["error_code"] == "REPO_NOT_ASSOCIATED"
    r = send(c, auth)
    assert (r.json()["project"], r.json()["project_from"]) == (bound["name"], "single")

    # naming another project is still refused
    r = send(c, auth, project=other["name"])
    assert r.status_code == 400 and r.json()["error_code"] == "PROJECT_MISMATCH"

    # naming its own project is explicit
    r = send(c, auth, project=bound["name"])
    assert (r.json()["project"], r.json()["project_from"]) == (bound["name"], "explicit")


def test_personal_bound_key_has_default_and_other_projects(runtime):
    """a key issued to a person (owner_email) uses the bound project as its default and may name
    other projects that person can use."""
    s, c = runtime
    web, _ = agent(s, c, "member", ["default"], email="owner-bound@example.org")
    lab = project(c, web, "lab")
    studio = project(c, web, "studio")
    vault = create(c, "vault")
    r = c.post("/v1/clients", headers=web,
               json={"name": "mine", "project": lab["name"], "client": "program", "owner_email": "owner-bound@example.org"})
    assert r.status_code == 201, r.text
    auth = {"Authorization": "Bearer " + r.json()["key"]}

    # nothing named: the bound project is the default
    r = send(c, auth)
    assert r.is_success, r.text
    assert (r.json()["project"], r.json()["project_from"]) == (lab["name"], "default")

    # another project this member can use is allowed by name
    r = send(c, auth, project=studio["name"])
    assert r.is_success, r.text
    assert (r.json()["project"], r.json()["project_from"]) == (studio["name"], "explicit")

    # a project the member cannot use is refused with the usable ones listed
    r = send(c, auth, project=vault["name"])
    assert r.status_code == 403 and r.json()["error_code"] == "PROJECT_FORBIDDEN", r.text
    msg = r.json()["error_msg"]
    assert "可用项目" in msg and lab["name"] in msg and studio["name"] in msg and vault["name"] not in msg

    # repo and header matching, and the default fallback
    assert c.put(f"/v1/projects/{studio['name']}/repos", headers=ADMIN, json={"repos": ["acme/studio"]}).is_success
    r = send(c, auth, repo="acme/studio")
    assert (r.json()["project"], r.json()["project_from"]) == (studio["name"], "repo")
    r = c.post("/v1/tasks", headers=auth | {"X-Roan-Project": studio["name"]}, json={"prompt": "work"})
    assert (r.json()["project"], r.json()["project_from"]) == (studio["name"], "workspace")

    # list_my_projects returns every usable project; own stays the default project
    listed = c.get("/v1/projects", headers=auth).json()
    assert listed["own"] == lab["name"]
    assert {p["name"] for p in listed["projects"]} == {"default", lab["name"], studio["name"]}


def test_repos_api(runtime):
    s, c = runtime
    p = create(c, "repos")
    url = f"/v1/projects/{p['name']}/repos"
    r = c.put(url, headers=ADMIN, json={"repos": ["https://github.com/Acme/One.git", "acme/one", "Acme/Two"]})
    assert r.is_success, r.text
    assert r.json()["repos"] == ["https://github.com/Acme/One.git", "Acme/Two"]

    r = c.post(url, headers=ADMIN, json={"repo": "https://github.com/acme/three.git"})
    assert r.status_code == 201 and any("three" in x.lower() for x in r.json()["repos"])
    # adding the same repository again changes nothing
    assert c.post(url, headers=ADMIN, json={"repo": "acme/one"}).is_success

    r = c.delete(url, headers=ADMIN, params={"repo": "https://github.com/acme/one"})
    assert r.is_success and all("one" not in x.lower() for x in r.json()["repos"])

    before = next(x for x in c.get("/v1/projects", headers=ADMIN).json()["projects"] if x["name"] == p["name"])["repos"]
    r = c.put(url, headers=ADMIN, json={"repos": ["not a repo"]})
    assert r.status_code == 400 and r.json()["error_code"] == "BAD_REPO"
    # a failed replace leaves the previous list untouched
    after = next(x for x in c.get("/v1/projects", headers=ADMIN).json()["projects"] if x["name"] == p["name"])["repos"]
    assert after == before


def test_mcp_header_and_repos(runtime):
    from fastapi.testclient import TestClient
    s, _ = runtime
    with TestClient(s.app) as c:
        web, auth = agent(s, c)
        headers = auth | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"}

        def rpc(method, hdrs=None, **params):
            return c.post("/mcp", headers=hdrs or headers, json=dict(jsonrpc="2.0", id=1, method=method, params=params))

        def call(tool, hdrs=None, **args):
            result = rpc("tools/call", hdrs, name=tool, arguments=args).json()["result"]
            assert not result.get("isError"), result
            out = result.get("structuredContent")
            if out is not None:
                return out
            text = result["content"][0]["text"]
            try:
                return json.loads(text)
            except ValueError:
                return text

        init = rpc("initialize", protocolVersion="2025-03-26", capabilities={}, clientInfo=dict(name="claude-code", version="1"))
        headers["Mcp-Session-Id"] = init.headers["mcp-session-id"]

        # create_project carries repos, and the repo routes a task there
        made = call("create_project", name="mcp-project", repos=["acme/mcp"])
        assert not made["repos"] and made["repo_requests"][0]["repo"] == "acme/mcp"
        rid = made["repo_requests"][0]["id"]
        assert c.post(f"/v1/project-requests/{rid}/decision", headers=ADMIN, json={"decision": "approve"}).is_success
        t = call("submit_task", prompt="work", repo="https://github.com/acme/mcp.git")
        assert (t["project"], t["project_from"]) == (made["name"], "repo")

        # X-Roan-Project on the MCP request
        with_header = headers | {"X-Roan-Project": made["name"]}
        t = call("submit_task", with_header, prompt="work")
        assert (t["project"], t["project_from"]) == (made["name"], "workspace")

        # a second project makes the key ambiguous; the message names both
        other = call("create_project", name="mcp-other")
        text = rpc("tools/call", name="submit_task", arguments={"prompt": "work"}).json()["result"]["content"][0]["text"]
        assert "CLIENT_PROJECT_UNSET" in text and made["name"] in text and other["name"] in text
        assert "请用 project 指定项目" in text


def test_compat_api_header(runtime):
    s, c = runtime
    s.db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at,features)
              VALUES('w76','w76','host76','["codex","claude_code"]',2,'online',?,'["prep"]')""", s.now())
    web, auth = agent(s, c)
    lab = project(c, web, "compat-lab")
    r = c.post("/v1/openai/responses", headers=auth | {"X-Roan-Project": lab["name"]},
               json={"model": "auto", "input": "hello", "background": True})
    assert r.is_success, r.text
    row = s.db.one("SELECT project, project_from FROM tasks ORDER BY rowid DESC LIMIT 1")
    assert (row["project"], row["project_from"]) == (lab["name"], "workspace")


def test_connect_project_config(tmp_path):
    script = Path(__file__).resolve().parents[1] / "server/static/connect.sh"
    key = "ark_c_" + "x" * 32
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    assert subprocess.run(["git", "init", "-q", str(repo)], check=True).returncode == 0
    env = dict(os.environ, HOME=str(tmp_path / "home"), ROAN_KEY=key)
    r = subprocess.run(["bash", str(script), "--server", "https://example.org", "--client", "claude_code",
                        "--project", "实验室"], cwd=repo / "sub", env=env, text=True, capture_output=True, check=True)
    assert key not in r.stdout + r.stderr
    config = (repo / "sub/.mcp.json").read_text()
    assert "X-Roan-Project" in config and "实验室" in config and "https://example.org/mcp" in config
    assert key not in config and "Bearer" in config
    exclude = (repo / ".git/info/exclude").read_text()
    assert "sub/.mcp.json" in exclude
    assert not (repo / ".gitignore").exists()

    plain = tmp_path / "plain"
    plain.mkdir()
    r = subprocess.run(["bash", str(script), "--server", "https://example.org", "--client", "cursor",
                        "--project", "我的项目"], cwd=plain, env=env, text=True, capture_output=True, check=True)
    config = (plain / ".cursor/mcp.json").read_text()
    assert "X-Roan-Project" in config and "我的项目" in config and key not in config
    assert ".gitignore" in r.stdout

    # --project needs a directory-level client
    r = subprocess.run(["bash", str(script), "--server", "https://example.org", "--project", "lab"],
                       cwd=plain, env=env, text=True, capture_output=True)
    assert r.returncode != 0 and "--project" in r.stderr and "claude_code" in r.stderr


def test_migration(tmp_path):
    from server import app as s
    path = str(tmp_path / "old.db")
    db = s.DB(path)
    try:
        db.conn.executescript("ALTER TABLE tasks DROP COLUMN project_from; DROP TABLE project_repos;")
    finally:
        db.conn.close()
    db = s.DB(path)
    try:
        assert db.one("SELECT name FROM pragma_table_info('tasks') WHERE name='project_from'")["name"] == "project_from"
        assert db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_repos'")
    finally:
        db.conn.close()


def test_workbench_repos_and_project_picker(runtime):
    from urllib.parse import urlsplit
    from playwright.sync_api import expect, sync_playwright
    s, c = runtime
    auth = login(s, c, "admin", [])
    create(c, "ui-lab")

    def proxy(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "testserver":
            return route.abort()
        response = c.request(req.method, url.path + "?" + url.query, content=req.post_data_buffer,
                             headers={**auth, "Content-Type": "application/json"})
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers.get("content-type", "text/plain"))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", proxy)
        page.add_init_script("localStorage.setItem('ar_project','ui-lab')")
        page.goto("http://testserver/admin#workbench")

        page.click("#wbMenuBtn")
        page.click("#wbProjBtn")   # 项目设置 drawer
        repos = page.locator("#wbRepos")
        expect(repos).to_contain_text("关联仓库")
        repos.locator("input").fill("https://github.com/acme/ui.git")
        repos.get_by_role("button", name="添加").click()
        expect(repos).to_contain_text("https://github.com/acme/ui.git")
        listed = next(x for x in c.get("/v1/projects", headers=auth).json()["projects"] if x["name"] == "ui-lab")
        assert listed["repos"] == ["https://github.com/acme/ui.git"]
        repos.get_by_role("button", name="移除 https://github.com/acme/ui.git").click()
        expect(repos).not_to_contain_text("https://github.com/acme/ui.git")
        assert next(x for x in c.get("/v1/projects", headers=auth).json()["projects"]
                    if x["name"] == "ui-lab")["repos"] == []

        # the connect panel's optional project picker appends --project to the install command
        page.locator("#wbProjDrawer [data-close]").click()
        page.click("#wbClientsBtn")   # 接入工具 drawer
        # the tools are there as soon as the drawer opens
        # 「目录项目（可选）」, a list of this person's projects, only for Claude Code (connect.sh binds a
        # directory for it; Cursor is set up with JSON here)
        picker = page.locator('#wbJoinHere select[aria-label="目录项目（可选）"]')
        page.locator("#wbJoinHere").get_by_role("button", name="Claude Code").click()
        expect(picker).to_be_visible()
        code = page.locator("#wbJoinHere pre").first  # an earlier change adds a rule-text <pre> after the command
        expect(code).to_contain_text("--client claude_code")
        picker.select_option("ui-lab")
        expect(code).to_contain_text("--project 'ui-lab'")
        assert not errors
        browser.close()
