"""Compatible SDK streams and long waits must not pin Uvicorn's 30 s graceful shutdown.

  python -m pytest tests/test_compat_shutdown.py

Real throwaway `ar.py server` subprocesses only (temp DB, loopback, dummy key, isolated
HOME). A client that stopped reading an SDK stream, a normal SDK stream on a running task,
and non-stream requests waiting for a task all used to keep the process alive until
`timeout_graceful_shutdown=30` cancelled them. Shutdown must now be quick, must not invent
a terminal completion, and must leave the task, its events and auth untouched.
"""
import json
import re
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_task_events_shutdown import (  # noqa: E402
    SHUTDOWN_BUDGET_S, SSEStream, TempServer, api_headers, assert_clean_shutdown,
    bearer, drain_socket, enroll, event_text,
)


def client_key(srv: TempServer) -> str:
    r = srv.client.post("/v1/clients", headers=api_headers(srv),
                        json={"name": "synthetic-sdk", "kind": "submitter", "client": "program"})
    r.raise_for_status()
    return r.json()["key"]


def latest_task(srv: TempServer) -> str:
    rows = srv.client.get("/v1/tasks", headers=api_headers(srv)).json()["tasks"]
    assert rows, "no task was created"
    return rows[0]["id"]


class Pending:
    """A background streaming HTTP request that records bytes as they arrive."""

    def __init__(self, base_url: str, path: str, headers: dict, body: dict):
        self.url = base_url + path
        self.headers = headers
        self.body = body
        self.status = None
        self.error = None
        self.raw = bytearray()
        self.started = threading.Event()
        self.closed = threading.Event()
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def _run(self):
        try:
            with httpx.Client(timeout=None) as c:
                with c.stream("POST", self.url, headers=self.headers, json=self.body) as r:
                    self.status = r.status_code
                    self.started.set()
                    for chunk in r.iter_bytes():
                        with self._changed:
                            self.raw.extend(chunk)
                            self._changed.notify_all()
        except Exception as e:  # noqa: BLE001 - reported by the assertions
            self.error = f"{type(e).__name__}: {e}"
        finally:
            self.started.set()
            with self._changed:
                self.closed.set()
                self._changed.notify_all()

    def wait_started(self, timeout: float = 10.0) -> bool:
        return self.started.wait(timeout)

    def wait_closed(self, timeout: float = 10.0) -> bool:
        return self.closed.wait(timeout)

    def text(self) -> str:
        with self._lock:
            return bytes(self.raw).decode("utf-8", errors="replace")

    def wait_contains(self, needle: str, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._changed:
            while needle not in self.raw.decode("utf-8", errors="replace") and not self.closed.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._changed.wait(min(left, 0.2))
            return needle in self.raw.decode("utf-8", errors="replace")


def assert_stop_timing(server: TempServer) -> dict:
    """The single content-free shutdown timing line is present and numeric."""
    lines = [line for line in server.log_text().splitlines() if line.startswith("stop_timing ")]
    assert len(lines) == 1, server.log_text()[-1200:]
    match = re.fullmatch(r"stop_timing wait=([0-9.]+) lifespan=([0-9.]+) total=([0-9.]+) tasks=([0-9]+)", lines[0])
    assert match, lines[0]
    return dict(zip(("wait", "lifespan", "total"), (float(match.group(i)) for i in (1, 2, 3))),
                tasks=int(match.group(4)))


def raw_compat_socket(port: int, key: str, body: dict):
    """POST an SDK stream request and read only the response headers, never the body."""
    payload = json.dumps(body).encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.settimeout(5)
    s.connect(("127.0.0.1", port))
    req = (f"POST /v1/anthropic/v1/messages HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
           f"Authorization: Bearer {key}\r\nIdempotency-Key: slow-compat\r\n"
           f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n").encode()
    s.sendall(req + payload)
    s.settimeout(0.2)
    data = b""
    deadline = time.monotonic() + 5
    while b"\r\n\r\n" not in data and time.monotonic() < deadline:
        try:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        except socket.timeout:
            pass
    assert b"200 OK" in data.split(b"\r\n", 1)[0], data[:300]
    return s, data


def anthropic_body(stream: bool) -> dict:
    return {"model": "claude-test", "max_tokens": 1, "system": "synthetic",
            "messages": [{"role": "user", "content": "compat shutdown probe"}], "stream": stream}


def test_compat_stream_shutdown_preserves_running_task_and_resumes_by_id():
    """An active SDK stream ends promptly on SIGTERM without a false terminal event."""
    base = Path(tempfile.mkdtemp(prefix="ar-compat-stream-"))
    srv = TempServer(base)
    with srv:
        c = srv.client
        wid, tok = enroll(c, srv, "w-compat")
        key = client_key(srv)
        stream = Pending(srv.base_url, "/v1/anthropic/v1/messages", {"x-api-key": key},
                         anthropic_body(True)).start()
        assert stream.wait_started(10) and stream.status == 200, (stream.status, stream.error)
        tid = latest_task(srv)
        lease = c.post("/w/lease?wait=0", headers=bearer(tok), json={"worker_id": wid})
        lease.raise_for_status()
        assert lease.json()["task"]["id"] == tid, lease.text
        r = c.post(f"/w/tasks/{tid}/events", headers=bearer(tok), json={"worker_id": wid, "events": [
            {"kind": "stdout", "payload": {"type": "assistant",
             "message": {"content": [{"type": "text", "text": "partial-output"}]}}}]})
        r.raise_for_status()
        assert stream.wait_contains("partial-output", 10), stream.text()
        before = c.get(f"/v1/tasks/{tid}", headers=api_headers(srv)).json()
        assert before["status"] == "running"
        elapsed = srv.terminate()
        assert_clean_shutdown(srv, elapsed, "compat_stream")
        assert stream.wait_closed(3), "SDK stream stayed open after the server exited"
        assert stream.error is None, stream.error
        text = stream.text()
        assert "event: message_stop" not in text, "shutdown must not fake a completed message"
        assert "event: error" not in text, "shutdown is not a stream error"
        timing = assert_stop_timing(srv)
        assert timing["total"] < SHUTDOWN_BUDGET_S
        assert tid not in srv.log_text() and key not in srv.log_text()
        srv_key = srv.key

    with TempServer(base, key=srv_key) as srv2:
        c = srv2.client
        # Auth still enforced on the compat API after restart.
        assert c.get(f"/v1/anthropic/v1/messages/msg_{tid}").status_code == 401
        assert c.get(f"/v1/anthropic/v1/messages/msg_{tid}", headers={"x-api-key": "wrong-key"}).status_code == 401
        after = c.get(f"/v1/tasks/{tid}", headers=api_headers(srv2)).json()
        assert after["status"] == before["status"] == "running"
        assert after["attempt"] == before["attempt"] and after["worker_id"] == before["worker_id"]
        # Retrieve by message id (GET, not the POST stream): task still in progress.
        got = c.get(f"/v1/anthropic/v1/messages/msg_{tid}", headers={"x-api-key": key})
        assert got.status_code == 200, got.text
        assert got.json()["stop_reason"] is None and got.json()["metadata"]["status"] == "in_progress"
        # The task can still finish normally, and the completed result is readable by id.
        done = c.post(f"/w/tasks/{tid}/complete", headers=bearer(tok),
                      json={"worker_id": wid, "status": "succeeded", "result": {"final_text": "final-output"}})
        done.raise_for_status()
        got = c.get(f"/v1/anthropic/v1/messages/msg_{tid}", headers={"x-api-key": key}).json()
        assert got["stop_reason"] == "end_turn" and got["content"][0]["text"] == "final-output"


def test_slow_compat_stream_client_does_not_hold_shutdown():
    """A client that stops reading an SDK stream is aborted after a short grace; events survive."""
    base = Path(tempfile.mkdtemp(prefix="ar-compat-slow-"))
    srv = TempServer(base)
    with srv:
        c = srv.client
        wid, tok = enroll(c, srv, "w-slow")
        key = client_key(srv)
        sock, head = raw_compat_socket(srv.port, key, anthropic_body(True))
        try:
            tid = latest_task(srv)
            lease = c.post("/w/lease?wait=0", headers=bearer(tok), json={"worker_id": wid})
            lease.raise_for_status()
            assert lease.json()["task"]["id"] == tid, lease.text
            texts = [f"{i}:" + "x" * 8000 for i in range(400)]
            for i in range(0, len(texts), 10):
                events = [{"kind": "stdout", "payload": {"type": "assistant", "text": t,
                           "message": {"content": [{"type": "text", "text": t}]}}} for t in texts[i:i + 10]]
                r = c.post(f"/w/tasks/{tid}/events", headers=bearer(tok),
                           json={"worker_id": wid, "events": events})
                r.raise_for_status()
            fetch = c.get(f"/v1/tasks/{tid}", headers=api_headers(srv)).json()
            assert fetch["status"] == "running", fetch
            time.sleep(1.8)
            elapsed = srv.terminate()
            assert_clean_shutdown(srv, elapsed, "compat_slow")
            tail, closed = drain_socket(sock)
            assert closed, "slow SDK stream stayed open after the server exited"
            assert b"message_stop" not in head + tail, "shutdown sent a terminal message_stop"
            assert_stop_timing(srv)
        finally:
            sock.close()
        srv_key = srv.key

    with TempServer(base, key=srv_key) as srv2:
        c = srv2.client
        after = c.get(f"/v1/tasks/{tid}", headers=api_headers(srv2)).json()
        assert after["status"] == fetch["status"] == "running"
        assert after["attempt"] == fetch["attempt"] and after["worker_id"] == fetch["worker_id"]
        resumed = SSEStream(srv2.base_url, srv_key, tid, params={"after": 0}).start()
        assert resumed.wait_started(10) and resumed.status == 200, (resumed.status, resumed.error)
        seen = resumed.wait_until(lambda evs: sum(1 for e in evs if isinstance(event_text(e), str)
                                                  and event_text(e).endswith(":x" + "x" * 7999)) == 400, 30)
        got = {int(event_text(e).partition(":")[0]) for e in seen
               if isinstance(event_text(e), str) and event_text(e).endswith(":x" + "x" * 7999)}
        assert got == set(range(400)), (len(got), sorted(set(range(400)) - got)[:5])
        assert not resumed.has_end()


def test_compat_nonstream_long_wait_returns_on_shutdown():
    """Non-stream SDK calls waiting up to WAIT=600 return an in-progress view, never hang exit."""
    base = Path(tempfile.mkdtemp(prefix="ar-compat-wait-"))
    srv = TempServer(base)
    with srv:
        c = srv.client
        enroll(c, srv, "w-wait")
        key = client_key(srv)
        waits = [
            ("messages", Pending(srv.base_url, "/v1/anthropic/v1/messages", {"x-api-key": key},
                                 anthropic_body(False)).start()),
            ("responses", Pending(srv.base_url, "/v1/openai/responses", bearer(key),
                                  {"model": "claude-code", "input": "wait-probe", "stream": False}).start()),
            ("chat", Pending(srv.base_url, "/v1/openai/chat/completions", bearer(key),
                             {"model": "claude-code", "messages": [{"role": "user", "content": "wait-probe"}]}).start()),
        ]
        deadline = time.monotonic() + 10
        rows = []
        while time.monotonic() < deadline:
            rows = c.get("/v1/tasks", headers=api_headers(srv)).json()["tasks"]
            if len(rows) >= 3:
                break
            time.sleep(0.1)
        assert {r["status"] for r in rows[:3]} == {"queued"}, rows[:3]
        for _, p in waits:
            assert not p.closed.is_set(), "non-stream response returned before shutdown"
        elapsed = srv.terminate()
        assert_clean_shutdown(srv, elapsed, "compat_nonstream")
        for name, p in waits:
            assert p.wait_closed(5), f"{name}: request stayed open after the server exited"
            assert p.error is None, f"{name}: {p.error}"
            assert p.status == 200, f"{name}: status {p.status}"
        payloads = {name: json.loads(p.text()) for name, p in waits}
        msg = payloads["messages"]
        assert msg["stop_reason"] is None and msg["metadata"]["status"] == "in_progress"
        resp = payloads["responses"]
        assert resp["status"] == "in_progress" and resp["metadata"]["task_id"]
        chat = payloads["chat"]
        assert chat["choices"][0]["finish_reason"] is None and chat["metadata"]["task_id"]
        timing = assert_stop_timing(srv)
        assert timing["total"] < SHUTDOWN_BUDGET_S
        srv_key = srv.key

    with TempServer(base, key=srv_key) as srv2:
        c = srv2.client
        rows = c.get("/v1/tasks", headers=api_headers(srv2)).json()["tasks"]
        assert len(rows) >= 3 and all(r["status"] == "queued" for r in rows[:3]), rows[:3]
        # Auth is still enforced for every compat family.
        for path, headers, body in [
            ("/v1/anthropic/v1/messages", {}, anthropic_body(False)),
            ("/v1/openai/responses", {}, {"model": "claude-code", "input": "x"}),
            ("/v1/openai/chat/completions", {}, {"model": "claude-code",
                                                 "messages": [{"role": "user", "content": "x"}]}),
        ]:
            assert c.post(path, headers=headers, json=body).status_code == 401


if __name__ == "__main__":
    for fn in (test_compat_stream_shutdown_preserves_running_task_and_resumes_by_id,
               test_slow_compat_stream_client_does_not_hold_shutdown,
               test_compat_nonstream_long_wait_returns_on_shutdown):
        fn()
        print(f"{fn.__name__}: ok")
