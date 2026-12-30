"""session tickets over MCP (check_inbox / ack_ticket / done_ticket / list_sessions / list_tasks, all the
REST operations op_*), the inbox check as the session's heartbeat, the four session states, and the 会话 card
in /admin.

  .venv/bin/python tests/test_case_1_sessions.py

In-process only (FastAPI TestClient), throwaway DB.
"""
import hashlib
import json
import sys
from pathlib import Path
from page_source import chinese

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from server import app as appmod  # noqa: E402

API_KEY = "local-std-server"
KEY = {"Authorization": "Bearer " + API_KEY}


@pytest.fixture
def std_server(tmp_path, monkeypatch):
    """Set up before TestClient starts the lifespan, restore the previous DB afterwards."""
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", API_KEY)
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    monkeypatch.setattr(appmod, "db", None)
    try:
        yield tmp_path
    finally:
        if appmod.db is not None:
            appmod.db.conn.close()


MCP_H = KEY | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream",
               "Content-Type": "application/json"}
SESSION_TOOLS = {"check_inbox", "ack_ticket", "done_ticket", "list_sessions", "list_tasks"}


def rpc(c, method: str, params: dict | None = None) -> dict:
    r = c.post("/mcp", headers=MCP_H, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    assert r.status_code == 200, (method, r.status_code, r.text)
    return r.json()["result"]


def tool(c, name: str, **args):
    """-> (is_error, payload): the tool's JSON result, or its error text."""
    res = rpc(c, "tools/call", {"name": name, "arguments": args})
    text = "".join(x.get("text", "") for x in res.get("content", []))
    if res.get("isError"):
        return True, text
    return False, res.get("structuredContent") or json.loads(text)


def ok(c, name: str, **args) -> dict:
    err, out = tool(c, name, **args)
    assert not err, (name, out)
    return out


def session(c, name: str) -> dict:
    return next(x for x in c.get("/v1/inbox", headers=KEY).json()["targets"] if x["target"] == name)


def set_poll(name: str, seconds_ago: int) -> None:
    appmod.db.run("UPDATE inbox_sessions SET last_poll_at=? WHERE target=?", appmod.now(-seconds_ago), name)
    # This test moves the heartbeat behind the server's back, outside a caller's write request.
    appmod.db.pages.clear()


def test_sessions(std_server):
    with TestClient(appmod.app) as c:
        # ---- the tools are there, described, and nothing in them is tied to one project
        tools = {t["name"]: t for t in rpc(c, "tools/list")["tools"]}
        assert SESSION_TOOLS <= set(tools), sorted(tools)
        assert all(len(tools[n].get("description") or "") > 40 for n in SESSION_TOOLS)
        sub = tools["submit_task"]["description"]
        assert "会话名" in sub and "I1" not in sub and "C21" not in sub, sub
        print(f"MCP tools/list: {', '.join(sorted(SESSION_TOOLS))}; submit_task docstring generic (会话名)")

        # ---- submit a ticket, the session checks / acks / finishes it, all over MCP
        t = ok(c, "submit_task", prompt="把周报发出来", title="周报", kind="inbox", target="S-A", submitter="甲")
        tid = t["id"]
        assert session(c, "S-A")["last_poll_at"] is None and session(c, "S-A")["state"] == "backlog"
        box = ok(c, "check_inbox", target="S-A")
        assert [x["id"] for x in box["tasks"]] == [tid] and box["tasks"][0]["prompt"] == "把周报发出来", box
        s = session(c, "S-A")
        assert s["last_poll_at"] and s["last_client"] == "mcp" and s["state"] == "online", s
        a = ok(c, "ack_ticket", task_id=tid)
        assert a["status"] == "running" and a["changed"] is True
        assert ok(c, "ack_ticket", task_id=tid)["changed"] is False
        assert ok(c, "check_inbox", target="S-A", status="queued")["tasks"] == []
        assert [x["status"] for x in ok(c, "check_inbox", target="S-A")["tasks"]] == ["running"]
        d = ok(c, "done_ticket", task_id=tid, receipt="已发，见邮件")
        assert d["status"] == "succeeded" and d["changed"] is True
        assert ok(c, "done_ticket", task_id=tid, receipt="已发，见邮件")["changed"] is False
        assert ok(c, "check_inbox", target="S-A")["tasks"] == []
        assert "已发，见邮件" in json.dumps(ok(c, "get_task_result", task_id=tid), ensure_ascii=False)
        # same state as REST sees it
        assert c.get(f"/v1/tasks/{tid}", headers=KEY).json()["status"] == "succeeded"
        print("MCP: submit_task(kind=inbox) -> check_inbox -> ack_ticket (idempotent) -> done_ticket (idempotent); "
              "receipt readable with get_task_result")

        # ---- REST errors come back as tool errors
        err, msg = tool(c, "done_ticket", task_id=tid, receipt="另一份回执")
        assert err and "409" in msg and "ALREADY_DONE" in msg, msg
        err, msg = tool(c, "ack_ticket", task_id=tid)
        assert err and "409" in msg and "INVALID_TRANSITION" in msg, msg
        t2 = ok(c, "submit_task", prompt="第二张", kind="inbox", target="S-A", submitter="甲")
        err, msg = tool(c, "done_ticket", task_id=t2["id"], receipt="  ")
        assert err and "EMPTY_RECEIPT" in msg, msg
        run = ok(c, "submit_task", prompt="run one", submitter="乙")
        err, msg = tool(c, "ack_ticket", task_id=run["id"])
        assert err, msg
        err, msg = tool(c, "list_tasks", to="nobody")
        assert err and "BAD_TO" in msg, msg
        print("MCP errors: second receipt 409 ALREADY_DONE; ack a finished one 409; empty receipt 400; "
              "ack a run task refused; list_tasks bad `to` 400")

        # ---- list_tasks for the submitter
        ids = lambda **kw: [x["id"] for x in ok(c, "list_tasks", **kw)["tasks"]]  # noqa: E731
        assert ids(to="inbox:S-A") == [t2["id"], tid]
        assert ids(to="inbox:S-A", status="queued") == [t2["id"]]
        assert ids(submitter="乙") == [run["id"]]
        assert ids(submitter="甲", status="succeeded,queued", limit=1) == [t2["id"]]
        assert len(ids()) == 3
        rest = [x["id"] for x in c.get("/v1/tasks", headers=KEY, params={"to": "inbox:S-A"}).json()["tasks"]]
        assert rest == ids(to="inbox:S-A")
        print("MCP list_tasks: status / to=inbox:<会话名> / submitter / limit, same rows as GET /v1/tasks")

        # ---- heartbeat: every check moves last_poll_at; REST and MCP write the same row
        set_poll("S-A", 300)
        before = session(c, "S-A")["last_poll_at"]
        ok(c, "check_inbox", target="S-A")
        after = session(c, "S-A")["last_poll_at"]
        assert after > before, (before, after)
        set_poll("S-A", 300)
        c.get("/v1/inbox/S-A", headers=KEY)
        assert session(c, "S-A")["last_poll_at"] > before
        ok(c, "check_inbox", target="S-NEW")   # a session nobody has written to yet shows up once it checks
        assert session(c, "S-NEW")["state"] == "online" and session(c, "S-NEW")["queued"] == 0
        print("heartbeat: check_inbox (MCP) and GET /v1/inbox/{target} (REST) both update last_poll_at; "
              "a new session appears on its first check")

        # ---- four states, read through list_sessions (= GET /v1/inbox)
        def state(name):
            row = next(x for x in ok(c, "list_sessions")["targets"] if x["target"] == name)
            assert row == session(c, name)
            return row

        s = state("S-A")                                   # just checked, one queued
        assert s["state"] == "online" and s["queued"] == 1 and s["succeeded"] == 1 and s["oldest_queued_at"], s
        set_poll("S-A", 700)                               # no check for >10 min, a ticket waiting
        assert state("S-A")["state"] == "backlog"
        set_poll("S-A", 4000)                              # still waiting after an hour: still backlog
        assert state("S-A")["state"] == "backlog"
        set_poll("S-NEW", 700)                             # nothing waiting, checked 10-60 min ago
        assert state("S-NEW")["state"] == "idle"
        set_poll("S-NEW", 4000)                            # nothing waiting, no check for an hour
        assert state("S-NEW")["state"] == "offline"
        ok(c, "done_ticket", task_id=t2["id"], receipt="完成")   # done without a check: counts change, not the heartbeat
        s = state("S-A")
        assert s["state"] == "offline" and s["queued"] == 0 and s["oldest_queued_at"] is None, s
        ok(c, "check_inbox", target="S-A")
        assert state("S-A")["state"] == "online"
        print("states: online (<10 min) / backlog (未收 and >10 min) / idle (10-60 min, nothing waiting) / "
              "offline (>1 h or never); list_sessions == GET /v1/inbox")

        # ---- no key: 401 before the MCP stack
        r = c.post("/mcp", headers={k: v for k, v in MCP_H.items() if k != "Authorization"},
                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert r.status_code == 401, r.status_code

        # ---- /admin: the 会话 card
        response = c.get("/admin")
        html = chinese(response.text)
        source = (ROOT / "server" / "static" / "admin.html").read_bytes()
        assert response.headers["X-Admin-Source-Sha256"] == hashlib.sha256(source).hexdigest()
        assert '<meta name="ar-default-label" content="默认项目">' in html
        for needle in ('id="psessCard"', '<h2>活跃<span class="cnt tn" id="scount">', 'id="sessions"',
                       'api(pq("/v1/inbox"))', "renderSessions(ib.staff", 'class: "dev sess roster"', 'class: "ex"',
                       '"在线"', '"待查收"', '"空闲"', '"离线"', 'x.target ? "最后查收" : ""', '>积压<', '<span>编号</span>',
                       'title: x.last_seen_at ? fmtShort(x.last_seen_at) : "暂无记录"',
                       "staffAgo(x.last_seen_at || x.last_activity_at)", 'setFilt({ to: "inbox:" + x.target })',
                       '$("#sessNone").hidden = all.length'):
            assert needle in html, needle
        assert html.index('id="devCard"') < html.index('id="psessCard"') < html.index("</main>")
        pa = html.index("await Promise.all([api(\"/v1/workers\")")
        assert 'api(pq("/v1/inbox"))' in html[pa:pa + 500]     # part of refresh()'s Promise.all
        print("/admin: 会话 card under 设备 (hidden with no sessions), rows from GET /v1/inbox in refresh(), "
              "name -> 发给 该会话 filter")
    print("example-change sessions test: ok")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__]))
