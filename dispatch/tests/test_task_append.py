"""Task supplements and atomic continuation selection over REST, MCP and the worker endpoint."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

from model_policy_kit import tick

ADMIN = {"Authorization": "Bearer admin24"}
WORKER = {"Authorization": "Bearer worker24"}
SECRET = "追加密文-MARKER-7f3a"


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin24")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker24")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    from server import app as s
    clock = [datetime.now(timezone.utc)]

    def now(offset=0):
        clock[0] += timedelta(milliseconds=1)
        return (clock[0] + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    now.clock = clock
    monkeypatch.setattr(s, "now", now)
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")), raising=False)
    c = TestClient(s.app)
    for host, feats in (("one", ["task_append_v1"]), ("two", ["task_append_v1"]), ("old", [])):
        r = c.post("/w/register", headers=WORKER, json=dict(host=host, name="w", max_concurrency=10,
                   adapters=["codex"], features=feats))
        assert r.is_success, r.text
    try:
        yield s, c, now
    finally:
        c.close()
        s.db.conn.close()


def new_key(c, name="Alice", project=None):
    body = {"name": name, "client": "program"}
    if project:
        body["project"] = project
    r = c.post("/v1/clients", headers=ADMIN, json=body)
    assert r.status_code == 201, r.text
    return r.json(), {"Authorization": "Bearer " + r.json()["key"]}


def submit(c, h, **kw):
    r = c.post("/v1/tasks", headers=h, json={"prompt": "job", **kw})
    assert r.is_success, r.text
    return r.json()


def claim(c, tid=None, host="one"):
    r = c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": host + ":w", "features": []})
    assert r.is_success, r.text
    task = r.json()["task"]
    assert task, "no task leased"
    if tid:
        assert task["id"] == tid
    return task


def wact(c, tid, task, host="one", **kw):
    body = dict(worker_id=host + ":w", attempt=task["attempt"], leased_at=task["leased_at"]) | kw
    return c.post(f"/w/tasks/{tid}/append", headers=WORKER, json=body)


def open_channel(c, tid, task, host="one"):
    r = wact(c, tid, task, host, action="open")
    assert r.is_success and r.json() == {"open": True}, r.text
    return r.json()


def append(c, h, tid, prompt, key=None):
    body = {"prompt": prompt}
    if key is not None:
        body["idempotency_key"] = key
    return c.post(f"/v1/tasks/{tid}/append", headers=h, json=body)


def status(c, h, tid):
    r = c.get(f"/v1/tasks/{tid}", headers=h)
    assert r.is_success, r.text
    return r.json()


def result(c, h, tid):
    r = c.get(f"/v1/tasks/{tid}/result", headers=h)
    assert r.is_success, r.text
    return r.json()


def err(r):
    return r.status_code, r.json()


def login(s, c, email, role="member", projects=("default",)):
    r = c.post("/v1/members", headers=ADMIN, json=dict(email=email, role=role, invite=False,
                                                      projects=list(projects)))
    assert r.status_code == 201, r.text
    tok = "tok-" + email
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash(tok), s.project(), email, s.now(3600))
    return {"Cookie": s.SESSION_COOKIE + "=" + tok, "X-AR-Session": "1"}


# ---- 1. top-level fields, visibility, basic submit/lease/open/append/reply flow

def test_status_fields_visibility_and_flow(rt):
    s, c, now = rt
    alice_key, a = new_key(c, "Alice")
    _, b = new_key(c, "Bob")
    tid = submit(c, a)["id"]

    # Queued and preparing accept pending items, visible only to the original dispatcher.
    st = status(c, a, tid)
    assert st["can_append"] is True and st["append_reason"] and st["additions"] == []
    assert "排队" in st["append_reason"]
    res = result(c, a, tid)
    assert res["can_append"] is True and res["additions"] == [] and res["append_reason"]
    # other same-project member: only can_append=false, nothing else leaks
    for h in (b, ADMIN):
        for out in (status(c, h, tid), result(c, h, tid)):
            assert out["can_append"] is False
            assert "append_reason" not in out and "additions" not in out
    code, body = err(append(c, b, tid, "intruder"))
    assert code == 403 and body["error_code"] == "APPEND_FORBIDDEN"

    # lease on a supporting worker: top-level task_append_v1 flag
    task = claim(c, tid)
    assert task["task_append_v1"] is True
    st = status(c, a, tid)
    assert st["can_append"] is True and "启动" in st["append_reason"] and st["additions"] == []

    open_channel(c, tid, task)
    st = status(c, a, tid)
    assert st["can_append"] is True and st["append_reason"] and st["additions"] == []

    # Bob (same project, different dispatcher) can neither read additions nor append
    code, body = err(append(c, b, tid, "intruder"))
    assert code == 403 and body["error_code"] == "APPEND_FORBIDDEN"
    for out in (status(c, b, tid), result(c, b, tid)):
        assert out["can_append"] is False
        assert "append_reason" not in out and "additions" not in out

    r = append(c, a, tid, SECRET, key="k1")
    assert r.status_code == 201, r.text
    out = r.json()
    aid = out["addition"]["id"]
    assert out["task_id"] == tid and out["created"] is True
    assert out["addition"] == {"id": aid, "prompt": SECRET, "state": "pending", "reply": None, "reason": None}
    # idempotent replay: same key, same prompt -> 200, same addition, created=false
    r = append(c, a, tid, SECRET, key="k1")
    assert r.status_code == 200 and r.json() == out | {"created": False}
    # same key, different prompt -> 409
    code, body = err(append(c, a, tid, "different", key="k1"))
    assert code == 409 and body["error_code"] == "IDEMPOTENCY_KEY_TAKEN"
    # second item without key
    r2 = append(c, a, tid, "second")
    assert r2.status_code == 201 and r2.json()["addition"]["id"] != aid

    # worker poll claims both in order
    r = wact(c, tid, task, action="poll")
    assert r.is_success, r.text
    polled = r.json()
    assert polled["open"] is True
    assert [i["prompt"] for i in polled["items"]] == [SECRET, "second"]
    assert set(polled["items"][0]) == {"id", "prompt"}
    assert polled["items"][0]["id"] == aid

    # status shows received states
    st = status(c, a, tid)
    assert st["can_append"] is True
    assert [x["state"] for x in st["additions"]] == ["received", "received"]

    # reply done / failed with reason
    assert wact(c, tid, task, action="reply", id=aid, state="done", reply="已补充完成").json() == {"ok": True}
    second = polled["items"][1]["id"]
    assert wact(c, tid, task, action="reply", id=second, state="failed").json() == {"ok": True}

    st = status(c, a, tid)
    assert st["additions"][0] == {"id": aid, "prompt": SECRET, "state": "done", "reply": "已补充完成", "reason": None}
    assert st["additions"][1]["state"] == "failed" and st["additions"][1]["reason"] == "工位未能完成追加内容。"
    res = result(c, a, tid)
    assert res["can_append"] is True and res["additions"] == st["additions"]

    # completion receipt lookup by append id: original dispatcher only
    r = c.get(f"/v1/tasks/{tid}/append/{aid}", headers=a)
    assert r.is_success and r.json() == {"task_id": tid, "addition": st["additions"][0]}
    assert c.get(f"/v1/tasks/{tid}/append/{aid}", headers=b).status_code == 404
    assert c.get(f"/v1/tasks/{tid}/append/{aid}", headers=ADMIN).status_code == 404
    assert c.get(f"/v1/tasks/{tid}/append/ap_missing", headers=a).status_code == 404

    # no append raw text in events, receipts or status broadcasts
    for table in ("events", "receipts"):
        rows = s.db.all(f"SELECT payload FROM {table} WHERE task_id=?", tid)
        assert rows and all(SECRET not in (r["payload"] or "") for r in rows), table
    ev = c.get("/v1/events", headers=a, params={"limit": 100}).json()["events"]
    assert all(SECRET not in json.dumps(e, ensure_ascii=False) for e in ev)
    detail = status(c, a, tid)
    assert detail["prompt"] == "job"
    flat = {k: v for k, v in detail.items() if k != "additions"}
    assert SECRET not in json.dumps(flat, ensure_ascii=False)
    assert SECRET not in json.dumps(s.op_result(tid) | {"additions": []}, ensure_ascii=False)

    # seal with nothing pending -> closed; later appends rejected, old follow-up still works
    assert wact(c, tid, task, action="seal").json() == {"open": False, "items": []}
    assert wact(c, tid, task, action="poll").json() == {"open": False, "items": []}
    assert wact(c, tid, task, action="open").json()["open"] is False
    st = status(c, a, tid)
    assert st["can_append"] is False and "停止接收追加内容" in st["append_reason"]
    code, body = err(append(c, a, tid, "after seal"))
    assert code == 409 and body["error_code"] == "APPEND_SEALED"
    # old independent follow-up option remains
    follow = submit(c, a, prompt="next", continue_from=tid, when_busy="wait")
    assert follow["id"] != tid and follow["continued_from"] == tid

    # old worker without the capability: no top-level flag, cannot append
    old = submit(c, a)["id"]
    otask = claim(c, old, "old")
    assert "task_append_v1" not in otask
    st = status(c, a, old)
    assert st["can_append"] is False and "不支持" in st["append_reason"]
    code, body = err(append(c, a, old, "x"))
    assert code == 409 and body["error_code"] == "APPEND_UNSUPPORTED"
    assert wact(c, old, otask, "old", action="open").status_code == 409


# ---- 2. validation and limits

def test_limits_and_validation(rt):
    s, c, now = rt
    _, a = new_key(c)
    tid = submit(c, a)["id"]
    task = claim(c, tid)
    open_channel(c, tid, task)

    code, body = err(append(c, a, tid, "   "))
    assert code == 400 and body["error_code"] == "EMPTY_PROMPT"
    code, body = err(append(c, a, tid, "字" * 8001))
    assert code == 400 and body["error_code"] == "APPEND_TOO_LONG"
    code, body = err(append(c, a, tid, "bad\x00byte"))
    assert code == 400 and body["error_code"] == "BAD_APPEND"
    code, body = err(append(c, a, tid, "ok", key="k" * 201))
    assert code == 400 and body["error_code"] == "BAD_IDEMPOTENCY_KEY"

    # exactly 8000 chars is accepted
    r = append(c, a, tid, "字" * 8000)
    assert r.status_code == 201, r.text
    assert len(r.json()["addition"]["prompt"]) == 8000

    # 32 items per task in total
    for i in range(31):
        assert append(c, a, tid, f"item {i}").status_code == 201
    code, body = err(append(c, a, tid, "one too many"))
    assert code == 409 and body["error_code"] == "APPEND_LIMIT"
    assert status(c, a, tid)["can_append"] is False

    # reply length limit and validation
    items = wact(c, tid, task, action="poll").json()["items"]
    assert len(items) == 8
    aid = items[0]["id"]
    code, body = err(wact(c, tid, task, action="reply", id=aid, state="done", reply="x" * 16001))
    assert code == 400 and body["error_code"] == "APPEND_REPLY_TOO_LONG"
    code, body = err(wact(c, tid, task, action="reply", id=aid, state="bogus", reply="x"))
    assert code == 400 and body["error_code"] == "BAD_APPEND_REPLY"
    code, body = err(wact(c, tid, task, action="reply", id=aid, state="failed", reason="r" * 501))
    assert code == 400 and body["error_code"] == "BAD_APPEND_REPLY"
    assert wact(c, tid, task, action="reply", id=aid, state="done", reply="y" * 16000).is_success
    # failed without reason gets the default readable reason
    assert wact(c, tid, task, action="reply", id=items[1]["id"], state="failed").is_success
    st = status(c, a, tid)
    assert st["additions"][0]["state"] == "done" and len(st["additions"][0]["reply"]) == 16000
    assert st["additions"][1]["reason"] == "工位未能完成追加内容。"


# ---- 3. worker protocol: batch of 8, idempotent re-fetch, reply idempotency, seal keeps items

def test_worker_batch_reply_and_seal(rt):
    s, c, now = rt
    _, a = new_key(c)
    tid = submit(c, a)["id"]
    task = claim(c, tid)
    open_channel(c, tid, task)
    ids = [append(c, a, tid, f"m{i}").json()["addition"]["id"] for i in range(10)]

    # poll claims at most 8 atomically, in order
    first = wact(c, tid, task, action="poll").json()
    assert first["open"] is True and [i["id"] for i in first["items"]] == ids[:8]
    states = [x["state"] for x in status(c, a, tid)["additions"]]
    assert states == ["received"] * 8 + ["pending"] * 2
    # idempotent re-fetch returns the same claimed items, no duplicates
    again = wact(c, tid, task, action="poll").json()
    assert again == first

    # reply: pending item not claimed -> 409; unknown id -> 404; conflicting -> 409; replay -> ok
    code, body = err(wact(c, tid, task, action="reply", id=ids[9], state="done", reply="r"))
    assert code == 409 and body["error_code"] == "APPEND_NOT_CLAIMED"
    code, body = err(wact(c, tid, task, action="reply", id="ap_nope", state="done", reply="r"))
    assert code == 404 and body["error_code"] == "APPEND_NOT_FOUND"
    assert wact(c, tid, task, action="reply", id=ids[0], state="done", reply="答0", reason="ok").json() == {"ok": True}
    assert wact(c, tid, task, action="reply", id=ids[0], state="done", reply="答0", reason="ok").json() == {"ok": True}
    code, body = err(wact(c, tid, task, action="reply", id=ids[0], state="done", reply="改口"))
    assert code == 409 and body["error_code"] == "APPEND_ALREADY_ANSWERED"
    code, body = err(wact(c, tid, task, action="reply", id=ids[0], state="failed", reply="答0", reason="ok"))
    assert code == 409 and body["error_code"] == "APPEND_ALREADY_ANSWERED"
    for i in ids[1:8]:
        assert wact(c, tid, task, action="reply", id=i, state="done", reply="ok").is_success

    # answered items free the batch: next poll returns the remaining 2
    second = wact(c, tid, task, action="poll").json()
    assert [i["id"] for i in second["items"]] == ids[8:]

    # seal while items are still pending/accepted: never swallowed, returned as open items
    third = wact(c, tid, task, action="seal").json()
    assert third["open"] is True and [i["id"] for i in third["items"]] == ids[8:]
    # channel remains open (not sealed) until all accepted items are answered
    assert status(c, a, tid)["can_append"] is True
    r = append(c, a, tid, "late but accepted")
    assert r.status_code == 201
    late = r.json()["addition"]["id"]
    # sealing now returns the newly accepted item too, in order
    fourth = wact(c, tid, task, action="seal").json()
    assert fourth["open"] is True and [i["id"] for i in fourth["items"]] == ids[8:] + [late]
    for i in ids[8:] + [late]:
        assert wact(c, tid, task, action="reply", id=i, state="done", reply="补齐").is_success
    assert wact(c, tid, task, action="seal").json() == {"open": False, "items": []}
    # seal is idempotent
    assert wact(c, tid, task, action="seal").json() == {"open": False, "items": []}
    assert status(c, a, tid)["can_append"] is False


# ---- 4. lease generation, requeue, stale worker/machine, lease expiry

def test_generation_requeue_and_stale(rt):
    s, c, now = rt
    _, a = new_key(c)
    tid = submit(c, a, max_attempts=3)["id"]
    one = claim(c, tid, "one")
    open_channel(c, tid, one, "one")
    ids = [append(c, a, tid, f"g{i}").json()["addition"]["id"] for i in range(3)]
    claimed = wact(c, tid, one, "one", action="poll").json()["items"]
    assert [i["id"] for i in claimed] == ids

    # stale generation / wrong machine / wrong attempt rejected
    for bad in (dict(worker_id="two:w"), dict(attempt=one["attempt"] + 1),
                dict(leased_at=one["leased_at"] + "x"), dict(attempt=True)):
        r = c.post(f"/w/tasks/{tid}/append", headers=WORKER,
                   json=dict(worker_id="one:w", attempt=one["attempt"], leased_at=one["leased_at"],
                             action="poll") | bad)
        assert r.status_code == 409, r.text
    assert c.post(f"/w/tasks/{tid}/append", headers=ADMIN,
                  json=dict(worker_id="one:w", attempt=one["attempt"], leased_at=one["leased_at"],
                            action="poll")).status_code == 401

    # Interrupted claims return to pending, preserving ids and ordering.
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER,
               json=dict(worker_id="one:w", attempt=one["attempt"], leased_at=one["leased_at"],
                         status="failed", error_code="NO_PROGRESS"))
    assert r.is_success and r.json()["status"] == "queued", r.text
    st = status(c, a, tid)
    assert st["can_append"] is True
    assert all(x["state"] == "pending" and not x["reason"] for x in st["additions"])
    # the old worker can no longer act
    assert wact(c, tid, one, "one", action="poll").status_code == 409
    assert wact(c, tid, one, "one", action="reply", id=ids[0], state="done", reply="x").status_code == 409

    # a pending item survives requeue and goes to the next supporting generation only
    r = append(c, a, tid, "while queued")
    assert r.status_code == 201
    ids.append(r.json()["addition"]["id"])
    two = claim(c, tid, "two")
    assert two["task_append_v1"] is True and two["attempt"] != one["attempt"]
    st = status(c, a, tid)
    assert st["can_append"] and "启动" in st["append_reason"]
    assert append(c, a, tid, "preparing").is_success
    ids.append(status(c, a, tid)["additions"][-1]["id"])
    assert wact(c, tid, two, "two", action="poll").status_code == 409
    open_channel(c, tid, two, "two")
    new_id = append(c, a, tid, "for two").json()["addition"]["id"]
    polled = wact(c, tid, two, "two", action="poll").json()
    assert [i["id"] for i in polled["items"]] == ids + [new_id]
    # old generation cannot answer new item either
    assert wact(c, tid, one, "one", action="reply", id=new_id, state="done", reply="x").status_code == 409
    assert wact(c, tid, two, "two", action="reply", id=new_id, state="done", reply="好").is_success

    # lease expiry: not appendable, worker actions rejected
    s.db.run("UPDATE tasks SET lease_expires_at=? WHERE id=?", s.now(-1), tid)
    st = status(c, a, tid)
    assert st["can_append"] is False and "租约" in st["append_reason"]
    code, body = err(append(c, a, tid, "expired"))
    assert code == 409 and body["error_code"] == "APPEND_LEASE_EXPIRED"
    assert wact(c, tid, two, "two", action="poll").status_code == 409


def test_v1_synthetic_failure_is_recovered_but_real_replies_are_preserved(rt):
    _, c, _ = rt
    _, a = new_key(c)
    tid = submit(c, a, max_attempts=2)["id"]
    one = claim(c, tid)
    open_channel(c, tid, one)
    for text in ("done", "rejected", "unstarted"):
        assert append(c, a, tid, text).is_success
    items = wact(c, tid, one, action="poll").json()["items"]
    for item, receipt in zip(items, [
        dict(state="done", reply="ok"),
        dict(state="failed", reason="用户要求的文件不存在"),
        dict(state="failed", reason="原轮未成功或无法确认原会话，未执行追加"),
    ], strict=True):
        assert wact(c, tid, one, action="reply", id=item["id"], **receipt).is_success
    assert not wact(c, tid, one, action="seal").json()["open"]
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER,
               json=dict(worker_id="one:w", attempt=one["attempt"], leased_at=one["leased_at"],
                         status="failed", error_code="NO_PROGRESS"))
    assert r.json()["status"] == "queued"
    assert [i["state"] for i in status(c, a, tid)["additions"]] == ["done", "failed", "pending"]
    two = claim(c, tid, "two")
    open_channel(c, tid, two, "two")
    assert wact(c, tid, two, "two", action="poll").json()["items"] == items[2:]


def test_pending_waits_for_compatible_retry_worker(rt):
    s, c, now = rt
    _, a = new_key(c)
    tid = submit(c, a, pin_worker="old:w")["id"]
    # the pinned worker has no capability: unsupported from the start
    old = claim(c, tid, "old")
    assert "task_append_v1" not in old
    st = status(c, a, tid)
    assert st["can_append"] is False and "不支持" in st["append_reason"]
    # free the unsupported worker's only slot
    assert c.post(f"/w/tasks/{tid}/complete", headers=WORKER,
                  json=dict(worker_id="old:w", attempt=old["attempt"], leased_at=old["leased_at"],
                            status="succeeded")).is_success

    # supported worker gets a pending item, then is replaced by an unsupported one
    tid2 = submit(c, a, max_attempts=3)["id"]
    one = claim(c, tid2, "one")
    open_channel(c, tid2, one, "one")
    aid = append(c, a, tid2, "待下发").json()["addition"]["id"]
    r = c.post(f"/w/tasks/{tid2}/complete", headers=WORKER,
               json=dict(worker_id="one:w", attempt=one["attempt"], leased_at=one["leased_at"],
                         status="failed", error_code="NO_PROGRESS"))
    assert r.json()["status"] == "queued"
    st = status(c, a, tid2)
    assert st["additions"][0] == {"id": aid, "prompt": "待下发", "state": "pending", "reply": None, "reason": None}
    s.db.run("UPDATE tasks SET avoid_workers='[]', pin_worker='old:w' WHERE id=?", tid2)
    assert c.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": "old:w"}).json()["task"] is None
    assert status(c, a, tid2)["additions"][0]["state"] == "pending"
    s.db.run("UPDATE tasks SET pin_worker=NULL WHERE id=?", tid2)
    two = claim(c, tid2, "two")
    open_channel(c, tid2, two, "two")
    assert wact(c, tid2, two, "two", action="poll").json()["items"][0]["id"] == aid


# ---- 5. terminal states: complete, cancel, pending -> failed

def test_terminal_complete_and_cancel(rt):
    s, c, now = rt
    _, a = new_key(c)
    tid = submit(c, a)["id"]
    task = claim(c, tid)
    open_channel(c, tid, task)
    ids = [append(c, a, tid, f"t{i}").json()["addition"]["id"] for i in range(2)]
    wact(c, tid, task, action="poll")
    # complete while items are received and unanswered
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER,
               json=dict(worker_id="one:w", attempt=task["attempt"], leased_at=task["leased_at"],
                         status="succeeded"))
    assert r.is_success, r.text
    st = status(c, a, tid)
    assert st["status"] == "succeeded" and st["can_append"] is False
    assert "结束" in st["append_reason"]
    assert [x["state"] for x in st["additions"]] == ["pending", "pending"]
    dest = st["additions"][0]["forwarded_to"]
    assert all(x["forwarded_to"] == dest for x in st["additions"])
    assert s.get_task(dest)["continued_from"] == tid
    assert c.post(f"/v1/tasks/{dest}/cancel", headers=a).is_success
    code, body = err(append(c, a, tid, "after done"))
    assert code == 409 and body["error_code"] == "APPEND_FINISHED"
    # worker cannot reply after completion
    assert wact(c, tid, task, action="reply", id=ids[0], state="done", reply="late").status_code == 409

    # cancel while an item is pending
    tid2 = submit(c, a)["id"]
    task2 = claim(c, tid2)
    open_channel(c, tid2, task2)
    aid = append(c, a, tid2, "pending at cancel").json()["addition"]["id"]
    r = c.post(f"/v1/tasks/{tid2}/cancel", headers=a)
    assert r.is_success, r.text
    st = status(c, a, tid2)
    assert st["status"] == "cancelled" and st["can_append"] is False
    assert st["additions"][0]["state"] == "failed" and "取消" in st["additions"][0]["reason"]
    code, body = err(append(c, a, tid2, "after cancel"))
    assert code == 409 and body["error_code"] == "APPEND_FINISHED"
    assert wact(c, tid2, task2, action="poll").status_code == 409
    # receipt queryable by append id after terminal
    r = c.get(f"/v1/tasks/{tid2}/append/{aid}", headers=a)
    assert r.is_success and r.json()["addition"]["state"] == "failed"


# ---- 6. identity: members, other member, personal key vs web session, revoked grants, instance change

def test_member_identity_and_revocation(rt, monkeypatch):
    s, c, now = rt
    # This test deliberately keeps six leases open on one host. Do not wait for a less busy host.
    monkeypatch.setenv("AGENT_RUNTIME_SPREAD_WAIT_SECONDS", "0")
    alice = login(s, c, "alice@example.org")
    bob = login(s, c, "bob@example.org")
    tid = submit(c, alice)["id"]
    task = claim(c, tid)
    open_channel(c, tid, task)
    assert append(c, alice, tid, "alice").status_code == 201
    code, body = err(append(c, bob, tid, "bob"))
    assert code == 403 and body["error_code"] == "APPEND_FORBIDDEN"
    for out in (status(c, bob, tid), result(c, bob, tid)):
        assert out["can_append"] is False and "append_reason" not in out and "additions" not in out

    # a personal key of the same person is a different dispatcher identity: no widening
    r = c.post("/v1/me/key", headers=alice, json={"project": "default"})
    assert r.status_code == 201, r.text
    akey = {"Authorization": "Bearer " + r.json()["key"]}
    code, body = err(append(c, akey, tid, "via key"))
    assert code == 403 and body["error_code"] == "APPEND_FORBIDDEN"

    # a key-submitted task: another key of the same person cannot append either
    _, k1 = new_key(c, "Same Person")
    r = c.post("/v1/clients", headers=ADMIN, json={"name": "Same Person 2", "client": "program"})
    k2 = {"Authorization": "Bearer " + r.json()["key"]}
    tid2 = submit(c, k1)["id"]
    t2 = claim(c, tid2)
    open_channel(c, tid2, t2)
    assert append(c, k1, tid2, "mine").status_code == 201
    code, body = err(append(c, k2, tid2, "other key"))
    assert code == 403 and body["error_code"] == "APPEND_FORBIDDEN"
    assert "additions" not in status(c, k2, tid2)

    # member removed from the project: no new appends, accepted item not delivered, explicit failure
    tid3 = submit(c, alice)["id"]
    t3 = claim(c, tid3)
    open_channel(c, tid3, t3)
    aid = append(c, alice, tid3, "will be revoked").json()["addition"]["id"]
    wact(c, tid3, t3, action="poll")
    assert wact(c, tid3, t3, action="reply", id=aid, state="done", reply="x").is_success
    aid2 = append(c, alice, tid3, "second").json()["addition"]["id"]
    wact(c, tid3, t3, action="poll")
    r = c.patch("/v1/members/alice@example.org", headers=ADMIN, json={"projects": []})
    assert r.is_success, r.text
    # the task itself is no longer visible to the revoked member
    code, body = err(append(c, alice, tid3, "after revoke"))
    assert code == 404 and body["error_code"] == "NOT_FOUND"
    assert c.get(f"/v1/tasks/{tid3}", headers=alice).status_code == 404
    # worker poll stops delivery, fails the accepted unanswered item, seals
    r = wact(c, tid3, t3, action="poll")
    assert r.json()["open"] is False and r.json()["items"] == []
    assert "撤销" in r.json()["reason"]
    row = s.db.one("SELECT state, reason FROM task_additions WHERE id=?", aid2)
    assert row == {"state": "failed", "reason": "提交人授权已撤销，已停止下发。"}
    assert wact(c, tid3, t3, action="poll").json()["items"] == []

    # dispatcher grant narrowed away (key still valid): explicit APPEND_REVOKED, no delivery
    dave = login(s, c, "dave@example.org")
    r = c.post("/v1/me/key", headers=dave, json={"project": "default"})
    assert r.status_code == 201, r.text
    alice_key = {"Authorization": "Bearer " + r.json()["key"]}
    kid_a = s.db.one("SELECT id FROM client_keys WHERE key_hash=?", s.token_hash(r.json()["key"]))["id"]
    tid6 = submit(c, alice_key)["id"]
    t6 = claim(c, tid6)
    open_channel(c, tid6, t6)
    aid6 = append(c, alice_key, tid6, "scoped").json()["addition"]["id"]
    wact(c, tid6, t6, action="poll")
    s.db.run("INSERT OR REPLACE INTO dispatcher_scopes(client_id,updated_at,updated_by) VALUES(?,?,?)",
             kid_a, s.now(), "test")
    s.db.run("DELETE FROM dispatcher_projects WHERE client_id=?", kid_a)
    code, body = err(append(c, alice_key, tid6, "after scope removed"))
    assert code == 403 and body["error_code"] == "PROJECT_FORBIDDEN"
    r = wact(c, tid6, t6, action="poll")
    assert r.json()["open"] is False and r.json()["items"] == []
    assert s.db.one("SELECT state FROM task_additions WHERE id=?", aid6)["state"] == "failed"

    # client key revoked: bearer rejected, worker delivery stopped
    kid, k3 = new_key(c, "Revocable")
    tid4 = submit(c, k3)["id"]
    t4 = claim(c, tid4)
    open_channel(c, tid4, t4)
    aid4 = append(c, k3, tid4, "key task").json()["addition"]["id"]
    r = c.post(f"/v1/clients/{kid['id']}/revoke", headers=ADMIN)
    assert r.is_success, r.text
    assert append(c, k3, tid4, "after").status_code == 401
    r = wact(c, tid4, t4, action="poll")
    assert r.json()["open"] is False and r.json()["items"] == []
    assert s.db.one("SELECT state, reason FROM task_additions WHERE id=?", aid4)["state"] == "failed"

    # removed and re-added member (new instance): old binding does not carry over
    carol = login(s, c, "carol@example.org")
    tid5 = submit(c, carol)["id"]
    t5 = claim(c, tid5)
    open_channel(c, tid5, t5)
    assert append(c, carol, tid5, "before removal").status_code == 201
    assert c.delete("/v1/members/carol@example.org", headers=ADMIN).is_success
    assert append(c, carol, tid5, "old session").status_code == 401
    # re-add with a fresh session: same email, new instance -> still not the original dispatcher
    r = c.post("/v1/members", headers=ADMIN, json=dict(email="carol@example.org", role="member",
                                                      invite=False, projects=["default"]))
    assert r.status_code == 201, r.text
    s.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
             s.token_hash("tok-carol2"), s.project(), "carol@example.org", s.now(3600))
    carol2 = {"Cookie": s.SESSION_COOKIE + "=tok-carol2", "X-AR-Session": "1"}
    code, body = err(append(c, carol2, tid5, "new instance"))
    assert code == 403 and body["error_code"] == "APPEND_REVOKED"


def test_project_scope_shared_key(rt):
    s, c, now = rt
    p = c.post("/v1/projects", headers=ADMIN, json={"name": "p24"}).json()["name"]
    _, shared = new_key(c, "Shared P24", project=p)
    _, other = new_key(c, "Default Key")
    tid = submit(c, shared)["id"]
    assert s.get_task(tid)["project"] == p
    task = claim(c, tid)
    open_channel(c, tid, task)
    assert append(c, shared, tid, "in project").status_code == 201
    # another project's key cannot even see the task, let alone append or read receipts
    assert c.get(f"/v1/tasks/{tid}", headers=other).status_code == 404
    assert c.get(f"/v1/tasks/{tid}/result", headers=other).status_code == 404
    assert append(c, other, tid, "cross project").status_code == 404
    aid = status(c, shared, tid)["additions"][0]["id"]
    assert c.get(f"/v1/tasks/{tid}/append/{aid}", headers=other).status_code == 404
    # shared key bound to p24 cannot be used to submit into default
    r = c.post("/v1/tasks", headers=shared, json={"prompt": "x", "project": "default"})
    assert r.status_code == 400 and r.json()["error_code"] == "PROJECT_MISMATCH"
    # if the project is closed under it (archived elsewhere), the dispatcher loses the append right
    s.db.run("UPDATE projects SET archived_at=? WHERE name=?", s.now(), p)
    code, body = err(append(c, shared, tid, "archived"))
    assert code == 409 and body["error_code"] == "PROJECT_DELETED"
    r = wact(c, tid, task, action="poll")
    assert r.json()["open"] is False and r.json()["items"] == []
    assert s.db.one("SELECT state, reason FROM task_additions WHERE id=?", aid) == {
        "state": "failed", "reason": "提交人授权已撤销，已停止下发。"}


# ---- 7. concurrency: duplicate idempotency, concurrent polls, append racing seal

def test_concurrency(rt):
    s, c, now = rt
    _, a = new_key(c)
    tid = submit(c, a)["id"]
    task = claim(c, tid)
    open_channel(c, tid, task)

    def post(_):
        return append(c, a, tid, "same text", key="race-key")

    with ThreadPoolExecutor(6) as pool:
        outs = list(pool.map(post, range(6)))
    assert all(r.status_code in (200, 201) for r in outs), [r.text for r in outs]
    assert sum(r.json()["created"] for r in outs) == 1
    assert len({r.json()["addition"]["id"] for r in outs}) == 1
    assert s.db.one("SELECT COUNT(*) n FROM task_additions WHERE task_id=?", tid)["n"] == 1

    # concurrent appends get distinct ids and sequence numbers
    with ThreadPoolExecutor(6) as pool:
        outs = list(pool.map(lambda i: append(c, a, tid, f"c{i}"), range(6)))
    assert all(r.status_code == 201 for r in outs)
    assert len({r.json()["addition"]["id"] for r in outs}) == 6
    assert len(status(c, a, tid)["additions"]) == 7

    # concurrent polls: each claimed item is delivered at most once to the generation; re-fetch is identical
    def poll(_):
        return wact(c, tid, task, action="poll").json()

    with ThreadPoolExecutor(4) as pool:
        polls = list(pool.map(poll, range(4)))
    ids = {i["id"] for p in polls for i in p["items"]}
    assert len(ids) == 7
    assert all(p["items"] for p in polls)
    rows = s.db.all("SELECT state FROM task_additions WHERE task_id=?", tid)
    assert all(r["state"] == "received" for r in rows)

    # seal racing an append: either the item is accepted and returned by seal, or rejected after seal
    for i in range(5):
        out = append(c, a, tid, f"race{i}")
        if out.status_code == 201:
            aid = out.json()["addition"]["id"]
            sealed = wact(c, tid, task, action="seal").json()
            assert sealed["open"] is True and aid in [x["id"] for x in sealed["items"]]
            assert wact(c, tid, task, action="reply", id=aid, state="done", reply="ok").is_success
        else:
            assert out.status_code == 409 and out.json()["error_code"] == "APPEND_SEALED"
    # finish: answer everything claimed and seal
    items = wact(c, tid, task, action="poll").json()["items"]
    for it in items:
        wact(c, tid, task, action="reply", id=it["id"], state="done", reply="ok")
    assert wact(c, tid, task, action="seal").json() == {"open": False, "items": []}


# ---- 8. MCP tools and descriptions

def test_mcp_tools(rt):
    s, c, now = rt
    _, a = new_key(c, "Alice")
    _, b = new_key(c, "Bob")
    server, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with server.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as m:
        headers = a | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"}

        def rpc(method, params, hdrs=None):
            return m.post("/mcp", headers=hdrs or headers,
                          json=dict(jsonrpc="2.0", id=1, method=method, params=params)).json()["result"]

        def call(name, hdrs=None, **args):
            r = rpc("tools/call", dict(name=name, arguments=args), hdrs)
            assert not r.get("isError"), r
            return json.loads(r["content"][0]["text"])

        tools = {t["name"]: t for t in rpc("tools/list", {})["tools"]}
        assert "append_task" in tools
        desc = tools["append_task"]["description"]
        assert "同一件事" in desc and "submit_task" in desc and "continue_from" in desc
        assert "append_task" in tools["submit_task"]["description"]
        assert "append_task" in tools["get_task_status"]["description"] or "can_append" in tools["get_task_status"]["description"]
        for name in ("get_task_status", "get_task_result"):
            d = tools[name]["description"]
            assert "can_append" in d and "append_reason" in d and "additions" in d

        tid = submit(c, a)["id"]
        assert tools["submit_task"]["inputSchema"]["properties"]["append_if_active"]["default"] is False
        assert "attachments" in tools["append_task"]["inputSchema"]["properties"]
        queued = call("submit_task", prompt="queued", continue_from=tid, append_if_active=True)
        assert queued["appended"] and queued["id"] == tid
        first = queued["addition"]["id"]
        task = claim(c, tid)
        open_channel(c, tid, task)
        out = call("append_task", task_id=tid, prompt=SECRET, idempotency_key="mcp-1")
        aid = out["addition"]["id"]
        assert out["task_id"] == tid and out["created"] is True
        assert out["addition"]["state"] == "pending"
        replay = call("append_task", task_id=tid, prompt=SECRET, idempotency_key="mcp-1")
        assert replay["created"] is False and replay["addition"]["id"] == aid
        st = call("get_task_status", task_id=tid)
        assert st["can_append"] is True and [x["id"] for x in st["additions"]] == [first, aid]
        # another dispatcher through MCP sees no additions and cannot append
        bob = b | {"Host": "127.0.0.1:8787", "Accept": "application/json, text/event-stream"}
        bst = call("get_task_status", hdrs=bob, task_id=tid)
        assert bst["can_append"] is False and "append_reason" not in bst and "additions" not in bst
        rb = rpc("tools/call", dict(name="append_task", arguments=dict(task_id=tid, prompt="x")), bob)
        assert rb.get("isError") and "APPEND_FORBIDDEN" in str(rb)
        # worker completes the round
        items = wact(c, tid, task, action="poll").json()["items"]
        assert [i["id"] for i in items] == [first, aid]
        assert wact(c, tid, task, action="reply", id=first, state="done", reply="first").is_success
        assert wact(c, tid, task, action="reply", id=aid, state="done", reply="MCP 回复").is_success
        res = call("get_task_result", task_id=tid)
        assert res["can_append"] is True
        assert res["additions"][0]["reply"] == "first"
        assert res["additions"][1:] == [{"id": aid, "prompt": SECRET, "state": "done", "reply": "MCP 回复",
                                     "reason": None}]


def test_matching_explicit_selection_and_unpaired_option(rt):
    s, c, _ = rt
    tick(s, "gpt", "gpt-test")
    _, a = new_key(c)
    selection = dict(adapter="codex", pin_worker="one:w", model="gpt-6.2-astra", reasoning_effort="high")
    root = submit(c, a, append_if_active=True, **selection)
    assert "appended" not in root and root["created"]
    more = submit(c, a, continue_from=root["id"], append_if_active=True, **selection)
    assert more["appended"] and more["id"] == root["id"]
    next_task = submit(c, a, continue_from=root["id"], append_if_active=False)
    assert "appended" not in next_task and next_task["id"] != root["id"]


def test_old_submission_and_first_unfinished_turn(rt):
    s, c, _ = rt
    _, a = new_key(c)
    root = submit(c, a)["id"]
    child = submit(c, a, continue_from=root, prompt="step")
    assert child["id"] != root and "appended" not in child
    more = submit(c, a, continue_from=child["id"], append_if_active=True, prompt="for root")
    assert more["appended"] and more["id"] == root and not more["created"]
    assert not status(c, a, child["id"])["additions"]
    assert c.post(f"/v1/tasks/{root}/cancel", headers=a).is_success
    now = submit(c, a, continue_from=root, append_if_active=True, prompt="for step")
    assert now["appended"] and now["id"] == child["id"]
    assert c.post(f"/v1/tasks/{child['id']}/cancel", headers=a).is_success
    final = submit(c, a, continue_from=root, append_if_active=True, prompt="new", idempotency_key="new")
    assert final["appended"] is False and final["created"] and final["continued_from"] == root
    replay = submit(c, a, continue_from=root, append_if_active=True, prompt="new", idempotency_key="new")
    assert replay["id"] == final["id"] and not replay["created"] and not replay["appended"]
    assert not status(c, a, final["id"])["additions"]


@pytest.mark.parametrize("override", [
    {"adapter": "claude_code"}, {"model": "gpt-6.2-astra"}, {"pin_worker": "two:w"},
    {"worker_id": "two:w"}, {"prompt": "x"*8001}, {"reasoning_effort": "high"},
])
def test_override_falls_back_once(rt, override):
    s, c, _ = rt
    _, a = new_key(c)
    tick(s, "gpt", "gpt-test-new")
    tid = submit(c, a, adapter="codex", pin_worker="one:w")["id"]
    body = dict(continue_from=tid, append_if_active=True, idempotency_key="once", **override)
    got = submit(c, a, **body)
    assert got["appended"] is False and got["append_reason"] and got["continued_from"] == tid
    assert got["id"] != tid and status(c, a, tid)["additions"] == []
    assert got["adapter"] == override.get("adapter", "codex")
    if override.get("worker_id") or override.get("pin_worker"):
        assert got["pin_worker"] == "two:w"
    if override.get("model"):
        assert got["task_model"] == override["model"]
    replay = submit(c, a, **body)
    assert not replay["created"] and not replay["appended"] and replay["id"] == got["id"]
    assert replay["append_reason"] == got["append_reason"]


def test_auto_permissions_and_limits(rt):
    s, c, _ = rt
    _, a = new_key(c)
    _, bob = new_key(c, "Bob")
    tid = submit(c, a)["id"]
    body = dict(prompt="private", continue_from=tid, append_if_active=True, idempotency_key="k")
    assert c.post("/v1/tasks", headers=bob, json=body).status_code == 404
    assert c.post("/v1/tasks", headers=a, json=body | {"project": "different"}).status_code == 400
    assert not status(c, a, tid)["additions"]
    with ThreadPoolExecutor(5) as pool:
        results = list(pool.map(lambda _: submit(c, a, **body), range(5)))
    assert all(out["appended"] and out["id"] == tid for out in results)
    assert len({out["addition"]["id"] for out in results}) == 1
    assert c.post("/v1/tasks", headers=bob, json=body).status_code == 404
    assert c.post("/v1/tasks", headers=a, json=body | {"prompt": "changed"}).status_code == 409
    assert c.post("/v1/tasks", headers=a, json={"prompt": "normal", "idempotency_key": "k"}).status_code == 409
    for i in range(31):
        assert append(c, a, tid, str(i)).status_code == 201
    full = submit(c, a, prompt="extra", continue_from=tid, append_if_active=True)
    assert not full["appended"] and "32" in full["append_reason"]
    assert len(status(c, a, tid)["additions"]) == 32


def test_auto_seal_race(rt):
    from threading import Barrier
    s, c, _ = rt
    _, a = new_key(c)
    tid = submit(c, a)["id"]
    t = claim(c, tid)
    open_channel(c, tid, t)
    barrier = Barrier(2)
    body = dict(continue_from=tid, append_if_active=True, prompt="race", idempotency_key="racing")

    def race(submitting):
        barrier.wait(timeout=5)
        if submitting:
            return submit(c, a, **body)
        return wact(c, tid, t, action="seal").json()

    with ThreadPoolExecutor(2) as pool:
        got, sealed = pool.map(race, (True, False))
    if got["appended"]:
        assert sealed["open"] and sealed["items"] == [{"id": got["addition"]["id"], "prompt": "race"}]
        assert wact(c, tid, t, action="reply", id=got["addition"]["id"], state="done", reply="ok").is_success
        assert not wact(c, tid, t, action="seal").json()["open"]
    else:
        assert not sealed["open"] and got["continued_from"] == tid and got["created"]
    replay = submit(c, a, **body)
    assert replay["id"] == got["id"] and replay["appended"] == got["appended"] and not replay["created"]
    assert (s.db.one("SELECT COUNT(*) n FROM tasks")["n"]
            + s.db.one("SELECT COUNT(*) n FROM task_additions")["n"]) == 2


@pytest.mark.parametrize("stage", ["queued", "leased", "received"])
def test_permanent_failure_one_private_continuation(rt, stage):
    s, c, _ = rt
    _, a = new_key(c)
    _, other = new_key(c, "Other")
    tid = submit(c, a, max_attempts=1)["id"]
    body = dict(prompt=SECRET, append_if_active=True, continue_from=tid, idempotency_key="original")
    first = submit(c, a, **body)["addition"]["id"]
    second = append(c, a, tid, "more", key="direct").json()["addition"]["id"]
    if stage == "queued":
        s.fail_queued(s.get_task(tid), "PREP_ERROR", "failed")
    else:
        t = claim(c, tid)
        if stage == "received":
            open_channel(c, tid, t)
            assert len(wact(c, tid, t, action="poll").json()["items"]) == 2
        r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
            worker_id="one:w", attempt=t["attempt"], leased_at=t["leased_at"], status="failed",
            error_code="NO_PROGRESS" if stage == "received" else "PREP_ERROR"))
        assert r.is_success, r.text
    rows = s.db.all("SELECT * FROM tasks WHERE continued_from=?", tid)
    assert len(rows) == 1 and rows[0]["status"] == "queued"
    dest = rows[0]["id"]
    assert SECRET not in str(status(c, other, dest))
    assert submit(c, a, **body)["addition"]["id"] == first
    assert append(c, a, tid, "more", key="direct").json()["addition"]["id"] == second
    task = claim(c, dest, "two")
    open_channel(c, dest, task, "two")
    items = wact(c, dest, task, "two", action="poll").json()["items"]
    assert [it["id"] for it in items] == [first, second]
    for it in items:
        assert wact(c, dest, task, "two", action="reply", id=it["id"], state="done", reply="ok").is_success
    assert not wact(c, dest, task, "two", action="seal").json()["open"]
    assert all(x["forwarded_to"] == dest and x["reply"] == "ok" for x in status(c, a, tid)["additions"])
    assert c.get(f"/v1/tasks/{tid}/append/{first}", headers=a).json()["addition"]["state"] == "done"


def test_provider_block_is_scoped_to_the_current_addition(rt):
    s, c, _ = rt
    _, sender = new_key(c)
    tid = submit(c, sender)["id"]
    task = claim(c, tid)
    open_channel(c, tid, task)
    current = append(c, sender, tid, "current change").json()["addition"]["id"]
    pending = append(c, sender, tid, "later change").json()["addition"]["id"]
    assert wact(c, tid, task, action="poll").is_success
    channel = {"id": "synthetic", "name": "Test"}
    rid = s.safety_tasks.refused(s, tid, "illegal", channel=channel, leased_at=task["leased_at"])
    assert rid and s.safety_tasks.refused(s, tid, "illegal") == rid
    event, = s.db.all("SELECT * FROM safety_events")
    assert (event["task_id"], event["addition_id"], event["channel_id"]) == (tid, current, "synthetic")
    assert not s.safety_tasks.repeated(s, s.get_task(tid))
    assert not s.safety_tasks.repeated(s, {"id": pending})
    assert s.safety_tasks.repeated(s, {"id": current})
    other = login(s, c, "member@example.org")
    r = c.post("/v1/tasks", headers=other, json={"prompt": "current change"})
    assert r.status_code == 400 and r.json()["error_code"] == "safety_provider"
    assert submit(c, other, prompt="later change")["id"]
