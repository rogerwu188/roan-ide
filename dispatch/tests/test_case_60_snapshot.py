f"""example-change: a snapshot of uncommitted work is taken only when there is uncommitted work, and then only the
changed paths are hashed; the checkout's own objects are an alternate instead of being written again. The old
full-tree rehash timed out on large repositories (write-tree on {1:d}#, read-tree on {2:d}#/{3:d}#), so the directory stayed.
Disposable local repositories only: no network, no credentials."""
import os
import subprocess

import pytest

from worker import salvage


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("GIT_", "AGENT_RUNTIME_CLEAN_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for i in range(120):                         # enough that rehashing everything is visibly different
        (repo / f"src/f{i:03d}.txt").parent.mkdir(parents=True, exist_ok=True)
        (repo / f"src/f{i:03d}.txt").write_text(f"file {i}\n")
    (repo / ".gitignore").write_text("build/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    scratch = tmp_path / "scratch.git"
    subprocess.run(["git", "init", "-q", "--bare", str(scratch)], check=True)
    (scratch / "objects/info").mkdir(parents=True, exist_ok=True)
    (scratch / "objects/info/alternates").write_text(str(repo / ".git/objects") + "\n")
    return repo, scratch


def recorded(monkeypatch):
    calls, run = [], salvage.run

    def record(cwd, *args, **kwargs):
        # Git global options precede the subcommand and must not hide add from the checks.
        if args[:1] == ("--literal-pathspecs",):
            args = args[1:]
        calls.append((args, kwargs))
        return run(cwd, *args, **kwargs)

    monkeypatch.setattr(salvage, "run", record)
    return calls


def loose(scratch):
    return {p.relative_to(scratch / "objects") for p in (scratch / "objects").glob("??/*")
            if p.is_file()}


def test_clean_checkout_is_not_snapshotted(checkout, monkeypatch):
    repo, scratch = checkout
    calls = recorded(monkeypatch)
    assert salvage.snapshot(repo, scratch) is None
    assert [a[0] for a, _ in calls if a and a[0] in ("read-tree", "add", "write-tree")] == []
    assert loose(scratch) == set()               # nothing was hashed at all


def test_only_changed_paths_are_added(checkout, monkeypatch):
    repo, scratch = checkout
    (repo / "src/f000.txt").write_text("edited\n")
    (repo / "new.txt").write_text("untracked work\n")
    (repo / "build").mkdir()
    (repo / "build/out.o").write_text("ignored\n")
    git(repo, "rm", "-q", "src/f119.txt")
    calls = recorded(monkeypatch)
    sha = salvage.snapshot(repo, scratch)
    assert sha
    added = [path for args, _ in calls if args and args[0] == "add"
             for path in args[args.index("--") + 1:]]
    assert set(added) == {"src/f000.txt", "new.txt", "src/f119.txt"}   # never "." or the whole tree
    written = loose(scratch)
    assert 1 <= len(written) <= 8         # a few objects, not 120 files
    assert git(scratch, "show", f"{sha}:src/f000.txt") == "edited"
    assert git(scratch, "show", f"{sha}:new.txt") == "untracked work"
    assert "src/f119.txt" not in git(scratch, "ls-tree", "-r", "--name-only", sha)
    assert "build/out.o" not in git(scratch, "ls-tree", "-r", "--name-only", sha)   # ignored: not work
    assert git(scratch, "rev-parse", f"{sha}^") == git(repo, "rev-parse", "HEAD")


def test_snapshot_timeouts_follow_the_repository(checkout, monkeypatch):
    repo, scratch = checkout
    (repo / "new.txt").write_text("x\n")
    calls = recorded(monkeypatch)
    assert salvage.snapshot(repo, scratch)
    checked = set()
    for args, kwargs in calls:
        if args and args[0] in ("read-tree", "add", "write-tree", "status"):
            checked.add(args[0])
            assert kwargs.get("timeout") == salvage.SNAPSHOT_TIMEOUT
    assert checked == {"read-tree", "add", "write-tree", "status"}
    assert salvage.SNAPSHOT_TIMEOUT >= 600


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_hidden_changes_are_still_saved(checkout, flag):
    repo, scratch = checkout
    (repo / "src/f001.txt").write_text("hidden edit\n")
    git(repo, "update-index", flag, "src/f001.txt")
    assert git(repo, "status", "--porcelain=v1") == ""      # status is told not to look
    sha = salvage.snapshot(repo, scratch)
    assert sha and git(scratch, "show", f"{sha}:src/f001.txt") == "hidden edit"


def test_only_ignored_changes_need_no_snapshot(checkout):
    repo, scratch = checkout
    (repo / "build").mkdir()
    (repo / "build/out.o").write_text("artifact")
    assert salvage.snapshot(repo, scratch) is None


def test_too_large_dirty_file_keeps(checkout, monkeypatch):
    repo, scratch = checkout
    monkeypatch.setattr(salvage, "MAX_FILE", 10)
    (repo / "big.bin").write_bytes(b"x" * 100)
    with pytest.raises(Exception) as kept:
        salvage.snapshot(repo, scratch)
    assert kept.value.code == "dirty"
