"""an earlier change part 2: every outbound request of worker, ar.py and install-worker.sh carries
User-Agent agent-runtime/<VERSION>.

  .venv/bin/python tests/test_fix1_user_agent.py
A fake server on 127.0.0.1 records each request. Dummy credentials only; the real env file is not
read (AGENT_RUNTIME_ENV_FILE points to a missing file). The installer is run up to enrollment, which
the fake server refuses, so it stops before writing anything.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ar-ua-"))
os.environ["AGENT_RUNTIME_ENV_FILE"] = str(TMP / "missing.env")
sys.path.insert(0, str(ROOT))

from common.version import USER_AGENT, VERSION  # noqa: E402

SEEN: list[tuple[str, str, str]] = []  # (method, path, user-agent)


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self):
        SEEN.append((self.command, self.path, self.headers.get("User-Agent", "")))
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        status, body = 200, {}
        if self.path == "/w/register":
            body = {"worker_id": "h:ua"}
        elif self.path == "/w/enroll":
            status, body = 403, {"error_code": "ENROLL_CODE_INVALID"}
        elif self.path.startswith("/v1/workers"):
            body = {"workers": []}
        elif self.path == "/w/deregister":
            body = {"ok": True}
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = reply


def main() -> None:
    assert USER_AGENT == f"agent-runtime/{VERSION}" and VERSION
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    env = dict(os.environ, AGENT_RUNTIME_SERVER_URL=url, AGENT_RUNTIME_WORKER_TOKEN="dummy-token",
               AGENT_RUNTIME_API_KEY="dummy-key", AGENT_RUNTIME_WORKER_NAME="ua")

    # worker (in-process): register, heartbeat through its own client
    os.environ.update({k: env[k] for k in ("AGENT_RUNTIME_SERVER_URL", "AGENT_RUNTIME_WORKER_TOKEN",
                                           "AGENT_RUNTIME_WORKER_NAME")})
    from worker.main import Worker

    async def run_worker():
        w = Worker()
        await w.register()
        await w.post("/w/heartbeat", {"worker_id": w.worker_id})
        await w.http.aclose()
    asyncio.run(run_worker())
    n_worker = len(SEEN)

    # ar.py: worker-check, deregister, an API-key command
    for args in (["worker-check"], ["deregister"], ["workers"]):
        p = subprocess.run([sys.executable, str(ROOT / "ar.py"), *args], env=env, cwd=ROOT,
                           capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, (args, p.stdout[-500:], p.stderr[-500:])
    n_ar = len(SEEN) - n_worker

    # install-worker.sh: enrollment (Python, no curl); refused by the fake server -> exits before writing
    env_file = TMP / "ua.env"
    p = subprocess.run(["bash", str(ROOT / "deploy" / "install-worker.sh"), "--server", url, "--name", "uatest",
                        "--env-file", str(env_file), "--enroll", "enr_dummy"], env=env, cwd=TMP,
                       capture_output=True, text=True, timeout=120)
    assert p.returncode != 0 and "unknown enrollment code" in p.stderr, (p.stdout[-500:], p.stderr[-500:])
    assert not env_file.exists()
    code_lines = [ln.split("#", 1)[0] for ln in (ROOT / "deploy" / "install-worker.sh").read_text().splitlines()]
    assert not any("curl" in ln for ln in code_lines), "install-worker.sh must not call curl"
    srv.shutdown()

    paths = [f"{m} {pa.split('?')[0]}" for m, pa, _ in SEEN]
    bad = [(m, pa, ua) for m, pa, ua in SEEN if ua != USER_AGENT]
    assert not bad, bad
    assert "POST /w/enroll" in paths and n_worker >= 2 and n_ar >= 3, paths
    print(f"User-Agent {USER_AGENT!r} on all {len(SEEN)} requests: {paths}")
    print(f"worker {n_worker}, ar.py {n_ar}, install-worker.sh enrollment 1 (python urllib, no curl in the script)")
    print("example-change user-agent test: ok")


if __name__ == "__main__":
    main()
