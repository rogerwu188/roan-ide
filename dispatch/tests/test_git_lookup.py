"""The quick answers about a repository's commits must be the ones Git itself gives."""
import os
import subprocess

import pytest

from worker import cloud_cleanup, git_lookup, salvage

NOBODY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
          "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(cwd, *args, stdin=None):
    return subprocess.run(["git", "-C", str(cwd), *args], env={**os.environ, **NOBODY}, input=stdin, check=True,
                          capture_output=True, text=True).stdout.strip()


def make(repo, n, start=0):
    """n commits, each on a branch of its own"""
    tree = git(repo, "write-tree")
    made = []
    for i in range(start, start + n):
        made.append(git(repo, "commit-tree", tree, "-m", f"c{i}", *(["-p", made[-1]] if made else [])))
    git(repo, "update-ref", "--stdin", stdin="".join(f"create refs/remotes/origin/b{start}-{i} {c}\n"
                                                       for i, c in enumerate(made)))
    return made


@pytest.fixture
def repo(tmp_path):
    """Borrows a packed cache, and has loose and packed refs, reflogs, an annotated tag and a stash-like ref."""
    mirror = tmp_path / "mirror"
    git(tmp_path, "init", "-q", "-b", "main", str(mirror))
    base = make(mirror, 40)
    git(mirror, "repack", "-adq")
    top = tmp_path / "repo"
    git(tmp_path, "init", "-q", "-b", "main", str(top))
    (top / ".git/objects/info/alternates").write_text(f"{mirror}/.git/objects\n")
    git(top, "update-ref", "--stdin", stdin="".join(f"create refs/remotes/origin/m{i} {c}\n" for i, c in enumerate(base)))
    git(top, "pack-refs", "--all")
    (top / "a").write_text("a")
    git(top, "add", "a")
    git(top, "commit", "-qm", "own")
    git(top, "tag", "-a", "v1", "-m", "v1")
    (top / "a").write_text("b")
    git(top, "commit", "-qam", "dropped")
    git(top, "reset", "-q", "--hard", "HEAD~1")
    return top


def slow(repo):
    return git(repo, "rev-list", "--no-walk", "--all", "--reflog", "HEAD").split()


def fast(monkeypatch, repo):
    """tips() without its fallback"""
    real, asked = salvage.run, []

    def run(cwd, *args, **kw):
        asked.append(args)
        return real(cwd, *args, **kw)
    monkeypatch.setattr(salvage, "run", run)
    found = salvage.tips(repo)
    return found, not any("--all" in a for a in asked)


def test_the_same_commits_as_git(repo, monkeypatch):
    dropped = git(repo, "rev-parse", "HEAD@{1}")
    found, quick = fast(monkeypatch, repo)
    assert quick and dropped in found and set(found) == set(slow(repo)) and len(found) == 42


def test_linked_worktrees_count(repo, tmp_path, monkeypatch):
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "side"))
    (tmp_path / "side/a").write_text("side")
    git(tmp_path / "side", "commit", "-qam", "side")
    own = git(tmp_path / "side", "rev-parse", "HEAD")
    for top in (repo, tmp_path / "side"):
        with monkeypatch.context() as patch:
            found, quick = fast(patch, top)
        assert quick and own in found and set(found) == set(slow(top))


def test_a_pruned_reflog_entry_is_passed_over(repo, monkeypatch):
    log = repo / ".git/logs/refs/heads/main"
    log.write_text("".join(f"{i:040x} {i + 1:040x} t <t@t> 1700000000 +0000\tx\n" for i in range(1, 60))
                   + log.read_text())
    found, quick = fast(monkeypatch, repo)
    assert quick and set(found) == set(slow(repo))


def test_a_reference_without_its_object_is_still_an_error(repo):
    (repo / ".git/refs/heads/broken").write_text("1" * 40 + "\n")
    with pytest.raises(salvage.GitError):
        salvage.tips(repo)


@pytest.mark.parametrize("odd", ["reftable", "symlink", "log", "ref"])
def test_anything_unusual_is_left_to_git(repo, odd):
    dot = repo / ".git"
    if odd == "reftable":
        (dot / "reftable").mkdir()
    elif odd == "symlink":
        (dot / "refs/heads/link").symlink_to("main")
    elif odd == "log":
        (dot / "logs/HEAD").write_text("not a reflog\n")
    else:
        (dot / "refs/heads/odd").write_text("ref: ORIG_HEAD\n")
    assert git_lookup.tips(repo) is None


def test_present_asks_git_only_about_objects_that_are_here(repo, monkeypatch):
    here = salvage.tips(repo)
    blob = git(repo, "rev-parse", "HEAD:a")
    gone = [f"{i:040x}" for i in range(1, 500)]
    asked, real = [], salvage.run
    monkeypatch.setattr(salvage, "run", lambda cwd, *a, **kw: asked.append(kw["stdin"]) or real(cwd, *a, **kw))
    assert salvage.present(repo, [*here, blob, *gone]) == set(here)
    assert set(asked[0].split()) == {*here, blob}


def test_present_sees_lent_and_nested_stores(repo, tmp_path):
    lent = tmp_path / "lent"
    git(tmp_path, "init", "-q", "-b", "main", str(lent))
    more = make(lent, 3, start=100)
    gone = [f"{i:040x}" for i in range(1, 100)]
    assert not salvage.present(repo, more + gone)
    with salvage.budget() as limits:
        limits.borrow = str(lent / ".git/objects")
        assert salvage.present(repo, more + gone) == set(more)


@pytest.mark.parametrize("doubt", ["index", "store", "repacked"])
def test_in_doubt_nothing_is_called_absent(repo, monkeypatch, doubt):
    gone, objects = [f"{i:040x}" for i in range(1, 100)], repo / ".git/objects"
    assert git_lookup.absent(objects, gone) == set(gone)
    if doubt == "index":
        (objects / "pack").mkdir(exist_ok=True)
        (objects / "pack/pack-1.idx").write_bytes(b"old version")
    elif doubt == "store":
        with (objects / "info/alternates").open("a") as file:
            file.write("/nowhere/objects\n")
    else:
        lists = iter([{"pack-1.pack"}, set(), {"pack-2.pack"}, set()])
        monkeypatch.setattr(git_lookup, "_packs", lambda store: next(lists))
    assert git_lookup.absent(objects, gone) == set()


def test_an_unsent_commit_known_only_to_a_reflog_is_missing(repo):
    """missing_commits gets the refs and reflogs from tips() and must not lose one of them."""
    dropped = git(repo, "rev-parse", "HEAD@{1}")
    local = cloud_cleanup.local_commits(repo) | set(salvage.tips(repo))
    sent = {git(repo, "rev-parse", "HEAD"), *git(repo, "for-each-ref", "--format=%(objectname)", "refs/remotes").split()}
    assert cloud_cleanup.missing_commits(repo, sent, include_refs=False, local=local)
    assert not cloud_cleanup.missing_commits(repo, sent | {dropped}, include_refs=False, local=local)


def test_a_branch_that_moved_on_proves_what_is_below_it(repo, monkeypatch, tmp_path):
    """The task never named the present tip: only the shared cache has it."""
    from worker import cleanup, cloud_rescue
    mirror = tmp_path / "mirror"
    git(mirror, "fetch", "-q", str(repo), "+refs/heads/*:refs/task/heads/*")
    tree = git(mirror, "rev-parse", "task/heads/main^{tree}")
    dropped = git(repo, "rev-parse", "HEAD@{1}")
    tip = git(mirror, "commit-tree", tree, "-m", "later", "-p", git(repo, "rev-parse", "HEAD"))
    gone = {f"{i:040x}" for i in range(1, 100)}
    monkeypatch.setattr(cleanup, "remote_heads", lambda policy, slug: {tip, *gone})
    local, known = cloud_rescue.inspect_history(None, repo, "o/r")
    assert known == {tip} and dropped in local
    assert cloud_cleanup.missing_commits(repo, known, include_refs=False, local=local)      # the dropped commit
    assert not cloud_cleanup.missing_commits(repo, known, include_refs=False, local={git(repo, "rev-parse", "HEAD")})


def test_edges_leave_out_the_same_commits(repo):
    from worker import cloud_rescue
    known = git(repo, "for-each-ref", "--format=%(objectname)", "refs/remotes").split()
    base = known[0]
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    one = git(repo, "commit-tree", tree, "-m", "one", "-p", base)
    two = git(repo, "commit-tree", tree, "-m", "two", "-p", one, "-p", known[7])

    def range_(k):
        return set(git(repo, "rev-list", two, "--not", *k).split())
    few = cloud_rescue.edges(repo, [two], known)
    assert range_(few) == range_(known) == {one, two} and len(few) <= 2
    assert cloud_rescue.edges(repo, [two], []) == []


def received(tmp_path, *, mark=True):
    """A checkout whose cache got a commit from a branch that is gone from the remote now"""
    mirror = tmp_path / ".mirrors/o-r.git"
    mirror.parent.mkdir()
    git(tmp_path, "init", "-q", "--bare", str(mirror))
    (tmp_path / "f").write_text("x")
    blob = git(mirror, "hash-object", "-w", str(tmp_path / "f"))
    tree = git(mirror, "mktree", stdin=f"100644 blob {blob}\tf\n")
    old = git(mirror, "commit-tree", tree, "-m", "old")
    gone = git(mirror, "commit-tree", tree, "-m", "gone", "-p", old)
    git(mirror, "update-ref", "refs/heads/x", gone)
    git(mirror, "repack", "-adq")
    if mark:
        next((mirror / "objects/pack").glob("*.pack")).with_suffix(".promisor").touch()
    top = tmp_path / "task/repo"
    top.mkdir(parents=True)
    git(top, "init", "-q", "-b", "main")
    (top / ".git/objects/info/alternates").write_text(f"{mirror}/objects\n")
    git(top, "update-ref", "refs/remotes/origin/x", gone)
    git(top, "reset", "-q", "--hard", old)
    return top, old, gone


def test_a_branch_deleted_on_the_remote_is_not_this_tasks_work(tmp_path, monkeypatch):
    from worker import cleanup, cloud_rescue
    top, old, gone = received(tmp_path)
    monkeypatch.setattr(cleanup, "remote_heads", lambda policy, slug: {old})
    local, known = cloud_rescue.inspect_history(None, top, "o/r")
    assert local == {old} and known == {old}
    assert not cloud_cleanup.missing_commits(top, known, include_refs=False, local=local)
    # The commit a continuation starts from is never passed over.
    git(top, "reset", "-q", "--hard", gone)
    local, known = cloud_rescue.inspect_history(None, top, "o/r")
    assert gone in local and cloud_cleanup.missing_commits(top, known, include_refs=False, local=local)


def test_a_commit_made_here_is_never_taken_for_a_received_one(tmp_path, monkeypatch):
    from worker import cleanup, cloud_rescue
    top, old, gone = received(tmp_path)
    monkeypatch.setattr(cleanup, "remote_heads", lambda policy, slug: {old})
    (top / "f").write_text("mine")
    git(top, "commit", "-qam", "mine")
    mine = git(top, "rev-parse", "HEAD")
    git(top, "reset", "-q", "--hard", old)
    local, known = cloud_rescue.inspect_history(None, top, "o/r")
    assert mine in local and cloud_cleanup.missing_commits(top, known, include_refs=False, local=local)


def test_a_cache_pack_without_the_mark_proves_nothing(tmp_path):
    from worker import cloud_rescue
    top, old, gone = received(tmp_path, mark=False)
    assert gone in cloud_rescue.own_tips(top, top / ".git", salvage.tips(top), set())
