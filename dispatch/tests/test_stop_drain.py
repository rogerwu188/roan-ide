"""A stop (every release has one) is not held up by requests that never finish.

A real server subprocess on a temp DB, loopback only. One upload stays half sent: the server used to wait
Uvicorn's full 30 s for it. Now the connection is closed after STOP_DRAIN_S and committed data is there."""
import re
import signal
import socket
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_task_events_shutdown import TempServer, assert_clean_shutdown, bearer, enroll  # noqa: E402


def test_shutdown_after_overlapping_live_poll_expires(tmp_path):
    """An older generation's normal timeout must not strand the next idle heartbeat."""
    with ThreadPoolExecutor(max_workers=2) as pool, TempServer(tmp_path) as srv:
        wid, token = enroll(srv.client, srv)

        def poll():
            return srv.client.post("/w/live", headers=bearer(token), timeout=40,
                                   json={"worker_id": wid, "wait": True})

        first = pool.submit(poll)
        time.sleep(8)  # Leave more than the full drain budget on the second poll.
        second = pool.submit(poll)
        expired = first.result(timeout=30)
        assert expired.status_code == 200 and expired.json()["held"] >= 24.9
        assert not second.done()

        elapsed = srv.terminate()
        assert_clean_shutdown(srv, elapsed, "overlapping live polls")
        reply = second.result(timeout=3)
        assert reply.status_code == 200
        data = reply.json()
        assert data["live_tasks"] == {} and data["watched"] == []
        assert 0 < data["held"] < 25
        assert "stop_closed " not in srv.log_text()


def request(srv, head, body=b"", length=None):
    s = socket.create_connection(("127.0.0.1", srv.port), 10)
    s.sendall(f"{head} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {srv.key}\r\nContent-Type: application/json"
              f"\r\nContent-Length: {len(body) if length is None else length}\r\n\r\n".encode() + body)
    return s


def test_unfinished_request_is_closed_and_commits_stay(tmp_path):
    srv = TempServer(tmp_path)
    srv.start()
    held = []
    try:
        for i in range(3):
            assert srv.client.post("/v1/tasks", headers={"Authorization": "Bearer " + srv.key},
                                   json={"prompt": f"committed {i}"}).status_code == 201
        held.append(request(srv, "POST /v1/tasks", b'{"prompt":', 5000))
        held.append(request(srv, "GET /healthz"))          # an idle connection
        assert b"200" in held[1].recv(100)
        time.sleep(0.3)
        started = time.monotonic()
        srv.proc.send_signal(signal.SIGTERM)
        srv.proc.wait(20)
        took = time.monotonic() - started
    finally:
        for s in held:
            s.close()
        if srv.proc.poll() is None:
            srv.proc.kill()
            srv.proc.wait()
    log = srv.log_text()
    assert 4.5 < took < 9, (took, log[-600:])
    closed = re.search(r"stop_closed connections=1 POST:/v1/tasks\*1 tasks=\d+ elapsed=([0-9.]+)", log)
    assert closed and 4.9 <= float(closed[1]) < 5.5
    assert re.search(r"stop_timing wait=\d", log) and srv.key not in log
    with closing(sqlite3.connect(tmp_path / "runtime.db")) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT count(*) FROM tasks WHERE prompt LIKE 'committed %'").fetchone() == (3,)


def test_open_requests_names_no_ids():
    from types import SimpleNamespace as N

    from server import app
    conns = [N(scope={"method": "GET", "path": "/v1/tasks/t_secret/events"}), N(scope={"method": "GET", "path": "/v1/tasks/x"}),
             N(scope={"method": "GET", "path": "/install/enr_secret"}), N(scope=None)]
    assert app.open_requests(conns) == "-:_*1,GET:/install*1,GET:/v1/tasks*2".replace("-:_", "-:?")
    assert app.open_requests([]) == "-"
    assert app.open_requests([N(scope={"method": "GET", "path": "/v1/accidental-secret/123"}),
                              N(scope={"method": "secret", "path": "/secret"})]) == "-:?*1,GET:/v1*1"


def test_endless_model_streams_flush_usage_and_end_before_force_close(tmp_path):
    import json
    from contextlib import ExitStack

    import endless_model as model

    # Install the test-only provider in the child, before starting the real Uvicorn server.
    boot = ("import sys; sys.path.insert(0,'tests'); import endless_model; endless_model.install(); "
            "from server import app; app.main()")
    srv = TempServer(tmp_path)
    try:
        srv.start(command=[sys.executable, "-c", boot])
        with ExitStack() as stack:
            streams = []
            for path in (model.PATH, "/openai/v1/chat/completions"):
                response = stack.enter_context(srv.client.stream(
                    "POST", path, headers={"Authorization": "Bearer " + srv.key},
                    json=dict(model=model.MODEL if path == model.PATH else "auto", stream=True,
                              messages=[dict(role="user", content="local")])))
                assert response.status_code == 200
                lines = response.iter_lines()
                assert any("started" in line for line in lines)
                streams.append((path, lines))
            took = srv.terminate()
            print(f"endless model streams stop={took}s")
            assert took is not None and took < 2
            error = {"type": "api_error", "code": "server_shutting_down",
                     "message": "Server shutting down. Try again."}
            for path, lines in streams:
                end = "\n".join(lines)  # clean HTTP EOF even though the provider never gave us one
                assert "[DONE]" not in end and "message_stop" not in end
                frame = re.fullmatch(r"\nevent: error\ndata: (.+)\n", end)
                assert frame, (path, end)
                expected = {"type": "error", "error": error} if path == model.PATH else {"error": error}
                assert json.loads(frame[1]) == expected
    finally:
        srv.close()
    log = srv.log_text()
    assert "stop_closed " not in log and "timeout graceful shutdown" not in log
    assert "Traceback" not in log and re.search(r"stop_timing .* tasks=0", log)
    with closing(sqlite3.connect(tmp_path / "runtime.db")) as db:
        assert db.execute("SELECT tokens FROM project_tokens").fetchall() == [(39,)]
        assert db.execute("SELECT count(*) FROM gateway_requests").fetchone() == (1,)
        assert db.execute("SELECT state,COUNT(*) FROM channel_requests GROUP BY state").fetchall() == [("done", 2)]
        assert db.execute("SELECT count(*) FROM gateway_cooldown").fetchone() == (0,)
        assert db.execute("SELECT status,error,input_tokens,output_tokens,usd>0 FROM openai_requests").fetchall() == [
            (503, "server_shutting_down", 31, 8, 1)]
        assert db.execute("SELECT count(*) FROM openai_usage_daily").fetchone() == (0,)
