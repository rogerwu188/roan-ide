"""WB-HEAD: a constrained first workbench turn (project default executor, named executor or pinned machine)
cancelled before any lease while a second turn already waits behind it.

Real REST handlers and real leases, synthetic members and workers in an isolated database.
"""
import pytest

from test_backlog15_acceptance import A, ALT, B, CODE, OLD, PROJECT, pool as synthetic_pool  # noqa: F401
from test_wb_turns import pool, send, web  # noqa: F401


def constrain(s, how):
    if how == "project":
        s.db.run("UPDATE projects SET default_adapter=? WHERE name=?", CODE, PROJECT)
        return {}
    if how == "pin":
        return {"pin_worker": A}
    return {"adapter": CODE}


def view(p, tid):
    return p.request("/v1/tasks/" + tid, "GET")


@pytest.mark.parametrize("how", ["project", "explicit", "pin"])
def test_prequeued_turn_becomes_head_with_its_constraints(pool, how):
    from server import app as s
    p = pool
    p.register(A, CODE)
    # In the pin case both stations have the same executor, so only the inherited pin can exclude B.
    p.register(B, CODE if how == "pin" else ALT)
    kw = constrain(s, how)
    first = send(p, "make sky", **kw)
    second = send(p, "only blue", priority=0)
    keys = ("adapter", "pin_worker", "submitter_email", "project", "session_key", "policy_overridden",
            "adapter_from_project", "continued_from")
    before = {k: s.db.one("SELECT * FROM tasks WHERE id=?", second["id"])[k] for k in keys}
    p.request(f"/v1/tasks/{first['id']}/cancel", headers=web())
    original = dict(s.db.one("SELECT * FROM tasks WHERE id=?", first["id"]))
    v = view(p, second["id"])
    assert v["queue_reason"] == "awaiting_lease" and "在接收前已取消" in v["queue_reason_text"]
    assert "已放宽" not in v["queue_reason_text"]
    if how == "pin":   # a queued continuation inherits the original station even before the first lease
        assert original["pin_worker"] == before["pin_worker"] == A
    assert p.poll(B) is None
    task = p.take(A, second["id"], adapter=CODE)
    assert "未被领取即已取消" in task["prompt"]
    after = s.db.one("SELECT * FROM tasks WHERE id=?", second["id"])
    assert {k: after[k] for k in keys if k != "adapter" or how != "pin"} == {
        k: v for k, v in before.items() if k != "adapter" or how != "pin"}
    assert dict(s.db.one("SELECT * FROM tasks WHERE id=?", first["id"])) == original   # never rewritten
    p.finish(second["id"], OLD)
    assert send(p, "address?")["continued_from"] == second["id"]


@pytest.mark.parametrize("how", ["project", "explicit"])
def test_claimed_head_is_not_reopened_and_explains(pool, how):
    from server import app as s
    p = pool
    p.register(A, CODE)
    kw = constrain(s, how)
    first = send(p, "make sky", **kw)
    second = send(p, "only blue", priority=0)
    p.take(A, first["id"], adapter=CODE)
    p.active.pop(first["id"])
    p.request(f"/v1/tasks/{first['id']}/cancel", headers=web())
    v = view(p, second["id"])
    assert v["queue_reason"] == "workbench_stranded"
    assert "重新提交" in v["queue_reason_text"] and "取消当前任务" in v["queue_reason_text"]
    assert p.poll(A) is None


def test_progress_evidence_refuses_recovery(pool):
    from server import app as s
    from server import continuation
    p = pool
    p.register(A, CODE)
    first = send(p, "make sky", adapter=CODE)
    second = send(p, "only blue", priority=0)
    p.request(f"/v1/tasks/{first['id']}/cancel", headers=web())
    t = s.db.one("SELECT * FROM tasks WHERE id=?", second["id"])
    root = continuation.session_root(s, t["session_key"])
    assert continuation.unclaimed_turn(s, t, root)
    s.db.event(first["id"], "prep", {"text": "synthetic"})    # any sign a station touched the head
    assert not continuation.unclaimed_turn(s, t, root)
    assert view(p, second["id"])["queue_reason"] == "workbench_stranded"
    assert p.poll(A) is None
