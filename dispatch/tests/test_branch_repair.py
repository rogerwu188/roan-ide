"""Real MCP tools, temporary SQLite and local Git objects. No remote transport or executor."""
import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from test_code_delivery import A, B, C, W, finish, legacy_chain
from test_cont_quota_acceptance import ADMIN, PROJECT, REPO, WORKER, lease as legacy_lease, register, rt, submit, task

ORDER = dict(repo=REPO, base_ref="ar-release", push=True, task_type="coding", prompt="repair")


def lease(c, wid):
    from worker.main import lease_payload
    payload = lease_payload(wid)
    payload["features"].remove("completion_replay")  # finish() below plays a worker that sends no completion key
    response = c.post("/w/lease?wait=0", headers=WORKER, json=payload)
    assert response.is_success, response.text
    return response.json()["task"]


def mcp(s, key, name, **args):
    from server import mcp_app
    user = s.bearer_user(key["Authorization"].split()[1])
    previous = mcp_app.CURRENT_USER.set(user)
    try:
        response = asyncio.run(s.mcp_server.call_tool(name, args))
        assert not getattr(response, "is_error", False), response.content[0].text
        return getattr(response, "structured_content", None) or json.loads(response.content[0].text)
    finally:
        mcp_app.CURRENT_USER.reset(previous)


def empty_parent(s, c, key):
    root = mcp(s, key, "submit_task", **ORDER)["id"]
    assert lease(c, W)["id"] == root
    assert finish(c, root, A, A).is_success
    assert task(c, key, root)["error_code"] == "DELIVERY_NO_CHANGES"
    return root


def register_current(c, host="one"):
    """Exercise the worker registration payload, with all device reports stubbed."""
    from worker import main as worker

    async def post(path, body):
        assert path == "/w/register" and "branch_repair" in body["features"]
        return c.post(path, headers=WORKER, json=body)

    w = worker.Worker.__new__(worker.Worker)
    w.__dict__.update(host=host, name="w", adapters=["claude_code"], local_concurrency=1, max_concurrency=1,
                      url="synthetic", code_report=dict, runtime_report=dict, onboard_report=dict,
                      machine_report=AsyncMock(return_value={}), post=post, note_package=Mock(), note_slots=Mock(),
                      note_onboard=Mock(), backoff=Mock(wait=AsyncMock(side_effect=AssertionError("registration"))))
    asyncio.run(w.register())
    assert w.worker_id == host + ":w"


@pytest.mark.parametrize("parked", [False, True])
def test_mcp_worker_and_receipts(rt, tmp_path, monkeypatch, parked):
    from worker import main as worker
    s, c, key = rt
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(path, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                        *args], cwd=path, text=True).strip()

    origin, mirror = tmp_path / "origin", tmp_path / "mirror"
    git(tmp_path, "init", "-q", "-b", "ar-release", str(origin))
    git(origin, "commit", "--allow-empty", "-qm", "base")
    git(tmp_path, "init", "-q", "--bare", str(mirror))
    git(mirror, "remote", "add", "origin", str(origin))
    seen = []

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, prompt, cwd, resume=None, **kw):
            repo = Path(cwd) / "repo"
            assert resume is None and not (repo / "dirty").exists()
            seen.append((repo, git(repo, "rev-parse", "HEAD")))
            if len(seen) > 1:
                (repo / "change").write_text("new")
                git(repo, "add", "change")
                git(repo, "commit", "-qm", "fix")

        async def result(self):
            return dict(ok=True, exit_code=0, final_text="done")

    async def post(path, body):
        return c.post(path, headers=WORKER, json=body)

    def push(dest, url, branch, start, *, authorize, round, round_base, **options):
        head = git(dest, "rev-parse", "HEAD")
        if head == start:
            return dict(branch=branch, pushed=False, reason="no new commits")
        assert round == got["attempt"] and round_base == branch and authorize()
        return dict(branch=branch, pushed=True, commit_sha=head)

    monkeypatch.setattr(worker.prep, "ensure_mirror", lambda *_: (mirror, str(origin)))
    monkeypatch.setattr(worker.prep, "push", push)
    monkeypatch.setattr(worker.deps, "ensure", lambda *_: None)
    monkeypatch.setitem(worker.ADAPTERS, "claude_code", Agent)
    w = worker.Worker.__new__(worker.Worker)
    w.__dict__.update(work_root=tmp_path / "work", worker_id=W, live_adapters={}, stopping=False,
                      busy_dirs=set(), retrying={}, adapters=["claude_code"], procs=Mock(), post=post)
    if parked:
        source, parent = legacy_chain(rt)
        blocked = s.get_task(parent)
        assert blocked["continued_from"] == source
    else:
        parent = empty_parent(s, c, key)
    register_current(c)
    for i in range(2):
        dirty = w.work_root / "projects" / PROJECT / parent / "repo" / "dirty"
        dirty.parent.mkdir(parents=True, exist_ok=True)
        dirty.write_text("keep")
        git(origin, "commit", "--allow-empty", "-qm", str(i))
        base = git(origin, "rev-parse", "HEAD")
        args = dict(ORDER, continue_from=parent, require_parent_delivery=False, idempotency_key=f"turn-{i}")
        tid = mcp(s, key, "submit_task", **args)["id"]
        assert mcp(s, key, "submit_task", **args)["id"] == tid
        assert task(c, key, tid)["queue_reason"] == "awaiting_lease"
        assert legacy_lease(c, W) is None
        got = lease(c, W)
        assert got["id"] == tid and got["branch_repair"] and not got["native_session_id"]
        assert got["work_subdir"] == f"projects/{PROJECT}/{tid}" and not got["session_key"]
        assert not lease(c, "two:w")
        asyncio.run(w.run_task(got))
        row = task(c, key, tid)
        assert row["status"] == ("failed" if not i else "succeeded"), row.get("error_msg")
        assert seen[-1][1] == base == row["result"]["base_commit"]
        assert dirty.read_text() == "keep"
        events = mcp(s, key, "list_events")["events"]
        receipts = [e for e in events if e["task_id"] == tid and e["type"] == "finished"]
        assert len(receipts) == 1 and receipts[0]["status"] == row["status"]
        if not i:
            assert receipts[0]["error_code"] == "DELIVERY_NO_CHANGES"
        else:
            assert row["result"]["push"]["branch"] == f"ar/{PROJECT}-{tid}"
            assert row["result"]["code_changed"] is True
        assert not mcp(s, key, "submit_task", **args)["created"]
        if parked:
            assert s.get_task(blocked["id"]) == blocked
            assert task(c, key, blocked["id"])["queue_reason"] == "parent_not_delivered"
        parent = tid


def test_explicit_only(rt):
    s, c, key = rt
    root = empty_parent(s, c, key)
    args = dict(ORDER, continue_from=root, require_parent_delivery=False)
    args.pop("base_ref")
    response = c.post("/v1/tasks", headers=key, json=args)
    assert response.status_code == 400 and "RECOVERY_BASE_REQUIRED" in response.text
    held = submit(c, key, **ORDER, continue_from=root, require_parent_delivery=True)
    child = submit(c, key, **ORDER, continue_from=root)
    assert not s.get_task(held)["branch_repair"] and not s.get_task(child)["branch_repair"]
    assert s.code_delivery.blocked(s, s.get_task(held))
    assert not s.code_delivery.blocked(s, s.get_task(child))
    assert task(c, key, held)["queue_reason"] == "parent_not_delivered"
    assert task(c, key, child)["queue_reason"] == "awaiting_lease"
    assert lease(c, "two:w")["id"] == child
    assert not lease(c, W)


@pytest.mark.parametrize("bad", ["no_start", "wrong_ref", "wrong_base", "wrong_worker", "no_change_proof",
                                 "no_push_event", "wrong_push", "stale", "conflict"])
def test_repair_evidence(rt, bad):
    s, c, key = rt
    root = empty_parent(s, c, key)
    tid = submit(c, key, **ORDER, continue_from=root, require_parent_delivery=False)
    register_current(c)
    got = lease(c, W)
    owner = dict(worker_id=W, attempt=got["attempt"], leased_at=got["leased_at"])
    branch = f"ar/{PROJECT}-{tid}"
    start = dict(kind="started", payload=dict(branch=branch, worker_id="two:w" if bad == "wrong_worker" else W,
                 repo=dict(base_ref="other" if bad == "wrong_ref" else "ar-release", commit=B)))
    push = dict(branch=branch, pushed=True, commit_sha=C)
    events = [] if bad == "no_start" else [start]
    if bad == "conflict":
        events.append(dict(kind="started", payload=dict(start["payload"], repo=dict(base_ref="ar-release", commit=A))))
    if bad != "no_push_event":
        events.append(dict(kind="push", payload=push))
    path = f"/w/tasks/{tid}"
    if bad == "stale":
        # Seed old evidence before returning the lease. Even a retry on the same worker
        # with the same attempt number must not see those rows as its own.
        for event in events:
            s.db.event(tid, event["kind"], event["payload"])
        s.unlease(tid, W, leased_at=got["leased_at"], attempt=got["attempt"])
        assert s.get_task(tid)["status"] == "queued"
        new = lease(c, W)
        assert new["leased_at"] != got["leased_at"]
        assert c.post(path + "/events", headers=WORKER, json=dict(owner, events=events)).status_code == 409
        owner.update(attempt=new["attempt"], leased_at=new["leased_at"])
    else:
        assert c.post(path + "/events", headers=WORKER, json=dict(owner, events=events)).is_success
    result = dict(base_commit=A if bad == "wrong_base" else B, commit_sha=C, branch=branch,
                  push=dict(push, branch="ar/wrong") if bad == "wrong_push" else push)
    if bad != "no_change_proof":
        result["code_changed"] = True
    assert c.post(path + "/complete", headers=WORKER, json=dict(owner, status="succeeded", result=result)).is_success
    row = task(c, key, tid)
    assert row["status"] == "failed" and row["error_code"].startswith("DELIVERY_")


def test_branch_checkout_rejects_tag_and_dirty_tree(tmp_path, monkeypatch):
    from worker import prep
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))

    def git(*args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        *args], cwd=tmp_path, check=True)

    origin, mirror, dest = (tmp_path / name for name in ("origin", "mirror", "dest"))
    git("init", "-q", "-b", "other", str(origin))
    git("-C", str(origin), "commit", "--allow-empty", "-qm", "base")
    git("-C", str(origin), "tag", "ar-release")
    git("init", "-q", "--bare", str(mirror))
    git("-C", str(mirror), "remote", "add", "origin", str(origin))
    with pytest.raises(prep.PrepError) as exc:
        prep.checkout(mirror, str(origin), dest, "ar-release", "ar/test", branch_only=True)
    assert exc.value.code == "BASE_REF_NOT_FOUND" and not dest.exists()
    git("-C", str(origin), "branch", "ar-release")
    populate = prep._populate

    def dirty(mirror, url, stage, start, branch, ctx):
        populate(mirror, url, stage, start, branch, ctx)
        (stage / "dirty").write_text("leftover")

    monkeypatch.setattr(prep, "_populate", dirty)
    with pytest.raises(prep.PrepError) as exc:
        prep.checkout(mirror, str(origin), dest, "ar-release", "ar/test", branch_only=True)
    assert exc.value.code == "BAD_CHECKPOINT" and not dest.exists()


def test_mixed_worker_polls_and_views(rt):
    s, c, key = rt
    root = empty_parent(s, c, key)
    args = dict(ORDER, continue_from=root, require_parent_delivery=False, idempotency_key="mixed")
    queued = mcp(s, key, "submit_task", **args)
    tid = queued["id"]
    assert queued["queue_reason"] == "branch_repair_unsupported"
    for wid in (W, "one:x", "two:w"):
        assert lease(c, wid) is None
    row = task(c, key, tid)
    assert row["status"] == "queued" and "branch_repair" in row["queue_reason_text"]
    assert row["expected_worker_id"] is None
    listed = c.get("/v1/tasks", headers=key).json()["tasks"]
    item = next(t for t in listed if t["id"] == tid)
    assert item["queue_reason"] == "branch_repair_unsupported"
    assert item["no_executor_reason"] == "BRANCH_REPAIR_UNSUPPORTED"
    assert c.get("/v1/slots", headers=ADMIN).json()["queue_reasons"][0]["queue_reason"] == item["queue_reason"]
    assert [r["type"] for r in s.receipts.history(s.db, tid)] == ["accepted"]

    # A legacy client can submit an ordinary order, and a legacy worker can take it
    # even when the first order in the queue needs the new protocol.
    ordinary = submit(c, key, prompt="ordinary", repo=REPO, push=True)
    assert legacy_lease(c, W)["id"] == ordinary
    assert finish(c, ordinary, A, A).is_success
    assert task(c, key, ordinary)["status"] == "succeeded"
    register_current(c, "two")
    assert task(c, key, tid)["queue_reason"] == "awaiting_lease"
    assert lease(c, W) is None
    got = lease(c, "two:w")
    assert got["id"] == tid and got["handoff"] and got["branch_repair"]
    assert got["require_changes"] and not got["session_key"] and not got["native_session_id"]
    assert mcp(s, key, "submit_task", **args)["id"] == tid
    assert lease(c, W) is None and s.get_task(tid)["worker_id"] == "two:w"


def test_feature_loss_before_claim(rt, monkeypatch):
    s, c, key = rt
    root = empty_parent(s, c, key)
    register_current(c)
    tid = submit(c, key, **ORDER, continue_from=root, require_parent_delivery=False)
    eligible = s.eligible
    changed = []

    def downgrade(t, w):
        ok = eligible(t, w)
        if ok and w["id"] == W and t["id"] == tid and not changed:
            changed.append(True)
            s.db.run("UPDATE workers SET features=? WHERE id=?", json.dumps(["slots", "prep"]), W)
        return ok

    monkeypatch.setattr(s, "eligible", downgrade)
    assert lease(c, W) is None and changed
    assert task(c, key, tid)["queue_reason"] == "branch_repair_unsupported"
    assert not s.db.one("SELECT 1 FROM events WHERE task_id=? AND kind='leased'", tid)
    assert c.post("/w/heartbeat", headers=WORKER, json=dict(
        worker_id=W, features=["slots", "prep", "branch_repair"])).is_success
    assert legacy_lease(c, W) is None and lease(c, W) is None
    register_current(c)
    assert legacy_lease(c, W) is None
    assert lease(c, W)["id"] == tid


def test_capability_does_not_override_pin_or_fifo(rt):
    s, c, key = rt
    register_current(c)
    root = submit(c, key, **ORDER, pin_worker=W)
    assert lease(c, W)["id"] == root
    assert finish(c, root, A, A).is_success
    register(c, "one", "w", ["claude_code"])
    register_current(c, "two")
    tid = submit(c, key, **ORDER, continue_from=root, require_parent_delivery=False)
    later = submit(c, key, prompt="read", continue_from=tid, push=False, when_busy="wait")
    assert not lease(c, W) and not lease(c, "two:w")
    assert task(c, key, tid)["queue_reason"] == "branch_repair_unsupported"
    assert task(c, key, later)["queue_reason"] == "session_busy"
    register_current(c)
    assert lease(c, W)["id"] == tid
    assert not lease(c, "two:w")
    assert s.get_task(later)["status"] == "queued"


def test_open_legacy_poll_cannot_inherit_new_registration(rt, monkeypatch):
    s, c, key = rt
    root = empty_parent(s, c, key)
    tid = submit(c, key, **ORDER, continue_from=root, require_parent_delivery=False)
    original = s.try_lease
    polls = []

    def poll(w):
        polls.append(w["id"])
        result = original(w)
        if len(polls) == 1:
            assert result is None
            s.db.run("UPDATE workers SET features=? WHERE id=?", json.dumps(["slots", "prep", "branch_repair"]), W)
        return result

    monkeypatch.setattr(s, "try_lease", poll)
    response = c.post("/w/lease?wait=1", headers=WORKER, json={"worker_id": W})
    assert response.is_success and response.json()["task"] is None and len(polls) >= 2
    assert lease(c, W)["id"] == tid


def test_private_origin_is_not_released(rt):
    s, c, key = rt
    root = empty_parent(s, c, key)
    tid = submit(c, key, **ORDER, continue_from=root, require_parent_delivery=False)
    s.record_pool("one", "private", [], "synthetic")
    register_current(c, "two")
    assert not lease(c, W) and not lease(c, "two:w")
    assert s.get_task(tid)["status"] == "queued"
    assert s.session_row(s.get_task(tid))["worker_id"] == W


def test_historical_untyped_repair_cannot_downgrade(rt):
    s, c, key = rt
    source, blocked = legacy_chain(rt)
    register_current(c)
    args = dict(prompt="retry", continue_from=source, push=True, base_ref="ar-release",
                require_parent_delivery=False)
    tid = mcp(s, key, "submit_task", **args)["id"]
    assert s.get_task(tid)["require_changes"] and s.get_task(tid)["branch_repair"]
    assert legacy_lease(c, W) is None
    got = lease(c, W)
    assert got["id"] == tid and got["require_changes"] and got["branch_repair"]
    response = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=W, attempt=got["attempt"], leased_at=got["leased_at"], status="succeeded",
        result=dict(commit_sha=C, base_commit=C)))
    assert response.is_success
    assert task(c, key, tid)["status"] == "failed"
    assert task(c, key, blocked)["queue_reason"] == "parent_not_delivered"


def test_blocked_dependency_does_not_open_general_fifo(rt):
    s, c, key = rt
    source, blocked = legacy_chain(rt)
    register_current(c)
    ordinary = submit(c, key, prompt="review", continue_from=source, push=False)
    repair = submit(c, key, **ORDER, continue_from=blocked, require_parent_delivery=False)
    assert task(c, key, ordinary)["queue_reason"] == "session_busy"
    assert task(c, key, repair)["queue_reason"] == "session_busy"
    assert not lease(c, W)
    assert all(s.get_task(t)["status"] == "queued" for t in (blocked, ordinary, repair))


def test_late_heartbeat_and_per_poll_declaration(rt):
    s, c, key = rt
    root = empty_parent(s, c, key)
    register_current(c)
    tid = submit(c, key, **ORDER, continue_from=root, require_parent_delivery=False)
    register(c, "one", "w", ["claude_code"])
    assert c.post("/w/heartbeat", headers=WORKER, json=dict(
        worker_id=W, features=["prep", "slots", "branch_repair"])).is_success
    assert task(c, key, tid)["queue_reason"] == "branch_repair_unsupported"
    assert not legacy_lease(c, W) and not lease(c, W)
    register_current(c)
    assert not legacy_lease(c, W)
    assert c.post("/w/lease?wait=0", headers=WORKER, json=dict(worker_id=W, features=["prep"])).json()["task"] is None
    assert lease(c, W)["id"] == tid
    assert len([e for e in s.receipts.history(s.db, tid) if e["type"] == "started"]) == 1


def test_parked_dependency_serializes_competing_repairs(rt):
    s, c, key = rt
    _, blocked = legacy_chain(rt)
    register_current(c)
    register_current(c, "two")
    first, second = [submit(c, key, **ORDER, continue_from=blocked, require_parent_delivery=False,
                            idempotency_key=f"competing-{i}") for i in range(2)]
    assert lease(c, W)["id"] == first
    assert task(c, key, second)["queue_reason"] == "session_busy"
    assert not lease(c, "two:w")
    assert s.get_task(second)["status"] == "queued"
    assert task(c, key, blocked)["queue_reason"] == "parent_not_delivered"
