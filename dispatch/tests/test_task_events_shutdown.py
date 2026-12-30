"""Task-events SSE and graceful shutdown (real throwaway server, loopback only).

  python -m pytest tests/test_task_events_shutdown.py

A real server subprocess (temp DB, 127.0.0.1, dummy key, isolated HOME) is sent SIGTERM:
- no subscriber / worker long-poll / idle and active task-events SSE end well before uvicorn's
  30 s graceful-shutdown timeout;
- a slow task-events client (socket not read, send buffer full) does not hold shutdown for the
  30 s timeout either; its stream ends without a terminal ``end`` event;
- after a restart on the same DB the subscription resumes by event id (``?after=`` and
  ``Last-Event-ID``) without losing or repeating events, without a false ``end``, with the task
  state and attempt unchanged, and auth still enforced; a normally finished task still gets
  ``end``.

Never talks to a real server, worker or port other than this test's own loopback subprocess.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
# uvicorn's timeout_graceful_shutdown is 30 s; the fix must finish far below it.
SHUTDOWN_BUDGET_S = 2.0


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TempServer:
    """One real `ar.py server` subprocess on a temp DB; only this process is ever signalled."""

    def __init__(self, base: Path, key: str = None, port: int = None):
        self.base = base
        self.port = port or free_port()
        self.key = key or ("dummy-key-" + os.urandom(8).hex())
        self.proc = None
        self.client = None
        self._log = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def log_path(self) -> Path:
        return self.base / "server.log"

    def log_text(self) -> str:
        try:
            return self.log_path.read_text(errors="replace")
        except FileNotFoundError:
            return ""

    def start(self, command=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_RUNTIME_")}
        env.update({
            "AGENT_RUNTIME_ENV_FILE": str(self.base / "missing.env"),
            "AGENT_RUNTIME_DB": str(self.base / "runtime.db"),
            "AGENT_RUNTIME_HOST": "127.0.0.1",
            "AGENT_RUNTIME_PORT": str(self.port),
            "AGENT_RUNTIME_API_KEY": self.key,
            "AGENT_RUNTIME_WORK_ROOT": str(self.base / "work"),
            "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS": "1",
            "AGENT_RUNTIME_FETCH_MODELS": "0",
            "AGENT_RUNTIME_REPOS": "",
            "HOME": str(self.base / "home"),
        })
        (self.base / "home").mkdir(parents=True, exist_ok=True)
        (self.base / "work").mkdir(parents=True, exist_ok=True)
        self._log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(command or [sys.executable, str(ROOT / "ar.py"), "server"], cwd=ROOT, env=env,
                                     stdout=self._log, stderr=subprocess.STDOUT)
        self.client = httpx.Client(base_url=self.base_url, timeout=15)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"server exited rc={self.proc.returncode}: {self.log_text()[-800:]}")
            try:
                if httpx.get(self.base_url + "/healthz", timeout=1).status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        raise RuntimeError("server did not become healthy")

    def terminate(self, timeout: float = 12.0):
        """SIGTERM this test's own subprocess. Seconds until exit, or None if still running."""
        assert self.proc is not None and self.proc.poll() is None
        t0 = time.monotonic()
        self.proc.send_signal(signal.SIGTERM)
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        return time.monotonic() - t0

    def close(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        if self.client is not None:
            self.client.close()
            self.client = None
        if self._log is not None:
            self._log.close()
            self._log = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.close()


def bearer(token: str) -> dict:
    return {"Authorization": "Bearer " + token}


def api_headers(server: TempServer) -> dict:
    return bearer(server.key)


def enroll(client: httpx.Client, server: TempServer, name: str = "w"):
    code = client.post("/v1/enroll", headers=api_headers(server), json={}).json()["code"]
    tok = client.post("/w/enroll", json={"code": code, "name": name, "host": "h"}).json()["worker_token"]
    reg = client.post("/w/register", headers=bearer(tok),
                      json={"name": name, "host": "h", "adapters": ["claude_code"], "max_concurrency": 3})
    reg.raise_for_status()
    return reg.json()["worker_id"], tok


def queued_task(client: httpx.Client, server: TempServer) -> str:
    r = client.post("/v1/tasks", headers=api_headers(server), json={"prompt": "hello", "title": "t"})
    r.raise_for_status()
    return r.json()["id"]


def running_task(client: httpx.Client, server: TempServer, name: str = "w"):
    """A task leased and running on a fresh worker, with one stdout event already recorded."""
    tid = queued_task(client, server)
    wid, tok = enroll(client, server, name)
    lease = client.post("/w/lease?wait=0", headers=bearer(tok), json={"worker_id": wid})
    lease.raise_for_status()
    assert lease.json()["task"]["id"] == tid, lease.text
    r = client.post(f"/w/tasks/{tid}/events", headers=bearer(tok),
                    json={"worker_id": wid, "events": [{"kind": "stdout", "payload": {"text": "hi"}}]})
    r.raise_for_status()
    assert client.get(f"/v1/tasks/{tid}", headers=api_headers(server)).json()["status"] == "running"
    return tid, wid, tok


def post_events(client: httpx.Client, tid: str, wid: str, tok: str, texts, batch: int = 10):
    for i in range(0, len(texts), batch):
        events = [{"kind": "stdout", "payload": {"text": t}} for t in texts[i:i + batch]]
        r = client.post(f"/w/tasks/{tid}/events", headers=bearer(tok),
                        json={"worker_id": wid, "events": events})
        r.raise_for_status()


def event_text(event: dict):
    try:
        payload = json.loads(event.get("data") or "{}").get("payload")
    except (ValueError, AttributeError):
        return None
    return payload.get("text") if isinstance(payload, dict) else None


class SSEStream:
    """A task-events SSE reader; collects parsed events (id/event/data) in a thread."""

    def __init__(self, base_url: str, key: str, tid: str, *, params=None, last_event_id=None):
        self.base_url = base_url
        self.key = key
        self.tid = tid
        self.params = params or {}
        self.last_event_id = last_event_id
        self.status = None
        self.error = None
        self.raw_lines = []
        self.events = []
        self.started = threading.Event()
        self.closed = threading.Event()
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def _run(self):
        headers = bearer(self.key)
        if self.last_event_id is not None:
            headers["Last-Event-ID"] = str(self.last_event_id)
        try:
            with httpx.Client(timeout=None) as c:
                with c.stream("GET", f"{self.base_url}/v1/tasks/{self.tid}/events",
                              params=self.params, headers=headers) as r:
                    self.status = r.status_code
                    self.started.set()
                    if r.status_code != 200:
                        body = list(r.iter_lines())
                        with self._changed:
                            self.raw_lines.extend(body)
                            self._changed.notify_all()
                        return
                    cur = {}
                    for line in r.iter_lines():
                        with self._changed:
                            self.raw_lines.append(line)
                            if line == "":
                                if cur:
                                    self.events.append(dict(cur))
                                    cur.clear()
                            elif not line.startswith(":"):
                                k, _, v = line.partition(":")
                                if k in ("id", "event", "data"):
                                    cur[k] = v[1:] if v.startswith(" ") else v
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

    def wait_events(self, n: int, timeout: float = 10.0) -> list:
        deadline = time.monotonic() + timeout
        with self._changed:
            while len(self.events) < n and not self.closed.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._changed.wait(min(left, 0.2))
            return [dict(e) for e in self.events]

    def wait_end(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._changed:
            while not any(e.get("event") == "end" for e in self.events) and not self.closed.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._changed.wait(min(left, 0.2))
            return any(e.get("event") == "end" for e in self.events)

    def wait_until(self, predicate, timeout: float = 10.0) -> list:
        deadline = time.monotonic() + timeout
        with self._changed:
            while not predicate(self.events) and not self.closed.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._changed.wait(min(left, 0.2))
            return [dict(e) for e in self.events]

    def wait_for_text(self, text: str, timeout: float = 10.0) -> list:
        return self.wait_until(lambda evs: any(event_text(e) == text for e in evs), timeout)

    def wait_closed(self, timeout: float = 10.0) -> bool:
        return self.closed.wait(timeout)

    def has_end(self) -> bool:
        with self._lock:
            return any(e.get("event") == "end" for e in self.events)


class LongPoll:
    """A worker's POST /w/lease?wait=25 long poll."""

    def __init__(self, base_url: str, tok: str, wid: str, wait: int = 25):
        self.base_url = base_url
        self.tok = tok
        self.wid = wid
        self.wait = wait
        self.status = None
        self.body = None
        self.error = None
        self.closed = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def _run(self):
        try:
            with httpx.Client(timeout=None) as c:
                r = c.post(f"{self.base_url}/w/lease", params={"wait": self.wait},
                           headers=bearer(self.tok), json={"worker_id": self.wid})
                self.status = r.status_code
                self.body = r.json() if r.status_code == 200 else r.text
        except Exception as e:  # noqa: BLE001
            self.error = f"{type(e).__name__}: {e}"
        finally:
            self.closed.set()


def raw_sse_socket(port: int, key: str, tid: str):
    """An SSE client that sends the request and reads only the response headers, then stops reading."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.settimeout(5)
    s.connect(("127.0.0.1", port))
    req = (f"GET /v1/tasks/{tid}/events HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
           f"Authorization: Bearer {key}\r\nAccept: text/event-stream\r\n\r\n").encode()
    s.sendall(req)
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
    assert b"200 OK" in data.split(b"\r\n", 1)[0], data[:200]
    return s, data


def drain_socket(s: socket.socket, timeout: float = 3.0):
    """Read whatever the server already buffered, until EOF or reset. Returns (bytes, closed)."""
    s.settimeout(timeout)
    out = b""
    try:
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return out, True
            out += chunk
    except socket.timeout:
        return out, False
    except (ConnectionResetError, BrokenPipeError, OSError):
        return out, True


def assert_clean_shutdown(server: TempServer, elapsed, case: str):
    assert elapsed is not None, f"{case}: server did not exit within the test timeout"
    assert elapsed < SHUTDOWN_BUDGET_S, f"{case}: shutdown took {elapsed:.3f}s"
    log = server.log_text()
    assert "timeout graceful shutdown exceeded" not in log, f"{case}: uvicorn timeout in log:\n{log[-800:]}"


def test_shutdown_latency_by_subscriber_kind():
    """No subscriber, worker long-poll, idle SSE and active SSE all end quickly on SIGTERM."""
    timings = {}
    for kind in ("none", "longpoll", "sse_idle", "sse_active"):
        base = Path(tempfile.mkdtemp(prefix=f"ar-sse-shutdown-{kind}-"))
        with TempServer(base) as srv:
            c = srv.client
            streams, poll = [], None
            if kind == "none":
                queued_task(c, srv)
            elif kind == "longpoll":
                running_task(c, srv)
                wid2, tok2 = enroll(c, srv, "w2")
                poll = LongPoll(srv.base_url, tok2, wid2).start()
                time.sleep(0.5)
                assert not poll.closed.is_set(), "long poll returned before shutdown"
            elif kind == "sse_idle":
                tid = queued_task(c, srv)   # non-terminal, no events: the generator sleeps
                stream = SSEStream(srv.base_url, srv.key, tid).start()
                assert stream.wait_started(10) and stream.status == 200, (stream.status, stream.error)
                streams.append(stream)
                time.sleep(0.4)
            elif kind == "sse_active":
                tid, _, _ = running_task(c, srv)
                stream = SSEStream(srv.base_url, srv.key, tid).start()
                assert stream.wait_started(10) and stream.status == 200, (stream.status, stream.error)
                assert stream.wait_for_text("hi", 10), "active SSE got no event before shutdown"
                streams.append(stream)
                time.sleep(0.4)

            elapsed = srv.terminate()
            assert_clean_shutdown(srv, elapsed, kind)
            timings[kind] = round(elapsed, 3)
            for stream in streams:
                assert stream.wait_closed(3), f"{kind}: SSE stayed open after the server exited"
                assert stream.error is None, f"{kind}: SSE error {stream.error}"
                assert not stream.has_end(), f"{kind}: shutdown must not send the terminal end event"
            if poll is not None:
                assert poll.closed.wait(3), "long poll did not return when the server stopped"
                assert poll.status == 200 and poll.body.get("task") is None, (poll.status, poll.body, poll.error)
    print(f"shutdown latency (s): {timings}")


def test_slow_task_events_client_does_not_hold_shutdown():
    """A client that stops reading after the headers must not pin uvicorn's 30 s shutdown timeout."""
    base = Path(tempfile.mkdtemp(prefix="ar-sse-shutdown-slow-"))
    srv = TempServer(base)
    with srv:
        c = srv.client
        tid, wid, tok = running_task(c, srv)
        before = c.get(f"/v1/tasks/{tid}", headers=api_headers(srv)).json()
        sock, head = raw_sse_socket(srv.port, srv.key, tid)
        try:
            # Fill the connection's send buffer with SSE data the client never reads. The
            # generator polls for new events once a second, so wait for it to wake up, fetch
            # these rows and block on the unread socket before asking the server to stop.
            texts = [f"{i}:" + "x" * 8000 for i in range(400)]
            post_events(c, tid, wid, tok, texts)
            time.sleep(1.8)
            elapsed = srv.terminate()
            assert_clean_shutdown(srv, elapsed, "sse_slow")
            tail, closed = drain_socket(sock)
            assert closed, "slow SSE connection stayed open after the server exited"
            assert b"event: end" not in head + tail, "shutdown sent a terminal end to the slow client"
        finally:
            sock.close()
        key = srv.key

    # The same DB, read back through a fresh server: the task state and attempt are untouched,
    # and reconnecting by event id delivers every event that the dropped slow client missed.
    with TempServer(base, key=key) as srv2:
        after = srv2.client.get(f"/v1/tasks/{tid}", headers=api_headers(srv2)).json()
        assert after["status"] == before["status"] == "running", (before, after)
        assert after["attempt"] == before["attempt"], (before, after)
        assert after["worker_id"] == before["worker_id"], (before, after)
        resumed = SSEStream(srv2.base_url, key, tid, params={"after": 0}).start()
        assert resumed.wait_started(10) and resumed.status == 200, (resumed.status, resumed.error)

        def slow_texts(events):
            out = {}
            for e in events:
                text = event_text(e)
                if isinstance(text, str) and text.endswith(":x" + "x" * 7999):
                    index, _, _ = text.partition(":")
                    if index.isdigit():
                        out[int(index)] = e["id"]
            return out

        events = resumed.wait_until(lambda evs: len(slow_texts(evs)) == 400, 30)
        got = slow_texts(events)
        assert set(got) == set(range(400)), (len(got), sorted(set(range(400)) - set(got))[:5])
        ids = [int(e["id"]) for e in events]
        assert ids == sorted(set(ids)), "resumed stream repeated or reordered events"
        assert not resumed.has_end(), "a running task must not get end after resume"
    print(f"sse_slow shutdown: {elapsed:.3f}s (budget {SHUTDOWN_BUDGET_S}s)")


def test_resume_after_shutdown_and_normal_terminal_end():
    """Shutdown ends the resumable stream without end; reconnect by event id loses nothing."""
    base = Path(tempfile.mkdtemp(prefix="ar-sse-shutdown-resume-"))
    srv = TempServer(base)
    with srv:
        c = srv.client
        tid, wid, tok = running_task(c, srv)
        post_events(c, tid, wid, tok, ["a", "b", "c"])
        stream = SSEStream(srv.base_url, srv.key, tid).start()
        assert stream.wait_started(10) and stream.status == 200, (stream.status, stream.error)
        seen = stream.wait_for_text("c", 10)   # queued / leased / hi / a / b / c all delivered
        assert [event_text(e) for e in seen] == [None, None, "hi", "a", "b", "c"], seen
        last_id = int(seen[-1]["id"])
        before = c.get(f"/v1/tasks/{tid}", headers=api_headers(srv)).json()
        elapsed = srv.terminate()
        assert_clean_shutdown(srv, elapsed, "resume")
        assert stream.wait_closed(3), "SSE stayed open after shutdown"
        assert stream.error is None and not stream.has_end(), (stream.error, stream.events)
        key = srv.key

    # Restart on the same DB (new loopback port, same dummy key).
    srv2 = TempServer(base, key=key)
    with srv2:
        c = srv2.client
        # Auth is unchanged: no credential and a wrong credential are still rejected.
        assert c.get(f"/v1/tasks/{tid}/events").status_code == 401
        assert c.get(f"/v1/tasks/{tid}/events", headers=bearer("wrong-key")).status_code == 401
        after_restart = c.get(f"/v1/tasks/{tid}", headers=api_headers(srv2)).json()
        assert after_restart["status"] == before["status"] == "running", after_restart
        assert after_restart["attempt"] == before["attempt"], (before, after_restart)
        assert after_restart["worker_id"] == before["worker_id"], (before, after_restart)

        # New events arrive after the restart; the worker keeps reporting them.
        post_events(c, tid, wid, tok, ["d", "e"])

        # Resume with ?after=<last id>: only the events after it, no repeat, no false end.
        resumed = SSEStream(srv2.base_url, srv2.key, tid, params={"after": last_id}).start()
        assert resumed.wait_started(10) and resumed.status == 200, (resumed.status, resumed.error)
        got = resumed.wait_events(2, 10)
        assert [event_text(e) for e in got] == ["d", "e"], got
        assert all(int(e["id"]) > last_id for e in got), got
        assert not resumed.has_end(), "an open running task must not get end"
        # Resume with Last-Event-ID (header) instead of ?after=: same events, no duplicates.
        resumed2 = SSEStream(srv2.base_url, srv2.key, tid, last_event_id=last_id).start()
        assert resumed2.wait_started(10) and resumed2.status == 200, (resumed2.status, resumed2.error)
        got2 = resumed2.wait_events(2, 10)
        assert [event_text(e) for e in got2] == ["d", "e"], got2
        assert [e["id"] for e in got2] == [e["id"] for e in got], (got, got2)

        # A normal terminal state still ends with the end event.
        done = c.post(f"/w/tasks/{tid}/complete", headers=bearer(tok),
                      json={"worker_id": wid, "status": "succeeded", "result": {"ok": True}})
        done.raise_for_status()
        final = c.get(f"/v1/tasks/{tid}", headers=api_headers(srv2)).json()
        assert final["status"] == "succeeded" and final["attempt"] == before["attempt"], final
        assert resumed.wait_end(10), ("normal terminal end not sent", resumed.events)
        assert resumed.wait_closed(3)
        resumed2.wait_closed(10)
        # And a fresh subscription on a terminal task ends with end immediately.
        fresh = SSEStream(srv2.base_url, srv2.key, tid, params={"after": 0}).start()
        assert fresh.wait_started(10) and fresh.status == 200
        assert fresh.wait_closed(10) and fresh.has_end(), fresh.events
        assert not fresh.error, fresh.error


if __name__ == "__main__":
    for fn in (test_shutdown_latency_by_subscriber_kind,
               test_slow_task_events_client_does_not_hold_shutdown,
               test_resume_after_shutdown_and_normal_terminal_end):
        fn()
        print(f"{fn.__name__}: ok")
