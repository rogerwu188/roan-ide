"""Local-only failure injection around real Git operations and Worker.run_task."""
import errno
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_prep_path_conflicts import SUB, TID, run, source
from worker import prep


def git(path, *args):
    rc, output = prep._git(list(args), cwd=path)
    assert rc == 0
    return output


@pytest.mark.parametrize("failure,code", [
    ("borrow", "PREP_DISK_FULL"), ("shallow", "PREP_DISK_FULL"),
    ("timeout", "PREP_TIMEOUT"), ("unexpected", "WORKER_ERROR"),
])
@pytest.mark.parametrize("session", [False, True])
def test_failed_checkout(tmp_path, source, run, monkeypatch, session, failure, code):
    base = tmp_path / SUB
    if session:
        base.mkdir(parents=True)
        (base / "draft").write_text("mine")

    def fail(*args, **kwargs):
        if failure == "unexpected":
            raise RuntimeError("synthetic")
        raise OSError(errno.ENOSPC, "private-marker")

    if failure == "timeout":
        real = prep._git

        def timeout(args, **kwargs):
            if args[0] == "checkout":
                ctx = kwargs["ctx"]
                ctx.say(kwargs["stage"])
                raise ctx.timeout()
            return real(args, **kwargs)
        monkeypatch.setattr(prep, "_git", timeout)
    elif failure == "shallow":
        monkeypatch.setattr(prep, "GIT_DEPTH", 1)  # legacy boundary copy
        monkeypatch.setattr(prep.shutil, "copyfile", fail)
    else:
        monkeypatch.setattr(prep, "borrow_objects", fail)

    seen, events, result = run(session_key="demo" if session else None)
    assert not seen and result["error_code"] == code
    assert "private-marker" not in str(events + [result])
    if failure == "timeout":
        assert events[-1]["error"] == code and events[-1]["stage"] == "检出代码"
    if session:
        assert list(base.iterdir()) == [base / "draft"] and (base / "draft").read_text() == "mine"
    else:
        assert not base.exists()


@pytest.mark.parametrize("missing", [True, False])
def test_case_13_failed_before_checkout(tmp_path, source, run, missing):
    seen, events, result = run(repo=(tmp_path / "gone").as_uri() if missing else source.as_uri(), base_ref="absent")
    assert not seen and not (tmp_path / SUB).exists()
    assert result["error_code"] == ("REPO_CLONE_FAILED" if missing else "BASE_REF_NOT_FOUND")


@pytest.mark.parametrize("kind", ["file", "folder", "stage"])
def test_replacement_survives(tmp_path, run, monkeypatch, kind):
    base = tmp_path / SUB

    def replace(mirror, dest):
        if kind == "stage":
            dest.rename(tmp_path / "moved")
            dest.mkdir()
            (dest / "draft").write_text("keep")
        else:
            base.rename(tmp_path / "moved")
            if kind == "file":
                base.write_text("keep")
            else:
                base.mkdir()
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(prep, "borrow_objects", replace)
    seen, _, result = run()
    assert not seen and result["error_code"] == "PREP_DISK_FULL"
    if kind == "stage":
        assert next(base.glob(".checkout-*/draft")).read_text() == "keep"
    else:
        assert base.read_text() == "keep" if kind == "file" else base.is_dir()


@pytest.mark.parametrize("origin", ["missing", "wrong", "duplicate"])
def test_original_mirror_requires_one_matching_origin(tmp_path, source, run, origin):
    mirror = prep.mirror_dir(tmp_path, source.as_uri())
    git(tmp_path, "init", "--bare", "-q", str(mirror))
    if origin == "duplicate":
        git(mirror, "remote", "add", "origin", source.as_uri())
    if origin != "missing":
        git(mirror, "config", "--add", "remote.origin.url", (tmp_path / "foreign").as_uri())
    seen, _, result = run()
    assert not seen and result["error_code"] == "PREP_PATH_CONFLICT"
    assert not (mirror / "ar-last-used").exists() and not (tmp_path / SUB).exists()


@pytest.mark.parametrize("mode", ["rescue", "session", "checkpoint"])
@pytest.mark.parametrize("mismatch", ["store", "origin"])
def test_foreign_checkout_protected(tmp_path, source, run, mode, mismatch):
    mirror, url = prep.ensure_mirror(tmp_path, source.as_uri())
    repo = tmp_path / SUB / "repo"
    prep.checkout(mirror, url, repo, "main", "ar/test")
    git(repo, "commit", "--allow-empty", "-qm", "unpublished")
    sha = prep.head(repo)
    (repo / "draft").write_text("private")
    if mismatch == "origin":
        git(repo, "remote", "set-url", "origin", (tmp_path / "foreign").as_uri())
    else:
        (repo / ".git/objects/info/alternates").write_text(str(source / ".git/objects") + "\n")
    seen, _, result = run(**{"rescue": {}, "session": {"session_key": "demo"},
                             "checkpoint": {"resume_commit": sha}}[mode])
    if mode == "rescue":
        assert seen == [repo.parent.with_name(TID + "-retry-1")] and result["status"] == "succeeded"
    else:
        assert not seen and result["error_code"] == "PREP_PATH_CONFLICT"
    assert prep.head(repo) == sha and (repo / "draft").read_text() == "private"


@pytest.mark.parametrize("kind", ["swapped", "branch", "valid"])
def test_local_identity(tmp_path, source, run, kind):
    base = tmp_path / SUB
    branch = "ar/demo-" + TID
    git(source, "worktree", "add", "-q", "-b", branch, str(base))
    if kind == "swapped":
        other = tmp_path / "other"
        git(source, "worktree", "add", "-q", "-b", "other", str(other))
        (base / ".git").write_bytes((other / ".git").read_bytes())
    elif kind == "branch":
        git(base, "switch", "-qc", "other")
    seen, _, result = run(repo=str(source), session_key="demo")
    if kind == "valid":
        assert seen == [base] and result["status"] == "succeeded"
    else:
        assert not seen and result["error_code"] == "PREP_PATH_CONFLICT"


def test_removed_worktree_retry(tmp_path, source, run):
    path = tmp_path / SUB
    branch = "ar/demo-" + TID
    git(source, "worktree", "add", "-q", "-b", branch, str(path))
    git(path, "-c", "user.name=test", "-c", "user.email=t@example.invalid", "commit", "--allow-empty", "-qm", "old")
    old = prep.head(path)
    git(source, "worktree", "remove", str(path))
    seen, _, result = run(repo=str(source), attempt=2)
    assert seen == [path] and result["status"] == "succeeded"
    assert result["result"]["branch"] != branch and git(source, "rev-parse", branch) == old


def test_concurrent_checkout_one_winner(tmp_path, source, monkeypatch):
    dest = tmp_path / "work/repo"
    barrier = threading.Barrier(2)
    populate = prep._populate

    def sync(*args):
        populate(*args)
        barrier.wait(timeout=60)

    def prepare(n):
        mirror, url = prep.ensure_mirror(tmp_path, source.as_uri())
        try:
            return prep.checkout(mirror, url, dest, "main", f"ar/{n}")["branch"]
        except prep.PrepError as exc:
            return exc.code

    monkeypatch.setattr(prep, "_populate", sync)
    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(prepare, (1, 2)))
    winner = git(dest, "branch", "--show-current")
    assert sorted(outcomes) == ["PREP_PATH_CONFLICT", winner]
    assert list(dest.parent.iterdir()) == [dest] and prep.head(dest) == prep.head(source)


def test_publish_never_replaces_empty_directory(tmp_path):
    stage, target = tmp_path / "stage", tmp_path / "target"
    stage.mkdir()
    target.mkdir()
    before = target.stat()
    with pytest.raises(FileExistsError):
        prep._publish(stage, target)
    assert stage.is_dir() and before.st_ino == target.stat().st_ino


@pytest.mark.parametrize("push", [True, "agent/result"])
def test_case_13_worker_push(tmp_path, source, run, monkeypatch, push):
    from worker import main
    from pathlib import Path

    agent = main.ADAPTERS["codex"]
    submit = agent.submit

    async def commit(self, prompt, cwd, **kwargs):
        await submit(self, prompt, cwd, **kwargs)
        git(Path(cwd) / "repo", "commit", "--allow-empty", "-qm", "made in task")

    monkeypatch.setattr(agent, "submit", commit)
    before = prep.head(source)
    seen, _, result = run(push=push)
    branch = "ar/demo-" + TID if push is True else push
    assert seen == [tmp_path / SUB] and result["status"] == "succeeded"
    assert result["result"]["push"]["pushed"]
    assert git(source, "rev-parse", branch) == result["result"]["commit_sha"] != before
    assert prep.head(source) == before


def test_cleanup_rescue_uses_verified_mirror(tmp_path, source, run):
    from worker import main
    worker = main.Worker.__new__(main.Worker)
    worker.work_root = tmp_path
    prep.mirror_dir(tmp_path, source.as_uri()).parent.mkdir()
    prep.mirror_dir(tmp_path, source.as_uri()).write_text("occupied")
    mirror, url = prep.ensure_mirror(tmp_path, source.as_uri())
    dest = tmp_path / SUB / "repo"
    prep.checkout(mirror, url, dest, "main", "ar/test")
    assert worker.repo_remote(url, dest) == url
    git(dest, "remote", "set-url", "origin", (tmp_path / "foreign").as_uri())
    assert worker.repo_remote(url, dest) is None
    # Reusing an old checkout still needs provenance. Publication by its current
    # owner uses the URL the worker already selected, regardless of the new origin.
    assert prep.push(dest, url, "ar/test", None)["pushed"]
    assert git(source, "rev-parse", "ar/test") == prep.head(dest)
    assert not (tmp_path / "foreign").exists()


def test_worker_loses_publish_race(tmp_path, source, run, monkeypatch):
    """A different checkout arrives while this worker is building its private copy."""
    repo = tmp_path / SUB / "repo"
    ready, published = threading.Event(), threading.Event()
    populate = prep._populate

    def competing_checkout():
        assert ready.wait(60)
        git(source, "clone", "-q", str(source), str(repo))
        (repo / "draft").write_text("not this attempt")
        published.set()

    def finish_stage(*args):
        populate(*args)
        ready.set()
        assert published.wait(60)

    monkeypatch.setattr(prep, "_populate", finish_stage)
    with ThreadPoolExecutor(1) as pool:
        rival = pool.submit(competing_checkout)
        seen, _, result = run()
        rival.result()
    assert not seen and result["error_code"] == "PREP_PATH_CONFLICT"
    assert (repo / "draft").read_text() == "not this attempt"
    assert prep.head(repo) == prep.head(source) and list(repo.parent.iterdir()) == [repo]


def test_case_16_worker_retry_after_timeout(tmp_path, source, run, monkeypatch):
    real = prep._git

    def expire(args, **kwargs):
        if args[0] == "checkout":
            ctx = kwargs["ctx"]
            ctx.say(kwargs["stage"])
            ctx.t0 -= ctx.limit_s + 1
            ctx.check()
        return real(args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(prep, "_git", expire)
        seen, events, result = run()
        assert not seen and result["error_code"] == "PREP_TIMEOUT"
        assert events[-1]["text"].startswith("备料失败：") and events[-1]["stage"] == "检出代码"
        assert not (tmp_path / SUB).exists()
    seen, _, result = run(attempt=2)
    assert seen == [tmp_path / SUB] and result["status"] == "succeeded"
    assert result["result"]["base_commit"] == prep.head(source)


@pytest.mark.parametrize("mode", ["fresh", "session", "existing", "replaced"])
def test_disk_full_during_start_verification(tmp_path, source, run, monkeypatch, mode):
    base = tmp_path / SUB
    repo = base / "repo"
    if mode in ("session", "existing"):
        base.mkdir(parents=True)
        (base / "draft").write_text("mine")
    if mode == "existing":
        mirror, url = prep.ensure_mirror(tmp_path, source.as_uri())
        prep.checkout(mirror, url, repo, "main", "ar/demo-" + TID)
        (repo / "draft").write_text("mine")

    def full(path, *args):
        assert path == repo and (repo / ".git").is_dir()
        if mode == "replaced":
            repo.rename(tmp_path / "moved")
            repo.mkdir()
            (repo / "draft").write_text("mine")
        raise OSError(errno.EDQUOT, "private-marker")

    monkeypatch.setattr(prep, "verify_start", full)
    seen, events, result = run(start_from={"commit": prep.head(source)},
                               session_key="demo" if mode in ("session", "existing") else None)
    assert not seen and result["error_code"] == "PREP_DISK_FULL"
    assert "private-marker" not in str(events + [result])
    if mode in ("session", "existing"):
        assert (base / "draft").read_text() == "mine"
    if mode in ("existing", "replaced"):
        assert (repo / "draft").read_text() == "mine"
    else:
        assert not repo.exists()
    if mode == "fresh":
        assert not base.exists()


@pytest.mark.parametrize("operation", ["mirror", "init", "checkout"])
def test_git_edquot_discards_partial_stage(tmp_path, run, monkeypatch, operation):
    real = prep._git
    monkeypatch.setattr(prep, "_layouts", prep.OrderedDict())

    def full(args, **kwargs):
        if args[0] == "init" and operation == ("mirror" if "--bare" in args else "init"):
            return 128, "fatal: EDQUOT private-marker"
        if args[0] == operation == "checkout":
            (kwargs["cwd"] / "partial").write_text("unfinished")
            return 128, "fatal: EDQUOT private-marker"
        return real(args, **kwargs)

    monkeypatch.setattr(prep, "_git", full)
    seen, events, result = run()
    assert not seen and result["error_code"] == "PREP_DISK_FULL"
    assert "private-marker" not in str(events + [result])
    assert not (tmp_path / SUB).exists()
    assert not list(tmp_path.rglob(".init-*"))
