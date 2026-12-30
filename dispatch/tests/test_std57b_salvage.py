"""STD-57b: a finished task directory whose checkout is not the worker's receipt is checked against the remote and
rescued to ar/<task>-rescue before it goes. Local bare repositories stand in for the remote: no network, no real
credentials, no user Git config."""
import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from worker import cleanup, salvage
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
    (seed / "README").write_text("base\n")
    git(seed, "add", "README")
    git(seed, "commit", "-qm", "base")
    git(seed, "push", "-q", str(origin), "main")
    work = tmp_path / "work"
    task = work / TID
    task.mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(origin), str(task / "repo"))
    return work, task, origin, git(seed, "rev-parse", "HEAD")


def remove(work, task, origin, base, policy=None, **kw):
    policy = policy or Policy(work)
    kw.setdefault("remote", str(origin))
    return cleanup.remove_dir(work, task, policy, base, salvage=True, **kw), policy


def branches(origin):
    out = git(origin, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
    return dict(line.split() for line in out.splitlines())


def test_receipt_needs_no_remote(env):
    work, task, origin, base = env
    ok, policy = remove(work, task, origin, base, remote=None)
    assert ok and not task.exists() and policy.reasons == {} and set(branches(origin)) == {"main"}


def test_agent_pushed_itself(env):
    work, task, origin, base = env
    repo = task / "repo"
    (repo / "work.txt").write_text("done\n")
    git(repo, "add", "work.txt")
    git(repo, "commit", "-qm", "agent work")
    git(repo, "push", "-q", "origin", "HEAD:refs/heads/agent/own-branch")
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists()
    assert policy.reasons == {"already_pushed": 1}
    assert set(branches(origin)) == {"main", "agent/own-branch"}   # no rescue branch needed


def test_merged_on_remote_after_push(env, tmp_path):
    """The remote moved past the agent's commit (merged, then more on top): found by fetching, not rescued."""
    work, task, origin, base = env
    repo = task / "repo"
    git(repo, "commit", "-qm", "agent", "--allow-empty")
    git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(origin), str(other))
    git(other, "commit", "-qm", "later", "--allow-empty")
    git(other, "push", "-q", "origin", "main")
    ok, policy = remove(work, task, origin, base)
    assert ok and policy.reasons == {"already_pushed": 1} and set(branches(origin)) == {"main"}


def test_unpushed_commits_rescued(env):
    work, task, origin, base = env
    repo = task / "repo"
    git(repo, "commit", "-qm", "one", "--allow-empty")
    first = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-qc", "side", base)
    git(repo, "commit", "-qm", "side work", "--allow-empty")
    side = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-qm", "dropped", "--allow-empty")
    dropped = git(repo, "rev-parse", "HEAD")
    git(repo, "reset", "-q", "--hard", side)      # only in the reflog now
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {"unpushed_rescued": 1}
    rescue = branches(origin)[f"ar/{TID}-rescue"]
    for sha in (first, side, dropped):
        git(origin, "merge-base", "--is-ancestor", sha, rescue)


def test_dirty_rescued(env):
    work, task, origin, base = env
    repo = task / "repo"
    (repo / "README").write_text("edited\n")
    (repo / "new.txt").write_text("untracked work\n")
    (repo / ".gitignore").write_text("build/\n")
    (repo / "build").mkdir()
    (repo / "build/out.o").write_text("artifact")
    git(repo, "update-index", "--assume-unchanged", "README")   # hidden from status: still saved
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {"dirty_rescued": 1}
    rescue = branches(origin)[f"ar/{TID}-rescue"]
    assert git(origin, "show", f"{rescue}:README") == "edited"
    assert git(origin, "show", f"{rescue}:new.txt") == "untracked work"
    assert git(origin, "rev-parse", f"{rescue}^") == base
    assert "build/out.o" not in git(origin, "ls-tree", "-r", "--name-only", rescue)   # ignored: not work


def test_nested_clone(env, monkeypatch):
    work, task, origin, base = env
    nested = task / "scratch" / "clone"
    git(task, "clone", "-q", str(origin), str(nested))
    git(nested, "commit", "-qm", "nested work", "--allow-empty")
    sha = git(nested, "rev-parse", "HEAD")
    ok, policy = remove(work, task, origin, base)       # a local-path origin from the agent's own config: not trusted
    assert not ok and task.exists() and policy.reasons == {"no_remote": 1}
    monkeypatch.setattr(salvage, "LOCAL_REMOTES", True)
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {"unpushed_rescued": 1}
    assert branches(origin)[f"ar/{TID}-rescue"] == sha


def test_nested_clone_already_pushed_and_plain_dir(env, monkeypatch):
    monkeypatch.setattr(salvage, "LOCAL_REMOTES", True)
    work, task, origin, base = env
    nested = task / "clone"
    git(task, "clone", "-q", str(origin), str(nested))
    (task / "notes").mkdir()
    (task / "notes/a.txt").write_text("x")
    ok, policy = remove(work, task, origin, base)
    assert ok and policy.reasons == {"already_pushed": 1}


def test_clone_inside_repo(env, monkeypatch):
    monkeypatch.setattr(salvage, "LOCAL_REMOTES", True)
    work, task, origin, base = env
    inner = task / "repo" / "vendor" / "lib"
    git(task, "clone", "-q", str(origin), str(inner))
    git(inner, "commit", "-qm", "inner work", "--allow-empty")
    sha = git(inner, "rev-parse", "HEAD")
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {"dirty_rescued": 1}   # repo/ holds it as a gitlink
    got = branches(origin)
    assert sha in got.values()
    outer = got[f"ar/{TID}-rescue"] if got[f"ar/{TID}-rescue"] != sha else next(
        v for k, v in got.items() if k.startswith(f"ar/{TID}-rescue-"))
    assert git(origin, "ls-tree", outer, "vendor/lib").split()[2] == sha


def test_push_failed_keeps(env, tmp_path):
    work, task, origin, base = env
    repo = task / "repo"
    git(repo, "commit", "-qm", "local only", "--allow-empty")
    hook = origin / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\necho refused by test >&2\nexit 1\n")
    hook.chmod(0o755)
    ok, policy = remove(work, task, origin, base)
    assert not ok and task.exists() and policy.reasons == {"push_failed": 1}
    note = policy.notes[0]
    assert note["code"] == "push_failed"
    # the receipt carries Git's own (sanitized) words, never the machine's paths or the remote URL
    assert note["detail"].startswith(f"{TID}/repo: git push: refused by the remote (hook / branch protection) (")
    assert "refused by test" in note["detail"] and str(tmp_path) not in note["detail"]
    ok, policy = remove(work, task, origin, base, remote=str(tmp_path / "missing.git"))
    assert not ok and task.exists() and policy.reasons == {"push_failed": 1}
    assert "remote unreachable" in policy.notes[0]["detail"] and str(tmp_path) not in policy.notes[0]["detail"]
    hook.unlink()
    ok, policy = remove(work, task, origin, base, remote=None)     # an older server: no trusted remote
    assert not ok and policy.reasons == {"no_remote": 1}


def test_dirty_too_large_keeps(env, monkeypatch):
    work, task, origin, base = env
    monkeypatch.setattr(salvage, "MAX_FILE", 10)
    (task / "repo/big.bin").write_bytes(b"x" * 100)
    ok, policy = remove(work, task, origin, base)
    assert not ok and task.exists() and policy.reasons == {"dirty": 1} and set(branches(origin)) == {"main"}


def test_divergent_rescue_branch_not_forced(env, tmp_path):
    work, task, origin, base = env
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(origin), str(other))
    git(other, "commit", "-qm", "earlier rescue", "--allow-empty")
    git(other, "push", "-q", "origin", f"HEAD:refs/heads/ar/{TID}-rescue")
    earlier = git(other, "rev-parse", "HEAD")
    repo = task / "repo"
    git(repo, "commit", "-qm", "mine", "--allow-empty")
    sha = git(repo, "rev-parse", "HEAD")
    ok, policy = remove(work, task, origin, base)
    assert ok and policy.reasons == {"unpushed_rescued": 1}
    got = branches(origin)
    assert got[f"ar/{TID}-rescue"] == earlier and got[f"ar/{TID}-rescue-{sha[:10]}"] == sha


def test_hostile_checkout_config_not_run(env, tmp_path):
    work, task, origin, base = env
    repo = task / "repo"
    marker = tmp_path / "ran"
    git(repo, "config", "core.sshCommand", f"touch {marker}; false")
    git(repo, "config", "credential.helper", f"!touch {marker}")
    (repo / ".git/hooks/pre-push").write_text(f"#!/bin/sh\ntouch {marker}\n")
    (repo / ".git/hooks/pre-push").chmod(0o755)
    git(repo, "commit", "-qm", "x", "--allow-empty", "--no-verify")
    ok, _ = remove(work, task, origin, base)
    assert ok and not marker.exists()
    task.mkdir()
    git(tmp_path, "clone", "-q", str(origin), str(task / "repo"))
    git(task / "repo", "config", "filter.x.clean", f"touch {marker}")
    (task / "repo/new").write_text("x")
    ok, policy = remove(work, task, origin, base)
    assert not ok and policy.reasons == {"unsafe_repo": 1} and not marker.exists()


# ---------------------------------------------------------------- server + worker sweep

@pytest.fixture
def runtime(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("AGENT_RUNTIME_", "GIT_")):
            monkeypatch.delenv(key)
    root = tmp_path / "work"
    root.mkdir()
    for key, value in {
        "HOME": tmp_path, "AGENT_RUNTIME_DB": tmp_path / "test.db",
        "AGENT_RUNTIME_WORK_ROOT": root, "AGENT_RUNTIME_ENV_FILE": tmp_path / "none",
        "AGENT_RUNTIME_WORKER_TOKEN": "test-only", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }.items():
        monkeypatch.setenv(key, str(value))
    from common import config
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "none")
    from server import app
    # Only the synthetic busy set holds these directories. Avoid host-wide lsof on macOS.
    from worker import clean_policy, pace
    monkeypatch.setattr(clean_policy, "opened", lambda p, **kw: not p.is_relative_to(tmp_path))
    monkeypatch.setattr(pace, "quiet", list)
    # Keep this sweep on the temporary volume, above the disk-pressure threshold.
    from worker import homecache
    monkeypatch.setattr(homecache.shutil, "disk_usage", lambda _: SimpleNamespace(
        free=80 << 30, used=20 << 30, total=100 << 30))
    monkeypatch.setattr(homecache, "measure", lambda *args: [])
    monkeypatch.setenv("AGENT_RUNTIME_HOME_CACHE_CLEAN", "0")
    from worker.main import Worker
    monkeypatch.setattr(app, "db", app.DB(str(tmp_path / "test.db")))
    app.db.run("INSERT INTO workers(id,name,host,adapters,status) VALUES('w','worker','test','[]','online')")
    app.db.run("INSERT INTO meta(key,value) VALUES(?,?)", app.SHARED_GRACE_KEY, app.now())
    w = Worker()
    asyncio.run(w.http.aclose())
    w.worker_id = "w"
    w.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app), headers=w.headers)
    yield w, app
    asyncio.run(w.http.aclose())
    app.db.conn.close()


def test_sweep_rescues_and_reports(runtime, tmp_path, monkeypatch):
    from worker import prep
    w, app = runtime
    # Give both checkouts the worker's current provenance (configured origin and alternates).
    monkeypatch.setenv("AGENT_RUNTIME_GIT_BASE", str(tmp_path) + "/")
    monkeypatch.setattr(salvage, "LOCAL_REMOTES", True)
    origin = tmp_path / "o/r.git"
    origin.parent.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    git(seed, "commit", "-qm", "base", "--allow-empty")
    git(seed, "push", "-q", "origin", "HEAD:main")
    base = git(seed, "rev-parse", "HEAD")
    mirror = prep.mirror_dir(w.work_root, "o/r")      # this machine's mirror knows where o/r lives
    subprocess.run(["git", "init", "-q", "--bare", str(mirror)], check=True)
    git(mirror, "remote", "add", "origin", str(origin))
    done, running, stuck = f"t_{2:016x}", f"t_{3:016x}", f"t_{4:016x}"
    for tid in (done, stuck):
        git(tmp_path, "clone", "-q", str(origin), str(w.work_root / tid / "repo"))
        git(w.work_root / tid / "repo", "commit", "-qm", f"{tid} work", "--allow-empty")
    (w.work_root / running).mkdir()
    result = json.dumps({"base_commit": base, "commit_sha": base})
    for tid, status, repo in ((done, "succeeded", "o/r"), (running, "running", "o/r"),
                              (stuck, "succeeded", "o/missing")):
        app.db.run("INSERT INTO tasks(id,worker_id,kind,status,finished_at,repo,result) VALUES(?,'w','run',?,?,?,?)",
                   tid, status, app.now(-50000) if status == "succeeded" else None, repo, result)
    stuck_mirror = prep.mirror_dir(w.work_root, "o/missing")
    subprocess.run(["git", "init", "-q", "--bare", str(stuck_mirror)], check=True)
    missing = tmp_path / "o/missing.git"
    git(stuck_mirror, "remote", "add", "origin", str(missing))
    for tid, cache, remote in ((done, mirror, origin), (stuck, stuck_mirror, missing)):
        checkout = w.work_root / tid / "repo"
        git(checkout, "remote", "set-url", "origin", str(remote))
        (checkout / ".git/objects/info/alternates").write_text(str(cache / "objects") + "\n")
        assert w.repo_remote("o/" + remote.stem, checkout) == str(remote)

    async def exercise():
        await w.cleanup_once()
        report = w.cleanup_report
        assert report["reasons"] == {"unpushed_rescued": 1, "push_failed": 1, "not_finished": 1}
        assert report["notes"][0]["code"] == "push_failed" and stuck in report["notes"][0]["detail"]
        r = await w.post("/w/heartbeat", {"worker_id": "w", "cleanup": report})
        r.raise_for_status()
        view = app.machine_view("test")["cleanup"]
        assert view["reasons"] == report["reasons"] and view["notes"][0]["code"] == "push_failed"

    asyncio.run(exercise())
    assert not (w.work_root / done).exists() and (w.work_root / stuck / "repo").exists()
    assert f"ar/{done}-rescue" in git(origin, "for-each-ref", "--format=%(refname:short)")


def test_admin_page_labels():
    page = chinese((Path(__file__).parent.parent / "server/static/admin.html").read_text())
    for code in ("unpushed_rescued", "dirty_rescued", "push_failed", "not_finished", "already_pushed"):
        assert code in page
