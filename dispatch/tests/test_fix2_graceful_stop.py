"""graceful stop. (A) server POST /w/offline, in-process on a throwaway DB;
(B) a real worker process gets SIGTERM / SIGINT: it ends its agent child and calls /w/offline.

(B) uses a fake server on 127.0.0.1 and a fake `claude` that records its pid and sleeps 120s.
Dummy credentials only; the real env file is not read there. Tokens never printed.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from test_case_48_project_display_name import ADMIN as KEY, runtime  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


# ------------------------------------------------------------------ (A) server
def test_offline_requeues_its_tasks(runtime):  # noqa: F811
    appmod, _ = runtime
    with TestClient(appmod.app) as c:
        def add(name):
            code = c.post("/v1/enroll", headers=KEY).json()["code"]
            tok = c.post("/w/enroll", json={"code": code, "name": name, "host": "h"}).json()["worker_token"]
            r = c.post("/w/register", headers=bearer(tok),
                       json={"name": name, "host": "h", "adapters": ["claude_code"], "max_concurrency": 3})
            return r.json()["worker_id"], tok

        def lease(w):
            return c.post("/w/lease?wait=0", headers=bearer(w[1]), json={"worker_id": w[0]}).json()["task"]

        def wview(wid):
            return next(x for x in c.get("/v1/workers", headers=KEY).json()["workers"] if x["id"] == wid)

        w, other = add("w"), add("other")
        # a session with a finished first step (sessions row on w), then its second step + a plain "any" task
        s1 = c.post("/v1/tasks", headers=KEY, json={"prompt": "1", "session_key": "sk"}).json()
        assert lease(w)["id"] == s1["id"]
        c.post(f"/w/tasks/{s1['id']}/complete", headers=bearer(w[1]),
               json={"worker_id": w[0], "status": "succeeded", "native_session_id": "nat-1"})
        s2 = c.post(f"/v1/tasks/{s1['id']}/messages", headers=KEY, json={"prompt": "2"}).json()
        plain = c.post("/v1/tasks", headers=KEY, json={"prompt": "p"}).json()
        got = {lease(w)["id"], lease(w)["id"]}
        assert got == {s2["id"], plain["id"]}, got
        c.post(f"/w/tasks/{plain['id']}/events", headers=bearer(w[1]),
               json={"worker_id": w[0], "events": [{"kind": "log", "payload": {}}]})  # -> running
        assert c.get(f"/v1/tasks/{plain['id']}", headers=KEY).json()["status"] == "running"

        assert c.post("/w/offline", headers=bearer(other[1]), json={"worker_id": w[0]}).status_code == 401
        assert c.post("/w/offline", headers=bearer(w[1]), json={"worker_id": "h:nope"}).status_code == 401
        r = c.post("/w/offline", headers=bearer(w[1]), json={"worker_id": w[0]})
        assert r.status_code == 200 and sorted(r.json()["tasks_requeued"]) == sorted(got), r.text
        for tid in got:
            t = c.get(f"/v1/tasks/{tid}", headers=KEY).json()
            assert t["status"] == "queued" and t["worker_id"] is None and t["attempt"] == 0, t
            ev = [e for e in appmod.db.all("SELECT kind, payload FROM events WHERE task_id=?", tid)
                  if e["kind"] == "requeued"]
            assert ev and json.loads(ev[-1]["payload"])["reason"] == "WORKER_STOPPING"
        assert c.get(f"/v1/tasks/{plain['id']}", headers=KEY).json()["adapter"] is None  # "any": choice cleared
        v = wview(w[0])
        assert v["status"] == "offline" and v["heartbeat_age_s"] is None and v["token"] == "own", v
        assert appmod.db.one("SELECT worker_id FROM sessions WHERE session_key='sk'")["worker_id"] == w[0]
        assert appmod.db.one("SELECT 1 x FROM worker_tokens WHERE worker_id=? AND revoked_at IS NULL", w[0])
        print("/w/offline: running+leased tasks -> queued (requeued WORKER_STOPPING, no attempt counted, "
              "'any' adapter cleared); worker offline in /v1/workers at once; row, token, session kept")
        print("/w/offline with another worker's token -> 401")

        # a lease poll still open from before the stop: no task, does not bring it back online
        assert lease(w) is None and wview(w[0])["status"] == "offline"
        # back online with the same token: it gets both tasks again (the session step can only go to w)
        assert c.post("/w/heartbeat", headers=bearer(w[1]), json={"worker_id": w[0]}).status_code == 200
        assert wview(w[0])["status"] == "online"
        again = {lease(w)["id"], lease(w)["id"]}
        assert again == got, again
        print("leftover lease poll while offline -> no task; next heartbeat (same token) -> online, "
              "leases its tasks again (session step back on the same worker)")


# ------------------------------------------------------------------ (B) worker process
class Fake(BaseHTTPRequestHandler):
    calls: list = []
    leased = False
    offline_delay = 0.0

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        path = self.path.split("?")[0]
        Fake.calls.append((path, body))
        out = {"ok": True}
        if path == "/w/register":
            out = {"worker_id": f"{body['host']}:{body['name']}"}
        elif path == "/w/lease":
            if not Fake.leased:
                Fake.leased = True
                out = {"task": {"id": "t_fake", "title": "x", "prompt": "sleep", "adapter": "claude_code",
                                "attempt": 0, "session_key": None, "repo": None, "base_ref": None,
                                "workdir": None, "lease_expires_at": None, "native_session_id": None}}
            else:
                time.sleep(0.5)
                out = {"task": None}
        elif path == "/w/sessions/expire":
            out = {"expired": [], "active": []}
        elif path == "/w/offline" and Fake.offline_delay:
            time.sleep(Fake.offline_delay)
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def alive(pid: int) -> bool:
    try:
        st = Path(f"/proc/{pid}/stat").read_text().split()
        return st[2] != "Z"
    except FileNotFoundError:
        return False


def run_worker(d: Path, sig: int, offline_delay: float) -> dict:
    Fake.calls, Fake.leased, Fake.offline_delay = [], False, offline_delay
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    pidfile = d / "agent.pid"
    fake = d / "fake-claude"
    fake.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 120\n")
    fake.chmod(0o755)
    (d / "work").mkdir()  # a missing work root makes the worker fall back to the real ~/agent-runtime-work
    env = dict(os.environ, AGENT_RUNTIME_ENV_FILE=str(d / "missing.env"),
               AGENT_RUNTIME_SERVER_URL=f"http://127.0.0.1:{srv.server_port}",
               AGENT_RUNTIME_WORKER_TOKEN="dummy", AGENT_RUNTIME_WORKER_NAME="sigtest",
               AGENT_RUNTIME_ADAPTERS="claude_code", AGENT_RUNTIME_CLAUDE_BIN=str(fake),
               AGENT_RUNTIME_WORK_ROOT=str(d / "work"), AGENT_RUNTIME_MAX_CONCURRENCY="1")
    env.pop("AGENT_RUNTIME_WORKER_PATH", None)
    p = subprocess.Popen([sys.executable, str(ROOT / "ar.py"), "worker"], env=env, cwd=d,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    deadline = time.time() + 30
    while not (pidfile.exists() and pidfile.read_text().strip()) and time.time() < deadline:
        time.sleep(0.2)
    agent = int(pidfile.read_text())
    assert alive(agent)
    time.sleep(1)
    t0 = time.time()
    p.send_signal(sig)
    out, _ = p.communicate(timeout=40)
    took = time.time() - t0
    srv.shutdown()
    paths = [c[0] for c in Fake.calls]
    after_stop = paths[paths.index("/w/lease"):]
    assert p.returncode == 0, out[-1500:]
    assert not alive(agent), "agent process still running"
    assert "/w/offline" in paths and Fake.calls[paths.index("/w/offline")][1] == {"worker_id": f"{os.uname().nodename}:sigtest"}
    assert not any(x.startswith("/w/tasks/t_fake/complete") for x in after_stop), "task must not be reported"
    return {"exit": p.returncode, "seconds": round(took, 1), "agent_ended": True, "log": out}


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="tells an ended agent from a zombie by /proc (Linux)")
@pytest.mark.parametrize("sig,offline_delay", [(signal.SIGTERM, 0), (signal.SIGINT, 10)], ids=["TERM", "INT-server-hangs"])
def test_signal_ends_the_agent_and_says_goodbye(tmp_path, sig, offline_delay):
    r = run_worker(tmp_path, sig, offline_delay)
    assert "worker stopping, left to the server" in r["log"], r["log"][-1500:]
    if offline_delay:   # the goodbye call hangs: given up after its 5 s timeout, the worker ends anyway
        assert "offline failed" in r["log"], r["log"][-1500:]
        assert r["seconds"] >= 4, r["seconds"]
    else:
        assert "offline -> 200" in r["log"], r["log"][-1500:]
