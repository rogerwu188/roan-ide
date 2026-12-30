"""Full private supplement path with real HTTP signing against the in-memory S3 fixture."""
import asyncio
import base64
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from test_task_append_outputs_integration import (
    ADMIN, ONE, WORKER, complete, detail, lease, mcp_client, new_key, result, rt, submit, wact,
)
from worker import main, task_append


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8"
                       "AAwMCAO+jRZkAAAAASUVORK5CYII=")


def register(c, host="one"):
    r = c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", max_concurrency=4,
               adapters=["claude_code", "codex"], features=["attachments", "task_append_v2", "prep"]))
    assert r.is_success, r.text


def upload(c, key, *, mcp=None, draft=None):
    info = dict(name="screen.png", size=len(PNG), sha256=hashlib.sha256(PNG).hexdigest(),
                mime="image/png", draft_id=draft)
    a = mcp("create_upload", **info) if mcp else c.post("/v1/attachments", headers=key, json=info).json()
    assert httpx.put(a["upload"]["url"], content=PNG, headers=a["upload"]["headers"]).is_success
    if mcp:
        mcp("complete_upload", attachment_id=a["id"])
    else:
        assert c.post(f"/v1/attachments/{a['id']}/complete", headers=key).is_success
    return a


def exercise_inbox(c, task, workdir):
    """The same Inbox and callback payload used by the CLI adapters. No external executor."""
    received = []

    async def run():
        polled = asyncio.Event()

        async def post(path, body):
            r = c.post(path, headers=WORKER, json=body)
            if body["action"] == "poll":
                polled.set()
            return r

        async def resume(text, key, number):
            item = json.loads(text.splitlines()[-1])
            assert "http" not in text and item["id"] == key
            path = Path(item["attachments"][0]["path"])
            assert not path.is_absolute() and path.parts[0] == "attachments"
            assert (workdir / path).read_bytes() == PNG
            received.append(path)
            return dict(state="done", reply=f"read {number}")

        owner = dict(worker_id=ONE, leased_at=task["leased_at"], attempt=task["attempt"])
        box = task_append.Inbox(post, task["id"], owner, lambda: False, workdir)
        box.receiver = asyncio.create_task(box.receive())
        await asyncio.wait_for(polled.wait(), 5)
        assert not received
        await box.drain(resume)
    asyncio.run(run())
    return received


@pytest.mark.parametrize("stage", ["queued", "preparing", "running"])
def test_three_messages_two_screenshots(rt, stage):
    s, c = rt.s, rt.c
    register(c)
    assert task_append.FEATURE_V2 in main.worker_features()
    _, key = new_key(c)
    _, bob = new_key(c, "Bob")
    tid = submit(c, key)["id"]
    if stage != "queued":
        task = lease(c, tid)
        kind = "prep" if stage == "preparing" else "started"
        assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(
            worker_id=ONE, events=[dict(kind=kind, payload={"text": "checkout"})])).is_success
        if stage == "running":
            assert wact(c, tid, task, action="open").json()["open"]
        assert s.get_task(tid)["status"] == ("running" if stage == "running" else "leased")
    ids = []
    for i in (1, 2):
        a = upload(c, key)
        args = dict(prompt=f"look {i}", continue_from=tid, append_if_active=True,
                    attachments=[a["id"]], idempotency_key=f"shot-{i}")
        out = submit(c, key, **args)
        assert out["appended"] is True and out["id"] == tid and not out["created"]
        addition = out["addition"]
        assert addition == dict(id=addition["id"], prompt=args["prompt"], attachments=args["attachments"],
                                state="pending")
        ids.append(addition["id"])
        assert submit(c, key, **args)["addition"] == addition
        assert c.post("/v1/tasks", headers=key, json=dict(prompt="draft reuse", attachments=[a["id"]])).status_code == 400
        assert c.delete("/v1/attachments/" + a["id"], headers=key).status_code == 409
        for viewer in (bob, ADMIN):
            assert a["id"] not in str(detail(c, tid, viewer))
            assert "additions" not in result(c, tid, viewer)
            assert c.get(f"/v1/tasks/{tid}/append/{addition['id']}", headers=viewer).status_code == 404
    assert s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == 1
    if stage == "queued":
        task = lease(c, tid)
    assert task["task_append_v2"] and task["attachments"] == []
    paths = exercise_inbox(c, task, rt.tmp_path)
    assert len(set(paths)) == 2
    complete(c, tid, task)
    replay = submit(c, key, **args)
    assert replay["appended"] and replay["addition"]["id"] == ids[-1]
    assert s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == 1
    for getter in (result, detail):
        items = getter(c, tid, key)["additions"]
        assert [item["id"] for item in items] == ids
        assert [item["reply"] for item in items] == ["read 1", "read 2"]
        assert all(item["state"] == "done" for item in items)
        assert httpx.get(items[0]["attachments"][0]["download_url"]).content == PNG
    assert "screen.png" not in str(s.db.all("SELECT payload FROM events WHERE task_id=?", tid))
    assert detail(c, tid, key)["attachments"] == []


def test_old_worker_fallback_and_draft_validation(rt):
    s, c = rt.s, rt.c
    _, key = new_key(c)
    tid = submit(c, key)["id"]
    task = lease(c, tid)
    a = upload(c, key)
    args = dict(prompt="image", attachments=[a["id"]], idempotency_key="old")
    r = c.post(f"/v1/tasks/{tid}/append", headers=key, json=args)
    assert r.status_code == 409 and r.json()["error_code"] == "APPEND_UNSUPPORTED"
    out = submit(c, key, **args, append_if_active=True, continue_from=tid)
    assert not out["appended"] and out["append_reason"] and out["id"] == a["task_id"]
    assert not detail(c, tid, key)["additions"]
    complete(c, tid, task)
    replay = submit(c, key, **args, append_if_active=True, continue_from=tid)
    assert replay["id"] == out["id"] and not replay["appended"]
    assert lease(c, out["id"])["attachments"][0]["id"] == a["id"]


@pytest.mark.parametrize("adapter", ["codex", "claude_code"])
def test_executor_reads_same_name_files_from_one_addition(rt, monkeypatch, adapter):
    from test_task_append_worker import SESSION, Server, simulate

    c = rt.c
    register(c)
    _, key = new_key(c)
    tid = submit(c, key, adapter=adapter)["id"]
    first = upload(c, key)
    second = upload(c, key, draft=first["task_id"])
    added = submit(c, key, continue_from=tid, append_if_active=True, prompt="compare", adapter=adapter,
                   attachments=[first["id"], second["id"]])
    assert added["appended"], added.get("append_reason")
    aid = added["addition"]["id"]
    task = lease(c, tid)
    wact(c, tid, task, action="open")
    item, = wact(c, tid, task, action="poll").json()["items"]
    # Run the production Worker.run_task with a synthetic CLI reading from its real cwd.
    server = Server([aid])
    server.files[aid] = item["attachments"]
    initial, resumed = simulate(rt.tmp_path, monkeypatch, server, v2=True, adapter=adapter)
    assert resumed[0] == initial[0] and resumed[1] == SESSION and resumed[-1] == 0
    assert len({path for path, _ in server.reads}) == 2
    assert [data for _, data in server.reads] == [PNG, PNG]
    assert server.replies[aid]["state"] == "done"


def test_direct_mcp_upload_retry_and_revocation(rt):
    s, c = rt.s, rt.c
    register(c)
    ident, key = new_key(c)
    _, bob = new_key(c, "Bob")
    tid = submit(c, key)["id"]
    other = submit(c, bob)["id"]
    with mcp_client(s, key) as call:
        a = upload(c, key, mcp=call)
        b = upload(c, key)
        args = dict(prompt="A", attachments=[a["id"]], idempotency_key="A")
        assert c.post(f"/v1/tasks/{other}/append", headers=bob, json=args).status_code == 403
        invalid = args | {"attachments": [a["id"], b["id"]]}
        assert c.post(f"/v1/tasks/{tid}/append", headers=key, json=invalid).status_code == 400
        assert not detail(c, tid, key)["additions"]
        out = call("append_task", task_id=tid, **args)
        assert call("append_task", task_id=tid, **args) == out | {"created": False}
        assert c.post(f"/v1/tasks/{tid}/append", headers=key,
                      json=args | {"attachments": [b["id"]]}).status_code == 409
        added = call("submit_task", continue_from=tid, append_if_active=True, prompt="B", attachments=[b["id"]])
        assert added["appended"] and added["addition"]["attachments"] == [b["id"]]
    task = lease(c, tid)
    assert wact(c, tid, task, action="open").is_success
    assert wact(c, tid, task, action="poll").json()["items"][0]["attachments"][0]["url"]
    assert c.post(f"/v1/clients/{ident['id']}/revoke", headers=ADMIN).is_success
    assert wact(c, tid, task, action="seal").json()["items"] == []
    assert "additions" not in detail(c, tid, bob)
    assert c.get(f"/v1/tasks/{tid}/append/{out['addition']['id']}", headers=key).status_code == 401


def test_retry_then_terminal_transfer_preserves_image(rt):
    s, c = rt.s, rt.c
    register(c)
    register(c, "two")
    _, key = new_key(c)
    _, bob = new_key(c, "Bob")
    tid = submit(c, key, max_attempts=2)["id"]
    a = upload(c, key)
    args = dict(prompt="not public", continue_from=tid, append_if_active=True,
                attachments=[a["id"]], idempotency_key="pic")
    aid = submit(c, key, **args)["addition"]["id"]
    # Committed drafts survive the one-day abandoned-upload reaper.
    s.db.run("UPDATE attachments SET created_at=? WHERE id=?", s.now(-90000), a["id"])
    assert s.reap_attachments() == 0
    task = lease(c, tid)
    wact(c, tid, task, action="open")
    assert wact(c, tid, task, action="poll").json()["items"][0]["id"] == aid
    assert complete(c, tid, task, status="failed", error_code="NO_PROGRESS").json()["status"] == "queued"
    assert detail(c, tid, key)["additions"][0]["state"] == "pending"
    t2 = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": "two:w"}).json()["task"]
    assert t2["id"] == tid and t2["task_append_v2"]
    owner = dict(worker_id="two:w", attempt=t2["attempt"], leased_at=t2["leased_at"])
    for action in ("open", "poll"):
        r = c.post(f"/w/tasks/{tid}/append", headers=WORKER, json=dict(owner, action=action))
        assert r.is_success
    assert r.json()["items"][0]["attachments"][0]["id"] == a["id"]
    assert c.post(f"/w/tasks/{tid}/complete", headers=WORKER,
                  json=dict(owner, status="failed", error_code="NO_PROGRESS")).json()["status"] == "failed"
    dest = detail(c, tid, key)["additions"][0]["forwarded_to"]
    assert "not public" not in str(detail(c, dest, bob)) and a["id"] not in str(detail(c, dest, bob))
    assert len(exercise_inbox(c, lease(c, dest), rt.tmp_path)) == 1
    assert result(c, tid, key)["additions"][0]["reply"] == "read 1"
    assert submit(c, key, **args)["addition"]["id"] == aid


def test_queued_legacy_pool_and_switch_after_seal(rt):
    s, c = rt.s, rt.c
    _, key = new_key(c)
    tid = submit(c, key)["id"]
    a = upload(c, key)
    out = submit(c, key, prompt="pic", attachments=[a["id"]], append_if_active=True, continue_from=tid)
    assert not out["appended"] and "附件" in out["append_reason"]
    assert not detail(c, tid, key)["additions"]
    task = lease(c, tid)
    assert wact(c, tid, task, action="open").is_success
    assert wact(c, tid, task, action="seal").json()["open"] is False
    args = dict(continue_from=tid, append_if_active=True, prompt="after seal", idempotency_key="after-seal")
    late = submit(c, key, **args)
    assert not late["appended"] and late["created"] and late["id"] != out["id"]
    complete(c, tid, task)
    assert submit(c, key, **args)["id"] == late["id"]


def test_explicit_destination_gets_own_turn_without_native_session(rt):
    s, c = rt.s, rt.c
    register(c)
    register(c, "two")
    _, key = new_key(c)
    root = submit(c, key, adapter="claude_code")["id"]
    task = lease(c, root)
    child = submit(c, key, continue_from=root, append_if_active=True, pin_worker="two:w", adapter="codex")
    assert not child["appended"] and child["append_reason"]
    assert c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": "two:w"}).json()["task"] is None
    complete(c, root, task, native_session_id="private-Claude-session")
    other = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": "two:w"}).json()["task"]
    assert other["id"] == child["id"] and other["adapter"] == "codex"
    assert not other["native_session_id"] and "private-Claude-session" not in str(other)
