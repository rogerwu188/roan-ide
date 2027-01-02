"""member sessions see assigned projects without gaining management rights."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from page_source import chinese

ADMIN = {"Authorization": "Bearer std38-local-test"}
EMAIL = "stone@example.org"


@pytest.fixture
def runtime(tmp_path, monkeypatch, request):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "std38-local-test")
    from server import app as s
    db = s.DB(str(tmp_path / "test.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    c = TestClient(s.app)
    db.run("""INSERT INTO workers(id,name,host,adapters,max_concurrency,status,last_heartbeat_at)
              VALUES('w','w','host','["codex"]',2,'online',?)""", s.now())
    ids = {}
    for p, n in (("p1", 7), ("p2", 99)):
        s.op_project_create(s.ProjectIn(name=p, note="note-" + p))
        assert c.post(f"/v1/projects/{p}/sessions", headers=ADMIN,
                      json=dict(name="dev-" + p, role="job-" + p, display_name="dev-" + p)).status_code == 201
        run = c.post("/v1/tasks", headers=ADMIN, json=dict(project=p, title="title-" + p,
                     prompt="prompt-" + p, session="dev-" + p)).json()
        ids[p] = run["id"]
        db.run("UPDATE tasks SET status='running',worker_id='w',leased_at=? WHERE id=?", s.now(), run["id"])
        assert c.post("/v1/tasks", headers=ADMIN, json=dict(project=p, prompt="ticket-" + p,
                      kind="inbox", target="desk-" + p)).status_code == 201
        db.run("""INSERT INTO task_tokens(task_id,part,project,day,host,adapter,orders,tokens)
                  VALUES(?,0,?,?,'host','codex',1,?)""", run["id"], p, s.now()[:10], n)
        db.run("INSERT INTO project_token_days VALUES(?,?,?)", p, s.now()[:10], n)
    s.storage_stats.record(db, "host", dict(status="ok", shared=42, projects={
        p: dict(bytes=n, top=[dict(name="dir-" + p, bytes=n, modified=1)])
        for p, n in (("p1", 7), ("p2", 99))}), s.now())

    def login(email, role, projects):
        r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role=role, invite=False, projects=projects))
        assert r.status_code == 201 and r.json()["projects"] == projects, r.text
        db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
               s.token_hash(role), s.project(), email, s.now(3600))
        return {"Cookie": s.SESSION_COOKIE + "=" + role, "X-AR-Session": "1"}

    try:
        member = login(EMAIL, "member", getattr(request, "param", ["p1"]))
        yield c, member, login("lead@example.org", "owner", ["p1"]), ids
    finally:
        c.close()
        db.conn.close()


def forbidden(r):
    assert r.status_code == 403 and r.json()["error_code"] == "PROJECT_FORBIDDEN", r.text


def test_reads(runtime):
    c, member, owner, ids = runtime
    for auth in (member, owner):
        data = {}
        for path in ("me", "projects", "project-sessions", "projects/p1/sessions", "tasks", "tasks/" + ids["p1"],
                     "facets", "inbox", "stats", "stats/usage", "storage", "workers", "slots"):
            r = c.get("/v1/" + path, headers=auth)
            assert r.status_code == 200, (path, r.text)
            assert "p2" not in r.text and ids["p2"] not in r.text, (path, r.text)
            data[path] = r.json()
        assert data["me"]["projects"] == ["p1"] and data["me"]["attach_limits"]["max_mb"] > 0
        assert [p["name"] for p in data["projects"]["projects"]] == ["p1"]
        assert len(data["tasks"]["tasks"]) == 2
        assert data["facets"]["targets"] == ["desk-p1"]
        assert [s["name"] for s in data["project-sessions"]["sessions"]] == ["dev-p1"]
        assert [s["target"] for s in data["inbox"]["staff"]] == ["desk-p1"]
        assert c.get("/v1/inbox/desk-p2", headers=auth).json()["tasks"] == []
        assert data["stats"]["running"] == 1
        assert data["stats/usage"]["projects"][0]["gpt"] == sum(data["stats/usage"]["daily"].values()) == 7
        assert [p["bytes"] for p in data["storage"]["projects"]] == [7]
        assert set(data["workers"]) == {"workers"}
        worker = data["workers"]["workers"][0]
        assert worker["running_task_ids"] == [ids["p1"]] and "token" not in worker
        slots = data["slots"]
        busy = [cell["task"] for m in slots["machines"] for g in m["groups"]
                for cell in g["cells"] if cell["state"] == "busy"]
        assert any(t.get("title") == "title-p1" for t in busy)
        assert {"other": True, "color": slots["other_color"]} in busy
        for suffix in ("", "/result", "/events/recent", "/events"):
            assert c.get("/v1/tasks/" + ids["p2"] + suffix, headers=auth).status_code in (403, 404)
        for path in ("tasks", "facets", "inbox", "stats", "stats/usage"):
            forbidden(c.get("/v1/" + path + "?project=p2", headers=auth))
        forbidden(c.get("/v1/projects/p2/sessions", headers=auth))
        for path in ("machines", "machines/host/pool", "settings/attachments", "drain"):
            assert c.get("/v1/" + path, headers=auth).status_code == 403
    assert c.get("/v1/stats", headers=ADMIN).json()["running"] == 2
    for path in ("tasks", "facets", "projects", "project-sessions", "inbox", "slots", "workers", "storage", "stats/usage"):
        assert "p2" in c.get("/v1/" + path, headers=ADMIN).text, path


def test_create_and_manage(runtime):
    c, member, owner, _ = runtime
    for body in (dict(project="p2"), dict(session="p2/dev-p2"), dict(session_key="ps:p2/dev-p2"),
                 dict(kind="inbox", target="desk-p2", project="p2")):
        forbidden(c.post("/v1/tasks", headers=member, json=dict(prompt="test", **body)))
    assert c.post("/v1/tasks", headers=member, json=dict(prompt="test")).json()["project"] == "p1"
    for path, body in (("sessions", dict(name="new", role="review", display_name="p1-review-1")),
                       ("sessions", dict(name="pinned", role="review", display_name="p1-review-2", worker="w", adapter="codex")),
                       ("staff/inbox", dict(target="new", role="review", display_name="p1-review-3"))):
        forbidden(c.post("/v1/projects/p2/" + path, headers=member, json=body))
        assert c.post("/v1/projects/p1/" + path, headers=member, json=body).status_code == 201
    assert c.patch("/v1/projects/p1/staff/inbox/new", headers=member, json=dict(role="edit")).status_code == 403
    assert c.post("/v1/projects/p1/sessions/new/close", headers=member).status_code == 403
    for path in ("clients", "connect/options", "members"):
        assert c.get("/v1/" + path, headers=member).status_code == 403
    assert c.get("/v1/clients", headers=owner).status_code == 200


def test_reassign_and_clear(runtime):
    c, member, _, ids = runtime
    path = "/v1/members/" + EMAIL
    # 称呼 is the member's own; an admin's name change is refused and changes nothing
    r = c.patch(path, headers=ADMIN, json={"name": "Stone"})
    assert r.status_code == 403 and r.json()["error_code"] == "NAME_SELF_ONLY"
    assert c.post("/v1/me/profile", headers=member, json={"name": "Stone"}).json()["name"] == "Stone"
    assert c.patch(path, headers=ADMIN, json={"name": "Stone"}).json()["projects"] == ["p1"]   # unchanged: ignored
    assert c.patch(path, headers=ADMIN, json={"projects": ["missing"]}).status_code == 404
    assert c.patch(path, headers=ADMIN, json={"projects": ["p2"]}).json()["projects"] == ["p2"]
    members = c.get("/v1/members", headers=ADMIN).json()["members"]
    assert next(m for m in members if m["email"] == EMAIL)["projects"] == ["p2"]
    assert c.get("/v1/me", headers=member).json()["projects"] == ["p2"]
    assert c.get("/v1/tasks/" + ids["p1"], headers=member).status_code == 404
    assert c.patch(path, headers=ADMIN, json={"projects": []}).json()["projects"] == []
    for endpoint, field in (("me", "projects"), ("projects", "projects"), ("tasks", "tasks"),
                            ("project-sessions", "sessions"), ("inbox", "staff"), ("facets", "submitters"),
                            ("workers", "workers"), ("stats", "project_usage"), ("stats/usage", "projects"),
                            ("storage", "projects"), ("slots", "projects"), ("slots", "machines")):
        assert c.get("/v1/" + endpoint, headers=member).json()[field] == [], endpoint
    assert c.get("/v1/slots", headers=member).json()["running"] == 0
    forbidden(c.post("/v1/tasks", headers=member, json=dict(prompt="test")))


@pytest.mark.parametrize("runtime", [[]], indirect=True)
def test_member_without_shared_projects(runtime):
    c, member, _, _ = runtime
    workbench = "/v1/me/workbench"
    assert c.get(workbench, headers=member).json()["projects"] == []
    created = c.post("/v1/projects", headers=member, json={"name": "mine"})
    assert created.status_code == 201, created.text
    assert c.get("/v1/me", headers=member).json()["projects"] == ["mine"]
    projects = c.get(workbench, headers=member).json()["projects"]
    assert [(p["name"], p["manage"]) for p in projects] == [("mine", True)]
    task = c.post("/v1/tasks", headers=member, json={"project": "mine", "prompt": "hello"})
    assert task.status_code == 201 and task.json()["project"] == "mine", task.text
    forbidden(c.get("/v1/tasks?project=p1", headers=member))
    forbidden(c.post("/v1/tasks", headers=member, json={"project": "p1", "prompt": "hello"}))


def test_member_page():
    page = chinese((Path(__file__).parents[1] / "server/static/admin.html").read_text(encoding="utf-8"))
    assert "暂无项目，可直接新建。" in page and "想加入别人的项目，请项目负责人添加。" in page
    assert 'body.projects = mPicked($("#mProjects"))' in page
    assert 'patch({ role, projects: projs })' in page
    form = page.split('id="mAdd"', 1)[1].split("</form>", 1)[0]
    assert '<details id="mSharing">' in form and "<summary>共享项目（可选）</summary>" in form
    assert '<button class="primary" type="submit">邀请成员</button>' in form
    assert form.index('id="mEmail"') < form.index('>邀请成员</button>')
    assert form.index('id="mInvite"') < form.index('>邀请成员</button>')
    mast = page.split('id="membersView"', 1)[1].split('id="membersCard"', 1)[0]
    assert 'form="mAdd"' not in mast and ">邀请成员</button>" not in mast
    assert "mInviteOpen" not in page and page.count(">邀请成员</button>") == 1   # one invite button
    assert "分配项目" not in form
    # the sentence now says the creator leads the project
    assert "项目创建者默认为负责人，可共享项目。" in page
    assert r"成员可在工作台创建项目。\n管理员可管理所有项目、成员、终端池和设置。" in page
    assert "成员只能查看勾选的项目" not in page
    assert "未勾选时看不到任何项目" not in page
