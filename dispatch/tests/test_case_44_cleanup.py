"""Disposable local repositories only. No actual push, network or user Git config."""
import os
import subprocess

import pytest

from worker import cleanup, project_cleanup as pc
from worker.clean_policy import Keep, Policy


@pytest.fixture
def tree(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("GIT_", "AGENT_RUNTIME_CLEAN_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    root = tmp_path / "projects"
    root.mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_ROOTS", str(root))
    return root


def sweep(tree):
    policy = Policy(tree.parent / "work")
    pc.projects(policy)
    return policy


def old(p):
    os.utime(p, (1, 1))
    return p


def test_temporaries(tree, monkeypatch):
    paths = [tree / name for name in (*pc.TEMP, "node_modules/.cache")]
    for p in paths:
        p.mkdir(parents=True)
        old(p)
    for name in ("fresh", "active", "protected", "sensitive"):
        p = tree / name / "tmp"
        p.mkdir(parents=True)
        file = p / (".env" if name == "sensitive" else "data")
        file.touch()
        if name != "fresh":
            old(file)
        old(p)
    outside = tree.parent / "tmp"
    outside.mkdir()
    old(outside)
    (tree / "link").symlink_to(outside)
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_PROTECT", "~/projects/pro*/tmp/data")
    with (tree / "active/tmp/data").open():
        result = sweep(tree)
    assert result.removed == len(paths)
    assert all(not p.exists() for p in paths)
    assert outside.exists() and all((tree / x / "tmp").exists() for x in ("fresh", "active", "protected", "sensitive"))
    # .env: protected (credential, not in any checkout); fresh: retention (changed within a day)
    assert result.reasons == {"running": 1, "protected": 2, "retention": 1}


def test_backups(tree, monkeypatch):
    b = tree / "app-backups"
    b.mkdir()
    for i in range(5):
        p = b / str(i)
        p.touch() if i % 2 else p.mkdir()
        os.utime(p, (i, i))
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_PROTECT", str(b / "1"))
    assert sweep(tree).removed == 2
    assert sorted(p.name for p in b.iterdir()) == ["1", "3", "4"]
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_KEEP_BACKUPS", "1")
    assert sweep(tree).removed == 1
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_KEEP_BACKUPS", "-1")
    assert not sweep(tree).removed


def test_roots(tree, monkeypatch, caplog):
    link = tree.parent / "alias"
    link.symlink_to(tree)
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_ROOTS", f"/,~,relative,/tmp,{link},{tree}/..")
    policy = sweep(tree)
    assert not policy.roots and policy.reasons["unknown"] == 6
    assert "Rejected" in caplog.text


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, "-c", "user.name=test", "-c",
                                    "user.email=test@example.invalid", *args], text=True).strip()


@pytest.fixture
def repo(tree):
    repo = tree / "checkout"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "commit", "-qm", "base", "--allow-empty")
    remote = tree.parent / "remote.git"
    git(repo, "clone", "--bare", "--no-local", repo, remote)
    git(repo, "remote", "add", "origin", remote)
    return repo


def test_gc_and_packs(tree, repo, monkeypatch):
    monkeypatch.setattr(pc, "git_running", lambda: False)
    calls = []
    run = pc.git

    def record(path, *args, **kwargs):
        if kwargs.get("gc"):
            calls.append(args)
        return run(path, *args, **kwargs)

    monkeypatch.setattr(pc, "git", record)
    pack = repo / ".git/objects/pack"
    for name in ("tmp_old", "tmp_busy", "tmp_fresh", "tmp_protected"):
        p = pack / name
        p.touch()
        if name != "tmp_fresh":
            old(p)
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_PROTECT", "tmp_protected")
    with (pack / "tmp_busy").open():
        assert sweep(tree).removed == 1
    assert not (pack / "tmp_old").exists() and len(list(pack.glob("tmp_*"))) == 3
    assert not calls
    monkeypatch.delenv("AGENT_RUNTIME_CLEAN_PROTECT")
    old(pack / "tmp_fresh")
    assert sweep(tree).removed == 3
    sweep(tree)
    assert calls == [("gc", "--prune=now")]
    assert list(pack.glob("*.pack"))
    old(repo / ".git/agent-runtime-gc")
    sweep(tree)
    assert len(calls) == 2


def test_worktrees(tree, repo, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_ROOTS", f"{tree},{tree.parent / 'remote.git'}")
    paths = {}
    for name in ("merged", "dirty", "locked", "busy", "protected", "pushed", "young", "failed", "retry"):
        p = paths[name] = tree / name
        git(repo, "worktree", "add", "-b", name, p)
        if name in ("pushed", "young", "failed", "retry"):
            git(p, "commit", "--allow-empty", "-qm", name)
            if name in ("pushed", "young"):
                git(tree.parent / "remote.git", "fetch", repo, f"{name}:refs/heads/{name}")
            if name != "young":
                old(p / ".git")
                old(p)
    git(repo, "worktree", "lock", paths["locked"])
    (paths["dirty"] / "note").touch()
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_PROTECT", str(paths["protected"]))
    run = pc.git
    attempts = []

    def fake(path, *args, **kwargs):
        if args[0] == "push":
            attempts.append(path.name)
            if path.name == "retry":
                return ""
            raise Keep()
        return run(path, *args, **kwargs)

    monkeypatch.setattr(pc, "git", fake)
    with (paths["busy"] / ".git").open():
        policy = sweep(tree)
    assert sorted(attempts) == ["failed", "retry"]
    assert {k for k, v in paths.items() if not v.exists()} == {"merged", "pushed", "retry"}
    for reason in ("dirty", "locked", "running", "protected", "unknown", "push_failed"):
        assert policy.reasons[reason]


def test_runtime_receipt(tree, repo, monkeypatch):
    work = tree.parent / "work"
    task = work / f"t_{1:016x}"
    task.mkdir()
    checkout = task / "repo"
    git(repo, "clone", "--no-local", repo, checkout)
    head = git(checkout, "rev-parse", "HEAD")
    assert not cleanup.remove_dir(work, task)
    (checkout / "edit").touch()
    assert not cleanup.remove_dir(work, task, confirmed=head)
    (checkout / "edit").unlink()
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_PROTECT", str(checkout))
    assert not cleanup.remove_dir(work, task, confirmed=head)
    monkeypatch.delenv("AGENT_RUNTIME_CLEAN_PROTECT")
    assert cleanup.remove_dir(work, task, confirmed=head)


def test_git_content_and_links(tree, repo):
    git(repo, "config", "core.excludesfile", os.devnull)
    (repo / ".gitignore").write_text("build-tmp/\n")
    for name in ("tmp", ".tmp", "build-tmp"):
        p = repo / name
        p.mkdir()
        (p / "data").write_text("work")
        old(p / "data")
        old(p)
    git(repo, "add", "tmp/data")
    git(repo, "commit", "-qm", "tracked")
    outside = tree.parent / "outside"
    outside.mkdir()
    (tree / "other").mkdir()
    (tree / "other/tmp").symlink_to(outside)
    result = sweep(tree)
    assert result.reasons["dirty"] == 2
    assert (repo / "tmp/data").exists() and (repo / ".tmp/data").exists()
    assert not (repo / "build-tmp").exists() and outside.exists()


def test_protected_runtime_and_backups(tree, monkeypatch):
    work = tree.parent / "work"
    file = work / "old.tmp"
    file.touch()
    old(file)
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_PROTECT", str(file))
    policy = Policy(work)
    assert not cleanup.local_files(work, set(), policy) and file.exists()
    assert policy.reasons == {"protected": 1}
    b = tree / "backups"
    b.mkdir()
    for name in ("a.pem", "token.json", "fresh", "recent"):
        (b / name).touch()
    old(b / "a.pem")
    old(b / "token.json")
    assert not sweep(tree).removed and len(list(b.iterdir())) == 4


def test_outside_worktree(tree, repo):
    path = tree.parent / "elsewhere"
    git(repo, "worktree", "add", "-b", "other", path)
    sweep(tree)
    assert path.exists() and str(path) in git(repo, "worktree", "list")


def test_hidden_changes_and_unpushed_history(tree, repo):
    work = tree.parent / "work"
    task = work / f"t_{1:016x}"
    checkout = task / "repo"
    checkout.mkdir(parents=True)
    git(repo, "clone", "--no-local", repo, checkout)
    note = checkout / "note"
    note.write_text("base")
    git(checkout, "add", "note")
    git(checkout, "commit", "-qm", "base")
    head = git(checkout, "rev-parse", "HEAD")
    git(checkout, "update-index", "--assume-unchanged", "note")
    note.write_text("local work")
    policy = Policy(work)
    assert not cleanup.remove_dir(work, task, policy, confirmed=head)
    assert policy.reasons["dirty"] and note.read_text() == "local work"
    git(checkout, "update-index", "--no-assume-unchanged", "note")
    git(checkout, "commit", "-am", "new")
    git(checkout, "switch", "--detach", head)
    assert not cleanup.remove_dir(work, task, confirmed=head)


def test_failed_gc_runs_once_a_day(tree, repo, monkeypatch):
    monkeypatch.setattr(pc, "git_running", lambda: False)
    calls = []
    run = pc.git

    def failing_gc(path, *args, **kwargs):
        if kwargs.get("gc"):
            calls.append(args)
            raise Keep("git_error", "gc failed")
        return run(path, *args, **kwargs)

    monkeypatch.setattr(pc, "git", failing_gc)
    assert sweep(tree).reasons["git_error"] == 1
    sweep(tree)
    assert calls == [("gc", "--prune=now")]


def test_stale_packs_never_push_branches(tree, repo, monkeypatch):
    monkeypatch.setattr(pc, "git_running", lambda: False)
    git(repo, "switch", "-qc", "local-only")
    git(repo, "commit", "-qm", "unpushed", "--allow-empty")
    stale = repo / ".git/objects/pack/tmp_pack_stale"
    stale.touch()
    old(stale)
    pushes = []
    run = pc.git

    def record(path, *args, **kwargs):
        if args[0] == "push":
            pushes.append(path)
        return run(path, *args, **kwargs)

    monkeypatch.setattr(pc, "git", record)
    policy = sweep(tree)
    assert not pushes and stale.exists() and policy.reasons["unknown"]
