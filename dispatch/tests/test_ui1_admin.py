"""public shell, authenticated data paths and list fields in an isolated scheduler."""
import re

import pytest

from common import config
from test_case_83_dispatch import ADMIN as AUTH, WORKER, lease, runtime, submit  # noqa: F401


@pytest.fixture
def client(runtime):
    _, c = runtime
    tid = submit(c, title="private success marker")
    assert lease(c)["id"] == tid
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER,
               json={"worker_id": "one:w", "status": "succeeded"})
    assert r.is_success, r.text
    cancelled = submit(c, title="private cancelled marker")
    assert c.post(f"/v1/tasks/{cancelled}/cancel").is_success
    submit(c, title="private queued marker")
    # The unauthenticated cases must not inherit the fixture's admin header.
    del c.headers["Authorization"]
    return c


def test_admin_shell_has_no_data(client):
    r = client.get("/admin")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "frame-ancestors 'none'" in r.headers.get("content-security-policy", "")
    directives = set(r.headers["cache-control"].split(", "))
    assert {"private", "no-cache", "max-age=0", "must-revalidate"} <= directives
    if r.headers.get("content-encoding") == "gzip":
        assert "no-transform" in directives
    assert client.get("/admin", headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    assert client.get("/admin?next=workbench").headers["cache-control"] == "no-store"
    html = r.text
    # nothing secret, nothing from the database
    for secret in (config.get("AGENT_RUNTIME_API_KEY"), config.get("AGENT_RUNTIME_WORKER_TOKEN")):
        assert secret and secret not in html
    workers = client.get("/v1/workers", headers=AUTH).json()["workers"]
    tasks = client.get("/v1/tasks?limit=500", headers=AUTH).json()["tasks"]
    assert workers and tasks, "need some data in the DB to make this check meaningful"
    leaks = [w["id"] for w in workers if w["id"] in html] + [t["id"] for t in tasks if t["id"] in html]
    leaks += [t["title"] for t in tasks if t["title"] and len(t["title"]) >= 6 and t["title"] in html]
    assert not leaks, leaks
    assert not re.search(r"\bt_[0-9a-f]{16}\b", html)


def test_v1_requires_key(client):
    tid = client.get("/v1/tasks?limit=1", headers=AUTH).json()["tasks"][0]["id"]
    paths = ["/v1/workers", "/v1/tasks", "/v1/tasks?status=running", f"/v1/tasks/{tid}",
             f"/v1/tasks/{tid}/result", f"/v1/tasks/{tid}/events/recent"]
    for p in paths:
        for hdr in ({}, {"Authorization": "Bearer wrong"}):
            code = client.get(p, headers=hdr).status_code
            assert code == 401, (p, hdr and "wrong key", code)
    assert client.post(f"/v1/tasks/{tid}/cancel").status_code == 401
    for p in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(p).status_code == 404, p


def test_task_list_and_worker_fields(client):
    tasks = client.get("/v1/tasks", headers=AUTH).json()["tasks"]
    assert len(tasks) == 3
    assert len(client.get("/v1/tasks?limit=2", headers=AUTH).json()["tasks"]) == 2
    created = [t["created_at"] for t in tasks]
    assert created == sorted(created, reverse=True), "newest first"
    assert "prompt" not in tasks[0] and "result" not in tasks[0]
    ok = client.get("/v1/tasks?status=succeeded&limit=5", headers=AUTH).json()["tasks"]
    assert ok and len(ok) <= 5 and all(t["status"] == "succeeded" for t in ok)
    # since M5 the newest succeeded row can be an inbox ticket (worker_id empty): use the newest run task
    # that a worker actually ran
    runs = client.get("/v1/tasks?status=succeeded&kind=run&limit=50", headers=AUTH).json()["tasks"]
    ran = next((t for t in runs if t["kind"] == "run" and t["worker_id"]), None)
    assert ran, "need a succeeded run task with a worker in the DB"
    wid = ran["worker_id"]
    mine = client.get(f"/v1/tasks?worker_id={wid}", headers=AUTH).json()["tasks"]
    assert mine and all(t["worker_id"] == wid for t in mine)
    multi = client.get("/v1/tasks?status=succeeded,cancelled", headers=AUTH).json()["tasks"]
    assert {t["status"] for t in multi} == {"succeeded", "cancelled"}
    ev = client.get(f"/v1/tasks/{ran['id']}/events/recent?limit=5", headers=AUTH).json()["events"]
    assert 0 < len(ev) <= 5 and [e["id"] for e in ev] == sorted(e["id"] for e in ev)
    workers = client.get("/v1/workers", headers=AUTH).json()["workers"]
    assert [w["id"] for w in workers] == ["one:w"]
    for w in workers:
        assert isinstance(w["running_task_ids"], list) and isinstance(w["heartbeat_age_s"], int)
        assert w["status"] == ("online" if w["heartbeat_age_s"] <= 90 else "offline")
