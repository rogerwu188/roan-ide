"""Publication from a blob:none + sparse checkout: local Git objects only, no network, no remote writes
outside the disposable bare repositories created here."""
import subprocess

import pytest

from worker import prep


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), "-c", "user.name=Test", "-c",
                           "user.email=test@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def partial(tmp_path, monkeypatch):
    """An origin with content outside the cone, and a blob:none clone that only has the cone's blobs."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("AGENT_RUNTIME_TOKEN", "synthetic-not-a-secret")
    source, origin, dest = tmp_path / "source", tmp_path / "origin.git", tmp_path / "work" / "repo"
    git(tmp_path, "init", "-q", "-b", "main", str(source))
    for name in ("app/main.py", "docs/big.txt", "assets/blob.bin", "README"):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(f"{name}\n" * 200)
    git(source, "add", "-A")
    git(source, "commit", "-qm", "base")
    (source / "docs/big.txt").write_text("second revision\n" * 200)   # history blob outside the cone too
    git(source, "commit", "-qam", "docs")
    git(tmp_path, "clone", "-q", "--bare", str(source), str(origin))
    git(origin, "config", "uploadpack.allowFilter", "true")
    git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    dest.parent.mkdir()
    git(tmp_path, "clone", "-q", "--filter=blob:none", "--no-checkout", "--sparse", origin.as_uri(), str(dest))
    git(dest, "sparse-checkout", "set", "app")
    git(dest, "checkout", "-q", "main")
    base = prep.head(dest)
    (dest / "app/main.py").write_text("changed\n")
    (dest / "app/new.py").write_text("new\n")
    git(dest, "add", "app")
    git(dest, "commit", "-qm", "work")
    missing = git(dest, "-c", "fetch.negotiationAlgorithm=noop", "rev-list", "--objects", "--missing=print",
                  "HEAD").splitlines()
    assert any(line.startswith("?") for line in missing), "fixture must lack blobs outside the cone"
    return origin, dest, base


def test_push_from_blobless_sparse_clone(partial):
    origin, dest, base = partial
    sha = prep.head(dest)
    before = set((origin / "objects").rglob("*"))
    result = prep.push(dest, origin.as_uri(), "ar/partial", base, timeout=60)
    assert result == {"pushed": True, "branch": "ar/partial", "commit_sha": sha}, result
    assert git(origin, "rev-parse", "refs/heads/ar/partial") == sha
    # The remote is complete: what the clone never had was already on the remote.
    git(origin, "fsck", "--connectivity-only", "--no-dangling")
    assert git(origin, "show", f"{sha}:app/main.py") == "changed"
    assert git(origin, "show", f"{sha}:docs/big.txt").startswith("second revision")
    assert set((origin / "objects").rglob("*")) != before
    # Nothing was lazily fetched into the task checkout, and its config is unchanged.
    assert any(line.startswith("?") for line in git(
        dest, "rev-list", "--objects", "--missing=print", "HEAD").splitlines())
    # A second periodic tick with the same tip is a no-op for the remote branch.
    assert prep.push(dest, origin.as_uri(), "ar/partial", base, timeout=60)["pushed"]


def test_bundle_and_rescue_from_blobless_sparse_clone(partial, tmp_path):
    origin, dest, base = partial
    sha = prep.head(dest)
    bundle = tmp_path / "out.bundle"
    prep.commit_bundle(dest, sha, base, "ar/partial", bundle)
    git(origin, "bundle", "verify", str(bundle))
    git(origin, "fetch", "-q", str(bundle), "refs/heads/ar/partial")
    assert git(origin, "rev-parse", "FETCH_HEAD") == sha
    result = prep.rescue(dest, origin.as_uri(), "t_partial")
    assert result.get("commit_sha") == sha, result
    git(origin, "fsck", "--connectivity-only", "--no-dangling")


def test_push_credential_scan_in_partial_clone(partial):
    origin, dest, base = partial
    (dest / "app/.env").write_text("synthetic")
    git(dest, "add", "app/.env")
    git(dest, "commit", "-qm", "oops")
    git(dest, "rm", "-q", "app/.env")
    git(dest, "commit", "-qm", "remove")
    result = prep.push(dest, origin.as_uri(), "ar/partial", base, timeout=60)
    assert result["error"] == "PUSH_CREDENTIAL" and not result["pushed"]
    assert subprocess.run(["git", "-C", str(origin), "rev-parse", "--verify", "-q", "refs/heads/ar/partial"],
                          capture_output=True).returncode


def test_https_proxy_and_standard_lfs_config(partial, monkeypatch):
    """The transport step gets https, the proxy variables and push credentials; nothing else of the worker."""
    _, dest, base = partial
    for key, value in prep.git_safe.STANDARD_LFS.items():
        git(dest, "config", key, value)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("GH_TOKEN", "synthetic-not-a-secret")
    seen = []
    original = prep._git_once

    def capture(args, cwd, timeout, ctx, stage, env, **kwargs):
        if args[0] == "push":
            seen.append((args, dict(env), cwd))
            return 0, ""
        return original(args, cwd, timeout, ctx, stage, env, **kwargs)

    monkeypatch.setattr(prep, "_git_once", capture)
    url = "https://github.com/example/repo.git"
    git(dest, "remote", "set-url", "--push", "origin", "https://evil.invalid/x.git")
    result = prep.push(dest, url, "ar/partial", base, timeout=60)
    assert result["pushed"], result
    (args, env, cwd), = seen
    assert args[-2:] == [url, f"{prep.head(dest)}:refs/heads/ar/partial"]
    assert "https" in env["GIT_ALLOW_PROTOCOL"].split(":")
    assert env["HTTPS_PROXY"] == "http://proxy.invalid:3128" and env["NO_PROXY"] == "localhost"
    assert env.get("GH_TOKEN") == "synthetic-not-a-secret"
    assert not any(k.startswith("AGENT_RUNTIME_") for k in env)
    assert cwd != dest and not (cwd / ".git").exists()


@pytest.fixture
def shallow(tmp_path, monkeypatch):
    """main has an old test certificate on a side branch; the task's checkout is depth 1, then main moves on."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    source, origin, dest = tmp_path / "source", tmp_path / "origin.git", tmp_path / "work" / "repo"
    key = "-----BEGIN PRIVATE KEY-----\nsynthetic fixture\n-----END PRIVATE KEY-----\n"

    def commit(name, text):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(text)
        git(source, "add", "-A")
        git(source, "commit", "-qm", name)

    git(tmp_path, "init", "-q", "-b", "main", str(source))
    commit("README", "one\n")
    commit("tests/fixtures/ca-key.pem", key)
    git(source, "branch", "side")
    commit("app.py", "one\n")
    git(tmp_path, "clone", "-q", "--bare", str(source), str(origin))
    git(origin, "config", "uploadpack.allowFilter", "true")
    git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    dest.parent.mkdir()
    git(tmp_path, "clone", "-q", "--depth=1", origin.as_uri(), str(dest))
    start = prep.head(dest)
    git(source, "checkout", "-q", "side")          # a branch cut before the task's start is merged into main later
    commit("side.py", "side\n")
    git(source, "checkout", "-q", "main")
    git(source, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    git(source, "push", "-q", str(origin), "main")
    git(dest, "checkout", "-qb", f"ar/t_{1:016x}")
    (dest / "work.py").write_text("work\n")
    git(dest, "add", "-A")
    git(dest, "commit", "-qm", "work")
    git(dest, "fetch", "-q", "origin", "main")
    git(dest, "merge", "-q", "--no-edit", "FETCH_HEAD")
    commit("later.py", "main moved on again\n")
    git(source, "push", "-q", str(origin), "main")
    return origin, dest, start, key


def test_merging_the_base_branch_again_is_not_a_credential(shallow):
    from worker import salvage
    origin, dest, start, _ = shallow
    sha = prep.head(dest)
    with prep.publication(dest) as scratch:   # what the range alone shows: main's own old certificate
        assert salvage.committed_secret(scratch, [sha], [start]) == "tests/fixtures/ca-key.pem"
    result = prep.push(dest, origin.as_uri(), f"ar/t_{1:016x}", start, timeout=60)
    assert result == {"pushed": True, "branch": f"ar/t_{1:016x}", "commit_sha": sha}, result


@pytest.mark.parametrize("name", [".env", "tests/fixtures/new.pem"])
def test_a_new_credential_is_still_blocked_after_merging_the_base_branch(shallow, name):
    origin, dest, start, key = shallow
    (dest / name).parent.mkdir(parents=True, exist_ok=True)
    (dest / name).write_text(key)
    git(dest, "add", "-Af")
    git(dest, "commit", "-qm", "oops")
    git(dest, "rm", "-qf", name)
    git(dest, "commit", "-qm", "removed again")
    result = prep.push(dest, origin.as_uri(), f"ar/t_{1:016x}", start, timeout=60)
    assert not result["pushed"] and result["error"] == "PUSH_CREDENTIAL" and name in result["detail"], result


def test_no_answer_from_the_remote_keeps_the_block(shallow, monkeypatch):
    from worker import salvage
    origin, dest, start, _ = shallow

    def refuse(*a, **k):
        raise salvage.GitError("git ls-remote: remote unreachable")
    monkeypatch.setattr(salvage, "remote_tips", refuse)
    result = prep.push(dest, origin.as_uri(), f"ar/t_{1:016x}", start, timeout=60)
    assert result["error"] == "PUSH_CREDENTIAL"
