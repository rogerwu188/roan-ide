"""Pushing after `git fetch --unshallow origin` from a sparse/blobless checkout; clear missing-object reason."""
import subprocess

import pytest

from worker import prep, salvage


def git(path, *args, check=True):
    result = subprocess.run(["git", "-C", str(path), "-c", "user.name=Test", "-c",
                             "user.email=test@example.invalid", *args], capture_output=True, text=True)
    if check and result.returncode:
        raise RuntimeError(f"git {args}: {result.stdout}{result.stderr}")
    return result.stdout.strip()


@pytest.fixture
def sparse_shallow(tmp_path, monkeypatch):
    """A depth-1 blob:none mirror and a sparse task checkout, like the worker prepares."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    source, origin = tmp_path / "source", tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "-b", "main", str(source))
    for i in range(4):
        (source / "app").mkdir(exist_ok=True)
        (source / "docs").mkdir(exist_ok=True)
        (source / "app/main.py").write_text(f"app {i}\n")
        (source / "docs/big.txt").write_text(f"big {i}\n" * 100)
        git(source, "add", "-A")
        git(source, "commit", "-qm", f"c{i}")
    git(tmp_path, "clone", "-q", "--bare", str(source), str(origin))
    git(origin, "config", "uploadpack.allowFilter", "true")
    git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(prep, "GIT_DEPTH", 1)  # the shallow checkout this regression is about
    mirror, url = prep.ensure_mirror(work, origin.as_uri())
    dest = work / "task" / "repo"
    info = prep.checkout(mirror, url, dest, "main", "ar/t_x", checkout_paths=["app"])
    assert (dest / ".git/shallow").exists() and (dest / ".git/info/sparse-checkout").exists()
    return source, origin, dest, info


def test_push_after_unshallow_and_remote_advance(sparse_shallow):
    source, origin, dest, info = sparse_shallow
    # The executor runs the step its order asked for.
    assert subprocess.run(["git", "-C", str(dest), "fetch", "--unshallow", "origin"],
                          capture_output=True).returncode == 0
    assert not (dest / ".git/shallow").exists()
    # Meanwhile the remote branch moved on: its new tip is not local, so pack-objects would walk the whole
    # history and hit blobs the partial clone never downloaded ("unable to read <oid>", unpacker error).
    (source / "app/main.py").write_text("main moved\n")
    git(source, "add", "-A")
    git(source, "commit", "-qm", "moved")
    git(source, "push", "-q", str(origin), "main")
    (dest / "app/main.py").write_text("changed\n")
    git(dest, "add", "-A")
    git(dest, "commit", "-qm", "work")
    sha = prep.head(dest)
    proof = prep.push_generated(dest, origin.as_uri(), "ar/t_x", info["commit"], timeout=60)
    assert proof == {"pushed": True, "branch": "ar/t_x", "commit_sha": sha}, proof
    assert git(origin, "rev-parse", "refs/heads/ar/t_x") == sha
    git(origin, "fsck", "--connectivity-only", "--no-dangling")


def test_missing_objects_is_named_not_git_push_failed():
    proof = {"pushed": False, "error": "PUSH_FAILED",
             "detail": "fatal: unable to read ea05d9c3532bccc16a4fd5a0fce3a5018aed40ca · "
                       "error: remote unpack failed: eof before pack header was fully read"}
    assert salvage.brief(proof["detail"]) == "objects missing" and prep.push_cause(proof["detail"]) == "missing_objects"
    assert prep.push_reason(proof) == "要推送的提交缺少文件内容，本机缓存和远端都没有补到"
    assert prep.push_reason({"pushed": False, "error": "PUSH_LEASE_LOST"}) == "当前租约未获确认，未推送"
