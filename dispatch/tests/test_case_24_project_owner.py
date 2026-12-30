"""项目负责人, a signed-in /admin member who manages only the projects they were given.

  .venv/bin/python tests/test_case_24_project_owner.py

An admin invites a member with role owner and one or more projects (member_projects). Signed in by email like
anyone else, that member sees, sends and manages inside those projects only: tasks, tickets, project sessions
and client keys (接入方). The server enforces it on every request; nothing here depends on what the page hides.
an earlier change also limits signed-in members to their assigned projects. Local fake SES only.
"""
import re
import sys
import time
from pathlib import Path
from page_source import chinese

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from fake_ses import FakeSES  # noqa: E402

ACCESS, SECRET = "AKSESTEST0000000024", "ses/SECRET+never-print-std24"
ADMIN, OWNER, OWNER2, PLAIN = "boss@example.com", "lead@example.com", "two@example.com", "plain@example.com"
from fastapi.testclient import TestClient  # noqa: E402

from server import app as appmod  # noqa: E402

from test_case_1_sessions import KEY, std_server  # noqa: E402, F401
W = {"X-AR-Session": "1"}
TLS = {"X-Forwarded-Proto": "https"}   # a connect command is only made over https


def ec(r) -> str:
    j = r.json()
    return (j.get("detail") if isinstance(j.get("detail"), dict) else j).get("error_code")


def login(ses, email: str) -> TestClient:
    c = TestClient(appmod.app)
    appmod.db.run("UPDATE login_codes SET created_at=? WHERE email=?", appmod.now(-3700), email)
    n = len(ses.sent)
    assert c.post("/v1/auth/code", json={"email": email}).status_code == 200
    for _ in range(200):
        if len(ses.sent) > n:
            break
        time.sleep(0.02)
    code = re.search(r"\b(\d{6})\b", ses.sent[n]["subject"]).group(1)
    r = c.post("/v1/auth/verify", json={"email": email, "code": code})
    assert r.status_code == 200, r.text
    return c


def test_project_owner(std_server, monkeypatch, request):
    ses = FakeSES(ACCESS, SECRET)
    request.addfinalizer(ses.close)
    creds = std_server / "ses.env"
    creds.write_text(f"AWS_ACCESS_KEY_ID={ACCESS}\nAWS_SECRET_ACCESS_KEY={SECRET}\n")
    monkeypatch.setenv("AGENT_RUNTIME_SES_ENDPOINT", ses.endpoint)
    monkeypatch.setenv("AGENT_RUNTIME_SES_CREDS", str(creds))
    monkeypatch.setenv("AGENT_RUNTIME_INITIAL_ADMINS", ADMIN)
    monkeypatch.setenv("AGENT_RUNTIME_INITIAL_ADMIN_NAME", "Boss")
    with TestClient(appmod.app) as c:
        def add(name, host, adapters):
            r = c.post("/v1/enroll", headers=KEY, json={})
            tok = c.post("/w/enroll", json={"code": r.json()["code"], "name": name, "host": host}).json()["worker_token"]
            h = {"Authorization": "Bearer " + tok}
            r = c.post("/w/register", headers=h, json={"name": name, "host": host, "adapters": adapters,
                                                       "max_concurrency": 2, "features": ["attachments", "prep", "subdir"]})
            return r.json()["worker_id"], h

        wa = add("a", "m-a", ["claude_code", "codex"])
        for p in ("roan", "redalert", "p3"):
            assert c.post("/v1/projects", headers=KEY, json={"name": p}).status_code == 201
        assert c.post("/v1/projects/roan/sessions", headers=KEY,
                      json={"role": "review", "display_name": "roan-review-1", "name": "roan-work1", "worker": wa[0], "adapter": "codex"}).status_code == 201
        r = c.post("/v1/clients", headers=KEY, json={"name": "roan Coordinator", "client": "program", "project": "roan"})
        roan_key_id, roan_h = r.json()["id"], {"Authorization": "Bearer " + r.json()["key"]}
        free_key_id = c.post("/v1/clients", headers=KEY, json={"name": "总控", "client": "program"}).json()["id"]
        roan_task = c.post("/v1/tasks", headers=roan_h, json={"prompt": "roan work"}).json()["id"]
        default_task = c.post("/v1/tasks", headers=KEY, json={"prompt": "old client"}).json()["id"]
        assert c.post("/v1/tasks", headers=roan_h, json={"prompt": "t", "kind": "inbox", "target": "desk"}).status_code == 201

        # -- the admin invites a 项目负责人: the role needs its projects, and they must exist
        ac = login(ses, ADMIN)
        assert ac.get("/v1/me").json() == {"email": ADMIN, "name": "Boss", "role": "admin", "via": "session", "ide_authorized": False,
                                            "role_label": "管理员", "ui_lang": None}          # an admin's own answer is unchanged
        r = ac.post("/v1/members", headers=W, json={"email": OWNER, "role": "owner", "name": "小红"})
        assert r.status_code == 400 and ec(r) == "PROJECT_REQUIRED", r.text
        r = ac.post("/v1/members", headers=W, json={"email": OWNER, "role": "owner", "projects": ["nope"]})
        assert r.status_code == 404 and ec(r) == "UNKNOWN_PROJECT", r.text
        assert not appmod.db.one("SELECT 1 FROM members WHERE email=?", OWNER)       # nothing half made
        r = ac.post("/v1/members", headers=W, json={"email": OWNER, "role": "owner", "name": "小红", "projects": ["redalert"]})
        assert r.status_code == 201 and r.json()["role_label"] == "项目负责人" and r.json()["projects"] == ["redalert"], r.text
        assert "项目负责人" in ses.sent[-1]["text"] + ses.sent[-1]["subject"] or r.json()["invited"]
        assert ac.post("/v1/members", headers=W, json={"email": PLAIN, "role": "member"}).status_code == 201
        rows = {m["email"]: m for m in ac.get("/v1/members").json()["members"]}
        assert rows[OWNER]["projects"] == ["redalert"] and rows[PLAIN]["projects"] == [] and "projects" not in rows[ADMIN]

        # -- signed in: only redalert
        oc = login(ses, OWNER)
        assert oc.get("/v1/me").json()["name"] == OWNER.split("@")[0]   # the admin's 小红 was not kept
        assert oc.post("/v1/me/profile", headers=W, json={"name": "小红"}).json()["name"] == "小红"   # set by them
        me = oc.get("/v1/me").json()
        assert me["role"] == "member" and me["role_label"] == "成员" and me["projects"] == ["redalert"], me
        assert me["attach_limits"]["max_mb"] > 0
        assert [(p["name"], p["my_role"]) for p in oc.get("/v1/projects").json()["projects"]] == [("redalert", "owner")]
        for path in ("/v1/tasks?project=roan", "/v1/facets?project=roan", "/v1/stats?project=default",
                     "/v1/inbox?project=roan", "/v1/projects/roan/sessions"):
            r = oc.get(path)
            assert r.status_code == 403 and ec(r) == "PROJECT_FORBIDDEN", (path, r.status_code, r.text)
        assert oc.get("/v1/tasks").json()["tasks"] == [] and oc.get("/v1/project-sessions").json()["sessions"] == []
        assert oc.get("/v1/inbox").json()["targets"] == []                      # roan's ticket to desk is not theirs
        assert oc.get("/v1/inbox/desk").json()["tasks"] == []
        for tid in (roan_task, default_task):                                  # another project's task does not exist
            for method, path in (("get", f"/v1/tasks/{tid}"), ("get", f"/v1/tasks/{tid}/result"),
                                 ("get", f"/v1/tasks/{tid}/events/recent"), ("post", f"/v1/tasks/{tid}/cancel"),
                                 ("post", f"/v1/tasks/{tid}/messages")):
                r = getattr(oc, method)(path, headers=W, **({"json": {"prompt": "x"}} if method == "post" else {}))
                assert r.status_code == 404, (path, r.status_code, r.text)
        assert appmod.db.one("SELECT status FROM tasks WHERE id=?", roan_task)["status"] == "queued"

        # -- 接入方: issue inside redalert; never without a project, never another's
        r = oc.post("/v1/clients", headers=W, json={"name": "redalert Coordinator", "kind": "submitter", "client": "program"})
        assert r.status_code == 201 and r.json()["project"] == "redalert" and r.json()["key"].startswith("ark_c_"), r.text
        ra_key_id, ra_h = r.json()["id"], {"Authorization": "Bearer " + r.json()["key"]}
        assert c.get("/v1/me", headers=ra_h).json()["project"] == "redalert"   # the key itself is bound
        r = oc.post("/v1/clients", headers=W, json={"name": "redalert 副Coordinator", "client": "program", "project": "redalert"})
        assert r.status_code == 201 and r.json()["project"] == "redalert"
        for body in ({"project": None}, {"project": ""}, {"project": "roan"}, {"project": "default"}, {"project": "nope"}):
            r = oc.post("/v1/clients", headers=W, json={"name": "x", "client": "program"} | body)
            assert r.status_code == 403 and ec(r) == "PROJECT_FORBIDDEN", (body, r.status_code, r.text)
            r = oc.post("/v1/connect", headers=W | TLS, json={"name": "x", "client_type": "claude_code"} | body)
            assert r.status_code == 403 and ec(r) == "PROJECT_FORBIDDEN", (body, r.status_code, r.text)
        assert not appmod.db.one("SELECT 1 FROM client_keys WHERE name='x'")
        r = oc.post("/v1/connect", headers=W | TLS, json={"name": "redalert-s1", "kind": "session", "client_type": "claude_code"})
        assert r.status_code == 201 and r.json()["project"] == "redalert" and "--code" in r.json()["command"], r.text
        assert oc.get("/v1/connect/" + r.json()["id"]).json()["state"] == "waiting"
        assert oc.get("/v1/connect/options").status_code == 200
        admin_code = c.post("/v1/connect", headers=KEY | TLS, json={"name": "roan-s1", "kind": "session",
                                                              "client_type": "claude_code", "project": "roan"}).json()
        r = oc.get("/v1/connect/" + admin_code["id"])
        assert r.status_code == 403 and ec(r) == "PROJECT_FORBIDDEN"
        # the same name as roan's unused command: the owner's new one does not void roan's
        assert oc.post("/v1/connect", headers=W | TLS, json={"name": "roan-s1", "kind": "session",
                                                       "client_type": "claude_code"}).json()["superseded"] == 0
        assert c.get("/v1/connect/" + admin_code["id"], headers=KEY).json()["state"] == "waiting"
        r = oc.post("/v1/clients", headers=W, json={"name": "x", "kind": "admin", "client": "program"})
        assert r.status_code == 400 and ec(r) == "BAD_KIND"                    # only 下单方 / 会话 exist

        names = {k["name"]: k for k in oc.get("/v1/clients").json()["clients"]}
        assert set(names) == {"redalert Coordinator", "redalert 副Coordinator"}, set(names)   # no roan key, no key without a project
        assert all(k["project"] == "redalert" and "key" not in k and "key_hash" not in k for k in names.values())
        for kid in (roan_key_id, free_key_id):
            r = oc.post(f"/v1/clients/{kid}/revoke", headers=W)
            assert r.status_code == 403 and ec(r) == "PROJECT_FORBIDDEN", r.text
            assert oc.delete(f"/v1/clients/{kid}", headers=W).status_code == 403
        assert c.get("/v1/me", headers=roan_h).status_code == 200              # roan's key still works
        r = oc.post(f"/v1/clients/{names['redalert 副Coordinator']['id']}/revoke", headers=W)
        assert r.status_code == 200 and r.json()["status"] == "revoked"
        assert oc.delete(f"/v1/clients/{names['redalert 副Coordinator']['id']}", headers=W).status_code == 200

        # -- settings, members, devices, project management: 403
        for method, path, body in (
                ("get", "/v1/members", None), ("post", "/v1/members", {"email": "x@example.com"}),
                ("patch", f"/v1/members/{OWNER}", {"role": "admin"}), ("patch", f"/v1/members/{OWNER}", {"projects": ["roan"]}),
                ("delete", f"/v1/members/{PLAIN}", None),
                ("get", "/v1/settings/attachments", None), ("put", "/v1/settings/attachments", {"ttl_days": 3}),
                ("post", "/v1/projects/redalert/archive", None),
                ("post", "/v1/enroll", {}), ("patch", "/v1/machines/m-a", {"note": "x"}),
                ("patch", f"/v1/workers/{wa[0]}", {"wnum": 2}), ("put", "/v1/usage/m-a/codex", {"mode": "subscription"}),
                ("post", f"/v1/workers/{wa[0]}/revoke", None), ("post", f"/v1/workers/{wa[0]}/remove", None),
                ("get", "/v1/machines", None), ("get", "/v1/drain", None), ("put", "/v1/drain", {"on": True})):
            r = getattr(oc, method)(path, headers=W, **({"json": body} if body is not None else {}))
            assert r.status_code == 403 and ec(r) == "ADMIN_ONLY", (method, path, r.status_code, r.text)
        assert appmod.db.one("SELECT role FROM members WHERE email=?", OWNER)["role"] == "owner"
        assert c.get("/v1/workers", headers=KEY).json()["workers"][0]["status"] != "revoked"

        # devices: a read-only list, nothing about tokens or accounts' details
        ws = oc.get("/v1/workers").json()
        assert set(ws) == {"workers"} and len(ws["workers"]) == 1, ws.keys()
        w0 = ws["workers"][0]
        assert w0["id"] == wa[0] and w0["adapters"] == ["claude_code", "codex"] and w0["project_sessions"] == []
        blob = str(ws)
        for word in ("token", "account_raw", "base_host", "platform", "note", "code_sha", "version", "quota", "auto", "manual"):
            assert word not in blob, word
        full = c.get("/v1/workers", headers=KEY).json()
        assert "shared_token" in full and "token" in full["workers"][0]          # an admin's list is as before
        assert [s["name"] for s in full["workers"][0]["project_sessions"]] == ["roan-work1"]

        # -- sessions and orders inside redalert
        r = oc.post("/v1/projects/redalert/sessions", headers=W, json={"role": "review", "display_name": "ra-review-1", "name": "ra-work1", "worker": wa[0], "adapter": "claude_code"})
        assert r.status_code == 201 and r.json()["full_name"] == "redalert/ra-work1", r.text
        r = oc.post("/v1/projects/roan/sessions", headers=W, json={"role": "review", "display_name": "roan-review-2", "name": "sneak", "worker": wa[0], "adapter": "codex"})
        assert r.status_code == 403 and ec(r) == "PROJECT_FORBIDDEN"
        r = oc.post("/v1/projects/roan/sessions/roan-work1/close", headers=W)
        assert r.status_code == 403 and ec(r) == "ADMIN_ONLY"
        assert [s["full_name"] for s in oc.get("/v1/project-sessions").json()["sessions"]] == ["redalert/ra-work1"]
        assert [s["name"] for s in oc.get("/v1/workers").json()["workers"][0]["project_sessions"]] == ["ra-work1"]

        t1 = oc.post("/v1/tasks", headers=W, json={"prompt": "build the map"})             # no project named: theirs
        assert t1.status_code == 201 and t1.json()["project"] == "redalert" and t1.json()["submitter"] == "小红", t1.text
        t2 = oc.post("/v1/tasks", headers=W, json={"prompt": "next", "project": "redalert", "session": "ra-work1"})
        assert t2.status_code == 201 and t2.json()["psession"] == "ra-work1", t2.text
        for body in ({"project": "roan"}, {"project": "default"}, {"session": "roan/roan-work1"}):
            r = oc.post("/v1/tasks", headers=W, json={"prompt": "x"} | body)
            assert r.status_code == 403 and ec(r) == "PROJECT_FORBIDDEN", (body, r.status_code, r.text)
        ids = {t["id"] for t in oc.get("/v1/tasks").json()["tasks"]}
        assert ids == {t1.json()["id"], t2.json()["id"]}, ids
        assert oc.get("/v1/stats").json()["queued"] == 2
        assert {s["name"] for s in oc.get("/v1/facets").json()["submitters"]} == {"小红"}
        assert oc.post(f"/v1/tasks/{t1.json()['id']}/cancel", headers=W).status_code == 200
        r = oc.post("/v1/projects/redalert/sessions/ra-work1/close", headers=W)
        assert r.status_code == 200 and r.json()["state"] == "closed"
        # the key they issued works in redalert and nowhere else
        assert c.post("/v1/tasks", headers=ra_h, json={"prompt": "from Coordinator"}).json()["project"] == "redalert"
        assert c.post("/v1/tasks", headers=ra_h, json={"prompt": "x", "project": "roan"}).status_code == 400

        # -- several projects: no guessing; the grant follows the role; removal ends it
        r = ac.post("/v1/members", headers=W, json={"email": OWNER2, "role": "owner", "projects": ["redalert", "p3"]})
        assert r.status_code == 201 and r.json()["projects"] == ["p3", "redalert"]
        o2 = login(ses, OWNER2)
        assert [p["name"] for p in o2.get("/v1/projects").json()["projects"]] == ["p3", "redalert"]
        r = o2.post("/v1/tasks", headers=W, json={"prompt": "which?"})
        assert r.status_code == 403 and ec(r) == "PROJECT_FORBIDDEN"
        # Only p3 lacks a lead when OWNER2 joins. Redalert remains OWNER's.
        assert o2.post("/v1/clients", headers=W, json={"name": "k", "client": "program"}).json()["project"] == "p3"
        forbidden = o2.post("/v1/clients", headers=W, json={"name": "k", "client": "program", "project": "redalert"})
        assert forbidden.status_code == 403 and ec(forbidden) == "PROJECT_FORBIDDEN"
        assert o2.post("/v1/tasks", headers=W, json={"prompt": "p3 work", "project": "p3"}).json()["project"] == "p3"
        assert o2.post("/v1/clients", headers=W, json={"name": "p3 Coordinator", "client": "program", "project": "p3"}).status_code == 201
        assert {t["project"] for t in o2.get("/v1/tasks").json()["tasks"]} == {"p3", "redalert"}
        r = ac.patch(f"/v1/members/{OWNER2}", headers=W, json={"projects": ["p3"]})
        assert r.status_code == 200 and r.json()["projects"] == ["p3"]
        assert o2.get("/v1/me").json()["projects"] == ["p3"]                    # at once, the same session
        assert {t["project"] for t in o2.get("/v1/tasks").json()["tasks"]} == {"p3"}
        assert o2.get("/v1/tasks?project=redalert").status_code == 403
        r = ac.patch(f"/v1/members/{PLAIN}", headers=W, json={"role": "owner"})
        assert r.status_code == 400 and ec(r) == "PROJECT_REQUIRED"              # becoming one needs projects
        assert ac.patch(f"/v1/members/{OWNER2}", headers=W, json={"role": "member"}).status_code == 200
        assert not appmod.db.all("SELECT 1 FROM member_projects WHERE email=?", OWNER2)
        assert o2.get("/v1/me").json()["projects"] == [] and o2.get("/v1/projects").json()["projects"] == []
        assert ac.patch(f"/v1/members/{OWNER2}", headers=W, json={"role": "owner", "projects": ["p3"]}).status_code == 200
        assert ac.delete(f"/v1/members/{OWNER2}", headers=W).status_code == 200
        assert o2.get("/v1/me").status_code == 401 and not appmod.db.all("SELECT 1 FROM member_projects WHERE email=?", OWNER2)
        # an owner whose every project was taken away sees nothing (never everything)
        assert ac.patch(f"/v1/members/{OWNER}", headers=W, json={"role": "member", "projects": []}).status_code == 200
        assert oc.get("/v1/tasks").json()["tasks"] == [] and oc.get("/v1/projects").json()["projects"] == []
        assert oc.get("/v1/clients").status_code == 403 and oc.get("/v1/stats").json()["queued"] == 0
        assert oc.post("/v1/tasks", headers=W, json={"prompt": "x"}).status_code == 403
        assert ac.patch(f"/v1/members/{OWNER}", headers=W, json={"role": "owner", "projects": ["redalert"]}).status_code == 200

        # -- an unassigned member sees no projects and still cannot manage clients
        pc = login(ses, PLAIN)
        me = pc.get("/v1/me").json()
        assert me.pop("attach_limits")["max_mb"] > 0
        assert me == {"email": PLAIN, "name": "plain", "role": "member", "via": "session", "ide_authorized": False,
                      "role_label": "成员", "projects": [], "ui_lang": None}
        assert pc.get("/v1/projects").json()["projects"] == [] and pc.get(f"/v1/tasks/{roan_task}").status_code == 404
        assert pc.get("/v1/tasks?project=roan").status_code == 403 and pc.get("/v1/workers").json() == {"workers": []}
        assert pc.get("/v1/settings/attachments").status_code == 403 and pc.get("/v1/drain").status_code == 403
        for method, path in (("get", "/v1/clients"), ("get", "/v1/members"), ("get", "/v1/connect/options")):
            r = getattr(pc, method)(path)
            assert r.status_code == 403 and ec(r) == "ADMIN_ONLY", (path, r.text)
        assert pc.post("/v1/clients", headers=W, json={"name": "k", "client": "program"}).status_code == 403
        assert c.get("/v1/clients", headers=roan_h).status_code == 403          # a key is never a manager
        assert c.post("/v1/clients", headers=ra_h, json={"name": "k", "client": "program"}).status_code == 403
        every = c.get("/v1/clients", headers=KEY).json()["clients"]
        assert {"roan Coordinator", "总控", "redalert Coordinator", "p3 Coordinator"} <= {k["name"] for k in every}
        assert len(ac.get("/v1/clients").json()["clients"]) == len(every)
        r = ac.post("/v1/clients", headers=W, json={"name": "不限", "client": "program", "project": None})
        assert r.status_code == 201 and r.json()["project"] == "default"
        assert c.post(f"/v1/clients/{roan_key_id}/revoke", headers=KEY).json()["status"] == "revoked"
        assert len(ac.get("/v1/tasks").json()["tasks"]) == len(c.get("/v1/tasks", headers=KEY).json()["tasks"]) >= 6
        assert appmod.db.one("SELECT project FROM tasks WHERE id=?", default_task)["project"] is None   # stored as before
        assert c.get("/v1/machines", headers=KEY).status_code == 200 and c.get("/v1/drain", headers=KEY).status_code == 200

        # -- an earlier change 补充: nobody changes their own role or removes themselves; the last admin stays one
        ADMIN_B = "second@example.com"
        r = ac.patch(f"/v1/members/{ADMIN}", headers=W, json={"role": "member"})
        assert r.status_code == 409 and ec(r) == "LAST_ADMIN", r.text           # the only admin: as before
        assert ac.delete(f"/v1/members/{ADMIN}", headers=W).status_code == 409
        assert ac.post("/v1/members", headers=W, json={"email": ADMIN_B, "role": "admin", "name": "乙"}).status_code == 201
        for body in ({"role": "member"}, {"role": "owner", "projects": ["redalert"]}):
            r = ac.patch(f"/v1/members/{ADMIN}", headers=W, json=body)            # another admin exists: still not oneself
            assert r.status_code == 409 and ec(r) == "SELF_ROLE_CHANGE", r.text
        r = ac.delete(f"/v1/members/{ADMIN}", headers=W)
        assert r.status_code == 409 and ec(r) == "SELF_ROLE_CHANGE", r.text
        assert appmod.db.one("SELECT role FROM members WHERE email=?", ADMIN)["role"] == "admin"
        assert not appmod.db.all("SELECT 1 FROM member_projects WHERE email=?", ADMIN)
        assert ac.get("/v1/members").status_code == 200                        # and still signed in as an admin
        assert ac.patch(f"/v1/members/{ADMIN}", headers=W, json={"role": "admin", "name": "Boss2"}).json()["name"] == "Boss2"  # own name: fine
        # someone else's role changes as before, both ways; the other admin can demote this one (two remain -> one)
        assert ac.patch(f"/v1/members/{PLAIN}", headers=W, json={"role": "admin"}).json()["role"] == "admin"
        assert ac.patch(f"/v1/members/{PLAIN}", headers=W, json={"role": "member"}).json()["role"] == "member"
        bc = login(ses, ADMIN_B)
        assert bc.patch(f"/v1/members/{ADMIN_B}", headers=W, json={"role": "member"}).status_code == 409
        assert bc.patch(f"/v1/members/{ADMIN}", headers=W, json={"role": "member"}).json()["role"] == "member"
        r = bc.patch(f"/v1/members/{ADMIN_B}", headers=W, json={"role": "member"})
        assert r.status_code == 409 and ec(r) == "LAST_ADMIN", r.text           # now the last one
        assert bc.delete(f"/v1/members/{ADMIN_B}", headers=W).status_code == 409
        assert ac.get("/v1/members").status_code == 403                        # the demoted one: at once
        assert bc.patch(f"/v1/members/{ADMIN}", headers=W, json={"role": "admin"}).json()["role"] == "admin"   # and back
        assert ac.get("/v1/members").status_code == 200
        # the API key is nobody's own row: it can still change any member (the way back if it were ever needed)
        assert c.patch(f"/v1/members/{ADMIN}", headers=KEY, json={"role": "admin"}).status_code == 200

        # signed-in owners can now start a project of their own.
        r = oc.post("/v1/projects", headers=W, json={"name": "mine"})
        assert r.status_code == 201 and r.json()["reserved_slots"] == 0, r.text
        assert "mine" in oc.get("/v1/me").json()["projects"]

        # -- the page: what the owner's view is built from
        page = chinese((ROOT / "server/static/admin.html").read_text(encoding="utf-8"))
        for needle in ('value="owner"', 'id="mProjects"', "项目负责人", 'body.classList.toggle("owner"', "const mayView", 'id="askDlg"', "SELF_ROLE_CHANGE", "仅其他管理员可更改当前账号的角色。"):
            assert needle in page, needle

    print("example-change project owner test: ok")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__]))
