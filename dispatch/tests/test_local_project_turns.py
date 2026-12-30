"""Browser-only local projects. Real routes, disposable members, fake S3 and two worker identities."""
import hashlib
import json

import httpx

from test_local_snapshot_api import FEATURE, NAME, enable, poll, upgrade
from test_task_result_usage import ADMIN, ONE, TWO, WORKER, complete, runtime, upload_output  # noqa: F401

PATH = "/v1/me/local-snapshot/turns"
OUTPUT = "roan-changes-v1.json"
CAPS = ["attachments", FEATURE]


def member(s, who):
    email = who + "@example.org"
    s.db.run("INSERT INTO members(project,email,name,role,created_at) VALUES(?,?,?,?,?)",
             s.project(), email, who, "member", s.now())
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(who), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + who, "X-AR-Session": "1"}


def setup(s, c, *, enabled=True):
    me, other = member(s, "alice"), member(s, "bob")
    for project in ("demo", "newer"):
        r = c.post("/v1/projects", headers=me, json=dict(name=project, default_repo="owner/repo",
                                                         default_base_ref="main", default_push=True))
        assert r.status_code == 201, r.text
    s.db.run("INSERT INTO member_projects(project,email,pname) VALUES(?,?,?)", s.project(), "bob@example.org", "demo")
    upgrade(c)
    if enabled:
        enable(c)
    return me, other


def upload(c, auth, key, text, project=None):
    data = json.dumps(dict(version=1, id=key * 32, files=[dict(path="main.py", text=text)])).encode()
    r = c.post("/v1/attachments", headers=auth, json=dict(name=NAME, size=len(data), mime="application/json",
               sha256=hashlib.sha256(data).hexdigest(), snapshot_file_count=1,
               snapshot_max_file_bytes=len(text.encode()), snapshot_project=project))
    assert r.status_code == 201, r.text
    a = r.json()
    assert httpx.put(a["upload"]["url"], content=data, headers=a["upload"]["headers"]).is_success
    r = c.post("/v1/attachments/" + a["id"] + "/complete", headers=auth, json={})
    assert r.is_success, r.text
    return a["id"]


def first(c, me):
    return dict(name="示例项目", project="demo", prompt="first instruction", idempotency_key="turn-a",
                attachment_id=upload(c, me, "a", "x=1"))


def submit(c, me, body, status=201):
    r = c.post(PATH, headers=me, json=body)
    assert r.status_code == status, r.text
    return r.json()


def finish(c, t, host, key, text):
    delta = json.dumps(dict(version=1, id=key * 32, changes=[dict(path="main.py", text=text)])).encode()
    upload_output(c, t["id"], host, OUTPUT, delta, "application/json")
    complete(c, t["id"], host, result={"final_text": "changed to " + text})


def test_named_session_and_worker_switch(runtime):
    s, c, _ = runtime
    me, other = setup(s, c)
    # A previously opened named session sits on the older, incompatible worker.
    r = c.post("/v1/projects/demo/sessions", headers=ADMIN, json=dict(name="busy", display_name="demo-coder", role="coder", worker_id=ONE, adapter="codex"))
    assert r.is_success, r.text
    body = first(c, me)
    a = submit(c, me, body)
    assert a["name"] == "示例项目" and a["status"] == "queued"
    assert submit(c, me, body, 200)["id"] == a["id"]
    submit(c, me, body | dict(prompt="different"), 409)
    assert poll(c, ONE, CAPS) is None
    t = poll(c, TWO, CAPS)
    assert t and t["id"] == a["id"] and not t["session_key"] and not t["repo"] and not t.get("push")
    finish(c, t, TWO, "a", "x=2")
    url = PATH + "/" + a["binding"]
    files = url + "/files?project=demo&version=" + a["version"]
    doc = c.get(files, headers=me).json()
    assert doc["input"]["files"][0]["text"] == "x=1" and doc["output"]["changes"][0]["text"] == "x=2"
    for link in (files, url + "?project=demo", "/v1/tasks/" + t["id"], "/v1/tasks/" + t["id"] + "/result"):
        assert c.get(link, headers=other).status_code == 404
    # An identically named colleague has project access, but no grant to the original folder.
    s.db.run("UPDATE members SET name='alice' WHERE email='bob@example.org'")
    mine = c.get("/v1/tasks/" + t["id"], headers=me).json()
    assert mine["local_binding"] == a["binding"]
    assert c.get(mine["outputs"][0]["download_path"], headers=other).status_code == 404
    assert not any(row["task_id"] == t["id"] for row in c.get("/v1/events", headers=other).json()["events"])
    assert any(row["task_id"] == t["id"] for row in c.get("/v1/events", headers=me).json()["events"])
    assert not any(row["id"] == t["id"] for row in c.get("/v1/tasks?project=demo", headers=other).json()["tasks"])
    board = "/v1/projects/demo/board"
    for viewer, expected in ((me, True), (other, False)):
        view = c.get(board, headers=viewer)
        assert view.is_success, view.text
        assert (t["id"] in view.text) is expected
    assert c.get(url + "?project=newer", headers=me).status_code == 404
    next_step = dict(project="demo", prompt="second instruction", binding=a["binding"], version=a["version"],
                     attachment_id=upload(c, me, "b", "x=2"), idempotency_key="turn-b")
    submit(c, other, next_step, 404)
    submit(c, me, next_step | dict(project="newer"), 404)
    assert submit(c, me, next_step | dict(version="f"*32), 409)["error_code"] == "LOCAL_SNAPSHOT_STALE"
    assert submit(c, me, next_step | dict(attachment_id=upload(c, me, "c", "old")), 409)["error_code"] == "LOCAL_SNAPSHOT_STALE"
    b = submit(c, me, next_step)
    assert b["binding"] == a["binding"] and b["version"] != a["version"]
    assert submit(c, me, next_step, 200)["id"] == b["id"]
    assert submit(c, me, next_step | dict(idempotency_key="other"), 409)["error_code"] == "LOCAL_SNAPSHOT_STALE"
    assert c.post("/w/register", headers=WORKER, json=dict(host="one", name="w", max_concurrency=2,
                  adapters=["claude_code", "codex"], features=CAPS)).is_success
    s.db.run("UPDATE workers SET status='offline' WHERE id=?", TWO)
    t = poll(c, ONE, CAPS)
    assert t and t["id"] == b["id"] and not t["session_key"] and not t.get("native_session_id")
    assert "first instruction" in t["prompt"] and "changed to x=2" in t["prompt"] and "second instruction" in t["prompt"]
    assert httpx.get(t["attachments"][0]["url"]).json()["files"][0]["text"] == "x=2"
    finish(c, t, ONE, "b", "x=3")
    history = c.get(url + "?project=demo", headers=me).json()["history"]
    assert [x["final_text"] for x in history] == ["changed to x=2", "changed to x=3"]
    assert c.get(files, headers=me).json() == doc
    s.db.run("DELETE FROM member_projects WHERE pname='demo' AND email='alice@example.org'")
    assert c.get(files, headers=me).status_code in (403, 404)


def test_only_web_session_no_caller_supplied_key(runtime):
    s, c, _ = runtime
    me, other = setup(s, c)
    body = first(c, me)
    submit(c, ADMIN, body, 403)
    submit(c, other, body, 403)
    for field in ("repo", "session_key", "continue_from", "workdir"):
        submit(c, me, body | {field: "bad"}, 422)
    for name in ("../folder", "C:/src", "D:\\files", "..", " "):
        assert c.post(PATH, headers=me, json=body | {"name": name}).status_code in (400, 422)
    a = submit(c, me, body)
    assert c.get(PATH + "/" + a["binding"] + "?project=demo", headers=me).status_code == 200
    s.db.run("UPDATE members SET instance_id='other-instance' WHERE email='alice@example.org'")
    assert c.get(PATH + "/" + a["binding"] + "?project=demo", headers=me).status_code == 404
    assert poll(c, TWO, CAPS) is None
    assert s.db.one("SELECT status FROM tasks WHERE id=?", a["id"])["status"] == "failed"


def test_repeat_during_storage_check_creates_one_turn(runtime, monkeypatch):
    """The same request completes in another request handler while the first is reading storage."""
    s, c, _ = runtime
    me, _ = setup(s, c)
    a = submit(c, me, first(c, me))
    finish(c, poll(c, TWO, CAPS), TWO, "a", "x=2")
    body = dict(project="demo", prompt="follow-up", binding=a["binding"], version=a["version"],
                attachment_id=upload(c, me, "b", "x=2"), idempotency_key="turn-b")
    original = s.local_projects.check_next
    completed = []

    def interleave(module, previous, draft):
        monkeypatch.setattr(s.local_projects, "check_next", original)
        completed.append(submit(c, me, body))
        return original(module, previous, draft)

    monkeypatch.setattr(s.local_projects, "check_next", interleave)
    replay = submit(c, me, body, 200)
    assert completed == [replay]
    rows = s.db.all("SELECT tid FROM local_project_turns WHERE binding=? ORDER BY seq", a["binding"])
    assert [row["tid"] for row in rows] == [a["id"], replay["id"]]


def test_resume_only_last_success_after_failure_and_cancel(runtime):
    s, c, _ = runtime
    me, _ = setup(s, c)
    a = submit(c, me, first(c, me))
    finish(c, poll(c, TWO, CAPS), TWO, "a", "x=2")
    url = PATH + "/" + a["binding"] + "?project=demo"

    def follow(key):
        return dict(project="demo", prompt="turn " + key, binding=a["binding"], version=a["version"],
                    attachment_id=upload(c, me, key, "x=2", "demo"), idempotency_key="turn-" + key)

    b = submit(c, me, follow("b"))
    assert poll(c, TWO, CAPS)["id"] == b["id"]
    complete(c, b["id"], TWO, status="failed", error_msg="simulated failure")
    view = c.get(url, headers=me).json()
    assert view["version"] == b["version"] and view["resume_version"] == a["version"]
    retry = follow("c")
    submit(c, me, retry | {"version": b["version"]}, 409)
    cancelled = submit(c, me, retry)
    assert c.get(url, headers=me).json()["resume_version"] is None
    assert c.post("/v1/tasks/" + cancelled["id"] + "/cancel", headers=me).is_success
    view = c.get(url, headers=me).json()
    assert view["resume_version"] == a["version"] and view["status"] == "cancelled"
    body = follow("d")
    d = submit(c, me, body)
    assert submit(c, me, body, 200)["id"] == d["id"]
    assert s.db.one("SELECT parent FROM local_project_turns WHERE tid=?", d["id"])["parent"] == a["version"]
    task = poll(c, TWO, CAPS)
    assert "first instruction" in task["prompt"] and "turn b" not in task["prompt"] and "turn c" not in task["prompt"]
    finish(c, task, TWO, "d", "x=3")
    view = c.get(url, headers=me).json()
    assert not view["resume_version"] and view["version"] == d["version"]
    assert [row["status"] for row in view["history"]] == ["succeeded", "failed", "cancelled", "succeeded"]
    submit(c, me, follow("e"), 409)


def test_no_resumption_without_success(runtime):
    s, c, _ = runtime
    me, _ = setup(s, c)
    a = submit(c, me, first(c, me))
    assert c.post("/v1/tasks/" + a["id"] + "/cancel", headers=me).is_success
    url = PATH + "/" + a["binding"] + "?project=demo"
    assert c.get(url, headers=me).json()["resume_version"] is None
    submit(c, me, dict(project="demo", prompt="retry", binding=a["binding"], version=a["version"],
                       attachment_id=upload(c, me, "b", "x=1"), idempotency_key="turn-b"), 409)
