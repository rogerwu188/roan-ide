"""linking a repository asks the terminals at once; who has to do what; 重新检查; orders nobody may run."""
import subprocess
import threading
import time

import pytest
from fastapi.testclient import TestClient

ADMIN = {"Authorization": "Bearer admin22"}
WORKER = {"Authorization": "Bearer worker22"}
REPO = "https://github.com/Acme/Private-Repo"
FEATURES = ["slots", "prep", "repo_check"]


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin22")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker22")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    from server import app as s, project_repositories
    monkeypatch.setattr(project_repositories.socket, "getaddrinfo",
                        lambda *a, **k: [(2, 1, 6, "", ("140.82.112.3", 443))])
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "db")), raising=False)
    c = TestClient(s.app, headers=ADMIN)
    s.op_project_create(s.ProjectIn(name="studio"))
    yield s, c
    c.close()
    s.db.conn.close()


def register(s, c, host, num=None, features=FEATURES):
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", max_concurrency=10,
               adapters=["claude_code", "codex"], features=features))
    assert r.is_success, r.text
    if num is not None:
        s.db.run("INSERT OR REPLACE INTO machines(host,num) VALUES(?,?)", host, num)


def poll(c, host, wait=0):
    r = c.post("/w/repo-checks", headers=WORKER, json={"worker_id": host + ":w", "wait": wait})
    assert r.is_success, r.text
    return r.json()["checks"]


def reply(c, host, status, **kw):
    checks = poll(c, host)
    for check in checks:
        r = c.post("/w/repo-checks/answer", headers=WORKER,
                   json=dict(worker_id=host + ":w", ticket=check["ticket"], status=status, **kw))
        assert r.json() == {"ok": True}
    return [check["repo"] for check in checks]


def link(c, repo=REPO):
    r = c.post("/v1/projects/studio/repos", json={"repo": repo})
    assert r.status_code == 201, r.text


def access(c, repo=REPO):
    r = c.get("/v1/repo-access", params={"repo": repo, "project": "studio"})
    assert r.is_success, r.text
    return r.json()


def submit(c, **kw):
    r = c.post("/v1/tasks", json=dict(prompt="改代码", project="studio", repo=REPO, **kw))
    assert r.is_success, r.text
    return r.json()


def lease(c, host):
    return c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": host + ":w"}).json()["task"]


def recheck(c, **kw):
    return c.post("/v1/repo-access/recheck", json=dict(repo=REPO, project="studio", **kw))


def later(s, seconds):
    s.db.run("UPDATE repo_checks SET next_at=? WHERE next_at IS NOT NULL", s.now(seconds))


def test_nobody_has_access_then_granted(runtime):
    s, c = runtime
    for host, num in (("one", 1), ("two", 2), ("three", 3)):
        register(s, c, host, num)
    link(c)
    assert access(c)["state"] == "checking"
    assert reply(c, "one", "denied", step="invite", login="acme-bot") == [REPO]
    reply(c, "two", "denied", step="accept", login="other-bot")
    reply(c, "three", "denied", step="invite", login="acme-bot")
    seen = access(c)
    assert (seen["state"], seen["ok"], seen["denied"]) == ("denied", 0, 3)
    assert seen["settings_url"] == "https://github.com/Acme/Private-Repo/settings/access"
    assert [(a["login"], a["machines"], a["accept"]) for a in seen["accounts"]] == [
        ("acme-bot", ["示例工位", "示例工位"], False), ("other-bot", ["示例工位"], True)]

    order = submit(c)   # not queued, not handed out, not tried once
    assert (order["status"], order["error_code"], order["attempt"]) == ("failed", "REPO_AUTH", 0)
    for text in ("终端无仓库访问权限", "打开 https://github.com/Acme/Private-Repo/settings/access",
                 "选择 Add people", "acme-bot（示例工位、示例工位）", "other-bot（示例工位）", "授予 Write 权限", "对方接受邀请后", "重新检查"):
        assert text in order["error_msg"]
    assert order["repo_access"]["state"] == "denied"
    detail = c.get("/v1/tasks/" + order["id"]).json()
    assert detail["repo_access"]["accounts"] and detail["failure"]["text"] == "终端无仓库访问权限"
    assert lease(c, "one") is None

    assert recheck(c).json()["state"] == "checking"
    assert not s.db.all("SELECT * FROM repo_denials")
    for host in ("one", "two", "three"):
        reply(c, host, "ok")
    assert (access(c)["state"], access(c)["ok"]) == ("ok", 3)
    order = submit(c)
    assert order["status"] == "queued" and "repo_access" not in order
    assert lease(c, "one")["id"] == order["id"]


def test_some_have_access(runtime):
    s, c = runtime
    register(s, c, "one", 1)
    register(s, c, "two", 2)
    link(c)
    reply(c, "one", "denied", step="invite", login="acme-bot")
    reply(c, "two", "ok")
    seen = access(c)
    assert (seen["state"], seen["ok"], seen["denied"]) == ("partial", 1, 1)
    order = submit(c)
    assert order["status"] == "queued"
    assert lease(c, "one") is None
    assert lease(c, "two")["id"] == order["id"]


def test_queued_order_ends_when_the_last_terminal_is_refused(runtime):
    s, c = runtime
    register(s, c, "one", 1)
    link(c)
    order = submit(c)
    assert order["status"] == "queued"   # an unfinished check never holds up a submission
    reply(c, "one", "denied", step="invite", login="acme-bot")
    assert s.get_task(order["id"])["error_code"] == "REPO_AUTH"


def test_not_logged_in(runtime):
    s, c = runtime
    register(s, c, "one", 1)
    register(s, c, "two", 2)
    link(c)
    reply(c, "one", "denied", step="login")
    reply(c, "two", "denied", step="invite", login="acme-bot")
    seen = access(c)
    assert [(m["label"], m["step"], m["login"]) for m in seen["machines"]] == [
        ("示例工位", "login", None), ("示例工位", "invite", "acme-bot")]
    assert seen["manual"] == "1.5"
    assert "示例工位尚未登录 GitHub" in submit(c)["error_msg"]


def test_automatic_recheck_every_five_minutes(runtime):
    s, c = runtime
    register(s, c, "one", 1)
    link(c)
    reply(c, "one", "denied", step="invite", login="acme-bot")
    row = s.db.one("SELECT next_at FROM repo_checks")
    assert s.now(280) < row["next_at"] <= s.now(300)
    assert poll(c, "one") == []
    later(s, -1)
    assert access(c)["state"] == "denied"   # the last answer stays on the page during an automatic check
    assert reply(c, "one", "ok") == [REPO]
    assert not s.db.all("SELECT * FROM repo_denials")
    assert lease(c, "one") is None and submit(c)["status"] == "queued" and lease(c, "one")
    assert s.db.one("SELECT next_at FROM repo_checks")["next_at"] is None   # a yes is kept
    link(c, "Acme/other")
    assert reply(c, "one", "ok") == ["Acme/other"]


def test_task_refusal_is_a_record_too(runtime):
    s, c = runtime
    register(s, c, "one", 1)
    link(c)
    reply(c, "one", "ok")
    order = submit(c)
    lease(c, "one")
    r = c.post(f"/w/tasks/{order['id']}/complete", headers=WORKER, json=dict(
        worker_id="one:w", status="failed", error_code="REPO_AUTH", result={}))
    assert r.json()["status"] == "failed" and access(c)["state"] == "denied"
    assert reply(c, "one", "denied", step="invite", login="acme-bot") == [REPO]   # the account is not known yet
    assert c.get("/v1/tasks/" + order["id"]).json()["repo_access"]["accounts"][0]["login"] == "acme-bot"
    s.repo_access.refused(s, "one:w", REPO)
    assert poll(c, "one") == []                                                   # known now: the usual pace


def test_no_network_changes_nothing(runtime):
    s, c = runtime
    register(s, c, "one", 1)
    link(c)
    reply(c, "one", "error")
    assert access(c)["state"] == "error" and submit(c)["status"] == "queued"
    recheck(c)
    reply(c, "one", "denied", step="invite", login="acme-bot")
    later(s, -1)
    reply(c, "one", "error")
    seen = access(c)
    assert seen["state"] == "denied" and seen["accounts"][0]["login"] == "acme-bot"


def test_denials_from_before_the_upgrade(runtime):
    s, c = runtime
    register(s, c, "one", 1)
    link(c)
    s.db.run("DELETE FROM repo_checks")
    s.db.run("INSERT INTO repo_denials VALUES(?,?,?)", "one:w", s.normalize_repo(REPO), s.now(80000))
    assert access(c)["state"] == "denied"
    assert reply(c, "one", "ok") == [REPO]
    assert not s.db.all("SELECT * FROM repo_denials")


def test_late_and_foreign_answers_are_dropped(runtime):
    s, c = runtime
    register(s, c, "one", 1)
    register(s, c, "two", 2)
    link(c)
    old = poll(c, "one")[0]["ticket"]
    recheck(c)
    for host, ticket in (("one", old), ("two", old)):
        r = c.post("/w/repo-checks/answer", headers=WORKER, json=dict(
            worker_id=host + ":w", ticket=ticket, status="denied"))
        assert r.json() == {"ok": False}
    assert access(c)["state"] == "checking"


def test_only_a_user_name_is_kept(runtime):
    s, c = runtime
    register(s, c, "one", 1)
    link(c)
    reply(c, "one", "denied", step="invite", login="someone@example.invalid")
    assert access(c)["accounts"] == []
    recheck(c)
    reply(c, "one", "denied", step="rm -rf", login="ghp_example")
    assert access(c)["accounts"] == [] and access(c)["machines"][0]["step"] is None


def test_older_terminals_and_other_hosts(runtime):
    s, c = runtime
    register(s, c, "one", 1, ["slots", "prep"])
    link(c)
    assert (access(c)["state"], access(c)["outdated"]) == ("unchecked", 1)
    assert submit(c)["status"] == "queued"
    register(s, c, "one", 1)
    link(c, "https://git.example.com/team/app")
    reply(c, "one", "denied")
    assert access(c, "https://git.example.com/team/app")["settings_url"] is None


def test_private_terminal_is_only_on_the_admins_map(runtime):
    s, c = runtime
    register(s, c, "one", 1)
    link(c)
    reply(c, "one", "denied", step="login")
    s.db.run("INSERT INTO pool_audit(host,state,members,actor,at) VALUES('one','private','[]','admin',?)", s.now())
    assert access(c)["machines"] == []
    short = c.get("/v1/repo-access", params={"repo": "acme/private-repo"}).json()   # as the 工位图 names it
    assert short["repo"] == REPO and short["machines"][0]["step"] == "login"


def test_default_repository_and_unlinking(runtime):
    s, c = runtime
    register(s, c, "one", 1)
    assert c.patch("/v1/projects/studio/prefs", json={"default_repo": REPO}).is_success
    assert reply(c, "one", "ok") == [REPO]
    assert c.request("DELETE", "/v1/projects/studio/repos", params={"repo": REPO}).is_success
    assert not s.db.all("SELECT * FROM repo_checks")


def test_who_may_press_the_button(runtime):
    s, c = runtime
    from fastapi import HTTPException
    register(s, c, "one", 1)
    link(c)
    s.op_project_create(s.ProjectIn(name="other"))
    member = {"role": "member", "email": "m@example.invalid", "name": "m", "via": "session", "projects": ["studio"]}
    lead = member | {"role": s.OWNER}
    try:
        with pytest.raises(HTTPException) as refused:
            s.manager_auth(member)
        assert refused.value.status_code == 403
        s.app.dependency_overrides[s.api_auth] = lambda: member
        assert recheck(c).status_code == 403
        assert access(c)["state"] == "checking"   # a member sees the result and the steps
        s.app.dependency_overrides[s.api_auth] = lambda: lead
        assert recheck(c).is_success
        assert c.post("/v1/repo-access/recheck", json={"repo": REPO, "project": "other"}).status_code == 403
        assert c.post("/v1/repo-access/recheck", json={"repo": "a/b", "project": "studio"}).status_code == 404
        assert c.post("/v1/repo-access/recheck", json={"repo": REPO}).status_code == 403   # any repository: admins
    finally:
        s.app.dependency_overrides.clear()
    assert c.post("/v1/repo-access/recheck", json={"repo": REPO}).is_success


def test_a_waiting_terminal_hears_within_a_second(runtime):
    s, c = runtime
    register(s, c, "one", 1)
    got = []
    t = threading.Thread(target=lambda: got.append((poll(TestClient(s.app), "one", 20), time.monotonic())))
    t.start()
    time.sleep(1.5)
    assert not got
    began = time.monotonic()
    link(c)
    t.join(25)
    assert got and got[0][0][0]["repo"] == REPO and got[0][1] - began < 2


# ---- the terminal's side

def test_look(monkeypatch):
    from worker import repo_check
    said = []

    def git(args, timeout):
        assert args[0] == "ls-remote" and timeout <= 15
        return said.pop(0)
    monkeypatch.setattr(repo_check.prep, "_git", git)
    said[:] = [(0, "")]
    assert repo_check.look(REPO) == "ok"
    said[:] = [(128, "remote: Repository not found.")]
    assert repo_check.look(REPO) == "denied"
    said[:] = [(124, "git ls-remote timed out")]
    assert repo_check.look(REPO) == "error"
    said[:] = [(128, "could not read Username"), (128, "ssh: connect to host github.com port 22: timed out")]
    assert repo_check.look("acme/private-repo") == "denied"
    said[:] = [(128, "Repository not found"), (0, "")]
    assert repo_check.look("acme/private-repo") == "ok"


def test_what_is_undone(monkeypatch):
    from worker import repo_check
    replies = {}

    def gh(*args):
        return replies.get(args[1].split("?")[0])
    done = lambda out="", rc=0, err="": subprocess.CompletedProcess([], rc, out, err)
    monkeypatch.setattr(repo_check, "_gh", gh)
    monkeypatch.setattr(repo_check, "ssh_login", lambda: None)
    monkeypatch.setattr(repo_check, "look", lambda *a: "denied")
    assert repo_check.check(REPO) == {"status": "denied", "step": "login"}   # no gh, no key
    replies["user"] = done(rc=4, err="To get started with GitHub CLI, please run:  gh auth login")
    assert repo_check.check(REPO)["step"] == "login"
    replies["user"] = done(rc=1, err="error connecting to api.github.com")
    assert repo_check.check(REPO) == {"status": "denied", "login": None, "step": None}
    replies["user"] = done("acme-bot\n")
    replies["user/repository_invitations"] = done("[]")
    assert repo_check.check(REPO) == {"status": "denied", "login": "acme-bot", "step": "invite"}
    replies["user/repository_invitations"] = done('["Acme/Private-Repo"]')
    assert repo_check.check(REPO)["step"] == "accept"
    replies["user/repository_invitations"] = done(rc=1)
    assert repo_check.check(REPO)["step"] is None
    monkeypatch.setattr(repo_check, "look", lambda *a: "ok")
    assert repo_check.check(REPO) == {"status": "ok"}   # nothing more leaves the terminal


def test_worker_and_server_together(runtime, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from worker import main, repo_check
    s, c = runtime
    assert repo_check.FEATURE in main.worker_features() and repo_check.FEATURE == s.repo_access.FEATURE
    register(s, c, "one", 1)
    link(c)
    monkeypatch.setattr(repo_check, "POLL_S", 0)
    monkeypatch.setattr(repo_check, "look", lambda *a: "denied")
    monkeypatch.setattr(repo_check, "gh_login", lambda: ("acme-bot", False))
    monkeypatch.setattr(repo_check, "invited", lambda slug: False)

    async def post(path, body):
        return c.post(path, headers=WORKER, json=body)
    worker = SimpleNamespace(worker_id="one:w", post=post)
    asyncio.run(repo_check.once(worker))
    assert access(c)["accounts"][0]["login"] == "acme-bot" and access(c)["machines"][0]["step"] == "invite"

    async def old(path, body):
        return SimpleNamespace(status_code=404)
    assert asyncio.run(repo_check.once(SimpleNamespace(worker_id="one:w", post=old))) == repo_check.OLD_SERVER_S
