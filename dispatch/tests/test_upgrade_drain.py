"""Worker upgrade tests use no service, real credentials or production process state.

2026-12-17 Maintainer: a worker in the pool takes orders whatever its version. A new version is only remembered
(待升级) and applied once, at the first moment the worker is completely idle. Only an explicit 停机维护 drains
(no new orders, hand back at the deadline with WORKER_UPGRADE)."""
import asyncio

import pytest


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    for key, value in {"WORK_ROOT": tmp_path, "STATE_DIR": tmp_path / "state",
                       "ENV_FILE": tmp_path / "none", "WORKER_TOKEN": "dummy",
                       "SERVER_URL": "http://127.0.0.1:9"}.items():
        monkeypatch.setenv("AGENT_RUNTIME_" + key, str(value))
    from worker import main as w
    monkeypatch.setattr(w, "available", lambda _: ["codex"])
    monkeypatch.setattr(w, "resolve_programs", lambda: {})
    monkeypatch.setattr(w.httpx, "AsyncClient", lambda **kw: None)
    return w


class Reply:
    def __init__(self, body):
        self.status_code, self.body = 200, body

    def json(self):
        return self.body

    def raise_for_status(self):
        pass


def offline_serve(runtime, monkeypatch, w, orders, upgrades):
    """serve() against a stand-in server: /w/lease hands out `orders` (dicts) one by one, else long-polls.
    run_task is a stand-in whose order ends when its event is set; upgrades are recorded, never applied."""
    monkeypatch.setattr(runtime, "MEM_GUARD_SECONDS", 0)
    # The stand-in server must work even on a test host below the deployment disk threshold.
    monkeypatch.setattr(runtime.resguard, "read", lambda root: {"disk_free_mb": 50 * 1024})
    monkeypatch.setattr(runtime, "disk_free_mb", lambda root: 50 * 1024)   # above the upgrade floor
    monkeypatch.setattr(runtime, "PROBE_SECONDS", 0)
    monkeypatch.setattr(runtime.storage, "loop", lambda worker: asyncio.sleep(3600))

    async def nothing():
        await asyncio.sleep(3600)

    async def register():
        w.worker_id = "h:w"
    w.register, w.heartbeat_loop, w.cleanup_loop = register, nothing, nothing
    leases, ends = [], {}

    async def post(path, json, **kw):
        if path == "/w/lease":
            leases.append(len(w.running))
            if orders:
                return Reply({"task": orders.pop(0)})
            await asyncio.sleep(30)           # a long poll with nothing to hand out
            return Reply({"task": None})
        return Reply({})
    w.post = post

    async def run_task(task):
        ends[task["id"]] = asyncio.Event()
        await ends[task["id"]].wait()
    w.run_task = run_task

    async def do_upgrade():
        upgrades.append(sorted(w.running))
        w.upgraded = True
        return True
    w.do_upgrade = do_upgrade
    return leases, ends


def test_busy_worker_keeps_taking_orders_and_upgrades_the_moment_it_is_idle(runtime, monkeypatch):
    async def run():
        w = runtime.Worker()
        w.max_concurrency = 3
        upgrades, orders = [], [{"id": "t1"}]
        leases, ends = offline_serve(runtime, monkeypatch, w, orders, upgrades)
        serve = asyncio.create_task(w.serve())
        while "t1" not in ends:
            await asyncio.sleep(0.01)
        # a new version while t1 runs: only remembered (待升级), nothing is stopped, no restart
        monkeypatch.setattr(runtime.upgrade, "wanted", lambda pkg, enabled: pkg)
        w.note_package({"package": {"sha256": "b" * 64, "build": "0.4.2+b"}})
        assert w.upgrade_pending() and w.code_report()["upgrade_pending"] is True
        before = len(leases)
        orders.append({"id": "t2"})           # the next order: still taken although a version is pending
        w.stop_polling()                      # (end the open long poll so the stand-in hands it out now)
        while "t2" not in ends:
            await asyncio.sleep(0.01)
        assert len(leases) > before and not upgrades and not w.upgraded
        assert not ends["t1"].is_set() and set(w.running) == {"t1", "t2"}
        # both end: at that very moment (long poll cut short) the upgrade goes ahead with nothing running
        ends["t1"].set()
        await asyncio.sleep(0.05)
        assert not upgrades                   # t2 still runs
        ends["t2"].set()
        await asyncio.wait_for(serve, 2)      # serve() ends once the new code is in (tests: no stop_event)
        assert upgrades == [[]] and w.upgraded
        for t in w.background:
            t.cancel()
    asyncio.run(run())


def test_idle_worker_upgrades_at_once(runtime, monkeypatch):
    async def run():
        w = runtime.Worker()
        upgrades = []
        leases, _ = offline_serve(runtime, monkeypatch, w, [], upgrades)
        serve = asyncio.create_task(w.serve())
        while not leases:
            await asyncio.sleep(0.01)         # idle, in a long poll
        monkeypatch.setattr(runtime.upgrade, "wanted", lambda pkg, enabled: pkg)
        w.note_package({"package": {"sha256": "c" * 64, "build": "0.4.2+c"}})
        await asyncio.wait_for(serve, 2)      # the long poll was cut short: no 30 s wait
        assert upgrades == [[]] and len(leases) == 1
        for t in w.background:
            t.cancel()
    asyncio.run(run())


def test_idle_restart_rechecks_an_inflight_chat_lease(runtime, monkeypatch):
    async def run():
        w = runtime.Worker()
        upgrades = []
        offline_serve(runtime, monkeypatch, w, [], upgrades)
        monkeypatch.setenv("AGENT_RUNTIME_SELFCHECK", "0")
        monkeypatch.setattr(runtime.upgrade, "wanted", lambda pkg, enabled: pkg)
        poll, respond, answering, finish = (asyncio.Event() for _ in range(4))
        post = w.post

        async def lease(path, body, **kw):
            if path == "/w/openai/lease":
                poll.set()
                await respond.wait()
                return Reply({"request": {"id": "chat"}})
            return await post(path, body, **kw)

        async def answer(lane, request):
            answering.set()
            await finish.wait()

        w.post = lease
        monkeypatch.setattr(runtime.openai_entry.Lane, "run", answer)
        serve = asyncio.create_task(w.serve())
        await asyncio.wait_for(poll.wait(), 3)
        w.note_package({"package": {"sha256": "a" * 64}})
        async with asyncio.timeout(3):
            while not w.applying_upgrade:
                await asyncio.sleep(.01)
        assert w.applying_upgrade and not upgrades
        respond.set()
        await asyncio.wait_for(answering.wait(), 2)
        assert not upgrades and w.upgrade_wait() == "no_control"
        finish.set()
        await asyncio.wait_for(serve, 3)
        assert upgrades == [[]] and not w.openai_lane.jobs
        await stop(serve, w)
    asyncio.run(run())


def test_broken_supervisor_handshake_does_not_start_standalone(runtime, monkeypatch):
    w = runtime.Worker()
    logs = []
    monkeypatch.setenv("_AR_CONTROL_FD", "invalid")
    monkeypatch.setattr(runtime, "log", logs.append)

    async def failed(worker):
        raise OSError("test handshake")

    monkeypatch.setattr(runtime.handover.Control, "connect", failed)
    monkeypatch.setattr(w.procs, "claim", lambda: pytest.fail("started standalone cleanup"))
    with pytest.raises(OSError, match="test handshake"):
        asyncio.run(w.run())
    assert logs == ["handover: no_control (supervisor connection failed)"]


def test_server_only_commit_is_noted_in_place_while_busy(runtime, monkeypatch):
    async def run():
        w = runtime.Worker()
        w.git_to = "b" * 40
        w.running["busy"] = asyncio.create_task(asyncio.sleep(60))
        monkeypatch.setattr(runtime.upgrade, "git_needs_restart", lambda sha: False)
        applied = []
        monkeypatch.setattr(runtime.upgrade, "git_apply", lambda sha, **kw: applied.append(kw) or False)
        await w.git_in_place()
        assert applied == [{"allow_restart": False}] and w.git_to is None
        assert not w.upgraded and not w.running["busy"].done()
        w.running["busy"].cancel()
    asyncio.run(run())


def test_runtime_commit_while_busy_waits_without_stopping_anything(runtime, monkeypatch):
    async def run():
        w = runtime.Worker()
        w.git_to = "b" * 40
        busy = w.running["busy"] = asyncio.create_task(asyncio.sleep(60))
        monkeypatch.setattr(runtime.upgrade, "git_needs_restart", lambda sha: True)
        monkeypatch.setattr(runtime.upgrade, "git_apply", lambda sha, **kw: pytest.fail("applied while busy"))
        await w.git_in_place()
        assert w.git_to == "b" * 40 and not busy.done() and not w.task_stops
        busy.cancel()
    asyncio.run(run())


def test_new_version_never_hands_back_a_running_order(runtime, monkeypatch):
    """The old rule handed an order back (WORKER_UPGRADE) after 30 minutes. Now nothing is marked, however long."""
    async def run():
        w = runtime.Worker()
        monkeypatch.setattr(runtime, "MAINTENANCE_DRAIN_SECONDS", 0)
        stop, stopped = [], asyncio.Event()
        w.task_stops["t"] = (stop, stopped, None, 0)
        w.running["t"] = asyncio.create_task(stopped.wait())
        monkeypatch.setattr(runtime.upgrade, "wanted", lambda pkg, enabled: pkg)
        w.note_package({"package": {"sha256": "d" * 64, "build": "x"}})
        assert not w.maintenance
        await w.drain_maintenance()          # not in maintenance: returns, marks nothing
        assert stop == [] and not stopped.is_set()
        w.running["t"].cancel()
    asyncio.run(run())


def test_maintenance_deadline_cancels_agent_and_waits_for_handoff_ack(runtime, monkeypatch):
    async def run():
        w = runtime.Worker()
        w.worker_id = "w"
        started, stopped, reporting, ack = (asyncio.Event() for _ in range(4))
        reports = []

        class Adapter:
            def __init__(self, emit):
                self.native_ids = set()

            async def submit(self, *args, **kwargs):
                started.set()

            async def result(self):
                await stopped.wait()
                return {"ok": False, "exit_code": 143}

            async def cancel(self):
                stopped.set()

        async def post(path, body):
            if path.endswith("/complete"):
                reports.append(body)
                reporting.set()
                await ack.wait()
            return runtime.httpx.Response(200)

        w.post = post
        monkeypatch.setitem(runtime.ADAPTERS, "codex", Adapter)
        monkeypatch.setattr(runtime, "MAINTENANCE_DRAIN_SECONDS", 0.03)
        w.running["t"] = asyncio.create_task(w.run_task(dict(id="t", adapter="codex", prompt="test",
                                                           attempt=0, leased_at="start")))
        await asyncio.wait_for(started.wait(), 2)
        w.note_package({"maintenance": True})   # explicit 停机维护 from an admin
        drain = asyncio.create_task(w.drain_maintenance())
        await asyncio.sleep(0)
        assert not drain.done() and not stopped.is_set()
        await asyncio.wait_for(reporting.wait(), 2)
        assert stopped.is_set() and not drain.done()
        ack.set()
        await asyncio.wait_for(drain, 2)
        assert len(reports) == 1 and reports[0]["error_code"] == "WORKER_UPGRADE"
        assert reports[0]["leased_at"] == "start" and reports[0]["attempt"] == 0
    asyncio.run(run())


def test_maintenance_deadline_also_stops_a_task_that_was_still_preparing(runtime, monkeypatch):
    """At the deadline a task may not have registered its stop yet (git clone, deps): it is stopped once it does."""
    async def run():
        w = runtime.Worker()
        w.note_package({"maintenance": True})
        release = asyncio.Event()
        seen = []

        async def task():
            await release.wait()          # still preparing when the deadline passes
            stop, stopped = [], asyncio.Event()
            w.task_stops["t"] = (stop, stopped, None, 0)
            await stopped.wait()          # a real task would run its agent for hours without the stop
            seen.extend(stop)

        monkeypatch.setattr(runtime, "MAINTENANCE_DRAIN_SECONDS", 0.01)
        w.running["t"] = asyncio.create_task(task())
        drain = asyncio.create_task(w.drain_maintenance())
        await asyncio.sleep(0.05)
        assert not drain.done()
        release.set()
        await asyncio.wait_for(drain, 5)
        assert seen == [("WORKER_UPGRADE", "worker maintenance drain deadline")]
    asyncio.run(run())


def test_maintenance_called_off_ends_the_drain_and_orders_resume(runtime, monkeypatch):
    async def run():
        w = runtime.Worker()
        monkeypatch.setattr(runtime, "MAINTENANCE_DRAIN_SECONDS", 60)
        w.note_package({"maintenance": True})
        busy = w.running["busy"] = asyncio.create_task(asyncio.sleep(60))
        drain = asyncio.create_task(w.drain_maintenance())
        await asyncio.sleep(0.01)
        w.note_package({})                    # an admin turned it off (or a server reply without it)
        await asyncio.wait_for(drain, 1)
        assert not w.maintenance and not busy.done()
        busy.cancel()
    asyncio.run(run())


def test_maintenance_stops_leasing_until_off(runtime, monkeypatch):
    async def run():
        w = runtime.Worker()
        upgrades = []
        leases, ends = offline_serve(runtime, monkeypatch, w, [], upgrades)
        monkeypatch.setattr(runtime, "HEARTBEAT_SECONDS", 0.05)
        w.note_package({"maintenance": True})
        serve = asyncio.create_task(w.serve())
        await asyncio.sleep(0.2)
        assert not leases and not serve.done()
        w.note_package({})
        while not leases:
            await asyncio.sleep(0.01)
        serve.cancel()
        for t in w.background:
            t.cancel()
    asyncio.run(run())


def test_state_owner_excludes_second_worker(runtime):
    first, second = runtime.Worker(), runtime.Worker()
    first.procs.claim()
    with pytest.raises(RuntimeError, match="already in use"):
        second.procs.claim()


def test_register_says_idle_upgrade(runtime):
    w = runtime.Worker()
    sent = {}

    async def post(path, body):
        sent[path] = body
        return Reply({"worker_id": "h:w", "machine_num": 28})

    w.post = post
    asyncio.run(asyncio.wait_for(w.register(), 3))
    features = sent["/w/register"]["features"]
    assert "idle_upgrade" in features and runtime.exec_model_report.FEATURE in features
    assert w.guard_machine == 28


def test_bad_drain_setting_falls_back_to_default(monkeypatch):
    import importlib
    from worker import main
    monkeypatch.setenv("AGENT_RUNTIME_UPGRADE_DRAIN_SECONDS", "half an hour")
    try:
        assert importlib.reload(main).MAINTENANCE_DRAIN_SECONDS == 1800
        monkeypatch.setenv("AGENT_RUNTIME_UPGRADE_DRAIN_SECONDS", "-5")
        assert importlib.reload(main).MAINTENANCE_DRAIN_SECONDS == 0
    finally:
        monkeypatch.delenv("AGENT_RUNTIME_UPGRADE_DRAIN_SECONDS")
        importlib.reload(main)


def pend(w, kind):
    if kind == "package":
        w.upgrade_to = {"build": "next", "sha256": "b" * 64}
    else:
        w.git_to = "b" * 40


async def quiet_guard(w):
    """The resource guard as the test sets it: guard_once itself does nothing."""
    async def nothing():
        return list(w.guard_codes)
    w.guard_once = nothing
    w.guard_limits.enabled = True
    w.guard_limits.seconds = 3600


async def stop(serve, w):
    for t in w.background:
        t.cancel()
    if not serve.done():
        serve.cancel()
    await asyncio.gather(serve, *w.background, return_exceptions=True)


@pytest.mark.parametrize("kind", ["package", "git"])
def test_resource_warning_does_not_hold_idle_upgrade(runtime, monkeypatch, kind):
    f"""2026-12-22: {2:d}# sat on an old commit for good because LOW_DISK / SHM_FULL / SWAP_FULL held the idle upgrade.
    A warning now holds nothing: idle + enough free disk is all an upgrade needs."""
    async def run():
        w = runtime.Worker()
        upgrades = []
        offline_serve(runtime, monkeypatch, w, [], upgrades)
        monkeypatch.setattr(w, "do_git_upgrade", w.do_upgrade)
        await quiet_guard(w)
        w.guard_codes = ["LOW_DISK", "SHM_FULL", "SWAP_FULL"]
        pend(w, kind)
        assert w.guard_held() and w.upgrade_idle() and w.code_report()["upgrade_wait"] is None
        serve = asyncio.create_task(w.serve())
        await asyncio.wait_for(serve, 3)
        assert upgrades == [[]]
        await stop(serve, w)
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["package", "git"])
def test_too_little_disk_for_upgrade_holds_it_and_says_why(runtime, monkeypatch, kind):
    """Package size unknown: below the fixed floor (1 GiB, AGENT_RUNTIME_UPGRADE_MIN_FREE_MB) the upgrade waits and the heartbeat
    says low_disk; orders keep coming. Once there is room it goes ahead."""
    monkeypatch.setenv("AGENT_RUNTIME_SELFCHECK", "0")  # isolate the disk hold from a concurrent on-board check

    async def run():
        w = runtime.Worker()
        upgrades = []
        leases, _ = offline_serve(runtime, monkeypatch, w, [], upgrades)
        monkeypatch.setattr(w, "do_git_upgrade", w.do_upgrade)
        await quiet_guard(w)
        free = {"mb": 1023}
        monkeypatch.setattr(runtime, "disk_free_mb", lambda root: free["mb"])
        pend(w, kind)
        serve = asyncio.create_task(w.serve())

        async def asked():
            while not leases:
                await asyncio.sleep(0.01)
        await asyncio.wait_for(asked(), 3)
        assert leases and not upgrades
        assert w.code_report() | {"code_sha": None} == {"code_sha": None, "upgrade_blocked": None,
                                                        "upgrade_pending": True, "upgrade_wait": "low_disk",
                                                        "release_version": "",
                                                        "upgrade_error": {"code": "UPGRADE_DISK_SHORT",
                                                                          "need_mb": 1024, "free_mb": 1023}}
        monkeypatch.setenv("AGENT_RUNTIME_UPGRADE_MIN_FREE_MB", "2048")    # configurable floor
        free["mb"] = 1500
        assert w.upgrade_hold() == "low_disk"
        free["mb"] = 2048
        assert w.upgrade_hold() is None
        w.stop_polling()
        await asyncio.wait_for(serve, 3)
        assert upgrades == [[]]
        await stop(serve, w)
    asyncio.run(run())


def test_unreadable_disk_does_not_hold_upgrade(runtime, monkeypatch):
    w = runtime.Worker()
    w.git_to = "b" * 40
    monkeypatch.setattr(runtime.shutil, "disk_usage", lambda root: (_ for _ in ()).throw(OSError("gone")))
    assert runtime.disk_free_mb(w.work_root) is None and w.upgrade_idle()


@pytest.mark.parametrize("kind", ["package", "git"])
def test_upgrade_waits_for_running_cleanup_then_goes(runtime, monkeypatch, kind):
    """The standard cleanup in progress (guard_pending) is waited for; the moment it ends the upgrade goes ahead,
    even though the warning itself is still there afterwards."""
    async def run():
        w = runtime.Worker()
        upgrades = []
        offline_serve(runtime, monkeypatch, w, [], upgrades)
        monkeypatch.setattr(w, "do_git_upgrade", w.do_upgrade)
        w.guard_limits.enabled = True
        w.guard_limits.seconds = 3600
        monkeypatch.setattr(runtime.resguard, "evaluate", lambda readings, limits, prev: ["LOW_DISK"])
        started, finish = asyncio.Event(), asyncio.Event()

        async def cleanup(codes):
            started.set()
            await finish.wait()
        w.guard_cleanup = cleanup
        pend(w, kind)
        serve = asyncio.create_task(w.serve())
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.sleep(0.05)
        assert w.guard_pending and not upgrades
        assert w.code_report()["upgrade_wait"] == "cleaning"
        w.stop_polling()                    # an idle look while it cleans: still waits
        await asyncio.sleep(0.05)
        assert not upgrades
        finish.set()                        # cleanup ends (LOW_DISK stays): guard_once wakes the upgrade
        await asyncio.wait_for(serve, 3)
        assert upgrades == [[]] and w.guard_codes == ["LOW_DISK"]
        await stop(serve, w)
    asyncio.run(run())


def test_cleanup_wait_is_bounded(runtime, monkeypatch):
    """Cleanups one after another cannot hold the upgrade for ever: the wait counts from the first one, per target."""
    w = runtime.Worker()
    w.git_to = "b" * 40
    monkeypatch.setattr(runtime, "disk_free_mb", lambda root: 50 * 1024)
    w.guard_pending = ["LOW_DISK"]
    assert w.upgrade_hold() == "cleaning"
    w.guard_pending = []
    assert w.upgrade_hold() is None
    w.guard_pending = ["SHM_FULL"]                       # the next cleanup: the clock was not reset
    w.upgrade_cleanup_since -= runtime.UPGRADE_CLEANUP_WAIT_DEFAULT
    assert w.upgrade_hold() is None and w.code_report()["upgrade_wait"] is None
    monkeypatch.setattr(runtime.upgrade, "git_wanted", lambda code, enabled, mine: code)
    w.note_package({"code": "c" * 40})                    # a new target waits again (bounded again)
    assert w.upgrade_hold() == "cleaning"
    monkeypatch.setenv("AGENT_RUNTIME_UPGRADE_CLEANUP_WAIT_SECONDS", "0")
    assert w.upgrade_hold() is None


@pytest.mark.parametrize("source", ["guard", "timer", "confirmation", "mid_poll"])
def test_upgrade_deadline_during_cleanup_and_long_poll(runtime, monkeypatch, source):
    """Even the initial guard pass must allow leases and respect the same deadline as a staged sweep."""
    monkeypatch.setenv("AGENT_RUNTIME_SELFCHECK", "0")

    async def run():
        w = runtime.Worker()
        upgrades = []
        leases, _ = offline_serve(runtime, monkeypatch, w, [], upgrades)
        monkeypatch.setattr(runtime, "upgrade_cleanup_wait_seconds", lambda: 0.25)
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow(*args, **kwargs):
            started.set()
            await finish.wait()

        cleanup = None
        if source == "guard":
            w.guard_limits.enabled = True
            monkeypatch.setattr(runtime.resguard, "evaluate", lambda *args: ["LOW_DISK"])
            w.guard_cleanup = slow
        else:
            await quiet_guard(w)
            if source in ("timer", "mid_poll"):
                w._cleanup_once = slow
                cleanup = asyncio.create_task(w.cleanup_once())
            else:
                async def confirm():
                    async with w.cleanup_scope():
                        await slow()
                cleanup = asyncio.create_task(confirm())
            await started.wait()
        if source != "mid_poll":
            pend(w, "package")
        serve = asyncio.create_task(w.serve())
        try:
            await asyncio.wait_for(started.wait(), 2)
            async with asyncio.timeout(2):
                while not leases and not serve.done():
                    await asyncio.sleep(0.005)
            if source == "mid_poll":
                monkeypatch.setattr(runtime.upgrade, "wanted", lambda pkg, enabled: pkg)
                w.note_package({"package": {"build": "next", "sha256": "b" * 64}})
            assert leases and not upgrades and w.code_report()["upgrade_wait"] == "cleaning"
            await asyncio.wait_for(serve, 2)
            assert not finish.is_set() and upgrades == [[]] and w.upgrade_hold() is None
        finally:
            finish.set()
            if cleanup:
                await cleanup
            await stop(serve, w)
    asyncio.run(run())


def test_staged_cleanup_shares_budget_with_guard_and_wakes_on_release(runtime, monkeypatch):
    async def run():
        w = runtime.Worker()
        monkeypatch.setattr(runtime, "disk_free_mb", lambda root: 2048)
        async with w.cleanup_scope():       # it began before the new version was known: a next one waits
            pend(w, "git")
            w.guard_pending = ["LOW_DISK"]
            assert w.upgrade_wait() == "cleaning"
            since = w.upgrade_cleanup_since
            w.guard_pending = []
            w.lease_poll = asyncio.create_task(asyncio.sleep(30))
            assert w.upgrade_wait() == "cleaning" and w.upgrade_cleanup_since == since
        await asyncio.sleep(0)
        assert w.lease_poll.cancelled() and w.upgrade_wait() is None
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["package", "git"])
def test_busy_standalone_worker_keeps_orders_and_reports_no_control(runtime, monkeypatch, kind):
    """A worker started without a supervisor keeps leasing and explains why it cannot hand over."""
    async def run():
        w = runtime.Worker()
        w.max_concurrency = 3
        upgrades, orders = [], [{"id": "t1"}]
        leases, ends = offline_serve(runtime, monkeypatch, w, orders, upgrades)
        monkeypatch.setattr(w, "do_git_upgrade", w.do_upgrade)
        monkeypatch.setattr(runtime.upgrade, "git_needs_restart", lambda sha: True)
        await quiet_guard(w)
        w.guard_codes = ["LOW_DISK"]
        serve = asyncio.create_task(w.serve())
        while "t1" not in ends:
            await asyncio.sleep(0.01)
        pend(w, kind)
        orders.append({"id": "t2"})
        w.stop_polling()
        while "t2" not in ends:
            await asyncio.sleep(0.01)
        assert not upgrades and not w.maintenance and w.drain_deadline is None
        assert set(w.running) == {"t1", "t2"} and w.code_report()["upgrade_wait"] == "no_control"
        assert all(not stop_ for stop_, *_ in w.task_stops.values())
        ends["t1"].set()
        await asyncio.sleep(0.05)
        assert not upgrades and w.code_report()["upgrade_wait"] == "no_control"
        ends["t2"].set()                    # the first idle moment: upgrade
        await asyncio.wait_for(serve, 3)
        assert upgrades == [[]]
        await stop(serve, w)
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["package", "git"])
def test_first_download_takes_orders_and_holds_restart(runtime, monkeypatch, kind):
    async def run():
        w = runtime.Worker()
        w.max_concurrency = 1
        upgrades, orders = [], [{"id": "one"}]
        leases, ends = offline_serve(runtime, monkeypatch, w, orders, upgrades)
        monkeypatch.setattr(w, "do_git_upgrade", w.do_upgrade)
        monkeypatch.setattr(runtime.upgrade, "git_needs_restart", lambda sha: True)
        started, finish = asyncio.Event(), asyncio.Event()

        async def download(why, only):
            started.set()
            await finish.wait()
            return {}

        monkeypatch.setattr(w, "selfcheck_once", download)
        serve = asyncio.create_task(w.serve())
        await asyncio.wait_for(started.wait(), 4)
        pend(w, kind)

        async def wait_for_order():
            while "one" not in ends:
                await asyncio.sleep(0.01)
            ends["one"].set()
            while len(leases) < 2:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_order(), 3)
        assert w.onboarding_busy and not upgrades and not w.running
        assert w.upgrade_wait() == "onboarding"
        finish.set()
        await asyncio.wait_for(serve, 3)
        assert upgrades == [[]] and not w.onboarding_busy
        for t in w.background:
            t.cancel()
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["package", "git"])
def test_stuck_check_cannot_hold_idle_restart_or_interrupt_an_order(runtime, monkeypatch, kind):
    async def run():
        w = runtime.Worker()
        w.max_concurrency = 2
        upgrades, orders = [], []
        leases, ends = offline_serve(runtime, monkeypatch, w, orders, upgrades)
        monkeypatch.setattr(w, "do_git_upgrade", w.do_upgrade)
        monkeypatch.setattr(runtime.upgrade, "git_needs_restart", lambda sha: True)
        monkeypatch.setattr(runtime, "UPGRADE_ONBOARDING_WAIT_SECONDS", .2)
        started = asyncio.Event()

        async def stuck_check(why, only):
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(w, "selfcheck_once", stuck_check)
        serve = asyncio.create_task(w.serve())
        await asyncio.wait_for(started.wait(), 4)
        pend(w, kind)
        w.wake_if_idle()
        assert w.upgrade_wait() == "onboarding"
        assert w.upgrade_hold(busy_ok=True) is None
        if kind == "git":
            # A lease arrives inside the grace period. The timer must recheck ownership.
            orders.append({"id": "running"})
            w.stop_polling()
            async with asyncio.timeout(2):
                while "running" not in ends:
                    await asyncio.sleep(.005)
            await asyncio.sleep(.3)
            assert w.upgrade_wait() == "no_control" and not upgrades
            assert not w.running["running"].done() and not w.task_stops
            ends["running"].set()
        await asyncio.wait_for(serve, 3)  # the package case must wake the 30s long poll itself
        assert leases and upgrades == [[]] and w.onboarding_busy
        await stop(serve, w)
    asyncio.run(run())


def test_install_retry_and_selfcheck_share_one_wait_per_target(runtime, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_PROVISION", "1")     # its installer is a stand-in
    async def run():
        w = runtime.Worker()
        monkeypatch.setattr(runtime.upgrade, "wanted", lambda pkg, enabled: pkg)
        monkeypatch.setattr(runtime, "disk_free_mb", lambda root: 50 * 1024)
        w.capabilities = {"items": {"age": {"ok": False}}}
        release = asyncio.Event()

        async def failed(item):
            await release.wait()
            return {"ok": False, "code": "RUNTIME_DOWNLOAD_FAILED"}

        w.provisioner.install = failed
        w.provisioner.repair = None
        assert w.provision_kick() == ["age"]
        pkg = {"sha256": "a" * 64}
        w.note_package({"package": pkg})
        assert w.upgrade_wait() == "onboarding"
        deadline = w.upgrade_onboarding_until
        release.set()
        await asyncio.gather(*w.provisioner.tasks.values())
        assert w.upgrade_idle()  # failure backoff itself holds nothing
        release.clear()
        assert w.provisioner.retry("age") and w.provision_kick() == ["age"]
        w.note_package({"package": pkg})
        assert not w.upgrade_idle() and w.upgrade_onboarding_until == deadline
        w.upgrade_onboarding_until -= runtime.UPGRADE_ONBOARDING_WAIT_SECONDS
        w.onboarding_busy = True
        assert w.upgrade_idle() and w.upgrade_wait() is None
        w.note_package({"package": {"sha256": "b" * 64}})
        assert w.upgrade_wait() == "onboarding" and w.upgrade_onboarding_until > deadline
        release.set()
        await asyncio.gather(*w.provisioner.tasks.values())
    asyncio.run(run())


def test_guard_holds_provisioning_during_cleanup_and_red_line(runtime, monkeypatch):
    async def run():
        w = runtime.Worker()
        w.guard_limits.enabled = True
        w.guard_pending = ["LOW_DISK"]
        monkeypatch.setenv("AGENT_RUNTIME_REPOS", "owner/repo")
        started = asyncio.Event()

        async def prewarm():
            started.set()

        monkeypatch.setattr(w, "prewarm", prewarm)
        task = asyncio.create_task(w.selfcheck_loop(prewarm_only=True))
        await asyncio.sleep(0.05)
        assert not started.is_set()
        w.guard_codes, w.guard_pending = w.guard_pending, []
        await asyncio.sleep(1.1)
        assert not started.is_set()
        w.guard_codes = []
        await asyncio.wait_for(task, 2)
        assert started.is_set() and not w.onboarding_busy
    asyncio.run(run())
