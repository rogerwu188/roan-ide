"""Regression coverage for the M6 transport and repository-config boundary."""
import os
import subprocess
from pathlib import Path

import pytest

from worker import git_safe, prep, project_cleanup, salvage
from worker.clean_policy import Keep


def git(path, *args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return subprocess.run(["git", "-C", str(path), *args], env=env, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout.strip()


def repo(tmp_path):
    path = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    git(path, "-c", "user.name=Lab", "-c", "user.email=lab@example.invalid", "commit",
        "--allow-empty", "-qm", "base")
    return path


def test_network_protocol_proxy_and_push_credentials(monkeypatch):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    values = {
        "HTTPS_PROXY": "https-proxy", "HTTP_PROXY": "http-proxy", "NO_PROXY": "no-proxy",
        "https_proxy": "https-proxy-lower", "http_proxy": "http-proxy-lower", "no_proxy": "no-proxy-lower",
        "ALL_PROXY": "all-proxy", "all_proxy": "all-proxy-lower", "GH_TOKEN": "gh-token",
        "GITHUB_TOKEN": "github-token",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    read = git_safe.environment(network=True)
    push = git_safe.environment(network="push")
    local = git_safe.environment()
    assert "https" in read["GIT_ALLOW_PROTOCOL"] and read["GIT_ALLOW_PROTOCOL"] != "file"
    assert all(read[key] == values[key] for key in values if "TOKEN" not in key)
    assert all(push[key] == values[key] for key in values)
    assert not any(key in local for key in values)


def test_standard_lfs_config_is_allowed_but_changed_value_is_rejected(tmp_path):
    path = repo(tmp_path)
    standard = {
        "filter.lfs.clean": "git-lfs clean -- %f",
        "filter.lfs.smudge": "git-lfs smudge -- %f",
        "filter.lfs.process": "git-lfs filter-process",
        "filter.lfs.required": "true",
        "lfs.repositoryformatversion": "0",
        "merge.lfs.driver": "git-lfs merge-driver %O %A %B %L",
    }
    for key, value in standard.items():
        git(path, "config", key, value)
    assert git_safe.unsafe_config_key(path) is None
    git(path, "config", "filter.lfs.clean", "git-lfs clean --evil %f")
    assert git_safe.unsafe_config_key(path) == "filter.lfs.clean"


def test_unsafe_config_reports_key_and_bundles_worktree(tmp_path):
    path = repo(tmp_path)
    (path / "README").write_text("worktree change\n")
    git(path, "config", "filter.bad.clean", "evil-command")
    rc, out = prep._git(["status", "--porcelain"], cwd=path)
    assert rc and "UNSAFE_GIT_CONFIG" in out and "filter.bad.clean" in out
    sent = []
    assert salvage.bundle(path, "repo", lambda file: sent.append(file.read_bytes())) == "bundled"
    bundle = tmp_path / "rescue.bundle"
    bundle.write_bytes(sent[0])
    subprocess.run(["git", "bundle", "verify", str(bundle)], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_gitmodules_status_is_non_recursive_and_cleanup_is_conservative(tmp_path):
    path = repo(tmp_path)
    (path / ".gitmodules").write_text('[submodule "nested"]\n\tpath = nested\n\turl = https://example.invalid/nested.git\n')
    git(path, "add", ".gitmodules")
    assert prep._git(["status", "--porcelain"], cwd=path)[0] == 0
    with pytest.raises(Keep) as exc:
        project_cleanup.clean(path)
    assert exc.value.code == "unsafe_repo"
