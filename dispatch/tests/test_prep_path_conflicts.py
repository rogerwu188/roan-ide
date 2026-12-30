"""Synthetic local Git, no worker processes, remote services or real task state."""
import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from worker import prep

TID = f"t_{1:016x}"
SUB = "projects/demo/" + TID


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "missing"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    src = tmp_path / "source"
    subprocess.run(["git", "init", "-qb", "main", src], check=True)
    subprocess.run(["git", "-C", src, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "base"], check=True)
    return src


@pytest.fixture
def run(tmp_path, source, monkeypatch):
    from worker import main
    seen, events, done = [], [], []

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, prompt, cwd, **kwargs):
            seen.append(Path(cwd))

        async def result(self):
            return {"ok": True}

    async def post(path, body):
        if path.endswith("/events"):
            events.extend(e["payload"] for e in body["events"] if e["kind"] == "prep")
        if path.endswith("/complete"):
            done.append(body)
        return SimpleNamespace(status_code=200)

    monkeypatch.setitem(main.ADAPTERS, "codex", Agent)
    monkeypatch.setattr(main, "own_secrets", set)
    monkeypatch.setattr(main.runtime, "task_env", dict)
    monkeypatch.setattr(main.deps, "ensure", lambda *args: None)
    monkeypatch.setattr(prep, "rescue", lambda *args: pytest.fail("unexpected rescue"))
    worker = main.Worker.__new__(main.Worker)
    worker.__dict__.update(work_root=tmp_path, worker_id="lab", live_adapters={}, stopping=False,
                           busy_dirs=set(), retrying={}, adapters=["codex"], procs=Mock(), post=post)

    def execute(**overrides):
        task = dict(id=TID, prompt="test", adapter="codex", repo=source.as_uri(), base_ref="main",
                    work_subdir=SUB)
        asyncio.run(worker.run_task(task | overrides))
        assert not worker.busy_dirs
        return seen, events, done[-1]
    return execute


@pytest.mark.parametrize("kind", ["file", "worktree", "link"])
def test_mirror_collision(tmp_path, source, kind):
    mirror = prep.mirror_dir(tmp_path, source.as_uri())
    mirror.parent.mkdir()
    if kind == "file":
        mirror.write_text("keep")
    elif kind == "link":
        mirror.symlink_to(source)
    else:
        subprocess.run(["git", "-C", source, "worktree", "add", "-q", "--detach", mirror], check=True)
    old = mirror.with_suffix(".git.tmp")
    old.mkdir()
    (old / "draft").write_text("keep")
    new, url = prep.ensure_mirror(tmp_path, source.as_uri())
    assert new != mirror and prep.ensure_mirror(tmp_path, url)[0] == new
    assert prep.fetch_ref(new, "main") == prep.head(source)
    assert (old / "draft").read_text() == "keep"
    if kind == "file":
        assert mirror.read_text() == "keep"
    else:
        assert prep.head(mirror) == prep.head(source) and not (mirror / "ar-last-used").exists()


@pytest.mark.parametrize("block", ["repo", "repo/.git", "repo/notes", "repo/.git/HEAD"])
def test_checkout_never_cleans_existing(tmp_path, source, block):
    mirror, url = prep.ensure_mirror(tmp_path, source.as_uri())
    path = tmp_path / block
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("keep")
    with pytest.raises(prep.PrepError, match="工作副本"):
        prep.checkout(mirror, url, tmp_path / "repo", "main", "ar/test")
    assert path.read_text() == "keep"


@pytest.mark.parametrize("kind", ["ancestor", "file", "link", "gitfile"])
def test_independent_retry(tmp_path, source, run, kind):
    base = tmp_path / SUB
    path = {"ancestor": base.parent, "gitfile": base / "repo/.git"}.get(kind, base)
    path.parent.mkdir(parents=True)
    if kind == "link":
        path.symlink_to(source)
    else:
        path.write_text("keep")
    seen, events, result = run()
    assert result["status"] == "succeeded" and events[0]["stage"] == "任务目录"
    assert seen == [tmp_path / TID if kind == "ancestor" else base.with_name(TID + "-retry-1")]
    assert path.is_symlink() if kind == "link" else path.read_text() == "keep"


@pytest.mark.parametrize("kind,stage", [("ancestor", "任务目录"), ("cache", "镜像缓存"),
                                         ("gitfile", "工作副本"), ("link", "工作副本")])
def test_session_conflict_is_private(tmp_path, source, run, kind, stage):
    base = tmp_path / SUB
    path = {"ancestor": base.parent, "cache": tmp_path / ".mirrors"}.get(kind, base / "repo/.git")
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "link":
        path.symlink_to(source / ".git")
    else:
        path.write_text("private-marker")
    seen, events, result = run(session_key="session")
    assert not seen and result["error_code"] == "PREP_PATH_CONFLICT"
    assert events[-1]["stage"] == stage and events[-1]["error"] == result["error_code"]
    assert str(tmp_path) not in str(events + [result]) and "private-marker" not in str(events + [result])
    assert path.is_symlink() if kind == "link" else path.read_text() == "private-marker"


@pytest.mark.parametrize("kind", ["plain", "reuse", "managed", "local"])
def test_private_task_directory(tmp_path, source, run, kind):
    source.chmod(0o755)
    task = tmp_path / SUB
    if kind == "reuse":
        task.mkdir(parents=True)
        task.chmod(0o755)
    repo = {"managed": source.as_uri(), "local": str(source)}.get(kind)
    seen, _, result = run(repo=repo, session_key="session")
    assert result["status"] == "succeeded" and seen == [task]
    assert task.stat().st_mode & 0o777 == 0o700
    assert source.stat().st_mode & 0o777 == 0o755


def test_local_branch_never_reset(tmp_path, source, run):
    branch = "ar/demo-" + TID
    subprocess.run(["git", "-C", source, "branch", branch], check=True)
    before = prep.head(source)
    subprocess.run(["git", "-C", source, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "second"], check=True)
    seen, events, result = run(repo=str(source))
    assert not seen and result["error_code"] == "WORKTREE_FAILED"
    assert events[-1]["stage"] == "本地工作树"
    assert subprocess.check_output(["git", "-C", source, "rev-parse", branch], text=True).strip() == before


def test_registered_worktree_with_stale_pointer(tmp_path, source, run):
    path = tmp_path / SUB
    subprocess.run(["git", "-C", source, "worktree", "add", "-q", "--detach", path], check=True)
    (path / ".git").write_text("gitdir: missing\n")
    seen, events, result = run(repo=str(source), session_key="session")
    assert not seen and result["error_code"] == "PREP_PATH_CONFLICT"
    assert events[-1]["stage"] == "本地工作树"
    assert (path / ".git").read_text() == "gitdir: missing\n"


def test_cache_collision_with_foreign_origin(tmp_path, source, run):
    path = prep.mirror_dir(tmp_path, source.as_uri())
    path.parent.mkdir()
    path.write_text("keep")
    other = path.with_suffix(".isolated.git")
    subprocess.run(["git", "init", "--bare", "-q", other], check=True)
    subprocess.run(["git", "-C", other, "remote", "add", "origin", (tmp_path / "foreign").as_uri()], check=True)
    seen, events, result = run()
    assert not seen and result["error_code"] == "PREP_PATH_CONFLICT"
    assert events[-1]["stage"] == "镜像缓存" and not (other / "ar-last-used").exists()
    assert path.read_text() == "keep"


def test_checkout_ancestor_is_file(tmp_path, source):
    mirror, url = prep.ensure_mirror(tmp_path, source.as_uri())
    parent = tmp_path / "blocked"
    parent.write_text("keep")
    with pytest.raises(prep.PrepError, match="NotADirectoryError") as exc:
        prep.checkout(mirror, url, parent / "repo", "main", "ar/test")
    assert exc.value.code == "PREP_PATH_CONFLICT" and parent.read_text() == "keep"


def test_late_path_failure_reports_stage(run, monkeypatch):
    def changed(*args):
        args[-1].say("建立镜像")
        raise NotADirectoryError(20, "private-marker", "/private/location")

    monkeypatch.setattr(prep, "ensure_mirror", changed)
    seen, events, result = run()
    assert not seen and result["error_code"] == "PREP_PATH_CONFLICT"
    assert events[-1]["stage"] == "建立镜像" and "NotADirectoryError" in result["error_msg"]
    assert "private" not in str(events + [result])
