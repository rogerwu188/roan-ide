"""an earlier change (2026-12-22, 「本地只留 3 天」 D): a task's temp files live with the task and go at its end; what lies in the
system temp directories over 3 days goes. Temporary directories and synthetic data only: the 'system' temp
directories here are directories under tmp_path (conftest keeps the real ones out of every sweep)."""
import asyncio
import os
import subprocess
import time
from pathlib import Path

import pytest

from worker import homecache, resguard, tmp_expire
from worker.main import Worker

DAY = 86400
TID = f"t_{1:016x}"


def aged(path, days):
    when = time.time() - days * DAY
    for p in [path, *(path.rglob("*") if path.is_dir() else [])]:
        os.utime(p, (when, when), follow_symlinks=False)
    return path


# ------------------------------------------------------------------ 1. a task's own temp directory

def test_short_task_path_keeps_temp_inside_the_task(tmp_path, monkeypatch):
    monkeypatch.setattr(tmp_expire, "TMP_MAX_LEN", 4096)
    render = resguard.make_render_dir(tmp_path / "w" / TID)
    env = resguard.task_tmp_env(render, TID, tmp_path / "state")
    assert Path(env["TMPDIR"]).is_relative_to(render) and env["TEMP"] == env["TMP"] == env["TMPDIR"]
    assert not tmp_expire.registered(tmp_path / "state")


def guarded(work, platform=None):
    w = Worker.__new__(Worker)
    w.work_root, w.running, w.busy_dirs, w.worker_id = work, {}, set(), "w"
    return w


def swept(w, running=(), used=frozenset()):
    return asyncio.run(w.task_tmp_sweep(set(running)))


@pytest.fixture
def unused(monkeypatch, tmp_path):
    """No real process snapshot, and the fallback directories below tmp_path."""
    base = tmp_path / "t"
    base.mkdir()
    monkeypatch.setattr(tmp_expire, "FALLBACK_BASE", str(base))
    monkeypatch.setattr(homecache, "in_use_snapshot", lambda: set())
    return base


def test_long_task_path_falls_back_to_a_recorded_short_directory_removed_at_the_end(tmp_path, monkeypatch):
    monkeypatch.setattr(homecache, "in_use_snapshot", lambda: set())
    work = tmp_path / ("w" * 80)
    workdir = work / TID
    render = resguard.make_render_dir(workdir)
    state = work / ".state"
    env = resguard.task_tmp_env(render, TID, state)
    tmp = Path(env["TMPDIR"])
    assert tmp.parent == Path(tmp_expire.FALLBACK_BASE) and tmp.name.startswith(f"ar-{TID}-")
    assert env["TEMP"] == env["TMP"] == str(tmp) and not list(render.iterdir())      # nothing left in render/
    assert tmp_expire.registered(state) == {TID: [str(tmp)]}
    (tmp / "pytest-of-x/pytest-0/repo/.git/objects/pack").mkdir(parents=True)
    pack = tmp / "pytest-of-x/pytest-0/repo/.git/objects/pack/p.pack"
    pack.write_bytes(b"x" * 10000)
    pack.chmod(0o444)
    w = guarded(work)
    w.task_residue(TID, workdir, True)
    assert w.tmp_due and tmp.exists() and not render.exists()       # not in the order's own slot
    assert swept(w)["tmp_dirs"] == 1 and not w.tmp_due
    assert not tmp.exists() and not tmp_expire.registered(state)
    own = tmp_expire.own(state)
    assert not own["rows"] and own["removed"] == 1 and own["freed_bytes"] >= 10000


def test_python_sockets_fit_below_the_limit():
    assert len("/tmp/ar-" + TID + "-retry-9-abcdefgh") <= tmp_expire.TMP_MAX_LEN   # the fallback itself fits
    assert tmp_expire.TMP_MAX_LEN + len("/pymp-abcdefgh/listener-abcdefgh") < 104     # macOS AF_UNIX limit


@pytest.mark.parametrize("shared", [True, False])
def test_every_machine_removes_only_ended_saved_and_unused(tmp_path, unused, monkeypatch, shared):
    from worker import machine_type
    monkeypatch.setattr(machine_type, "tasks_only", lambda w: shared)
    monkeypatch.setattr(machine_type, "active", lambda w: False)
    work, ids = tmp_path / "w", [f"t_{n:016x}" for n in range(5)]
    state = work / ".state"
    dirs = [Path(tmp_expire.fallback(t, state, work / t)) for t in ids]
    for t in ids:
        (work / t).mkdir()
    old = unused / f"ar-t_{2:016x}-abcdefgh"           # an earlier release's: recorded, not in the new file
    old.mkdir()
    tmp_expire.register(state, f"t_{2:016x}", str(old))
    aged(old, 5)
    for n in (0, 1, 2):
        tmp_expire.ended(state, ids[n], work / ids[n], saved=n != 1)          # 1: not saved; 3: runs; 4: no end noted
    monkeypatch.setattr(homecache, "in_use_snapshot", lambda: {str(dirs[2] / "open.log")})
    w = guarded(work)
    assert swept(w, {ids[3]})["tmp_dirs"] == 1
    assert [d.exists() for d in dirs] == [False, True, True, True, True] and old.exists()
    monkeypatch.setattr(homecache, "in_use_snapshot", lambda: set())
    assert swept(w, {ids[2], ids[3]}) == {}                                   # runs again here
    assert swept(w, {ids[3]})["tmp_dirs"] == 1 and not dirs[2].exists()
    # the task directory went (only after what was in it was saved), more than ten minutes after the start
    (work / ids[4]).rmdir()
    assert swept(w, {ids[3]}) == {}
    with tmp_expire._own(state) as own:
        own["rows"][str(dirs[4])]["made"] -= 3600
    assert swept(w, {ids[3]})["tmp_dirs"] == 1 and not dirs[4].exists() and dirs[1].exists() and dirs[3].exists()


def test_earlier_ones_need_permission_and_the_servers_word(tmp_path, unused, monkeypatch):
    from worker import machine_type
    state, ids = tmp_path / "w/.state", [f"t_{3:016x}", f"t_{4:016x}", f"t_{5:016x}"]
    dirs = []
    for t in ids:
        dirs.append(unused / f"ar-{t}-abcdefgh")
        dirs[-1].mkdir()
        tmp_expire.register(state, t, str(dirs[-1]))
        aged(dirs[-1], 1)
    os.utime(dirs[2])                                                         # touched just now
    asked = []

    class Answer:
        def raise_for_status(self):
            pass

        def json(self):
            return {"tasks": {ids[0]: {"status": "succeeded", "session_busy": False}, ids[1]: {"status": "running"}}}

    async def post(url, body):
        asked.append(body["ids"])
        return Answer()

    w = guarded(tmp_path / "w")
    w.post = post
    for shared, active, removed in ((True, True, 0), (False, False, 0), (False, True, 1)):
        monkeypatch.setattr(machine_type, "tasks_only", lambda w: shared)
        monkeypatch.setattr(machine_type, "active", lambda w: active)
        assert swept(w).get("tmp_dirs", 0) == (removed if os.sys.platform != "darwin" else 0)
    if os.sys.platform != "darwin":
        assert asked == [ids[:2]] and [d.exists() for d in dirs] == [False, True, True]
        assert set(tmp_expire.registered(state)) == set(ids[1:])


def test_record_never_removes_something_else(tmp_path, unused):
    state = tmp_path / "state"
    other = tmp_path / f"ar-{TID}-elsewhere"
    other.mkdir()
    link = unused / f"ar-{TID}-link"
    link.symlink_to(other)
    for p in (other, link):                                                   # not under the fallback base; a link
        tmp_expire.register(state, TID, str(p))
        assert tmp_expire.remove(state, TID, str(p), set()) is None
    assert other.is_dir() and link.is_symlink()


# ------------------------------------------------------------------ 2. the system temp directories

@pytest.fixture
def systmp(tmp_path):
    base = tmp_path / "sys-tmp"
    base.mkdir()
    return base


def make(base, rel, days, size=1000, git=False):
    p = base / rel
    if git:
        subprocess.run(["git", "init", "-q", str(p)], check=True)
        (p / ".git/objects/pack").mkdir(parents=True, exist_ok=True)
        (p / ".git/objects/pack/pack-x.pack").write_bytes(os.urandom(size))
        (p / ".git/objects/pack/pack-x.pack").chmod(0o444)
    elif rel.endswith("/") or "." not in Path(rel).name:
        p.mkdir(parents=True, exist_ok=True)
        (p / "data.bin").write_bytes(os.urandom(size))
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(os.urandom(size))
    return aged(p, days)


def test_old_leftovers_go_and_everything_else_stays(systmp, tmp_path):
    user = homecache._user()
    gone = [make(systmp, "ar-tests-abc", 5, 200_000, git=True), make(systmp, "tmp.Xy12", 4),
            make(systmp, "ar-t_1-src", 10), make(systmp, "stray.log", 4),
            make(systmp, f"pytest-of-{user}/pytest-7", 5)]
    stays = [make(systmp, "ar-tests-new", 2), make(systmp, f"pytest-of-{user}/pytest-9", 1),
             make(systmp, "systemd-private-abc-colord.service-x", 30), make(systmp, "snap-private-tmp", 30),
             make(systmp, "ssh-XXXXabc", 30), make(systmp, "RustDesk", 30), make(systmp, "rustdesk_x.log", 30),
             make(systmp, ".X11-unix", 30), make(systmp, "tmux-1000", 30)]
    lock = make(systmp, f"pytest-of-{user}/pytest-7.lock", 5)                   # a left-over .lock: no process
    fresh_inside = make(systmp, "half-old", 10)
    (fresh_inside / "new.txt").write_text("written today")                      # the whole tree counts
    stays.append(fresh_inside)
    link = systmp / "link"
    link.symlink_to(make(tmp_path, "target", 10))
    work = make(systmp, "agent-runtime-work", 10)                                 # the work root itself
    stays += [link, work]
    row = tmp_expire.sweep([], roots=[work], bases_=[systmp], snapshot=set())
    assert [p for p in gone if os.path.lexists(p)] == []
    assert all(os.path.lexists(p) for p in stays) and lock.exists() and (systmp / f"pytest-of-{user}").is_dir()
    assert row["removed"] == len(gone) and row["freed_bytes"] > 200_000
    assert row["line"] == f"临时目录：删除 {len(gone)} 项，释放 {row['freed_bytes'] / 2**20:.0f} MB"


def test_in_use_entries_stay(systmp):
    cwd = make(systmp, "ar-cwd", 10)
    opened = make(systmp, "ar-open", 10)
    named = make(systmp, "ar-tmpdir", 10)
    proc = subprocess.Popen(["sleep", "30"], cwd=cwd)
    held = open(opened / "data.bin", "rb")
    env = subprocess.Popen(["sleep", "30"], env={**os.environ, "TMPDIR": str(named)})
    try:
        time.sleep(0.3)
        row = tmp_expire.sweep([], bases_=[systmp])                             # the real process snapshot
        assert cwd.exists() and opened.exists() and named.exists()
        assert row["removed"] == 0 and row["held"] == 3 and "3 项有进程在用，保留" in row["line"]
    finally:
        held.close()
        for p in (proc, env):
            p.kill()
            p.wait()


def test_bound_socket_keeps_its_tree(systmp, tmp_path, monkeypatch):
    d = make(systmp, "ar-sock", 10)
    table = tmp_path / "unix"                                                # the layout of /proc/net/unix
    table.write_text("Num       RefCount Protocol Flags    Type St Inode Path\n"
                     f"0000000000000000: 00000002 00000000 00010000 0001 01 4242 {d}/s\n"
                     "0000000000000000: 00000002 00000000 00010000 0001 01 4243 @abstract\n")
    assert tmp_expire.unix_sockets(str(table)) == {f"{d}/s"}
    monkeypatch.setattr(tmp_expire, "unix_sockets", lambda: {f"{d}/s"})
    assert tmp_expire.sweep([], bases_=[systmp], snapshot=set())["removed"] == 0 and d.exists()


def test_busy_task_and_other_owner_stay(systmp, monkeypatch):
    mine = make(systmp, f"ar-{TID}-abcd", 10)
    assert tmp_expire.sweep([systmp / "work" / TID], bases_=[systmp], snapshot=set())["removed"] == 0
    assert mine.exists()                                                      # named after a running task
    uid = os.getuid()
    monkeypatch.setattr(tmp_expire.os, "getuid", lambda: uid + 1)            # as if another user owned it all
    assert tmp_expire.sweep([], bases_=[systmp], snapshot=set())["removed"] == 0 and mine.exists()


def test_unknown_occupancy_deletes_nothing(systmp, monkeypatch):
    old = make(systmp, "ar-x", 10)
    monkeypatch.setattr(homecache, "in_use_snapshot", lambda: None)
    row = tmp_expire.sweep([], bases_=[systmp])
    assert row["removed"] == 0 and old.exists() and "无法确定" in row["line"]


def test_platform_bases(monkeypatch, tmp_path):
    monkeypatch.undo()   # the real function, not the conftest stub
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    linux = [str(p) for p in tmp_expire.bases(mac=False)]
    assert linux[0] == os.path.realpath("/tmp") and str(tmp_path) not in linux
    mac = tmp_expire.bases(mac=True)
    assert mac[0] == tmp_path.resolve() and Path(os.path.realpath("/tmp")) in mac


def test_regular_sweep_writes_the_line(tmp_path, monkeypatch):
    from worker import cleanup, main
    w = Worker.__new__(Worker)
    w.work_root = tmp_path / "work"
    w.work_root.mkdir()
    w.busy_dirs, w.cleaning, w.running = set(), {}, {}
    w.busy_paths = lambda: []

    async def empty():
        return []
    w.cleanup_tasks = w.cleanup_sessions = empty
    monkeypatch.setenv("AGENT_RUNTIME_HOME_CACHE_CLEAN", "0")
    monkeypatch.setattr(cleanup.project_cleanup, "projects", lambda policy: None)
    for name in ("local_files", "caches", "mirrors", "own_sessions", "evidence_archives"):
        monkeypatch.setattr(cleanup, name, lambda *a: 0)
    for name in ("backups", "dedupe_mirrors"):
        monkeypatch.setattr(cleanup, name, lambda *a: {})
    monkeypatch.setattr(main.deep_cleanup, "sweep_scratch", lambda *a: [])
    systmp = tmp_path / "sys"
    systmp.mkdir()
    old = make(systmp, "pytest-of-someone-else-old", 5)
    monkeypatch.setattr(tmp_expire, "bases", lambda mac=False: [systmp])
    monkeypatch.setattr(homecache, "in_use_snapshot", lambda: set())
    removed, steps = asyncio.run(main.Worker.regular_sweep(w, cleanup.Policy(w.work_root), tmp_path))
    line = [s for s in steps if s["name"] == "临时目录"]
    assert not old.exists() and line and line[0]["line"].startswith("临时目录：删除 1 项，释放 ")
