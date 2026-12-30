"""Worker startup and local lease limits, without contacting a scheduler or launching an agent."""
import asyncio
import sys
from unittest.mock import AsyncMock, Mock

import pytest

import ar
from common import config
from worker import main, supervisor


@pytest.fixture
def worker_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_MAX_CONCURRENCY", "4")
    monkeypatch.setenv("AGENT_RUNTIME_SLOT_CAP", "2")
    monkeypatch.setenv("AGENT_RUNTIME_CGROUP_PAUSE_MB", "512")
    monkeypatch.setenv("AGENT_RUNTIME_CGROUP_RESUME_MB", "768")
    monkeypatch.setattr(main, "available", lambda _: [])
    monkeypatch.setattr(main, "resolve_programs", lambda: {})
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **kw: None)
    monkeypatch.setattr(main.upgrade, "git_state", lambda: None)


def test_entrypoint_uses_supervisor_even_with_local_limits(worker_env, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["ar.py", "worker"])
    monkeypatch.setattr(supervisor, "main", lambda: "parent")
    monkeypatch.setattr(main, "main", lambda: "child")
    monkeypatch.delenv("_AR_CONTROL_FD", raising=False)
    assert ar.main() == "parent"
    monkeypatch.setenv("_AR_CONTROL_FD", "123")
    assert ar.main() == "child"


def test_only_the_slots_set_on_the_page_limit_a_machine(worker_env):
    """The example worker had AGENT_RUNTIME_SLOT_CAP=2 in its service file: 5 + 5 slots on the page, 2 orders at once."""
    w = main.Worker()
    assert w.max_concurrency == w.local_concurrency == 4
    assert w.runtime_report()["slot_cap"] is None
    for slots, expected in [(10, 10), (1, 1), (None, 1), (True, 1), (4, 4), (0, 1)]:
        w.note_slots({"slot_total": slots, "machine_num": 37})
        assert w.max_concurrency == expected and w.local_concurrency == 4
        assert w.guard_machine == 37


@pytest.mark.parametrize("leftover", ["0", "2", "invalid"])
def test_a_cap_left_in_a_service_file_changes_nothing(worker_env, monkeypatch, leftover):
    monkeypatch.setenv("AGENT_RUNTIME_MAX_CONCURRENCY", "1")
    monkeypatch.setenv("AGENT_RUNTIME_SLOT_CAP", leftover)
    w = main.Worker()
    assert w.local_concurrency == 1
    w.note_slots({"slot_total": 10})
    assert w.max_concurrency == 10 and config.worker_concurrency(8) == 8
    hint = "invalid" if leftover in ("0", "invalid") else int(leftover)
    assert main.Worker().runtime_report()["slot_cap_hint"] == hint


def test_unconfigured_worker_keeps_server_slots_and_never_gates_on_host_memory(worker_env, monkeypatch):
    monkeypatch.delenv("AGENT_RUNTIME_SLOT_CAP")
    monkeypatch.delenv("AGENT_RUNTIME_CGROUP_PAUSE_MB")
    monkeypatch.setattr(main, "MEM_GATE", True)
    w = main.Worker()
    w.mem = {"level": main.mempressure.CRITICAL}
    w.tracker.cgroup_memory = Mock()
    w.note_slots({"slot_total": 10})
    assert w.local_concurrency == 4 and w.max_concurrency == 10
    assert not w.lease_held()
    w.tracker.cgroup_memory.available_mb.assert_not_called()


def test_admission_thresholds_and_unavailable_reading(worker_env, monkeypatch):
    w = main.Worker()
    logs = []
    monkeypatch.setattr(main, "log", logs.append)
    w.tracker.cgroup_memory = Mock()
    values = [512, 511, 512, 767, 768, 600, 1, None, 600]
    w.tracker.cgroup_memory.available_mb.side_effect = values
    assert [w.lease_held() for _ in values] == [False, True, True, True, False, False, True, False, False]
    assert len(logs) == 4 and all(line.startswith("admission paused=") for line in logs)
    w.tracker.cgroup_memory = None
    assert not w.lease_held()


@pytest.mark.parametrize("slots,phase", [(2, "at_limit"), (5, "running")])
def test_heartbeat_reports_ignored_cap_and_both_guard_transitions(worker_env, slots, phase):
    w = main.Worker()
    w.note_slots({"slot_total": slots})
    w.running = {"a": Mock(), "b": Mock()}
    w.tracker.cgroup_memory = Mock()
    w.tracker.cgroup_memory.available_mb.side_effect = [511, 600, 768]
    for paused, changed in [(True, True), (True, False), (False, True)]:
        payload = w.runtime_report()
        assert payload["slot_cap"] is None and payload["slot_cap_hint"] == 2 and payload["admission_paused"] is paused
        assert w.lease_state_report() == dict(limit=slots, running=2, waiting=False, phase=phase)
        assert w.admission_changed.is_set() is changed
        w.admission_changed.clear()
    w.note_slots({"slot_total": 1})
    w.tracker.cgroup_memory.available_mb.side_effect = None
    w.tracker.cgroup_memory.available_mb.return_value = 800
    assert w.runtime_report()["slot_cap_hint"] == 2 and w.lease_state_report()["limit"] == 1


def test_guard_only_cancels_the_open_poll(worker_env, monkeypatch):
    w = main.Worker()
    monkeypatch.setattr(main, "MEM_GUARD_SECONDS", 3)
    monkeypatch.setattr(main.mempressure, "read_level", lambda **kw: {"level": main.mempressure.OK})
    w.tracker.cgroup_memory = Mock()
    w.tracker.cgroup_memory.available_mb.return_value = 511
    w.lease_poll = Mock()
    running = w.running["running"] = Mock()
    asyncio.run(w.mem_guard_once())
    assert w.admission_paused
    w.lease_poll.cancel.assert_called_once_with()
    running.cancel.assert_not_called()


def test_register_and_heartbeat_wire_payloads(worker_env, monkeypatch):
    w = main.Worker()
    w.tracker.cgroup_memory = Mock()
    w.tracker.cgroup_memory.available_mb.side_effect = [800, 511, 768]
    w.machine_report = AsyncMock(return_value={})
    monkeypatch.setattr(main.Worker, "rustdesk_report", AsyncMock(return_value={}))
    w.note_onboard = w.note_package = Mock()
    w.code_report = dict
    sent = []

    async def post(path, body):
        sent.append((path, body))
        return main.httpx.Response(200, json={"worker_id": "host3:w", "slot_total": 5},
                                   request=main.httpx.Request("POST", "https://worker.invalid" + path))

    w.post = post

    async def send():
        await asyncio.wait_for(w.register(), timeout=2)
        await w.send_heartbeat({})
        await w.send_heartbeat({})

    asyncio.run(send())
    assert all(b["slot_cap"] is None for _, b in sent)
    assert [(path, b["slot_cap_hint"], b["admission_paused"]) for path, b in sent] == [
        ("/w/register", 2, False), ("/w/heartbeat", 2, True), ("/w/heartbeat", 2, False)]
    assert sent[0][1]["max_concurrency"] == 4
    assert all(b["lease_state"]["limit"] == 5 for _, b in sent[1:])
