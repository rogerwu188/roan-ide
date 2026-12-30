"""WB-HIST admission: a protected workbench turn (a retry after a lease, or a local head) is never given to an
old worker, and the queue view says so with the same rule the lease uses, whether some or all machines are old.

Real REST handlers and leases, synthetic workers in an isolated database.
"""
from test_backlog15_acceptance import A, B, CODE, pool as synthetic_pool  # noqa: F401
from test_wb_turns import pool, send  # noqa: F401

OLD_FEATURES = ["slots", "prep", "attachments"]


def downgrade(p, wid):
    host, name = wid.split(":")
    p.request("/w/register", host=host, name=name, adapters=[CODE], features=OLD_FEATURES)
    p.online.add(wid)


def requeued_turn(p):
    p.register(A)
    p.register(B)
    tid = send(p, "make sky")["id"]
    task = p.poll(A) or p.poll(B)
    assert task and task["id"] == tid
    holder = A if p.request("/v1/tasks/" + tid, "GET")["worker_id"] == A else B
    p.request("/w/offline", worker_id=holder)       # the lease ends; the turn is queued again
    p.online.discard(holder)
    assert p.request("/v1/tasks/" + tid, "GET")["status"] == "queued"
    return tid


def test_all_old_workers_reported(pool):
    from server import app as s
    p = pool
    tid = requeued_turn(p)
    downgrade(p, A)
    downgrade(p, B)
    assert p.poll(A) is None and p.poll(B) is None
    row = p.queue_view(tid)
    assert row["queue_reason"] == "workbench_upgrade" and "升级" in row["queue_reason_text"]
    assert s.wb_admission({"_wb_protection": True}, {"features": "[]"}) == "workbench_upgrade"
    # Upgrading one machine is enough: the same rule now admits it, and only it.
    p.register(B)
    assert p.queue_view(tid)["queue_reason"] == "awaiting_lease"
    assert p.poll(A) is None
    assert p.poll(B)["id"] == tid


def test_mixed_old_and_new_workers(pool):
    p = pool
    tid = requeued_turn(p)
    downgrade(p, A)
    p.register(B)
    assert p.queue_view(tid)["queue_reason"] == "awaiting_lease"
    assert p.poll(A) is None
    assert p.poll(B)["id"] == tid


def test_unprotected_first_lease_still_goes_to_old_worker(pool):
    """Nothing to protect yet: old workers keep taking a fresh workbench turn (existing behaviour)."""
    p = pool
    p.register(A)
    downgrade(p, A)
    tid = send(p, "make sky")["id"]
    assert p.poll(A)["id"] == tid
