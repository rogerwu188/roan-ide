"""Cleanup in its own process (worker/cleaner.py) beside a loaded machine.

- A real worker process against a loopback fake server, with 200,000 small files in 30 task directories, four CPU
  hogs and a continuous disk writer: the heartbeat never waits more than 20 s and the event loop never stalls over
  1 s; what may go is deleted, what must stay is there.
- The individual rules: pressure rests, the 120 s round beside orders and its continuation, six-hour verdicts, the
  child stopping when its parent is gone, and asking before a directory goes while a new order waits for it.
"""
import asyncio
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CODE_ROOT = Path(os.environ.get("AR_CLEANUP_CODE_ROOT") or ROOT).resolve()
sys.path.insert(0, str(ROOT))

from worker import cleanup, clean_policy, main  # noqa: E402
try:
    from worker import cleaner, pace  # noqa: E402
except ImportError:      # the base commit before the cleaner: only the real-worker scenario runs there
    cleaner = pace = None

TASK = "t_{:016x}"


def tid(n):
    return TASK.format(n)


def fake_bin(tmp_path):
    """A lsof that answers at once: on macOS the real one takes seconds per directory and is not what is tested."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    lsof = bin_dir / "lsof"
    lsof.write_text("#!/bin/sh\necho p1\necho n/nonexistent\n")
    lsof.chmod(0o755)
    return bin_dir


def make_plain(root, name, files=1, age=90000):
    d = root / name
    d.mkdir(parents=True)
    (d / "notes.txt").write_text("x")
    for i in range(files):
        os.close(os.open(d / f"f{i}", os.O_CREAT | os.O_WRONLY, 0o600))
    os.utime(d, (time.time() - age,) * 2)
    return d


def git_repo(d, commit_extra=False):
    repo = d / "repo"
    repo.mkdir(parents=True)
    env = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "PATH": os.environ["PATH"]}
    run = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],  # noqa: E731
                                    check=True, capture_output=True, env=env)
    run("init", "-q", "-b", "main")
    (repo / "a.txt").write_text("work")
    run("add", ".")
    run("commit", "-qm", "base")
    base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    if commit_extra:
        (repo / "b.txt").write_text("local only")
        run("add", ".")
        run("commit", "-qm", "local")
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    return base, head


# ------------------------------------------------------------------ the real worker under load

LAUNCHER = r'''
import asyncio, json, os, sys, time
sys.path.insert(0, %(code)r)
import worker.main as m
try:
    from worker import clean_policy, evict, deep_cleanup, homecache, tmp_expire, resguard
    clean_policy.opened = lambda *a, **k: False
    evict.opened = lambda *a, **k: False
    deep_cleanup.investigate = lambda *a, **k: {"measured": [], "needs_confirm": [], "auto_freed": []}
    homecache.measure = lambda *a, **k: None
    tmp_expire.bases = lambda *a, **k: []
    homecache.tmp_bases = lambda *a, **k: []
    if os.environ.get("AGENT_RUNTIME_CLEAN_TMP_ROOT"):
        from pathlib import Path
        deep_cleanup.TMP_ROOT = Path(os.environ["AGENT_RUNTIME_CLEAN_TMP_ROOT"])
        deep_cleanup.SHM_ROOT = Path(os.environ.get("AGENT_RUNTIME_CLEAN_SHM_ROOT") or os.environ["AGENT_RUNTIME_CLEAN_TMP_ROOT"])
        tmp_expire.FALLBACK_BASE = os.environ["AGENT_RUNTIME_CLEAN_TMP_ROOT"]
    resguard.read = lambda *a, **k: {"disk_free_mb": 100000, "shm_pct": 10.0, "swap_pct": 0.0}
except Exception:
    pass
m.HEARTBEAT_SECONDS = 2
try:
    from worker import cleaner as _cleaner
    _child = os.environ.get("AR_TEST_CHILD_WRAPPER")
    if _child:
        _cleaner.child_command = lambda: [sys.executable, _child]
except Exception:
    pass
stats = os.environ["AR_TEST_STATS"]
state = {"lag": 0.0}
def write():
    tmp = stats + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, stats)
write()
orig = m.Worker.run
async def run(self):
    async def monitor():
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.05)
            now = time.monotonic()
            lag = max(0.0, now - last - 0.05)
            if lag > state["lag"]:
                state["lag"] = lag
                write()
            last = now
    asyncio.create_task(monitor())
    return await orig(self)
m.Worker.run = run
m.main()
'''


CHILD_WRAPPER = r'''
import os, sys
sys.path.insert(0, %(code)r)
from worker import clean_policy, cleanup, evict, deep_cleanup, homecache, tmp_expire
clean_policy.opened = lambda *a, **k: False
evict.opened = lambda *a, **k: False
deep_cleanup.investigate = lambda *a, **k: {"measured": [], "needs_confirm": [], "auto_freed": []}
homecache.measure = lambda *a, **k: None
tmp_expire.bases = lambda *a, **k: []
homecache.tmp_bases = lambda *a, **k: []
import os as _os
from pathlib import Path as _Path
if _os.environ.get("AGENT_RUNTIME_CLEAN_TMP_ROOT"):
    deep_cleanup.TMP_ROOT = _Path(_os.environ["AGENT_RUNTIME_CLEAN_TMP_ROOT"])
    deep_cleanup.SHM_ROOT = _Path(_os.environ.get("AGENT_RUNTIME_CLEAN_SHM_ROOT") or _os.environ["AGENT_RUNTIME_CLEAN_TMP_ROOT"])
    tmp_expire.FALLBACK_BASE = _os.environ["AGENT_RUNTIME_CLEAN_TMP_ROOT"]
from worker import cleaner
raise SystemExit(cleaner.main())
'''


class FakeSite:
    def __init__(self, eligible, confirmed, rescue_ok=()):
        self.eligible = list(eligible)
        self.confirmed = dict(confirmed)
        self.rescue_ok = set(rescue_ok)
        self.lock = threading.Lock()
        self.beats = []            # (monotonic, body)
        self.cleanup_posts = []
        self.status_posts = []
        self.uploads = {}
        self.rescues = []
        self.cleanup_sent = False
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.reply(200, b"{}")

            def do_PUT(self):
                n = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(n)
                aid = self.path.rsplit("/", 1)[-1]
                with site.lock:
                    site.uploads[aid] = data
                self.send_response(200)
                self.send_header("ETag", '"e"')
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                path = self.path
                if path == "/w/register":
                    return self.reply(200, {"ok": True, "worker_id": "w1", "machine_num": 1, "slot_total": 1,
                                            "release_version": "test", "code": None})
                if path == "/w/heartbeat":
                    with site.lock:
                        site.beats.append((time.monotonic(), body))
                        first = not site.cleanup_sent
                        if first:
                            site.cleanup_sent = True
                    if first:
                        return self.reply(200, {"ok": True, "cleanup_now": True, "cleanup_id": "clean-1"})
                    return self.reply(200, {"ok": True})
                if path == "/w/lease":
                    time.sleep(0.2)
                    return self.reply(200, {"task": None})
                if path == "/w/sessions/expire":
                    return self.reply(200, {"expired": [], "active": []})
                if path == "/w/tasks/cleanup":
                    with site.lock:
                        site.cleanup_posts.append(body)
                    return self.reply(200, {"eligible": site.eligible, "confirmed": site.confirmed,
                                            "repos": {}, "held": {}})
                if path == "/w/tasks/status":
                    with site.lock:
                        site.status_posts.append(body)
                    return self.reply(200, {"tasks": {}, "unknown": list(body.get("ids") or ())})
                if "/rescue" in path and path.endswith("/complete"):
                    aid = path.split("/")[-2]
                    with site.lock:
                        info = site.rescues_map.get(aid)
                    if not info:
                        return self.reply(404, {})
                    return self.reply(200, {"status": "ready", "size": info["size"], "sha256": info["sha256"]})
                if "/rescue" in path and "/parts" in path:
                    return self.reply(400, {})
                if "/rescue" in path:
                    tid_ = path.split("/")[-2]
                    if tid_ not in site.rescue_ok:
                        return self.reply(500, {})
                    aid = f"a{len(site.rescues) + 1}"
                    with site.lock:
                        site.rescues.append(aid)
                        site.rescues_map[aid] = {"size": body.get("size"), "sha256": body.get("sha256")}
                    return self.reply(201, {"id": aid, "upload": {
                        "url": f"http://127.0.0.1:{site.http.server_port}/put/{aid}"}})
                return self.reply(200, {"ok": True})

            def reply(self, status, data):
                raw = data if isinstance(data, bytes) else json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except OSError:
                    pass

        self.rescues_map = {}
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


def cpu_hog():
    # one busy process per hog: four of them saturate four cores beside the worker
    code = "while True: pass\n"
    return subprocess.Popen([sys.executable, "-c", code],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def disk_writer(path):
    path.write_bytes(b"0" * (4 << 20))
    code = ("import os, time\n"
            f"p={str(path)!r}\n"
            "f=open(p,'r+b',buffering=0)\n"
            "while True:\n"
            "    f.seek(0)\n"
            "    for _ in range(16): f.write(b'x'*65536)\n"
            "    f.flush(); os.fsync(f.fileno())\n"
            "    time.sleep(0.01)\n")
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)


def kill(p):
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        p.wait(timeout=5)
    except Exception:
        pass


@pytest.mark.skipif(CODE_ROOT == ROOT and os.environ.get("AR_SKIP_REAL_WORKER") == "1", reason="skipped")
def test_round_under_load_keeps_heartbeat_and_loop(tmp_path, monkeypatch):
    """200,000 empty small files in 30 task directories, four CPU hogs and a writer that overwrites one 4 MiB file
    (total stress data well under 1 GiB): heartbeat and loop stay responsive, the deletable directories go, the kept
    ones stay. Everything is removed in finally, also when an assertion fails or the run is interrupted."""
    root = tmp_path.resolve() / "run"
    root.mkdir()
    hogs, writer, log, proc, site = [], None, None, None, None
    try:
        work = root / "work"; work.mkdir()
        home = root / "home"; home.mkdir()
        tmp = root / "tmp"; tmp.mkdir()
        bin_dir = fake_bin(root)
        stats = root / "stats.json"
        logfile = root / "worker.log"

        # 30 task directories: 12 plain (8 with 25,000 empty files each = 200,000; a busy host may set
        # AR_CLEANUP_HEAVY_FILES / AR_CLEANUP_HEAVY_DIRS to run the same checks smaller), 6 pushed git,
        # 4 rescued git, 4 without a receipt (kept), 4 protected (kept)
        heavy_files = max(1, int(os.environ.get("AR_CLEANUP_HEAVY_FILES", "25000")))
        heavy_dirs = max(1, min(8, int(os.environ.get("AR_CLEANUP_HEAVY_DIRS", "8"))))
        plain_heavy = [make_plain(work, tid(i), files=heavy_files) for i in range(1, heavy_dirs + 1)]
        plain_small = [make_plain(work, tid(i), files=3) for i in range(heavy_dirs + 1, 13)]
        pushed = []
        confirmed = {}
        for i in range(13, 19):
            d = work / tid(i)
            base, head = git_repo(d, commit_extra=False)
            confirmed[tid(i)] = head
            pushed.append(d)
        rescued = []
        for i in range(19, 23):
            d = work / tid(i)
            git_repo(d, commit_extra=True)
            rescued.append(d)
        no_receipt = []
        for i in range(23, 27):
            d = work / tid(i)
            git_repo(d, commit_extra=True)
            no_receipt.append(d)
        protected = []
        for i in range(27, 31):
            d = make_plain(work, tid(i), files=2)
            (d / ".keep").write_text("x")
            protected.append(d)
        for d in [*plain_heavy, *plain_small, *pushed, *rescued, *no_receipt, *protected]:
            os.utime(d, (time.time() - 90000,) * 2)

        site = FakeSite([d.name for d in [*plain_heavy, *plain_small, *pushed, *rescued, *no_receipt, *protected]],
                        confirmed, rescue_ok={d.name for d in rescued})
        launcher = root / "launch.py"
        launcher.write_text(LAUNCHER % {"code": str(CODE_ROOT)})
        child_wrapper = root / "child.py"
        child_wrapper.write_text(CHILD_WRAPPER % {"code": str(CODE_ROOT)})
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_RUNTIME_")}
        env.update({
            "HOME": str(home), "TMPDIR": str(tmp), "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "AGENT_RUNTIME_ENV_FILE": str(root / "none"), "AGENT_RUNTIME_SERVER_URL": f"http://127.0.0.1:{site.http.server_port}",
            "AGENT_RUNTIME_WORKER_TOKEN": "test-only", "AGENT_RUNTIME_WORKER_NAME": "clean",
            "AGENT_RUNTIME_ADAPTERS": "codex", "AGENT_RUNTIME_WORK_ROOT": str(work),
            "AGENT_RUNTIME_AUTO_UPGRADE": "0", "AGENT_RUNTIME_PROBE_SECONDS": "0",
            "AGENT_RUNTIME_SELFCHECK": "0", "AGENT_RUNTIME_USAGE_BACKFILL": "0",
            "AGENT_RUNTIME_OPENAI_ENTRY": "0", "AGENT_RUNTIME_REPOS": "", "AGENT_RUNTIME_FETCH_MODELS": "0",
            "AGENT_RUNTIME_CLEAN_PAUSE_MAX_SECONDS": "0", "NO_PROXY": "127.0.0.1",
            "AGENT_RUNTIME_CLEAN_TMP_ROOT": str(tmp), "AGENT_RUNTIME_CLEAN_SHM_ROOT": str(root / "shm"),
            "AGENT_RUNTIME_CLEAN_FALLBACK_BASE": str(tmp),
            "AR_TEST_STATS": str(stats), "AR_TEST_CHILD_WRAPPER": str(child_wrapper),
        })
        hogs = [cpu_hog() for _ in range(4)]
        writer = disk_writer(root / "io.bin")
        log = open(logfile, "wb")
        proc = subprocess.Popen([sys.executable, str(launcher)], cwd=str(CODE_ROOT), env=env,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + float(os.environ.get("AR_CLEANUP_DEADLINE", "540"))
        finished = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                text = logfile.read_text(errors="replace")
            except OSError:
                text = ""
            if "cleanup: 结束" in text:
                finished = True
                break
            time.sleep(0.2)
        log.flush()
        # let a last heartbeat go out
        time.sleep(3)
        text = logfile.read_text(errors="replace")
        beats = sorted(t for t, _ in site.beats)
        gaps = [b - a for a, b in zip(beats, beats[1:])]
        max_gap = max(gaps) if gaps else float("inf")
        lag = json.loads(stats.read_text())["lag"] if stats.exists() else float("inf")
        print(f"\n[measure] finished={finished} heartbeats={len(beats)} max_heartbeat_gap={max_gap:.2f}s "
              f"max_loop_lag={lag:.3f}s cleanup_posts={len(site.cleanup_posts)}")
        assert finished, f"cleanup did not finish:\n{text[-3000:]}"
        assert len(beats) >= 3
        assert max_gap <= 20.0, f"heartbeat gap {max_gap:.2f}s"
        assert lag <= 1.0, f"event loop lag {lag:.3f}s"
        assert all(not d.exists() for d in [*plain_heavy, *plain_small, *pushed, *rescued]), \
            [d.name for d in [*plain_heavy, *plain_small, *pushed, *rescued] if d.exists()]
        assert all(d.exists() for d in [*no_receipt, *protected]), \
            [d.name for d in [*no_receipt, *protected] if not d.exists()]
        assert len(site.rescues) >= 4
        assert "cleanup: 结束" in text
    finally:
        for p in [proc, writer, *hogs]:
            if p is not None:
                kill(p)
        if log is not None:
            try:
                log.close()
            except OSError:
                pass
        if site is not None:
            try:
                site.http.shutdown()
                site.http.server_close()
            except Exception:
                pass
        shutil.rmtree(root, ignore_errors=True)

pytestmark_isolated = pytest.mark.skipif(cleaner is None, reason="base commit has no cleaner process")


# ------------------------------------------------------------------ individual rules

@pytestmark_isolated
def test_pressure_rests_between_files_and_directories(tmp_path, monkeypatch):
    psi = tmp_path / "io"
    monkeypatch.setattr(pace, "PSI", psi)
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_PAUSE_MAX_SECONDS", "30")
    now = [1000.0]
    monkeypatch.setattr(pace.time, "monotonic", lambda: now[0])
    slept = []
    def nap(s):
        slept.append(s)
        now[0] += s
    p = pace.Pace(sleep=nap)
    p.tick(1999)
    assert slept == []
    psi.write_text("full avg10=16.00 avg60=0 avg300=0 total=1\n")
    p.tick()
    assert slept == [5] * 6 and sum(slept) == 30      # at most 30 s at a time
    slept.clear()
    psi.write_text("full avg10=3.00 avg60=0 avg300=0 total=1\n")
    p.tick(2000)
    assert slept == []
    late = [1.5]
    p.lag, p.sleep = lambda: late[0], lambda s: (slept.append(s), late.__setitem__(0, 0.0), now.__setitem__(0, now[0] + s))
    p.look()
    assert slept == [5]
    slept.clear()
    p.lag, p.sleep = lambda: 1.5, lambda s: (slept.append(s), now.__setitem__(0, now[0] + s))
    p.look()
    assert slept == [5] * 6 and sum(slept) == 30


WRAPPER = r'''
import os, sys, time
sys.path.insert(0, %(code)r)
from worker import clean_policy
clean_policy.opened = lambda *a, **k: False
from worker import cleaner, cleanup
slow = os.environ.get("AGENT_RUNTIME_TEST_SLOW_IDLE")
if slow:
    _orig = clean_policy.Policy.idle
    def idle(self, p):
        time.sleep(float(slow))
        return _orig(self, p)
    clean_policy.Policy.idle = idle
slow_del = os.environ.get("AGENT_RUNTIME_TEST_SLOW_DELETE")
if slow_del:
    _tree = cleanup._remove_task_tree
    def tree(path, **kw):
        time.sleep(float(slow_del))
        return _tree(path, **kw)
    cleanup._remove_task_tree = tree
raise SystemExit(cleaner.main())
'''


def fake_worker(root, post=None):
    w = object.__new__(main.Worker)
    w.work_root, w.busy_dirs, w.cleaning, w.worker_id = root, set(), {}, "w1"
    w.running = {}
    w.cleanup_running = None
    w.cleanup_report = None
    w.cleanup_id = None
    w.code = {"sha": "test"}
    w.cleanup_failed = w.cleanup_partial = False
    w.review_paused = False
    w.swept_deep = False
    w.guard_cleaning = False
    w.guard_machine = None
    w.tracker = None
    w.upgrade_sweep = False
    w.last_cleanup_at = w.last_quick_at = float("-inf")
    w.cleanup_ended_at = float("-inf")
    w.post = post or (lambda *a, **k: None)
    return w


def reply(data, status=200):
    class R:
        status_code = status

        def json(self):
            return data

        def raise_for_status(self):
            if status >= 400:
                raise RuntimeError(status)
    return R()


def child_env(monkeypatch, tmp_path):
    bin_dir = fake_bin(tmp_path)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_PAUSE_MAX_SECONDS", "0")
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))


@pytestmark_isolated
def test_round_beside_orders_is_capped_and_continues(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "work"
    root.mkdir()
    child_env(monkeypatch, tmp_path)
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_BUSY_SECONDS", "1.5")
    monkeypatch.setenv("AGENT_RUNTIME_TEST_SLOW_IDLE", "0.5")
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(WRAPPER % {"code": str(ROOT)})
    monkeypatch.setattr(cleaner, "child_command", lambda: [sys.executable, str(wrapper)])
    dirs = [make_plain(root, tid(i), files=2) for i in range(1, 9)]
    eligible = [d.name for d in dirs]

    async def post(path, body=None, **kw):
        if path == "/w/tasks/cleanup":
            return reply({"eligible": body["ids"], "confirmed": {}, "held": {}})
        if path == "/w/tasks/status":
            return reply({"tasks": {}, "unknown": list(body.get("ids") or ())})
        if path == "/w/sessions/expire":
            return reply({"expired": [], "active": []})
        return reply({})

    w = fake_worker(root, post)
    w.running = {"t_other": object()}
    started = time.monotonic()
    first = asyncio.run(cleaner.run_round(w, quick=True))
    took = time.monotonic() - started
    left = [d for d in dirs if d.exists()]
    assert 0 < len(left) < len(dirs) and took < 15, (len(left), took)
    assert (first.get("report") or {}).get("finished_dirs", {}).get("kept_reasons", {}).get("not_reached", 0) >= 1
    assert first.get("cleanup_partial") is True
    assert (root / ".state/cleanup-cursor.json").exists()
    w.cleanup_ended_at = time.monotonic()
    assert main.Worker.cleanup_wait(w) > 800
    monkeypatch.setattr(cleanup, "disk_room", lambda p: (1 << 30, 100 << 30))
    assert main.Worker.cleanup_wait(w) == pytest.approx(300, abs=2)   # emergency spacing
    monkeypatch.setattr(cleanup, "disk_room", lambda p: (50 << 30, 100 << 30))
    rounds = 1
    while left and rounds < 10:
        asyncio.run(cleaner.run_round(w, quick=True))
        left = [d for d in dirs if d.exists()]
        rounds += 1
    assert not left and rounds > 1


@pytestmark_isolated
def test_a_kept_verdict_is_not_checked_again_for_six_hours(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "work"
    root.mkdir()
    child_env(monkeypatch, tmp_path)
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(WRAPPER % {"code": str(ROOT)})
    monkeypatch.setattr(cleaner, "child_command", lambda: [sys.executable, str(wrapper)])
    d = make_plain(root, tid(1), files=2)
    (d / ".keep").write_text("x")
    logs = []
    monkeypatch.setattr(main, "log", logs.append)

    async def post(path, body=None, **kw):
        if path == "/w/tasks/cleanup":
            return reply({"eligible": body["ids"], "confirmed": {}, "held": {}})
        if path == "/w/tasks/status":
            return reply({"tasks": {}, "unknown": list(body.get("ids") or ())})
        if path == "/w/sessions/expire":
            return reply({"expired": [], "active": []})
        return reply({})

    w = fake_worker(root, post)
    first = asyncio.run(cleaner.run_round(w, quick=True))
    assert d.exists()
    kept_file = root / ".state/cleanup-kept.json"
    assert kept_file.exists()
    row = json.loads(kept_file.read_text())["rows"]["remove:" + d.name]
    assert row["head"] is not None and row["mtime"] and row["reason"]
    logs.clear()
    second = asyncio.run(cleaner.run_round(w, quick=True))
    assert d.exists()
    assert any("查过没变化" in line for line in logs), logs
    assert (second.get("report") or {}).get("reasons") == (first.get("report") or {}).get("reasons")
    (d / ".keep").unlink()                     # changed: looked at again, and now it goes
    third = asyncio.run(cleaner.run_round(w, quick=True))
    assert not d.exists() and "protected" not in (third.get("report") or {}).get("reasons", {})


@pytestmark_isolated
def test_child_stops_when_its_parent_is_gone(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "work"
    root.mkdir()
    bin_dir = fake_bin(tmp_path)
    dirs = [make_plain(root, tid(i), files=2) for i in range(1, 4)]
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_RUNTIME_")}
    env.update({"HOME": str(tmp_path / "home"), "TMPDIR": str(tmp_path / "tmp"),
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "AGENT_RUNTIME_ENV_FILE": str(tmp_path / "none"),
                "AGENT_RUNTIME_CLEAN_PAUSE_MAX_SECONDS": "0"})
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    proc = subprocess.Popen([sys.executable, "-m", "worker.cleaner"], cwd=str(ROOT), env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, start_new_session=True)
    lines = queue.Queue()

    def reader():
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)
    threading.Thread(target=reader, daemon=True).start()
    try:
        start = {"type": "start", "op": "round", "work_root": str(root), "home": str(tmp_path / "home"),
                 "worker_id": "w1", "code_sha": "x", "quick": True, "cleanup_running": None,
                 "previous_report": None, "busy_dirs": [], "orders_running": False, "upgrade_sweep": False,
                 "upgrade_short": None, "guard_cleaning": False, "guard_machine": None,
                 "review_paused": False, "swept_deep": False, "command": None}
        proc.stdin.write(json.dumps(start) + "\n")
        proc.stdin.flush()
        allowed = 0
        while True:
            line = lines.get(timeout=20)
            assert line is not None
            msg = json.loads(line)
            if msg.get("type") == "delete_request":
                if allowed == 0:
                    allowed = 1
                    proc.stdin.write(json.dumps({"type": "reply", "id": msg["id"], "ok": True,
                                                 "result": {"allow": True, "hold": 1}}) + "\n")
                    proc.stdin.flush()
                else:
                    # the parent is gone now: no answer, and the pipe closes
                    proc.stdin.close()
                    break
            elif msg.get("type") == "post":
                proc.stdin.write(json.dumps({"type": "reply", "id": msg["id"], "ok": True, "result": {
                    "status_code": 200, "json": {"eligible": [d.name for d in dirs], "confirmed": {}, "held": {}}
                    if msg["path"] == "/w/tasks/cleanup" else {"tasks": {}, "unknown": []}}}) + "\n")
                proc.stdin.flush()
        proc.wait(timeout=5)
        assert proc.returncode is not None
        gone = [d for d in dirs if not d.exists()]
        assert len(gone) == 1 and len([d for d in dirs if d.exists()]) == 2
    finally:
        kill(proc)


@pytestmark_isolated
def test_delete_asks_the_parent_and_a_new_order_waits(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "work"
    root.mkdir()
    child_env(monkeypatch, tmp_path)
    monkeypatch.setenv("AGENT_RUNTIME_TEST_SLOW_DELETE", "0.6")
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(WRAPPER % {"code": str(ROOT)})
    monkeypatch.setattr(cleaner, "child_command", lambda: [sys.executable, str(wrapper)])
    d = make_plain(root, tid(1), files=2)

    async def post(path, body=None, **kw):
        if path == "/w/tasks/cleanup":
            return reply({"eligible": body["ids"], "confirmed": {}, "held": {}})
        if path == "/w/tasks/status":
            return reply({"tasks": {}, "unknown": list(body.get("ids") or ())})
        if path == "/w/sessions/expire":
            return reply({"expired": [], "active": []})
        return reply({})

    w = fake_worker(root, post)

    async def go():
        round_task = asyncio.create_task(cleaner.run_round(w, quick=True))
        held = None
        for _ in range(200):
            ev = w.cleaning.get(d.name)
            if ev is not None:
                held = ev
                break
            await asyncio.sleep(0.02)
        assert held is not None and not held.is_set()      # the parent holds the directory while it goes
        waiter = asyncio.create_task(held.wait())          # a new order that wants the same directory waits
        await asyncio.sleep(0.1)
        assert not waiter.done() and d.exists()
        result = await round_task
        await asyncio.wait_for(waiter, 1.0)
        assert not d.exists()
        return result

    result = asyncio.run(go())
    assert (result.get("report") or {}).get("removed") == 1
    assert d.name not in w.cleaning and w.cleaning == {}

@pytestmark_isolated
def test_a_crashed_or_stuck_child_is_ended_and_the_next_round_retries(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "work"
    root.mkdir()
    child_env(monkeypatch, tmp_path)
    w = fake_worker(root)

    crash = tmp_path / "crash.py"
    crash.write_text("import sys; sys.exit(2)\n")
    monkeypatch.setattr(cleaner, "child_command", lambda: [sys.executable, str(crash)])
    with pytest.raises(cleaner.CleanerError):
        asyncio.run(cleaner.run_round(w, quick=True))

    stuck = tmp_path / "stuck.py"
    stuck.write_text("import time; time.sleep(60)\n")
    monkeypatch.setattr(cleaner, "child_command", lambda: [sys.executable, str(stuck)])
    monkeypatch.setattr(cleaner, "NO_PROGRESS_S", 1.0)
    started = time.monotonic()
    with pytest.raises(cleaner.CleanerError) as exc:
        asyncio.run(cleaner.run_round(w, quick=True))
    assert "no progress" in str(exc.value) and time.monotonic() - started < 15

    logs = []
    monkeypatch.setattr(main, "log", logs.append)

    async def boom(*a, **k):
        raise cleaner.CleanerError("exited without a result (code 1)")
    monkeypatch.setattr(cleaner, "run_round", boom)
    w.last_cleanup_at = float("-inf")
    assert asyncio.run(main.Worker._cleanup_isolated(w, quick=False)) is None
    assert w.cleanup_failed and w.cleanup_partial
    assert any("cleaner" in line for line in logs)
    assert main.Worker.cleanup_interval(w) == 600
    assert w.cleanup_report and w.cleanup_report.get("failures")


@pytest.mark.skipif(cleaner is None, reason="needs worker/cleaner.py")
@pytest.mark.parametrize("fails", [False, True])
def test_the_child_names_its_error_and_ends_normally(tmp_path, monkeypatch, fails):
    """The real entry point, `python -m worker.cleaner`: its stdin thread is still waiting when it ends."""
    child_env(monkeypatch, tmp_path)
    wrapper = tmp_path / "child.py"
    wrapper.write_text(f"""import runpy, sys
sys.path.insert(0, {str(CODE_ROOT)!r})
from worker import main
async def once(self, **kw):
    if {fails}:
        raise ValueError("the disk said no")
    self.cleanup_report = {{"id": "done"}}
main.Worker._cleanup_once = once
sys.argv = ["cleaner.py"]
runpy.run_module("worker.cleaner", run_name="__main__")
""")
    codes = []
    real = asyncio.create_subprocess_exec

    async def start(*a, **kw):
        proc = await real(*a, **kw)
        codes.append(proc)
        return proc
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(cleaner, "child_command", lambda: [sys.executable, str(wrapper)])
    w = fake_worker(tmp_path / "jobs")
    if fails:
        with pytest.raises(cleaner.CleanerError, match="ValueError: the disk said no"):
            asyncio.run(cleaner.run_round(w, quick=True))
    else:
        assert asyncio.run(cleaner.run_round(w, quick=True))["report"] == {"id": "done"}
    assert [p.returncode for p in codes] == [1 if fails else 0]


def test_a_waiting_upgrade_makes_the_round_a_short_one():
    from worker import cleaner
    from worker.main import Worker
    w = object.__new__(Worker)
    w.running, w.upgrade_to, w.git_to, w.upgrade_cleanup_since = {}, None, "b" * 40, None
    short = lambda op="round": cleaner._snapshot(w, [], op)["orders_running"]     # noqa: E731
    assert not short()                          # nothing has waited for it yet
    w.upgrade_cleanup_since = 1.0
    assert short() and not short("confirm")     # what an admin asked for is carried out in full
    w.upgrade_sweep = True
    assert not short()                          # it makes the room the upgrade needs
    w.upgrade_sweep, w.upgrade_blocked = False, "local changes"
    assert not short()
    w.upgrade_blocked, w.git_to = None, None
    assert not short()                          # a server-only version: nothing is pending any more
