"""An idle machine switches in place: the new version is loaded before, and the previous one comes back if it does
not reach the server. Real ar.py and worker processes against the loopback server of test_parallel_upgrade."""
import json
import shutil
import time

import pytest

from test_parallel_upgrade import IDS, commit
from test_worker_generations import BEFORE, Service as Base
from worker import handover, trial, upgrade

MAIN, SUPERVISOR = "worker/main.py", "worker/supervisor.py"
CRASH = MAIN, '''
def crash_fixture(self):
    time.sleep(5)
    os._exit(3)
Worker.register = crash_fixture
'''
MUTE = MAIN, '''
async def mute_fixture(self):
    await asyncio.sleep(3600)
Worker.heartbeat_loop = mute_fixture
'''
STUCK = MAIN, '''
async def stuck_fixture(self):
    time.sleep(3600)
Worker.register = stuck_fixture
'''
LAUNCHER = SUPERVISOR, '''
def main():
    sys.exit(4)
'''
LOADING = [("adapters/gemini.py", "import module_this_machine_lacks\n"), (MAIN, "import module_this_machine_lacks\n"),
           ("deploy/requirements-worker.txt", "no-such-package-for-agent-runtime==9.9\n")]


class Service(Base):
    def __init__(self, root, kind):
        super().__init__(root, kind)
        self.queue, self.starts = [], 0
        for path in (self.base, self.new)[kind == "old-launcher":]:
            self.tune(path / "worker/supervisor.py", SILENT_SECONDS=12, STUCK_SECONDS=8, CHECK_SECONDS=1, PROBE_GAP=1,
                      LEAVE_TIMEOUT=2)
        if kind == "git":
            commit(self.base)
        self.good = {name: (self.new / name).read_text() for name in
                     (MAIN, SUPERVISOR, *(name for name, _ in LOADING))}

    def spoil(self, name=MAIN, code=""):
        for path, good in self.good.items():
            (self.new / path).write_text(good + (code if path == name else ""))

    def start(self):
        super().start()
        self.starts += 1

    def wait(self, check, seconds=90):
        """As the service manager does: started again whenever it ends."""
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if check():
                return
            if self.p.poll() is not None:
                self.start()
            time.sleep(.05)
        pytest.fail(self.log.read_text()[-4000:])

    def beats_of(self, release, *known):
        """The process that beats now, none of the known ones, once the release that runs is this one."""
        self.wait(lambda: self.running_release() == release and self.p.poll() is None
                  and self.owner() not in (None, *known)
                  and not self.ended(self.owner()) and not trial.pending(self.base))
        return self.owner()


@pytest.fixture(params=["package", "git"])
def site(request, tmp_path):
    site = Service(tmp_path.resolve(), request.param)
    site.serve()
    try:
        site.start()
        site.wait(lambda: site.owner())
        yield site
    finally:
        site.finish(*range(len(IDS)))
        site.stop()
        site.http.shutdown()
        site.http.server_close()


@pytest.mark.parametrize("fault", LOADING, ids=["adapter", "worker", "packages"])
def test_version_that_does_not_load_is_never_switched_to(site, fault):
    first = site.owner()
    site.spoil(*fault)
    site.publish()
    # Check the exact heartbeat that reported the failure, even if another report has arrived.
    def failure():
        return next((b for p, b in list(site.beats) if p == first and b.get("upgrade_wait") == "handover_failed"), None)

    site.wait(failure, 90)
    assert failure()["upgrade_error"] == {"code": "UPGRADE_START_FAILED", "attempt": 1, "trying": False}
    assert site.running_release() == 1 and site.starts == 1 and not site.ended(first) and not trial.pending(site.base)
    assert site.take(0) == first
    site.finish(0)
    site.wait(lambda: site.done)
    # /complete comes before the worker releases the lease locally. Publish the fixed
    # build on the idle path, after the original worker has confirmed that release.
    after = len(site.beats)
    site.wait(lambda: any(p == first and b.get("lease_state", {}).get("running") == 0
                          for p, b in list(site.beats)[after:]))
    site.spoil()
    site.beats_of(site.publish(), first)        # a new target does not wait for the retry


@pytest.mark.parametrize("fault", [CRASH, MUTE, STUCK, LAUNCHER], ids=["exits", "mute", "stuck", "launcher"])
def test_version_that_does_not_come_up_is_turned_back(site, fault):
    first = site.owner()
    before = (site.base / "worker/main.py").read_text()
    site.spoil(*fault)
    site.publish()
    site.wait(lambda: trial.refused(site.base), 90)
    second = site.beats_of(1, first)
    assert (site.base / "worker/main.py").read_text() == before
    log = site.log.read_text()
    assert ("going back to the previous version" in log) == (fault in (CRASH, LAUNCHER))
    assert site.starts == (4 if fault in (CRASH, LAUNCHER) else 2)     # the switch itself is none
    site.wait(lambda: "rolled_back" in site.waits(second))      # and is not tried once more
    starts = site.starts
    stable_beats(site, second)
    assert site.starts == starts and site.p.poll() is None and site.take(0) == second
    assert site.beats[-1][1]["upgrade_error"] == {"code": "UPGRADE_ROLLED_BACK", "version": f"0.5.{site.version}"}
    site.finish(0)
    site.wait(lambda: site.done)
    if site.kind == "git":
        assert upgrade.git_state(site.base)["dirty"] is False
    site.spoil()
    release = site.publish()
    site.beats_of(release, first, second)
    assert "upgrade_error" not in site.beats[-1][1]
    site.wait(lambda: not (site.base / ".ar-runtimes/previous").exists())


def test_idle_switch_renews_the_launcher_as_well(site):
    """After a handover the worker runs apart from the entry installation, which used to stay as it was."""
    first = site.take(0)
    second = site.upgrade()
    apart = upgrade.selected(site.base)
    assert apart
    (site.new / "worker/supervisor.py").write_text((site.new / "worker/supervisor.py").read_text() + "\n# newer\n")
    site.finish(0)
    # The completion request precedes release of the order and its retiring process.
    # Publishing while that generation is still draining requests a parallel switch.
    site.wait(lambda: site.done and site.ended(first))
    release = site.publish()
    site.beats_of(release, second)
    assert upgrade.selected(site.base) == "" and (site.base / "worker/supervisor.py").read_text().endswith("# newer\n")
    site.wait(lambda: not upgrade.runtime_path(site.base, apart).exists())


def stable_beats(site, pid):
    """Allow the owner to check for an upgrade over successive heartbeat cycles."""
    start = len(site.beats)
    site.wait(lambda: sum(p == pid and "lease_state" in b for p, b in list(site.beats)[start:]) >= 5)
    assert site.owner() == pid


def assert_handover(site, known, order):
    """The successor polls, receives the next order once, and no prior owner polls after it."""
    owner = site.owner()
    assert owner is not None and owner not in known
    assert site.take(order) == owner
    with site.lock:
        pollers = [pid for pid, _ in site.polls]
        assert site.leases[IDS[order]] == [owner]
    first = pollers.index(owner)
    assert first > 0 and pollers[first - 1] == known[-1]
    assert set(pollers[first:]) == {owner}


def test_launcher_follows_once_the_machine_is_idle(site):
    """A handover leaves the entry installation as it was. No new release is needed for it to catch up."""
    first, supervisor = site.owner(), site.p.pid
    site.take(0)
    (site.new / SUPERVISOR).write_text(site.good[SUPERVISOR] + "\n# newer\n")
    second = site.upgrade()
    apart = upgrade.selected(site.base)
    assert site.take(1) == second
    site.finish(0)
    site.wait(lambda: site.ended(first))
    stable_beats(site, second)
    assert upgrade.selected(site.base) == apart and not (site.base / SUPERVISOR).read_text().endswith("# newer\n")
    site.finish(1)      # now it is idle
    site.wait(lambda: site.owner() not in (None, first, second) and not trial.pending(site.base))
    assert (site.base / SUPERVISOR).read_text().endswith("# newer\n") and upgrade.selected(site.base) == ""
    assert site.p.pid == supervisor and site.starts == 1       # went on in the new code by itself
    assert_handover(site, (first, second), 2)
    site.finish(2)
    site.wait(lambda: len(site.done) == 3 and not upgrade.runtime_path(site.base, apart).exists())
    assert all(b["status"] == "succeeded" for _, _, b in site.done)


def test_launcher_from_before_is_renewed_by_the_worker(tmp_path):
    """0.5.54 and earlier cannot renew themselves. The service manager starts the new one."""
    site = Service(tmp_path.resolve(), "old-launcher")
    shutil.copyfile(BEFORE / "supervisor.py", site.base / SUPERVISOR)
    (site.base / "worker/generations.py").unlink()
    site.serve()
    site.add(0)
    site.start()
    try:
        site.wait(lambda: (site.flags / IDS[0]).exists())
        first = site.pids()[0]
        stable_beats(site, first)
        assert (site.base / SUPERVISOR).read_text() == (BEFORE / "supervisor.py").read_text() and site.starts == 1
        site.finish(0)
        site.wait(lambda: site.owner() not in (None, first) and not trial.pending(site.base), 60)
        assert "SILENT_SECONDS" in (site.base / SUPERVISOR).read_text() and site.starts == 2
        assert upgrade.selected(site.base) == "" and (site.base / "worker/generations.py").exists()
        assert_handover(site, (first,), 1)
        site.finish(1)
        site.wait(lambda: len(site.done) == 2)
        assert site.beats_of(site.publish(), first, site.owner()) and site.starts == 2      # by itself from now on
    finally:
        site.finish(*range(len(IDS)))
        site.stop()
        site.http.shutdown()
        site.http.server_close()


def test_launcher_is_reported_after_a_day(tmp_path, monkeypatch):
    base, apart = tmp_path, tmp_path / ".ar-runtimes" / ("r-" + "1" * 32)
    apart.mkdir(parents=True)
    (base / ".package").write_text("v1 aa")
    (base / ".release-version").write_text("aa 0.5.48")
    control = object.__new__(handover.Control)
    control.base, control.launcher = base, None
    monkeypatch.setattr(upgrade, "INSTALL_DIR", apart)
    control.look_at_launcher()
    assert control.launcher["version"] == "0.5.48" and control.launcher_report() == {}
    note = base / ".ar-runtimes/launcher.json"
    note.write_text(json.dumps({"since": time.time() - 25 * 3600}))
    control.look_at_launcher()          # the next generation goes on counting
    assert control.launcher_report() == {"supervisor_version": "0.5.48", "supervisor_pending": True}
    monkeypatch.setattr(upgrade, "INSTALL_DIR", base)
    control.launcher = None
    control.look_at_launcher()
    assert control.launcher_report() == {} and not note.exists()


def test_cut_short_switch_is_undone(tmp_path):
    base = tmp_path / "x"
    (base / "worker").mkdir(parents=True)
    (base / "ar.py").write_text("old")
    (base / "worker/a.py").write_text("old")
    (base / ".package").write_text("v1 aa")
    trial.begin(base, "t", "r-" + "1" * 32, ("ar.py", "worker"))
    (base / "worker/a.py").unlink()     # half moved
    (base / "worker/b.py").write_text("new")
    (base / ".package").write_text("v2 bb")
    (base / ".release-version").write_text("bb 0.5.1")
    assert [trial.started(base) for _ in range(4)] == [False, False, False, True]
    assert (base / "worker/a.py").read_text() == "old" and not (base / "worker/b.py").exists()
    assert (base / ".package").read_text() == "v1 aa" and not (base / ".release-version").exists()
    assert upgrade.selected(base) == "r-" + "1" * 32 and trial.refused(base)["target"] == "t" and not trial.started(base)


@pytest.mark.parametrize("site", ["git"], indirect=True)
def test_changes_in_the_entry_installation_do_not_hold_up_a_clean_runtime(site):
    site.take(0)
    second = site.upgrade()
    edited = site.base / "common/version.py"
    edited.write_text(edited.read_text() + "\n# by hand\n")
    site.finish(0)
    site.wait(lambda: site.done)
    release = site.publish()
    site.beats_of(release, second)
    assert site.starts == 1
    assert upgrade.selected(site.base) and edited.read_text().endswith("# by hand\n")
