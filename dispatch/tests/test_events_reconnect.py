"""Release interruption in the CLI SSE reader, including a split frame."""
import io

import pytest

import ar


def test_resume_from_last_complete_frame(monkeypatch, capsys):
    responses = iter([
        io.BytesIO(b"id: 4\nevent: started\n\nid: 5\nevent: p"),
        ar.Reply(502, b""),
        ConnectionResetError(),
        io.BytesIO(b": ping\r\n\r\nid: 4\nevent: started\n\nid: 5\nevent: progress\n\n"),
        io.BytesIO(b"event: end\ndata: {}\n\n"),
    ])
    cursors = []

    class Client:
        def request(self, method, path, *, params, timeout, stream):
            assert method == "GET" and stream
            cursors.append(params["after"])
            response = next(responses)
            if isinstance(response, Exception):
                raise response
            return response

    monkeypatch.setattr(ar.time, "sleep", lambda _: None)
    assert ar.cmd_events(Client(), "t0", 3) == 2
    assert cursors == [3, 4, 4, 4, 5]
    out = capsys.readouterr().out
    assert out.count("started") == out.count("progress") == 1


def test_auth_errors_are_not_retried(monkeypatch):
    client = ar.Http("http://127.0.0.1", "")
    monkeypatch.setattr(ar, "http", lambda *args: ar.Reply(403, b"denied"))
    with pytest.raises(SystemExit):
        ar.cmd_events(client, "t0", 0)
