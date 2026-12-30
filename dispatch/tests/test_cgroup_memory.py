"""Synthetic cgroup v2 files and an empty tracker. No host processes or mounts."""
import json
import sys

import pytest

from worker import mempressure, resguard

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux directory descriptors")
LIMIT = 2 << 30


@pytest.fixture
def group(tmp_path):
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    root = tmp_path / "cgroup"
    unit = root / "private" / "account.service"
    unit.mkdir(parents=True)
    (proc / "self/cgroup").write_text("1:name=systemd:/other\n0::/private/account.service\n")
    (unit / "memory.current").write_text(str(LIMIT - 1))
    (unit / "memory.peak").write_text(str(LIMIT))
    (unit / "memory.max").write_text(str(LIMIT))
    (unit / "memory.events").write_text("max 30\noom 11\noom_kill 8\nprivate 52\n")
    return mempressure.CgroupMemory(proc, root), unit


def test_sweep_log_only(group, tmp_path, monkeypatch):
    sampler, unit = group
    logs = []
    tracker = resguard.Tracker(tmp_path / "guard.json", proc_root=tmp_path / "proc", log=logs.append)
    tracker.cgroup_memory = sampler
    monkeypatch.setattr(mempressure.time, "time", lambda: 1700000000)

    def sweep():
        assert tracker.sweep([]) == dict(killed=0, removed=0, kept=0, tasks=0)
        assert len(logs) == 1
        record = json.loads(logs.pop().removeprefix("memory "))
        assert record["sampled_at"] == 1700000000
        assert set(record) == {"sampled_at", "cgroup_v2"}
        return record["cgroup_v2"]

    assert sweep() == dict(current_bytes=LIMIT - 1, peak_bytes=LIMIT, limit_bytes=LIMIT,
                           max_delta=None, oom_delta=None, oom_kill_delta=None)
    (unit / "memory.events").write_text("max 34\noom 12\noom_kill 8")
    sample = sweep()
    assert (sample["max_delta"], sample["oom_delta"], sample["oom_kill_delta"]) == (4, 1, 0)
    (unit / "memory.events").write_text("max 34\noom 12\noom_kill 10")
    assert sweep()["oom_kill_delta"] == 2
    assert sweep()["oom_kill_delta"] == 0
    assert json.loads(tracker.path.read_text()) == {}


def test_partial_unlimited_reset_and_migration(group):
    sampler, unit = group
    sampler._sample()
    (unit / "memory.max").write_text("max\n")
    (unit / "memory.peak").unlink()
    (unit / "memory.current").write_text(str(1 << 64))
    (unit / "memory.events").write_text("max -1\noom_kill 1")
    assert sampler._sample() == dict(current_bytes=None, peak_bytes=None, limit_bytes="max",
                                     max_delta=None, oom_delta=None, oom_kill_delta=None)
    (unit / "memory.events").write_text("oom_kill 2")
    assert sampler._sample()["oom_kill_delta"] == 1
    sampler.membership.write_text("0::/\n")
    (sampler.root / "memory.events").write_text("oom_kill 100")
    assert sampler._sample()["oom_kill_delta"] is None


def test_admission_headroom_is_separate_from_sweep_deltas(group):
    sampler, unit = group
    sampler._sample()
    (unit / "memory.events").write_text("oom_kill 10")
    (unit / "memory.current").write_text(str(LIMIT - (500 << 20) + 1))
    assert sampler.available_mb() is None  # no memory.stat
    (unit / "memory.stat").write_text("file 1000000000\n")
    assert sampler.available_mb() == 499
    (unit / "memory.stat").write_text(f"file 1000000000\ninactive_file {13 << 20}\n")
    assert sampler.available_mb() == 512
    assert sampler._sample()["oom_kill_delta"] == 2


@pytest.mark.parametrize("file,value", [("memory.max", "max"), ("memory.current", "unreadable"),
                                        ("memory.stat", "inactive_file invalid"), ("memory.stat", "incomplete")])
def test_no_admission_signal_on_invalid_reading(group, file, value):
    sampler, unit = group
    (unit / "memory.stat").write_text("inactive_file 0")
    (unit / file).write_text(value)
    assert sampler.available_mb() is None


@pytest.mark.parametrize("membership", ["1:memory:/", "0::/../private", "0:://private", "0::/link"])
def test_unsafe_or_unsupported(group, membership):
    sampler, unit = group
    (sampler.root / "link").symlink_to(unit)
    sampler.membership.write_text(membership)
    logs = []
    sampler.record(logs.append)
    assert sampler.available_mb() is None
    assert json.loads(logs[0].removeprefix("memory "))["cgroup_v2"] is None


def test_unreadable_events_break_baseline(group, monkeypatch):
    sampler, unit = group
    sampler._sample()
    real_open = mempressure.os.open

    def denied(name, *args, **kwargs):
        if name == "memory.events":
            raise PermissionError("private account")
        return real_open(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(mempressure.os, "open", denied)
        logs = []
        sampler.record(logs.append)
        assert "private" not in logs[0] and "account" not in logs[0]
        assert json.loads(logs[0].removeprefix("memory "))["cgroup_v2"]["limit_bytes"] == LIMIT
    assert sampler._sample()["oom_kill_delta"] is None


def test_symlinked_metric_and_failed_log(group):
    sampler, unit = group
    (unit / "memory.max").unlink()
    (unit / "memory.max").symlink_to(unit / "memory.current")
    assert sampler._sample()["limit_bytes"] is None

    def unavailable(_):
        raise OSError("private")

    sampler.record(unavailable)
    (unit / "memory.events").write_text("oom_kill 15")
    assert sampler._sample()["oom_kill_delta"] is None
