"""the worker's own repository is cut to the commits in use, and an upgrade fetches one commit only.
Temporary repositories with file:// remotes only."""
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from worker import repo_slim, upgrade

MIB = 2**20


def git(cwd, *args, check=True, **kw):
    p = subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       capture_output=True, text=True, **kw)
    assert not check or p.returncode == 0, (args, p.stderr)
    return p.stdout.strip()


def has(repo, sha):
    env = {**os.environ, "GIT_ALLOW_PROTOCOL": "none"}
    return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", sha], env=env, capture_output=True).returncode == 0


def tree(root):
    """Every file outside .git: bytes and time."""
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in sorted(Path(root).rglob("*")) if p.is_file() and ".git" not in p.relative_to(root).parts}


def packs(repo):
    return sorted((repo / ".git/objects/pack").glob("*.pack"))


@pytest.fixture
def lab(tmp_path, monkeypatch):
    # Three independent packs must together exceed the 1 MiB slimming threshold.
    return make_lab(tmp_path, monkeypatch, MIB // 2)


@pytest.fixture
def media_lab(tmp_path, monkeypatch):
    """Keep the full-size films for the byte counts and the displayed size."""
    return make_lab(tmp_path, monkeypatch, 2 * MIB)


def make_lab(tmp_path, monkeypatch, film_size):
    # Exercise real Git operations without macOS taskpolicy / Linux idle I/O
    # priority. Under contention a single pack can otherwise starve indefinitely.
    monkeypatch.setattr(repo_slim.pace, "quiet", list)
    for k in list(os.environ):
        if k.startswith("GIT_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    origin, seed, co = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "agent-runtime"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    git(origin, "config", "uploadpack.allowFilter", "true")
    subprocess.run(["git", "init", "-q", "-b", "ar-release", str(seed)], check=True)
    git(seed, "remote", "add", "origin", origin.as_uri())
    for part in ("worker", "adapters", "common", "deploy", "server"):
        (seed / part).mkdir()
        (seed / part / "f.py").write_text("v0\n")
    (seed / "deploy/requirements-worker.txt").write_text("httpx\n")

    def release(text, push=True):
        (seed / "ar.py").write_text(f"# {text}\n")
        (seed / "worker/f.py").write_text(text + "\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", text)
        if push:
            git(seed, "push", "-q", "origin", "ar-release")
        return git(seed, "rev-parse", "HEAD")

    v = [release("v1"), release("v2")]
    git(tmp_path, "clone", "-q", "-b", "ar-release", origin.as_uri(), str(co))
    git(co, "config", "user.name", "t")
    git(co, "config", "user.email", "t@example.invalid")
    git(seed, "checkout", "-q", "-b", "media")
    for i in range(3):                               # another branch, media in it, one pack per hand-made fetch
        (seed / "film.bin").write_bytes(os.urandom(film_size))
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", f"film {i}")
        git(seed, "push", "-q", "origin", "media")
        git(co, "-c", "fetch.unpackLimit=1", "fetch", "-q")
    media = git(seed, "rev-parse", "HEAD")
    git(seed, "tag", "old-tag", "HEAD~1")
    git(seed, "push", "-q", "origin", "old-tag")
    git(co, "fetch", "-q", "--tags")
    git(seed, "checkout", "-q", "ar-release")
    return SimpleNamespace(origin=origin, seed=seed, co=co, v=v, media=media, release=release, tmp=tmp_path)


def snapshot(co):
    dot = co / ".git"
    return (tree(co), git(co, "rev-parse", "HEAD"), git(co, "status", "--porcelain"), git(co, "for-each-ref"),
            (dot / "config").read_bytes(), (dot / "index").read_bytes(), (dot / "shallow").exists(),
            sorted((str(p.relative_to(dot)), p.stat().st_size) for p in (dot / "objects").rglob("*") if p.is_file()),
            {str(p.relative_to(dot)): p.read_bytes() for p in (dot / "logs").rglob("*") if p.is_file()},
            git(co, "fsck", "--connectivity-only"))


def upgrade_to(co, sha):
    changed = upgrade.git_apply(sha, co, pip=False)
    assert upgrade.git_state(co) == {"sha": sha, "dirty": False}
    return changed


def test_only_the_needed_commits_stay_and_the_next_upgrade_works(media_lab):
    lab = media_lab
    co = lab.co
    v3 = lab.release("v3")
    assert upgrade_to(co, v3)                        # as on the machines: HEAD old, the code paths newer
    (co / "notes.txt").write_text("untracked\n")
    assert len(packs(co)) >= 3 and has(co, lab.media)
    files, head, status, index = tree(co), git(co, "rev-parse", "HEAD"), git(co, "status", "--porcelain"), \
        (co / ".git/index").read_bytes()
    before, after = repo_slim.slim(co, MIB)
    assert before > 6 * MIB and after < MIB
    assert len(packs(co)) == 1 and not (co / ".git/ar-slim").exists()
    assert not has(co, lab.media) and not has(co, lab.v[0])
    assert has(co, head) and has(co, v3)
    assert (tree(co), git(co, "rev-parse", "HEAD"), git(co, "status", "--porcelain")) == (files, head, status)
    assert (co / ".git/index").read_bytes() == index
    assert upgrade.git_state(co) == {"sha": v3, "dirty": False}
    git(co, "fsck", "--strict")
    git(co, "gc", "-q", "--prune=now")
    assert git(co, "config", "--get-all", "remote.origin.fetch") == \
        "+refs/heads/ar-release:refs/remotes/origin/ar-release"
    dropped = (co / ".git" / repo_slim.DROPPED).read_text()
    assert f"{lab.media} refs/remotes/origin/media" in dropped and "refs/tags/old-tag" in dropped

    v4 = lab.release("v4")
    assert upgrade_to(co, v4) and (co / "worker/f.py").read_text() == "v4\n"
    git(co, "fetch", "-q")                           # by hand: does not bring the other branches back
    assert not has(co, lab.media) and has(co, v4)
    assert repo_slim.slim(co, 1)[1] < MIB            # and once more, from a shallow repository
    v5 = lab.release("v5")
    assert upgrade_to(co, v5)


def test_upgrade_fetches_one_commit_without_tags_or_branches(lab):
    co = lab.tmp / "fresh"
    git(lab.tmp, "clone", "-q", "--depth=1", "-b", "ar-release", lab.origin.as_uri(), str(co))
    lab.release("v3", push=False)
    middle = git(lab.seed, "rev-parse", "HEAD")
    git(lab.seed, "tag", "v3-tag")
    v4 = lab.release("v4")
    git(lab.seed, "push", "-q", "origin", "v3-tag")
    assert upgrade.git_needs_restart(v4, co) and upgrade_to(co, v4)
    assert has(co, v4) and not has(co, middle) and not has(co, lab.media) and git(co, "tag") == ""
    assert git(co, "rev-parse", upgrade.CURRENT_REF) == v4
    git(co, "gc", "-q", "--prune=now")
    assert upgrade.git_state(co)["sha"] == v4


def test_no_room_is_reported_and_nothing_done(lab, monkeypatch):
    before = snapshot(lab.co)
    monkeypatch.setattr(repo_slim, "threshold", lambda: MIB)
    monkeypatch.setattr(repo_slim.shutil, "disk_usage", lambda p: SimpleNamespace(total=100, used=90, free=10 * MIB))
    row = repo_slim.sweep(lab.co)
    assert "余量不足" in row["line"] and row["removed"] == 0 and row["freed_bytes"] == 0
    assert snapshot(lab.co) == before


@pytest.mark.parametrize("step", ["_build", "_write", "_check", "_missing_ok"])
def test_a_failure_halfway_leaves_it_as_it_was(lab, monkeypatch, step):
    amended(lab.co, "mine.txt")
    before = snapshot(lab.co)
    monkeypatch.setattr(repo_slim, "threshold", lambda: MIB)
    real = getattr(repo_slim, step)

    def broken(*a, **kw):
        real(*a, **kw)
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(repo_slim, step, broken)
    row = repo_slim.sweep(lab.co)
    assert "保持原样" in row["line"] and row["removed"] == 0
    assert snapshot(lab.co) == before
    monkeypatch.setattr(repo_slim, step, real)
    assert repo_slim.sweep(lab.co)["removed"] == 1   # the next round does it


def test_killed_halfway_is_usable_and_put_right_next_time(lab, monkeypatch):
    v3 = lab.release("v3")
    refs = git(lab.co, "for-each-ref")
    monkeypatch.setattr(repo_slim, "_check", lambda *a: (_ for _ in ()).throw(SystemExit()))
    put_back = repo_slim._put_back
    monkeypatch.setattr(repo_slim, "_put_back", lambda *a: (_ for _ in ()).throw(SystemExit()))
    with pytest.raises(SystemExit):
        repo_slim.slim(lab.co, MIB)
    assert (lab.co / ".git/ar-slim/old").is_dir()
    git(lab.co, "status")
    assert upgrade_to(lab.co, v3)                    # the worker can go on from here
    monkeypatch.setattr(repo_slim, "_put_back", put_back)
    repo_slim._recover(lab.co, lab.co / ".git")
    now = git(lab.co, "for-each-ref")
    assert has(lab.co, lab.media) and set(refs.splitlines()) <= set(now.splitlines())
    assert not (lab.co / ".git/ar-slim").exists()


def test_work_that_is_nowhere_else_and_other_work_trees_survive(media_lab):
    lab = media_lab
    co = lab.co
    git(co, "checkout", "-q", "-b", "mine", "origin/media")
    (co / "mine.txt").write_text("never pushed\n")
    git(co, "add", "mine.txt")
    git(co, "commit", "-qm", "mine")
    mine = git(co, "rev-parse", "HEAD")
    (co / "mine.txt").write_text("stashed\n")
    git(co, "stash", "-q")
    git(co, "checkout", "-q", "ar-release")
    watcher, engine = lab.tmp / "site-ops", lab.tmp / "engine"
    git(co, "worktree", "add", "-q", "--detach", str(watcher), lab.v[0])
    git(co, "worktree", "add", "-q", "--no-checkout", "--detach", str(engine), "origin/media~2")
    git(co, "branch", "-q", "newer", "origin/media~1")                # kept (checked out), between engine and media
    git(co, "worktree", "add", "-q", str(lab.tmp / "newer"), "newer")
    git(co, "config", "extensions.worktreeConfig", "true")
    git(engine, "config", "--worktree", "core.sparseCheckout", "true")
    info = Path(git(engine, "rev-parse", "--absolute-git-dir")) / "info"
    info.mkdir(exist_ok=True)
    (info / "sparse-checkout").write_text("/ar.py\n")
    git(engine, "read-tree", "-mu", "HEAD")
    (watcher / "server/f.py").write_text("staged only here\n")
    git(watcher, "add", "server/f.py")
    assert (engine / "ar.py").exists() and not (engine / "film.bin").exists()
    trees = [tree(p) for p in (co, watcher, engine)]
    states = [git(p, "status", "--porcelain") for p in (co, watcher, engine)]
    before, after = repo_slim.slim(co, MIB)
    assert after < 3 * MIB < before                                   # the work tree 'newer' has one film
    assert trees == [tree(p) for p in (co, watcher, engine)]
    assert states == [git(p, "status", "--porcelain") for p in (co, watcher, engine)]
    assert git(co, "show", f"{mine}:mine.txt") == "never pushed" and git(co, "rev-parse", "mine") == mine
    assert git(co, "show", "stash@{0}:mine.txt") == "stashed"
    assert git(watcher, "show", ":server/f.py") == "staged only here"
    assert git(watcher, "log", "--format=%H", "origin/ar-release").split() == lab.v[::-1]   # the watcher's history
    assert not has(co, git(engine, "rev-parse", "HEAD:film.bin"))
    git(engine, "read-tree", "--reset", "-u", "HEAD")
    assert len(subprocess.run(["git", "-C", str(engine), "show", "HEAD:film.bin"], capture_output=True,
                              check=True).stdout) == 2 * MIB                          # on demand, from origin
    git(engine, "pull", "-q", "--ff-only", "origin", "media")
    assert git(engine, "rev-parse", "HEAD") == lab.media
    v3 = lab.release("v3")
    assert upgrade_to(co, v3)
    assert git(watcher, "log", "--format=%H", v3).split() == [v3, *lab.v[::-1]]       # no cut under the watcher


def reflog(cwd, *args):
    return git(cwd, "reflog", "--format=%H", *args).split()


def show(cwd, sha):
    """The whole change, without origin."""
    return git(cwd, "show", sha, env={**os.environ, "GIT_ALLOW_PROTOCOL": "none"})


def amended(cwd, name):
    """A commit, never pushed, replaced by a reset: only the reflog of this work tree names it."""
    (cwd / name).write_text(name * 50)
    git(cwd, "add", name)
    git(cwd, "commit", "-qm", name)
    sha = git(cwd, "rev-parse", "HEAD")
    git(cwd, "reset", "-q", "--hard", "HEAD~1")
    return sha


def healthy(co, *trees):
    """Neither the reflogs, nor fsck, nor a gc finds anything to complain about."""
    for cmd in (["reflog"], ["fsck", "--connectivity-only"], ["-c", "gc.auto=1", "-c", "gc.autoDetach=false", "gc",
                                                              "--auto"], ["gc", "-q", "--prune=now"]):
        for cwd in (co, *trees):
            p = subprocess.run(["git", "-C", str(cwd), *cmd], capture_output=True, text=True)
            said = [x for x in p.stderr.splitlines() if not x.startswith(("dangling", "Checking", "Auto packing",
                                                                          'See "git help gc"'))]
            assert p.returncode == 0 and not said, (cmd, p.returncode, said)


def test_shared_repository_keeps_reflog_commits_and_reflogs(media_lab, monkeypatch):
    lab = media_lab
    co, other = lab.co, lab.tmp / "other"
    git(co, "worktree", "add", "-q", "-b", "side", str(other), lab.v[1])
    git(co, "branch", "-q", "idle")                                   # published, checked out nowhere
    mine, theirs = amended(co, "mine.txt"), amended(other, "theirs.txt")
    git(other, "checkout", "-q", "--detach", "origin/media")          # an entry origin still has: its commit goes
    git(other, "checkout", "-q", "side")
    git(lab.seed, "push", "-q", "origin", f"{lab.media}~2:refs/heads/short", ":refs/heads/media", ":refs/tags/old-tag")
    git(lab.seed, "push", "-q", "origin", f"{lab.media}~1:refs/heads/short")
    gone = git(co, "rev-parse", f"{lab.media}~2")
    logs = [reflog(co), reflog(other), reflog(co, "side"), reflog(co, "idle")]
    trees, states = [tree(p) for p in (co, other)], [git(p, "status", "--porcelain") for p in (co, other)]
    git(co, "update-ref", "-d", "refs/tags/old-tag")
    monkeypatch.setattr(repo_slim, "threshold", lambda: MIB)
    row = repo_slim.sweep(co)
    assert row["removed"] == 1 and "保留只在 reflog 里的提交 3 个" in row["line"] and "未保留" not in row["line"]
    assert git(co, "show", f"{mine}:mine.txt") == "mine.txt" * 50
    assert git(other, "show", f"{theirs}:theirs.txt") == "theirs.txt" * 50
    assert "+theirs.txt" in show(co, theirs)
    assert len(subprocess.run(["git", "-C", str(co), "show", f"{lab.media}:film.bin"], capture_output=True, check=True,
                              env={**os.environ, "GIT_ALLOW_PROTOCOL": "none"}).stdout) == 2 * MIB   # deleted on origin
    assert has(co, gone) and not has(co, git(co, "rev-parse", f"{gone}:film.bin"))                  # origin has that one
    assert [reflog(co), reflog(other), reflog(co, "side"), reflog(co, "idle")] == logs
    assert trees == [tree(p) for p in (co, other)]
    assert states == [git(p, "status", "--porcelain") for p in (co, other)]
    healthy(co, other)
    assert git(co, "show", f"{mine}:mine.txt") and git(co, "show", f"{theirs}:theirs.txt")
    assert upgrade_to(co, lab.release("v3"))


@pytest.mark.parametrize("filters", [True, False])
def test_a_branch_that_moved_on_at_origin_is_not_taken_for_lost_work(lab, monkeypatch, filters):
    git(lab.seed, "checkout", "-q", "media")
    git(lab.seed, "commit", "-q", "--allow-empty", "-m", "newer")
    git(lab.seed, "push", "-q", "origin", "media")
    mine = amended(lab.co, "mine.txt")
    if not filters:                                                   # cannot be found out: kept, all of it
        real = repo_slim._git

        def refuse(repo, *a, **kw):
            if a[0] == "fetch":
                raise repo_slim.Skip("git fetch")
            return real(repo, *a, **kw)
        monkeypatch.setattr(repo_slim, "_git", refuse)
    before, after = repo_slim.slim(lab.co, MIB)
    assert has(lab.co, mine) and has(lab.co, lab.media) is (not filters)
    assert after < (MIB if filters else before)
    assert not (lab.co / ".git/ar-slim").exists()


def test_shared_reflog_entries_of_commits_that_went_are_taken_out(lab):
    co, other = lab.co, lab.tmp / "other"
    git(co, "worktree", "add", "-q", "--detach", str(other), lab.v[1])
    first = amended(other, "first.txt")
    git(other, "checkout", "-q", "--detach", lab.media)
    git(other, "checkout", "-q", "--detach", lab.v[1])
    last = amended(other, "last.txt")
    git(other, "checkout", "-q", "--detach", lab.media + "~2")
    (other / "film.bin").write_text("cut\n")                          # the old side is only in a commit origin has
    git(other, "commit", "-qam", "cut the film")
    cut = git(other, "rev-parse", "HEAD")
    git(other, "checkout", "-q", "--detach", lab.v[1])
    before = reflog(other)
    assert lab.media in before
    repo_slim.slim(co, MIB)
    assert not has(co, lab.media) and "film.bin" in show(co, cut)
    assert reflog(other) == [s for s in before if s != lab.media]
    assert git(other, "show", f"{first}:first.txt") and git(other, "show", f"{last}:last.txt")
    healthy(co, other)


def test_exclusive_repository_keeps_the_commits_and_expires_reflogs(lab):
    co = lab.co
    git(co, "commit", "-q", "--allow-empty", "-m", "base of mine")
    lost = amended(co, "mine.txt")
    git(co, "reset", "-q", "--hard", "origin/ar-release")
    assert len(reflog(co)) > 3
    repo_slim.slim(co, MIB)
    assert reflog(co) == [] and git(co, "show", f"{lost}:mine.txt") == "mine.txt" * 50
    assert git(co, "for-each-ref", "--format=%(objectname)", "refs/ar-slim") == lost   # its parent is behind it
    healthy(co)
    assert git(co, "show", f"{lost}:mine.txt") and git(co, "log", "-1", "--format=%s", f"{lost}~1") == "base of mine"


def test_more_reflog_commits_than_the_limit_are_said(lab, monkeypatch):
    monkeypatch.setattr(repo_slim, "threshold", lambda: MIB)
    monkeypatch.setattr(repo_slim, "HELD_MAX", 2)
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-12-01T00:00:00Z")
    old = amended(lab.co, "old.txt")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-12-20T00:00:00Z")
    new = [amended(lab.co, "new1.txt"), amended(lab.co, "new2.txt")]
    row = repo_slim.sweep(lab.co)
    assert "提交 2 个；另有 1 个更早的 reflog 提交未保留" in row["line"]
    assert all(has(lab.co, s) for s in new) and not has(lab.co, old)


def fetches(co):
    return git(co, "config", "--get-all", "remote.origin.fetch").splitlines()


def branch(lab, name, start="ar-release"):
    """A branch of origin with one commit of its own."""
    git(lab.seed, "checkout", "-q", "-B", "tmp", start)
    git(lab.seed, "commit", "-q", "--allow-empty", "-m", name)
    git(lab.seed, "push", "-q", "origin", f"tmp:refs/heads/{name}")
    git(lab.seed, "checkout", "-q", "ar-release")
    return git(lab.seed, "rev-parse", "tmp")


def test_a_detached_work_tree_fed_by_pull_keeps_its_branch(lab):
    co, engine = lab.co, lab.tmp / "engine"
    git(co, "worktree", "add", "-q", "--detach", str(engine), lab.v[1])
    for name in ("trunk", "looked-at", "by-name", "nobody"):
        branch(lab, name)
    git(engine, "pull", "-q", "--ff-only", "origin", "trunk")
    git(co, "fetch", "-q", "origin", "by-name")
    git(co, "fetch", "-q")
    git(engine, "checkout", "-q", "origin/looked-at")
    git(engine, "checkout", "-q", "--detach", "origin/trunk")
    trees = [tree(p) for p in (co, engine)]
    repo_slim.slim(co, MIB)
    assert trees == [tree(p) for p in (co, engine)]
    for name in ("trunk", "looked-at", "by-name"):
        assert git(engine, "rev-parse", f"origin/{name}")
        assert f"+refs/heads/{name}*:refs/remotes/origin/{name}*" in fetches(co)
    assert "nobody" not in str(fetches(co)) + git(co, "for-each-ref", "refs/remotes")
    new = branch(lab, "trunk", "origin/trunk")
    git(lab.seed, "push", "-q", "origin", ":refs/heads/looked-at")                  # deleted there: no reason to fail
    git(engine, "fetch", "-q", "origin")
    assert git(engine, "rev-parse", "origin/trunk") == new
    git(engine, "diff", "--stat", "origin/trunk")


@pytest.mark.parametrize("how", ["origin/HEAD", "main", "master"])
def test_the_default_branch_always_stays(lab, how):
    co, name = lab.co, "trunk" if how == "origin/HEAD" else how
    sha = branch(lab, name)
    if how == "main":
        branch(lab, "master")
    git(co, "fetch", "-q")
    if how == "origin/HEAD":
        git(co, "remote", "set-head", "origin", name)
    repo_slim.slim(co, MIB)
    assert git(co, "rev-parse", f"origin/{name}") == sha
    assert f"+refs/heads/{name}:refs/remotes/origin/{name}" in fetches(co)
    assert how != "origin/HEAD" or git(co, "rev-parse", "origin/HEAD") == sha
    assert how != "main" or "master" not in str(fetches(co))
    git(co, "fetch", "-q", "origin")
    healthy(co)
    assert upgrade_to(co, lab.release("v3"))


def test_upstreams_and_branches_somebody_named_stay_and_every_setting_has_its_ref(lab):
    co = lab.co
    for name in ("up", "by-hand", "gone"):
        branch(lab, name)
    git(co, "fetch", "-q")
    git(co, "branch", "-q", "local", "origin/up")
    git(co, "branch", "-q", "other", "origin/gone")
    git(co, "config", "--add", "remote.origin.fetch", "+refs/heads/by-hand:refs/remotes/origin/by-hand")
    git(lab.seed, "push", "-q", "origin", ":refs/heads/gone")
    repo_slim.slim(co, MIB)
    refs = git(co, "for-each-ref", "--format=%(refname)", "refs/remotes").splitlines()
    assert refs == [f"refs/remotes/origin/{b}" for b in ("ar-release", "by-hand", "gone", "up")]
    assert sorted(x.split(":")[1].rstrip("*") for x in fetches(co)) == [r for r in refs if not r.endswith("/gone")]
    git(co, "fetch", "-q", "origin")
    repo_slim.MIN_GAIN, gain = -1, repo_slim.MIN_GAIN                 # and a second round takes none of them away
    try:
        first = fetches(co)
        repo_slim.slim(co, 1)
    finally:
        repo_slim.MIN_GAIN = gain
    assert fetches(co) == first and set(refs) <= set(git(co, "for-each-ref", "--format=%(refname)").splitlines())


def test_upgrade_and_slimming_exclude_each_other(lab, monkeypatch):
    before = snapshot(lab.co)
    monkeypatch.setattr(repo_slim, "threshold", lambda: MIB)
    with upgrade.repo_lock(lab.co):
        assert "升级正在进行" in repo_slim.sweep(lab.co)["line"]
        monkeypatch.setattr(upgrade.repo_lock.__wrapped__, "__defaults__", (0,))
        with pytest.raises(upgrade.RepoBusy):
            upgrade.git_apply(lab.v[0], lab.co, pip=False)
    assert snapshot(lab.co)[:7] == before[:7]


def test_left_alone(lab, monkeypatch):
    co = lab.co
    assert repo_slim.sweep(co) == {}                                                  # below the threshold
    monkeypatch.setattr(repo_slim, "threshold", lambda: MIB)
    objects = str((co / ".git/objects").resolve())
    assert "共用对象" in repo_slim.sweep(co, {objects})["line"]
    (co / ".git/index.lock").write_text("")
    assert "index.lock" in repo_slim.sweep(co)["line"]
    (co / ".git/index.lock").unlink()
    git(co, "remote", "set-url", "origin", (lab.tmp / "nowhere").as_uri())
    assert "ls-remote" in repo_slim.sweep(co)["line"] and has(co, lab.media)
    package = lab.tmp / "package"                                                     # installed without git
    (package / "worker").mkdir(parents=True)
    assert repo_slim.sweep(package) == {}


def test_receipt_line_reaches_the_card(media_lab, monkeypatch):
    lab = media_lab
    from server import app as hub
    monkeypatch.setattr(repo_slim, "threshold", lambda: MIB)
    row = repo_slim.sweep(lab.co)
    shown = hub.cleanup_steps([{k: row[k] for k in ("name", "removed", "freed_bytes", "line")}])
    assert shown[0]["line"].startswith("执行器仓库：从 6 MiB 收到 ") and shown[0]["freed_bytes"] > 5 * MIB
