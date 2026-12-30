"""Isolated SQLite, synthetic callers and a worker without an executor or Git transport."""
import asyncio
from unittest.mock import Mock

import pytest

from test_cont_quota_acceptance import ADMIN, PROJECT, REPO, WORKER, lease, rt, submit
from test_mcp_resource_class import call, rt as mcp_runtime

ENV = "AGENT_RUNTIME_PROTECTED_BRANCHES"
MSG = "这个分支是发布分支，只有管理员能直接推；请推到 ar/ 开头的分支，由负责人合并"
ORDER = dict(prompt="job", repo=REPO, push="ar-release")


def denied(response):
    assert response.status_code == 403
    assert response.json()["error_code"] == "PUSH_PROTECTED"
    assert response.json()["error_msg"] == MSG


def test_repository_check_precedes_protected_push_without_creating_tasks(rt):
    s, c, key = rt
    # The shared continuation fixture already grants REPO. Exercise both states of a different repo.
    order = dict(ORDER, project=PROJECT, repo="synth-org/unassociated")
    response = c.post("/v1/tasks", headers=key, json=order)
    assert response.status_code == 403
    assert response.json()["error_code"] == "REPO_NOT_ASSOCIATED"
    assert not s.db.one("SELECT id FROM tasks")

    s.set_project_repos(PROJECT, [order["repo"]])
    denied(c.post("/v1/tasks", headers=key, json=order))
    assert not s.db.one("SELECT id FROM tasks")


def test_rest_and_compat_no_task(rt):
    s, c, key = rt
    s.set_project_repos(PROJECT, [REPO])
    denied(c.post("/v1/tasks", headers=key, json=dict(ORDER, source="admin", allow_protected_push=True)))
    for path, body in [("/v1/openai/responses", dict(input="job", background=True)),
                       ("/v1/openai/chat/completions", dict(messages=[dict(role="user", content="job")])),
                       ("/v1/anthropic/v1/messages", dict(messages=[dict(role="user", content="job")]))]:
        resp = c.post(path, headers=key, json=dict(body, metadata=dict(repo=REPO, push="ar-release")))
        denied(resp)
        assert resp.json()["error"]["code"] == "PUSH_PROTECTED"
    assert not s.db.one("SELECT id FROM tasks")


def test_mcp_no_task(mcp_runtime):
    s, _, _ = mcp_runtime
    s.set_project_repos("default", [REPO])
    with pytest.raises(Exception, match="PUSH_PROTECTED") as exc:
        call(s, ORDER)
    assert MSG in str(exc.value)
    assert not s.db.one("SELECT id FROM tasks")


def test_inherited_target_rechecked(rt):
    s, c, key = rt
    s.set_project_repos(PROJECT, [REPO])
    tid = submit(c, key, **dict(ORDER, push="main"))
    s.db.run("UPDATE tasks SET push='ar-release' WHERE id=?", tid)
    child = dict(prompt="again", continue_from=tid)
    denied(c.post("/v1/tasks", headers=key, json=child))
    assert not s.db.one("SELECT id FROM tasks WHERE continued_from=?", tid)
    assert s.get_task(tid)["session_key"] is None
    assert s.get_task(submit(c, key, **child, push=False))["push"] is None


@pytest.mark.parametrize("target", ["main", "ar/test", "feature/next", True, "ar-release"])
def test_grant_comes_from_authenticated_caller(rt, target):
    s, c, key = rt
    s.set_project_repos(PROJECT, [REPO])
    admin = target == "ar-release"
    tid = submit(c, ADMIN if admin else key, **dict(ORDER, project=PROJECT, push=target,
                                                    base_ref="ar-release", allow_protected_push=not admin))
    job = lease(c, "one:w")
    assert job["id"] == tid and job["push"] == target
    assert job["allow_protected_push"] is admin
    assert job["protected_branches"] == ["ar-release"]


def test_scoped_and_global_names(rt, monkeypatch):
    s, c, key = rt
    s.set_project_repos(PROJECT, [REPO, "acme/app"])
    monkeypatch.setenv(ENV, " production , ACME/App:stable/v1 ")
    for repo in ("acme/app", "git@github.com:Acme/App.git", "https://github.com/acme/app.git",
                 "ssh://git@github.com/acme/app"):
        denied(c.post("/v1/tasks", headers=key, json=dict(ORDER, repo=repo, push="stable/v1")))
    denied(c.post("/v1/tasks", headers=key, json=dict(ORDER, push="production")))
    submit(c, key, **dict(ORDER, push="stable/v1"))
    submit(c, key, **dict(ORDER, repo="acme/app", push="Stable/v1"))


@pytest.mark.parametrize("legacy", [False, True])
def test_worker_rejects_before_execution(rt, tmp_path, monkeypatch, legacy):
    from worker import main

    s, c, key = rt
    s.set_project_repos(PROJECT, [REPO])
    tid = submit(c, key, **dict(ORDER, push="stable"))
    if legacy:
        s.db.run("UPDATE tasks SET push='ar-release' WHERE id=?", tid)
    else:
        monkeypatch.setenv(ENV, REPO + ":stable")
    job = lease(c, "one:w")
    if legacy:
        job.pop("allow_protected_push")
        job.pop("protected_branches")
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setattr(main.prep, "push", Mock(side_effect=AssertionError("unexpected push")))

    async def post(path, body):
        return c.post(path, headers=WORKER, json=body)

    w = main.Worker.__new__(main.Worker)
    w.__dict__.update(work_root=tmp_path / "work", worker_id="one:w", live_adapters={}, stopping=False,
                      busy_dirs=set(), retrying={}, adapters=[job["adapter"]], procs=Mock(), post=post)
    asyncio.run(w.run_task(job))
    row = s.get_task(tid)
    assert (row["status"], row["error_code"], row["error_msg"]) == ("failed", "PUSH_PROTECTED", MSG)
    main.prep.push.assert_not_called()


def test_final_git_guard(tmp_path, monkeypatch):
    from worker import prep

    remote = "https://github.com/acme/app.git"
    # The outgoing commit is scanned before transport, even with a protected-branch grant.
    import subprocess
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "base"], check=True)
    sha = prep.head(tmp_path)
    monkeypatch.setattr(prep, "_origin", lambda *_: remote)
    monkeypatch.setattr(prep, "head", lambda *_: sha)
    git = Mock(return_value=(0, ""))
    monkeypatch.setattr(prep, "_git", git)
    assert prep.push(tmp_path, remote, "ar-release", None)["error"] == "PUSH_PROTECTED"
    git.assert_not_called()
    assert prep.push(tmp_path, remote, "ar-release", None, allow_protected_push=True)["pushed"]
    assert prep.push(tmp_path, remote, "main", None)["pushed"]
