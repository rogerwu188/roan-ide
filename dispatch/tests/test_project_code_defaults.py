"""PROJ-CODE-DEFAULTS: a project's default repo / base_ref / push for coding orders sent without them.

Synthetic only: isolated SQLite, generated keys and names; no real worker, repository, site or user data.
"""
import asyncio
import json
import sqlite3

from test_case_48_project_display_name import ADMIN, create, login, runtime  # noqa: F401


def send(c, auth=ADMIN, **body):
    r = c.post("/v1/tasks", headers=auth, json={"prompt": "修改调度逻辑", **body})
    assert r.is_success, r.text
    return r.json()


def prefs(c, name, auth=ADMIN, **body):
    return c.patch(f"/v1/projects/{name}/prefs", headers=auth, json=body)


def setup(c, name="mx", repos=("acme/app",), base="ar-release", push=True, repo=None):
    """repo None: the only associated repository as the default (none with several)."""
    repo = (repos[0] if len(repos) == 1 else "") if repo is None else repo
    p = create(c, name)
    if repos:
        assert c.put(f"/v1/projects/{p['name']}/repos", headers=ADMIN, json={"repos": list(repos)}).is_success
    r = prefs(c, p["name"], default_repo=repo, default_base_ref=base, default_push=push)
    assert r.is_success, r.text
    assert (r.json()["default_repo"], r.json()["default_base_ref"], r.json()["default_push"]) == (repo, base, push)
    return p["name"]


def fields(t):
    return (t["repo"], t["base_ref"], t["push"], t.get("repo_from"), t.get("base_ref_from"), t.get("push_from"))


D = "project_default"


def test_defaults_fill_missing(runtime):
    s, c = runtime
    name = setup(c)
    # task_type given
    t = send(c, project=name, task_type="coding")
    assert fields(t) == ("acme/app", "ar-release", "1", D, D, D)
    assert t["task_type"] == "coding"
    # automatic classification (no task_type, a coding title)
    t = send(c, project=name, title="修复派单 bug")
    assert fields(t) == ("acme/app", "ar-release", "1", D, D, D)
    # stored as given back
    row = s.get_task(t["id"])
    assert (row["repo"], row["base_ref"], row["push"], row["repo_from"]) == ("acme/app", "ar-release", "1", D)


def test_explicit_always_wins(runtime):
    s, c = runtime
    name = setup(c)
    t = send(c, project=name, repo="acme/app", base_ref="feature/x", push="topic/y")
    assert fields(t) == ("acme/app", "feature/x", "topic/y", "explicit", "explicit", "explicit")
    # explicit push=false: no push, and it says so
    t = send(c, project=name, task_type="coding", push=False)
    assert fields(t) == ("acme/app", "ar-release", None, D, D, "explicit")
    # Explicit values cannot select a repository outside this project.
    r = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "修改", "project": name, "repo": "acme/other"})
    assert r.status_code == 403 and r.json()["error_code"] == "REPO_NOT_ASSOCIATED"


def test_not_coding_gets_no_repo_or_push(runtime):
    s, c = runtime
    name = setup(c)
    t = send(c, project=name, task_type="other")
    assert fields(t) == (None, None, None, None, None, None)
    t = send(c, project=name, title="出片 第三集")   # classified other
    assert t["task_type"] == "other" and fields(t) == (None, None, None, None, None, None)
    # an explicit repo on a non-coding order: base_ref follows the project, push does not
    t = send(c, project=name, task_type="other", repo="acme/app")
    assert fields(t) == ("acme/app", "ar-release", None, "explicit", D, None)
    # an inbox ticket is never touched
    r = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "hi", "kind": "inbox", "target": "I1", "project": name})
    if r.is_success:
        assert fields(r.json()) == (None, None, None, None, None, None)


def test_several_or_no_repos(runtime):
    s, c = runtime
    two = setup(c, "two", repos=("acme/app", "acme/lib"))
    t = send(c, project=two, task_type="coding")
    assert fields(t) == (None, None, None, None, None, None)   # which repo is unknown: nothing filled
    assert t["repo_hint"] == {"message": "项目关联了多个仓库，请指定仓库。", "repos": ["acme/app", "acme/lib"]}
    listed = next(x for x in c.get("/v1/projects", headers=ADMIN).json()["projects"] if x["name"] == two)
    assert listed["code_defaults"]["repo"] is None
    assert listed["code_defaults"]["note"] == "项目关联了多个仓库，请指定仓库：acme/app、acme/lib"
    assert "repo_hint" not in send(c, project=two, task_type="other")              # not a coding order
    assert "repo_hint" not in send(c, project=two, repo="acme/app")                 # repo given
    t = send(c, project=two, repo="https://github.com/ACME/lib.git")
    assert fields(t) == ("https://github.com/ACME/lib.git", "ar-release", "1", "explicit", D, D)
    none = setup(c, "bare", repos=())
    t = send(c, project=none, task_type="coding")
    assert fields(t) == (None, None, None, None, None, None) and "repo_hint" not in t


def test_continuation_keeps_inheritance(runtime):
    s, c = runtime
    name = setup(c)
    parent = send(c, project=name, repo="acme/app", base_ref="feature/x", push=False)
    child = send(c, continue_from=parent["id"])
    assert (child["repo"], child["base_ref"], child["push"]) == ("acme/app", "feature/x", None)
    assert (child["repo_from"], child["base_ref_from"], child["push_from"]) == (None, None, None)
    # an explicit value on a continuation is still reported as explicit
    child = send(c, continue_from=parent["id"], base_ref="main")
    assert (child["base_ref"], child["base_ref_from"], child["push"]) == ("main", "explicit", None)


def listed(c, name):
    return next(x for x in c.get("/v1/projects", headers=ADMIN).json()["projects"] if x["name"] == name)


def test_first_repo_turns_defaults_on(runtime):
    s, c = runtime
    # PUT (the /admin 关联仓库 editor)
    p = create(c, "put")["name"]
    assert (listed(c, p)["default_repo"], listed(c, p)["default_push"]) == ("", False)
    assert listed(c, p)["code_defaults"]["note"] == "项目未设置默认仓库，编程任务须指定 repo。"
    assert c.put(f"/v1/projects/{p}/repos", headers=ADMIN, json={"repos": ["acme/app"]}).is_success
    v = listed(c, p)
    assert (v["default_repo"], v["default_base_ref"], v["default_push"]) == ("acme/app", "", True)
    assert v["code_defaults"] == {"repo": "acme/app", "base_ref": None, "push": True, "note": None,
                                  "summary": "仓库 acme/app · 分支 仓库默认分支 · 自动推送"}
    t = send(c, project=p, task_type="coding")
    assert fields(t) == ("acme/app", None, "1", D, None, D)          # base empty: the repository's default branch
    t = send(c, project=p, title="修复派单 bug")                     # automatically classified
    assert fields(t) == ("acme/app", None, "1", D, None, D)
    # the 负责人 turns push off: a later association changes nothing
    assert prefs(c, p, default_push=False).is_success
    assert c.put(f"/v1/projects/{p}/repos", headers=ADMIN, json={"repos": ["acme/app", "acme/lib"]}).is_success
    assert (listed(c, p)["default_repo"], listed(c, p)["default_push"]) == ("acme/app", False)
    # POST (one repository)
    q = create(c, "post")["name"]
    assert c.post(f"/v1/projects/{q}/repos", headers=ADMIN, json={"repo": "acme/q"}).status_code == 201
    assert (listed(c, q)["default_repo"], listed(c, q)["default_push"]) == ("acme/q", True)
    # create_project with repos (the same for MCP create_project); explicit values on create stay as given
    r = c.post("/v1/projects", headers=ADMIN, json={"name": "made", "repos": ["acme/m"]}).json()
    assert (r["default_repo"], r["default_push"]) == ("acme/m", True)
    r = c.post("/v1/projects", headers=ADMIN, json={"name": "kept", "repos": ["acme/k"], "default_push": False}).json()
    assert (r["default_repo"], r["default_push"]) == ("", False)


def test_old_projects_unchanged(runtime):
    s, c = runtime
    p = create(c, "old")
    assert c.put(f"/v1/projects/{p['name']}/repos", headers=ADMIN, json={"repos": ["acme/app"]}).is_success
    assert prefs(c, p["name"], default_repo="", default_push=False).is_success   # cleared by its 负责人
    old = listed(c, p["name"])
    assert (old["default_repo"], old["default_base_ref"], old["default_push"]) == ("", "", False)
    # one repo, all off: exactly as before (no repo, base_ref or push added)
    t = send(c, project=p["name"], task_type="coding")
    assert fields(t) == (None, None, None, None, None, None)
    t = send(c, project=p["name"], repo="acme/app")
    assert fields(t) == ("acme/app", None, None, "explicit", None, None)
    t = send(c, task_type="coding")   # the default project
    assert fields(t) == (None, None, None, None, None, None)
    # base_ref and push on, no default repository: the repo is never filled in
    assert prefs(c, p["name"], default_base_ref="main", default_push=True).is_success
    t = send(c, project=p["name"], task_type="coding")
    assert fields(t) == (None, None, None, None, None, None)
    t = send(c, project=p["name"], repo="acme/app")
    assert fields(t) == ("acme/app", "main", "1", "explicit", D, D)
    # default repository alone: that repository, nothing else
    assert prefs(c, p["name"], default_repo="acme/app", default_base_ref="", default_push=False).is_success
    t = send(c, project=p["name"], task_type="coding")
    assert fields(t) == ("acme/app", None, None, D, None, None)
    # all off again: back to nothing
    r = prefs(c, p["name"], default_repo="").json()
    assert (r["default_repo"], r["default_base_ref"], r["default_push"]) == ("", "", False)
    assert fields(send(c, project=p["name"], task_type="coding")) == (None, None, None, None, None, None)


SAME = ("repo", "base_ref", "push", "task_type", "task_type_from", "require_changes", "require_parent_delivery",
        "branch_repair", "checkout_paths", "checkout_only", "adapter", "kind", "project", "project_from", "resource_class",
        "resource_class_from", "repo_from", "base_ref_from", "push_from")


def test_single_repo_project_without_settings_is_as_before(runtime):
    """One associated repository, all three settings off/empty (turned off by its 负责人). A coding order
    without repo is stored and answered field for field as before this change (no repo, base_ref or push)."""
    s, c = runtime
    p = create(c, "single")
    for name in ("default", p["name"]):
        assert c.put(f"/v1/projects/{name}/repos", headers=ADMIN, json={"repos": ["acme/live"]}).is_success
        assert prefs(c, name, default_repo="", default_push=False).is_success
    # reference: the same order through create_task directly, which never applies project defaults
    for project in ("default", p["name"]):
        for extra in ({"task_type": "coding"}, {"title": "修复派单 bug"}, {}):
            t = send(c, project=project, **extra)
            ref, _ = s.create_task(s.with_project(None, s.TaskIn(prompt="修改调度逻辑", project=project, **extra)))
            got, want = s.get_task(t["id"]), s.get_task(ref["id"])
            assert {k: got.get(k) for k in SAME} == {k: want.get(k) for k in SAME}, extra
            assert (got["repo"], got["base_ref"], got["push"]) == (None, None, None)
            assert (t["repo_from"], t["base_ref_from"], t["push_from"]) == (None, None, None)
            assert t["task_type"] == "coding"


def test_settings_permission_and_validation(runtime):
    s, c = runtime
    name = setup(c)
    owner = login(s, c, "member", [])
    mine = c.post("/v1/projects", headers=owner, json={"name": "mine"})
    assert mine.status_code == 201, mine.text
    mine = mine.json()["name"]
    r = prefs(c, mine, owner, default_base_ref="develop", default_push=True)   # the project's owner
    assert r.is_success, r.text
    assert (r.json()["default_base_ref"], r.json()["default_push"]) == ("develop", True)
    # someone who may not manage the project
    r = prefs(c, name, owner, default_base_ref="main", default_push=False)
    assert r.status_code in (401, 403, 404), r.text
    row = s.db.one("SELECT default_base_ref, default_push FROM projects WHERE name=?", name)
    assert (row["default_base_ref"], row["default_push"]) == ("ar-release", 1)
    # a bad ref is refused and nothing changes
    for bad in ("../x", "a b", "-x", "x.lock", "a..b"):
        assert prefs(c, name, default_base_ref=bad).status_code in (400, 422), bad
    assert s.db.one("SELECT default_base_ref FROM projects WHERE name=?", name)["default_base_ref"] == "ar-release"
    # other settings are not reset by a partial change
    before = c.get("/v1/projects", headers=ADMIN).json()["projects"]
    assert prefs(c, name, default_push=False).is_success
    after = c.get("/v1/projects", headers=ADMIN).json()["projects"]
    b = next(x for x in before if x["name"] == name)
    a = next(x for x in after if x["name"] == name)
    assert a["default_push"] is False and a["default_base_ref"] == "ar-release"
    assert {k: a[k] for k in ("default_adapter", "dispatch_mode", "dispatch_custom", "repos", "default_repo")} == \
        {k: b[k] for k in ("default_adapter", "dispatch_mode", "dispatch_custom", "repos", "default_repo")}


def legacy(s, path, repos=()):
    old = sqlite3.connect(path)
    old.executescript(s.PROJECT_SCHEMA + s.STD76_SCHEMA)
    for name in ("multiagent", "other", "multi", "empty"):
        old.execute("INSERT INTO projects(name,note) VALUES(?, NULL)", (name,))
    for project, repo in repos:
        old.execute("INSERT INTO project_repos(project,repo,repo_key) VALUES(?,?,?)",
                    (project, repo, s.normalize_repo(repo)))
    old.commit()
    old.close()


def code_rows(db):
    return {r["name"]: (r["default_repo"], r["default_repo_name"], r["default_base_ref"], r["default_push"])
            for r in db.all("SELECT name, default_repo, default_repo_name, default_base_ref, default_push FROM projects")}


def repo_table(db):
    return sorted(tuple(r.values()) for r in db.all("SELECT * FROM project_repos"))


sampleproject = "example/roan"


def test_migration_once(runtime, tmp_path):
    s, _ = runtime
    path = str(tmp_path / "legacy.db")
    legacy(s, path, [("default", sampleproject), ("other", "acme/o"), ("multi", "acme/a"), ("multi", "acme/b")])
    old = sqlite3.connect(path)
    old.execute("INSERT INTO projects(name) VALUES('default')")
    before = sorted(old.execute("SELECT * FROM project_repos").fetchall())
    old.commit()
    old.close()
    db = s.DB(path)
    try:
        assert code_rows(db) == {
            "multiagent": (0, sampleproject, "ar-release", 1),   # a default repository, NOT an association
            "default": (0, sampleproject, "", 1),                # its only associated repository, the default branch
            "other": (0, "acme/o", "", 1),
            "multi": (0, "", "", 0), "empty": (0, "", "", 0)}
        assert repo_table(db) == before                    # project_repos exactly as it was
        assert not db.all("SELECT 1 FROM project_repos WHERE project='multiagent'")
        # an admin changes it afterwards
        db.run("""UPDATE projects SET default_repo_name='', default_base_ref='', default_push=0
                  WHERE name IN ('multiagent','other')""")
    finally:
        db.conn.close()
    db = s.DB(path)   # a restart never writes it again
    try:
        rows = code_rows(db)
        assert rows["multiagent"] == rows["other"] == (0, "", "", 0)
        assert repo_table(db) == before
    finally:
        db.conn.close()


def test_migration_keeps_existing_values(runtime, tmp_path):
    s, _ = runtime
    path = str(tmp_path / "legacy2.db")
    legacy(s, path, [("multiagent", "https://github.com/example/roan.git")])
    old = sqlite3.connect(path)
    old.execute("ALTER TABLE projects ADD COLUMN default_base_ref TEXT NOT NULL DEFAULT ''")
    old.execute("UPDATE projects SET default_base_ref='main' WHERE name IN ('multiagent','other')")
    old.execute("INSERT INTO project_repos(project,repo,repo_key) VALUES('other','acme/o','acme/o')")
    old.commit()
    old.close()
    db = s.DB(path)
    try:
        rows = code_rows(db)
        assert rows["multiagent"] == rows["other"] == (0, "", "main", 0)   # already set once: nothing is written
        assert [r["repo"] for r in db.all("SELECT repo FROM project_repos WHERE project='multiagent'")] == \
            ["https://github.com/example/roan.git"]                       # untouched
    finally:
        db.conn.close()


def test_v2_database(runtime, tmp_path):
    """A database where the unreleased v2 migration ran: its switch rows keep working (the only associated
    repository), v3 writes nothing over them, and nothing is associated or removed."""
    s, _ = runtime
    path = str(tmp_path / "v2.db")
    legacy(s, path, [("other", "acme/o"), ("multiagent", sampleproject)])
    db = s.DB(path)   # creates the columns (and runs v3 once)
    db.run("DELETE FROM meta WHERE key=?", s.CODE_DEFAULTS_SEED)
    db.run("UPDATE projects SET default_repo=1, default_repo_name='', default_base_ref='', default_push=1 WHERE name='other'")
    db.run("""UPDATE projects SET default_repo=1, default_repo_name='', default_base_ref='ar-release', default_push=1
              WHERE name='multiagent'""")
    db.run("INSERT INTO meta(key,value) VALUES('seed:project_code_defaults_v2','x')")
    before = repo_table(db)
    db.conn.close()
    db = s.DB(path)
    try:
        rows = code_rows(db)
        assert rows["other"] == (1, "", "", 1) and rows["multiagent"] == (1, "", "ar-release", 1)
        assert repo_table(db) == before
        assert s.effective_default_repo(db.one("SELECT * FROM projects WHERE name='other'"), ["acme/o"]) == "acme/o"
    finally:
        db.conn.close()


def test_routing_by_repo_unchanged(runtime):
    """Hard requirement: default (Example Project) is the only project associated with example/roan; multiagent has
    no association but example/roan as its default repository. An order with only repo=example/roan and
    no project still goes to default, exactly as before; project_repos never changes."""
    from test_case_76_project_routing import agent
    s, c = runtime
    assert c.put("/v1/projects/default/repos", headers=ADMIN, json={"repos": [sampleproject]}).is_success
    multi = create(c, "multiagent")["name"]
    web, auth = agent(s, c, "member", ("default", multi))
    s.db.run("DELETE FROM meta WHERE key=?", s.CODE_DEFAULTS_SEED)   # as on the live database before the migration
    table = repo_table(s.db)

    def routed():
        out = []
        for headers, body in ((ADMIN, {}), (auth, {}), (ADMIN, {"task_type": "coding"}),
                              (auth, {"title": "修复派单 bug"}), (auth, {"repo": "https://github.com/example/roan.git"})):
            t = send(c, headers, **({"repo": sampleproject} | body))
            out.append((t["project"], t["project_from"], t["repo"]))
        return out

    before = routed()
    assert {(p, f) for p, f, _ in before} == {("default", "repo")}
    assert s.repo_project_matches(sampleproject) == ["default"]
    s.db.seed_code_defaults()
    s.db.run("DELETE FROM meta WHERE key=?", s.project_repositories.MIGRATED)
    s.project_repositories.migrate(s.db, s.now)
    assert code_rows(s.db)[multi] == (0, sampleproject, "ar-release", 1)
    assert repo_table(s.db) == table
    assert routed() == before                              # identical, still default
    assert s.repo_project_matches(sampleproject) == ["default"]
    # multiagent: a coding order without repo gets example/roan, ar-release and push
    for headers in (ADMIN, auth):
        t = send(c, headers, project=multi, task_type="coding")
        assert (t["project"],) + fields(t) == (multi, sampleproject, "ar-release", "1", D, D, D)
    t = send(c, auth, project=multi, title="修复派单 bug")
    assert fields(t) == (sampleproject, "ar-release", "1", D, D, D)
    # base_ref also for an explicit repo equal to the default repository (not associated)
    t = send(c, auth, project=multi, repo=sampleproject)
    assert fields(t) == (sampleproject, "ar-release", "1", "explicit", D, D)
    # a non-coding order: nothing
    assert fields(send(c, auth, project=multi, task_type="other")) == (None, None, None, None, None, None)
    # any setting change, on either project, leaves project_repos and routing alone
    for name, body in ((multi, {"default_repo": "acme/other"}), (multi, {"default_repo": sampleproject}),
                       (multi, {"default_repo": ""}), (multi, {"default_repo": sampleproject, "default_push": False}),
                       ("default", {"default_repo": "", "default_base_ref": "main"}),
                       ("default", {"default_repo": sampleproject, "default_base_ref": "", "default_push": True})):
        assert prefs(c, name, **body).is_success, body
        assert repo_table(s.db) == table, body
    assert routed() == before
    assert s.repo_project_matches(sampleproject) == ["default"]
    assert listed(c, multi)["repos"] == [] and listed(c, multi)["default_repo"] == sampleproject
    assert prefs(c, multi, default_repo="not a repo").status_code in (400, 422)


def test_fresh_database_without_multiagent(runtime):
    s, _ = runtime
    assert not s.db.one("SELECT 1 FROM projects WHERE name='multiagent'")
    assert not s.db.all("SELECT 1 FROM project_repos")


def mcp(s, name, args):
    from server import mcp_app
    token = mcp_app.CURRENT_USER.set(s.bearer_user("local-std48"))
    try:
        res = asyncio.run(s.mcp_server.call_tool(name, args))
    finally:
        mcp_app.CURRENT_USER.reset(token)
    assert not (getattr(res, "is_error", False) or getattr(res, "isError", False)), res.content[0].text
    return getattr(res, "structured_content", None) or json.loads(res.content[0].text)


def test_mcp_lists_and_submits(runtime):
    s, c = runtime
    name = setup(c)
    for tool in ("list_my_projects", "list_projects"):
        listed = {p["name"]: p for p in mcp(s, tool, {})["projects"]}
        assert (listed[name]["default_repo"], listed[name]["default_base_ref"], listed[name]["default_push"]) == \
            ("acme/app", "ar-release", True)
        assert (listed["default"]["default_repo"], listed["default"]["default_base_ref"],
                listed["default"]["default_push"]) == ("", "", False)
        assert listed[name]["code_defaults"]["summary"] == "仓库 acme/app · 分支 ar-release · 自动推送"
    t = mcp(s, "submit_task", {"prompt": "修改调度逻辑", "project": name, "task_type": "coding"})
    assert fields(t) == ("acme/app", "ar-release", "1", D, D, D)
    t = mcp(s, "submit_task", {"prompt": "修改调度逻辑", "project": name, "repo": "acme/app", "push": False})
    assert fields(t) == ("acme/app", "ar-release", None, "explicit", D, "explicit")
    tools = asyncio.run(s.mcp_server.list_tools())
    desc = next(t for t in tools if t.name == "submit_task").description
    assert "项目设了默认仓库、基础分支和推送时可以不带这三项" in desc
    rule = "编程任务只要说明项目，仓库和分支由项目自带；不要自己猜仓库地址或分支名"
    assert rule in desc
    rules = mcp(s, "get_dispatch_rules", {"project": name})["rules"]
    assert rule in rules and "本项目编程单默认：仓库 acme/app · 分支 ar-release · 自动推送" in rules
