"""Orders on a repository run below the worker's own steps; whatever the machine does not support is skipped."""
import asyncio
import os
import subprocess
import sys
import time

import pytest

from adapters.base import CliAdapter
from common import priority, shield

linux = pytest.mark.skipif(sys.platform != "linux", reason="per-thread and per-session values")


async def _quiet(kind, payload):
    pass


class Cli(CliAdapter):
    def command(self, workdir, resume):
        return [sys.executable, "-c", "import os,subprocess;print(os.getpriority(os.PRIO_PROCESS, 0));"
                                      "print(subprocess.check_output(['nice'],text=True).strip())"]

    def final_result(self):
        return {}


@pytest.mark.parametrize("low", [False, True])
def test_only_repository_orders_are_lowered(tmp_path, monkeypatch, low):
    seen = []
    monkeypatch.setattr(priority, "lower", lambda pid, proc: seen.append(pid))

    async def run():
        cli = Cli(_quiet)
        cli.low_priority = low
        await cli.submit("", str(tmp_path))
        await cli.result()
        return cli.proc.pid

    pid = asyncio.run(run())
    assert seen == ([pid] if low else [])


@linux
def test_values_are_inherited_and_the_own_process_is_not_touched():
    before = os.getpriority(os.PRIO_PROCESS, 0)
    p = subprocess.Popen(["sh", "-c", "read x; nice; ionice"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                         start_new_session=True)
    shield.order(p.pid, low=True)
    out, _ = p.communicate("go\n", timeout=20)
    assert out.splitlines()[0] == str(max(before, priority.NICE))
    if os.uname().machine in priority.IOPRIO_SET:
        assert out.splitlines()[1] == "best-effort: prio 7"
    assert os.getpriority(os.PRIO_PROCESS, 0) == before
    priority.lower(os.getpid())
    assert os.getpriority(os.PRIO_PROCESS, 0) == before
    priority.lower(p.pid)   # gone: no error
    priority.lower(None)


def test_nothing_permitted_or_supported(monkeypatch, tmp_path):
    def denied(*_):
        raise PermissionError("no")

    p = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE, start_new_session=True)
    try:
        monkeypatch.setattr(priority.os, "setpriority", denied)
        monkeypatch.setattr(priority.ctypes, "CDLL", denied)
        priority.lower(p.pid, tmp_path)   # no /proc either
        priority.sessions([p.pid], tmp_path)
        monkeypatch.setattr(priority.platform, "machine", lambda: "riscv64")
        priority.lower(p.pid, tmp_path)
    finally:
        p.communicate(b"\n", timeout=20)


def test_mac_gets_nice_only(monkeypatch):
    calls = []
    monkeypatch.setattr(priority.sys, "platform", "darwin")
    monkeypatch.setattr(priority.os, "getpriority", lambda *_: 0)
    monkeypatch.setattr(priority.os, "setpriority", lambda *a: calls.append(a))
    monkeypatch.setattr(priority, "_ionice", lambda who: calls.append("ionice"))
    monkeypatch.setattr(priority, "_session", lambda *a: calls.append("session"))
    priority.lower(999999)
    assert calls == [(os.PRIO_PROCESS, 999999, 10)] and not priority.autogroup()


@linux
def test_a_lower_value_is_never_raised(monkeypatch):
    monkeypatch.setattr(priority.os, "getpriority", lambda *_: 15)
    monkeypatch.setattr(priority.os, "setpriority", lambda *a: pytest.fail("changed"))
    priority._nice(999999)


@linux
def test_sessions_opened_later(tmp_path):
    """root 50 in session 50; its child 51 opened session 51; 60 is not the order's; 1 is this process's session."""
    own = os.getsid(0)
    (tmp_path / "sys/kernel").mkdir(parents=True)
    (tmp_path / "sys/kernel/sched_autogroup_enabled").write_text("1\n")
    for pid, parent, sid, value in ((50, 1, 50, 0), (51, 50, 51, 0), (52, 51, 51, 0), (53, 50, own, 0), (54, 50, 54, 15),
                                    (60, 1, 60, 0)):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text(f"{pid} (a ) b) S {parent} {pid} {sid} 0")
        (tmp_path / str(pid) / "autogroup").write_text(f"/autogroup-{sid} nice {value}\n")
    priority.sessions([50], tmp_path)
    got = {p: (tmp_path / str(p) / "autogroup").read_text() for p in (50, 51, 52, 53, 54, 60)}
    assert got[50] == "10" and sorted((got[51], got[52])) == ["/autogroup-51 nice 0\n", "10"]
    assert all("nice" in got[p] for p in (53, 54, 60))
    (tmp_path / "sys/kernel/sched_autogroup_enabled").write_text("0\n")
    (tmp_path / "50/autogroup").write_text("/autogroup-50 nice 0\n")
    priority.sessions([50], tmp_path)
    assert "nice 0" in (tmp_path / "50/autogroup").read_text()


@linux
@pytest.mark.skipif(not priority.autogroup(), reason="autogroup off")
def test_a_real_session_of_its_own():
    p = subprocess.Popen(["sh", "-c", "setsid sleep 30 & echo $!; wait"], stdout=subprocess.PIPE, text=True,
                         start_new_session=True)
    try:
        child = int(p.stdout.readline())
        deadline = time.monotonic() + 10
        while os.getsid(child) != child and time.monotonic() < deadline:
            time.sleep(0.02)
        priority.sessions([p.pid])
        with open(f"/proc/{child}/autogroup") as f:
            assert f.read().strip().endswith("nice 10")
        with open("/proc/self/autogroup") as f:
            assert not f.read().strip().endswith("nice 10") or os.getpriority(os.PRIO_PROCESS, 0) >= 10
    finally:
        os.kill(child, 15)
        p.wait(20)


@pytest.mark.parametrize("controllers", ["memory pids", "cpu io memory pids", "cpu memory", None])
def test_cgroup_weights_where_delegated(tmp_path, monkeypatch, controllers):
    monkeypatch.setattr(shield.sys, "platform", "linux")
    monkeypatch.setattr(shield, "_orders", None)
    monkeypatch.setenv(shield.ENV, "1")
    unit = tmp_path / "cg/a.service"
    unit.mkdir(parents=True)
    (tmp_path / "proc/self").mkdir(parents=True)
    membership = tmp_path / "proc/self/cgroup"
    membership.write_text("0::/a.service\n")
    (unit / "cgroup.procs").write_text("41\n")
    (unit / "memory.high").write_text("max\n")
    if controllers:
        (unit / "cgroup.controllers").write_text(controllers)

    def check():
        assert shield.setup(tmp_path / "proc", tmp_path / "cg")
        for name in ("cpu", "io"):
            files = [unit / group / f"{name}.weight" for group in (shield.DAEMON, shield.ORDERS)]
            if name in (controllers or "").split():
                daemon, orders = (int(f.read_text()) for f in files)
                assert daemon > orders == 100
                for f in files:
                    f.unlink()
            else:
                assert not any(f.exists() for f in files)

    check()
    membership.write_text("0::/a.service/ar-daemon\n")   # divided by an older supervisor
    check()


def test_a_refused_weight_leaves_the_memory_protection(tmp_path, monkeypatch):
    unit = tmp_path / "a.service"
    unit.mkdir()
    (unit / "cgroup.controllers").write_text("cpu io")   # no groups below: every write fails
    shield._weights(unit)
