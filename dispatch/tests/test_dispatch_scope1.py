"""提交人权限. An admin limits one dispatcher (a key issued to a person) to some of the
projects its owner can use; the server checks it on every request. Synthetic data only (temporary database)."""
import asyncio

from test_case_48_project_display_name import ADMIN, create, runtime  # noqa: F401
from test_case_79_personal_key_projects import issue, mcp_call, mcp_rpc, mcp_runtime, member, send
from page_source import chinese

ALICE, BOB = "alice@example.org", "bob@example.org"


def agent_key(s, email, label=None):
    """A 个人接入密钥 (label None) or a ROAN IDE authorization (label set), as the server issues them."""
    m = s.member_identity(email)
    row, key = s.issue_client_key(m["name"], "submitter", "desktop", "ROAN IDE" if label else None, email, "agent",
                                  owner_email=email, client_label=label)
    return row["id"], {"Authorization": "Bearer " + key}


def projects_of(c, auth):
    return [p["name"] for p in c.get("/v1/projects", headers=auth).json()["projects"]]


def scope(c, cid, projects, auth=ADMIN):
    return c.put(f"/v1/dispatchers/{cid}/projects", headers=auth, json={"projects": projects})


def setup(s, c):
    for n in ("lab", "studio", "vault", "other"):
        create(c, n)
    alice = member(c, s, ALICE, "member", ["lab", "studio", "vault"])
    bob = member(c, s, BOB, "member", ["lab", "other"])
    return alice, bob


def test_two_dispatchers_same_email_are_limited_separately(runtime):
    s, c = runtime
    alice, bob = setup(s, c)
    a_id, a = agent_key(s, ALICE)
    b_id, b = agent_key(s, ALICE, "ROAN IDE · 2026-12-19 10:00")
    _, bob_key = agent_key(s, BOB)
    # not configured: every dispatcher keeps its owner's projects
    assert projects_of(c, a) == projects_of(c, b) == ["lab", "studio", "vault"]

    # the admin page lists both by their own identity, with the owner's email and tool
    d = c.get("/v1/dispatchers", headers=ADMIN).json()
    mine = {v["id"]: v for v in d["dispatchers"] if v["owner_email"] == ALICE}
    assert set(mine) == {a_id, b_id}
    assert mine[a_id]["label"] != mine[b_id]["label"] and "ROAN IDE" in mine[b_id]["tool"]
    assert mine[b_id]["tool"] == "ROAN IDE"
    assert not mine[a_id]["configured"] and mine[a_id]["projects"] == ["lab", "studio", "vault"]

    assert scope(c, a_id, ["lab", "studio"]).is_success
    r = scope(c, b_id, ["vault"])
    assert r.is_success and r.json()["projects"] == ["vault"] and r.json()["configured"]
    # takes effect on the next request of an already connected client
    assert projects_of(c, a) == ["lab", "studio"]
    assert projects_of(c, b) == ["vault"]
    assert projects_of(c, bob_key) == ["lab", "other"]          # another person: untouched

    # an explicit project wins, and lands there
    r = send(c, a, project="studio")
    assert r.is_success, r.text
    assert (r.json()["project"], r.json()["project_from"]) == ("studio", "explicit")
    t = s.db.one("SELECT project FROM tasks WHERE id=?", r.json()["id"])
    assert t["project"] == "studio"
    # outside the authorization: refused, naming only its own projects
    r = send(c, a, project="vault")
    assert r.status_code in (400, 403) and r.json()["error_code"] in ("PROJECT_MISMATCH", "PROJECT_FORBIDDEN")
    assert "vault" not in r.json().get("error_msg", "").replace("无权向该项目提交任务。", "")
    # several projects and no clue: asked to choose, never sent somewhere
    n = s.db.one("SELECT COUNT(*) n FROM tasks")["n"]
    r = send(c, a)
    assert r.status_code == 400 and r.json()["error_code"] == "CLIENT_PROJECT_UNSET"
    assert [p["name"] for p in r.json()["projects"]] == ["lab", "studio"]
    assert s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == n
    # one project: it is the target
    r = send(c, b)
    assert r.is_success and r.json()["project"] == "vault"
    vault_task = r.json()["id"]

    # the other dispatcher's task (another project) is not visible nor continuable
    assert c.get(f"/v1/tasks/{vault_task}", headers=a).status_code in (403, 404)
    r = send(c, a, project="studio", continue_from=vault_task)
    assert r.status_code in (403, 404)
    r = send(c, a, session="vault/x")
    assert r.status_code in (400, 403)
    assert all(t["project"] != "vault" for t in c.get("/v1/tasks", headers=a).json().get("tasks", []))

    # the owner's role and projects are untouched
    m = c.get("/v1/members", headers=ADMIN).json()["members"]
    row = next(x for x in m if x["email"] == ALICE)
    assert row["role"] == "member" and row["projects"] == ["lab", "studio", "vault"]
    # the web session of the member keeps every project
    assert projects_of(c, alice) == ["lab", "studio", "vault"]


def test_explicit_empty_withdraw_and_member_rights(runtime):
    s, c = runtime
    alice, _ = setup(s, c)
    a_id, a = agent_key(s, ALICE)
    # never more than the owner's own projects
    r = scope(c, a_id, ["lab", "other"])
    assert r.status_code == 400 and r.json()["error_code"] == "DISPATCHER_PROJECT_NOT_GRANTED"
    assert not s.db.one("SELECT 1 FROM dispatcher_scopes WHERE client_id=?", a_id)

    # explicitly none
    r = scope(c, a_id, [])
    assert r.is_success and r.json()["configured"] and r.json()["projects"] == []
    assert projects_of(c, a) == []
    assert send(c, a).status_code == 400
    assert send(c, a, project="lab").status_code in (400, 403)

    # 撤回: back to the owner's projects
    r = c.delete(f"/v1/dispatchers/{a_id}/projects", headers=ADMIN)
    assert r.is_success and not r.json()["configured"]
    assert projects_of(c, a) == ["lab", "studio", "vault"]

    # the member loses a project: the dispatcher loses it at once; given back, the authorization holds again
    assert scope(c, a_id, ["studio", "vault"]).is_success
    assert c.patch(f"/v1/members/{ALICE}", headers=ADMIN, json={"projects": ["lab", "vault"]}).is_success
    assert projects_of(c, a) == ["vault"]
    assert send(c, a, project="studio").status_code in (400, 403)
    assert c.patch(f"/v1/members/{ALICE}", headers=ADMIN, json={"projects": ["lab", "studio", "vault"]}).is_success
    assert projects_of(c, a) == ["studio", "vault"]
    # an archived project drops out
    assert c.delete("/v1/projects/vault", headers=ADMIN).status_code in (200, 204)
    assert projects_of(c, a) == ["studio"]
    assert send(c, a).json()["project"] == "studio"
    # removing the member ends every dispatcher of theirs
    assert c.delete(f"/v1/members/{ALICE}", headers=ADMIN).is_success
    assert c.get("/v1/projects", headers=a).status_code in (401, 403)


def test_bound_key_default_shared_key_and_admin_key(runtime):
    s, c = runtime
    alice, _ = setup(s, c)
    # a key bound to lab: lab is its default while authorized
    pk = c.post("/v1/me/key", headers=alice, json={"project": "lab"}).json()
    pauth = {"Authorization": "Bearer " + pk["key"]}
    pid = s.db.one("SELECT id FROM client_keys WHERE client_type='personal' AND owner_email=?", ALICE)["id"]
    assert send(c, pauth).json()["project"] == "lab"
    # default not authorized: its only project instead, and lab is refused
    assert scope(c, pid, ["studio"]).is_success
    r = send(c, pauth)
    assert r.is_success and (r.json()["project"], r.json()["project_from"]) == ("studio", "single")
    assert send(c, pauth, project="lab").status_code == 403
    assert c.get("/v1/me", headers=pauth).json().get("project") is None
    assert c.put("/v1/projects/lab/repos", headers=ADMIN, json={"repos": ["acme/lab"]}).is_success
    # a repo is no way around it: refused where it is not associated, and it stays in studio where it is
    r = send(c, pauth, repo="acme/lab")
    assert r.status_code == 403 and r.json()["error_code"] == "REPO_NOT_ASSOCIATED", r.text
    for project in ("studio", "vault"):
        s.project_repositories.grant(s.db, project, "acme/lab", "acme/lab")
    assert send(c, pauth, repo="acme/lab").json()["project"] == "studio"
    # two authorized, default not among them: asked to choose
    assert scope(c, pid, ["studio", "vault"]).is_success
    r = send(c, pauth)
    assert r.status_code == 400 and r.json()["error_code"] == "CLIENT_PROJECT_UNSET"
    assert send(c, pauth, project="vault").json()["project"] == "vault"
    # authorized again: the original default rules come back
    assert scope(c, pid, ["lab", "vault"]).is_success
    assert send(c, pauth).json()["project"] == "lab"
    assert send(c, pauth, repo="acme/lab", project="vault").json()["project"] == "vault"

    # a shared key of one project (no owner) is not a dispatcher here and stays in its project
    _, shared = issue(c, ADMIN, "lab-bot", "lab")
    assert all(d["owner_email"] for d in c.get("/v1/dispatchers", headers=ADMIN).json()["dispatchers"])
    assert send(c, shared).json()["project"] == "lab"
    assert send(c, shared, project="studio").status_code in (400, 403)

    # an admin's own dispatcher may be limited too; the admin's web session keeps every project
    s.db.run("INSERT INTO members(project,email,name,role,created_at) VALUES(?,?,?,?,?)",
             s.project(), "root@example.org", "Root", "admin", s.now())
    rid, rk = agent_key(s, "root@example.org")
    assert projects_of(c, rk) == ["default", "lab", "other", "studio", "vault"]
    assert scope(c, rid, ["other"]).is_success
    assert projects_of(c, rk) == ["other"]
    assert send(c, rk).json()["project"] == "other"
    assert s.db.one("SELECT role FROM members WHERE email='root@example.org'")["role"] == "admin"


def test_only_admins_see_and_change(runtime):
    s, c = runtime
    alice, bob = setup(s, c)
    a_id, a = agent_key(s, ALICE)
    for who in (alice, bob, a):
        assert c.get("/v1/dispatchers", headers=who).status_code == 403
        assert scope(c, a_id, ["lab"], auth=who).status_code == 403
        assert c.delete(f"/v1/dispatchers/{a_id}/projects", headers=who).status_code == 403
    assert scope(c, "ck_nobody", ["lab"]).status_code == 404
    # the member's own workbench shows their own dispatchers' effective projects; nobody else's
    assert scope(c, a_id, ["studio"]).is_success
    wb = c.get("/v1/me/workbench", headers=alice).json()
    assert [(d["id"], d["projects"]) for d in wb["dispatcher_scopes"]] == [(a_id, ["studio"])]
    assert c.get(f"/v1/me/workbench?email={ALICE}", headers=bob).status_code == 403
    assert c.get("/v1/me/workbench", headers=bob).json()["dispatcher_scopes"] == []


def test_mcp_matches_rest(runtime):
    s, c = runtime
    setup(s, c)
    a_id, a = agent_key(s, ALICE)
    assert scope(c, a_id, ["lab", "studio"]).is_success

    async def via_mcp():
        async with mcp_runtime(s) as m:
            mcp_rpc(m, a, "initialize", protocolVersion="2025-03-26", capabilities={},
                    clientInfo=dict(name="test", version="1"))
            mine, err = mcp_call(m, a, "list_my_projects")
            assert not err and [p["name"] for p in mine["projects"]] == ["lab", "studio"]
            made, err = mcp_call(m, a, "submit_task", prompt="work", project="studio")
            assert not err, made
            assert made["project"] == "studio"
            res, err = mcp_call(m, a, "submit_task", prompt="work", project="vault")
            assert err
            res, err = mcp_call(m, a, "submit_task", prompt="work")
            assert err and "lab" in str(res) and "vault" not in str(res)
            rules, err = mcp_call(m, a, "get_dispatch_rules")
            assert not err and rules["project"] is None
            # revoked in the admin page: the next call already sees it
            assert scope(c, a_id, ["studio"]).is_success
            mine, err = mcp_call(m, a, "list_my_projects")
            assert [p["name"] for p in mine["projects"]] == ["studio"]
            made, err = mcp_call(m, a, "submit_task", prompt="work")
            assert not err and made["project"] == "studio"
    asyncio.run(via_mcp())


def test_admin_page_has_the_entry():
    from pathlib import Path
    html = chinese((Path(__file__).resolve().parents[1] / "server" / "static" / "admin.html").read_text())
    assert "/v1/dispatchers" in html and "提交人权限" in html
    assert 'project: "' in html or "project=" in html   # a copyable example with an explicit project
