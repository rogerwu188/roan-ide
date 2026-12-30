"""Server-side rollout for web and single-project clients."""
import hashlib

import httpx

from test_local_project_turns import first, setup, submit, upload
from test_local_snapshot_api import DATA, NAME, SETTINGS, SUPPORT, enable, key, order
from test_local_snapshot_api import upload as client_upload
from test_task_result_usage import ADMIN, runtime  # noqa: F401

ATTACH = "/v1/attachments"
META = dict(name=NAME, size=len(DATA), sha256=hashlib.sha256(DATA).hexdigest(),
            snapshot_file_count=1, snapshot_max_file_bytes=3)


def disabled(response):
    assert response.status_code == 403, response.text
    assert response.json()["error_code"] == "LOCAL_SNAPSHOT_DISABLED"


def test_default_off_and_admin_only(runtime):
    s, c, _ = runtime
    me, _ = setup(s, c, enabled=False)
    assert c.get(SETTINGS, headers=ADMIN).json() == dict(enabled=False, projects=[])
    assert c.get(SUPPORT, headers=me).json() == dict(version=1, enabled=False, available=False)
    for h in (me, key(s, "ide")):
        assert c.get(SETTINGS, headers=h).status_code == 403
        assert c.put(SETTINGS, headers=h, json=dict(enabled=True, projects=[])).status_code == 403
        disabled(c.post(ATTACH, headers=h, json=META | dict(snapshot_project="demo")))
    assert not s.db.one("SELECT 1 FROM attachments")
    assert c.post(ATTACH, headers=me, json=META | dict(name="ordinary.json")).status_code == 201
    for projects in (["missing"], ["demo", ""], [" demo "]):
        r = c.put(SETTINGS, headers=ADMIN, json=dict(enabled=True, projects=projects))
        assert r.status_code in (400, 404)
    assert not c.get(SETTINGS, headers=ADMIN).json()["enabled"]
    enable(c)
    assert c.get(SUPPORT.split("?")[0], headers=me).json()["enabled"]
    assert c.get(SUPPORT, headers=me).json()["available"]
    assert submit(c, me, first(c, me))["status"] == "queued"


def test_rollout_checks_project_grants_and_draft_scope(runtime):
    s, c, _ = runtime
    me, other = setup(s, c, enabled=False)
    enable(c, ["demo", "demo"])
    assert c.get(SETTINGS, headers=ADMIN).json()["projects"] == ["demo"]
    assert c.get(SUPPORT, headers=me).json()["available"]
    for url in (SUPPORT.split("?")[0], SUPPORT.replace("demo", "newer")):
        assert c.get(url, headers=me).json() == dict(version=1, enabled=False, available=False)
    for values in ({}, {"snapshot_project": "newer"}):
        disabled(c.post(ATTACH, headers=me, json=META | values))
    draft = upload(c, me, "a", "x=1", "demo")
    body = dict(name="example", project="newer", prompt="task", idempotency_key="turn-1", attachment_id=draft)
    assert submit(c, me, body, 403)["error_code"] == "LOCAL_SNAPSHOT_DISABLED"
    enable(c, ["demo", "newer"])
    assert c.post(ATTACH, headers=other, json=META | dict(snapshot_project="newer")).status_code == 403
    assert submit(c, me, body, 403)["error_code"] == "PROJECT_MISMATCH"
    assert submit(c, me, body | dict(project="demo"))["status"] == "queued"


def test_disable_after_upload_blocks_both_routes(runtime):
    s, c, _ = runtime
    me, _ = setup(s, c)
    client = key(s, "ide")
    enable(c, ["demo"])
    aid = client_upload(c, client)
    web = dict(name="example", project="demo", prompt="x", idempotency_key="turn-1",
               attachment_id=upload(c, me, "a", "x=1", "demo"))
    off = dict(enabled=False, projects=["demo"])
    assert c.put(SETTINGS, headers=ADMIN, json=off).json() == off
    assert submit(c, me, web, 403)["error_code"] == "LOCAL_SNAPSHOT_DISABLED"
    disabled(c.post("/v1/tasks", headers=client, json=order(aid)))
    assert c.post("/v1/tasks", headers=client, json=order(aid) | dict(local_snapshot=False)).status_code in (400, 403)
    assert not s.db.one("SELECT 1 FROM tasks")
    enable(c, ["demo"])
    assert c.post("/v1/tasks", headers=client, json=order(aid)).status_code == 201
    assert submit(c, me, web)["status"] == "queued"


def test_ordinary_attachment_named_like_manifest_stays_ordinary(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c, enabled=False)
    data = b"ordinary legacy bytes"
    r = c.post(ATTACH, headers=owner, json=dict(name=NAME, size=len(data), sha256=hashlib.sha256(data).hexdigest()))
    assert r.status_code == 201
    item = r.json()
    assert httpx.put(item["upload"]["url"], content=data, headers=item["upload"]["headers"]).is_success
    # Enabling intake during a transfer must not reinterpret an existing file.
    enable(c)
    c.post(ATTACH + "/" + item["id"] + "/complete", headers=owner, json={}).raise_for_status()
    assert not s.snapshot_attachments.input_id(s, item["id"])
    r = c.post("/v1/tasks", headers=owner, json=dict(prompt="ordinary", project="demo", attachments=[item["id"]]))
    assert r.status_code == 201 and "local_snapshot" not in r.json()
