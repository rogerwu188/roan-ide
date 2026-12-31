"""A ref's .lock left in a mirror by a Git command that was killed: what the error says, when the lock is removed, and
that the worker's own ways of ending Git leave none behind. Local Git only."""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from worker import children, mirror_history, prep

GIT = shutil.which("git")
SHA_REF = "refs/runtime/base/"


def git(repo, *args):
    p = subprocess.run([GIT, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


class Mirror:
    def __init__(self, root):
        self.path = root / prep.MIRRORS / "demo.git"
        self.path.parent.mkdir(parents=True)
        subprocess.run([GIT, "init", "-q", "--bare", "--template=", str(self.path)], check=True)
        self.sha = git(self.path, "commit-tree", git(self.path, "mktree"), "-m", "one")
        self.ref = SHA_REF + self.sha
        self.lock = self.path / (self.ref + ".lock")

    def leave(self, name=None):
        lock = self.path / f"{name or self.ref}.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
        return lock

    def update(self, ctx=None):
        with prep._locked(self.path, ctx):
            prep._update(self.path, self.ref, self.sha, ctx)

    def refused(self, why):
        with pytest.raises(prep.PrepError) as e:
            self.update()
        text = str(e.value)
        assert e.value.code == "REPO_FETCH_FAILED" and why in text
        assert "退出码 128" in text and f"目标引用 {self.ref}" in text and "File exists" in text
        return text


@pytest.fixture
def mirror(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path / "work"))
    return Mirror(tmp_path / "work")


@pytest.fixture
def later(monkeypatch):
    """Three minutes on: a changed mtime alone would leave ctime at now."""
    real = time.time
    monkeypatch.setattr(prep.time, "time", lambda: real() + 180)


def test_old_leftover_is_removed_and_the_write_repeated(mirror, later):
    mirror.leave()
    other = mirror.leave("refs/heads/other")
    mirror.update()
    assert git(mirror.path, "rev-parse", mirror.ref) == mirror.sha
    assert not mirror.lock.exists() and other.exists()              # only the one Git named


def test_default_branch_lock(mirror, later):
    lock = mirror.leave("HEAD")
    with prep._locked(mirror.path, None):
        prep._based(mirror.path, "", False, "refs/heads/trunk", mirror.sha, None)
    assert git(mirror.path, "symbolic-ref", "HEAD") == "refs/heads/trunk" and not lock.exists()


def test_new_lock_stays(mirror):
    mirror.leave()
    mirror.refused("2 分钟内有变动")
    assert mirror.lock.exists()


def test_lock_in_use_stays(mirror, later):
    mirror.leave()
    code = "import sys; f = open(sys.argv[1], 'a'); print(1, flush=True); sys.stdin.read()"
    with subprocess.Popen([sys.executable, "-c", code, str(mirror.lock)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as p:
        p.stdout.readline()
        mirror.refused("有进程正在使用")
        p.stdin.close()
        p.wait(10)
    assert mirror.lock.exists()
    mirror.update()


@pytest.mark.skipif(sys.platform != "linux", reason="file leases")
def test_kernel_sees_a_user_that_proc_does_not_show(mirror, later, monkeypatch):
    mirror.leave()
    monkeypatch.setattr(prep, "_lock_in_use", lambda path: "")
    with mirror.lock.open("a"):
        mirror.refused("有进程正在使用")
    assert mirror.lock.exists()


@pytest.mark.parametrize("rc,out,err,why", [(0, b"p1\n", b"", "正在使用"), (1, b"", b"", ""),
                                            (1, b"", b"cannot stat", "查不出"), (None, b"", b"", "查不出")])
def test_lsof_answers(monkeypatch, rc, out, err, why):
    def run(cmd, **kw):
        if rc is None:
            raise FileNotFoundError(cmd[0])
        return subprocess.CompletedProcess(cmd, rc, out, err)
    monkeypatch.setattr(prep.sys, "platform", "darwin")
    monkeypatch.setattr(prep.subprocess, "run", run)
    said = prep._lock_in_use("/x.lock")
    assert why in said and bool(said) == bool(why)


def test_unknown_use_counts_as_use(mirror, later, monkeypatch):
    mirror.leave()
    monkeypatch.setattr(prep, "_lock_in_use", lambda path: "查不出是否有进程占用")
    mirror.refused("查不出是否有进程占用")
    assert mirror.lock.exists()


def test_lock_outside_the_own_mirrors_stays(mirror, later, tmp_path, monkeypatch):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    lock = outside / (mirror.sha + ".lock")
    lock.touch()
    with prep._locked(mirror.path, None):
        for found in (str(lock), "../../../elsewhere/" + lock.name, str(mirror.path / "config.lock")):
            assert "不在本工位" in prep._drop_stale_lock(mirror.path, found)
        # a link inside the mirror that leads out of it
        (mirror.path / "refs/runtime").mkdir()
        (mirror.path / "refs/runtime/base").symlink_to(outside)
        assert prep._drop_stale_lock(mirror.path, str(mirror.lock))
    mirror.refused("没有清理")
    assert lock.exists()
    # a mirror below another worker's directory
    (mirror.path / "refs/runtime/base").unlink()
    mirror.leave()
    (tmp_path / "other" / prep.MIRRORS).mkdir(parents=True)
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path / "other"))
    mirror.refused("不在本工位")
    assert mirror.lock.exists()


def test_not_a_plain_file_or_without_the_mutex(mirror, later):
    mirror.leave()
    with pytest.raises(prep.PrepError, match="没有持有镜像互斥锁"):
        prep._update(mirror.path, mirror.ref, mirror.sha, None)
    mirror.lock.unlink()
    mirror.lock.symlink_to(mirror.path / "HEAD")
    mirror.refused("普通文件")
    assert mirror.lock.is_symlink() and (mirror.path / "HEAD").exists()


def test_what_git_said_is_redacted(mirror, monkeypatch):
    home = str(Path.home())
    secret = "ghp_" + "a1B2" * 9
    said = (f"fatal: cannot write {home}/work/x and /Users/someone/y and /home/other/z\n"
            f"https://user:{secret}@example.invalid/a.git ssh://me:hunter2@example.invalid/b {secret} "
            f"access_token=abc123 Authorization: Basic Zm9vOmJhcg==\n" + "tail " * 200)
    monkeypatch.setattr(prep, "_git", lambda *a, **kw: (128, said))
    with pytest.raises(prep.PrepError) as e:
        prep._update(mirror.path, mirror.ref, mirror.sha, None)
    text = str(e.value)
    for hidden in (home, "someone", "other", secret, "hunter2", "abc123", "Zm9v", "\n"):
        assert hidden not in text, hidden
    assert "cannot write ~/work/x" in text and "退出码 128" in text and mirror.ref in text
    assert len(text.partition("git：")[2]) == 300


@pytest.fixture
def held_git(tmp_path, monkeypatch):
    """A real `git` that stops for a while with the ref's lock in its hands (its own hook, before the commit)."""
    hooks, bin_ = tmp_path / "hooks", tmp_path / "bin"
    hooks.mkdir()
    bin_.mkdir()
    (hooks / "reference-transaction").write_text('#!/bin/sh\n[ "$1" = prepared ] && exec sleep 20\nexit 0\n')
    (bin_ / "git").write_text(f'''#!/bin/sh
for a; do shift
  case $a in core.hooksPath=*) a="core.hooksPath={hooks}";; esac
  set -- "$@" "$a"
done
exec {GIT} "$@"
''')
    for f in (hooks / "reference-transaction", bin_ / "git"):
        f.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")


def test_time_limit_leaves_no_lock(mirror, held_git, monkeypatch):
    seen, stop = [], children.stop
    monkeypatch.setattr(children, "stop", lambda p: (seen.append(mirror.lock.exists()), stop(p)))
    with pytest.raises(prep.PrepError) as e:
        mirror.update(prep.Ctx(4))
    assert e.value.code == "PREP_TIMEOUT" and seen == [True] and not mirror.lock.exists()


def test_giving_way_to_an_order_leaves_no_lock(mirror, held_git, monkeypatch):
    """mirror_fresh writes this very ref under the watch that ends its Git command when an order arrives."""
    seen, stop = [], children.stop
    monkeypatch.setattr(children, "stop", lambda p: (seen.append(mirror.lock.exists()), stop(p)))
    monkeypatch.setattr(mirror_history, "YIELD_SECONDS", 0.05)
    with pytest.raises(BlockingIOError):
        with mirror_history.idle_commands(30, lambda: not mirror.lock.exists()) as ctx:
            mirror.update(ctx)
    assert seen and seen[0] and not mirror.lock.exists()


def test_a_command_that_ignores_the_request_is_still_ended():
    with children.child(["sh", "-c", "trap '' TERM; echo; while :; do sleep 0.1; done"], stdout=subprocess.PIPE) as p:
        p.stdout.readline()
        children.stop(p)
        assert p.wait(5) == -9
