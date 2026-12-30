"""Inherited loopback listener. No host units, credentials or public connections."""
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time

import pytest

from server import activation
from test_task_events_shutdown import ROOT, SHUTDOWN_BUDGET_S


@pytest.mark.parametrize("names,expected", [
    ("agent-runtime-relay.socket", (None, 3)),
    ("runtime-http", (3, None)),
    ("runtime-http:agent-runtime-relay.socket", (3, 4)),
    ("agent-runtime-relay.socket:runtime-http", (4, 3)),
    ("runtime-http:unknown", (None, None)),
])
def test_socket_order(monkeypatch, names, expected):
    monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
    monkeypatch.setenv("LISTEN_FDS", str(1 + names.count(":")))
    monkeypatch.setenv("LISTEN_FDNAMES", names)
    assert activation.descriptors() == expected
    monkeypatch.setenv("LISTEN_PID", "0")
    monkeypatch.setenv("AGENT_RUNTIME_HTTP_ACTIVATION", "1")
    with pytest.raises(RuntimeError, match="missing"):
        activation.listener("127.0.0.1", 8787)


def test_wrong_port_is_not_accepted(monkeypatch):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        monkeypatch.setattr(activation, "descriptors", lambda: (os.dup(listener.fileno()), None))
        with pytest.raises(RuntimeError, match="invalid"):
            activation.listener("127.0.0.1", 0)


@pytest.mark.skipif(os.name != "posix", reason="systemd passes Unix file descriptors")
def test_connection_in_stop_window_reaches_new_server(tmp_path):
    entry = """
import os, sys
def offline(name, args):
    if name in ("socket.connect", "socket.getaddrinfo"):
        raise OSError("no outgoing network in activation test")
sys.addaudithook(offline)
os.dup2(int(sys.argv[1]), 3)
os.environ.update(LISTEN_PID=str(os.getpid()), LISTEN_FDS="1", LISTEN_FDNAMES="runtime-http")
from server.app import main
main()
"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_RUNTIME_")}
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        host, port = listener.getsockname()
        env.update(HOME=str(tmp_path), AGENT_RUNTIME_ENV_FILE=str(tmp_path / "none"),
                   AGENT_RUNTIME_DB=str(tmp_path / "runtime.db"), AGENT_RUNTIME_HTTP_ACTIVATION="1",
                   AGENT_RUNTIME_HOST=host, AGENT_RUNTIME_PORT=str(port), AGENT_RUNTIME_FETCH_MODELS="0")
        durations = []
        for _ in range(2):
            # HTTP request is already queued *before* the next process exists.
            request = http.client.HTTPConnection(host, port, timeout=45)
            request.request("GET", "/healthz")
            fd = listener.fileno()
            p = subprocess.Popen([sys.executable, "-c", entry, str(fd)], cwd=ROOT, env=env,
                                 pass_fds=(fd,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                r = request.getresponse()
                assert r.status == 200 and json.loads(r.read()) == {"ok": True}
                before = time.monotonic()
                p.send_signal(signal.SIGTERM)
                p.wait(timeout=10)
                durations.append(time.monotonic()-before)
                assert durations[-1] < SHUTDOWN_BUDGET_S
            finally:
                request.close()
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=10)
        print("queued requests served on both starts, stop times", durations)
