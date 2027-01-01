f"""DISK-{2:d}# (2026-12-17): retry directories, session orders, orphan retries, uv's zero-byte .git, idle mirrors and old
codex sessions are cleaned by code. Temporary directories and SQLite only: no network, push or credentials."""
import asyncio
import json
import os
import subprocess
import time
from collections import namedtuple

import pytest

from lease_rows import leased
from worker import cleanup
from worker.clean_policy import Policy, git_marker

OLD = time.time() - 30 * 86400


def old(*paths):
    for p in paths:
        os.utime(p, (OLD, OLD), follow_symlinks=False)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                    *args], text=True, env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull,
                                                            "GIT_CONFIG_NOSYSTEM": "1"}).strip()


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "work"
    r.mkdir()
    return r


# ------------------------------------------------------------------ worker side

def test_retry_directories_are_candidates(root):
    (root / "projects/default").mkdir(parents=True)
    for name in (f"t_{1:016x}", f"t_{1:016x}-retry-1", f"projects/default/t_{1:016x}-retry-12",
                 f"t_{1:016x}-retry-x", "t_short"):
        (root / name).mkdir()
    names = sorted(p.name for p in cleanup.candidates(root))
    assert names == [f"t_{1:016x}", f"t_{1:016x}-retry-1", f"t_{1:016x}-retry-12"]


def aged(path, days=8):
    when = time.time() - days * 86400
    for p in [path, *path.rglob("*")]:
        os.utime(p, (when, when), follow_symlinks=False)


def test_orphan_retry(root, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q")
    git(src, "commit", "-qm", "base", "--allow-empty")
    gone, alive = root / f"t_{2:016x}-retry-1", root / f"t_{3:016x}-retry-1"
    git(src, "worktree", "add", "-q", "--detach", str(gone / "repo"))
    git(src, "worktree", "add", "-q", "--detach", str(alive / "repo"))
    # the original task directory holding the repository is gone: its worktree pointer dangles
    (gone / "repo/.git").write_text("gitdir: " + str(tmp_path / "deleted/.git/worktrees/repo") + "\n")
    assert cleanup.orphan_retry(gone) and not cleanup.orphan_retry(alive)
    assert not cleanup.orphan_retry(root / f"t_{2:016x}")   # only retry directories
    busy = Policy(root, {gone.name})
    assert not cleanup.remove_unowned(root, gone, busy, "orphan_retry") and gone.exists()
    assert busy.reasons["running"] == 1
    # its repository can still be read (only the worktree's entry is gone): there may be work to save
    (tmp_path / "deleted/.git/objects").mkdir(parents=True)
    policy = Policy(root)
    assert not cleanup.remove_unowned(root, gone, policy, "orphan_retry") and gone.exists()
    assert policy.reasons["salvage_failed"] == 1 and list(policy.unsaved) == [gone]
    # no object store left anywhere: nothing that could be saved, no 7 days of waiting
    (tmp_path / "deleted/.git/objects").rmdir()
    policy = Policy(root)
    assert cleanup.remove_unowned(root, gone, policy, "orphan_retry") and not gone.exists()
    assert not policy.unsaved
    assert policy.reasons["orphan_retry"] == 1 and alive.exists()
    link = root / f"t_{4:016x}-retry-1"
    link.symlink_to(alive)
    assert not cleanup.remove_unowned(root, link, Policy(root), "orphan_retry") and alive.exists()


def test_zero_byte_git_does_not_block_uv(tmp_path, monkeypatch):
    home = tmp_path / "home"
    uv = home / ".cache/uv"
    (uv / "sdists-v11").mkdir(parents=True)
    (uv / "sdists-v11/.git").write_bytes(b"")
    (uv / "sdists-v11/pkg.tar.gz").write_bytes(b"x" * 10)
    assert not git_marker(uv / "sdists-v11/.git") and git_marker(tmp_path / "missing") is False
    (tmp_path / "real").mkdir()
    (tmp_path / "real/.git").write_text("gitdir: /x\n")
    assert git_marker(tmp_path / "real/.git")
    root = tmp_path / "work"
    root.mkdir()
    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr(cleanup.shutil, "disk_usage", lambda p: Usage(100, 99, 1))
    monkeypatch.setattr(cleanup, "old_temp_files", lambda: 0)
    monkeypatch.setattr(cleanup, "HOME_CACHES", (".cache/uv",))
    policy = Policy(root)
    preview = Policy(root, dry_run=True)
    cleanup.caches(root, home, preview)
    assert preview.planned == [uv] and (uv / "sdists-v11/.git").exists()
    cleanup.caches(root, home, policy)
    assert not uv.exists(), (policy.reasons, policy.notes)


def test_shared_worker_only_reclaims_idle_local_uv_cache_under_pressure(root, tmp_path, monkeypatch):
    from worker import deps, homecache, main

    home = tmp_path / "home"
    (home / ".cache").mkdir(parents=True)
    original = home / ".cache/uv"
    original.symlink_to(tmp_path / "missing/uv")
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    uv = deps.uv_cache(root)
    assert uv == root / ".cache/uv"
    (uv / "sdists-v11").mkdir()
    (uv / "sdists-v11/.git").touch()
    other = uv.parent / "other"
    other.touch()
    paths = {item["name"]: item["paths"] for item in homecache.items(root, home)}
    assert paths["uv 缓存"] == [uv] and paths["工作目录其他"] == [other]

    Usage = namedtuple("Usage", "free")
    free = cleanup.disk_goal.MIN_FREE
    monkeypatch.setattr(cleanup.shutil, "disk_usage", lambda _: Usage(free))
    assert cleanup.caches(root, home) == 0 and uv.exists()
    free -= 1
    busy = Policy(root)
    busy.in_use.add(uv)
    assert cleanup.caches(root, home, busy) == 0 and uv.exists()
    preview = Policy(root, dry_run=True)
    assert cleanup.caches(root, home, preview) == 1 and preview.planned == [uv] and uv.exists()
    worker = main.Worker.__new__(main.Worker)
    worker.work_root, worker.tasks_only = root, True
    worker.cleanup_tasks = lambda: asyncio.sleep(0, [])
    removed, _ = asyncio.run(worker.regular_sweep(Policy(root), home))
    assert removed == 1 and not uv.exists()
    assert original.readlink() == tmp_path / "missing/uv" and other.exists()


@pytest.mark.parametrize("component", [".cache", ".cache/uv"])
def test_worker_cache_sweep_does_not_follow_links(root, tmp_path, monkeypatch, component):
    linked = root / component
    linked.parent.mkdir(exist_ok=True)
    outside = tmp_path / "external"
    (outside / "uv").mkdir(parents=True)
    linked.symlink_to(outside)
    monkeypatch.setattr(cleanup.shutil, "disk_usage", lambda _: namedtuple("Usage", "free")(1))
    assert cleanup.caches(root) == 0
    assert linked.is_symlink() and (outside / "uv").exists()


def test_hard_linked_pack_survives_in_main_repo(root, tmp_path):
    main = tmp_path / "agent-runtime/.git/objects/pack"
    main.mkdir(parents=True)
    (main / "pack-1.pack").write_bytes(b"pack")
    task = root / f"t_{5:016x}-retry-2"
    repo = task / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    os.link(main / "pack-1.pack", task / "repo/.git/objects/pack/pack-1.pack")
    # An unreadable repository cannot prove that it holds no work, even after seven days.
    head = repo / ".git/HEAD"
    original = head.read_bytes()
    head.write_text("gitdir")
    aged(task)
    assert not cleanup.remove_unowned(root, task, Policy(root), "unknown_aged")
    assert (main / "pack-1.pack").stat().st_nlink == 2
    head.write_bytes(original)
    aged(task)
    assert cleanup.remove_unowned(root, task, Policy(root), "unknown_aged") and not task.exists()
    assert (main / "pack-1.pack").read_bytes() == b"pack" and (main / "pack-1.pack").stat().st_nlink == 1


def test_idle_mirrors(root):
    base = root / ".mirrors"
    names = {"idle": "o-r-11111111.git", "fresh": "o-r-22222222.git", "borrowed": "o-r-33333333.git"}
    for key, name in names.items():
        m = base / name
        (m / "objects/pack").mkdir(parents=True)
        (m / "HEAD").write_text("ref: refs/heads/main\n")
        (m / cleanup.MIRROR_STAMP).touch()
        if key != "fresh":
            old(m / cleanup.MIRROR_STAMP)
    task = root / f"projects/default/t_{6:016x}"
    (task / "repo/.git/objects/info").mkdir(parents=True)
    (task / "repo/.git/objects/info/alternates").write_text(str(base / names["borrowed"] / "objects") + "\n")
    policy = Policy(root)
    assert cleanup.mirrors(root, policy) == 1
    assert not (base / names["idle"]).exists()
    assert (base / names["fresh"]).exists() and (base / names["borrowed"]).exists()
    assert policy.reasons["mirror"] == 1 and policy.reasons["retention"] == 1


def test_own_sessions(tmp_path):
    """an earlier change / C: only the sessions this worker's tasks wrote (cwd inside the work root), older than 3 days."""
    root = tmp_path / "work"
    task = root / f"projects/p/t_{1:016x}"
    task.mkdir(parents=True)
    day = tmp_path / ".codex/sessions/2026/11/01"
    day.mkdir(parents=True)
    claude = tmp_path / ".claude/projects/-work-t"
    claude.mkdir(parents=True)
    meta = lambda cwd: json.dumps({"type": "session_meta", "payload": {"id": "x", "cwd": str(cwd)}}) + "\n"
    stale, recent, other = day / "rollout-a.jsonl", day / "rollout-b.jsonl", day / "notes.txt"
    owner, nocwd = day / "rollout-owner.jsonl", day / "rollout-none.jsonl"
    stale.write_text(meta(task) + "{}\n")
    recent.write_text(meta(task))
    other.write_text(meta(task))
    owner.write_text(meta(tmp_path / "code"))
    nocwd.write_text("{}\n")
    mine = claude / "abc.jsonl"
    mine.write_text(json.dumps({"type": "summary"}) + "\n" + json.dumps({"type": "user", "cwd": str(task)}) + "\n")
    (claude / "abc/subagents").mkdir(parents=True)
    (claude / "abc/subagents/s.jsonl").write_text("{}")
    theirs = claude / "def.jsonl"
    theirs.write_text(json.dumps({"type": "user", "cwd": str(tmp_path)}) + "\n")
    busy = claude / "busy.jsonl"
    busy.write_text(json.dumps({"type": "user", "cwd": str(root / f"t_{7:016x}")}) + "\n")
    old(stale, other, owner, nocwd, mine, theirs, busy)
    os.utime(recent, (time.time() - 2 * 86400,) * 2)
    policy = Policy(root, {f"t_{7:016x}"})
    assert cleanup.own_sessions(tmp_path, root, policy) == 2
    assert not stale.exists() and not mine.exists() and not (claude / "abc").exists()
    assert all(p.exists() for p in (recent, other, owner, nocwd, theirs, busy))
    assert policy.reasons["own_session"] == 2
    os.utime(recent, (time.time() - 4 * 86400,) * 2)
    assert cleanup.own_sessions(tmp_path, root, policy) == 1 and not recent.exists()


# ------------------------------------------------------------------ server side (needs fastapi)

@pytest.fixture
def server(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from server import app as srv
    db = srv.DB(str(tmp_path / "d2.db"))
    monkeypatch.setattr(srv, "db", db)
    db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
              VALUES('w','worker','local','["codex"]','["prep"]','online',8,?)""", srv.now())
    db.run("INSERT INTO disk_policy(host,gib) VALUES('local',10)")
    db.run("INSERT INTO machine_info(host, disk_free_mb) VALUES('local', 102400)")
    yield srv
    db.conn.close()


def task(srv, tid, *, status="succeeded", hours=20, key=None, project="default", started=None):
    srv.db.run("""INSERT INTO tasks(id,worker_id,kind,status,created_at,started_at,finished_at,project,session_key,
                  result) VALUES(?,'w','run',?,?,?,?,?,?,?)""", tid, status, srv.now(-hours * 3600 - 60),
               srv.now(-(started if started is not None else hours) * 3600 - 30),
               srv.now(-hours * 3600) if status in srv.TERMINAL else None, project, key, json.dumps({}))
    leased(srv.db, tid)


def ask(srv, ids):
    return asyncio.run(srv.cleanup_candidates(srv.CleanupIn(worker_id="w", ids=ids)))


def test_session_older_orders_go_newest_stays(server):
    a, b, c = f"t_{8:016x}", f"t_{9:016x}", f"t_{10:016x}"
    task(server, a, key="continue:" + a, hours=30)
    task(server, b, key="continue:" + a, hours=20)
    task(server, c, key="continue:" + a, hours=10)   # newest order of a session active 10 hours ago
    out = ask(server, [a, b, c, a + "-retry-1"])
    assert sorted(out["eligible"]) == sorted(f"projects/default/{x}" for x in (a, b, a + "-retry-1"))
    assert out["held"] == {c: "session_latest"}
    assert f"projects/default/{a}-retry-1" not in out["confirmed"]


def test_idle_or_closed_session_all_go(server):
    a, b = f"t_{11:016x}", f"t_{12:016x}"
    task(server, a, key="continue:" + a, hours=9 * 24)
    task(server, b, key="continue:" + a, hours=8 * 24)   # no activity for 8 days
    assert sorted(ask(server, [a, b])["eligible"]) == [f"projects/default/{a}", f"projects/default/{b}"]
    c = f"t_{13:016x}"
    task(server, c, key="ps:default/" + c, hours=10)
    server.db.run("""INSERT INTO project_sessions(project,name,worker_id,adapter,created_at,last_task_at)
                     VALUES('default',?, 'w','codex',?,?)""", c, server.now(-86400), server.now(-36000))
    assert ask(server, [c])["held"] == {c: "session_latest"}
    server.db.run("UPDATE project_sessions SET closed_at=? WHERE name=?", server.now(), c)
    assert ask(server, [c])["eligible"] == [f"projects/default/{c}"]


def test_held_codes_and_tight_keep(server):
    run, fresh, unknown = f"t_{14:016x}", f"t_{15:016x}", f"t_{16:016x}"
    task(server, run, status="running", hours=30)
    task(server, fresh, hours=2)
    out = ask(server, [run, fresh, unknown, run + "-retry-1"])
    assert out["held"] == {run: "not_finished", fresh: "retention", unknown: "unknown_task",
                           run + "-retry-1": "not_finished"}
    assert out["keep_s"] == server.KEEP_HOURS * 3600 and not out["tight"]
    server.db.run("UPDATE machine_info SET disk_free_mb=1500 WHERE host='local'")   # under the red line
    out = ask(server, [fresh])
    assert out["eligible"] == [f"projects/default/{fresh}"] and out["tight"] and out["keep_s"] == 3600


def test_receipt_text(server):
    text = server.cleanup_reason_text({"session_latest": 2, "running": 1, "mirror": 3})
    assert text == "已删除：闲置镜像 3。保留 3 个：会话最新 2、运行中 1。"
    assert server.cleanup_reason_text({}) == ""
