"""Local source stays on a single authenticated draft and a capable, fresh lease."""
import hashlib
import json

import httpx

from test_task_result_usage import ADMIN, ONE, TWO, WORKER, complete, result, runtime, upload_output  # noqa: F401

NAME = "roan-local-v1.json"
FEATURE = "local_snapshot_v1"
SUPPORT = "/v1/me/local-snapshot?project=demo"
SETTINGS = "/v1/settings/local-snapshot"
DATA = json.dumps({"version": 1, "id": "a" * 32, "files": [{"path": "src/示例.py", "text": "x=1"}]}).encode()


def enable(c, projects=()):
    r = c.put(SETTINGS, headers=ADMIN, json=dict(enabled=True, projects=list(projects)))
    assert r.is_success, r.text


def setup_project(s, c, *, enabled=True):
    r = c.post("/v1/projects", headers=ADMIN, json=dict(name="demo", default_repo="owner/repo",
                                                       default_base_ref="ar-release", default_push=True))
    assert r.status_code == 201, r.text
    if enabled:
        enable(c)
    return key(s, "ide")


def key(s, name):
    token = s.issue_client_key(name, "submitter", "desktop", None, None, project="demo")[1]
    return {"Authorization": "Bearer " + token}


def upload(c, headers, name=NAME, finish=True):
    r = c.post("/v1/attachments", headers=headers, json=dict(name=name, size=len(DATA),
               sha256=hashlib.sha256(DATA).hexdigest(), mime="application/json"))
    assert r.status_code == 201, r.text
    a = r.json()
    if finish:
        assert httpx.put(a["upload"]["url"], content=DATA, headers=a["upload"]["headers"]).is_success
        assert c.post(f"/v1/attachments/{a['id']}/complete", headers=headers).is_success
    return a["id"]


def order(aid):
    return dict(prompt="修改示例", project="demo", local_snapshot=True, attachments=[aid],
                idempotency_key="ide-local-1", client="desktop", client_app="ROAN IDE")


def poll(c, wid, features):
    r = c.post("/w/lease?wait=0", headers=WORKER, json=dict(worker_id=wid, features=features))
    assert r.is_success, r.text
    return r.json()["task"]


def upgrade(c):
    assert c.post("/w/register", headers=WORKER, json=dict(host="two", name="w", max_concurrency=2,
                  adapters=["claude_code", "codex"], features=["attachments", FEATURE])).is_success


def test_local_snapshot_requires_new_worker_and_fresh_poll(runtime):
    s, c, _ = runtime
    h = setup_project(s, c)
    assert c.get(SUPPORT, headers=h).json() == {"version": 1, "available": False, "enabled": True}
    upgrade(c)
    assert c.get(SUPPORT, headers=h).json() == {"version": 1, "available": True, "enabled": True}
    body = order(upload(c, h))
    r = c.post("/v1/tasks", headers=h, json=body)
    assert r.status_code == 201, r.text
    task = r.json()
    tid = task["id"]
    assert task["local_snapshot"] is True and task["task_type"] == "coding"
    assert not task["repo"] and not task["base_ref"] and not task["push"]
    retry = c.post("/v1/tasks", headers=h, json=body)
    assert retry.status_code == 200 and retry.json()["id"] == tid
    for updated in (dict(prompt="another"), dict(attachments=["new"]), dict(local_snapshot=False)):
        assert c.post("/v1/tasks", headers=h, json=body | updated).status_code == 409
    listed = c.get("/v1/tasks", headers=h).json()["tasks"]
    assert any(t["id"] == tid and t["local_snapshot"] is True for t in listed)
    assert poll(c, ONE, [FEATURE]) is None
    assert poll(c, TWO, []) is None
    assert poll(c, TWO, [FEATURE]) is None
    assert poll(c, TWO, ["attachments"]) is None
    lease = poll(c, TWO, ["attachments", FEATURE])
    assert lease["local_snapshot"] is True and lease["id"] == tid and not lease["session_key"]
    assert lease["trusted"] is False
    assert len(lease["attachments"]) == 1 and httpx.get(lease["attachments"][0]["url"]).content == DATA
    changes = b'{"version":1,"id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","changes":[]}'
    upload_output(c, tid, TWO, "roan-changes-v1.json", changes, "application/json")
    complete(c, tid, TWO, result={"final_text": "ok"})
    detail = c.get(f"/v1/tasks/{tid}", headers=h).json()
    assert detail["local_snapshot"] is True and detail["project"] == "demo"
    assert {f["name"] for f in detail["attachments"]} == {NAME, "roan-changes-v1.json"}
    assert all(f["download_url"] and f["task_id"] == tid and f["sha256"] for f in detail["attachments"])
    assert result(c, tid, h)["outputs"][0]["name"] == "roan-changes-v1.json"
    assert c.post("/v1/tasks", headers=h, json=dict(continue_from=tid, prompt="more")).status_code == 400


def test_local_snapshot_exclusive_inputs_and_owner(runtime):
    s, c, _ = runtime
    me = setup_project(s, c)
    other = key(s, "other")
    assert c.get(SUPPORT.replace("demo", "elsewhere"), headers=me).status_code in (400, 403)
    aid = upload(c, me)
    body = order(aid)
    assert c.delete("/v1/attachments/" + aid, headers=other).status_code == 403
    assert c.post("/v1/tasks", headers=other, json=body).status_code == 403
    assert c.post("/v1/tasks", headers=other, json=body | dict(local_snapshot=False)).status_code == 403
    for invalid in (dict(repo="a/b"), dict(base_ref="x"), dict(workdir="C:/private"), dict(push=True),
                    dict(session_key="new"), dict(create_session=True), dict(project=None), dict(notify="Operations"),
                    dict(checkout_only=["a"]), dict(attachments=[]), dict(attachments=[aid, aid]),
                    dict(attachments=[upload(c, me, finish=False)]), dict(attachments=[upload(c, me, "a.txt")])):
        r = c.post("/v1/tasks", headers=me, json=body | invalid)
        assert r.status_code in (400, 403), (invalid, r.status_code)
    assert c.post("/v1/tasks", headers=me, json=body).status_code == 201
    assert c.post("/v1/tasks", headers=other, json=body).status_code == 404
