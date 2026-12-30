"""Strict procfs checks against synthetic process metadata and real, disposable worker trees."""
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from worker import clean_policy, cloud_space, deep_cleanup, homecache, main, prep, session_slim


@pytest.fixture
def process(tmp_path, monkeypatch):
    pid = tmp_path / "proc/123"
    (pid / "fd").mkdir(parents=True)
    (pid.parent / "self").symlink_to(pid.name)
    (pid / "cwd").symlink_to(tmp_path)
    (pid / "exe").symlink_to(tmp_path / "program")
    (pid / "maps").write_text("")
    monkeypatch.setattr(clean_policy, "PROC", pid.parent)
    foreign = os.geteuid() + 1
    (pid / "status").write_text(f"Uid: {foreign} {foreign} {foreign} {foreign}\nVmSize: 8 kB\n")
    lstat, iterdir = Path.lstat, Path.iterdir

    def attributes(path):
        st = lstat(path)
        data = list(st)
        if path == pid:
            data[4] = foreign
        elif path == tmp_path or path in tmp_path.parents:
            data[0] |= 0o055  # mask pytest's private ancestors, without chmod on any real parent
        else:
            return st
        return os.stat_result(data)

    def denied(path):
        if path == pid / "fd":
            raise PermissionError()
        return iterdir(path)

    monkeypatch.setattr(Path, "lstat", attributes)
    monkeypatch.setattr(Path, "iterdir", denied)
    return pid


@pytest.fixture
def ready(tmp_path):
    root = tmp_path / "work"
    task = root / f"projects/demo/t_{1:016x}"
    task.mkdir(parents=True)
    root.chmod(0o700)
    for path in (root / "projects", task.parent, task):
        path.chmod(0o755)
    (task / "result").write_text("deliverable")
    worker = SimpleNamespace(work_root=root, _cloud_space={"state": "active"})
    job = cloud_space._job(task, {"id": task.name, "project": "demo"}, accepted=True)
    cloud_space.build_snapshot(worker, job)
    for item in job["items"]:
        item.update(status="ready", id="verified")
    job["ready"] = True
    cloud_space.save_state(worker, job)
    return worker, task, clean_policy.Policy(root)


def test_private_ancestor_allows_foreign_process(process, ready):
    worker, task, policy = ready
    # Session slimming uses the same occupancy check before it verifies the checkout.
    assert Path("result") in session_slim.snapshot(policy, task)
    assert cloud_space.release_dir(worker, task, policy)
    assert not task.exists()


def test_shared_tree_retained_with_reason(process, ready):
    worker, task, policy = ready
    worker.work_root.chmod(0o755)
    assert not cloud_space.release_dir(worker, task, policy)
    assert (task / "result").exists()
    assert policy.notes[-1]["code"] == "unknown" and "0700" in policy.notes[-1]["detail"]


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="Linux procfs")
def test_same_user_open_file(ready, tmp_path, monkeypatch):
    worker, task, policy = ready
    proc = tmp_path / "proc"
    proc.mkdir()
    for name in ("self", str(os.getpid())):
        (proc / name).symlink_to("/proc/self", target_is_directory=True)
    monkeypatch.setattr(clean_policy, "PROC", proc)
    with (task / "result").open():
        assert clean_policy.opened(task, strict=True)
        assert not cloud_space.release_dir(worker, task, policy)
    assert (task / "result").exists()
    assert cloud_space.release_dir(worker, task, policy)


def test_same_user_denied(process, ready):
    worker, task, policy = ready
    uid = os.geteuid()
    (process / "status").write_text(f"Uid: {uid} {uid} {uid} {uid}\nVmSize: 8 kB\n")
    assert not cloud_space.release_dir(worker, task, policy)
    assert (task / "result").exists()
    assert policy.notes[-1]["code"] == "unknown"


@pytest.mark.parametrize("marker", ["none", "own", "unknown", "late", "nested"])
def test_five_denied_desktop_services(process, ready, monkeypatch, marker):
    from worker import occupancy
    worker, task, policy = ready
    root = process.parent
    (root / "self").unlink()
    (root / "self/fd").mkdir(parents=True)
    (root / "self/cgroup").write_text("0::/system.slice/station.service\n")
    (root / "stat").write_text("btime 1000\n")
    monkeypatch.setattr(occupancy, "birth", lambda p: 2000)
    original, lstat = Path.iterdir, Path.lstat

    def denied(p):
        if p.name == "fd" and p.parent.name.isdigit():
            raise PermissionError()
        return original(p)

    def attributes(p):
        st = lstat(p)
        if p.name == "fd" or p.name.isdigit():
            data = list(st)
            data[4] = 0
            return os.stat_result(data)
        return st

    monkeypatch.setattr(Path, "iterdir", denied)
    monkeypatch.setattr(Path, "lstat", attributes)
    for i, name in enumerate(["(sd-pam)", "ssh-agent", "ssh-agent", "gpg-agent", "fusermount3"]):
        p = root / str(123 + i)
        if i:
            (p / "fd").mkdir(parents=True)
            (p / "cwd").symlink_to(root)
            (p / "exe").symlink_to(root / "program")
            (p / "maps").touch()
        uid = os.geteuid()
        (p / "status").write_text(f"Uid: {uid} {0 if i == 4 else uid} {uid} {uid}\nVmSize: 8 kB\n")
        (p / "cgroup").write_text("0::/user.slice/session-4.scope\n")
        (p / "stat").write_text(f"{123 + i} ({name}) S 1 42 " + "0 " * 16 + "100 0\n")
    if marker == "own":
        (p / "environ").write_bytes(b"AR_WORKER_TASK=" + os.fsencode(task.name))
    if marker == "unknown":
        (p / "environ").write_bytes(b"AR_WORKER_SCOPE=unknown\0PRIVATE=not-for-logs")
    if marker in ("late", "nested"):
        suffix = "/job.scope" if marker == "nested" else ""
        (p / "cgroup").write_text(f"0::/system.slice/station.service{suffix}\n")
        (p / "stat").write_text("127 (ssh-agent) S 1 42 " + "0 " * 16 + "100000000 0\n")
    lines = []
    policy.log = lines.append
    token = clean_policy.CURRENT.set(policy)
    try:
        assert cloud_space.release_dir(worker, task, policy) == (marker == "none")
    finally:
        clean_policy.CURRENT.reset(token)
    assert all(any(f"PID {pid} " in line and "fd" in line for line in lines) for pid in range(123, 128))
    assert "not-for-logs" not in str(lines)


@pytest.mark.parametrize("change", ["link", "replace", "chmod"])
def test_changed_ancestor_retained(process, ready, monkeypatch, change):
    worker, task, policy = ready
    parent = task.parent
    original = Path.open

    def race(path, *args, **kwargs):
        if path == process / "status":
            if change == "chmod":
                worker.work_root.chmod(0o755)
            else:
                saved = parent.with_name("saved")
                parent.rename(saved)
                if change == "link":
                    parent.symlink_to(saved, target_is_directory=True)
                else:
                    parent.mkdir(mode=0o755)
                    (saved / task.name).rename(task)  # same leaf inode, different parent
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", race)
    assert not cloud_space.release_dir(worker, task, policy)
    assert (task / "result").exists() and policy.notes[-1]["code"] == "unknown"


def test_kernel_thread_and_user_process(process, ready):
    _, task, _ = ready
    (process / "exe").unlink()
    uid = os.geteuid()
    status = process / "status"
    status.write_text(f"Uid: {uid} {uid} {uid} {uid}\n")
    assert not clean_policy.opened(task, strict=True)
    with status.open("a") as stream:
        stream.write("VmSize: 8 kB\n")
    with pytest.raises(clean_policy.Keep) as kept:
        clean_policy.opened(task, strict=True)
    assert kept.value.code == "unknown"


def test_session_file_and_scratch(process, tmp_path, monkeypatch):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    log = private / ".codex/sessions/rollout.jsonl"
    log.parent.mkdir(parents=True)
    log.touch()
    assert not clean_policy.opened(log, strict=True)
    scratch = private / "tmp/tmp.example"
    frames = private / "shm/frames"
    for directory, name in ((scratch, "package.json"), (frames, "frame.bin")):
        directory.mkdir(parents=True)
        directory.parent.chmod(0o755)
        directory.chmod(0o755)
        marker = directory / name
        marker.write_text("{}")
        for path in (marker, directory):
            os.utime(path, (1, 1))
    monkeypatch.setattr(deep_cleanup, "TMP_ROOT", scratch.parent)
    monkeypatch.setattr(deep_cleanup, "SHM_ROOT", frames.parent)
    monkeypatch.setattr(homecache, "in_use_snapshot", set)
    policy = clean_policy.Policy(tmp_path / "work")
    private.chmod(0o755)
    kept = deep_cleanup.sweep_scratch(policy, list)
    assert len(kept) == 2 and all(not r["removed"] and "0700" in r["note"] for r in kept)
    private.chmod(0o700)
    rows = deep_cleanup.sweep_scratch(policy, list)
    assert sum(r["removed"] for r in rows) == 2 and not scratch.exists() and not frames.exists()


def test_startup_restricts_only_own_worker_directories(tmp_path, monkeypatch):
    root = tmp_path / "work"
    main.prepare_work_root(root)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    task = root / f"projects/demo/t_{1:016x}"
    repo = task / "repo"
    local = tmp_path / "local"
    other = root / f"t_{2:016x}"
    for path in (root, task, repo, local, other):
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o755)
    (root / f"t_{3:016x}").symlink_to(local, target_is_directory=True)
    lstat = Path.lstat

    def attributes(path):
        st = lstat(path)
        if path == other:
            data = list(st)
            data[4] = os.geteuid() + 1
            return os.stat_result(data)
        return st

    monkeypatch.setattr(Path, "lstat", attributes)
    main.prepare_work_root(root)
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o700 for p in (root, task))
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o755 for p in (repo, local, other))
    task.chmod(0o550)
    prep.restrict_directory(task)
    assert stat.S_IMODE(task.stat().st_mode) == 0o500
    task.chmod(0o700)


def same_user(pid):
    uid = os.geteuid()
    (pid / "status").write_text(f"Uid: {uid} {uid} {uid} {uid}\nVmSize: 8 kB\n")


def test_unreadable_other_task_does_not_block_release(process, ready):
    worker, task, policy = ready
    same_user(process)
    (process / "environ").write_bytes(b"AR_WORKER_TASK=task-example\0")
    assert cloud_space.release_dir(worker, task, policy)
    assert not task.exists()


def test_other_systemd_unit_and_visible_map(process, ready):
    worker, task, policy = ready
    same_user(process)
    (process.parent / "self").unlink()
    (process.parent / "self/fd").mkdir(parents=True)
    (process.parent / "self/cgroup").write_text("0::/system.slice/station.service\n")
    (process.parent / "stat").write_text("btime 1000\n")
    (process / "stat").write_text("123 (browser) S 1 42 " + "0 " * 16 + "100 0\n")
    (process / "cgroup").write_text("0::/user.slice/browser.scope\n")
    (process / "maps").write_text(f"123 r--p 0 00:00 0 {task}/result\n")
    assert not cloud_space.release_dir(worker, task, policy)
    (process / "maps").write_text("")
    assert cloud_space.release_dir(worker, task, policy)


@pytest.mark.parametrize("association", ["scope", "pid", "cmdline", "old"])
def test_denied_process_identity(process, ready, monkeypatch, association):
    import json
    from worker import occupancy
    _, task, policy = ready
    same_user(process)
    (process.parent / "stat").write_text("btime 1000\n")
    (process / "stat").write_text("123 (a b)) S 1 42 " + "0 " * 16 + "100 0\n")
    monkeypatch.setattr(occupancy, "birth", lambda p: 2000)
    guard = policy.work / ".state/guard-test.json"
    guard.parent.mkdir(exist_ok=True)
    guard.write_text(json.dumps({task.name: {"scope": "a" * 32, "pids": {"123": 100 if association == "pid" else 3}}}))
    if association == "scope":
        (process / "environ").write_bytes(b"AR_WORKER_SCOPE=" + b"a" * 32 + b"\0")
    if association == "cmdline":
        (process / "cmdline").write_bytes(b"editor\0" + os.fsencode(task / "result"))
    token = clean_policy.CURRENT.set(policy)
    try:
        assert clean_policy.opened(task, strict=True) == (association != "old")
    finally:
        clean_policy.CURRENT.reset(token)


def test_one_inventory_and_final_recheck(process, ready, monkeypatch):
    _, task, policy = ready
    other = task.with_name(f"t_{4:016x}")
    other.mkdir()
    user = process.with_name("555")
    (user / "fd").mkdir(parents=True)
    (user / "cwd").symlink_to(task.parent)
    (user / "exe").symlink_to(task.parent / "editor")
    (user / "maps").write_text("")
    (user / "cmdline").write_bytes(b"editor\0--dir=/work/test\0")
    (user / "environ").write_bytes(b"TMPDIR=/work/scratch\0")
    calls = []
    original = Path.iterdir

    def count(path):
        if path == process.parent:
            calls.append(path)
        return original(path)

    monkeypatch.setattr(Path, "iterdir", count)
    token = clean_policy.CURRENT.set(policy)
    try:
        policy.idle(task)
        assert {"/work/test", "/work/scratch"} <= homecache.in_use_snapshot()
        policy.idle(other)
        assert not clean_policy.opened(other, strict=True)
        (user / "fd/4").symlink_to(task / "result")
        assert clean_policy.opened(task, strict=True)
        assert len(calls) == 1
    finally:
        clean_policy.CURRENT.reset(token)


@pytest.mark.parametrize("mode", ["outside", "system", "spoof", "worker_parent", "group", "older", "changed", "reused"])
def test_partial_pid_lineage_and_state_directory(process, ready, monkeypatch, mode):
    from worker import occupancy
    _, task, policy = ready
    same_user(process)
    root = process.parent
    policy.worker_unit = "agent-runtime-worker-local.service"
    state = task.parents[3] / "other-state"
    state.mkdir()
    (state / "agents-local.json").write_text('{"order":{"pgid":42}}')
    (root / "stat").write_text("btime 1000\n")

    def stub(pid, parent, group, cg):
        p = root / str(pid)
        if p != process:
            (p / "fd").mkdir(parents=True)
            (p / "exe").symlink_to(root / "exe")
            (p / "cwd").symlink_to(root)
            (p / "maps").touch()
        (p / "stat").write_text(f"{pid} (strange ) comm) S {parent} {group} " + "0 " * 16 + "1000 0")
        (p / "cgroup").write_text("0::/" + cg + "\n")

    stub(1, 0, 1, "init.scope")
    stub(12, 1, 12, "agent-runtime-worker-local.service/ar-orders" if mode == "worker_parent" else "other.scope")
    uid = os.geteuid()
    agent = f"user.slice/user-{uid}.slice/user@{uid}.service/app.slice/gpg-agent.service"
    stub(123, 12, 42 if mode == "group" else 123, agent if mode in ("system", "spoof") else "other.scope")
    (process / "comm").write_text("gpg-agent\n")
    (process / "cmdline").write_bytes(b"/usr/bin/gpg-agent\0--supervised\0" if mode == "system" else b"other\0")
    if mode in ("system", "spoof", "older"):
        (state / "agents-local.json").unlink()
    monkeypatch.setattr(occupancy, "birth", lambda p: 2000 if mode == "older" else 999)
    logs = []
    policy.log = logs.append
    token = clean_policy.CURRENT.set(policy)
    try:
        if mode == "changed":
            assert not clean_policy.opened(task, strict=True, initial=True, state_dir=state)
            stub(123, 12, 42, "other.scope")
        if mode == "reused":
            def replace_pid(path):
                process.rename(root / "gone")
                process.mkdir()
                return 2000
            monkeypatch.setattr(occupancy, "birth", replace_pid)
        if mode in ("worker_parent", "group", "spoof", "changed", "reused"):
            with pytest.raises(clean_policy.Keep) as exc:
                clean_policy.opened(task, strict=True, state_dir=state)
            assert task.name in exc.value.detail and "PID 123" in exc.value.detail
            assert any(task.name in line and "PID 123" in line for line in logs)
        else:
            assert not clean_policy.opened(task, strict=True, state_dir=state)
            if mode == "older":
                monkeypatch.setattr(occupancy, "birth", lambda p: 999)
                with pytest.raises(clean_policy.Keep):
                    clean_policy.opened(task, strict=True, state_dir=state)
    finally:
        clean_policy.CURRENT.reset(token)


@pytest.mark.parametrize("mode", ["same", "visible", "reused_worker", "reused_system"])
def test_new_procfs_inodes_do_not_stop_the_round(process, ready, monkeypatch, mode):
    f"""{3:d}#, 2026-12-27: short of memory, the kernel dropped its /proc inodes after the first directory. The desktop's
    ssh-agent, gpg-agent etc. then counted as replaced, and 142 of 150 directories stayed for the whole round."""
    _, task, policy = ready
    same_user(process)
    root, uid = process.parent, os.geteuid()
    policy.worker_unit = "agent-runtime-worker-local.service"
    (root / "stat").write_text("btime 1000\n")
    unit = f"0::/user.slice/user-{uid}.slice/user@{uid}.service/"

    def write(start, cg):
        (process / "stat").write_text(f"123 (gpg-agent) S 1 123 " + "0 " * 16 + f"{start} 0\n")
        (process / "cgroup").write_text(unit + cg + "\n")

    write(1000, "app.slice/gpg-agent.service")
    (process / "comm").write_text("gpg-agent\n")
    (process / "cmdline").write_bytes(b"/usr/bin/gpg-agent\0--supervised\0")
    if mode == "visible":
        monkeypatch.setattr(Path, "iterdir", lambda p: (p / n for n in os.listdir(p)))
    inodes, lstat = iter(range(10**6, 10**7)), Path.lstat

    def changing(path):
        data = list(lstat(path))
        if path == process:
            data[1], data[4] = next(inodes), uid      # another inode each time it is asked
        return os.stat_result(data)

    monkeypatch.setattr(Path, "lstat", changing)
    others = [task.with_name(f"t_{i:016x}") for i in range(1, 4)]
    for other in others:
        other.mkdir()
    token = clean_policy.CURRENT.set(policy)
    try:
        assert not clean_policy.opened(task, strict=True, initial=True)
        assert ("123" in policy.process_scan.denied) == (mode != "visible")
        if mode == "reused_worker":
            write(5000, "app.slice/agent-runtime-worker-local.service")
        if mode == "reused_system":
            write(5000, "app.slice/gpg-agent.service")
        for other in others:
            if mode == "reused_worker":     # really another process, and one of ours: still a reason to keep
                with pytest.raises(clean_policy.Keep):
                    clean_policy.opened(other, strict=True, initial=True)
            else:
                assert not clean_policy.opened(other, strict=True, initial=True)
                assert not clean_policy.opened(other, strict=True)
    finally:
        clean_policy.CURRENT.reset(token)
