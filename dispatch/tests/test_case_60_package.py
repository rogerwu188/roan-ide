"""a credential-like name that the checkout really tracks (unchanged from HEAD) is not a secret of this
machine, even when a nested `.git` an agent's test run left behind shadows the checkout; a file of an installed
distribution is the package's even in a vendored `runtime/python` layout (pip --target), and a package that
ships a file its RECORD does not list (moto's test certificate) still owns it. Real credentials never pass.
Disposable local repositories only: no network."""
import base64
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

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
    work = tmp_path / "work"
    task = work / TID
    repo = task / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    files = {"engine/sampleproject_engine/secret_guard.py": "GUARD = 1\n", "ops_auth.py": "AUTH = 1\n",
             "tests/fixtures/header_auth_1.test.mjs": "export const token = 1\n",
             "tests/fixtures/admin_token_abc.test.mjs": "export const admin = 1\n",
             "config/staff_credentials.json": "{}\n", "token.json": "{}\n"}
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return work, task, repo


def b64(data):
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def install(root, dist, files, record=None):
    """An installed distribution the way pip --target / uv leave it: no site-packages, RECORD beside the code."""
    info = root / f"{dist}.dist-info"
    info.mkdir(parents=True, exist_ok=True)
    rows = []
    for name, data in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
        rows.append(f"{name},sha256={b64((record or {}).get(name, data))},{len(data)}")
    rows.append(f"{dist}.dist-info/RECORD,,")
    (info / "RECORD").write_text("\n".join(rows) + "\n")


def inspect(work, path, checkouts):
    policy = Policy(work)
    policy.attempt(lambda: policy.inspect(path, checkout=checkouts))   # the sweep records what it keeps
    return policy


# --- tracked files under a nested repository an agent's test run left behind ---------------------------------

@pytest.mark.parametrize("broken", ["unborn", "empty-dir"])
def test_tracked_files_behind_a_broken_nested_git_pass(env, broken):
    work, task, repo = env
    nested = repo / "tests/fixtures"
    if broken == "unborn":
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
    else:
        (nested / ".git").mkdir()
    policy = inspect(work, repo, [repo, nested])
    assert policy.reasons == {} and policy.notes == []


def test_a_changed_file_behind_a_broken_nested_git_stays(env):
    work, task, repo = env
    nested = repo / "tests/fixtures"
    subprocess.run(["git", "init", "-q", str(nested)], check=True)
    (nested / "header_auth_1.test.mjs").write_text("export const token = 'changed'\n")
    policy = inspect(work, repo, [repo, nested])
    assert policy.reasons == {"protected": 1}
    assert policy.notes[0]["detail"].startswith(f"{TID}/repo/tests/fixtures/header_auth_1.test.mjs")
    assert str(work) not in policy.notes[0]["detail"]


def test_untracked_file_behind_a_broken_nested_git_stays(env):
    work, task, repo = env
    nested = repo / "tests/fixtures"
    subprocess.run(["git", "init", "-q", str(nested)], check=True)
    (nested / "token.json").write_text("{}\n")
    policy = inspect(work, repo, [repo, nested])
    assert policy.reasons == {"protected": 1}
    assert "token.json" in policy.notes[0]["detail"]


def test_nested_repository_with_its_own_changed_file_stays(env):
    work, task, repo = env
    nested = repo / "nested"
    nested.mkdir()
    subprocess.run(["git", "init", "-q", str(nested)], check=True)
    (nested / "ops_auth.py").write_text("MINE = 1\n")
    git(nested, "add", "-A")
    git(nested, "commit", "-qm", "nested")
    (nested / "ops_auth.py").write_text("EDITED = 2\n")
    policy = inspect(work, repo, [repo, nested])
    assert policy.reasons == {"protected": 1}
    assert "changed since HEAD" in policy.notes[0]["detail"]


def test_a_tracked_dotenv_is_judged_like_any_tracked_file(env):
    """2026-12-23: in HEAD and unchanged it is nothing to protect here; a commit no remote has is refused where it
    would be pushed (salvage.committed_secret)."""
    work, task, repo = env
    (repo / ".env").write_text("TOKEN=real\n")
    git(repo, "add", "-f", ".env")
    git(repo, "commit", "-qm", "env")
    assert inspect(work, repo, [repo]).reasons == {}
    (repo / ".env").write_text("TOKEN=other\n")
    assert inspect(work, repo, [repo]).reasons == {"protected": 1}


# --- installed distributions outside site-packages (vendored runtime/python) ----------------------------------

def test_target_layout_package_file_passes(env):
    work, task, repo = env
    root = repo / "runtime/python"
    install(root, "botocore-1.0", {"botocore/credentials.py": b"# signing\n",
                                   "botocore/auth.py": b"# auth\n"})
    policy = inspect(work, repo, [repo])
    assert policy.reasons == {} and policy.notes == []


def test_target_layout_hash_mismatch_stays(env):
    work, task, repo = env
    root = repo / "runtime/python"
    install(root, "botocore-1.0", {"botocore/credentials.py": b"# signing\n"},
            record={"botocore/credentials.py": b"other"})
    policy = inspect(work, repo, [repo])
    assert policy.reasons == {"protected": 1}
    assert "not a file of an installed distribution" in policy.notes[0]["detail"]


def test_target_layout_env_and_pem_stay(env):
    work, task, repo = env
    root = repo / "runtime/python"
    install(root, "pkg-1.0", {"pkg/.env": b"TOKEN=real\n", "pkg/server.pem": b"-----BEGIN RSA PRIVATE KEY-----\nx\n"})
    policy = inspect(work, repo, [repo])
    assert policy.reasons == {"protected": 1}      # the .env is met first


def test_package_file_missing_from_record_still_passes(env):
    """moto ships moto/moto_proxy/cert.key without listing it: the distribution owns the directory."""
    work, task, repo = env
    root = repo / "runtime/python"
    install(root, "moto-5.0", {"moto/moto_proxy/__init__.py": b""})
    (root / "moto/moto_proxy/cert.key").write_bytes(b"-----BEGIN CERTIFICATE-----\nx\n")   # a test certificate
    policy = inspect(work, repo, [repo])
    assert policy.reasons == {} and policy.notes == []


def test_record_path_case_is_not_a_reason_to_keep(env):
    work, task, repo = env
    root = repo / "runtime/python"
    (root / "moto/moto_proxy").mkdir(parents=True)
    data = b"-----BEGIN CERTIFICATE-----\nx\n"
    (root / "moto/moto_proxy/cert.key").write_bytes(data)
    info = root / "moto-5.0.dist-info"
    info.mkdir()
    (info / "RECORD").write_text(f"Moto/moto_proxy/cert.key,sha256={b64(data)},{len(data)}\n"
                                 "moto-5.0.dist-info/RECORD,,\n")
    policy = inspect(work, repo, [repo])
    assert policy.reasons == {}


def test_unlisted_file_outside_a_package_directory_stays(env):
    work, task, repo = env
    root = repo / "runtime/python"
    install(root, "pkg-1.0", {"pkg/mod.py": b""})
    (root / "credentials.json").write_text("{}\n")
    policy = inspect(work, repo, [repo])
    assert policy.reasons == {"protected": 1}
