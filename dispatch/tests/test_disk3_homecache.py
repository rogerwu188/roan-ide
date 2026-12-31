f"""DISK-{3:d}#: usage breakdown (du per item, time-limited), the fixed home-cache whitelist, running-task protection,
low-disk trigger, and the server receipt / admin detail."""
import asyncio
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from worker import homecache
from worker.homecache import GB, Guard

DAY = 86400


def age(path: Path, days: float):
    t = time.time() - days * DAY
    for p in [path, *(path.rglob("*") if path.is_dir() else ())]:
        os.utime(p, (t, t), follow_symlinks=False)


def write(path: Path, size=10):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


# ------------------------------------------------------------------ breakdown: du per item, time limit

def test_measure_one_timeout_is_not_zero():
    slow = lambda paths: [sys.executable, "-c", "import time; time.sleep(10)"]
    start = time.monotonic()
    assert homecache.measure_one([Path("/")], timeout=0.5, command=slow) == {"bytes": None, "timeout": True}
    assert time.monotonic() - start < 5            # killed at the limit, not waited out


def test_measure_one_parses_du_and_marks_unreadable(tmp_path):
    write(tmp_path / "a/f", 50000)
    assert homecache.measure_one([tmp_path / "a"])["bytes"] >= 50000
    fake = lambda paths: [sys.executable, "-c", "import sys; print('8\\t/x'); print('4\\t/y'); sys.exit(1)"]
    assert homecache.measure_one([tmp_path], command=fake) == {"bytes": 12 * 1024, "partial": True}
    assert homecache.measure_one([]) == {"bytes": 0}


def test_measure_sorts_limits_and_flags(tmp_path, monkeypatch):
    root, home = tmp_path / "work", tmp_path / "home"
    write(root / f"projects/p/t_{1:016x}/f")
    write(root / ".mirrors/m.git/f")
    write(home / ".cache/uv/f")
    write(home / ".cache/huggingface/f")
    write(home / ".cache/other-app/f")
    write(home / ".npm/f")
    write(home / ".cargo/registry/f")
    write(home / "Downloads/f")
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    sizes = {"projects": 5 * GB, ".mirrors": 3 * GB, "uv": 7 * GB, "huggingface": None, "other-app": 1,
             ".npm": 2 * GB, "registry": 4 * GB, "Downloads": 9 * GB}

    def fake(paths):
        n = sizes.get(Path(paths[0]).name, 0)   # the machine's own docker / journal: not part of this test
        code = "import time; time.sleep(10)" if n is None else f"print('{n // 1024}\\t/x')"
        return [sys.executable, "-c", code]
    usage = lambda p: SimpleNamespace(used=40 * GB, total=100 * GB, free=60 * GB)
    rows = homecache.measure(root, home, timeout=1, command=fake, mac=False, usage=usage)
    assert rows[0] == {"name": "HuggingFace 缓存", "bytes": None, "cleanable": True, "timeout": True}
    names = [r["name"] for r in rows]
    assert names[1:4] == ["用户文档", "uv 缓存", "任务目录"]
    assert {r["name"]: r["cleanable"] for r in rows}["Cargo registry"] is False
    assert {r["name"]: r["cleanable"] for r in rows}["用户文档"] is False
    assert not any(r["name"].startswith("其他") for r in rows)   # a timed-out item: the rest is unknown
    assert len(rows) <= homecache.TOP
    sizes["huggingface"] = 1 * GB
    rows = homecache.measure(root, home, timeout=1, command=fake, mac=False, usage=usage)
    other = [r for r in rows if r["name"].startswith("其他")]
    assert other and other[0]["bytes"] == 40 * GB - sum(r["bytes"] for r in rows if r is not other[0]) \
        and other[0]["cleanable"] is False
    assert [r["bytes"] for r in rows] == sorted((r["bytes"] for r in rows), reverse=True)


# ------------------------------------------------------------------ whitelist commands

def test_commands_are_fixed_and_need_the_cache(tmp_path, monkeypatch):
    home = tmp_path
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    which = {"uv": "/bin/uv", "pip3": "/bin/pip3", "npm": "/bin/npm", "pnpm": "/bin/pnpm"}.get
    assert homecache.commands(home, which=which) == []          # nothing to clean: nothing runs
    for d in (".cache/uv", ".cache/pip", ".npm", ".pnpm-store"):
        (home / d).mkdir(parents=True)
    assert homecache.commands(home, which=which) == [
        ("uv cache prune", ["/bin/uv", "cache", "prune"]),
        ("pip cache purge", ["/bin/pip3", "cache", "purge"]),
        ("npm cache clean", ["/bin/npm", "cache", "clean", "--force"]),
        ("pnpm store prune", ["/bin/pnpm", "store", "prune"]),
    ]
    only_python = homecache.commands(home, which=lambda n: None, python="/py")
    assert only_python == [("pip cache purge", ["/py", "-m", "pip", "cache", "purge"])]
    assert not any("clean" == argv[2] for _, argv in only_python if argv[0].endswith("uv"))   # prune, never clean


def test_clean_runs_commands_and_reports(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".cache/uv").mkdir(parents=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.setattr(homecache, "_which", lambda n: "/bin/uv" if n == "uv" else None)
    ran = []
    steps = homecache.clean(tmp_path, home, tmp=[], run=lambda argv, t: ran.append(argv) or (0, b""), snapshot=set(),
                            mac=False, logs=tmp_path / "nologs")
    assert ran == [["/bin/uv", "cache", "prune"]]
    assert steps[0]["name"] == "uv cache prune" and "note" not in steps[0]
    steps = homecache.clean(tmp_path, home, tmp=[], run=lambda argv, t: None, snapshot=set(), mac=False,
                            logs=tmp_path / "nologs")
    assert steps[0]["note"] == "超时"
    steps = homecache.clean(tmp_path, home, tmp=[], dry_run=True, run=lambda *a: pytest.fail("ran in preview"),
                            snapshot=set(), mac=False, logs=tmp_path / "nologs")
    assert steps[0]["note"] == "预览：未执行"


# ------------------------------------------------------------------ direct deletions and their protection

def test_playwright_keeps_newest_revision(tmp_path):
    base = tmp_path / "ms-playwright"
    for name in ("chromium-1100", "chromium-1140", "chromium_headless_shell-1140", "firefox-1400", ".links"):
        (base / name).mkdir(parents=True)
    old = homecache.playwright_old(base, Guard(set()))
    assert old == [base / "chromium-1100"]
    assert homecache.playwright_old(base, Guard({str(base / "chromium-1100/chrome")})) == []   # open: kept


def test_models_temp_trash_and_running_task_protection(tmp_path, monkeypatch):
    home = tmp_path / "home"
    cache = home / ".cache"
    old_model = write(cache / "huggingface/hub/models--a--old/blobs/b1").parent.parent
    new_model = write(cache / "huggingface/hub/models--a--new/blobs/b1").parent.parent
    used_model = write(cache / "huggingface/hub/models--a--used/blobs/b1").parent.parent
    task_model = write(cache / "huggingface/hub/models--a--task/blobs/b1").parent.parent
    write(cache / "huggingface/hub/version.txt")
    torch_ckpt = write(cache / "torch/hub/checkpoints/resnet.pth")
    for p in (old_model, used_model, task_model, torch_ckpt):
        age(p, 40)
    age(new_model, 40)
    os.utime(new_model / "blobs/b1", (time.time() - 2 * DAY, time.time() - 40 * DAY))   # read 2 days ago
    age(cache / "huggingface/hub/version.txt", 40)
    tmp_dl = write(cache / "someapp/download.part")
    fresh_dl = write(cache / "someapp/fresh.part")
    keep = write(cache / "someapp/data.bin")
    uv_tmp = write(cache / "uv/x.tmp")
    for p in (tmp_dl, keep, uv_tmp):
        age(p, 20)
    snapshot = {str(used_model / "blobs/b1")}                           # mmap'ed by a running process
    busy = [task_model]                                                 # named as a running task's path
    guard = Guard(snapshot, busy)
    deadline = time.monotonic() + 30
    for _ in range(2):   # the walk itself lists directories (their access time moves): still stale next time
        assert sorted(homecache.model_entries(cache, guard, deadline)) == sorted([old_model, torch_ckpt])
    assert homecache.temp_downloads(cache, guard, deadline) == [tmp_dl]
    assert fresh_dl not in homecache.temp_downloads(cache, guard, deadline)
    # unknown open files: nothing is deleted directly
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    steps = homecache.clean(tmp_path, home, tmp=[], snapshot=homecache.UNKNOWN, mac=False, run=lambda *a: (0, b""),
                            logs=tmp_path / "nologs")
    assert steps[-1]["note"].startswith("无法确定") and old_model.exists()
    monkeypatch.setattr(homecache, "in_use_snapshot", lambda: snapshot)
    steps = homecache.clean(tmp_path, home, busy, tmp=[], mac=False, run=lambda *a: (0, b""), logs=tmp_path / "nologs")
    assert not old_model.exists() and not torch_ckpt.exists() and not tmp_dl.exists()
    assert new_model.exists() and used_model.exists() and task_model.exists() and keep.exists() and uv_tmp.exists()
    assert {s["name"] for s in steps} >= {"30 天未用的模型", "14 天前的临时下载"}


def test_guard_refuses_symlinks_outside_and_running_dirs(tmp_path):
    base = tmp_path / "base"
    (base / "sub").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "link").symlink_to(outside)
    g = Guard(set())
    assert g.allows(base / "sub", base)
    assert g.allows(base / "link", base)                    # removed as a link, never followed
    assert not g.allows(base / "link/x", base)              # through a symlink
    assert not g.allows(outside, base) and not g.allows(base, base)
    assert not Guard(set(), [base / "sub/t_1"]).allows(base / "sub", base)   # holds a running task's directory
    assert not Guard(set(), [base]).allows(base / "sub", base)               # inside one
    assert not Guard(None).allows(base / "sub", base)


def test_trash_by_deletion_date(tmp_path):
    home = tmp_path
    files, info = home / ".local/share/Trash/files", home / ".local/share/Trash/info"
    write(files / "old.zip")
    write(files / "new.zip")
    stamp = lambda days: time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - days * DAY))
    write(info / "old.zip.trashinfo").write_text(f"[Trash Info]\nPath=/x\nDeletionDate={stamp(9)}\n")
    write(info / "new.zip.trashinfo").write_text(f"[Trash Info]\nPath=/x\nDeletionDate={stamp(1)}\n")
    assert homecache.old_trash(home, Guard(set())) == [files / "old.zip", info / "old.zip.trashinfo"]


def test_log_rotation_keeps_seven_days(tmp_path):
    logs = tmp_path / "logs"
    live = write(logs / "worker.log", homecache.LOG_ROTATE_AT + 10)
    old = write(logs / "worker.log.20261101")
    recent = write(logs / "worker.log.20261216")
    age(old, 10)
    age(recent, 2)
    rotated, gone = homecache.rotate_logs(logs, Guard(set()))
    assert rotated == 1 and gone == [old] and live.stat().st_size == 0
    assert (logs / f"worker.log.{time.strftime('%Y%m%d')}").stat().st_size == homecache.LOG_ROTATE_AT + 10
    assert homecache.rotate_logs(logs, Guard(set()))[0] == 0      # once a day


def test_mac_dev_caches_whitelist_only(tmp_path):
    home = tmp_path
    stale = write(home / "Library/Caches/Homebrew/downloads/x.tar.gz").parent
    fresh = write(home / "Library/Caches/Yarn/v6/pkg").parent
    other = write(home / "Library/Caches/com.apple.Safari/data").parent
    derived = write(home / "Library/Developer/Xcode/DerivedData/App-abc/f").parent
    for p in (stale, other, derived):
        age(p, 30)
    found = homecache.mac_dev_caches(home, Guard(set()), time.monotonic() + 30)
    assert sorted(found) == sorted([stale, derived])
    assert fresh not in found and other not in found


# ------------------------------------------------------------------ low disk trigger

def test_low_disk_rule():
    assert homecache.low_disk(2 * GB - 1, 1000 * GB)
    assert not homecache.low_disk(2 * GB, 1000 * GB)
    assert not homecache.low_disk(25 * GB, 200 * GB)
    assert not homecache.low_disk(25 * GB, 100 * GB)
    assert not homecache.low_disk(20 * GB, 0)


def test_check_disk_triggers_on_low_disk():
    from worker.main import Worker, CLEANUP_GAP, CLEANUP_SECONDS
    assert CLEANUP_SECONDS == 6 * 3600
    w = SimpleNamespace(cleanup_requested=asyncio.Event(), last_cleanup_at=float("-inf"))
    Worker.check_disk(w, 30 * 1024, 100 * 1024)
    assert not w.cleanup_requested.is_set()
    Worker.check_disk(w, 30 * 1024, 300 * 1024)                # 10% of the disk
    assert not w.cleanup_requested.is_set()
    Worker.check_disk(w, 19 * 1024)
    assert not w.cleanup_requested.is_set()
    Worker.check_disk(w, 2047)
    assert w.cleanup_requested.is_set()
    w.cleanup_requested.clear()
    w.last_cleanup_at = time.monotonic()                        # just cleaned: not again within CLEANUP_GAP
    Worker.check_disk(w, 1)
    assert not w.cleanup_requested.is_set() and CLEANUP_GAP > 0


# ------------------------------------------------------------------ server receipt

def test_server_keeps_breakdown(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from server import app
    monkeypatch.setattr(app, "db", app.DB(str(tmp_path / "t.db")))
    report = {"at": 1, "removed": 0, "freed_bytes": 0, "free_bytes": 9 * GB,
              "breakdown": [{"name": "Docker 数据", "bytes": 120 * GB, "cleanable": False, "partial": True},
                            {"name": "HuggingFace 缓存", "bytes": None, "cleanable": True, "timeout": True},
                            {"name": "bad", "bytes": -1, "cleanable": True}, "junk"],
              "cache_steps": [{"name": "uv cache prune", "removed": 0, "freed_bytes": 3 * GB, "note": "x" * 200}]}
    app.note_cleanup("h", report, None)
    import json
    saved = json.loads(app.db.one("SELECT report FROM machine_cleanup WHERE host='h'")["report"])
    assert saved["breakdown"] == [
        {"name": "Docker 数据", "bytes": 120 * GB, "cleanable": False, "partial": True},
        {"name": "HuggingFace 缓存", "bytes": None, "cleanable": True, "timeout": True}]
    assert saved["cache_steps"][0]["freed_bytes"] == 3 * GB and len(saved["cache_steps"][0]["note"]) == 80
    assert app.cleanup_breakdown_text(saved["breakdown"]) == \
        "占用：Docker 数据 120.0 GiB（待人工处理）、HuggingFace 缓存 统计未完成。"
