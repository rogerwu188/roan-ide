"""Synthetic worker protocol only, using the same isolated site as CONT-QUOTA."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from server.task_rules import RUN_INSTRUCTION
from sources_util import subscriptions_first  # noqa: F401
from test_cont_quota_acceptance import (ADMIN, BASE, PROJECT, REPO, WORKER, lease, rt, submit,
                                        succeed, task)


def chain(rt, **kwargs):
    s, c, key = rt
    root = submit(c, key, prompt="root", repo=REPO, base_ref=BASE, push=True, **kwargs)
    assert lease(c, "one:w")["id"] == root
    sha = succeed(c, root, "one:w", "native-private", "root")
    return root, sha


def test_busy_handoff_and_return(rt, subscriptions_first):
    s, c, key = rt
    root, sha = chain(rt)
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('one','claude_code',1)")
    busy = submit(c, ADMIN, prompt="busy", pin_worker="one:w")
    assert lease(c, "one:w")["id"] == busy
    args = dict(prompt="step", continue_from=root, base_ref="new-base", idempotency_key="same")
    tid = submit(c, key, **args)
    assert submit(c, key, **args) == tid
    view = task(c, key, tid)
    assert view["queue_reason"] == "awaiting_lease" and view["handoff_reason"] == "busy"
    assert view["expected_worker_id"] is None
    row = next(t for t in c.get("/v1/tasks", headers=ADMIN).json()["tasks"] if t["id"] == tid)
    assert (row["queue_reason"], row["handoff_reason"]) == ("awaiting_lease", "busy")
    assert c.get("/v1/slots", headers=ADMIN).json()["queue_reasons"][0]["queue_reason"] == "awaiting_lease"
    got = lease(c, "one:x")
    assert (got["id"], got["adapter"], got["base_ref"]) == (tid, "codex", "new-base")
    assert all(part in got["prompt"] for part in (sha, "summary root: done", "step"))
    assert not got["native_session_id"] and "native-private" not in str(got)
    assert s.get_task(busy)["status"] == "leased"
    assert lease(c, "two:w") is None
    s.unlease(tid, "one:x")
    assert s.get_task(tid)["status"] == "queued"
    s.db.run("UPDATE workers SET status='offline' WHERE id='one:w'")
    assert lease(c, "two:w")["id"] == tid
    receipt = next(r for r in reversed(s.receipts.history(s.db, tid)) if r["type"] == "handoff")
    assert receipt["reason"] == "offline" and receipt["to_worker"] == "two:w"


def test_no_candidate_explicit_and_privacy(rt):
    s, c, key = rt
    root, _ = chain(rt)
    other = c.post("/v1/clients", headers=ADMIN, json={"name": "other", "project": PROJECT}).json()
    h = {"Authorization": "Bearer " + other["key"]}
    assert c.post("/v1/tasks", headers=h, json=dict(prompt="other", continue_from=root)).status_code == 404
    tid = submit(c, key, prompt="step", continue_from=root, adapter="codex")
    s.db.run("UPDATE workers SET features='[]' WHERE id!='one:w'")
    assert lease(c, "one:w") is None and lease(c, "two:w") is None
    assert task(c, key, tid)["queue_reason"] == "no_matching_executor"
    groups = c.get("/v1/slots", headers=ADMIN).json()["queue_reasons"]
    assert groups[0]["queue_reason"] == "no_matching_executor"
    s.db.run("""UPDATE workers SET features='["prep"]' WHERE id='two:w'""")
    got = lease(c, "two:w")
    assert got["id"] == tid and got["adapter"] == "codex" and not got["native_session_id"]


@pytest.mark.parametrize("historical_pin", [False, True])
def test_race_and_rollback(rt, monkeypatch, historical_pin):
    s, c, key = rt
    root, _ = chain(rt, **({"pin_worker": "one:w"} if historical_pin else {}))
    s.db.run("UPDATE workers SET status='offline' WHERE id='one:w'")
    tid = submit(c, key, prompt="step", continue_from=root)
    if historical_pin:
        assert task(c, key, tid)["handoff_reason"] == "offline"
    with monkeypatch.context() as patch:
        patch.setattr(s.continuation, "context", lambda *_: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            lease(c, "two:w")
    assert s.get_task(tid)["status"] == "queued"
    assert not any(r["type"] == "handoff" for r in s.receipts.history(s.db, tid))
    barrier = Barrier(2)

    def grab(wid):
        client = TestClient(s.app)
        try:
            barrier.wait(timeout=10)
            return lease(client, wid)
        finally:
            client.close()

    with ThreadPoolExecutor(2) as pool:
        assert [g["id"] for g in pool.map(grab, ["two:w", "one:x"]) if g] == [tid]


@pytest.mark.parametrize("block", ["unpublished", "named", "running", "private"])
def test_constraints(rt, block):
    s, c, key = rt
    root, _ = chain(rt, **({"session_key": "named"} if block == "named" else {}))
    tid = submit(c, key, prompt="step", continue_from=root, when_busy="wait")
    if block == "unpublished":
        s.db.run("UPDATE tasks SET result=? WHERE id=?", json.dumps({"commit_sha": "b"*40}), root)
    if block == "running":
        s.db.run("UPDATE tasks SET status='running' WHERE id=?", root)
    if block == "private":
        s.record_pool("one", "private", [], "synthetic")
    s.db.run("UPDATE workers SET status='offline' WHERE id='one:w'")
    if block == "unpublished":
        got = lease(c, "two:w")
        assert got["id"] == tid and "start_from" not in got and "b"*40 not in got["prompt"]
    else:
        assert lease(c, "two:w") is None
        assert s.get_task(tid)["status"] == "queued"


def test_soft_preference_cannot_hold_batch(rt, monkeypatch):
    s, c, key = rt
    chain(rt)
    first, second = [submit(c, key, prompt="independent", repo=REPO) for _ in range(2)]
    monkeypatch.setattr(s, "polling", {"one:w": 1})
    assert lease(c, "two:w")["id"] == second
    assert lease(c, "one:w")["id"] == first


def test_heavy_limit_and_failed_requeue(rt):
    s, c, key = rt
    root, _ = chain(rt)
    tid = submit(c, key, prompt="heavy step", continue_from=root, resource_class="heavy")
    assert lease(c, "one:w")["id"] == tid
    s.db.run("UPDATE tasks SET created_at=?, finished_at=? WHERE id=?", s.now(-4000), s.now(-3800), root)
    s.db.run("UPDATE tasks SET created_at=?, started_at=? WHERE id=?", s.now(-3600), s.now(-3500), tid)
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id="one:w", status="failed", error_code="WORKER_UPGRADE"))
    assert r.json()["status"] == "queued"
    s.op_set_heavy_limit(1)
    blocker = submit(c, ADMIN, prompt="heavy blocker", priority=0, resource_class="heavy", pin_worker="one:w")
    assert lease(c, "one:w")["id"] == blocker
    # The source heavy place is occupied. The destination has a free place.
    assert task(c, key, tid)["queue_reason"] == "awaiting_lease"
    assert lease(c, "two:w")["id"] == tid


def test_normal_session_compat_and_no_native(rt):
    s, c, key = rt

    def response(**more):
        r = c.post("/openai/v1/responses", headers=key, json=dict(
            input="hello", background=True, **more))
        assert r.is_success, r.text
        return r.json()["id"]

    first = response()
    root = lease(c, "one:w")["id"]
    assert c.post(f"/w/tasks/{root}/complete", headers=WORKER, json=dict(
        worker_id="one:w", status="succeeded", native_session_id="secret-session",
        result={"final_text": "useful summary"})).is_success
    s.apply_usage_report("one", {"claude_code": {"health": "auth"}})
    second = response(previous_response_id=first)
    got = lease(c, "two:w")
    assert got["id"] == second.removeprefix("resp_")
    assert got["id"] in got["work_subdir"] and "useful summary" in got["prompt"]
    assert "secret-session" not in str(got)


def test_revoked_access_blocks_claim(rt):
    s, c, key = rt
    root, _ = chain(rt)
    tid = submit(c, key, prompt="step", continue_from=root)
    s.db.run("UPDATE workers SET status='offline' WHERE id='one:w'")
    s.db.run("UPDATE client_keys SET revoked_at=? WHERE id=?", s.now(), s.get_task(tid)["client_key_id"])
    assert not lease(c, "two:w")
    assert task(c, ADMIN, tid)["queue_reason"] == "session_scope"


def test_legacy_upgrade_keeps_fifo_and_recovers_requeue_time(rt, monkeypatch):
    s, c, key = rt
    root, _ = chain(rt)
    head, side = [submit(c, key, prompt="old", continue_from=root, priority=p) for p in (7, 0)]
    old = s.now(-1800)
    s.db.run("UPDATE tasks SET created_at=? WHERE id=?", s.now(-2000), root)
    s.db.run("UPDATE tasks SET created_at=?,policy_overridden=1 WHERE id IN (?,?)", old, head, side)
    s.db.run("UPDATE tasks SET started_at=? WHERE id=?", old, head)
    instant = datetime.fromisoformat(s.now().replace("Z", "+00:00"))
    monkeypatch.setattr(s, "now", lambda offset=0: (instant+timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    s.db.event(head, "requeued", {"reason": "WORKER_UPGRADE"})
    path = s.db.path
    # The legacy schema predates both queued_at and its dependent index.
    s.db.run("DROP INDEX queued_system_pins")
    for col in ("queued_at", "adapter_inherited", "handoff_reason"):
        s.db.run(f"ALTER TABLE tasks DROP COLUMN {col}")
    s.db.conn.close()
    s.db = s.DB(path)
    assert s.db.one("SELECT 1 FROM sqlite_master WHERE type='index' AND name='queued_system_pins'")
    assert task(c, key, side)["queue_reason"] == "session_busy"
    s.polling["one:w"] = 1  # an actual poll may take this freshly requeued turn
    assert lease(c, "two:w") is None
    assert s.get_task(head)["queued_at"] > s.now(-900)
    s.apply_usage_report("one", {"claude_code": {"health": "quota"}})
    assert lease(c, "two:w")["id"] == head
    assert lease(c, "one:x") is None
    succeed(c, head, "two:w", "new-native", "head")
    # Side was prequeued behind head; once its predecessors have been done for the full backlog
    # window it moves on (root finished before head started, head finished 15+ minutes ago).
    s.db.run("UPDATE tasks SET finished_at=? WHERE id=?", s.now(-1900), root)
    s.db.run("UPDATE tasks SET finished_at=? WHERE id=?", s.now(-901), head)
    assert lease(c, "one:x")["id"] == side


def test_scoped_references_and_missing_evidence(rt, monkeypatch):
    s, c, key = rt
    root, _ = chain(rt)
    s.db.run("UPDATE tasks SET result=? WHERE id=?", json.dumps({
        "final_text": "summary https://example.invalid/private " + "a"*40,
        "push": {"pushed": True, "branch": "unrelated", "commit_sha": "a"*40}}), root)
    for aid, expiry in [("valid", 900), ("expired", -1), ("wrong-site", 900)]:
        s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,sha256,key,status,created_at,ready_at,expires_at)
                  VALUES(?,?,'output','a.txt',42,?,?,'ready',?,?,?)""",
                 aid, root, "b"*64, aid, s.now(), s.now(), s.now(expiry))

    def check(row):
        if row["id"] != "valid":
            raise s.HTTPException(403)

    monkeypatch.setattr(s, "check_object", check)
    s.db.run("UPDATE workers SET status='offline' WHERE id='one:w'")
    tid = submit(c, key, prompt="read", continue_from=root)
    got = lease(c, "two:w")
    assert got["id"] == tid and "valid" in got["prompt"] and "无可靠证据" in got["prompt"]
    assert not any(word in str(got) for word in ("expired", "wrong-site", "unrelated", "a"*40, "example.invalid"))


def test_worker_per_turn_preparation(rt, tmp_path, monkeypatch):
    """Worker dispatch in a temporary root. Git transport, adapters and push are all synthetic."""
    import asyncio
    from pathlib import Path
    from unittest.mock import Mock
    from worker import main as worker

    s, c, key = rt
    root, sha = chain(rt)
    s.apply_usage_report("one", {"claude_code": {"health": "quota"}})
    seen, pushed, starts = [], {}, []

    def checkout(mirror, url, dest, start, branch, ctx):
        assert dest.is_relative_to(tmp_path)
        starts.append(start)
        dest.mkdir(parents=True)
        return {"commit": "a"*40, "base_ref": start, "branch": branch}

    def push(dest, url, branch, start, *, authorize, round, round_base, **options):
        assert round == 0 and round_base == branch and authorize()
        assert start == "a"*40
        pushed[branch] = str(len(pushed) + 1)*40
        return {"branch": branch, "pushed": True, "commit_sha": pushed[branch]}

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, prompt, cwd, resume=None, **kw):
            seen.append((Path(cwd), prompt, resume))

        async def result(self):
            return dict(ok=True, exit_code=0, final_text="done", native_session_id="new-native")

    async def post(path, body):
        return c.post(path, headers=WORKER, json=body)

    monkeypatch.setattr(worker.prep, "ensure_mirror", lambda *_: (tmp_path, "synthetic"))
    monkeypatch.setattr(worker.prep, "checkout", checkout)
    monkeypatch.setattr(worker.prep, "push", push)
    monkeypatch.setattr(worker.prep, "head", lambda *_: str(len(pushed) + 1)*40)
    monkeypatch.setattr(worker.prep, "contains", lambda *_: True)   # no real checkout here
    monkeypatch.setattr(worker.deps, "ensure", lambda *_: None)
    monkeypatch.setitem(worker.ADAPTERS, "codex", Agent)
    w = worker.Worker.__new__(worker.Worker)
    w.__dict__.update(work_root=tmp_path / "work", worker_id="one:x", live_adapters={}, stopping=False,
                      busy_dirs=set(), retrying={}, adapters=["codex"], procs=Mock(), post=post)
    parent = root
    for n in range(4):
        tid = submit(c, key, prompt=f"step {n}", continue_from=root if n == 3 else parent)
        asyncio.run(w.run_task(lease(c, "one:x")))
        assert s.get_task(tid)["status"] == "succeeded"
        cwd, prompt, resume = seen[-1]
        assert prompt.startswith(RUN_INSTRUCTION + "\n\n") and prompt.count(RUN_INSTRUCTION) == 1
        # The first turn after the move starts a session on the new machine. Later turns of that line reuse it.
        assert resume == (None if n == 0 else "new-native"), n
        assert cwd == w.work_root / "projects" / PROJECT / tid
        # A resumed session already holds its direct parent. A fork gets that parent again.
        assert f"step {n}" in prompt and ("【本次要求】" in prompt) == (n in (0, 3))
        if n in (0, 3):
            assert sha in prompt
        assert f"ar/{PROJECT}-{tid}" in pushed
        assert starts[-1] == (sha if n in (0, 3) else pushed[f"ar/{PROJECT}-{parent}"])
        parent = tid
    assert len(pushed) == 4


def test_quota_on_turn_and_event_only_push(rt):
    s, c, key = rt
    root = submit(c, key, prompt="root", repo=REPO, base_ref=BASE, push=True)
    assert lease(c, "one:w")["id"] == root
    ref = dict(pushed=True, branch=f"ar/{root}", commit_sha="f"*40)
    assert c.post(f"/w/tasks/{root}/events", headers=WORKER, json=dict(
        worker_id="one:w", events=[dict(kind="push", payload=ref)])).is_success
    assert c.post(f"/w/tasks/{root}/complete", headers=WORKER, json=dict(
        worker_id="one:w", status="succeeded", native_session_id="root-native",
        result={"commit_sha": ref["commit_sha"], "final_text": "summary sk-synthetic999"})).is_success
    tid = submit(c, key, continue_from=root, prompt="next")
    assert lease(c, "one:w")["native_session_id"] == "root-native"
    s.apply_usage_report("one", {"claude_code": {"health": "quota", "quota": {
        "type": "rate_limit_event", "rate_limit_info": {"rateLimitType": "five_hour", "utilization": 1}}}})
    assert c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id="one:w", status="failed", error_code="QUOTA")).json()["status"] == "queued"
    view = task(c, key, tid)
    assert view["handoff_reason"] == "quota" and view["queue_reason"] == "awaiting_lease"
    assert "5 小时额度已满，恢复时间未知" in view["queue_reason_text"]
    got = lease(c, "one:x")
    assert got["id"] == tid and got["attempt"] == 0 and ref["commit_sha"] in got["prompt"]
    assert got["base_ref"] == ref["commit_sha"] and "sk-synthetic999" not in got["prompt"]
    assert got["prompt"][got["prompt_prefix"]["chars"]:] == "next"
    assert s.receipts.history(s.db, tid)[-1]["handoff"]["to_worker"] == "one:x"
    assert "5 小时额度已满，恢复时间未知" in s.receipts.history(s.db, tid)[-1]["message"]


def test_handoff_rechecks_destination_actions(rt):
    s, c, key = rt
    root, _ = chain(rt)
    s.op_set_machine_heavy_limit("one", 0)
    s.op_set_machine_heavy_limit("two", 0, heavy_rules=s.default_machine_rules() | {"actions": []})
    tid = submit(c, key, prompt="跑全量测试", continue_from=root)
    assert not lease(c, "one:w")
    # Classify on the receiving host immediately.
    assert task(c, key, tid)["queue_reason"] == "awaiting_lease"
    got = lease(c, "two:w")
    assert (got["id"], got["resource_class"]) == (tid, "light")
    assert s.host_heavy_running("two") == 0


def test_historical_pin_queued_chain(rt, monkeypatch, subscriptions_first):
    s, c, key = rt
    root, sha = chain(rt, pin_worker="one:w")
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('one','claude_code',1)")
    busy = submit(c, ADMIN, prompt="busy", pin_worker="one:w")
    assert lease(c, "one:w")["id"] == busy
    first = submit(c, key, prompt="first", continue_from=root)
    second = submit(c, key, prompt="second", continue_from=first, when_busy="wait")
    original = s.get_task(root)
    # Legacy continuations stored inherited adapters as overrides.
    s.db.run("UPDATE tasks SET adapter_inherited=NULL,policy_overridden=1 WHERE id IN (?,?)", first, second)
    start = datetime.fromisoformat(s.get_task(second)["created_at"].replace("Z", "+00:00"))
    monkeypatch.setattr(s, "now", lambda offset=0: (
        start + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    s.db.run("UPDATE workers SET last_heartbeat_at=?", s.now())
    assert task(c, key, second)["queue_reason"] == "session_busy"
    view = task(c, key, first)
    assert (view["queue_reason"], view["handoff_reason"]) == ("awaiting_lease", "busy")
    got = lease(c, "one:x")
    assert got["id"] == first and got["adapter"] == "codex"
    assert sha in got["prompt"] and not got["native_session_id"]
    assert lease(c, "two:w") is None
    next_sha = succeed(c, first, "one:x", "new-native", "first")
    got = lease(c, "two:w")
    assert got["id"] == second and got["base_ref"] == next_sha and not got["native_session_id"]
    assert all(part in got["prompt"] for part in (sha, next_sha, "summary first: done", "second"))
    assert "new-native" not in str(got) and "native-private" not in str(got)
    assert s.get_task(second)["continued_from"] == first
    assert s.get_task(root) == original and s.get_task(busy)["status"] == "leased"


@pytest.mark.parametrize("block", ["pin", "workdir", "private", "missing", "unpublished", "old_worker", "adapter"])
def test_historical_pin_guards(rt, block, subscriptions_first):
    s, c, key = rt
    root, _ = chain(rt, pin_worker="one:w")
    tid = submit(c, key, prompt="next", continue_from=root, adapter="claude_code" if block == "adapter" else None)
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-901), tid)
    if block == "pin":
        s.db.run("UPDATE tasks SET pin_worker='one:w' WHERE id=?", tid)
    elif block == "workdir":
        s.db.run("UPDATE tasks SET workdir='/synthetic' WHERE id=?", tid)
    elif block == "private":
        s.record_pool("one", "private", [], "synthetic")
    elif block in ("missing", "unpublished"):
        data = {} if block == "missing" else {"commit_sha": "e"*40}
        s.db.run("UPDATE tasks SET result=? WHERE id=?", json.dumps(data), root)
    elif block == "old_worker":
        s.db.run("UPDATE workers SET features='[]' WHERE id!='one:w'")
    if block in ("missing", "unpublished"):
        got = lease(c, "one:x")
        assert got["id"] == tid and "start_from" not in got and "e"*40 not in got["prompt"]
        return
    if block == "adapter" and subscriptions_first:
        got = lease(c, "one:x")
        assert (got["id"], got["adapter"]) == (tid, "codex")
        assert not got["native_session_id"] and "native-private" not in str(got)
        assert "summary root: done" in got["prompt"] and "next" in got["prompt"]
        assert lease(c, "two:w") is None
        return
    assert lease(c, "one:x") is None
    if block == "adapter":
        got = lease(c, "two:w")
        assert got["id"] == tid and got["adapter"] == "claude_code"
    else:
        assert lease(c, "two:w") is None
        assert s.get_task(tid)["status"] == "queued"


def test_historical_pin_checks_intermediate_progress(rt):
    s, c, key = rt
    root, _ = chain(rt, pin_worker="one:w")
    parent = submit(c, key, prompt="same station", continue_from=root)
    s.polling["one:w"] = 1  # only a ready, polling owner has native-session preference
    assert lease(c, "two:w") is None
    got = lease(c, "one:w")
    assert got["id"] == parent and got["native_session_id"] == "native-private"
    assert c.post(f"/w/tasks/{parent}/complete", headers=WORKER, json=dict(
        worker_id="one:w", status="succeeded", result={"final_text": "unverified"})).is_success
    tid = submit(c, key, prompt="next", continue_from=parent)
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-901), tid)
    got = lease(c, "two:w")
    assert got["id"] == tid and got["start_from"]["task"] == root
    assert "unverified" in got["prompt"] and not got["native_session_id"]


def test_policy_pinned_root_and_legacy_explicit_adapter(rt):
    s, c, key = rt
    s.set_machine("one", {"num": 4})
    root, sha = chain(rt, pin_worker=f"{4:d}#")
    first = submit(c, key, prompt="first", continue_from=root)
    original, follow = s.get_task(root), s.get_task(first)
    assert original["pin_worker"] == "one:w" and original["adapter"] == "claude_code"
    assert original["adapter_auto"] and not original["policy_overridden"]
    assert follow["adapter_inherited"] == 1 and not follow["pin_worker"]
    busy = submit(c, ADMIN, prompt="busy", pin_worker="one:w", priority=0)
    assert lease(c, "one:w")["id"] == busy
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-901), first)
    assert task(c, key, first)["queue_reason"] == "awaiting_lease"
    got = lease(c, "two:w")
    assert got["id"] == first and sha in got["prompt"] and not got["native_session_id"]
    assert got["adapter"] == "claude_code"
    succeed(c, first, "two:w", "synthetic-next", "first")
    second = submit(c, key, prompt="second", continue_from=first)
    s.db.run("""UPDATE tasks SET adapter_inherited=NULL,policy_overridden=1,adapter='codex',queued_at=?
                WHERE id=?""", s.now(-901), second)
    s.db.run("""UPDATE workers SET adapters='["claude_code"]' WHERE id='two:w'""")
    assert task(c, key, second)["handoff_reason"] == "requested"
    assert lease(c, "two:w") is None
    got = lease(c, "one:x")
    assert got["id"] == second and got["adapter"] == "codex"
    assert s.get_task(root) == original and s.get_task(busy)["status"] == "leased"


def test_pages_while_a_follow_up_of_a_pinned_order_waits(rt):
    """12-25: the lists do not read every column. The machine page answered 500 as long as such an order was queued."""
    s, c, key = rt
    s.set_machine("one", {"num": 4})
    root, _ = chain(rt, pin_worker=f"{4:d}#")
    tid = submit(c, key, prompt="next", continue_from=root)
    busy = submit(c, ADMIN, prompt="busy", pin_worker="one:w", priority=0)
    assert lease(c, "one:w")["id"] == busy
    for age in (0, 901):
        s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-age), tid)
        s.db.pages.clear()
        for path in ("/v1/slots", "/v1/tasks?limit=50", "/v1/tasks?status=queued", f"/v1/tasks/{tid}"):
            r = c.get(path, headers=ADMIN)
            assert r.status_code == 200, (path, age, r.text)
        reasons = c.get("/v1/slots", headers=ADMIN).json()["queue_reasons"]
        assert sum(r["count"] for r in reasons) == 1


@pytest.mark.parametrize("case", ["overflow", "skipped", "failure", "pending", "uploading", "missing",
                                  "wrong_owner", "recovered", "ready", "old", "expired"])
def test_pinned_chain_checks_intermediate_delivery(rt, monkeypatch, case):
    s, c, key = rt
    root, sha = chain(rt, pin_worker="one:w")
    middle = submit(c, key, prompt="produce", continue_from=root)
    assert lease(c, "one:w")["id"] == middle
    succeed(c, middle, "one:w", "native-middle", "middle")
    parent = submit(c, key, prompt="review", continue_from=middle)
    assert lease(c, "one:w")["id"] == parent
    succeed(c, parent, "one:w", "native-parent", "parent")
    tid = submit(c, key, prompt="next", continue_from=parent)
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-901), tid)
    p = s.get_task(middle)
    data = json.loads(p["result"])
    data["final_text"] = "文件：outputs/other.txt" if case == "ready" else "目录 outputs/v1.2/"
    when = s.now(-7200) if case == "old" else p["leased_at"]
    if case == "overflow":
        data["outputs_incomplete"] = {"limit": 20, "not_uploaded": 1}
    if case in ("skipped", "failure", "pending", "recovered", "old"):
        event = {"skipped": "too large"} if case == "skipped" else {"error": "OUTPUT_UPLOAD"}
        s.db.run("INSERT INTO events(task_id,ts,kind,payload) VALUES(?,?,'attachment',?)",
                 middle, when, json.dumps(event))
    if case in ("pending", "recovered", "old"):
        done = int(case == "recovered")
        s.db.run("""INSERT INTO delivery_runs(tid,run,worker,attempt,leased,expires,missing)
                    VALUES(?,'run','one:w',?,?,?,?)""", middle, p["attempt"], when, s.now(300), 1-done)
        s.db.run("""INSERT INTO delivery_files(item,run,name,size,sha,aid,done)
                    VALUES('item','run','a.txt',42,?,'a_synthetic',?)""", "b"*64, done)
    if case in ("ready", "recovered", "wrong_owner", "missing"):
        data["outputs"] = ["a.txt"]
    if case in ("ready", "recovered", "wrong_owner", "uploading", "old", "expired"):
        s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,sha256,key,status,created_by,
                    created_at,ready_at,expires_at) VALUES('a_synthetic',?,'output','a.txt',42,?,'synthetic',?,?,?,?,?)""",
                 middle, "b"*64, "uploading" if case in ("uploading", "old") else "ready",
                 "two:w" if case == "wrong_owner" else "one:w", when, when, s.now(-1 if case == "expired" else 900))
    monkeypatch.setattr(s, "attachment_key", lambda *args: "synthetic")
    s.db.run("UPDATE tasks SET result=? WHERE id=?", json.dumps(data), middle)
    view = task(c, key, tid)
    got = lease(c, "two:w")
    if case in ("ready", "recovered", "old"):
        assert view["handoff_reason"] == "unpolled" and view["queue_reason"] == "awaiting_lease"
        assert got["id"] == tid and sha in got["prompt"]
        assert ("a_synthetic" in got["prompt"]) == (case != "old")
    else:
        assert got["id"] == tid and got["start_from"]["task"] == parent
        assert "a_synthetic" not in str(got) and "未上传文件不可用" in got["prompt"]


def test_pushed_directory_in_pinned_root_receipt(rt, subscriptions_first):
    s, c, key = rt
    root = submit(c, key, prompt="prepare patch", pin_worker="one:w", repo=REPO, base_ref=BASE, push=True)
    assert lease(c, "one:w")["adapter"] == "claude_code"
    branch, sha = f"ar/{PROJECT}-{root}", "a"*40
    receipt = dict(final_text="已推送 docs/ide-patches/roan-provider-exec-0.1.4/，"
                              "同一份也放在 `outputs/roan-provider-exec-0.1.4/`",
                   commit_sha=sha, push=dict(branch=branch, commit_sha=sha, pushed=True))
    response = c.post(f"/w/tasks/{root}/complete", headers=WORKER, json=dict(
        worker_id="one:w", status="succeeded", result=receipt, native_session_id="native-root"))
    assert response.is_success and response.json()["ok"]
    middle = submit(c, key, prompt="review", continue_from=root)
    assert lease(c, "one:w")["id"] == middle
    mid_sha = succeed(c, middle, "one:w", "native-middle", "review")
    original = s.get_task(root)
    assert original["adapter_auto"] and not original["policy_overridden"]
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('one','claude_code',1)")
    busy = submit(c, ADMIN, prompt="busy", pin_worker="one:w")
    assert lease(c, "one:w")["id"] == busy
    tid = submit(c, key, prompt="continue review", continue_from=middle)
    assert not s.get_task(tid)["pin_worker"] and s.get_task(tid)["adapter_inherited"] == 1
    tail = submit(c, key, prompt="later", continue_from=tid, when_busy="wait")
    # The older turn was pinned, but the current follow-up can move at once.
    view = task(c, key, tid)
    assert view["queue_reason"] == "awaiting_lease" and view["handoff_reason"] == "busy"
    assert "已放宽" in view["queue_reason_text"] and view["expected_worker_id"] is None
    assert task(c, key, tail)["queue_reason"] == "session_busy"
    got = lease(c, "two:w")
    assert got["id"] == tid and got["base_ref"] == mid_sha and not got["native_session_id"]
    assert all(ref in got["prompt"] for ref in (branch, sha, f"ar/{middle}", mid_sha, "continue review"))
    assert lease(c, "one:x") is None and s.get_task(tail)["status"] == "queued"
    assert s.get_task(root) == original and s.get_task(busy)["status"] == "leased"


@pytest.mark.parametrize("summary,blocked", [
    ("目录 `outputs/release-2.0/`", False),
    ("示例：`outputs/report.pdf`", False),
    ("已推送 docs/report.pdf，副本也放在 `outputs/report.pdf`", False),
    ("outputs/report.pdf", True),
    ("完整结果在 outputs/report.pdf，请从原工位取回。", True),
    ("输出路径：outputs/out.csv", True),
    ("示例：outputs/demo.pdf，实际为 outputs/archive/report.pdf", True),
    ("已推送 docs/other.pdf，副本也放在 `outputs/report.pdf`", True),
    ("副本也放在 outputs/report.pdf", True),
    ("示例：outputs/demo.pdf，未上传", True),
    ("不是示例：outputs/out.csv", True),
    ("已生成 `outputs/report.pdf`", True),
    ("仅保留在本机 outputs/archive/", True),
    ("outputs/result.zip，未上传", True),
])
def test_legacy_output_receipt_poll(rt, summary, blocked):
    s, c, key = rt
    root, sha = chain(rt, pin_worker="one:w")
    data = json.loads(s.get_task(root)["result"])
    data["final_text"] = summary
    s.db.run("UPDATE tasks SET result=? WHERE id=?", json.dumps(data), root)
    tid = submit(c, key, prompt="next", continue_from=root)
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-901), tid)
    view = task(c, key, tid)
    got = lease(c, "two:w")
    assert view["handoff_reason"] == "unpolled" and got["id"] == tid and sha in got["prompt"]
    if blocked:
        assert "未上传文件不可用" in got["prompt"] and not got.get("previous_outputs")
