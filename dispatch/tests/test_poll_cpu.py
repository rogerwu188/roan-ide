import asyncio
from types import SimpleNamespace

import pytest

from server import app as s
from server.lease_wakeup import Dispatch, LeaseWakeup, Poll
from test_lease_admission import client, register, submit  # noqa: F401


@pytest.mark.parametrize("shutdown", [False, True])
def test_disconnected_while_parked_does_not_wait_for_tick(monkeypatch, shutdown):
    async def run():
        started = asyncio.Event()
        disconnect = asyncio.Event()
        closing = asyncio.Event()
        monkeypatch.setattr(s, "shutting_down", closing.is_set)
        calls = []

        async def receive():
            calls.append(True)
            started.set()
            await disconnect.wait()
            return {"type": "http.disconnect"}

        wake = LeaseWakeup(Dispatch(lambda *args: (None, None, [], None), lambda _: None))
        ticket = Poll(dict(id="w", _exclude_adapters=set(), _checkout_poll=set(), _internal_poll=False,
                           _gateway_poll=True, _repair_poll=False))
        request = s.Request({"type": "http"}, receive)
        wake.dispatch.park(ticket)
        task = asyncio.create_task(s._wait_for_choice(wake, ticket, request, asyncio.get_running_loop().time() + 60))
        await asyncio.wait_for(started.wait(), 1)
        if shutdown:
            closing.set()
            wake.dispatch.wake_all()
        else:
            disconnect.set()
        assert not await asyncio.wait_for(task, 1)
        assert calls == [True]
        wake.dispatch.remove(ticket)
    asyncio.run(run())


def test_explicit_pin_skips_inventory_and_uses_current_waiters(client, monkeypatch):
    wid, away = register(client), register(client, 4)
    submit(client, pin_worker=away)
    assert set(s._waiting_workers({wid})) == {wid}

    def unexpected(ids):
        raise AssertionError("inventory read")

    monkeypatch.setattr(s, "_waiting_workers", unexpected)
    assert s.select_poll([SimpleNamespace(wid=wid)], set(), {}) == (None, None, [], None)


def test_history_scope_and_index(client, monkeypatch):
    lookups = []
    read = s._affinity_history

    def history():
        lookups.append(True)
        return read()

    monkeypatch.setattr(s, "_affinity_history", history)
    s.db.run("""INSERT INTO tasks(id,status,worker_host,kind,project,task_type,finished_at,resource_class)
                VALUES('old','succeeded','h','run','other','coding',?,'heavy')""", s.now())
    task = dict(id="new", project="p", task_type="coding", resource_class="heavy", session_key=None)
    with s.heavy_poll_scope(fresh=True):
        assert s.affinity_hosts(task) == ["h"]
        assert s.affinity_hosts(task | dict(resource_class="light")) == []
        assert s.affinity_hosts(task | dict(repo="a/b")) == []
        assert len(lookups) == 1
    assert s.affinity_hosts(task) == ["h"] and len(lookups) == 2
    plan = s.db.all("""EXPLAIN QUERY PLAN SELECT host,adapter FROM adapter_usage
                       WHERE health IN ('timeout','startup_timeout') AND health_at>=?""", s.now())
    assert any("adapter_timeouts" in row["detail"] for row in plan)
