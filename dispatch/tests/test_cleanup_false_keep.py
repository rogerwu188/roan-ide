"""Finished task directories kept for nothing: a committed file with a credential-like name (.env.example,
auth.ts, secret_guard.py), a file of an installed package (botocore/auth.py, certifi/cacert.pem), a linked
worktree inside the same task directory. What is really local (an untracked .env, an edited auth.ts, a worktree
of a repository elsewhere) still stays, with a reason code and a relative path in the report. Low disk does not
starve work pinned to the machine. Disposable local repositories and SQLite only: no network, no credentials."""
import asyncio
import base64
import hashlib
import os
import time
import subprocess
from pathlib import Path

import pytest

from server import app as server
from worker import cleanup, deps, salvage
from worker.clean_policy import Policy
from page_source import chinese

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
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    files = {".env.example": "API_KEY=\n", "platform/worker/src/auth.ts": "export const auth = 1\n",
             "engine/sampleproject_engine/secret_guard.py": "GUARD = 1\n", "docs/deploy-credentials.md": "# how-to\n",
             "README": "base\n", ".gitignore": ".env\n.venv/\n__pycache__/\nnode_modules/\n"}
    for name, text in files.items():
        (seed / name).parent.mkdir(parents=True, exist_ok=True)
        (seed / name).write_text(text)
    git(seed, "add", "-A")
    git(seed, "commit", "-qm", "base")
    git(seed, "push", "-q", str(origin), "main")
    work = tmp_path / "work"
    task = work / TID
    task.mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(origin), str(task / "repo"))
    # what running the tests leaves behind: bytecode of a committed source
    cache = task / "repo/engine/sampleproject_engine/__pycache__"
    cache.mkdir()
    (cache / "secret_guard.cpython-311.pyc").write_bytes(b"\x00bytecode")
    return work, task, origin, git(seed, "rev-parse", "HEAD")


def remove(work, task, origin, base, policy=None):
    policy = policy or Policy(work)
    return cleanup.remove_dir(work, task, policy, base, remote=str(origin), salvage=True), policy


def b64(data):
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def install(site, dist, files, record=None):
    """A distribution as pip leaves it: the files and a RECORD with their hashes."""
    info = site / f"{dist}.dist-info"
    info.mkdir(parents=True, exist_ok=True)
    rows = []
    for name, data in files.items():
        (site / name).parent.mkdir(parents=True, exist_ok=True)
        (site / name).write_bytes(data)
        rows.append(f"{name},sha256={b64((record or {}).get(name, data))},{len(data)}")
    rows.append(f"{dist}.dist-info/RECORD,,")
    (info / "RECORD").write_text("\n".join(rows) + "\n")


def branches(origin):
    out = git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return set(out.splitlines())


# --- 1. credential-like names: committed and unchanged, or a file of an installed package ------------------

def test_committed_names_and_packages_removed(env):
    work, task, origin, base = env
    repo = task / "repo"
    git(repo, "branch", "fix-auth")                          # refs/heads/fix-auth: a ref name, not a secret
    site = repo / ".venv/lib/python3.11/site-packages"       # ignored by the checkout, installed by pip
    install(site, "botocore-1.0", {"botocore/auth.py": b"# signing\n",
                                   "botocore/data/secretsmanager/service-2.json": b"{}"})
    install(site, "certifi-2024.0", {"certifi/cacert.pem": b"-----BEGIN CERTIFICATE-----\nx\n"})
    (site / "botocore/__pycache__").mkdir()
    (site / "botocore/__pycache__/auth.cpython-311.pyc").write_bytes(b"\x00")
    mods = repo / "node_modules/@octokit/auth-token"
    mods.mkdir(parents=True)
    (mods / "package.json").write_text("{}")
    (mods / "index.js").write_text("module.exports = 1\n")
    ok, policy = remove(work, task, origin, base)
    # ignored files make it "not the receipt": checked against the remote, nothing to rescue
    assert ok and not task.exists() and policy.reasons == {"already_pushed": 1} and policy.notes == []
    assert branches(origin) == {"main"}


@pytest.mark.parametrize("case", ["untracked_env", "ignored_env", "edited_auth", "staged_only", "symlink",
                                  "edited_pyc_source"])
def test_local_files_kept(env, case):
    work, task, origin, base = env
    repo = task / "repo"
    expect = {"untracked_env": "repo/.env", "ignored_env": "repo/.env", "edited_auth": "repo/platform/worker/src/auth.ts",
              "staged_only": "repo/config/credentials.json", "symlink": "repo/secrets",
              "edited_pyc_source": "repo/engine/sampleproject_engine/secret_guard.py"}[case]
    if case in ("untracked_env", "ignored_env"):
        (repo / ".env").write_text("API_KEY=real\n")           # .gitignore has .env: ignored either way
        if case == "untracked_env":
            (repo / ".gitignore").write_text("")
    elif case == "edited_auth":
        (repo / "platform/worker/src/auth.ts").write_text("export const auth = 'changed'\n")
    elif case == "staged_only":
        (repo / "config").mkdir()
        (repo / "config/credentials.json").write_text("{}")
        git(repo, "add", "config/credentials.json")            # in the index, never committed
    elif case == "symlink":
        (repo / "secrets").symlink_to(repo / "README")
    else:
        (repo / "engine/sampleproject_engine/secret_guard.py").write_text("GUARD = 2\n")
    ok, policy = remove(work, task, origin, base)
    assert not ok and task.exists() and policy.reasons == {"protected": 1}
    [note] = policy.notes
    assert note["code"] == "protected" and note["detail"].startswith(f"{TID}/{expect}")
    assert str(work) not in note["detail"]                    # relative, never the machine's own paths
    assert branches(origin) == {"main"}                        # nothing pushed for a directory that stays


def test_assume_unchanged_does_not_hide_an_edit(env):
    work, task, origin, base = env
    repo = task / "repo"
    (repo / "platform/worker/src/auth.ts").write_text("export const auth = 'changed'\n")
    git(repo, "update-index", "--assume-unchanged", "platform/worker/src/auth.ts")
    ok, policy = remove(work, task, origin, base)
    assert not ok and task.exists() and policy.reasons == {"protected": 1}


@pytest.mark.parametrize("case", ["unrecorded", "hash_mismatch", "private_key", "dotenv"])
def test_vendored_files_outside_dependency_directories(env, case):
    work, task, origin, base = env
    site = task / "repo/vendor"
    install(site, "botocore-1.0", {"botocore/auth.py": b"# signing\n"})
    if case == "unrecorded":
        (site / "credentials.json").write_text("{}")
    elif case == "hash_mismatch":
        install(site, "botocore-1.0", {"botocore/auth.py": b"# signing\n"}, record={"botocore/auth.py": b"other"})
    elif case == "private_key":
        install(site, "pkg-1.0", {"pkg/server.pem": b"-----BEGIN RSA PRIVATE KEY-----\nx\n"})
    else:
        install(site, "pkg-1.0", {"pkg/.env": b"TOKEN=x\n"})
    ok, policy = remove(work, task, origin, base)
    assert not ok and task.exists() and policy.reasons == {"protected": 1}
    assert policy.notes[0]["detail"].startswith(f"{TID}/repo/vendor/")


@pytest.mark.plain_cleanup
@pytest.mark.parametrize("case", ["inside", "outside", "unpublished", "mirror"])
def test_managed_git_link(env, case):
    work, task, origin, base = env
    repo = task / "repo"
    dot = repo / ".git"
    target = (work.parent if case == "outside" else work) / "shared.git"
    if case == "unpublished":
        git(repo, "commit", "-qm", "local", "--allow-empty")
    dot.rename(target)
    dot.symlink_to(target)
    if case == "mirror":
        git(target, "config", "core.bare", "true")
        (target / "index").unlink()
    if case == "unpublished":
        ok, policy = remove(work, task, None, base)
        assert not ok and policy.reasons == {"unpushed_kept": 1}
        ok, policy = remove(work, task, origin, base, Policy(work, dry_run=True))
        assert not ok and task.exists() and branches(origin) == {"main"}
    ok, policy = remove(work, task, origin, base)
    assert (target / "HEAD").is_file()
    if case == "outside":
        assert not ok and dot.is_symlink() and policy.reasons == {"unsafe_path": 1}
    else:
        assert ok and not task.exists() and not dot.is_symlink(), policy.notes
        if case == "unpublished":
            assert policy.reasons == {"unpushed_rescued": 1}


def test_dependency_keys_and_task_credentials(env):
    work, task, origin, base = env
    for directory in ("lib/site-packages", "node_modules", ".cache/uv/archive-v0", ".cache/pip"):
        key = task / directory / "pkg/cert.key"
        key.parent.mkdir(parents=True)
        key.write_text("-----BEGIN PRIVATE KEY-----")
    token = task / "credentials.json"
    token.touch()
    ok, policy = remove(work, task, origin, base)
    assert not ok and policy.reasons == {"protected": 1}
    token.unlink()
    assert remove(work, task, origin, base)[0]


def test_old_environment_with_certifi_pruned(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in list(os.environ):
        if key.startswith("AGENT_RUNTIME_CLEAN_"):
            monkeypatch.delenv(key)
    work = tmp_path / "work"
    envs = work / deps.ENVS
    for i in range(deps.KEEP + 1):
        env = envs / (("Owner-Repo" if not i else "owner-repo") + f"-{i:012x}")
        install(env / "lib/python3.11/site-packages", "certifi-2024.0",
                {"certifi/cacert.pem": b"-----BEGIN CERTIFICATE-----\nx\n"})
        (env / ".ready").write_text("")
        os.utime(env / ".ready", (1000 + i, 1000 + i))
    policy = Policy(work)
    assert deps.prune(envs, "owner-repo", None, policy) == 1
    assert not (envs / "Owner-Repo-000000000000").exists() and policy.reasons == {}


def test_environment_taken_today_survives_newer_ones(tmp_path):
    f"""12-24, {4:d}#: two newer environments pushed out the one a running order was testing in."""
    envs = tmp_path / "work" / deps.ENVS
    now = time.time()
    for i, age in enumerate((2 * 3600, 60, 30, 3 * 86400)):
        env = envs / f"owner-repo-{i:012x}"
        env.mkdir(parents=True)
        (env / ".ready").write_text("")
        os.utime(env / ".ready", (now - age, now - age))
    assert deps.prune(envs, "owner-repo", None, Policy(tmp_path / "work")) == 1
    assert sorted(p.name[-1] for p in envs.iterdir()) == ["0", "1", "2"]


# --- 2. linked worktrees ------------------------------------------------------------------------------------

def test_internal_worktree_removed_after_check(env):
    """work/.git/worktrees/verify -> <task>/verify: the agent's own verification worktree."""
    work, task, origin, base = env
    repo = task / "repo"
    git(repo, "worktree", "add", "-q", "--detach", str(task / "verify"))
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {"already_pushed": 1} and branches(origin) == {"main"}


def test_internal_worktree_unpushed_commit_rescued(env):
    work, task, origin, base = env
    repo = task / "repo"
    git(repo, "worktree", "add", "-q", "-b", "verify", str(task / "verify"))
    git(task / "verify", "commit", "-qm", "verified", "--allow-empty")
    sha = git(task / "verify", "rev-parse", "HEAD")
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {"unpushed_rescued": 1}
    git(origin, "merge-base", "--is-ancestor", sha, f"ar/{TID}-rescue")


def test_internal_worktree_dirty_rescued(env):
    work, task, origin, base = env
    repo = task / "repo"
    git(repo, "worktree", "add", "-q", "--detach", str(task / "verify"))
    (task / "verify/notes.txt").write_text("unsaved work\n")
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {"dirty_rescued": 1}
    assert git(origin, "show", f"ar/{TID}-rescue:notes.txt") == "unsaved work"


def test_internal_worktree_of_an_agent_clone(env, monkeypatch):
    monkeypatch.setattr(salvage, "LOCAL_REMOTES", True)
    work, task, origin, base = env
    clone = task / "work"
    git(task, "clone", "-q", str(origin), str(clone))
    git(clone, "worktree", "add", "-q", "--detach", str(task / "verify"))
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {"already_pushed": 1}


def test_external_worktree_goes_alone(env, tmp_path):
    """A worktree in the task directory whose repository is elsewhere: only the part in here goes (2026-12-23)."""
    work, task, origin, base = env
    outside = tmp_path / "elsewhere"
    git(tmp_path, "clone", "-q", str(origin), str(outside))
    git(outside, "worktree", "add", "-q", "--detach", str(task / "verify"))
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {"already_pushed": 1}
    assert git(outside, "status", "--porcelain") == "" and (outside / ".git/worktrees/verify").is_dir()


def test_worktree_outside_the_task_keeps_its_files(env, tmp_path):
    """The task's repository has a worktree somewhere else: its commits are saved, its files are not touched."""
    work, task, origin, base = env
    git(task / "repo", "worktree", "add", "-q", "--detach", str(tmp_path / "away"))
    git(tmp_path / "away", "commit", "-qm", "only there", "--allow-empty")
    sha = git(tmp_path / "away", "rev-parse", "HEAD")
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {"unpushed_rescued": 1}
    assert (tmp_path / "away/.git").is_file() and git(origin, "cat-file", "-t", sha) == "commit"


def test_forged_worktree_pointer_kept(env):
    """A .git file that points into the task directory but is not listed back by the repository."""
    work, task, origin, base = env
    repo = task / "repo"
    git(repo, "worktree", "add", "-q", "--detach", str(task / "verify"))
    fake = task / "fake"
    fake.mkdir()
    (fake / ".git").write_text(f"gitdir: {repo}/.git/worktrees/verify\n")
    ok, policy = remove(work, task, origin, base)
    assert not ok and task.exists() and policy.reasons == {"unsafe_repo": 1}
    assert "does not list this worktree back" in policy.notes[0]["detail"]


def test_submodule_pointer_kept(env):
    work, task, origin, base = env
    sub = task / "sub"
    sub.mkdir()
    (task / "repo/.git/modules/sub").mkdir(parents=True)
    (sub / ".git").write_text(f"gitdir: {task}/repo/.git/modules/sub\n")
    ok, policy = remove(work, task, origin, base)
    assert not ok and task.exists() and policy.reasons == {"unsafe_repo": 1}


# --- 3. reasons and notes -------------------------------------------------------------------------------------

def test_errors_noted_with_function_type_and_relative_path(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    work = tmp_path / "work"
    (work / TID).mkdir(parents=True)

    def broken(path):
        raise PermissionError(13, "denied", str(path / "x"))

    policy = Policy(work)
    for _ in range(25):
        assert policy.attempt(broken, work / TID) is False
    assert policy.reasons == {"unknown": 25} and len(policy.notes) == 20
    assert policy.notes[0] == {"code": "unknown", "detail": f"broken: PermissionError at {TID}/x"}


def test_no_bare_keep_left():
    root = Path(__file__).resolve().parent.parent / "worker"
    for name in ("clean_policy.py", "cleanup.py", "project_cleanup.py"):
        assert "Keep()" not in (root / name).read_text(), name


def test_pool_shows_new_codes_and_notes(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin-fk")
    db = server.DB(str(tmp_path / "fk.db"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "package_info", lambda: {})
    db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
              VALUES('w','worker','local','["codex"]','["prep"]','online',8,?)""", server.now())
    report = {"at": 1_800_000_000, "removed": 0, "freed_bytes": 0, "free_bytes": 2**30,
              "reasons": {"protected": 1, "unsafe_path": 2},
              "notes": [{"code": "protected", "detail": f"{TID}/repo/.env"}]}
    asyncio.run(server.heartbeat(server.HeartbeatIn(worker_id="w", machine={"disk_free_mb": 1024}, cleanup=report)))
    view = server.machine_view("local")["cleanup"]
    assert view["reasons"] == {"protected": 1, "unsafe_path": 2} and view["notes"] == report["notes"]
    page = chinese((Path(server.__file__).parent / "static/admin.html").read_text())
    assert 'unsafe_path: "路径不安全"' in page and "上次清理" in page
    db.conn.close()


# --- 4. low disk does not starve work pinned to this machine ---------------------------------------------------

def test_low_disk_still_leases_repo_tasks(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin-fk")
    db = server.DB(str(tmp_path / "pin.db"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "package_info", lambda: {})
    for wid in ("w", "w2"):
        db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
                  VALUES(?,?,'local','["codex"]','["prep"]','online',8,?)""", wid, wid, server.now())
    db.run("INSERT INTO meta(key,value) VALUES(?,?)", server.SHARED_GRACE_KEY, server.now())
    w = db.one("SELECT * FROM workers WHERE id='w'")

    def submit(**kw):
        server.project_repositories.grant(db, server.DEFAULT_PROJECT, kw["repo"], kw["repo"])
        return server.create_task(server.TaskIn(prompt="test " + kw["repo"], **kw))[0]

    free = submit(repo="owner/free")                      # not pinned: low disk does not hold it back either
    other = submit(repo="owner/other", pin_worker="w2")   # pinned to another worker: never here
    pinned = submit(repo="owner/pinned", pin_worker="w")
    asyncio.run(server.heartbeat(server.HeartbeatIn(worker_id="w", machine={"disk_free_mb": 1})))
    assert server.low_disk("local")
    assert server.op_status(pinned["id"]).get("wait_reason") != "low_resource"
    assert server.op_status(free["id"]).get("wait_reason") != "low_resource"   # 2026-12-17: low disk only warns
    got = {server.try_lease(w)["id"], server.try_lease(w)["id"]}
    assert got == {free["id"], pinned["id"]}
    queued = {t["id"] for t in db.all("SELECT id FROM tasks WHERE status='queued' AND kind='run' AND repo IS NOT NULL")}
    assert queued == {other["id"]}
    db.conn.close()
