"""a silent task whose own processes still work is not "no progress".

- worker/activity.py on real processes: a busy child (CPU) counts, a sleeping tree does not, a file written in
  the task directory counts, another process outside the tree never counts; ps parsing; command-line redaction.
- A worker ignores stale lease thresholds even during complete silence.
- Legacy NO_PROGRESS diagnostics are still readable. No retry receives an enforced limit.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from server import idle
from worker import activity
from worker.main import Worker

BUSY = "import time\nt=time.time()\nwhile time.time()-t<{s}: pass\n"
LINUX = Path("/proc/self").exists()


def spawn(code: str, cwd=None) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code], cwd=cwd, start_new_session=True)


def wait_for(cond, seconds=5.0, step=0.05):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return False


def kill(p: subprocess.Popen) -> None:
    try:
        os.killpg(p.pid, 9)
    except OSError:
        pass
    p.wait()


# ---------------------------------------------------------------- activity on real processes

@pytest.mark.parametrize("linux", [LINUX, False] if LINUX else [False])
def test_busy_child_counts_sleeping_tree_does_not(tmp_path, linux):
    # agent (sleeps) -> child that burns CPU: activity, and the child (not the agent) is named
    parent = spawn("import subprocess,sys,time\n"
                   f"subprocess.Popen([sys.executable,'-c',{BUSY.format(s=20)!r},'--api-key=sk-abcdefghijklmnopqrstuv'])\n"
                   "time.sleep(30)")
    other = spawn(BUSY.format(s=20))   # busy, but not in the task's tree
    try:
        watch = activity.Activity(tmp_path, linux=linux)
        assert wait_for(lambda: len(activity.tree(watch._table(), parent.pid)) == 2)
        t = time.monotonic()
        watch.sample(parent.pid)
        time.sleep(1.3)   # ps TIME has 1 s steps on Linux
        seen = watch.active_since(t, parent.pid)
        assert seen and seen["why"] == "cpu", seen
        p = seen["process"]
        assert p["pid"] != parent.pid and p["pid"] != other.pid and "python" in p["name"], p
        assert "--api-key=<hidden>" in p["cmdline"] and "sk-abc" not in p["cmdline"], p
        assert len(p["cmdline"]) <= activity.CMD_MAX
    finally:
        kill(parent)
        kill(other)

    # a stuck tree: sleeping processes, nothing written -> no activity, even with a busy process next to it
    stuck = spawn("import subprocess,time\nsubprocess.Popen(['sleep','30'])\ntime.sleep(30)")
    other = spawn(BUSY.format(s=20))
    try:
        watch = activity.Activity(tmp_path, linux=linux)
        assert wait_for(lambda: len(activity.tree(watch._table(), stuck.pid)) == 2)
        time.sleep(0.3)   # past start-up CPU
        watch.sample(stuck.pid)
        t = time.monotonic()
        time.sleep(1.3)
        assert watch.active_since(t, stuck.pid) is None
        last = watch.last_process()
        assert last and last["name"] == "sleep" and last["cmdline"] == "sleep 30", last
    finally:
        kill(stuck)
        kill(other)


def test_file_written_in_task_dir_counts(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "old.txt").write_text("x")
    elsewhere = tmp_path.parent / (tmp_path.name + "-other")
    elsewhere.mkdir()
    watch = activity.Activity(tmp_path / "a", linux=LINUX)
    time.sleep(0.05)
    t = time.monotonic()
    time.sleep(0.05)
    (elsewhere / "x.log").write_text("not this task")
    assert watch.active_since(t, None) is None
    with open(tmp_path / "a" / "b" / "old.txt", "a") as f:   # appending changes mtime of the file only
        f.write("more")
    seen = watch.active_since(t, None)
    assert seen and seen["why"] == "files" and seen["file"] == os.path.join("b", "old.txt"), seen


def test_marked_orphan_counts_on_linux(tmp_path):
    if not LINUX:
        pytest.skip("TASK_ENV marks are read from /proc")
    env = dict(os.environ, AR_WORKER_TASK="t_mark")
    orphan = subprocess.Popen([sys.executable, "-c", BUSY.format(s=20)], env=env, start_new_session=True)
    try:
        watch = activity.Activity(tmp_path, "t_mark", "AR_WORKER_TASK", linux=True)
        t = time.monotonic()
        watch.sample(None)
        time.sleep(0.5)
        seen = watch.active_since(t, None)
        assert seen and seen["why"] == "cpu" and seen["process"]["pid"] == orphan.pid, seen
        assert activity.Activity(tmp_path, "t_other", "AR_WORKER_TASK", linux=True).pids(None, watch._table()) == []
    finally:
        kill(orphan)


def test_ps_parsing_and_redaction():
    assert activity.parse_cputime("00:01:05") == 65
    assert activity.parse_cputime("2-01:00:00") == 2 * 86400 + 3600
    assert activity.parse_cputime("0:01.50") == 1.5          # macOS
    assert activity.parse_cputime("1:02:03.25") == 3723.25    # macOS, past an hour
    assert activity.parse_cputime("junk") is None
    table = activity.ps_table(lambda cmd: "  10     1 00:00:03 /usr/bin/python3 -m pytest -q\n"
                                          "  11    10 0:00.10 sleep 5\n bad line\n")
    assert table[10] == {"ppid": 1, "cpu": 3.0, "name": "python3", "args": ["/usr/bin/python3", "-m", "pytest", "-q"]}
    assert activity.tree(table, 10) == [10, 11]
    red = activity.redact_args(["curl", "-H", "Authorization: Bearer abc", "https://user:pw@example.com/x",
                                "--token", "t0p", "PASSWORD=hunter2", "-p", "pw", "ghp_" + "a" * 30,
                                "--password=x", "pytest", "-k", "token_test"])
    assert red == ["curl", "-H", "Authorization: <hidden>", "https://<hidden>@example.com/x", "--token", "<hidden>",
                   "PASSWORD=<hidden>", "-p", "<hidden>", "<hidden>", "--password=<hidden>", "pytest", "-k",
                   "token_test"], red
    path = "/home/someone/agent-runtime-work/projects/multiagent/with_a_long_name/tests/test_x"
    assert activity.redact_args([path, "x" * 60, "Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MEFCQ0RFRkdISUpLTE1OT1A="]) == \
        [path, "x" * 60, "<hidden>"]   # paths and plain words stay; a base64 blob goes
    long = activity.safe_cmdline(["word"] * 100)
    assert len(long) == activity.CMD_MAX and long.endswith("…")


# ---------------------------------------------------------------- the real worker, short limits

FAKE = '''
import json, os, subprocess, sys, time
sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
mode = os.environ["FAKE_MODE"]
silent = float(os.environ["FAKE_SILENT"])
if mode == "busy":      # a long test run: no output, a child burning CPU
    child = subprocess.Popen([sys.executable, "-c", "import time\\nt=time.time()\\nwhile time.time()-t<%s: pass" % silent,
                              "pytest-standin", "--token=supersecret"])
    child.wait()
elif mode == "writer":  # no output, no CPU to speak of, but files being written in the task directory
    end = time.time() + silent
    while time.time() < end:
        with open("progress.log", "a") as f:
            f.write("x")
        time.sleep(0.3)
else:                   # stuck
    time.sleep(silent)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done " + mode}), flush=True)
'''


async def run_bounded(coro, seconds):
    task = asyncio.create_task(coro)
    for _ in range(int(seconds / 0.05)):
        done, _ = await asyncio.wait([task], timeout=0.05)
        if done:
            return task.result()
    task.cancel()
    pytest.fail(f"task did not finish within {seconds}s")


@pytest.fixture
def worker(tmp_path, monkeypatch):
    exe = tmp_path / "fake-claude"
    exe.write_text(f"#!{sys.executable}\n" + FAKE)
    exe.chmod(0o700)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("AGENT_RUNTIME_CLAUDE_BIN", str(exe))
    monkeypatch.delenv("AGENT_RUNTIME_CLAUDE_FALLBACK_MODELS", raising=False)
    w = Worker.__new__(Worker)
    posts: list = []

    async def post(path, body):
        posts.append((path.split("/")[-1], body))
        return SimpleNamespace(status_code=200)

    (tmp_path / "work").mkdir()
    w.__dict__.update(work_root=tmp_path / "work", worker_id="w", live_adapters={}, stopping=False, busy_dirs=set(),
                      retrying={}, adapters=["claude_code"], procs=Mock(), post=post, claude_fallback=None)
    return w, posts


def run(w, posts, monkeypatch, mode, silent, idle_s, tid, run_s=0):
    monkeypatch.setenv("FAKE_MODE", mode)
    monkeypatch.setenv("FAKE_SILENT", str(silent))
    t0 = time.monotonic()
    asyncio.run(run_bounded(w.run_task(dict(id=tid, adapter="claude_code", prompt="p", timeout_s=run_s,
                                            idle_timeout_s=idle_s)), silent + 15))
    events = [e for kind, body in posts if kind == "events" for e in body["events"]]
    done = [body for kind, body in posts if kind == "complete"][-1]
    return done, events, time.monotonic() - t0


@pytest.mark.parametrize("mode", ["busy", "writer"])
def test_silent_but_working_task_is_not_ended(worker, monkeypatch, mode):
    # 15 minutes of silence against a 10-minute limit, scaled down: 7 s of silence, idle_timeout_s = 2
    w, posts = worker
    done, events, took = run(w, posts, monkeypatch, mode, 7, 2, "t_" + mode)
    assert done["status"] == "succeeded", (done, events)
    assert done["result"]["final_text"] == "done " + mode
    assert took >= 7
    assert not any(e["kind"] == "stopped" for e in events)


def test_silent_task_finishes_past_both_thresholds(worker, monkeypatch):
    w, posts = worker
    done, events, took = run(w, posts, monkeypatch, "stuck", 3, 2, "t_stuck", run_s=1)
    assert done["status"] == "succeeded" and took >= 3
    assert not any(e["kind"] == "stopped" for e in events)


# ---------------------------------------------------------------- the limit on re-runs

def test_idle_limit_doubles_and_is_capped(monkeypatch):
    np = {"reason": "NO_PROGRESS"}
    monkeypatch.delenv("AGENT_RUNTIME_IDLE_TIMEOUT_MAX", raising=False)
    assert idle.idle_max() == 3600
    assert [idle.idle_limit(600, [np] * n) for n in range(5)] == [600, 1200, 2400, 3600, 3600]
    assert idle.idle_limit(600, [{"reason": "RUN_TIMEOUT"}, {"reason": "LEASE_EXPIRED"}]) == 600   # other stops: no change
    assert idle.idle_limit(600, json.dumps([np, {"reason": "RUN_TIMEOUT"}])) == 1200          # the DB column (text)
    assert idle.idle_limit(0, [np] * 3) == 0                                                  # no limit stays none
    assert idle.idle_limit(5000, [np]) == 5000                                                # own limit above the cap
    monkeypatch.setenv("AGENT_RUNTIME_IDLE_TIMEOUT_MAX", "1500")
    assert [idle.idle_limit(600, [np] * n) for n in range(4)] == [600, 1200, 1500, 1500]
    assert idle.idle_limit(600, [np] * 100) == 1500
    assert idle.last_process(json.dumps({"last_process": {"name": "pytest", "cmdline": "x" * 500, "pid": 7,
                                                          "env": "nope"}})) == {"name": "pytest", "cmdline": "x" * 200, "pid": 7}
    assert idle.last_process(None) is None and idle.last_process("{bad") is None and idle.last_process({"last_process": 1}) is None


def test_legacy_report_keeps_diagnostics_without_enforcing_thresholds(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "adminR1")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "workerR1")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("AGENT_RUNTIME_IDLE_TIMEOUT_MAX", "3000")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")), raising=False)
    admin, wk = {"Authorization": "Bearer adminR1"}, {"Authorization": "Bearer workerR1"}
    c = TestClient(s.app)
    try:
        hosts = ["h1", "h2", "h3", "h4"]
        for h in hosts:
            assert c.post("/w/register", headers=wk, json=dict(host=h, name="w", max_concurrency=1,
                                                               adapters=["codex"])).is_success
        tid = c.post("/v1/tasks", headers=admin, json={"prompt": "job", "idle_timeout_s": 1000, "max_attempts": 9,
                                                       "notify": "desk"}).json()["id"]
        lp = {"pid": 42, "name": "pytest", "cmdline": "python -m pytest tests/ --token=<hidden>", "cpu_s": 12.5}
        for h in hosts:
            got = c.post("/w/lease?wait=0", headers=wk, json={"worker_id": f"{h}:w"}).json()["task"]
            assert got["id"] == tid and got["idle_timeout_s"] == 0, (h, got.get("idle_timeout_s"))
            r = c.post(f"/w/tasks/{tid}/complete", headers=wk, json=dict(
                worker_id=f"{h}:w", status="failed", error_code="NO_PROGRESS", error_msg="no progress",
                result={"final_text": None, "last_process": lp}))
            assert r.is_success, r.text
        stops = json.loads(s.get_task(tid)["stops"] or "[]")
        assert [st["idle_timeout_s"] for st in stops] == [1000] * len(hosts), stops
        assert all(st["last_process"] == lp for st in stops), stops
        retry = [r for r in c.get(f"/v1/tasks/{tid}", headers=admin).json().get("receipts", []) if r["type"] == "retry"]
        assert retry and retry[0]["last_process"] == lp and retry[0]["idle_timeout_s"] == 1000, retry
    finally:
        c.close()
        s.db.conn.close()
