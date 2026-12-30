f"""A follow-up of an order whose submitter named the machine, with no repository, stays on that machine.

t_{1:016x} (files on {0:d}#) was continued without pin_worker and ran on {1:d}#. Synthetic sites only."""
import json
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Route

from test_continuation_poll_grace import ORIGIN, OTHER, THIRD, WORKER, chain, lease, row, site, task  # noqa: F401
from test_wb_turns import A, ALT, B, CODE, REPO as WB_REPO, pool, send, synthetic_pool  # noqa: F401

WAIT = f"等待原任务指定的 {0:d}# 空闲"


def number(s):
    for num, host in enumerate(("origin", "other", "third")):
        s.set_machine(host, {"num": num})


def order(site, entrance="http", refused=None, **args):
    s, c, key = site
    if entrance == "http":
        r = c.post("/v1/tasks", headers=key, json=args)
        if refused:
            assert r.status_code == refused[0] and refused[1] in r.text, r.text
            return
        assert r.is_success, r.text
        return r.json()
    mcp, endpoint = s.mcp_app.build(s, s.bearer_user)

    @asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            yield

    with TestClient(FastAPI(lifespan=lifespan, routes=[Route("/mcp", endpoint, methods=["POST"])])) as client:
        res = client.post("/mcp", headers=key | {"Host": "127.0.0.1:8787",
                                                 "Accept": "application/json, text/event-stream"},
                          json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "submit_task", "arguments": args}}).json()["result"]
    assert not res.get("isError"), res
    return res.get("structuredContent") or json.loads(res["content"][0]["text"])


def finish(c, tid, wid, native=None):
    c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=wid, status="succeeded", result={"final_text": "done " + tid},
        native_session_id=native)).raise_for_status()


def ran(site, wid=ORIGIN, **args):
    out = order(site, prompt="look at the files on this machine", **args)
    got = lease(site[1], wid)
    assert got and got["id"] == out["id"], got
    finish(site[1], out["id"], wid, "native-" + out["id"])
    return out["id"]


def pinned(view, wid, source="inherited"):
    num = {ORIGIN: 0, OTHER: 1, THIRD: 2}[wid]
    assert (view["pin_worker"], view["pin_label"], view["pin_source"]) == (wid, f"{num}#机 W1", source), view


@pytest.mark.parametrize("entrance", ["http", "mcp"])
def test_only_the_named_machine_takes_the_follow_up(site, entrance):
    s, c, key = site
    number(s)
    root = ran(site, pin_worker=f"{0:d}#")
    out = order(site, entrance, prompt="look again", continue_from=root)
    pinned(out, ORIGIN)
    pinned(task(c, key, out["id"]), ORIGIN)
    assert row(c, key, out["id"])["pin_label"] == f"{0:d}#机 W1"
    s.db.run("UPDATE tasks SET created_at=?,queued_at=? WHERE id=?", s.now(-900), s.now(-900), out["id"])
    s.db.run("UPDATE workers SET last_heartbeat_at=?", s.now())
    s.lease_pins.expire(s)
    assert lease(c, OTHER) is None and lease(c, THIRD) is None
    got = lease(c, ORIGIN)
    assert got["id"] == out["id"] and got["native_session_id"] == "native-" + root
    finish(c, out["id"], ORIGIN, "native-" + root)
    # The next one follows the chain, not only its direct parent.
    pinned(order(site, entrance, prompt="third", continue_from=out["id"]), ORIGIN)


@pytest.mark.parametrize("entrance", ["http", "mcp"])
@pytest.mark.parametrize("fault,code", [("offline", "worker_offline"), ("full", "pinned_worker_busy")])
def test_waits_for_the_machine_and_says_so(site, entrance, fault, code):
    s, c, key = site
    number(s)
    root = ran(site, pin_worker=f"{0:d}#")
    if fault == "offline":
        s.db.run("UPDATE workers SET status='offline' WHERE id=?", ORIGIN)
    else:
        s.op_set_slots("origin", "codex", 1)
        busy = order(site, prompt="long", pin_worker=ORIGIN)["id"]
        assert lease(c, ORIGIN)["id"] == busy
    out = order(site, entrance, prompt="look again", continue_from=root)
    if fault == "offline":
        assert not out["pin_worker"]
        got = lease(c, OTHER) or lease(c, THIRD)
        assert got["id"] == out["id"] and not got["native_session_id"]
        assert "done " + root in got["prompt"]
        return
    for view in (out, task(c, key, out["id"]), row(c, key, out["id"])):
        assert view["queue_reason"] == code and view["queue_reason_text"].startswith(WAIT), view
    t = s.db.one("SELECT * FROM tasks WHERE id=?", out["id"])
    assert s.waiting_reason(t, s.online_executors())["wait_reason_text"].startswith(WAIT)
    assert lease(c, OTHER) is None and lease(c, THIRD) is None
    finish(c, busy, ORIGIN)
    assert lease(c, ORIGIN)["id"] == out["id"]


@pytest.mark.parametrize("entrance", ["http", "mcp"])
def test_a_machine_named_on_the_follow_up_wins(site, entrance):
    s, c, key = site
    number(s)
    root = ran(site, pin_worker=f"{0:d}#")
    out = order(site, entrance, prompt="now there", continue_from=root, pin_worker=f"{1:d}#")
    pinned(out, OTHER, "user")
    assert lease(c, ORIGIN) is None and lease(c, THIRD) is None
    got = lease(c, OTHER)
    assert got["id"] == out["id"] and not got["native_session_id"] and "look at the files" in got["prompt"]
    finish(c, out["id"], OTHER, "native-moved")
    # The nearest named machine counts, also for a fork of the first order.
    pinned(order(site, entrance, prompt="again", continue_from=out["id"]), OTHER)
    assert lease(c, OTHER)
    fork = order(site, entrance, prompt="back", continue_from=root)
    pinned(fork, ORIGIN)


def test_chain_that_already_drifted_returns_to_the_named_machine(site):
    s, c, key = site
    number(s)
    root = ran(site, pin_worker=f"{0:d}#")
    drift = order(site, prompt="went elsewhere", continue_from=root)["id"]
    s.db.run("UPDATE tasks SET pin_worker=NULL,pin_source=NULL WHERE id=?", drift)
    s.db.run("DELETE FROM meta WHERE key=?", "append-choice:" + drift)
    s.db.run("UPDATE workers SET status='offline' WHERE id=?", ORIGIN)
    assert lease(c, OTHER)["id"] == drift
    finish(c, drift, OTHER, "native-drift")
    s.db.run("UPDATE workers SET status='idle',last_heartbeat_at=? WHERE id=?", s.now(), ORIGIN)
    out = order(site, prompt="on the right one", continue_from=drift)
    pinned(out, ORIGIN)
    assert lease(c, OTHER) is None
    got = lease(c, ORIGIN)   # which lacks the executor the drifted turn happened to use
    assert s.get_task(drift)["adapter"] == "claude_code" and got["adapter"] == "codex"
    assert got["id"] == out["id"] and not got["native_session_id"]


def test_unfinished_parent_and_detail_message(site):
    s, c, key = site
    number(s)
    s.db.run("UPDATE workers SET max_concurrency=2 WHERE id=?", ORIGIN)
    root = order(site, prompt="first", pin_worker=f"{0:d}#")["id"]
    assert lease(c, ORIGIN)["id"] == root
    beside = order(site, prompt="meanwhile", continue_from=root)
    pinned(beside, ORIGIN)
    assert beside["parallel_with"] == root
    assert lease(c, OTHER) is None
    assert lease(c, ORIGIN)["id"] == beside["id"]
    finish(c, root, ORIGIN)
    r = c.post(f"/v1/tasks/{root}/messages", headers=key, json={"prompt": "from the detail page"})
    assert r.is_success, r.text
    s.lease_pins.expire(s)
    pinned(task(c, key, r.json()["id"]), ORIGIN)


def test_another_executor_on_the_same_machine(site):
    s, c, key = site
    number(s)
    # A pin on the first order also fixes its executor (existing rule), so the machine is named on the second.
    root = ran(site, OTHER)
    second = order(site, prompt="stay there", continue_from=root, pin_worker=f"{1:d}#")["id"]
    used = lease(c, OTHER)["adapter"]
    finish(c, second, OTHER, "native-second")
    other = "codex" if used == "claude_code" else "claude_code"
    out = order(site, prompt="use the other", continue_from=second, adapter=other)
    pinned(out, OTHER)
    assert lease(c, THIRD) is None
    got = lease(c, OTHER)
    assert (got["id"], got["adapter"]) == (out["id"], other)


def test_released_follow_up_ends_the_inheritance(site):
    s, c, key = site
    number(s)
    root = ran(site, pin_worker=f"{0:d}#")
    middle = order(site, prompt="second", continue_from=root)["id"]
    assert lease(c, ORIGIN)["id"] == middle
    finish(c, middle, ORIGIN)
    freed = order(site, prompt="anywhere", continue_from=middle)["id"]
    s.db.run("UPDATE workers SET status='offline' WHERE id=?", ORIGIN)
    t = s.db.one("SELECT * FROM tasks WHERE id=?", freed)
    assert s.lease_pins.movable(s, t) and s.lease_pins.release(s, t, False)
    assert lease(c, OTHER)["id"] == freed
    finish(c, freed, OTHER)
    assert not order(site, prompt="next", continue_from=freed)["pin_worker"]


def test_repository_orders_are_unchanged(site):
    s, c, key = site
    number(s)
    root, sha = chain(site, pin_worker=f"{0:d}#")
    order(site, refused=(400, "BAD_CONTINUATION"), prompt="x", continue_from=root, pin_worker=f"{1:d}#")
    s.db.run("UPDATE workers SET status='offline' WHERE id=?", ORIGIN)
    out = order(site, prompt="keep coding", continue_from=root)
    assert not out["pin_worker"] and not out["pin_source"] and out["handoff_reason"] == "offline"
    got = lease(c, OTHER)
    assert got["id"] == out["id"] and got["base_ref"] == sha


@pytest.mark.parametrize("system", [False, True])
def test_machine_chosen_by_the_system_is_unchanged(site, system):
    s, c, key = site
    number(s)
    root = ran(site)
    if system:
        s.db.run("UPDATE tasks SET pin_worker=?,pin_source='system' WHERE id=?", ORIGIN, root)
    out = order(site, prompt="follow", continue_from=root)
    assert not out["pin_worker"] and not out["pin_source"]
    if not system:
        s.db.run("UPDATE workers SET status='offline' WHERE id=?", ORIGIN)
        assert lease(c, OTHER)["id"] == out["id"]


def test_workbench_keeps_the_machine_waits_and_can_be_moved(pool):
    from server import app as s
    p = pool
    for num, (wid, host) in enumerate(((A, "alpha"), (B, "beta"))):
        p.register(wid, CODE, ALT)
        s.set_machine(host, {"num": num})
    root = send(p, "files here", pin_worker=f"{0:d}#", adapter=CODE)["id"]
    p.take(A, root)
    p.finish(root, "native-root")
    p.block("offline")
    child = send(p, "look again")
    assert child["continued_from"] == root
    assert not child["pin_worker"]
    assert "files here" in p.take(B, child["id"])["prompt"]
    p.finish(child["id"], "native-child")
    p.register(A, CODE, ALT)
    moved = send(p, "now there", pin_worker=f"{0:d}#")
    assert (moved["pin_worker"], moved["pin_source"]) == (A, "user")
    assert p.poll(B) is None
    got = p.take(A, moved["id"])
    assert got["handoff"] and "files here" in got["prompt"]
    p.finish(moved["id"], "native-moved")
    last = send(p, "and again")
    assert (last["pin_worker"], last["pin_source"]) == (A, "inherited")
    assert p.poll(B) is None
    assert p.take(A, last["id"])["native_session_id"] == "native-moved"


def test_workbench_other_executor_on_the_kept_machine(pool):
    p = pool
    p.register(A, CODE, ALT)
    root = send(p, "first")["id"]
    first = p.poll(A)
    p.active[root] = A
    p.finish(root, "native-root")
    second = send(p, "files here", pin_worker=A)["id"]
    p.take(A, second, first["adapter"])
    p.finish(second, "native-root")
    other = ALT if first["adapter"] == CODE else CODE
    child = send(p, "use the other", adapter=other)
    assert child["pin_source"] == "inherited"
    p.take(A, child["id"], other)


def test_workbench_repository_chain_keeps_refusing_another_machine(pool):
    p = pool
    p.register(A)
    p.register(B)
    send(p, "code", pin_worker=A, **WB_REPO)
    with pytest.raises(AssertionError, match="SESSION_PINNED"):
        send(p, "elsewhere", pin_worker=B, **WB_REPO)
    assert not send(p, "next", **WB_REPO)["pin_worker"]
