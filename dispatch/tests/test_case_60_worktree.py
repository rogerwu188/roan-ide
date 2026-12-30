"""worktrees the dispatcher or the agent left under the work root are the machine's own (sessions share
one repository). A task directory holding one, and a task repository holding one elsewhere under the work root,
goes once the worktree itself has nothing unpublished; the repository's `git worktree` bookkeeping is pruned.
A worktree outside the work root is left alone and does not keep the task (2026-12-23).
Disposable local repositories only: no network."""
import os
import subprocess
from pathlib import Path

import pytest

from worker import cleanup, salvage
from worker.clean_policy import Policy

TID = f"t_{1:016x}"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def env(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("GIT_", "AGENT_RUNTIME_CLEAN_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    (seed / "README").write_text("base\n")
    git(seed, "add", "README")
    git(seed, "commit", "-qm", "base")
    git(seed, "push", "-q", str(origin), "main")
    work = tmp_path / "work"
    task = work / TID
    task.mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(origin), str(task / "repo"))
    return work, task, origin, git(seed, "rev-parse", "HEAD")


def remove(work, task, origin, base, policy=None):
    policy = policy or Policy(work)
    return cleanup.remove_dir(work, task, policy, base, remote=str(origin), salvage=True), policy


def worktrees(repo):
    return git(repo, "worktree", "list", "--porcelain")


def test_worktree_in_the_task_pointing_at_a_work_root_repository(env):
    work, task, origin, base = env
    shared = work / "s_base"
    git(origin.parent, "clone", "-q", str(origin), str(shared))
    git(shared, "worktree", "add", "-q", "--detach", str(task / "verify"))
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and not (task / "verify").exists()
    assert policy.reasons == {}                      # nothing needed pushing, nothing was kept
    assert not (shared / ".git/worktrees").exists() or list((shared / ".git/worktrees").iterdir()) == []
    assert "verify" not in worktrees(shared)


def test_worktree_in_the_task_rescues_its_own_commit(env, monkeypatch):
    monkeypatch.setattr(salvage, "LOCAL_REMOTES", True)   # the shared repository's origin is a local path here
    work, task, origin, base = env
    shared = work / "s_base"
    git(origin.parent, "clone", "-q", str(origin), str(shared))
    git(shared, "worktree", "add", "-q", "--detach", str(task / "verify"))
    (task / "verify/note.txt").write_text("work from the worktree\n")
    git(task / "verify", "add", "-A")
    git(task / "verify", "commit", "-qm", "worktree work")
    sha = git(task / "verify", "rev-parse", "HEAD")
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {"unpushed_rescued": 1}
    git(origin, "merge-base", "--is-ancestor", sha, f"ar/{TID}-rescue")
    assert not (shared / ".git/worktrees").exists() or list((shared / ".git/worktrees").iterdir()) == []


def test_worktree_of_the_task_repository_elsewhere_in_the_work_root(env):
    work, task, origin, base = env
    git(task / "repo", "worktree", "add", "-q", "--detach", str(work / "verify"))
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and not (work / "verify").exists()
    assert policy.reasons == {}                      # the receipt still covers it: nothing was rescued


def test_worktree_of_the_task_repository_elsewhere_in_the_work_root_rescued(env):
    work, task, origin, base = env
    git(task / "repo", "worktree", "add", "-q", "--detach", str(work / "verify"))
    git(work / "verify", "commit", "-qm", "detached work", "--allow-empty")
    sha = git(work / "verify", "rev-parse", "HEAD")
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and not (work / "verify").exists()
    assert policy.reasons == {"unpushed_rescued": 1}
    git(origin, "merge-base", "--is-ancestor", sha, f"ar/{TID}-rescue")


def test_worktree_outside_the_work_root_is_left_alone(env):
    work, task, origin, base = env
    away = origin.parent / "away"
    git(task / "repo", "worktree", "add", "-q", "--detach", str(away))
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and not policy.reasons      # exactly the push receipt
    assert (away / ".git").is_file()


def test_worktree_in_use_by_a_running_task_is_left(env):
    work, task, origin, base = env
    git(task / "repo", "worktree", "add", "-q", "--detach", str(work / f"t_{2:016x}"))
    policy = Policy(work, busy={f"t_{2:016x}"})
    ok, policy = remove(work, task, origin, base, policy)
    assert ok and not task.exists()
    assert (work / f"t_{2:016x}").exists()     # never pulled out from under a running task


# --- a repository nobody checked: a nested checkout callers did not list ------------------------------

def test_nested_repository_with_nothing_unique_does_not_block(env):
    work, task, origin, base = env
    git(origin.parent, "clone", "-q", str(origin), str(task / "extra"))   # same commit as repo/: nothing unique
    policy = Policy(work)
    assert cleanup.remove_dir(work, task, policy, base)
    assert not task.exists()


def test_nested_repository_with_its_own_commit_blocks(env):
    work, task, origin, base = env
    extra = task / "extra"
    git(origin.parent, "clone", "-q", str(origin), str(extra))
    git(extra, "commit", "-qm", "mine", "--allow-empty")
    policy = Policy(work)
    assert not cleanup.remove_dir(work, task, policy, base)
    assert task.exists() and policy.reasons == {"unsafe_repo": 1}
    assert "nobody checked" in policy.notes[0]["detail"]


@pytest.mark.parametrize("kind", ["sibling", "running", "external"])
def test_worker_preserves_the_owner_of_another_worktree(env, monkeypatch, kind):
    work, task, origin, base = env
    other = (work if kind != "external" else work.parent) / f"t_{3:016x}"
    git(task / "repo", "worktree", "add", "-q", "--detach", str(other))
    before = worktrees(task / "repo")
    policy = Policy(work, {other.name} if kind == "running" else set())
    policy.task_round = True
    real = cleanup.project_cleanup.git

    def checked(repo, *args, **kwargs):
        assert args[0] not in {"gc", "prune"} and args[:2] not in {("worktree", "prune"), ("worktree", "remove")}
        return real(repo, *args, **kwargs)

    monkeypatch.setattr(cleanup.project_cleanup, "git", checked)
    ok, _ = remove(work, task, origin, base, policy)
    assert not ok and (other / "README").is_file()
    assert worktrees(task / "repo") == before and git(other, "rev-parse", "HEAD") == base


def test_installed_repository_is_not_an_enrolled_cleanup_target(env, monkeypatch):
    from worker import evict, project_cleanup
    work, task, origin, base = env
    installed = work.parent / "agent-runtime"
    git(work.parent, "clone", "-q", str(origin), str(installed))
    (installed / "README").write_text("local change")
    git(installed, "add", "README")
    index = (installed / ".git/index").read_bytes()
    policy = Policy(work)
    policy.task_round = True
    monkeypatch.setattr(project_cleanup, "git", lambda *a, **kw: pytest.fail("cleanup ran Git"))
    with pytest.raises(cleanup.Keep):
        project_cleanup.scan(policy, installed)
    with pytest.raises(cleanup.Keep):
        evict.home_repo_check(policy, installed / ".git")
    assert index == (installed / ".git/index").read_bytes()
    assert git(installed, "rev-parse", "main") == base
