"""Offline regression for legacy checkouts without verifiable mirror provenance."""
import asyncio
import json

import pytest

from lease_rows import leased
from test_low_disk_keep import IDS, SHA, git, runtime, server
from worker import cleanup
from worker.clean_policy import Policy


def test_only_successful_push_for_this_attempt_and_worker(runtime):
    ids = [f"t_{n:016x}" for n in range(10)]
    for tid, kind in zip(ids, ("good", "other", "base", "failed", "moved", "pending", "session", "output", "bad", "running")):
        result = {"base_commit": SHA, "commit_sha": SHA, "push": {"pushed": True, "commit_sha": SHA}}
        if kind == "base":
            result.pop("push")
        if kind == "failed":
            result["push"]["pushed"] = False
        if kind == "moved":
            result["commit_sha"] = "b" * 40
        runtime.run("""INSERT INTO tasks(id,worker_id,kind,status,finished_at,repo,result,session_key)
                      VALUES(?,?,'run',?,?,'o/r',?,?)""", tid, "elsewhere" if kind == "other" else "w",
                    "failed" if kind == "bad" else "running" if kind == "running" else "succeeded",
                    server.now(-13 * 3600), json.dumps(result), "continue:" + tid if kind == "session" else None)
        leased(runtime, tid, "elsewhere" if kind == "other" else "w")
    runtime.run("INSERT INTO tasks(id,kind,status,continued_from) VALUES('child','run','queued',?)", ids[5])
    runtime.run("""INSERT INTO attachments(id,task_id,role,name,size,sha256,key,status,created_at,expires_at)
                   VALUES('a',?,'output','file',1,'synthetic','test','uploading',?,?)""", ids[7], server.now(), server.now(60))
    response = asyncio.run(server.cleanup_candidates(server.CleanupIn(worker_id="w", ids=ids+[ids[0]+"-retry-1"])))
    assert response["local_pushed"] == {ids[0]: SHA}
    assert response["held"][ids[1]] == "unverified"
    assert response["confirmed"][ids[2]] == response["confirmed"][ids[3]] == SHA


@pytest.mark.parametrize("case", [
    "clean", "strict", "baseline_only", "wrong_sha", "dirty", "ignored", "staged", "side", "reflog", "dangling",
    "output", "sibling", "protected", "configured_root", "busy", "open", "config", "link", "lock", "dry_run",
])
def test_unverified_checkout_is_local_only(tmp_path, monkeypatch, case):
    from worker.main import Worker
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setattr(cleanup, "STRICT", case == "strict")
    monkeypatch.setattr("worker.clean_policy.opened", lambda _: case == "open")

    def forbidden(*args, **kwargs):
        pytest.fail("unverified checkout entered salvage or plain deletion")

    monkeypatch.setattr(cleanup, "_remove_saved", forbidden)
    monkeypatch.setattr(cleanup, "_salvage", forbidden)
    monkeypatch.setattr(cleanup.salvage_mod, "salvage", forbidden)
    root = tmp_path / "work"
    task = root / IDS["pushed"]
    repo = task / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-qb", "main")
    (repo / "file").write_text("base")
    git(repo, "add", "file")
    git(repo, "commit", "-qm", "base")
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "remote", "add", "origin", (tmp_path / "untrusted").as_uri())
    w = Worker.__new__(Worker)
    w.work_root, w.busy_dirs, w.cleaning = root, set(), {}
    w.cleanup_policy = Policy(root, w.busy_dirs, dry_run=case == "dry_run")
    if case in ("dirty", "staged"):
        (repo / "file").write_text("edit")
        if case == "staged":
            git(repo, "add", "file")
    elif case == "ignored":
        (repo / ".git/info/exclude").write_text("draft\n")
        (repo / "draft").write_text("keep")
    elif case in ("side", "reflog"):
        git(repo, "switch", "-qc", "extra")
        git(repo, "commit", "--allow-empty", "-qm", "unpublished")
        git(repo, "switch", "-q", "main")
        if case == "reflog":
            git(repo, "branch", "-D", "extra")
    elif case == "dangling":
        git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "local only")
    elif case == "output":
        (task / "outputs").mkdir()
        (task / "outputs/artifact").write_text("keep")
    elif case == "sibling":
        (task / "draft").write_text("keep")
    elif case == "protected":
        w.cleanup_policy.patterns.append(str(repo / "file"))
    elif case == "configured_root":
        w.cleanup_policy.roots.append(repo)
    elif case == "busy":
        w.busy_dirs.add(task.name)
    elif case == "config":
        git(repo, "config", "core.worktree", str(tmp_path))
    elif case == "link":
        (repo / ".git").rename(tmp_path / "metadata")
        (repo / ".git").symlink_to(tmp_path / "metadata")
    elif case == "lock":
        (repo / ".git/index.lock").touch()
    if case == "wrong_sha":
        sha = "b" * 40
    proof = None if case == "baseline_only" else sha
    removed = asyncio.run(w.remove_idle(task, sha, "o/r", salvage=True, local_pushed=proof))
    assert removed == (case in ("clean", "strict", "dry_run"))
    assert task.exists() == (case not in ("clean", "strict"))
    assert not (tmp_path / "untrusted").exists()
