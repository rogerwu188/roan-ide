"""projects and project sessions.

  .venv/bin/python tests/test_case_23_projects.py

A project is a name its tasks, sessions and client keys carry; machines stay one shared pool. A project session
(<project>/<name>) is a lasting agent session of one project on one machine and one executor. A key issued for
a project sends and sees only there. A project's task without a session goes to an idle session of that project,
waits when they are all busy and never uses another project's; a task for one session is never sent elsewhere.
Requests that name no project behave as before (default).
"""
import json
import subprocess
import sys
from pathlib import Path
from page_source import chinese

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from server import app as appmod  # noqa: E402

from test_case_1_sessions import KEY, std_server  # noqa: E402, F401


MCP_H = {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def ec(r) -> str:
    j = r.json()
    return (j.get("detail") if isinstance(j.get("detail"), dict) else j).get("error_code")


def test_projects(std_server):
    with TestClient(appmod.app) as c:
        def add(name, host, adapters, conc=2):
            r = c.post("/v1/enroll", headers=KEY, json={})
            tok = c.post("/w/enroll", json={"code": r.json()["code"], "name": name, "host": host}).json()["worker_token"]
            h = {"Authorization": "Bearer " + tok}
            r = c.post("/w/register", headers=h, json={"name": name, "host": host, "adapters": adapters,
                                                       "max_concurrency": conc, "features": ["attachments", "prep", "subdir"]})
            return r.json()["worker_id"], h

        def lease(w):
            return c.post("/w/lease?wait=0", headers=w[1], json={"worker_id": w[0]}).json()["task"]

        def done(w, t, native=None):
            r = c.post(f"/w/tasks/{t['id']}/complete", headers=w[1],
                       json={"worker_id": w[0], "status": "succeeded", "result": {"ok": True}, "native_session_id": native})
            assert r.status_code == 200, r.text

        def key(name, project=None, kind="submitter"):
            r = c.post("/v1/clients", headers=KEY, json={"name": name, "kind": kind, "client": "program"}
                       | ({"project": project} if project else {}))
            assert r.status_code == 201, r.text
            assert r.json()["project"] == (project or "default")
            return {"Authorization": "Bearer " + r.json()["key"]}

        def submit(h, status=201, **kw):
            r = c.post("/v1/tasks", headers=h, json={"prompt": "x"} | kw)
            assert r.status_code == status, (r.status_code, r.text[:300])
            return r.json() if status < 300 else r

        def raw(tid):
            return appmod.db.one("SELECT * FROM tasks WHERE id=?", tid)

        a = add("a", "m-a", ["claude_code", "codex"])     # both executors, room for two tasks
        b = add("b", "m-b", ["codex"])
        off = add("c", "m-c", ["codex"])

        # -- projects
        ps = c.get("/v1/projects", headers=KEY).json()
        assert [p["name"] for p in ps["projects"]] == ["default"] and ps["own"] is None
        assert c.post("/v1/projects", headers=KEY, json={"name": "roan", "note": "直播间"}).status_code == 201
        assert c.post("/v1/projects", headers=KEY, json={"name": "p2"}).status_code == 201
        assert c.post("/v1/projects", headers=KEY, json={"name": "p3"}).status_code == 201
        r = c.post("/v1/projects", headers=KEY, json={"name": "roan"}); assert r.status_code == 409 and ec(r) == "PROJECT_EXISTS"
        for bad in ("", "   ", "x" * 33, "a/b", "a\\b", "a\nb"):
            r = c.post("/v1/projects", headers=KEY, json={"name": bad}); assert r.status_code == 400 and ec(r) == "BAD_PROJECT", bad
        r = c.post("/v1/projects/default/archive", headers=KEY); assert r.status_code == 400
        assert [p["name"] for p in c.get("/v1/projects", headers=KEY).json()["projects"]] == ["default", "p2", "p3", "roan"]
        print("projects: default is there from the start; POST /v1/projects (lowercase name, unique), GET lists them")

        # -- keys of a project
        roan, p2k, free = key("roan Coordinator", "roan"), key("p2 下单", "p2"), key("老客户端")
        r = c.post("/v1/clients", headers=KEY, json={"name": "x", "project": "nope"}); assert r.status_code == 404 and ec(r) == "UNKNOWN_PROJECT"
        assert c.get("/v1/me", headers=roan).json()["project"] == "roan" and c.get("/v1/me", headers=free).json()["project"] == "default"
        assert [k["project"] for k in c.get("/v1/clients", headers=KEY).json()["clients"]].count("roan") == 1
        assert c.post("/v1/projects", headers=roan, json={"name": "mine"}).status_code == 403, "only an admin makes a project"

        # -- project sessions
        def mk(project, name, worker, adapter=None, h=KEY, status=201):
            r = c.post(f"/v1/projects/{project}/sessions", headers=h,
                       json={"name": name, "worker": worker, "role": "review", "display_name": name} | ({"adapter": adapter} if adapter else {}))
            assert r.status_code == status, (r.status_code, r.text[:200])
            return r
        s = mk("roan", "roan-work1", a[0], "claude_code").json()
        assert s["full_name"] == "roan/roan-work1" and s["session_key"] == "ps:roan/roan-work1" and s["state"] == "idle"
        assert s["worker_id"] == a[0] and s["adapter"] == "claude_code" and s["turns"] == 0
        mk("p2", "p2-work1", a[0], "codex")
        mk("p2", "roan-work1", b[0])                       # the same name in another project; one executor: no need to name it
        mk("p3", "p3-work1", off[0], h=key("p3 下单", "p3"))   # a key of the project may make its own sessions
        assert ec(mk("roan", "roan-work1", a[0], "codex", status=409)) == "SESSION_EXISTS"
        assert ec(mk("roan", "w2", "h:nope", status=400)) == "UNKNOWN_WORKER"
        assert ec(mk("roan", "w2", a[0], status=400)) == "BAD_ADAPTER", "two executors: say which"
        assert ec(mk("roan", "w2", b[0], "claude_code", status=400)) == "BAD_ADAPTER"
        assert ec(mk("roan", "bad name", a[0], "codex", status=400)) == "BAD_NAME"
        assert ec(mk("nope", "w", a[0], "codex", status=404)) == "UNKNOWN_PROJECT"
        assert ec(mk("p2", "w", a[0], "codex", h=roan, status=400)) == "PROJECT_MISMATCH"
        assert ec(mk("roan", "w", a[0], "codex", h=free, status=400)) == "PROJECT_MISMATCH"
        assert [x["full_name"] for x in c.get("/v1/projects/roan/sessions", headers=roan).json()["sessions"]] == ["roan/roan-work1"]
        assert c.get("/v1/projects/p2/sessions", headers=roan).status_code == 403
        assert {x["project"] for x in c.get("/v1/project-sessions", headers=roan).json()["sessions"]} == {"roan"}
        assert len(c.get("/v1/project-sessions", headers=KEY).json()["sessions"]) == 4
        print("sessions: POST /v1/projects/{p}/sessions (name unique inside the project, one machine, one executor); "
              "a key of the project lists and makes its own, never another project's")

        # -- the roan key sends without a session: into roan's session, on its machine; two in a row continue
        t1 = submit(roan)
        assert t1["project"] == "roan" and raw(t1["id"])["psession"] is None
        assert lease(b) is None, "a machine without a session of this project took its task"
        got = lease(a)
        assert got and got["id"] == t1["id"] and got["adapter"] == "claude_code" and got["session_key"] == "ps:roan/roan-work1"
        assert got["work_subdir"] == "projects/roan/roan-work1" and got["native_session_id"] is None
        assert raw(t1["id"])["psession"] == "roan-work1"
        done(a, got, native="native-roan-1")
        t2 = submit(roan, title="第二单")
        got = lease(a)
        assert got and got["id"] == t2["id"] and got["native_session_id"] == "native-roan-1", "the second order continues the first"
        assert got["work_subdir"] == "projects/roan/roan-work1" and raw(t2["id"])["worker_id"] == a[0]
        done(a, got, native="native-roan-1")
        v = c.get("/v1/projects/roan/sessions", headers=roan).json()["sessions"][0]
        assert v["turns"] == 2 and v["resumable"] and v["last_task"]["id"] == t2["id"] and v["state"] == "idle"
        print("dispatch: a roan key's order goes to roan/roan-work1 on its machine; the next one continues the same "
              "native session there (directory projects/roan/roan-work1)")

        # -- by name
        t = submit(roan, session="roan-work1")
        assert raw(t["id"])["session_key"] == "ps:roan/roan-work1" and t["adapter"] == "claude_code"
        got = lease(a); assert got["id"] == t["id"]; done(a, got, native="native-roan-1")
        t = submit(KEY, session="roan/roan-work1"); got = lease(a); assert got["id"] == t["id"] and t["project"] == "roan"; done(a, got)
        r = submit(roan, status=400, session="p2/p2-work1"); assert ec(r) == "PROJECT_MISMATCH"
        r = submit(roan, status=400, project="p2", session="p2-work1"); assert ec(r) == "PROJECT_MISMATCH"
        r = submit(roan, status=400, project="p2"); assert ec(r) == "PROJECT_MISMATCH"
        r = submit(roan, status=404, session="p2-work1"); assert ec(r) == "UNKNOWN_SESSION", "p2's name means nothing inside roan"
        r = submit(KEY, status=404, project="nope"); assert ec(r) == "UNKNOWN_PROJECT"
        r = submit(KEY, status=400, project="p2", session="roan/roan-work1"); assert ec(r) == "BAD_SESSION"
        r = submit(roan, status=400, session="roan-work1", session_key="k"); assert ec(r) == "BAD_SESSION"
        r = submit(roan, status=400, session="roan-work1", adapter="codex"); assert ec(r) == "BAD_SESSION"
        r = submit(roan, status=400, session="roan-work1", kind="inbox", target="S1"); assert ec(r) == "BAD_INBOX_TASK"
        print("session=<name>: that session's machine and executor; a roan key naming a p2 session or project -> 400 "
              "PROJECT_MISMATCH")

        # -- what a project key sees
        tp = submit(p2k, title="p2 的单")
        td = submit(free, title="老客户端的单")
        assert tp["project"] == "p2" and td["project"] == "default" and raw(td["id"])["project"] == "default"
        mine = c.get("/v1/tasks?limit=100", headers=roan).json()["tasks"]
        assert mine and all(x["project"] == "roan" for x in mine) and tp["id"] not in {x["id"] for x in mine}
        assert c.get("/v1/tasks?project=p2", headers=roan).status_code == 403
        for path in (f"/v1/tasks/{tp['id']}", f"/v1/tasks/{tp['id']}/result", f"/v1/tasks/{tp['id']}/events/recent"):
            assert c.get(path, headers=roan).status_code == 404, path
        assert c.post(f"/v1/tasks/{tp['id']}/cancel", headers=roan).status_code == 404
        assert raw(tp["id"])["status"] == "queued"
        assert c.get(f"/v1/tasks/{tp['id']}", headers=p2k).status_code == 200
        allt = c.get("/v1/tasks?limit=100", headers=KEY).json()["tasks"]
        assert {"roan", "p2", "default"} <= {x["project"] for x in allt}, "the admin key sees every project"
        only = c.get("/v1/tasks?limit=100&project=p2", headers=KEY).json()["tasks"]
        assert [x["id"] for x in only] == [tp["id"]]
        assert [x["id"] for x in c.get("/v1/tasks?project=default", headers=KEY).json()["tasks"]] == [td["id"]]
        names = {x["name"] for x in c.get("/v1/facets", headers=roan).json()["submitters"]}
        assert names == {"roan Coordinator", "api"}, names   # api: the admin key's order into roan above; nobody of p2 or default
        assert c.get("/v1/stats", headers=roan).json()["queued"] == 0 and c.get("/v1/stats", headers=p2k).json()["queued"] == 1
        assert c.get("/v1/stats?project=p2", headers=KEY).json()["queued"] == 1 and c.get("/v1/stats", headers=KEY).json()["queued"] == 2
        assert [p["name"] for p in c.get("/v1/projects", headers=roan).json()["projects"]] == ["roan"]
        r = c.post("/v1/tasks", headers=p2k, json={"prompt": "x", "idempotency_key": "same"}); assert r.status_code == 201
        r = c.post("/v1/tasks", headers=roan, json={"prompt": "y", "idempotency_key": "same"})
        assert r.status_code == 409 and ec(r) == "IDEMPOTENCY_KEY_TAKEN", "another project's task came back through its idempotency key"
        c.post(f"/v1/tasks/{c.post('/v1/tasks', headers=p2k, json={'prompt': 'x', 'idempotency_key': 'same'}).json()['id']}/cancel", headers=p2k)
        # tickets for sessions carry the project too
        tk = submit(roan, kind="inbox", target="S1", title="roan 的会话单")
        assert tk["project"] == "roan"
        assert [x["id"] for x in c.get("/v1/inbox/S1", headers=roan).json()["tasks"]] == [tk["id"]]
        assert c.get("/v1/inbox/S1", headers=p2k).json()["tasks"] == []
        assert [x["target"] for x in c.get("/v1/inbox", headers=roan).json()["targets"]] == ["S1"]
        assert c.get("/v1/inbox", headers=p2k).json()["targets"] == []
        assert "S1" in [x["target"] for x in c.get("/v1/inbox", headers=KEY).json()["targets"]]
        c.post(f"/v1/tasks/{tk['id']}/cancel", headers=roan)
        print("isolation: a roan key lists, reads and cancels only roan's tasks (p2's: 404), its facets, numbers, "
              "sessions and tickets are roan's; the admin key sees all and can filter with ?project=")

        # -- the two waiting orders run where they belong: p2's in a p2 session, the old client's in default
        got = lease(b)
        assert got and got["id"] == tp["id"] and got["session_key"] == "ps:p2/roan-work1" and got["work_subdir"] == "projects/p2/roan-work1"
        done(b, got, native="native-p2-b")
        got = lease(b)
        assert got and got["id"] == td["id"] and got["session_key"] is None and got["work_subdir"] == f"projects/default/{td['id']}"
        done(b, got)
        assert appmod.db.one("SELECT native_session_id n FROM sessions WHERE session_key='ps:roan/roan-work1'")["n"] == "native-roan-1"
        assert appmod.db.one("SELECT native_session_id n FROM sessions WHERE session_key='ps:p2/roan-work1'")["n"] == "native-p2-b", \
            "two projects' sessions of the same name share nothing"

        # -- all of the project's sessions busy: the next order waits, and does not borrow p2's idle session
        r1, r2 = submit(roan, title="占住"), submit(roan, title="排队")
        g1 = lease(a); assert g1 and g1["id"] == r1["id"]
        assert lease(a) is None, "roan's second order ran although roan's only session was busy (machine a had room and an idle p2 session)"
        assert lease(b) is None and raw(r2["id"])["status"] == "queued" and raw(r2["id"])["session_key"] is None
        pt = submit(p2k)                                   # p2's own order takes p2's idle session on the same machine meanwhile
        g = lease(a); assert g and g["id"] == pt["id"] and g["session_key"] == "ps:p2/p2-work1"; done(a, g)
        done(a, g1, native="native-roan-1")
        g2 = lease(a); assert g2 and g2["id"] == r2["id"] and g2["native_session_id"] == "native-roan-1"; done(a, g2)
        print("busy: with roan's session busy the next roan order waits (the machine had room and p2's session was "
              "idle); it runs in roan's session when that is free")

        # -- a machine that is offline: an error, never another machine
        assert c.post("/w/offline", headers=off[1], json={"worker_id": off[0]}).status_code == 200
        assert c.get("/v1/projects/p3/sessions", headers=KEY).json()["sessions"][0]["state"] == "offline"
        n = appmod.db.one("SELECT COUNT(*) n FROM tasks")["n"]
        r = submit(KEY, status=409, session="p3/p3-work1"); assert ec(r) == "SESSION_OFFLINE"
        assert appmod.db.one("SELECT COUNT(*) n FROM tasks")["n"] == n, "nothing was queued"
        w3 = submit(KEY, project="p3")                     # no session named: it waits for p3's session
        assert lease(a) is None and lease(b) is None and raw(w3["id"])["status"] == "queued", "sent to another machine"
        c.post(f"/v1/tasks/{w3['id']}/cancel", headers=KEY)
        print("offline: session=<name> on an offline machine -> 409 SESSION_OFFLINE, nothing queued; the project's "
              "order without a session waits, no other machine takes it")

        # -- closing
        q1 = submit(roan, title="先占住")
        gq = lease(a); assert gq["id"] == q1["id"]
        q2 = submit(roan, session="roan-work1", title="等着的")
        r = c.post("/v1/projects/roan/sessions/roan-work1/close", headers=roan)
        assert r.status_code == 200 and r.json()["state"] == "closed" and r.json()["closed_at"]
        x = raw(q2["id"]); assert x["status"] == "failed" and x["error_code"] == "SESSION_CLOSED", "a waiting step was handed elsewhere or left"
        done(a, gq, native="native-roan-1")                # the running step finishes
        assert raw(q1["id"])["status"] == "succeeded"
        r = submit(roan, status=409, session="roan-work1"); assert ec(r) == "SESSION_CLOSED"
        assert c.post("/v1/projects/p2/sessions/p2-work1/close", headers=roan).status_code == 403
        assert ec(mk("roan", "roan-work1", a[0], "codex", status=409)) == "SESSION_EXISTS", "a closed session keeps its name"
        # roan has no open session now: its order runs as an ordinary task, in the project's directory
        o = submit(roan)
        g = lease(b)
        assert g and g["id"] == o["id"] and g["session_key"] is None and g["work_subdir"] == f"projects/roan/{o['id']}"
        done(b, g)
        print("closed: waiting steps fail with SESSION_CLOSED, the running one finishes, new ones are refused (409); "
              "a project without an open session runs its orders as ordinary tasks under projects/<project>/")

        # -- archive
        assert c.post("/v1/projects/p3/archive", headers=KEY).json()["archived"] is True
        r = submit(KEY, status=409, project="p3"); assert ec(r) == "PROJECT_ARCHIVED"
        assert ec(mk("p3", "more", b[0], status=409)) == "PROJECT_ARCHIVED"

        # -- an old client: nothing changes
        o1 = submit(KEY, session_key="old-style")
        g = lease(a) or lease(b)
        assert g and g["id"] == o1["id"] and g["session_key"] == "old-style" and "work_subdir" not in g
        assert c.get(f"/v1/tasks/{o1['id']}", headers=KEY).json()["project"] == "default"
        w = c.get("/v1/workers", headers=KEY).json()["workers"]
        assert {(s_["project"], s_["name"]) for x in w for s_ in x["project_sessions"]} == {("p2", "p2-work1"), ("p2", "roan-work1"), ("p3", "p3-work1")}
        wr = c.get("/v1/workers", headers=roan).json()["workers"]
        assert all(not x["running_tasks"] and not x["project_sessions"] for x in wr) and sum(x["running"] for x in wr) == 1, \
            "a project key sees the machines and their load, not other projects' tasks or sessions"
        # the 7-day session clean-up leaves project sessions alone
        appmod.db.run("UPDATE sessions SET updated_at='2020-01-01T00:00:00.000000Z'")
        appmod.db.run("UPDATE tasks SET created_at='2020-01-01T00:00:00.000000Z' WHERE session_key LIKE 'ps:%'")
        c.post("/w/sessions/expire", headers=a[1], json={"worker_id": a[0], "max_age_days": 7})
        assert appmod.db.one("SELECT 1 FROM sessions WHERE session_key='ps:roan/roan-work1'"), "a project session expired"
        print("old clients: no project named -> default, same lease as before (no work_subdir), session_key works as it did")

        # -- MCP, ar.py, the worker's directory rule
        tools = {t_["name"]: t_ for t_ in c.post("/mcp", headers=roan | MCP_H,
                                               json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"]["tools"]}
        assert {"project", "session"} <= set(tools["submit_task"]["inputSchema"]["properties"])
        assert "project" in tools["list_tasks"]["inputSchema"]["properties"] and {"list_projects", "list_project_sessions"} <= set(tools)

        def call(h, name, args):
            r = c.post("/mcp", headers=h | MCP_H,
                       json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}}).json()["result"]
            if not r.get("isError") and "structuredContent" not in r:
                r["structuredContent"] = json.loads(r["content"][0]["text"])
            return r
        r = call(roan, "submit_task", {"prompt": "经 MCP"})
        assert not r.get("isError") and r["structuredContent"]["project"] == "roan", r
        c.post(f"/v1/tasks/{r['structuredContent']['id']}/cancel", headers=roan)
        r = call(roan, "submit_task", {"prompt": "x", "session": "p2/p2-work1"})
        assert r.get("isError") and "PROJECT_MISMATCH" in str(r["content"]), r
        r = call(roan, "list_tasks", {"limit": 100})
        assert {x["project"] for x in r["structuredContent"]["tasks"]} == {"roan"}
        assert [x["name"] for x in call(roan, "list_projects", {})["structuredContent"]["projects"]] == ["roan"]
        assert {x["project"] for x in call(p2k, "list_project_sessions", {})["structuredContent"]["sessions"]} == {"p2"}
        helptext = subprocess.run([sys.executable, str(ROOT / "ar.py"), "submit", "--help"], capture_output=True, text=True).stdout
        assert "--project " in helptext and "--project-session" in helptext
        from worker.main import safe_subdir
        assert safe_subdir("projects/roan/roan-work1") == "projects/roan/roan-work1"
        for bad in ("../x", "projects/../x", "projects/a/../../b", "/etc/x", "projects/a", "projects/a/b/c", "projects/.a/b",
                    "other/a/b", "projects/a/b c", "projects/a/b\n", None, 5, ""):
            assert safe_subdir(bad) == "", bad
        page = chinese((ROOT / "server" / "static" / "admin.html").read_text())
        for needle in ('id="projSel"', 'id="projForm"', 'id="psessCard"', 'id="psNew"', 'id="psForm"', 'id="sessions"',
                       'id="cProj"', 'api("/v1/projects")', 'api("/v1/project-sessions")', '"本项目固定会话"', '"发给：项目内自动"',
                       'body.project = curProject', 'body.session = to.psession', 'q.set("project", curProject)',
                       '<span>编号</span><span>名称 · 职责</span><span>内部地址</span><span>位置</span><span>状态</span><span>积压</span><span>最近活动</span>',
                       '/staff/" +', "固定会话："):
            assert needle in page, needle
        assert 'id="projNew"' not in page and "projNew" not in page, "the old standalone ＋ beside 选择项目 is removed"
        menu = page.split('<nav id="menu"', 1)[1].split('</nav>', 1)[0]
        assert menu.index('id="projBox"') < menu.index('data-v="overview"'), "the project switch is on top of the menu"
        assert page.index('id="psessCard"') < page.index('id="idleStaff"') < page.index("</main>"), "idle employees stay below"
        print("MCP submit_task(project, session), list_tasks(project), list_projects, list_project_sessions follow the "
              "key's project; ar.py submit --project / --project-session; the worker takes only projects/<p>/<name>; "
              "/admin: the project switch on top of the menu, 项目会话 with 新建会话 above the inbox sessions, the "
              "project's sessions in 发给, a key's project in 成员与接入")

    print("\nSTD-23 projects test: ok")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__]))
