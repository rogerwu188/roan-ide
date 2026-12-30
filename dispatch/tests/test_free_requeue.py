"""Stops that are not the order's fault re-queue it for free, but only a bounded number of times."""
from server import slots


def stops(*reasons):
    return [{"reason": r} for r in reasons]


def test_interruptions_are_free_only_up_to_their_limit():
    for code, limit in slots.FREE_REQUEUE_MAX.items():
        assert limit > 0
        for n in range(limit):
            assert slots.free_requeue(code, stops(*[code] * n)), (code, n)
        assert not slots.free_requeue(code, stops(*[code] * limit)), code


def test_other_reasons_never_free_and_counted_per_reason():
    for code in ("LEASE_EXPIRED", "RUN_TIMEOUT", "NO_PROGRESS", "AGENT_FAILED", "WORKER_ERROR"):
        assert not slots.free_requeue(code, [])
    # Another reason's history does not use up this reason's allowance; junk rows are ignored.
    assert slots.free_requeue("AGENT_SIGTERM", stops("WORKER_UPGRADE") * 9 + [None, "x", {}])
    assert slots.free_requeue("MEM_PRESSURE", stops("MEM_PRESSURE")) is True
    assert slots.free_requeue("MEM_PRESSURE", stops("MEM_PRESSURE") * slots.MEM_REQUEUE_MAX) is False
