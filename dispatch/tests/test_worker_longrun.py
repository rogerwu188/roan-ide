"""A worker runs for weeks. What kept it from doing so, one test per cause (docs: the audit of 2026-12-24)."""
import asyncio
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from adapters.base import CliAdapter

ROOT = Path(__file__).resolve().parent.parent

try:
    from worker import threads
except ImportError:      # the released code before the audit, against which these tests were seen to fail
    threads = SimpleNamespace(install=lambda loop: None, WORK=40, READING_S=0, EXIT_S=0)


@pytest.fixture
def dead_disk():
    """A system call on a volume that never answers: whoever calls it stays there until the test is over."""
    over = threading.Event()
    calls = []

    def stuck(*_args, **_kwargs):
        calls.append(threading.current_thread().name)
        over.wait(60)
        raise OSError("gone")
    stuck.calls, stuck.over = calls, over
    yield stuck
    over.set()


def station(tmp_path, **more):
    """As much of a Worker as the loops below look at."""
    from worker import main
    w = main.Worker.__new__(main.Worker)
    w.work_root = tmp_path
    w.identity = {"os": "linux", "name": "x", "model": None}
    w.worker_id, w.url = "w", "http://127.0.0.1:1"
    w.live_adapters, w.running, w.retrying = {}, {}, {}
    w.cleanup_report = w.cleanup_id = w.control = w.lease_poll = None
    w.rustdesk_at = time.monotonic()
    w.last_cleanup_at = float("-inf")
    w.__dict__.update(more)
    return w


def in_time(coroutine, seconds):
    """asyncio.run with a limit that also holds when the loop itself is blocked."""
    done = []

    def run():
        try:
            done.append((True, asyncio.run(coroutine)))
        except BaseException as e:
            done.append((False, e))
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert done, f"still not done after {seconds} s"
    ok, value = done[0]
    if not ok:
        raise value
    return value


# ------------------------------------------------------------------ threads: a disk that does not answer

def test_heartbeats_go_on_while_the_work_disk_hangs(tmp_path, monkeypatch, dead_disk):
    from worker import main
    monkeypatch.setattr(main.machine_info, "read_resources", dead_disk)
    w = station(tmp_path)

    async def go():
        started = time.monotonic()
        for _ in range(12):       # more beats than asyncio's own pool has threads
            report = await asyncio.wait_for(w.machine_report(), 5)
            assert report["machine"]["name"] == "x"
            threads.READING_S = 0.05
        assert len(dead_disk.calls) == 1, "every beat left another thread behind"
        assert time.monotonic() - started < 10
        dead_disk.over.set()
    monkeypatch.setattr(threads, "READING_S", 0.5)
    in_time(go(), 20)


def test_renewals_go_on_while_the_work_disk_hangs(tmp_path, monkeypatch, dead_disk):
    """One renewal that failed asked the disk how it was doing, and with that the order was never renewed again."""
    from worker import main
    monkeypatch.setattr(main.machine_info, "read_resources", dead_disk)
    w = station(tmp_path)

    async def post(_path, _body):
        return httpx.Response(502)
    w.post = post

    async def go():
        assert await asyncio.wait_for(w.renew_once("t_1", {}), 8) == 502
        assert await asyncio.wait_for(w.renew_once("t_1", {}), 8) == 502
        dead_disk.over.set()
    in_time(go(), 20)


def test_a_full_thread_pool_does_not_stop_name_lookups(tmp_path, monkeypatch, dead_disk):
    """Every new connection asks for the server's address in a thread: with none left there is no heartbeat either."""
    async def go():
        loop = asyncio.get_running_loop()
        threads.install(loop)
        monkeypatch.setattr(threads, "EXIT_S", 0.2)
        jobs = [asyncio.create_task(asyncio.to_thread(dead_disk)) for _ in range(threads.WORK + 5)]
        await asyncio.sleep(0.5)
        assert await asyncio.wait_for(loop.getaddrinfo("127.0.0.1", 80), 5)
        dead_disk.over.set()
        await asyncio.gather(*jobs, return_exceptions=True)
    in_time(go(), 30)


def test_looking_at_the_disk_does_not_stop_the_event_loop(tmp_path, monkeypatch, dead_disk):
    """space_check runs on the event loop before every request for work, disk_free_mb in every heartbeat."""
    from worker import main
    w = station(tmp_path)
    monkeypatch.setattr(main.shutil, "disk_usage", dead_disk)

    async def go():
        started = time.monotonic()
        for _ in range(20):
            w.space_check()
            assert main.disk_free_mb(tmp_path) is None
        assert time.monotonic() - started < 2
    in_time(go(), 10)


def test_the_worker_ends_although_a_call_never_returns(tmp_path):
    """An upgrade ends the process and the service manager starts the new one. Python waited for the stuck thread."""
    script = textwrap.dedent("""
        import asyncio, sys, threading, time
        sys.path.insert(0, sys.argv[1])
        from worker import main
        main.shield.setup = lambda: None
        main.LEAVE_SECONDS = 2
        class Done:
            async def run(self):
                if hasattr(main, "threads"):
                    main.threads.install(asyncio.get_running_loop())
                asyncio.create_task(asyncio.to_thread(threading.Event().wait))
                async def finishing():
                    try:
                        await asyncio.sleep(60)
                    finally:
                        await asyncio.to_thread(threading.Event().wait)   # its cleanup hangs too
                asyncio.create_task(finishing())
                await asyncio.sleep(0.2)
        main.Worker = Done
        main.main()
    """)
    proc = subprocess.Popen([sys.executable, "-c", script, str(ROOT)], env={**os.environ, "HOME": str(tmp_path)},
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True)
    try:
        _, err = proc.communicate(timeout=25)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        pytest.fail("the process was still there")
    assert proc.returncode == 0, err.decode()[-2000:]


def test_threads_leave_when_idle_and_keep_nothing(monkeypatch):
    monkeypatch.setattr(threads, "IDLE_S", 0.2)
    pool = threads.Threads(4, "t")
    import weakref

    class Big:
        pass
    big = Big()
    ref = weakref.ref(big)
    assert pool.submit(lambda x: 1, big).result(5) == 1
    del big
    time.sleep(0.05)
    assert ref() is None
    assert [f.result(5) for f in [pool.submit(pow, 2, n) for n in range(50)]] == [2 ** n for n in range(50)]
    with pytest.raises(ZeroDivisionError):
        pool.submit(lambda: 1 / 0).result(5)
    time.sleep(1)
    assert not pool._threads
    assert pool.submit(int, "7").result(5) == 7
    pool.shutdown()
    with pytest.raises(RuntimeError):
        pool.submit(int)


# ------------------------------------------------------------------ the executor's output and its end

class Lines(CliAdapter):
    """Runs a small Python program as the executor."""

    def __init__(self, code):
        self.events = []

        async def emit(kind, payload):
            self.events.append((kind, payload))
        super().__init__(emit)
        self.code, self.final = code, None

    def command(self, workdir, resume):
        return [sys.executable, "-c", textwrap.dedent(self.code)]

    def on_json(self, obj):
        if obj.get("type") == "result":
            self.final = obj

    def final_result(self):
        return {"ok": self.final is not None, "final_text": (self.final or {}).get("text")}


def descriptors():
    return {n: os.readlink(f"/proc/self/fd/{n}") for n in os.listdir("/proc/self/fd")
            if os.path.lexists(f"/proc/self/fd/{n}")}


def test_a_line_longer_than_the_limit_does_not_end_the_reading(tmp_path):
    """One screenshot of 17 MiB in one line: the reader gave up, the executor waited on a full pipe for ever or its
    answer was lost."""
    async def go():
        a = Lines("""
            import json, sys
            sys.stdin.read()
            print(json.dumps({"type": "image", "data": "x" * (17 << 20)}))
            for n in range(3000):
                print(json.dumps({"type": "text", "n": n, "pad": "y" * 100}))
            print(json.dumps({"type": "result", "text": "done"}))
        """)
        await a.submit("hi", str(tmp_path))
        res = await asyncio.wait_for(a.result(), 60)
        assert res["ok"] and res["final_text"] == "done"
        assert sum(isinstance(p, dict) and p.get("type") == "text" for _, p in a.events) == 3000
    in_time(go(), 90)


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="Linux")
def test_a_child_that_left_the_group_does_not_keep_the_order(tmp_path, monkeypatch):
    """A dev server started with setsid holds the executor's stdout. The order never ended, not even when cancelled."""
    from adapters import base
    monkeypatch.setattr(base, "DRAIN_QUIET_S", 1, raising=False)

    async def go():
        before = len(descriptors())
        a = Lines("""
            import json, subprocess, sys
            sys.stdin.read()
            p = subprocess.Popen(["sleep", "300"], start_new_session=True)
            print(json.dumps({"type": "result", "text": str(p.pid)}), flush=True)
        """)
        await a.submit("hi", str(tmp_path))
        pid = None
        try:
            for _ in range(200):
                if a.final:
                    pid = int(a.final["text"])
                    break
                await asyncio.sleep(0.05)
            res = await asyncio.wait_for(a.result(), 20)
        finally:
            if pid:
                os.kill(pid, signal.SIGKILL)
        assert res["ok"] and res["final_text"] == str(pid)
        await asyncio.sleep(0.1)
        assert len(descriptors()) <= before + 1, "its pipes are still open"      # +1: the child watcher's
    in_time(go(), 40)


def test_an_order_can_be_stopped_while_its_prompt_is_not_read(tmp_path):
    """A long prompt, a CLI that hangs before reading it: the worker stood in submit() and nobody could end it."""
    from worker import main

    async def go():
        w = station(tmp_path, stopping=False)
        a, cancel = Lines("import time; time.sleep(300)"), asyncio.Event()
        asyncio.get_running_loop().call_later(1, cancel.set)
        launch = getattr(w, "launch", lambda a, prompt, cwd, session, *stops: a.submit(prompt, cwd))
        await asyncio.wait_for(launch(a, "x" * (4 << 20), str(tmp_path), None, cancel), 15)
        res = await asyncio.wait_for(a.result(), 15)
        assert not res["ok"] and a.proc.returncode is not None
    in_time(go(), 40)


def test_the_look_at_leftover_processes_may_hang(tmp_path, monkeypatch):
    from adapters import base
    monkeypatch.setattr(base, "HOOK_S", 1, raising=False)

    async def go():
        a = Lines('import sys; sys.stdin.read(); print(\'{"type": "result", "text": "x"}\')')
        a.before_group_exit = lambda: asyncio.Event().wait()
        a.on_group_exit = lambda pgid: asyncio.Event().wait()
        await a.submit("hi", str(tmp_path))
        assert (await asyncio.wait_for(a.result(), 15))["ok"]
    in_time(go(), 30)


# ------------------------------------------------------------------ one order from start to end

class Lag:
    """The longest time the event loop did not get round to anything else."""

    async def __aenter__(self):
        self.worst, self.task = 0, asyncio.create_task(self.watch())
        await asyncio.sleep(0.05)
        return self

    async def watch(self):
        at = time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            self.worst, at = max(self.worst, now - at - 0.01), now

    async def __aexit__(self, *_):
        await asyncio.sleep(0.05)
        self.task.cancel()


def slow(seconds, result=None):
    """A blocking call that takes its time (a busy or a network disk)."""
    def call(*_args, **_kwargs):
        time.sleep(seconds)
        return result
    return call


def order(tmp_path, monkeypatch, cls, post, **more):
    """run_task with everything around the executor in memory."""
    from worker import main
    w = station(tmp_path, stopping=False, adapters=["claude_code"], busy_dirs=set(), post=post,
                task_residue=lambda *a: None, record=lambda *a: None, forget=lambda *a: None, **more)
    monkeypatch.setitem(main.ADAPTERS, "claude_code", cls)
    monkeypatch.setattr(main.cli_policy, "prepare", lambda *a: None)
    return w.run_task(dict(id=f"t_{1:016x}", adapter="claude_code", prompt="p", attempt=1, leased_at="x"))


def test_output_during_an_outage_is_bounded_and_sent_in_pieces(tmp_path, monkeypatch):
    """An executor that prints 90 MB while the server is away: all of it stayed in memory, and went out as one
    request that held the event loop for seconds."""
    from worker import main
    monkeypatch.setattr(main, "FLUSH_SECONDS", 0.05)
    sizes, kinds, online, held = [], [], [], []

    class Loud(Lines):
        def __init__(self, emit):
            super().__init__("")
            self.emit = emit

        async def submit(self, prompt, workdir, resume=None):
            for n in range(900):
                await self.emit("stdout", {"type": "text", "n": n, "text": "z" * 100_000})
                if n % 50 == 0:
                    await asyncio.sleep(0.01)
            await self.emit("commit", {"commit_sha": "a" * 40})
            await asyncio.sleep(0.3)
            online.append(1)

        async def result(self):
            return {"ok": True, "exit_code": 0, "final_text": "done"}

    async def post(path, body):
        if path.endswith("/events"):
            if not online:
                raise httpx.ConnectError("away")
            sizes.append(sum(len(str(e)) for e in body["events"]))
            kinds.extend(e["kind"] for e in body["events"])
        return httpx.Response(200, json={"ok": True})

    in_time(order(tmp_path, monkeypatch, Loud, post), 120)
    assert kinds.count("commit") == 1 and "stdout" in kinds
    assert max(sizes) < 4 << 20, f"{max(sizes) >> 20} MB in one request"
    assert sum(sizes) < 40 << 20, f"{sum(sizes) >> 20} MB were kept"


def test_the_state_file_is_not_written_on_the_event_loop(tmp_path, monkeypatch):
    """At the start and at the end of every order: ps, fsync and the process tracker's lock, 2 s each on a busy disk."""
    from worker import main
    from worker.procstate import ProcState
    monkeypatch.setattr(ProcState, "_write", slow(0.6))
    worst = []

    class Quick(Lines):
        def __init__(self, emit):
            super().__init__('import sys; sys.stdin.read(); print(\'{"type": "result", "text": "x"}\')')
            self.emit = emit

    async def post(path, body):
        return httpx.Response(200, json={"ok": True})

    async def go():
        async with Lag() as lag:
            await order(tmp_path, monkeypatch, Quick, post, procs=ProcState(tmp_path / "agents.json"), tracker=None)
        worst.append(lag.worst)
    real = {k: main.Worker.__dict__[k] for k in ("record", "forget")}
    original = station

    def with_real(*args, **more):
        w = original(*args, **more)
        for k, fn in real.items():
            w.__dict__[k] = fn.__get__(w)
        return w
    monkeypatch.setitem(globals(), "station", with_real)
    in_time(go(), 60)
    assert worst[0] < 0.5


def test_the_command_line_is_not_prepared_on_the_event_loop(tmp_path):
    """codex asks its own binary for the version (up to 10 s), both write their files next to the order."""
    async def go():
        a = Lines('import sys; sys.stdin.read(); print(\'{"type": "result", "text": "x"}\')')
        plain, last = a.command, a.final_result

        def command(*args):
            time.sleep(0.6)
            return plain(*args)

        def final_result():
            time.sleep(0.6)
            return last()
        a.command, a.final_result = command, final_result
        async with Lag() as lag:
            await a.submit("hi", str(tmp_path))
            assert (await a.result())["ok"]
        assert lag.worst < 0.5
    in_time(go(), 60)


def test_journal_and_rescue_files_are_not_read_on_the_event_loop(tmp_path, monkeypatch):
    from worker import outbox, rescue_bundle
    state = tmp_path / "state"
    w = station(tmp_path, state_dir=state)

    async def refuse(path, body):
        return httpx.Response(503, json={})
    w.post = refuse
    with outbox.directory(w) as folder:
        os.close(os.open("a" * 64, os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=folder))
    bundle = tmp_path / "x.bundle"
    bundle.write_bytes(b"x" * (3 << 20))
    listing, stat_of, digest = os.listdir, outbox.private, rescue_bundle.hashlib.sha256

    class Slow:
        def __init__(self):
            self.of = digest()

        def update(self, block):
            time.sleep(0.4)
            self.of.update(block)

        def hexdigest(self):
            return self.of.hexdigest()

    async def go():
        async with Lag() as lag:
            monkeypatch.setattr(outbox.os, "listdir", lambda d: time.sleep(0.6) or listing(d))
            await outbox.sweep(w)
            monkeypatch.setattr(outbox.os, "listdir", listing)
        assert lag.worst < 0.5, "outbox"
        monkeypatch.setattr(rescue_bundle, "hashlib", SimpleNamespace(sha256=Slow))
        async with Lag() as lag:
            with pytest.raises(Exception):
                await rescue_bundle.upload(refuse, "w", "t_1", bundle, "x")
        assert lag.worst < 0.35, "bundle"
    in_time(go(), 60)


def test_archived_directories_are_not_remembered_without_end(tmp_path, monkeypatch):
    from worker import main
    monkeypatch.setattr(main.resguard, "archive_evidence", lambda *a: None)
    w = station(tmp_path, guard_archived={(str(n), n) for n in range(5000)})
    asyncio.run(w.guard_archive(tmp_path))
    assert (str(tmp_path), tmp_path.stat().st_mtime_ns) in w.guard_archived and len(w.guard_archived) < 5000


# ------------------------------------------------------------------ the worker's own commands

SETSID = [sys.executable, "-c", "import subprocess, sys; subprocess.Popen(['sleep', '40'], start_new_session=True);"
                                "print('answer', flush=True)"]


def fixed(cmd):
    """git_safe.command, but for cmd."""
    from contextlib import contextmanager

    @contextmanager
    def command(*_args, **_kwargs):
        yield cmd, dict(os.environ)
    return command


def test_git_output_is_not_lost_to_a_process_that_keeps_the_pipe(tmp_path, monkeypatch):
    """ssh's shared connection inherits the pipes of the git command that opened it: its output came back empty, two
    threads and two descriptors stayed until that connection ended."""
    from worker import prep
    monkeypatch.setattr(prep.git_safe, "command", fixed(SETSID))
    threads_before, before = threading.active_count(), len(descriptors()) if os.path.isdir("/proc/self/fd") else None
    assert prep._git(["status"], cwd=tmp_path, timeout=20) == (0, "answer")
    assert threading.active_count() == threads_before
    assert before is None or len(descriptors()) <= before


def test_a_rescue_command_that_ran_out_of_time_is_not_waited_for(tmp_path, monkeypatch):
    from worker import salvage
    monkeypatch.setattr(salvage.git_safe, "command", fixed(
        [sys.executable, "-c", "import subprocess, time; subprocess.Popen(['sleep', '40'], start_new_session=True);"
                               "time.sleep(40)"]))
    started = time.monotonic()
    with pytest.raises(salvage.GitError, match="timed out"):
        salvage.run(tmp_path, "status", timeout=2)
    assert time.monotonic() - started < 15


def test_an_installer_that_ran_out_of_time_leaves_no_process(tmp_path):
    """uv, tar, brew: only the first process was killed, the compiler or download it had started went on."""
    from worker import runtime
    note = tmp_path / "pid"
    started = time.monotonic()
    assert runtime._run(["sh", "-c", f"sleep 40 & echo $! > {note}; wait"], timeout=2) == (-1, "timed out")
    assert time.monotonic() - started < 15
    pid = int(note.read_text())
    for _ in range(50):
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if not state or state.startswith("Z"):
            return
        time.sleep(0.1)
    os.kill(pid, signal.SIGKILL)
    pytest.fail("its child was still running")


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="Linux")
def test_an_entry_answer_gives_its_pipes_back(tmp_path):
    from worker import openai_entry

    async def go():
        async with openai_entry.process([sys.executable, "-c", "pass"], tmp_path) as proc:
            await proc.wait()           # the event loop's own descriptors exist from here on
        before = len(descriptors())
        for _ in range(3):
            async with openai_entry.process(SETSID, tmp_path) as proc:
                assert await proc.stdout.readline() == b"answer\n"
        await asyncio.sleep(0.2)
        assert len(descriptors()) <= before
    in_time(go(), 60)


def test_one_child_at_most_waits_for_a_dead_mount(tmp_path, monkeypatch):
    """Every hour (and every 90 s for the other one) another child that SIGKILL cannot end."""
    from worker import storage
    spawned = []

    class Stuck:
        returncode, stdout = None, None

        def __init__(self):
            self.stdout = asyncio.StreamReader()
            spawned.append(self)

        async def communicate(self):
            await asyncio.Event().wait()
        wait = communicate

        def kill(self):
            pass

    async def spawn(*_args, **_kwargs):
        return Stuck()
    monkeypatch.setattr(storage.asyncio, "create_subprocess_exec", spawn)

    async def go():
        for _ in range(4):
            assert await storage.measure_space(tmp_path, tmp_path, tmp_path, timeout=0.1) is None
            assert (await storage.measure(tmp_path, 0.2))["status"] == "timeout"
        assert len(spawned) == 2
        for child in spawned:
            child.returncode = -9
        await storage.measure_space(tmp_path, tmp_path, tmp_path, timeout=0.1)
        assert len(spawned) == 3
    in_time(go(), 60)
