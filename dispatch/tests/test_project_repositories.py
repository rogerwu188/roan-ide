"""Repository admission is shared by all creation paths. Synthetic scheduler, no clone or live worker."""
import asyncio
import socket

import pytest

from test_project_approvals import PENDING, decide, setup
from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from test_case_79_personal_key_projects import mcp_call, mcp_runtime, send

REPOS = "/v1/projects/studio/repos"
PREFS = "/v1/projects/studio/prefs"


def denied(response, waiting=False):
    assert response.status_code == 403, response.text
    assert response.json()["error_code"] == "REPO_NOT_ASSOCIATED"
    assert ("仓库关联待管理员确认" in response.json()["error_msg"]) == waiting


def test_all_entries_no_insert_and_continuation_rollback(runtime):
    s, c = runtime
    web = setup(s, c)
    assert c.put(REPOS, headers=ADMIN, json={"repos": ["acme/app", "acme/lib"]}).is_success
    parent = send(c, web, project="studio", repo="acme/app")
    assert parent.is_success
    tid = parent.json()["id"]
    rejected = send(c, web, project="studio", repo="other/private")
    denied(rejected)
    assert all(x in rejected.json()["error_msg"] for x in ("acme/app", "acme/lib"))
    denied(send(c, web, continue_from=tid, repo="other/private"))
    for path, body in (("/v1/openai/responses", {"input": "work", "background": True}),
                       ("/v1/anthropic/v1/messages", {"messages": [{"role": "user", "content": "work"}]})):
        response = c.post(path, headers=ADMIN, json={"model": "auto", **body,
                          "metadata": {"project": "studio", "repo": "other/private"}})
        denied(response)
        assert "acme/app" in response.json()["error"]["message"]
    assert c.delete(REPOS, headers=ADMIN, params={"repo": "acme/app"}).is_success
    denied(send(c, web, continue_from=tid))
    assert s.get_task(tid)["session_key"] is None
    assert s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == 1
    assert send(c, web, project="studio", task_type="other").is_success


def test_unsafe_repositories_rejected_even_for_admin_and_old_rows(runtime):
    s, c = runtime
    setup(s, c)
    bad = ["/home/user/repo", "~/repo", "./a/b", "../org/name", r"C:\a\b", "file:///srv/a/b",
           "git://github.com/a/b", "ext::cmd", "http://localhost/a/b", "git@localhost:a/b",
           "https://127.0.0.1/a/b", "ssh://git@10.0.0.5:22/a/b", "https://172.18.1.4/a/b",
           "git@192.168.1.1:a/b", "https://169.254.169.254/a/b", "https://[fe80::1]/a/b",
           "https://[fc00::123]/a/b", "https://[::ffff:127.0.0.1]/a/b", "https://[::1]/a/b",
           "https://2130706433/a/b", "https://127.1/a/b", "https://0x7f000001/a/b",
           "https://localhost./a/b", "https://[broken/a/b", "https://github.com@127.0.0.1/a/b",
           "https://github.com/a/../b", "https://github.com/team/a/b", "https://github.com/a/b?x=1",
           "https://github.com/a/%2fb", "ssh://git@server.local/a/b"]
    for raw in bad:
        for r in (send(c, ADMIN, project="studio", repo=raw),
                  c.post(REPOS, headers=ADMIN, json={"repo": raw}),
                  c.patch(PREFS, headers=ADMIN, json={"default_repo": raw})):
            assert r.status_code == 400 and r.json()["error_code"] == "BAD_REPO", (raw, r.text)
    assert not s.db.one("SELECT 1 FROM tasks")
    assert not s.project_repos("studio")
    assert not s.project_get("studio")["default_repo_name"]
    assert c.post("/v1/projects", headers=ADMIN, json={"name": "bad", "repos": ["file:///tmp/r"]}).status_code == 400
    assert not s.db.one("SELECT 1 FROM projects WHERE name='bad'")
    s.db.run("INSERT INTO project_repos(project,repo,repo_key) VALUES('studio','https://127.0.0.1/a/b','a/b')")
    assert send(c, ADMIN, project="studio", repo="https://127.0.0.1/a/b").status_code == 400
    denied(send(c, ADMIN, project="studio", repo="a/b"))


def test_other_origins_and_dns_change(runtime, monkeypatch):
    s, c = runtime
    setup(s, c)
    addresses = ["8.8.8.8"]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", (ip, 0)) for ip in addresses])
    raw = "https://git.example.org/org/team/repo.git"
    assert c.put(REPOS, headers=ADMIN, json={"repos": [raw]}).is_success
    assert send(c, ADMIN, repo=raw).json()["project"] == "studio"
    for other in ("team/repo", "https://evil.example.org/org/team/repo.git",
                  "https://git.example.org/other/team/repo.git", "https://git.example.org:8443/org/team/repo.git"):
        denied(send(c, ADMIN, project="studio", repo=other))
    addresses.append("10.0.0.1")
    assert c.post(REPOS, headers=ADMIN, json={"repo": "https://github.com/acme/library.git"}).status_code == 400
    assert send(c, ADMIN, project="studio", repo=raw).status_code == 400
    assert c.post(REPOS, headers=ADMIN, json={"repo": "https://example.org/a/b"}).status_code == 400


def test_approval_for_create_replacement_post_and_defaults(runtime):
    s, c = runtime
    web = login(s, c, "member", ["default"])
    made = c.post("/v1/projects", headers=web, json={"name": "studio", "repos": ["acme/live"],
                  "default_repo": "acme/live", "default_push": False}).json()
    assert not made["repos"] and not made["default_repo"] and not made["confirmed_repos"]
    assert made["trusted"] and not made["trust_pending"]
    # A repo approval must not undo the admin's subsequent switch to sandbox.
    assert c.put("/v1/projects/studio/trusted", headers=ADMIN, json={"trusted": False}).is_success
    rid = made["repo_requests"][0]["id"]
    assert not s.repo_project_matches("acme/live")
    denied(send(c, web, project="studio", repo="acme/live"), True)
    assert decide(c, rid, headers=web).status_code == 403
    assert decide(c, rid).is_success
    assert not s.project_get("studio")["trusted"]
    automatic = send(c, web, project="studio", task_type="coding").json()
    assert automatic["repo"] == "acme/live" and automatic["push"] is None
    r = c.put(REPOS, headers=web, json={"repos": ["acme/live", "acme/lib"]})
    assert r.is_success and r.json()["repos"] == ["acme/live"]
    assert c.post(REPOS, headers=web, json={"repo": "git@github.com:Acme/lib.git"}).is_success
    waiting = c.get(PENDING, headers=ADMIN).json()
    assert waiting["count"] == 1 and waiting["requests"][0]["repo"] == "acme/lib"
    denied(send(c, web, project="studio", repo="acme/lib"), True)
    assert decide(c, waiting["requests"][0]["id"], "reject", "尚未授权").is_success
    denied(send(c, web, project="studio", repo="acme/lib"))
    assert c.get("/v1/projects/studio/board", headers=web).json()["repo_requests"][0]["decision_reason"] == "尚未授权"
    assert c.post(REPOS, headers=web, json={"repo": "acme/lib"}).is_success
    assert c.post(REPOS, headers=ADMIN, json={"repo": "acme/lib"}).is_success
    assert c.get(PENDING, headers=ADMIN).json()["count"] == 0
    assert send(c, web, project="studio", repo="acme/lib").is_success
    r = c.patch(PREFS, headers=web, json={"default_repo": "private/new"})
    assert r.json()["default_repo"] == "acme/live"
    denied(send(c, web, project="studio", repo="private/new"), True)
    assert decide(c, r.json()["repo_requests"][0]["id"]).is_success
    assert send(c, web, project="studio", task_type="coding").json()["repo"] == "private/new"
    assert not s.repo_project_matches("private/new")


def test_mcp_pending_then_approved_auto_route(runtime):
    s, c = runtime
    web = login(s, c, "member", ["default"])
    auth = {"Authorization": "Bearer " + c.post("/v1/me/key", headers=web, json={"project": "default"}).json()["key"]}

    async def run():
        async with mcp_runtime(s) as m:
            made, error = mcp_call(m, auth, "create_project", name="studio", repos=["acme/live"])
            assert not error and not made["confirmed_repos"]
            for repo in ("acme/live", "acme/other"):
                out, error = mcp_call(m, auth, "submit_task", prompt="test", project="studio", repo=repo)
                assert error and "REPO_NOT_ASSOCIATED" in str(out)
                assert ("仓库关联待管理员确认" in str(out)) == (repo == "acme/live")
            out, error = mcp_call(m, auth, "submit_task", prompt="test", repo="acme/live")
            assert error and "仓库关联待管理员确认" in str(out)
            assert not s.db.one("SELECT 1 FROM tasks")
            assert decide(c, made["repo_requests"][0]["id"]).is_success
            out, error = mcp_call(m, auth, "submit_task", prompt="test", repo="https://github.com/Acme/LIVE.git")
            assert not error and (out["project"], out["project_from"]) == ("studio", "repo")
            listed, error = mcp_call(m, auth, "list_my_projects")
            p = next(x for x in listed["projects"] if x["name"] == "studio")
            assert p["confirmed_repos"] == ["acme/live"] and p["repo_requests"][0]["status"] == "approved"
    asyncio.run(run())


def test_upgrade_keeps_combinations_defaults_and_routing_once(runtime, monkeypatch):
    s, c = runtime
    setup(s, c)
    # Recreate the old rows without making the historical combinations pass today's admission first.
    db = s.db
    db.run("DELETE FROM meta WHERE key=?", s.project_repositories.MIGRATED)
    db.run("INSERT INTO project_repos(project,repo,repo_key) VALUES('default','acme/live','acme/live')")
    db.run("UPDATE projects SET default_repo_name='acme/default',default_base_ref='main',default_push=1,trusted=1 WHERE name='studio'")
    for n, (name, raw, days) in enumerate((("studio", "git@github.com:acme/live.git", 59),
                                           ("studio", "acme/old", 61), (None, "acme/legacy", 1),
                                           ("studio", "file:///home/a/b", 1))):
        db.run("INSERT INTO tasks(id,kind,status,project,repo,created_at) VALUES(?,'run','succeeded',?,?,?)",
               f"old{n}", name, raw, s.now(-days*86400))
    before = db.all("SELECT * FROM tasks ORDER BY id")
    with monkeypatch.context() as patch:
        upgraded = s.DB(db.path)
        patch.setattr(s, "db", upgraded)
        try:
            assert upgraded.all("SELECT * FROM tasks ORDER BY id") == before
            assert s.project_get("studio")["trusted"] == 1
            assert s.repo_project_matches("acme/live") == ["default"]
            assert send(c, ADMIN, repo="acme/live").json()["project"] == "default"
            for name, raw in (("studio", "git@github.com:acme/live.git"), ("studio", "acme/live"),
                              ("studio", "acme/default"), ("default", "acme/legacy"), ("default", "acme/live")):
                assert send(c, ADMIN, project=name, repo=raw).is_success
            denied(send(c, ADMIN, project="studio", repo="acme/old"))
            auto = send(c, ADMIN, project="studio", task_type="coding").json()
            assert (auto["repo"], auto["base_ref"], auto["push"]) == ("acme/default", "main", "1")
            assert c.delete(REPOS, headers=ADMIN, params={"repo": "acme/live"}).is_success
        finally:
            upgraded.conn.close()
    reopened = s.DB(db.path)
    monkeypatch.setattr(s, "db", reopened)
    denied(send(c, ADMIN, project="studio", repo="acme/live"))


def test_multi_repo_approval_and_default_grant_are_independent(runtime):
    s, c = runtime
    web = setup(s, c)
    created = c.put(REPOS, headers=web, json={"repos": ["acme/one", "acme/two"]}).json()
    assert not created["confirmed_repos"] and len(created["repo_requests"]) == 2
    for item in created["repo_requests"]:
        assert decide(c, item["id"]).is_success
    assert not s.effective_default_repo(s.project_get("studio"))
    assert s.project_get("studio")["default_push"]
    missing = send(c, web, project="studio", task_type="coding").json()
    assert not missing["repo"] and set(missing["repo_hint"]["repos"]) == {"acme/one", "acme/two"}
    requested = c.patch(PREFS, headers=web, json={"default_repo": "acme/third"}).json()
    rid = requested["repo_requests"][0]["id"]
    confirmed = c.patch(PREFS, headers=ADMIN, json={"default_repo": "acme/third"}).json()
    assert "acme/third" in confirmed["confirmed_repos"] and not s.repo_project_matches("acme/third")
    assert decide(c, rid).status_code == 409 and c.get(PENDING, headers=ADMIN).json()["count"] == 0


def test_approval_rechecks_dns_and_rolls_back(runtime, monkeypatch):
    s, c = runtime
    web = setup(s, c)
    ip = "8.8.8.8"
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", (ip, 0))])
    raw = "ssh://git@git.example.org/team/one.git"
    r = c.post(REPOS, headers=web, json={"repo": raw})
    rid = r.json()["repo_requests"][0]["id"]
    ip = "169.254.1.1"
    assert decide(c, rid).status_code == 400
    assert not s.project_repos("studio") and c.get(PENDING, headers=ADMIN).json()["count"] == 1
    assert decide(c, rid, "reject").is_success
    assert not s.project_get("studio")["trusted"]
