"""Test environment preparation with unavailable caches and installers, all offline."""
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_case_18_deps import make_repo, offline
from worker import deps, runtime


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".cache").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text("demo==1\n")
    return tmp_path / "work", repo, home / ".cache/uv"


@pytest.mark.parametrize("case", ["broken", "unmounted", "unwritable", "normal", "new", "configured", "xdg"])
def test_cache_for_both_uv_steps(checkout, monkeypatch, case):
    work, repo, cache = checkout
    target = cache.parent / "external-disk/uv"
    if case == "broken":
        cache.symlink_to(target)
    elif case == "unmounted":
        target.mkdir(parents=True)
        cache.symlink_to(target)
        monkeypatch.setattr(runtime, "mount_roots", lambda: [cache.parent])
    elif case == "unwritable":
        cache.mkdir(mode=0o555)
    elif case == "normal":
        target.mkdir(parents=True)
        cache.symlink_to(target)
        (target / "keep").write_text("existing")
    elif case == "configured":
        cache = cache.parent / "custom"
        monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    elif case == "xdg":
        cache = cache.parent / "xdg/uv"
        monkeypatch.setenv("XDG_CACHE_HOME", str(cache.parent))
    expected = work / ".cache/uv" if case in ("broken", "unmounted", "unwritable") else cache
    before = os.environ.get("UV_CACHE_DIR")
    calls = []

    def run(cmd, timeout, cwd):
        assert cmd[0] == "uv" and Path(cmd[cmd.index("--cache-dir") + 1]) == expected
        assert expected.is_dir() and not list(expected.glob(".uv-probe-*"))
        calls.append(cmd[1])
        if cmd[1] == "venv":
            env = Path(cmd[-1])
            (env / "bin").mkdir(parents=True)
            (env / "bin/python").touch()
            (env / "lib/python3.12/site-packages").mkdir(parents=True)
        else:
            (Path(cmd[cmd.index("--target") + 1]) / "pytest-9.dist-info").mkdir()
        return 0, ""

    monkeypatch.setattr(deps, "find_uv", lambda: "uv")
    monkeypatch.setattr(deps, "_run", run)
    assert deps.ensure(work, "demo", repo)["ok"]
    assert calls == ["venv", "pip"] and os.environ.get("UV_CACHE_DIR") == before
    if case == "broken":
        assert cache.readlink() == target and not target.parent.exists()
    elif case == "unmounted":
        assert cache.readlink() == target and not list(target.iterdir())
    elif case == "unwritable":
        assert cache.stat().st_mode & 0o222 == 0 and not list(cache.iterdir())
    else:
        assert not (work / ".cache").exists()
        if case == "normal":
            assert cache.readlink() == target and (target / "keep").read_text() == "existing"


def test_real_uv_ignores_broken_configured_cache(offline, monkeypatch):
    if not deps.find_uv():
        pytest.skip("uv is not installed")
    work, repo = offline / "work", make_repo(offline / "checkout")
    link = offline / "cache-link"
    link.symlink_to(offline / "unmounted/uv")
    monkeypatch.setenv("UV_CACHE_DIR", str(link))
    monkeypatch.setattr(deps, "_build_with_pip", lambda *a: pytest.fail("unexpected pip fallback"))
    info = deps.ensure(work, "demo", repo)
    assert info["ok"] and not info["failed"] and (Path(info["dir"]) / ".ready").exists()
    assert (work / ".cache/uv/CACHEDIR.TAG").is_file()
    assert link.readlink() == offline / "unmounted/uv" and not (offline / "unmounted").exists()


@pytest.mark.parametrize("failure", ["absent", "venv", "install", "launch", "cache"])
def test_real_pip_uses_original_snapshot(offline, monkeypatch, failure):
    work, repo = offline / "work", make_repo(offline / "checkout")
    if failure == "cache":
        bad = offline / "bad-cache"
        bad.symlink_to(offline / "missing")
        monkeypatch.setenv("UV_CACHE_DIR", str(bad))
        work.mkdir()
        (work / ".cache").symlink_to(offline / "outside")
    (repo / "constraints.txt").write_text("other_dep==3.1\n")
    (repo / "requirements-dev.txt").write_text("-c constraints.txt\npytest==9.9.9\n")
    monkeypatch.setattr(deps, "find_uv", lambda: None if failure == "absent" else "fake-uv")
    what = deps.plan(repo)
    (repo / "requirements-dev.txt").write_text("changed-after-launch\n")
    commands, snapshots = [], []
    real = deps._run

    def run(cmd, timeout, cwd):
        commands.append(cmd)
        if "install" in cmd:
            assert "--only-binary" in cmd and "--target" in cmd
            snapshots.append([Path(cmd[i + 1]).read_text() for i, arg in enumerate(cmd) if arg in ("-r", "-c")])
        if cmd[0] == "fake-uv":
            assert failure != "cache"
            if failure == "launch":
                raise FileNotFoundError("uv disappeared")
            if cmd[1] == "venv":
                env = Path(cmd[-1])
                (env / "bin").mkdir(parents=True)
                (env / "bin/python").touch()
                (env / "lib/python3.11/site-packages").mkdir(parents=True)
                (env / "partial").touch()
                return (1, "uv venv failed") if failure == "venv" else (0, "")
            return 1, "uv install failed"
        assert not Path(cmd[0]).is_relative_to(deps.env_dir(work, "demo", what["key"]))
        return real(cmd, timeout, cwd)

    monkeypatch.setattr(deps, "_run", run)
    info = deps.ensure(work, "demo", repo, what=what)
    assert info["ok"] and not info["failed"] and info["detail"] == "", info
    env = Path(info["dir"])
    assert (env / ".ready").exists() and not (env / "partial").exists()
    assert deps.installed(env) == {"demo-dep": ["1.0"], "other-dep": ["3.1"], "pytest": ["9.9.9"]}
    assert tuple(map(int, info["python"].split("."))) >= (3, 11)
    assert snapshots == [["pytest==9.9.9\n", "other_dep==3.1\n", "demo_dep==1.0\n", "demo_dep\nother_dep==3.1\n"]] * (
        2 if failure == "install" else 1)
    assert any(cmd[1:4] == ["-m", "pip", "install"] for cmd in commands)
    if failure == "cache":
        assert (work / ".cache").is_symlink() and not (offline / "outside").exists()
    assert not deps.ensure(work, "demo", repo, what=what)["built"]


def test_both_failures_are_visible_and_redacted(checkout, monkeypatch):
    work, repo, _ = checkout
    monkeypatch.setattr(deps, "find_uv", lambda: "uv")
    monkeypatch.setattr(deps, "_local_pythons", lambda need: iter([("/bin/python3.12", "3.12")]))
    calls = []

    def run(cmd, timeout, cwd):
        calls.append(cmd[0])
        if cmd[0] == "uv":
            return 1, "error: download https://user:password@example.test failed " + "x" * 500
        if "venv" in cmd:
            env = Path(cmd[-1])
            (env / "bin").mkdir(parents=True)
            (env / "bin/python").touch()
            (env / "lib/python3.12/site-packages").mkdir(parents=True)
            return 0, ""
        if "--version" in cmd:
            return 0, ""
        return 1, "ERROR: No matching distribution found for pytest"

    monkeypatch.setattr(deps, "_run", run)
    info = deps.ensure(work, "demo", repo)
    assert calls[0] == "uv" and "/bin/python3.12" in calls
    assert not info["ok"] and not Path(info["dir"]).exists()
    assert len(info["detail"]) <= 300 and "password" not in info["detail"]
    assert all(word in info["detail"] for word in ("uv", "download", "venv + pip", "No matching", "pytest"))
    note = deps.note(info, project_lang="zh")
    assert "继续任务" in note and "任务目录" in note and "python3.12 -m venv" in note


def test_uv_version_request_is_never_run_as_an_executable(checkout, monkeypatch):
    work, repo, _ = checkout
    (repo / ".python-version").write_text("3.99")
    monkeypatch.setattr(deps, "find_uv", lambda: "uv")
    monkeypatch.setattr(deps.shutil, "which", lambda cmd: None)
    monkeypatch.setattr(runtime, "managed_pythons", lambda: [])

    def run(cmd, timeout, cwd):
        assert cmd[0] == "uv" and cmd[cmd.index("--python") + 1] == "3.99"
        return 1, "version unavailable"

    monkeypatch.setattr(deps, "_run", run)
    info = deps.ensure(work, "demo", repo)
    assert not info["ok"] and "version unavailable" in info["detail"] and "Python 3.99" in info["detail"]


def test_pip_skips_old_and_broken_interpreters(checkout, monkeypatch):
    work, repo, _ = checkout
    monkeypatch.setattr(deps, "sys", SimpleNamespace(version_info=(3, 10), executable="/bin/python3.10"))
    monkeypatch.setattr(deps, "find_uv", lambda: "uv")
    paths = {"python3.11": "/bin/python3.11", "python3.12": "/bin/python3.12"}
    monkeypatch.setattr(deps.shutil, "which", paths.get)
    calls = []

    def run(cmd, timeout, cwd):
        calls.append(cmd[0])
        if cmd[0] == "uv":
            assert cmd[cmd.index("--python") + 1] == "/bin/python3.10"
            return 1, "uv failed"
        if cmd[0] == "/bin/python3.11":
            return 1, "venv missing"
        assert cmd[0] == "/bin/python3.12"
        if "venv" in cmd:
            env = Path(cmd[-1])
            (env / "bin").mkdir(parents=True)
            (env / "bin/python").touch()
            (env / "lib/python3.12/site-packages").mkdir(parents=True)
        elif "install" in cmd:
            (Path(cmd[cmd.index("--target") + 1]) / "pytest-9.dist-info").mkdir()
        return 0, ""

    monkeypatch.setattr(deps, "_run", run)
    first = deps.ensure(work, "demo", repo)
    again = deps.ensure(work, "demo", repo)
    assert first["ok"] and not again["built"] and first["python"] == again["python"] == "3.12"
    assert calls[:3] == ["uv", "/bin/python3.11", "/bin/python3.12"]
