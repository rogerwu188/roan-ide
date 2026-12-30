"""agents orphaned by a hard-killed worker are ended on the worker's next start.

  .venv/bin/python tests/test_fix3_orphan_reap.py

(1) state file: rows written / removed atomically.
(2) startup cleanup with real process groups (sleep): SIGTERM ends one, SIGKILL one that ignores TERM,
    work dirs removed (session dirs kept), file cleared.
(3) a recorded pgid that no longer exists: no error.
(4) never the worker's own group, nor a pgid whose leader is another process now.
(5) end to end: a real `ar.py worker` against a fake server on 127.0.0.1 with a fake claude (sleep 120);
    kill -9 the worker -> the agent is still running (orphan); start the worker again -> it ends the
    orphan before registering. Dummy credentials only; the real env file is not read.
"""
import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ar-fix3-"))
sys.path.insert(0, str(ROOT))

from worker.procstate import ProcState, group_alive, proc_start, reap_leftovers, state_file  # noqa: E402

LOG: list[str] = []


def log(m: str) -> None:
    LOG.append(m)


def alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except FileNotFoundError:
        return False


def spawn_group(cmd: str) -> subprocess.Popen:
    """A process group like an agent's (own session); a thread reaps it so it does not linger as a zombie."""
    p = subprocess.Popen(["sh", "-c", cmd], start_new_session=True)
    threading.Thread(target=p.wait, daemon=True).start()
    time.sleep(0.3)
    return p


def test_state_file() -> None:
    sf = state_file(TMP / "st", "w/1 x")
    assert sf.name == "agents-w_1_x.json", sf
    st = ProcState(sf)
    assert st.load() == {}
    st.add("t_a", os.getpid(), str(TMP / "t_a"))
    st.add("t_b", 999999, str(TMP / "t_b"), repo="/r", persistent=True)
    data = json.loads(sf.read_text())
    assert set(data) == {"t_a", "t_b"}
    a = data["t_a"]
    assert a["pgid"] == os.getpid() and a["task_id"] == "t_a" and a["started_at"].endswith("Z")
    assert a["leader_start"] == proc_start(os.getpid()) and a["leader_start"]
    assert data["t_b"]["repo"] == "/r" and data["t_b"]["persistent"] is True
    st.remove("t_a")
    assert set(st.load()) == {"t_b"}
    st.remove("t_zzz")  # unknown: no-op
    st.remove("t_b")
    assert st.load() == {}
    assert [p.name for p in sf.parent.iterdir()] == [sf.name], "temp file left behind"
    print("state file: add writes pgid/task/start time (+leader start, work dir), remove drops the row; "
          "atomic temp+rename, no temp left")


def test_reap_real_groups() -> None:
    work = TMP / "work"
    work.mkdir()
    st = ProcState(state_file(TMP / "st2", "w"))
    soft = spawn_group("sleep 300 & sleep 300")                    # leader + child, both end on TERM
    hard = spawn_group("trap '' TERM; sleep 300 & sleep 300")      # ignores TERM: needs KILL
    sess = spawn_group("sleep 300")
    for t in ("t_soft", "t_hard", "s_sess"):
        (work / t).mkdir()
        (work / t / "f.txt").write_text("x")
    st.add("t_soft", soft.pid, str(work / "t_soft"))
    st.add("t_hard", hard.pid, str(work / "t_hard"))
    st.add("t_sess", sess.pid, str(work / "s_sess"), persistent=True)
    LOG.clear()
    t0 = time.time()
    out = asyncio.run(reap_leftovers(st, work, log, grace=1.5))
    took = time.time() - t0
    assert out == {"t_soft": "terminated", "t_hard": "killed", "t_sess": "terminated"}, (out, LOG)
    for p in (soft, hard, sess):
        assert not group_alive(p.pid), p.pid
    assert not (work / "t_soft").exists() and not (work / "t_hard").exists(), "task dirs must be removed"
    assert (work / "s_sess").exists(), "session dir is kept for the next step"
    assert st.load() == {}
    text = "\n".join(LOG)
    assert f"pgid {soft.pid} task t_soft: SIGTERM sent" in text and f"pgid {hard.pid} task t_hard" in text
    assert "SIGKILL sent" in text and "ended by SIGKILL" in text and "work dir t_soft removed" in text
    print(f"startup cleanup, real groups: TERM ended 2 groups, KILL ended the TERM-ignoring one after the grace "
          f"({took:.1f}s), task dirs removed, session dir kept, state file cleared")


def test_gone_pgid() -> None:
    st = ProcState(state_file(TMP / "st3", "w"))
    p = spawn_group("exit 0")
    time.sleep(0.3)
    assert not group_alive(p.pid)
    st.add("t_gone", p.pid, str(TMP / "nowhere"))
    st._write(st.load() | {"t_bad": {"pgid": "x"}})
    LOG.clear()
    out = asyncio.run(reap_leftovers(st, TMP, log, grace=1))
    assert out == {"t_gone": "gone", "t_bad": "skipped"}, (out, LOG)
    assert st.load() == {}
    assert any("already gone" in m for m in LOG)
    LOG.clear()
    assert asyncio.run(reap_leftovers(ProcState(TMP / "st3" / "none.json"), TMP, log)) == {} and LOG == []
    print("pgid that no longer exists: logged 'already gone', no error; bad row skipped; no file: nothing to do")


def test_never_own_or_reused() -> None:
    st = ProcState(state_file(TMP / "st4", "w"))
    other = spawn_group("sleep 300")
    st.add("t_own", os.getpgrp(), str(TMP / "x"))
    st.add("t_reused", other.pid, str(TMP / "y"))
    data = st.load()
    data["t_reused"]["leader_start"] = "Thu Jan  1 00:00:00 1970"  # recorded leader was another process
    st._write(data)
    LOG.clear()
    out = asyncio.run(reap_leftovers(st, TMP, log, grace=1))
    assert out == {"t_own": "skipped", "t_reused": "skipped"}, (out, LOG)
    assert group_alive(other.pid), "a reused pgid must not be touched"
    assert any("own group" in m for m in LOG) and any("belongs to another process" in m for m in LOG)
    # own group passed explicitly as well
    st.add("t_own2", other.pid, str(TMP / "z"))
    out = asyncio.run(reap_leftovers(st, TMP, log, grace=1, own_pgid=other.pid))
    assert out == {"t_own2": "skipped"} and group_alive(other.pid)
    os.killpg(other.pid, signal.SIGKILL)
    print("never touched: the worker's own process group, and a pgid whose leader is a different process now")


# ------------------------------------------------------------------ (5) end to end
class Fake(BaseHTTPRequestHandler):
    calls: list = []
    give = False

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        path = self.path.split("?")[0]
        Fake.calls.append((time.time(), path))
        out = {"ok": True}
        if path == "/w/register":
            Fake.give = True  # each (re)started worker gets the task once (the server re-leases it)
            out = {"worker_id": f"{body['host']}:{body['name']}"}
        elif path == "/w/lease":
            if Fake.give:
                Fake.give = False
                out = {"task": {"id": "t_fake", "title": "x", "prompt": "sleep", "adapter": "claude_code",
                                "attempt": 0, "session_key": None, "repo": None, "base_ref": None,
                                "workdir": None, "lease_expires_at": None, "native_session_id": None}}
            else:
                time.sleep(0.5)
                out = {"task": None}
        elif path == "/w/sessions/expire":
            out = {"expired": [], "active": []}
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="tells an ended agent from a zombie by /proc (Linux)")
def test_kill9_end_to_end() -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    d = Path(tempfile.mkdtemp(prefix="w-", dir=TMP))
    pidfile = d / "agent.pid"
    fake = d / "fake-claude"
    fake.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 120\n")
    fake.chmod(0o755)
    work = d / "work"
    work.mkdir()  # a missing work root makes the worker fall back to the real ~/agent-runtime-work
    env = dict(os.environ, AGENT_RUNTIME_ENV_FILE=str(d / "missing.env"),
               AGENT_RUNTIME_SERVER_URL=f"http://127.0.0.1:{srv.server_port}",
               AGENT_RUNTIME_WORKER_TOKEN="dummy", AGENT_RUNTIME_WORKER_NAME="reaptest",
               AGENT_RUNTIME_ADAPTERS="claude_code", AGENT_RUNTIME_CLAUDE_BIN=str(fake),
               AGENT_RUNTIME_WORK_ROOT=str(work), AGENT_RUNTIME_MAX_CONCURRENCY="1")
    env.pop("AGENT_RUNTIME_WORKER_PATH", None)
    env.pop("AGENT_RUNTIME_STATE_DIR", None)

    def start():
        p = subprocess.Popen([sys.executable, str(ROOT / "ar.py"), "worker"], env=env, cwd=d,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        return p

    w1 = start()
    sf = work / ".state" / "agents-reaptest.json"

    def recorded() -> dict:
        try:
            return json.loads(sf.read_text())
        except (FileNotFoundError, ValueError):
            return {}

    # the agent writes its pid first, the worker records the group a moment later
    deadline = time.time() + 90
    while not (pidfile.exists() and pidfile.read_text().strip() and "t_fake" in recorded()) and time.time() < deadline:
        time.sleep(0.2)
    agent = int(pidfile.read_text())
    rows = recorded()
    assert rows["t_fake"]["pgid"] == agent, rows
    assert (work / "t_fake").is_dir()
    w1.kill()  # kill -9 the worker only
    w1.communicate(timeout=10)
    time.sleep(0.5)
    assert alive(agent), "after kill -9 the agent should still be running (orphan) for this test to mean anything"
    pidfile.write_text("")
    t0 = time.time()
    w2 = start()
    while alive(agent) and time.time() - t0 < 90:
        time.sleep(0.1)
    took = time.time() - t0
    assert not alive(agent), "orphaned agent still running after restart"
    while not (pidfile.exists() and pidfile.read_text().strip()) and time.time() - t0 < 180:
        time.sleep(0.2)  # wait for the second lease to start its own agent, then stop gracefully
    w2.send_signal(signal.SIGTERM)
    out, _ = w2.communicate(timeout=40)
    srv.shutdown()
    assert w2.returncode == 0, out[-1500:]
    i_clean = out.index(f"leftover agent pgid {agent} task t_fake: SIGTERM sent")
    assert i_clean < out.index("registered as"), "cleanup must come before register"
    assert f"pgid {agent} task t_fake: ended by SIGTERM" in out, out[-1500:]
    assert "work dir t_fake removed" in out or not (work / "t_fake").exists()
    assert json.loads(sf.read_text()) == {}, "state file must be empty after the graceful stop"
    print(f"kill -9 worker: agent pgid {agent} kept running as an orphan; restarted worker ended it "
          f"({took:.1f}s after start) before registering, removed its task dir, then took tasks again")


if __name__ == "__main__":
    test_state_file()
    test_reap_real_groups()
    test_gone_pgid()
    test_never_own_or_reused()
    test_kill9_end_to_end()
    print("example-change orphan reap test: ok")
