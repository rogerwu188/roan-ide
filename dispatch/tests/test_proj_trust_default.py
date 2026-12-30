"""New projects have full access unless a site admin explicitly chooses the sandbox.
Exercise both sites with temporary SQLite, synthetic credentials and no live worker."""
import asyncio
import sqlite3

import pytest

from test_case_48_project_display_name import ADMIN, login, runtime  # noqa: F401
from test_case_79_personal_key_projects import mcp_call, mcp_rpc, mcp_runtime

WORKER = {"Authorization": "Bearer local-worker-ptd"}
MIRROR = "samplesite.roan.example.com"


def row(s, key):
    return s.db.one("SELECT trusted, creator_email, reserved_slots, concurrency_limit FROM projects WHERE name=?", key)


def listed(c):
    return {p["name"]: p["trusted"] for p in c.get("/v1/projects", headers=ADMIN).json()["projects"]}


@pytest.mark.parametrize("host", [None, MIRROR])
def test_every_entry_defaults_to_full_access(runtime, monkeypatch, host):
    s, c = runtime
    if host:
        monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", host)
    else:
        monkeypatch.delenv("AGENT_RUNTIME_PUBLIC_HOST", raising=False)
    admin, owner, member = (login(s, c, r, ["default"]) for r in ("admin", "owner", "member"))
    assert listed(c)["default"] is True
    made = {}

    def post(label, headers, body):
        r = c.post("/v1/projects", headers=headers, json=body)
        assert r.status_code == 201, (label, r.text)
        assert r.json()["trusted"] is True and r.json()["access_mode"] == "full", label
        assert not r.json()["trust_pending"] and not r.json()["can_request_trust"], label
        made[label] = r.json()["name"]

    post("admin-key", ADMIN, {"name": "k-admin"})
    post("admin-web", admin, {"name": "w-admin"})
    post("owner-web", owner, {"name": "w-owner"})
    post("member-web", member, {"name": "w-member"})
    post("member-cn", member, {"name": "成员中文项目"})
    # Even an admin's old client may always serialize its former default.
    post("admin-legacy", admin, {"name": "w-admin-f", "trusted": False})
    post("admin-key-legacy", ADMIN, {"name": "k-admin-f", "trusted": False})
    post("owner-false", owner, {"name": "w-owner-f", "trusted": False})
    post("owner-true", owner, {"name": "w-owner-t", "trusted": True})
    post("owner-sandbox", owner, {"name": "w-owner-s", "access_mode": "sandbox"})
    post("member-sandbox", member, {"name": "w-member-s", "access_mode": "sandbox"})
    post("member-says-false", member, {"name": "w-member-f", "trusted": False})
    post("member-says-true", member, {"name": "w-member-t", "trusted": True})
    personal = c.post("/v1/me/key", headers=member, json={"project": made["member-web"]}).json()["key"]
    post("personal-key", {"Authorization": "Bearer " + personal}, {"name": "pk-member"})
    _, agent = s.issue_client_key("agent", "submitter", None, None, "member@example.org", "agent",
                                  owner_email="member@example.org")
    post("agent-key", {"Authorization": "Bearer " + agent}, {"name": "ag-member"})

    async def via_mcp():
        async with mcp_runtime(s) as m:
            tools = mcp_rpc(m, ADMIN, "tools/list")["tools"]
            spec = next(t for t in tools if t["name"] == "create_project")
            fields = spec["inputSchema"]["properties"]
            assert fields["access_mode"]["default"] == "full" and fields["trusted"]["default"] is True
            assert "默认完全访问" in spec["description"]
            auth = {"Authorization": "Bearer " + personal}
            for name, headers, args in [
                ("mcp", auth, {}), ("mcp-member", auth, {"trusted": False, "access_mode": "sandbox"}),
                ("mcp-admin", ADMIN, {}), ("mcp-legacy", ADMIN, {"trusted": False}),
            ]:
                project, err = mcp_call(m, headers, "create_project", name=name, **args)
                assert not err and project["access_mode"] == "full" and not project["trust_pending"]
                made[name] = project["name"]
            closed, err = mcp_call(m, ADMIN, "create_project", name="mcp-closed", access_mode="sandbox")
            assert not err and closed["access_mode"] == "sandbox" and not closed["trusted"]

    asyncio.run(via_mcp())
    closed = c.post("/v1/projects", headers=admin, json={"name": "closed", "access_mode": "sandbox", "trusted": True})
    assert closed.status_code == 201 and closed.json()["access_mode"] == "sandbox"
    assert not closed.json()["trusted"] and not closed.json()["trust_pending"]
    assert c.get("/v1/project-requests", headers=admin).json()["count"] == 0
    made["internal"] = s.op_project_create(s.ProjectIn(name="op-direct"))["name"]

    now = listed(c)
    assert now["closed"] is False and now["mcp-closed"] is False
    for label, key in made.items():
        assert row(s, key)["trusted"] == 1, label
        assert now[key] is True, label
    # everything else stays as before: creator, ownership, 保底, concurrency limit
    limit = s.project_limits().concurrency_limit
    for label in ("member-web", "personal-key", "agent-key", "mcp"):
        r = row(s, made[label])
        assert (r["creator_email"], r["reserved_slots"], r["concurrency_limit"]) == ("member@example.org", 0, limit), label
        assert s.db.one("SELECT 1 FROM member_projects WHERE email=? AND pname=?", "member@example.org", made[label])
    assert row(s, made["owner-web"])["creator_email"] == "owner@example.org" and row(s, made["owner-web"])["reserved_slots"] == 0
    for label in ("admin-key", "internal"):
        assert row(s, made[label])["creator_email"] is None and row(s, made[label])["reserved_slots"] == s.slotmod.RESERVED_DEFAULT
    assert row(s, made["admin-web"])["reserved_slots"] == s.slotmod.RESERVED_DEFAULT


def test_existing_projects_untouched(runtime, tmp_path, monkeypatch):
    """Rows already in the database (an old sandboxed one, one an admin switched off) keep trusted=0 through a
    restart (schema migration), rename, archive and restore; running tasks are not touched."""
    s, c = runtime
    for key in ("old-sandbox", "closed"):
        assert c.post("/v1/projects", headers=ADMIN, json={"name": key}).status_code == 201
    s.db.run("UPDATE projects SET trusted=0 WHERE name='old-sandbox'")              # as written by the old rule
    assert c.put("/v1/projects/closed/trusted", headers=ADMIN, json={"trusted": False}).is_success
    s.db.run("INSERT INTO tasks(id,status,project,lease_expires_at) VALUES('t-run','running','closed',?)", s.now(900))
    before = s.db.one("SELECT * FROM tasks WHERE id='t-run'")
    path = s.db.path if hasattr(s.db, "path") else str(tmp_path / "test.db")
    for _ in range(2):   # restart: schema init / migrations run again over the same file
        s.db.conn.close()
        monkeypatch.setattr(s, "db", s.DB(path))
    assert listed(c)["old-sandbox"] is False and listed(c)["closed"] is False
    assert c.put("/v1/projects/closed/display-name", headers=ADMIN, json={"display_name": "改名后"}).is_success
    assert c.post("/v1/projects/old-sandbox/archive", headers=ADMIN).is_success
    assert c.post("/v1/projects/old-sandbox/restore", headers=ADMIN).is_success
    assert c.patch("/v1/projects/closed/prefs", headers=ADMIN, json={"dispatch_mode": "pool"}).is_success
    assert {k: row(s, k)["trusted"] for k in ("old-sandbox", "closed")} == {"old-sandbox": 0, "closed": 0}
    assert s.db.one("SELECT * FROM tasks WHERE id='t-run'") == before


@pytest.mark.parametrize("old_default", [0, 1])
def test_legacy_file_restart_keeps_values(tmp_path, monkeypatch, old_default):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    from server import app as s
    path = str(tmp_path / "legacy.db")
    # Real pre-upgrade table default and stored values, including the site's default project.
    with sqlite3.connect(path) as legacy:
        legacy.execute(f"""CREATE TABLE projects(name TEXT PRIMARY KEY, note TEXT, created_at TEXT,
                         archived_at TEXT, trusted INT NOT NULL DEFAULT {old_default})""")
        legacy.execute("INSERT INTO projects(name) VALUES('default')")
        legacy.execute("INSERT INTO projects(name,created_at,trusted) VALUES('sbx',?,0),('open',?,1)", (s.now(), s.now()))
    legacy.close()
    again = s.DB(path)
    try:
        monkeypatch.setattr(s, "db", again)
        assert s.op_project_create(s.ProjectIn(name="new", trusted=False), admin=True)["trusted"]
        assert {r["name"]: r["trusted"] for r in again.all("SELECT name,trusted FROM projects")} == \
            {"default": old_default, "sbx": 0, "open": 1, "new": 1}
    finally:
        again.conn.close()


@pytest.mark.parametrize("host", [None, MIRROR])
def test_only_admin_can_switch(runtime, monkeypatch, host):
    s, c = runtime
    if host:
        monkeypatch.setenv("AGENT_RUNTIME_PUBLIC_HOST", host)
    admin = login(s, c, "admin", [])
    owner, member = login(s, c, "owner", ["default"]), login(s, c, "member", ["default"])
    key = c.post("/v1/projects", headers=member, json={"name": "mine"}).json()["name"]
    s.set_member_projects("owner@example.org", [key], "admin")
    personal = c.post("/v1/me/key", headers=member, json={"project": key}).json()["key"]
    _, agent = s.issue_client_key("agent", "submitter", None, None, "member@example.org", "agent",
                                  owner_email="member@example.org")
    url = f"/v1/projects/{key}/trusted"
    if host:
        # An admin key from the primary site has no authority on a separately configured mirror.
        monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "local-mirror-key")
        assert c.put(url, headers=ADMIN, json={"trusted": False}).status_code == 401
    for value in (False, True):
        for h in (member, owner, {"Authorization": "Bearer " + personal}, {"Authorization": "Bearer " + agent}):
            assert c.put(url, headers=h, json={"trusted": value}).status_code == 403
        # Project preferences never carry the access switch.
        assert c.patch(f"/v1/projects/{key}/prefs", headers=member, json={
            "trusted": value, "access_mode": "full" if value else "sandbox", "dispatch_mode": "pool"}).is_success
        assert c.put(f"/v1/projects/{key}/display-name", headers=member, json={"display_name": f"label-{value}"}).is_success
        assert bool(row(s, key)["trusted"]) is not value
        assert c.put(url, headers=admin, json={"trusted": value}).is_success
        assert bool(row(s, key)["trusted"]) is value


def register(c, host, mode):
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", adapters=["codex"],
                                                        features=["subdir"], trust_mode=mode))
    assert r.is_success, r.text


def lease(c, wid):
    return c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid}).json()["task"]


def test_admin_sandbox_applies_to_next_task_and_machine_gate_holds(runtime, monkeypatch):
    s, c = runtime
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "local-worker-ptd")
    monkeypatch.setenv("AGENT_RUNTIME_TRUST_HOSTS", "one, two")
    member = login(s, c, "member", ["default"])
    key = c.post("/v1/projects", headers=member, json={"name": "fresh"}).json()["name"]
    register(c, "one", "internal")
    register(c, "two", "sandbox")
    register(c, "three", "internal")   # not in AGENT_RUNTIME_TRUST_HOSTS

    def send():
        r = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "synthetic", "project": key})
        assert r.is_success, r.text
        return r.json()["id"]

    # No request or admin grant. The host allow list still applies.
    t1 = send()
    got = lease(c, "one:w")
    assert got["id"] == t1 and got["trusted"] is True
    # a machine not on the allow list is still told no
    t2 = send()
    got = lease(c, "three:w")
    assert got["id"] == t2 and got["trusted"] is False
    # a sandbox machine is told yes but its own switch keeps it sandboxed
    t3 = send()
    got = lease(c, "two:w")
    assert got["id"] == t3 and got["trusted"] is True
    from common import trust
    with monkeypatch.context() as m:   # what that machine's worker does with it (its worker.env says sandbox)
        m.setattr(trust.config, "get", lambda k, d=None: "sandbox" if k == "AGENT_RUNTIME_TRUST_MODE" else d)
        assert trust.task_mode(got) == ("sandbox", "machine")
    # admin switches the project to sandbox: the next task is leased untrusted even on the 放权 machine;
    # the already-leased task's row is not rewritten
    before = s.db.one("SELECT status, worker_id FROM tasks WHERE id=?", t1)
    assert c.put(f"/v1/projects/{key}/trusted", headers=ADMIN, json={"trusted": False}).is_success
    t4 = send()
    got = lease(c, "one:w")
    assert got["id"] == t4 and got["trusted"] is False
    assert s.db.one("SELECT status, worker_id FROM tasks WHERE id=?", t1) == before
