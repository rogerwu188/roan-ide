"""one key per caller (接入方). A client key is issued by an admin and shown once (only its sha256 is
stored); a revoked key is 401; a session key reads and writes only its own inbox and cannot submit run tasks;
who sent a task comes from the key (no impersonation); the admin key behaves as before; /mcp accepts client keys.

  .venv/bin/python tests/test_case_2_client_keys.py

In-process only (FastAPI TestClient), throwaway DB.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from page_source import chinese

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from common import config  # noqa: E402
from server import app as appmod  # noqa: E402

from page_source import chinese  # noqa: E402
from test_case_1_sessions import KEY as ADMIN, std_server  # noqa: E402, F401


def bearer(t: str) -> dict:
    return {"Authorization": "Bearer " + t}


def mcp(c, key: str, name: str, **args):
    """-> (http status, is_error, payload)"""
    r = c.post("/mcp", headers=bearer(key) | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream",
                                              "Content-Type": "application/json"},
               json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    if r.status_code != 200:
        return r.status_code, True, r.text
    res = r.json()["result"]
    text = "".join(x.get("text", "") for x in res.get("content", []))
    return 200, bool(res.get("isError")), text if res.get("isError") else (res.get("structuredContent") or json.loads(text))


def test_client_keys(std_server):
    with TestClient(appmod.app) as c:
        def issue(**body):
            r = c.post("/v1/clients", headers=ADMIN, json=body)
            assert r.status_code == 201, r.text
            return r.json()

        # ---- issue: the key is in the answer once, never again; the DB has only its sha256
        a = issue(name="甲", kind="submitter", client="desktop", app="Claude 桌面")
        key_a = a["key"]
        assert key_a.startswith("ark_c_") and len(key_a) > 40 and a["status"] == "active" and a["kind_label"] == "提交人"
        row = appmod.db.one("SELECT * FROM client_keys WHERE id=?", a["id"])
        assert row["key_hash"] == hashlib.sha256(key_a.encode()).hexdigest() and key_a not in json.dumps(row)
        listed = c.get("/v1/clients", headers=ADMIN).json()["clients"]
        assert [x["id"] for x in listed] == [a["id"]] and "key" not in listed[0] and "key_hash" not in listed[0]
        assert key_a not in c.get("/v1/clients", headers=ADMIN).text
        assert issue(name="甲", kind="submitter")["key"] != key_a          # every key is its own
        for bad, code in (({"name": " ", "kind": "submitter"}, "BAD_NAME"), ({"name": "x", "kind": "boss"}, "BAD_KIND"),
                          ({"name": "有 空格", "kind": "session"}, "BAD_NAME"),
                          ({"name": "x", "kind": "submitter", "client": "web"}, "BAD_CLIENT")):
            r = c.post("/v1/clients", headers=ADMIN, json=bad)
            assert r.status_code == 400 and r.json()["error_code"] == code, r.text
        print("issue: ark_c_ key returned once; DB holds sha256 only; GET /v1/clients has no key; bad name / kind / client 400")

        # ---- the key works as that caller: a member, not an admin
        me = c.get("/v1/me", headers=bearer(key_a)).json()
        assert (me["name"], me["role"], me["via"], me["kind"], me["client"], me["app"]) == \
            ("甲", "member", "client", "submitter", "desktop", "Claude 桌面"), me
        assert c.get("/v1/tasks", headers=bearer(key_a)).status_code == 200
        for method, path in (("get", "/v1/clients"), ("post", "/v1/clients"), ("post", f"/v1/clients/{a['id']}/revoke"),
                             ("get", "/v1/members"), ("post", "/v1/enroll")):
            r = getattr(c, method)(path, headers=bearer(key_a), **({"json": {"name": "x"}} if method == "post" else {}))
            assert r.status_code == 403 and r.json()["error_code"] == "ADMIN_ONLY", (path, r.status_code)
        assert c.get("/v1/me", headers=bearer("ark_c_" + "x" * 43)).status_code == 401
        assert c.get("/v1/me", headers=bearer("")).status_code == 401
        print("client key: /v1/me = member via client with its kind / client / app; admin endpoints 403; unknown key 401")

        # ---- last_used_at: set on use, not rewritten within 10 minutes
        used = appmod.db.one("SELECT last_used_at FROM client_keys WHERE id=?", a["id"])["last_used_at"]
        assert used
        c.get("/v1/me", headers=bearer(key_a))
        assert appmod.db.one("SELECT last_used_at FROM client_keys WHERE id=?", a["id"])["last_used_at"] == used
        old = appmod.now(-700)
        appmod.db.run("UPDATE client_keys SET last_used_at=? WHERE id=?", old, a["id"])
        c.get("/v1/me", headers=bearer(key_a))
        assert appmod.db.one("SELECT last_used_at FROM client_keys WHERE id=?", a["id"])["last_used_at"] > old
        print("last_used_at: written on use, at most once in 10 minutes")

        # ---- who sent it comes from the key, whatever the body claims
        r = c.post("/v1/tasks", headers=bearer(key_a), json={"prompt": "p1"})
        t = r.json()
        assert r.status_code == 201 and (t["submitter"], t["client"], t["client_app"]) == ("甲", "desktop", "Claude 桌面"), t
        t = c.post("/v1/tasks", headers=bearer(key_a),
                   json={"prompt": "p2", "submitter": "Maintainer", "client": "cli", "client_app": "别的", "source": "admin",
                         "created_by": "Maintainer", "web_user": "Maintainer"}).json()
        assert (t["submitter"], t["client"], t["client_app"], t["source"]) == ("甲", "desktop", "Claude 桌面", "api"), t
        b = issue(name="乙", kind="submitter")          # a key without client / app: the body's are used
        t = c.post("/v1/tasks", headers=bearer(b["key"]), json={"prompt": "p3", "submitter": "甲", "client": "cli",
                                                               "client_app": "脚本"}).json()
        assert (t["submitter"], t["client"], t["client_app"]) == ("乙", "cli", "脚本"), t
        t = c.post("/v1/tasks", headers=bearer(b["key"]), json={"prompt": "p4"}).json()
        assert (t["submitter"], t["client"]) == ("乙", "program"), t
        print("submit with a client key: submitter / client / client_app from the key; a claimed submitter, "
              "source=admin or web_user is ignored")

        # ---- the admin key: as before
        me = c.get("/v1/me", headers=ADMIN).json()
        assert (me["role"], me["via"], me["name"]) == ("admin", "key", appmod.ADMIN_SUBMITTER) and "kind" not in me
        t = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "p5", "submitter": "丙", "client": "cli"}).json()
        assert (t["submitter"], t["client"], t["source"]) == ("丙", "cli", "api"), t
        t = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "p6", "source": "admin"}).json()
        assert (t["submitter"], t["client"]) == (appmod.ADMIN_SUBMITTER, "web"), t
        assert c.get("/v1/me", headers=bearer("wrong")).status_code == 401
        assert c.get("/v1/me").status_code == 401
        print("admin key: admin via key, submitter as given, source=admin still the /admin task box; wrong / no key 401")

        # ---- a session key: its own inbox only, no run tasks
        s1 = issue(name="S1", kind="session")
        s2 = issue(name="S2", kind="session")
        k1, k2 = bearer(s1["key"]), bearer(s2["key"])
        mine = c.post("/v1/tasks", headers=bearer(key_a), json={"prompt": "给 S1", "kind": "inbox", "target": "S1"}).json()["id"]
        other = c.post("/v1/tasks", headers=bearer(key_a), json={"prompt": "给 S2", "kind": "inbox", "target": "S2"}).json()["id"]

        def code(r):
            return r.status_code, r.json().get("error_code") if r.status_code >= 400 else None

        assert [x["id"] for x in c.get("/v1/inbox/S1", headers=k1).json()["tasks"]] == [mine]
        assert code(c.get("/v1/inbox/S2", headers=k1)) == (403, "NOT_YOUR_INBOX")
        assert code(c.post(f"/v1/tasks/{other}/ack", headers=k1)) == (403, "NOT_YOUR_INBOX")
        assert code(c.post(f"/v1/tasks/{other}/done", headers=k1, json={"receipt": "抢答"})) == (403, "NOT_YOUR_INBOX")
        assert c.get(f"/v1/tasks/{other}", headers=ADMIN).json()["status"] == "queued"
        assert appmod.db.one("SELECT 1 FROM inbox_sessions WHERE target='S2'") is None   # no heartbeat written for S2
        assert code(c.post("/v1/tasks", headers=k1, json={"prompt": "跑一下"})) == (403, "SESSION_KEY_NO_RUN")
        assert code(c.post("/v1/tasks", headers=k1, json={"prompt": "跑一下", "kind": "run"})) == (403, "SESSION_KEY_NO_RUN")
        assert c.post(f"/v1/tasks/{mine}/ack", headers=k1).json()["status"] == "running"
        assert c.post(f"/v1/tasks/{mine}/done", headers=k1, json={"receipt": "办完"}).json()["status"] == "succeeded"
        t = c.post("/v1/tasks", headers=k1, json={"prompt": "转给 S2", "kind": "inbox", "target": "S2", "submitter": "甲"})
        assert t.status_code == 201 and t.json()["submitter"] == "S1"     # a session may hand a ticket to another session
        assert len(c.get("/v1/inbox/S2", headers=k2).json()["tasks"]) == 2
        # a submitter key and the admin key are not tied to one inbox
        assert c.get("/v1/inbox/S2", headers=bearer(key_a)).status_code == 200
        assert c.get("/v1/inbox/S2", headers=ADMIN).status_code == 200
        print("session key: own inbox check / ack / done; another session's inbox, ack, done 403 NOT_YOUR_INBOX; "
              "run task 403 SESSION_KEY_NO_RUN; may send an inbox ticket (as itself)")

        # ---- MCP with a client key
        st, err, out = mcp(c, key_a, "submit_task", prompt="mcp 单", submitter="Maintainer", client="cli")
        assert st == 200 and not err and (out["submitter"], out["client"], out["client_app"], out["source"]) == \
            ("甲", "desktop", "Claude 桌面", "mcp"), out
        st, err, out = mcp(c, s2["key"], "check_inbox", target="S2")
        assert st == 200 and not err and len(out["tasks"]) == 2, out
        st, err, out = mcp(c, s2["key"], "check_inbox", target="S1")
        assert st == 200 and err and "403" in out and "NOT_YOUR_INBOX" in out, out
        st, err, out = mcp(c, s2["key"], "ack_ticket", task_id=other)
        assert not err and out["status"] == "running"
        hand = c.post("/v1/tasks", headers=ADMIN, json={"prompt": "再给 S1", "kind": "inbox", "target": "S1"}).json()["id"]
        st, err, out = mcp(c, s2["key"], "done_ticket", task_id=hand, receipt="越权")
        assert err and "NOT_YOUR_INBOX" in out, out
        st, err, out = mcp(c, s2["key"], "submit_task", prompt="跑")
        assert err and "SESSION_KEY_NO_RUN" in out, out
        st, err, out = mcp(c, config.get("AGENT_RUNTIME_API_KEY"), "submit_task", prompt="总 Key 单", submitter="丁")
        assert not err and out["submitter"] == "丁", out
        st, err, out = mcp(c, config.get("AGENT_RUNTIME_API_KEY"), "check_inbox", target="S1")
        assert not err
        assert mcp(c, "ark_c_" + "y" * 43, "list_workers")[0] == 401
        print("MCP: client key accepted; submit_task takes the key's name; session key limits apply to "
              "check_inbox / ack_ticket / done_ticket / submit_task; admin key unchanged; unknown key 401")

        # ---- cancel only your own; drain is for admins
        c1 = issue(name="丙", kind="submitter")
        c2 = issue(name="丁", kind="submitter")
        h1, h2 = bearer(c1["key"]), bearer(c2["key"])
        new = lambda h, **kw: c.post("/v1/tasks", headers=h, json={"prompt": "x"} | kw).json()["id"]  # noqa: E731
        status = lambda tid: c.get(f"/v1/tasks/{tid}", headers=ADMIN).json()["status"]  # noqa: E731
        own, theirs, by_admin = new(h1), new(h2), new(ADMIN, submitter="丙x")
        assert code(c.post(f"/v1/tasks/{theirs}/cancel", headers=h1)) == (403, "NOT_YOUR_TASK")
        assert code(c.post(f"/v1/tasks/{by_admin}/cancel", headers=h1)) == (403, "NOT_YOUR_TASK")
        assert status(theirs) == "queued" and status(by_admin) == "queued"
        r = c.post(f"/v1/tasks/{own}/cancel", headers=h1)
        assert r.status_code == 200 and r.json()["status"] == "cancelled"
        assert c.post(f"/v1/tasks/{own}/cancel", headers=h1).json()["status"] == "cancelled"     # again: no change
        to_s1 = new(h1, kind="inbox", target="S1")       # a submitter cancels its own ticket to a session
        assert c.post(f"/v1/tasks/{to_s1}/cancel", headers=h1).json()["status"] == "cancelled"
        assert code(c.post(f"/v1/tasks/t_{1:016x}/cancel", headers=h1)) == (404, "NOT_FOUND")
        # a session key: tickets in its own inbox, nothing else (not even one it sent to another session)
        in_s1, in_s2 = new(h1, kind="inbox", target="S1"), new(h1, kind="inbox", target="S2")
        sent = new(k1, kind="inbox", target="S2")
        for tid in (in_s2, sent, theirs):
            assert code(c.post(f"/v1/tasks/{tid}/cancel", headers=k1)) == (403, "NOT_YOUR_TASK"), tid
        assert c.post(f"/v1/tasks/{in_s1}/cancel", headers=k1).json()["status"] == "cancelled"
        assert status(in_s2) == "queued" and status(sent) == "queued"
        # MCP cancel_task: the same rule
        st, err, out = mcp(c, c1["key"], "cancel_task", task_id=theirs)
        assert st == 200 and err and "403" in out and "NOT_YOUR_TASK" in out, out
        mine2 = new(h1)
        st, err, out = mcp(c, c1["key"], "cancel_task", task_id=mine2)
        assert not err and out["status"] == "cancelled", out
        st, err, out = mcp(c, s1["key"], "cancel_task", task_id=in_s2)
        assert err and "NOT_YOUR_TASK" in out, out
        st, err, out = mcp(c, s2["key"], "cancel_task", task_id=in_s2)
        assert not err and out["status"] == "cancelled", out
        # the admin key: anything, over REST and MCP
        assert c.post(f"/v1/tasks/{theirs}/cancel", headers=ADMIN).json()["status"] == "cancelled"
        st, err, out = mcp(c, config.get("AGENT_RUNTIME_API_KEY"), "cancel_task", task_id=sent)
        assert not err and out["status"] == "cancelled", out
        # a signed-in member (web): may cancel a colleague's task, as before; cannot switch drain
        appmod.db.run("INSERT INTO members(project, email, name, role, created_at) VALUES(?,?,?,?,?)",
                      appmod.project(), "m@example.test", "成员甲", "member", appmod.now())
        appmod.db.run("INSERT INTO sessions_web(token_hash, project, email, created_at, expires_at) VALUES(?,?,?,?,?)",
                      appmod.token_hash("web-session-token"), appmod.project(), "m@example.test", appmod.now(),
                      appmod.now(3600))
        web = {"X-AR-Session": "1"}
        c.cookies.set(appmod.SESSION_COOKIE, "web-session-token")
        assert c.get("/v1/me").json()["role"] == "member"
        # a 成员 sees (and cancels in) only the projects they were given
        appmod.set_member_projects("m@example.test", ["default"], None)
        assert c.post(f"/v1/tasks/{by_admin}/cancel", headers=web).json()["status"] == "cancelled"
        assert code(c.put("/v1/drain", headers=web, json={"on": True})) == (403, "ADMIN_ONLY")
        assert code(c.get("/v1/drain")) == (403, "ADMIN_ONLY")   # a 成员 does not see machine state
        c.cookies.clear()
        # drain: reading is open to every credential, switching is admin only
        for h in (h1, k1):
            assert c.get("/v1/drain", headers=h).status_code == 200
            assert code(c.put("/v1/drain", headers=h, json={"on": True})) == (403, "ADMIN_ONLY")
        assert c.get("/v1/drain", headers=ADMIN).json()["drain"] is False
        assert c.put("/v1/drain", headers=ADMIN, json={"on": True}).json()["drain"] is True
        assert c.put("/v1/drain", headers=ADMIN, json={"on": False}).json()["drain"] is False
        print("example-change: a client key cancels only what it submitted, a session key only tickets in its inbox "
              "(403 NOT_YOUR_TASK), same over MCP; admin key and web members as before; PUT /v1/drain admin only")

        # ---- revoke: 401 at once, on /v1 and /mcp; the row stays, marked
        r = c.post(f"/v1/clients/{a['id']}/revoke", headers=ADMIN)
        assert r.status_code == 200 and r.json()["status"] == "revoked" and r.json()["revoked_at"]
        assert c.get("/v1/me", headers=bearer(key_a)).status_code == 401
        assert c.post("/v1/tasks", headers=bearer(key_a), json={"prompt": "x"}).status_code == 401
        assert mcp(c, key_a, "list_workers")[0] == 401
        at = r.json()["revoked_at"]
        assert c.post(f"/v1/clients/{a['id']}/revoke", headers=ADMIN).json()["revoked_at"] == at   # again: no change
        assert c.post("/v1/clients/ck_nope/revoke", headers=ADMIN).status_code == 404
        rows = {x["id"]: x for x in c.get("/v1/clients", headers=ADMIN).json()["clients"]}
        assert rows[a["id"]]["status"] == "revoked" and rows[b["id"]]["status"] == "active"
        assert c.get("/v1/me", headers=bearer(b["key"])).status_code == 200      # other keys keep working
        assert c.get("/v1/me", headers=ADMIN).status_code == 200
        print("revoke: that key 401 on /v1 and /mcp at once; idempotent; other keys and the admin key keep working")

        # ---- a revoked client can be deleted (an active one cannot); its tasks keep the name
        assert code(c.delete(f"/v1/clients/{b['id']}", headers=ADMIN)) == (409, "CLIENT_ACTIVE")
        assert c.get("/v1/me", headers=bearer(b["key"])).status_code == 200            # still there, still working
        assert code(c.delete(f"/v1/clients/{a['id']}", headers=bearer(b["key"]))) == (403, "ADMIN_ONLY")
        assert code(c.delete(f"/v1/clients/{a['id']}")) == (401, "UNAUTHORIZED")
        mine_before = [x["id"] for x in c.get("/v1/tasks", headers=ADMIN, params={"submitter": "甲", "limit": 200}).json()["tasks"]]
        assert mine_before
        r = c.delete(f"/v1/clients/{a['id']}", headers=ADMIN)
        assert r.status_code == 200 and r.json() == {"deleted": a["id"]}
        assert a["id"] not in [x["id"] for x in c.get("/v1/clients", headers=ADMIN).json()["clients"]]
        assert appmod.db.one("SELECT 1 FROM client_keys WHERE id=?", a["id"]) is None
        assert c.get("/v1/me", headers=bearer(key_a)).status_code == 401               # and the key stays dead
        assert code(c.delete(f"/v1/clients/{a['id']}", headers=ADMIN)) == (404, "NOT_FOUND")
        assert code(c.post(f"/v1/clients/{a['id']}/revoke", headers=ADMIN)) == (404, "NOT_FOUND")
        after = c.get("/v1/tasks", headers=ADMIN, params={"submitter": "甲", "limit": 200}).json()["tasks"]
        assert [x["id"] for x in after] == mine_before and all(x["submitter"] == "甲" for x in after)
        # one that came from a connect command: its connect code goes with it
        local = {"Host": "127.0.0.1:8787"}
        cc = c.post("/v1/connect", headers=ADMIN | local, json={"name": "临时", "client_type": "ar"}).json()
        got = c.post("/v1/connect/claim", headers=local, json={"code": cc["code"]}).json()
        assert code(c.delete(f"/v1/clients/{got['client_id']}", headers=ADMIN)) == (409, "CLIENT_ACTIVE")
        c.post(f"/v1/clients/{got['client_id']}/revoke", headers=ADMIN)
        assert c.delete(f"/v1/clients/{got['client_id']}", headers=ADMIN).status_code == 200
        assert appmod.db.one("SELECT 1 FROM connect_codes WHERE id=?", cc["id"]) is None
        assert code(c.get(f"/v1/connect/{cc['id']}", headers=ADMIN)) == (404, "NOT_FOUND")
        assert code(c.post("/v1/connect/claim", headers=local, json={"code": cc["code"]})) == (401, "CONNECT_CODE_INVALID")
        assert c.get("/v1/me", headers=bearer(b["key"])).status_code == 200            # others untouched
        print("delete: only a revoked client (active 409 CLIENT_ACTIVE), admin only; the row and its connect code are "
              "gone, its tasks keep the submitter name")

        # ---- /admin: 接入方 next to 成员
        html = chinese(c.get("/admin").text)
        for needle in ('id="clientsCard"', '<h2>接入方', 'id="cAdd"', 'id="cList"', 'api("/v1/clients")',
                       '"/v1/clients/" + encodeURIComponent(k.id) + "/revoke"', 'id="cKeyBox"', 'id="cKeyCopy"',
                       "copyText(", '"吊销"', '`最后使用 ${fmtShort(k.last_used_at)}`', '"删除"', 'word, true)) return;', 'method: "DELETE" })',
                       'id="cShowRevoked"', '`查看已吊销项（${gone}）`', 'all.filter((k) => k.status !== "revoked")'):
            assert needle in html, needle
        assert html.index('id="mList"') < html.index('id="clientsCard"') < html.index('id="app"') or \
            html.index('id="membersView"') < html.index('id="clientsCard"')
        print("/admin: 接入方 card in the 成员 view (issue form, list, 吊销, key shown once with 复制)")

    # ---- ar.py: AGENT_RUNTIME_CLIENT_KEY before the admin key
    probe = ("import sys; sys.path.insert(0, sys.argv[1]); import ar; "
             "print(ar.client().headers['Authorization'])")
    env = {k: v for k, v in os.environ.items() if k != "AGENT_RUNTIME_CLIENT_KEY"} | {
        "AGENT_RUNTIME_ENV_FILE": str(std_server / "none.env"), "AGENT_RUNTIME_API_KEY": "admin-key-for-test"}
    run = lambda e: subprocess.run([sys.executable, "-c", probe, str(ROOT)], env=e, capture_output=True,  # noqa: E731
                                   text=True, check=True).stdout.strip()
    assert run(env) == "Bearer admin-key-for-test"
    assert run(env | {"AGENT_RUNTIME_CLIENT_KEY": "ark_c_mine"}) == "Bearer ark_c_mine"
    print("ar.py: AGENT_RUNTIME_CLIENT_KEY is used when set, else AGENT_RUNTIME_API_KEY")
    print("example-change client keys test: ok")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__]))
