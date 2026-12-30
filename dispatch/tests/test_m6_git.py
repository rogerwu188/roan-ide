"""M6. Disposable repositories, local transports and synthetic secrets only."""
import asyncio
import os
import shlex
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from test_std57b_salvage import TID, branches, env, git, remove  # noqa: F401
from worker import cleanup, main, prep, project_cleanup, resguard, salvage
from worker.clean_policy import Keep, Policy


def script(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return path


def plant(repo, marker, *, redirect=False):
    hooks = repo / (".git/other-hooks" if redirect else ".git/hooks")
    hooks.mkdir(exist_ok=True)
    for name in ("pre-commit", "prepare-commit-msg", "commit-msg", "post-commit", "pre-push",
                 "post-checkout", "reference-transaction", "post-index-change"):
        script(hooks / name, f'touch "{marker}"')
    if redirect:
        git(repo, "config", "core.hooksPath", str(hooks))


def local(repo, *args):
    rc, out = prep._git(list(args), cwd=repo)
    assert rc == 0, out
    return out


def commit(repo, text="edit"):
    (repo / "README").write_text(text)
    local(repo, "add", "README")
    local(repo, "-c", "user.name=lab", "-c", "user.email=lab@example.invalid", "commit", "-qm", "local")
    return prep.head(repo)


@pytest.mark.parametrize("redirect", [False, True])
def test_hooks_commit_status_publish_and_cleanup(env, tmp_path, redirect):
    work, task, origin, base = env
    repo, marker = task / "repo", tmp_path / "ran"
    plant(repo, marker, redirect=redirect)
    sha = commit(repo)
    assert sha != base and not marker.exists()
    assert project_cleanup.clean(repo) == sha
    assert prep.push(repo, str(origin), "ar/current", base)["commit_sha"] == sha
    assert branches(origin)["ar/current"] == sha
    assert remove(work, task, origin, sha)[0] and not task.exists() and not marker.exists()


@pytest.mark.parametrize("key", [
    "core.fsmonitor", "core.sshCommand", "core.pager", "core.editor", "core.askPass",
    pytest.param("credential.helper", id="helper"), "diff.external", "gpg.program", "gpg.ssh.program", "remote.origin.receivepack",
    "remote.origin.uploadpack", "remote.origin.vcs", "pager.status", "uploadpack.packObjectsHook",
    "core.alternateRefsCommand",
])
def test_fixed_settings(env, tmp_path, key):
    work, task, origin, base = env
    repo, marker = task / "repo", tmp_path / "ran"
    program = script(tmp_path / "program", f'touch "{marker}"')
    git(repo, "config", "commit.gpgSign", "true")
    git(repo, "config", key, ("!" if key == "credential.helper" else "") + str(program))
    sha = commit(repo)
    assert sha != base and prep.code_changed(repo, base, sha, [])
    (repo / "README").write_text("snapshot")
    assert "snapshot" in local(repo, "diff")
    assert "README" in salvage.changed(repo)
    ok, policy = remove(work, task, origin, base)
    assert ok, policy.notes
    assert git(origin, "show", f"ar/{TID}-rescue:README") == "snapshot"
    assert not marker.exists() and not task.exists()


@pytest.mark.parametrize("key", ["filter.m6.clean", "filter.m6.process", "filter.m6.smudge", "diff.m6.command",
                                 "diff.m6.textconv", "merge.m6.driver", "include.path", "includeIf.onbranch:main.path"])
@pytest.mark.parametrize("per_tree", [False, True])
def test_dynamic_driver_fails_closed(env, tmp_path, key, per_tree):
    work, task, origin, base = env
    repo, marker = task / "repo", tmp_path / "ran"
    (repo / ".gitattributes").write_text("README filter=m6 diff=m6 merge=m6\n")
    (repo / "README").write_text("unsaved")
    cmd = str(script(tmp_path / "program", f'touch "{marker}"\ncat'))
    if key.startswith("include"):
        extra = tmp_path / "extra"
        extra.write_text(f'[filter "m6"]\n clean = {cmd}\n')
        cmd = str(extra)
    git(repo, "config", "extensions.worktreeConfig", "true")
    git(repo, "config", "--worktree" if per_tree else "--local", key, cmd)
    rc, out = prep._git(["add", "README"], cwd=repo)
    assert rc and "UNSAFE_GIT_CONFIG" in out
    with pytest.raises(Keep) as exc:
        project_cleanup.git(repo, "status", "--porcelain")
    assert "UNSAFE_GIT_CONFIG" in f"{exc.value.code} {exc.value}"
    with pytest.raises(Keep) as exc:
        salvage.bundle(repo, TID, lambda _: pytest.fail("dry run sent"), dry_run=True)
    assert exc.value.code == "UNSAFE_GIT_CONFIG"
    # The rescue itself is built in a neutral bare repository from a filter-free
    # snapshot: it keeps the change and never runs the task-defined command.
    sent = []
    assert salvage.bundle(repo, TID, lambda f: sent.append(f.read_bytes())) == "bundled"
    assert len(sent) == 1 and not marker.exists()
    assert restored(tmp_path, origin, sent[0]) == {"README": "unsaved", ".gitattributes": "README filter=m6 diff=m6 merge=m6\n"}
    ok, _ = remove(work, task, origin, base)
    assert not ok and (repo / "README").read_text() == "unsaved"
    assert not marker.exists()


def restored(tmp_path, origin, data):
    """Unpack a rescue bundle with a clean Git on top of origin's history (a bundle only carries
    what origin lacks) and return the files of its newest snapshot."""
    bundle, clone = tmp_path / "rescue.bundle", tmp_path / "restored"
    bundle.write_bytes(data)
    git(tmp_path, "init", "-q", "--bare", str(clone))
    git(clone, "fetch", "-q", str(origin), "+refs/heads/*:refs/origin/*")
    git(clone, "bundle", "verify", "-q", str(bundle))
    git(clone, "fetch", "-q", str(bundle), "+refs/*:refs/bundle/*")
    known = set(git(clone, "rev-list", "--all", "--not", "--glob=refs/bundle/*").split())
    new = git(clone, "rev-list", "--glob=refs/bundle/*", "--not", "--glob=refs/origin/*").split()
    assert len(new) == 1 and not known, (new, known)
    names = git(clone, "ls-tree", "-r", "--name-only", new[0]).split()
    return {n: git(clone, "cat-file", "blob", f"{new[0]}:{n}") + "\n" * (n == ".gitattributes")
            for n in names}


@pytest.mark.parametrize("key", ["remote.origin.url", "remote.origin.pushurl", "insteadOf", "pushInsteadOf",
                                 "remote.origin.mirror", "ext"])
def test_publication_is_bound_to_worker_url(env, tmp_path, key):
    work, task, origin, base = env
    repo, other, marker = task / "repo", tmp_path / "other.git", tmp_path / "ran"
    git(tmp_path, "init", "--bare", "-q", str(other))
    sha = commit(repo)
    if key == "ext":
        git(repo, "config", "protocol.ext.allow", "always")
        git(repo, "config", f"url.ext::touch {marker}.insteadOf", str(origin))
    elif key in ("insteadOf", "pushInsteadOf"):
        git(repo, "config", f"url.{other}.{key}", str(origin))
    else:
        git(repo, "config", key, "true" if key.endswith("mirror") else str(other))
    plant(repo, marker)
    assert prep.push(repo, str(origin), "ar/current", base)["commit_sha"] == sha
    assert branches(origin) == {"main": base, "ar/current": sha}
    sha2 = commit(repo, "stranded")
    assert prep.rescue(repo, str(origin), TID)["commit_sha"] == sha2
    assert branches(origin)[f"ar/{TID}-rescue"] == sha2
    assert not branches(other) and not marker.exists()


def test_checkpoint_uses_only_objects_and_bundle_keeps_changes(env, tmp_path):
    _, task, origin, base = env
    repo, marker = task / "repo", tmp_path / "ran"
    mirror, url = prep.ensure_mirror(tmp_path, origin.as_uri())
    prep.fetch_ref(mirror, "main")
    sha = commit(repo)
    plant(repo, marker)
    git(repo, "config", "core.fsmonitor", str(script(tmp_path / "monitor", f'touch "{marker}"')))
    git(repo, "config", "uploadpack.packObjectsHook", str(tmp_path / "monitor"))
    assert prep.checkpoint(mirror, repo, TID, sha)
    resumed = tmp_path / "resumed"
    assert prep.checkout(mirror, url, resumed, sha, "ar/next")["commit"] == sha
    (repo / "draft").write_text("kept")
    out = tmp_path / "work.bundle"
    assert salvage.bundle(repo, TID, lambda f: out.write_bytes(f.read_bytes()), receipt=base) == "bundled"
    git(resumed, "bundle", "verify", str(out))
    assert not marker.exists()


def test_worktree_and_private_config(env, tmp_path):
    _, task, _, _ = env
    repo, tree, marker = task / "repo", task / "turn", tmp_path / "ran"
    plant(repo, marker, redirect=True)
    git(repo, "config", "extensions.worktreeConfig", "true")
    worker = main.Worker.__new__(main.Worker)
    rc, _ = asyncio.run(worker.git(str(repo), "worktree", "add", "-b", "ar/turn", str(tree)))
    assert not rc and prep.linked_checkout(repo, tree, "ar/turn")
    git(tree, "config", "--worktree", "core.fsmonitor", str(script(tmp_path / "monitor", f'touch "{marker}"')))
    assert resguard.exclude_from_git(tree)
    assert prep.head(tree) == project_cleanup.clean(tree)
    git(tree, "config", "--worktree", "filter.bad.clean", str(tmp_path / "monitor"))
    with pytest.raises(salvage.GitError):
        salvage.changed(tree)
    with pytest.raises(Keep):
        project_cleanup.git(repo / ".git", "worktree", "remove", str(tree))
    assert tree.exists()
    git(tree, "config", "--worktree", "--unset", "filter.bad.clean")
    project_cleanup.git(repo / ".git", "worktree", "remove", str(tree))
    assert not tree.exists()
    assert not marker.exists()


def test_unverified_nested_remote_gets_bundle(env, tmp_path):
    work, task, origin, base = env
    nested = task / "private"
    git(task, "clone", "-q", str(origin), str(nested))
    commit(nested)
    git(nested, "config", "remote.origin.url", "https://example.invalid/fake.git")
    sent = []
    policy = Policy(work)
    policy.send_bundle = lambda tid, f, name: sent.append((tid, f.stat().st_size))
    ok, _ = remove(work, task, origin, base, policy=policy)
    assert ok and sent and sent[0][0] == TID and sent[0][1] > 0


def test_every_git_child_uses_minimal_environment(env, monkeypatch, tmp_path):
    work, task, origin, base = env
    repo = task / "repo"
    blocked = ("AGENT_RUNTIME_WORKER_TOKEN", "AGENT_RUNTIME_OTHER", "GH_TOKEN", "GITHUB_TOKEN", "API_KEY",
               "OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "CI_JOB_TOKEN", "GIT_CONFIG_PARAMETERS",
               "GIT_EXEC_PATH", "GIT_TRACE", "GIT_EXTERNAL_DIFF", "GIT_CONFIG_VALUE_0")
    for key in blocked:
        monkeypatch.setenv(key, "placeholder")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "private"))
    seen, start = [], subprocess.Popen

    def inspect(args, **kw):
        if "git" in args:
            child = kw["env"]
            assert all(child.get(key) != "placeholder" for key in blocked)
            assert not any(k.startswith("AGENT_RUNTIME_") for k in child)
            hooks, = [v.split("=", 1)[1] for v in args if str(v).startswith("core.hooksPath=")]
            assert Path(hooks).is_dir() and not list(Path(hooks).iterdir())
            assert "core.fsmonitor=false" in args and "protocol.ext.allow=never" in args
            cwd = Path(args[args.index("-C") + 1])
            if cwd.is_relative_to(task):
                assert child["GIT_ALLOW_PROTOCOL"] == "" and "SSH_AUTH_SOCK" not in child
                assert "credential.helper=" in args and child["GIT_CONFIG_GLOBAL"] == os.devnull
            if "push" in args:
                assert not cwd.is_relative_to(task) and (cwd / "objects/info/alternates").is_file()
            seen.extend(args)
        return start(args, **kw)

    monkeypatch.setattr(subprocess, "Popen", inspect)
    sha = commit(repo)
    assert prep.push(repo, str(origin), "ar/current", base)["pushed"]
    assert cleanup._git_in(repo, ["cat-file", "--batch-check=%(objectname)"], sha + "\n") == sha
    assert salvage.run(repo, "rev-parse", "HEAD", env=dict(os.environ)) == sha
    assert resguard.exclude_from_git(repo)
    (repo / "README").write_text("snapshot")
    assert remove(work, task, origin, sha)[0]
    assert {"commit", "push", "status", "commit-tree", "cat-file"} <= set(seen)


def test_lfs_materialized_file_uses_only_worker_clean(env, tmp_path, monkeypatch):
    _, task, _, _ = env
    repo, marker = task / "repo", tmp_path / "executed"
    (repo / ".gitattributes").write_text("media filter=lfs\n")
    (repo / "media").write_text("materialized\n")
    binary = script(tmp_path / "bin/git-lfs", '''
test "$1" = clean || exit 1
test -z "$SSH_AUTH_SOCK$AGENT_RUNTIME_WORKER_TOKEN" || exit 1
sed s/materialized/pointer/''')
    monkeypatch.setenv("PATH", f"{binary.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("SSH_AUTH_SOCK", "private")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "synthetic")
    local(repo, "add", "media")
    assert local(repo, "show", ":media") == "pointer"
    git(repo, "config", "lfs.extension.test.clean", str(script(tmp_path / "bad", f'touch "{marker}"')))
    assert prep._git(["add", "media"], cwd=repo)[0]
    assert not marker.exists()


@pytest.mark.parametrize("fail", [False, True])
def test_lfs_upload_is_worker_selected_and_precedes_ref(env, tmp_path, monkeypatch, fail):
    _, task, origin, base = env
    repo, marker = task / "repo", tmp_path / "executed"
    sha = commit(repo)
    plant(repo, marker)
    (repo / ".git/lfs/objects").mkdir(parents=True)
    git(repo, "config", "lfs.url", "https://example.invalid/other")
    git(repo, "config", "lfs.customtransfer.bad.path", str(script(tmp_path / "unsafe", f'touch "{marker}"')))
    capture = tmp_path / "upload"
    binary = script(tmp_path / "bin/git-lfs", f'''
set -e
test -z "$AGENT_RUNTIME_WORKER_TOKEN"
test "$(git rev-parse --is-bare-repository)" = true
test -z "$(git config --get lfs.url)"
git config --get lfs.storage > {shlex.quote(str(capture))}
git config --get remote.origin.url >> {shlex.quote(str(capture))}
echo "$@" >> {shlex.quote(str(capture))}
exit {int(fail)}''')
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "synthetic")
    monkeypatch.setenv("PATH", f"{binary.parent}:{os.environ['PATH']}")
    result = prep.push(repo, str(origin), "ar/lfs", base)
    assert result["pushed"] is not fail
    assert capture.read_text().splitlines() == [str(repo / ".git/lfs"), str(origin), f"push origin {sha}"]
    assert branches(origin).get("ar/lfs") == (None if fail else sha)
    assert not marker.exists()


def test_retention_uses_pinned_address(env, tmp_path):
    work, task, origin, base = env
    repo, marker = task / "repo", tmp_path / "executed"
    git(repo, "switch", "-qc", f"ar/{TID}")
    git(repo, "config", "remote.origin.pushurl", str(tmp_path / "bad"))
    plant(repo, marker)
    sha = commit(repo)
    worker = main.Worker.__new__(main.Worker)
    worker.work_root = work
    worker.own_branch_push(task, str(origin), base)(repo)
    assert branches(origin)[f"ar/{TID}"] == sha and not marker.exists()


def test_ext_is_denied_even_in_transport_mode(tmp_path):
    marker = tmp_path / "ran"
    assert prep._git(["ls-remote", f"ext::touch {marker}"])[0]
    assert not marker.exists()


def test_http_auth_uses_only_worker_helper(env, tmp_path, monkeypatch):
    _, task, _, base = env
    repo, marker = task / "repo", tmp_path / "hostile"
    seen = []

    class Challenge(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(bool(self.headers.get("Authorization")))
            self.send_response(403 if seen[-1] else 401)
            self.send_header("WWW-Authenticate", 'Basic realm="test"')
            self.end_headers()

        def log_message(self, *args):
            pass

    receipt = tmp_path / "worker-ran"
    helper = script(tmp_path / "helper", f'''
test -z "$AGENT_RUNTIME_WORKER_TOKEN" || exit 1
test -f objects/info/alternates || exit 1
test "$1" = get || exit 0
touch {shlex.quote(str(receipt))}
echo username=synthetic
echo password=synthetic''')
    config = tmp_path / "worker-config"
    config.write_text(f"[credential]\n    helper = {helper}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "synthetic")
    bad = script(tmp_path / "bad-helper", f'touch "{marker}"')
    with HTTPServer(("127.0.0.1", 0), Challenge) as server:
        url = f"http://127.0.0.1:{server.server_port}/repo.git"
        git(repo, "config", "credential.helper", str(bad))
        git(repo, "config", f"credential.{url}.helper", str(bad))
        commit(repo)
        assert not receipt.exists()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert prep.push(repo, url, "ar/http", base, timeout=10)["error"] == "PUSH_FAILED"
        finally:
            server.shutdown()
            thread.join(5)
    assert seen == [False, True] and receipt.exists() and not marker.exists()


def test_ssh_identity_only_reaches_isolated_push(env, tmp_path, monkeypatch):
    _, task, origin, base = env
    repo, marker = task / "repo", tmp_path / "hostile"
    receipt = tmp_path / "received"
    sock = str(tmp_path / "worker-socket")
    worker_ssh = script(tmp_path / "worker-ssh", f'''
case " $* " in *" -G "*) exit 0;; esac
test "$SSH_AUTH_SOCK" = {shlex.quote(sock)} || exit 1
test -z "$AGENT_RUNTIME_WORKER_TOKEN" || exit 1
test -f objects/info/alternates || exit 1
echo "$@" > {shlex.quote(str(receipt))}
exec git-receive-pack {shlex.quote(str(origin))}''')
    git(repo, "config", "core.sshCommand", str(script(tmp_path / "bad-ssh", f'touch "{marker}"')))
    git(repo, "config", "remote.origin.url", "ssh://git@foreign.invalid/not-used")
    monkeypatch.setenv("GIT_SSH_COMMAND", str(worker_ssh))
    monkeypatch.setenv("SSH_AUTH_SOCK", sock)
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "synthetic")
    sha = commit(repo)
    assert not receipt.exists()
    assert prep.push(repo, "ssh://git@lease.invalid/repo", "ar/ssh", base)["pushed"]
    assert "lease.invalid" in receipt.read_text() and "foreign" not in receipt.read_text()
    assert branches(origin)["ar/ssh"] == sha and not marker.exists()


def test_unsafe_or_unreadable_config_is_not_assumed_clean(env, tmp_path):
    _, task, origin, base = env
    repo = task / "repo"
    (repo / ".git/config.worktree").symlink_to(tmp_path / "missing")
    with pytest.raises(salvage.GitError):
        salvage.changed(repo)
    assert prep._git(["push", "origin", "HEAD:refs/heads/blocked"], cwd=repo)[0] != 0
    (repo / ".git/HEAD").write_text("invalid")
    assert prep.push(repo, str(origin), "ar/missing", base)["error"] == "PREP_PATH_CONFLICT"
    assert branches(origin) == {"main": base}


@pytest.mark.parametrize("per_tree", [False, True])
def test_rescue_bundle_runs_nothing_from_tampered_config(env, tmp_path, per_tree):
    """Building the rescue bundle must not start any command the task directory's config names,
    and the bundle must hold every kind of uncommitted change."""
    work, task, origin, base = env
    repo, marker = task / "repo", tmp_path / "ran"
    (repo / ".gitattributes").write_text("* filter=m6 diff=m6 merge=m6\n")
    git(repo, "add", ".gitattributes")
    plant(repo, marker)
    plant(repo, marker, redirect=True)
    program = str(script(tmp_path / "program", f'touch "{marker}"\ncat'))
    extra = tmp_path / "extra"
    extra.write_text(f'[core]\n fsmonitor = {program}\n[filter "m6"]\n clean = {program}\n')
    git(repo, "config", "extensions.worktreeConfig", "true")
    scope = "--worktree" if per_tree else "--local"
    for key, value in (("filter.m6.clean", program), ("filter.m6.smudge", program), ("diff.m6.textconv", program),
                       ("merge.m6.driver", program), ("include.path", str(extra)), ("core.fsmonitor", program),
                       ("diff.external", program), ("core.pager", program), ("gc.recentObjectsHook", program),
                       ("core.alternateRefsCommand", program), ("uploadpack.packObjectsHook", program)):
        git(repo, "config", scope, key, value)
    assert not marker.exists()
    (repo / "README").write_text("tracked edit")
    (repo / "new.txt").write_text("untracked")
    sent = []
    assert salvage.bundle(repo, TID, lambda f: sent.append(f.read_bytes())) == "bundled"
    assert not marker.exists()
    assert restored(tmp_path, origin, sent[0]) == {
        "README": "tracked edit", "new.txt": "untracked", ".gitattributes": "* filter=m6 diff=m6 merge=m6\n"}
    with pytest.raises(Keep) as exc:
        salvage.salvage(repo, str(origin), TID, "repo")
    assert exc.value.code == "UNSAFE_GIT_CONFIG"
    assert not marker.exists() and (repo / "README").read_text() == "tracked edit"


def test_push_tokens_never_reach_local_git_or_executor(env, monkeypatch, tmp_path):
    from adapters import base as adapter_base
    _, task, origin, base = env
    repo = task / "repo"
    monkeypatch.setenv("GH_TOKEN", "gh-placeholder-token")
    monkeypatch.setenv("GITHUB_TOKEN", "github-placeholder-token")
    agent = adapter_base.agent_env({"GH_TOKEN": "from-task", "GITHUB_TOKEN": "from-task", "KEEP": "1"})
    assert "GH_TOKEN" not in agent and "GITHUB_TOKEN" not in agent and agent["KEEP"] == "1"
    for network in (False, "file", "anonymous", True, "remote"):
        child = salvage.git_safe.environment(network=network)
        assert "GH_TOKEN" not in child and "GITHUB_TOKEN" not in child, network
    seen, start = [], subprocess.Popen

    def inspect(args, **kw):
        if args and args[0] == "git":
            child = kw.get("env") or {}
            assert "GH_TOKEN" not in child and "GITHUB_TOKEN" not in child, args
            seen.append(args)
        return start(args, **kw)

    monkeypatch.setattr(subprocess, "Popen", inspect)
    sha = commit(repo)
    assert prep.push(repo, str(origin), "ar/current", base)["commit_sha"] == sha
    (repo / "README").write_text("dirty")
    sent = []
    assert salvage.bundle(repo, TID, lambda f: sent.append(f)) == "bundled"
    assert seen
