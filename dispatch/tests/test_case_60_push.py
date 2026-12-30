"""a failed rescue push says what Git and the remote said — enough to tell a rejected ref from a
missing credential — without the machine's paths, the remote's URL, or anything that looks like a secret.
Disposable local repositories only: no network."""
import os
import subprocess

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


def remove(work, task, origin, base):
    policy = Policy(work)
    return cleanup.remove_dir(work, task, policy, base, remote=str(origin), salvage=True), policy


def test_push_failure_carries_a_sanitized_stderr_summary(env, tmp_path):
    work, task, origin, base = env
    git(task / "repo", "commit", "-qm", "local only", "--allow-empty")
    hook = origin / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\n"
                    "echo 'refused by test: token=supersecret at /home/exampleuser/private' >&2\n"
                    "echo 'see https://user:pass@example.invalid/repo.git' >&2\n"
                    "exit 1\n")
    hook.chmod(0o755)
    ok, policy = remove(work, task, origin, base)
    assert not ok and task.exists() and policy.reasons == {"push_failed": 1}
    detail = policy.notes[0]["detail"]
    assert "refused by test" in detail                 # what the remote said
    assert "hook / branch protection" in detail        # and Git's own category
    assert "supersecret" not in detail and "token=<hidden>" in detail
    assert "user:pass" not in detail and "https://user" not in detail
    assert "/home/exampleuser" not in detail and str(tmp_path) not in detail


@pytest.mark.parametrize("text, gone", [
    ("fatal: https://user:secret@example.invalid/r.git not found", "secret"),
    ("error: password=hunter2 rejected", "hunter2"),
    ("fatal: at /Users/someone/work/repo: bad object", "/Users/someone"),
    ("fatal: unable to access 'file:///home/someone/x.git'", "/home/someone"),
])
def test_summary_redacts(text, gone):
    assert gone not in salvage.summary(text)
    assert salvage.summary(text)


def test_summary_keeps_the_category():
    assert salvage.summary("remote: refused by test") == "remote: refused by test"
    assert len(salvage.summary("x" * 5000)) <= 240
