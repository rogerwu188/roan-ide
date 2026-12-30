f"""2026-12-23: {3:d}# stayed on an old version whose cleanup was broken, and the fix needed 1 GiB free to install.
Too little room now means: clean up at once, ask only for what the package takes, and say so when it still fails.
No service, real cleanup or real credentials."""
import asyncio
import io
import json
import tarfile
from types import SimpleNamespace

import pytest

from common import disk_goal
from server import app as server
from server import install_pkg
from worker import upgrade
from page_source import chinese

MiB = 1 << 20
PKG = {"build": "0.4.2+b", "sha256": "b" * 64, "size": 1 * MiB, "unpacked_size": 5 * MiB}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    for key, value in {"WORK_ROOT": tmp_path, "STATE_DIR": tmp_path / "state", "ENV_FILE": tmp_path / "none",
                       "WORKER_TOKEN": "dummy", "SERVER_URL": "http://127.0.0.1:9", "AUTO_UPGRADE": "1"}.items():
        monkeypatch.setenv("AGENT_RUNTIME_" + key, str(value))
    monkeypatch.delenv("AGENT_RUNTIME_UPGRADE_MIN_FREE_MB", raising=False)
    from worker import main as w
    monkeypatch.setattr(w, "available", lambda _: ["codex"])
    monkeypatch.setattr(w, "resolve_programs", lambda: {})
    monkeypatch.setattr(w.httpx, "AsyncClient", lambda **kw: None)
    monkeypatch.setattr(w.upgrade, "wanted", lambda pkg, enabled: pkg)
    return w


@pytest.fixture
def free(runtime, monkeypatch):
    mb = {"mb": 100}
    monkeypatch.setattr(runtime, "disk_free_mb", lambda root: mb["mb"])
    return mb


# ---- 2: how much room

def test_need_follows_package_size(runtime, monkeypatch):
    need = runtime.upgrade_min_free_mb
    assert need(PKG) == 200                                                         # small: 200 MiB
    assert need(PKG | {"size": 100 * MiB, "unpacked_size": 150 * MiB}) == 300       # 3 times the download
    assert need(PKG | {"size": 100 * MiB, "unpacked_size": 400 * MiB}) == 500       # download + unpacked
    assert need({"build": "x", "sha256": "b" * 64, "size": 100 * MiB}) == 300       # unpacked size not said
    for unknown in (None, {}, {"sha256": "b" * 64}, PKG | {"size": 0}, PKG | {"size": "9"}, PKG | {"size": True}):
        assert need(unknown) == 1024                                                # size unknown: the fixed floor
    monkeypatch.setenv("AGENT_RUNTIME_UPGRADE_MIN_FREE_MB", "300")
    assert need(PKG) == need(None) == 300


def test_the_room_3_had_is_enough_for_a_package_of_known_size(runtime, free):
    free["mb"] = 747                                                                # 0.73 GiB
    w = runtime.Worker()
    w.note_package({"package": PKG})
    assert w.upgrade_idle() and "upgrade_error" not in w.code_report() and not w.cleanup_requested.is_set()
    w.note_package({"package": {k: PKG[k] for k in ("build", "sha256")}})           # an older server: no size
    assert w.upgrade_hold() == "low_disk"


def test_install_disk_counts_when_the_size_is_known(runtime, monkeypatch):
    monkeypatch.setattr(runtime, "disk_free_mb", lambda root: 10 if root == upgrade.INSTALL_DIR else 5000)
    w = runtime.Worker()
    w.upgrade_to = PKG
    assert w.upgrade_disk_short() == {"need_mb": 200, "free_mb": 10}


def test_server_says_the_real_sizes(monkeypatch):
    info, pkg = server.package_info(), server.worker_package()
    with tarfile.open(fileobj=io.BytesIO(pkg["data"]), mode="r:gz") as tar:
        assert info["unpacked_size"] == sum(m.size for m in tar.getmembers())
    assert info["size"] == len(pkg["data"]) and pkg["sha256"] == install_pkg.build(server.CODE_ROOT)["sha256"]


# ---- 1: clean up at once, then look again

def test_no_room_cleans_at_once_and_then_upgrades(runtime, free, monkeypatch):
    """Even right after a sweep that left the disk below the red line, and with the cleanup paused for review."""
    async def run():
        w = runtime.Worker()
        w.cleanup_report, w.review_paused = {"below_red_line": True}, True
        w.last_cleanup_at = runtime.time.monotonic()
        swept, woken = [], asyncio.Event()

        async def sweep(**kw):
            swept.append(w.upgrade_sweep)
            assert w.upgrade_hold() == "cleaning"
            free["mb"] = 250
        w._cleanup_once = sweep
        w.stop_polling = woken.set
        loop = asyncio.create_task(w.cleanup_loop())                                # its own timer: 600 s
        try:
            await asyncio.sleep(0)
            w.note_package({"package": PKG})
            await asyncio.wait_for(woken.wait(), 2)                                 # serve() told to upgrade now
        finally:
            loop.cancel()
        assert swept == [True] and w.upgrade_idle() and not w.upgrade_sweep
    asyncio.run(run())


def test_one_cleanup_per_target_and_one_more_when_idle(runtime, free, monkeypatch):
    # task_done also checks the ordinary cleanup threshold. Keep the host's
    # free space out of this test of the separate upgrade request.
    gb = disk_goal.GB
    monkeypatch.setattr(runtime.shutil, "disk_usage", lambda p: SimpleNamespace(free=90 * gb, total=100 * gb, used=10 * gb))

    async def run():
        w = runtime.Worker()

        def asked():
            due, w.upgrade_cleanup_due = w.upgrade_cleanup_due, False
            assert w.cleanup_requested.is_set() == due
            w.cleanup_requested.clear()
            return due
        w.running["t"] = None
        w.note_package({"package": PKG})
        assert asked()                                                              # found while busy: at once
        w.note_package({"package": PKG})
        assert not asked()
        w.task_done("t")
        assert asked()                                                              # idle: the order's files may go now
        w.note_package({"package": PKG})
        w.running["t2"] = None
        w.task_done("t2")
        assert not asked()
        w.note_package({"package": PKG | {"sha256": "c" * 64}})
        assert asked()                                                              # the next version
        w.note_package({})
        assert not asked() and "upgrade_error" not in w.code_report()
    asyncio.run(run())


def test_a_running_cleanup_is_waited_for_first(runtime, free):
    async def run():
        w = runtime.Worker()
        async with w.cleanup_scope():
            w.note_package({"package": PKG})
            assert not w.upgrade_cleanup_due
        assert w.upgrade_cleanup_due                                                # it ended and there is still no room
    asyncio.run(run())


@pytest.mark.parametrize("for_upgrade,levels", [(True, [1, 2, 3]), (False, [1])])
def test_upgrade_sweep_goes_through_the_deep_level(runtime, free, monkeypatch, for_upgrade, levels):
    """The cleanup goal is measured on the system volume; a full work disk on another volume still gets every level."""
    gb = disk_goal.GB
    monkeypatch.setattr(runtime.shutil, "disk_usage", lambda p: SimpleNamespace(free=90 * gb, total=100 * gb, used=10 * gb))
    monkeypatch.setattr(runtime.homecache, "measure", lambda *a: None)
    w = runtime.Worker()
    w.upgrade_to = PKG

    async def regular(policy, home):
        return 0, []

    async def extended(policy, home):
        return []

    async def deep(policy, home, disk):
        return {"auto_freed": [], "needs_confirm": []}
    w.regular_sweep, w.extended_sweep, w.deep_sweep = regular, extended, deep
    asyncio.run(w.cleanup_once(for_upgrade=for_upgrade))
    assert [s["level"] for s in w.cleanup_report["stages"]] == levels


# ---- 4: still no room: said, with two numbers

def test_worker_reports_the_shortage(runtime, free):
    w = runtime.Worker()
    w.note_package({"package": PKG})
    error = {"code": "UPGRADE_DISK_SHORT", "need_mb": 200, "free_mb": 100}
    assert w.code_report()["upgrade_error"] == error and w.code_report()["upgrade_wait"] == "low_disk"
    w.running["t"] = None                                                           # busy does not hide it
    assert w.code_report()["upgrade_error"] == error and w.code_report()["upgrade_wait"] == "no_control"
    free["mb"] = 200
    assert "upgrade_error" not in w.code_report()


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin-ud")
    db = server.DB(str(tmp_path / "ud.db"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "SERVER_CODE", "b" * 40)
    db.run("INSERT INTO meta(key,value) VALUES(?,?)", server.SHARED_GRACE_KEY, server.now())
    register()
    yield db
    db.conn.close()


def register(**kw):
    asyncio.run(server.register(server.RegisterIn(name="w", host="h", adapters=["codex"], features=["idle_upgrade"], **kw), None))


def beat(**kw):
    asyncio.run(server.heartbeat(server.HeartbeatIn(worker_id="h:w", **{"code_sha": None, "upgrade_pending": True} | kw)))
    return server.op_workers()["workers"][0]                                        # GET /v1/workers and list_workers


def test_server_shows_the_shortage(hub):
    v = beat(upgrade_wait="low_disk", upgrade_error={"code": "UPGRADE_DISK_SHORT", "need_mb": 200, "free_mb": 100,
                                                     "path": "/Users/someone"})
    assert v["upgrade_error"] == {"code": "UPGRADE_DISK_SHORT", "need_mb": 200, "free_mb": 100,
                                  "label": "磁盘空间不足，无法升级（需要 200 MiB，现有 100 MiB）"}
    assert v["version_behind"] is True and v["code_behind"] is False and v["upgrade_wait"] == "low_disk"
    assert "/Users/someone" not in json.dumps(v)
    v = beat(upgrade_wait="low_disk")                                               # an older worker: no numbers
    assert v["upgrade_error"] == {"code": "UPGRADE_DISK_SHORT", "need_mb": None, "free_mb": None,
                                  "label": "磁盘空间不足，无法升级"}
    for bad in ("x", {"code": "<b>"}, {"code": ["UPGRADE_DISK_SHORT"]}, {}):
        assert beat(upgrade_error=bad)["upgrade_error"] is None
    assert beat(upgrade_error={"code": "UPGRADE_DISK_SHORT", "need_mb": -1, "free_mb": "/x"})["upgrade_error"]["free_mb"] is None
    gone = dict(upgrade_wait="rolled_back", upgrade_error={"code": "UPGRADE_ROLLED_BACK", "version": "0.5.52", "x": "/p"})
    v = beat(release_version="0.5.51", **gone)
    assert v["upgrade_error"] == {"code": "UPGRADE_ROLLED_BACK", "need_mb": None, "free_mb": None, "version": "0.5.52",
                                  "label": "新版本 0.5.52 启动失败，已回退至 0.5.51"}
    gone["upgrade_error"]["version"] = "<b>"
    assert beat(release_version="", **gone)["upgrade_error"]["label"] == "新版本启动失败，已回退至原版本"
    v = beat(upgrade_pending=False)
    assert v["upgrade_error"] is None and v["version_behind"] is False


def test_server_says_which_try_failed_and_why(hub):
    assert beat(upgrade_wait="handover_pending")["upgrade_wait_label"] == "准备升级"
    assert beat(upgrade_wait="handover_first")["upgrade_wait_label"] == "第 1 次升级尝试中"
    assert "运行中的任务会继续" in beat(upgrade_wait="generations_full")["upgrade_wait_label"]
    def label(**kw):
        return beat(upgrade_wait="handover", upgrade_error=dict(code="UPGRADE_CLEANUP_TIMEOUT", **kw))["upgrade_error"]["label"]
    why = "清理未在限时内停下，原版本继续接收任务"
    assert label() == why                                                           # an older worker
    assert label(attempt=3) == f"第 3 次升级尝试失败，稍后重试：{why}"
    assert label(attempt=3, trying=True) == f"第 4 次升级尝试中，上次失败：{why}"
    for bad in (0, -1, "3", True, 1 << 40):
        assert label(attempt=bad, trying=True) == why
    html = (server.CODE_ROOT / "server/static/admin.html").read_text()
    assert "UPGRADE_CLEANUP_TIMEOUT" in html and "upgradeReason(w)" in html


# ---- 5: behind for more than 2 hours and idle: a hint, nothing else

def test_behind_hint(hub):
    v = beat()
    assert v["behind_since"] and v["behind_hint"] is None                           # just now
    old = server.now(-2 * 3600 - 60)
    hub.run("UPDATE workers SET behind_since=?", old)
    v = beat()
    assert v["behind_since"] == old and v["behind_hint"] == server.BEHIND_HINT and v["status"] == "online"
    register()                                                                      # a restart does not reset the clock
    assert beat()["behind_since"] == old
    hub.run("""INSERT INTO tasks(id,worker_id,adapter,prompt,status,created_at) VALUES('t','h:w','codex','x','running',?)""",
            server.now())
    assert beat()["behind_hint"] is None                                            # busy
    hub.run("DELETE FROM tasks")
    v = beat(upgrade_pending=False)
    assert v["behind_since"] is None and v["behind_hint"] is None                   # up to date again
    assert beat(code_sha="a" * 40, upgrade_pending=None)["behind_since"]            # a git checkout: by its commit
    assert beat(code_sha="b" * 40, upgrade_pending=False)["behind_since"] is None


def test_card_shows_both_without_opening():
    html = chinese((server.CODE_ROOT / "server/static/admin.html").read_text())
    closed = html[html.index("function terminalStatus("):html.index("function poolColumn(")]      # the line on a closed card
    assert 'x.upgrade_error?.code === "UPGRADE_DISK_SHORT"' in closed and "磁盘空间不足" in closed
    assert "x.upgrade_error ||" in closed and "升级失败，当前使用旧版本" in closed
    assert "upgradeFailure(attempt)" in closed and "upgradeWait(first)" in closed
    details = html[html.index("function workerSettings("):html.index("onboardBlock(w) : null")]
    assert "upgradeFailure(w)" in details and "w.version_gap" in details and "w.behind_hint" in details


@pytest.mark.parametrize("code", ["UPGRADE_START_FAILED", "UPGRADE_SWITCH_TIMEOUT", "UPGRADE_HEARTBEAT_FAILED",
                                  "UPGRADE_CLEANUP_TIMEOUT", "UPGRADE_PREFLIGHT_FAILED"])
def test_handover_error_whitelist_and_same_station_accounting(hub, monkeypatch, code):
    monkeypatch.setenv("AGENT_RUNTIME_MEM_PER_ORDER_MB", "1536")
    before = hub.one("SELECT wnum FROM worker_meta WHERE worker_id='h:w'")
    now = server.now()
    for i in range(3):
        hub.run("""INSERT INTO tasks(id,worker_id,adapter,prompt,status,resource_class,leased_at,created_at)
                   VALUES(?,'h:w','codex','x','running','heavy',?,?)""", f"t{i}", now, now)
    register()  # the new process registers in place with active leases
    assert hub.one("SELECT wnum FROM worker_meta WHERE worker_id='h:w'") == before
    assert len(hub.all("SELECT * FROM workers WHERE host='h'")) == 1
    v = beat(upgrade_wait="handover_failed", upgrade_error=dict(code=code, path="/private", need_mb=1),
             machine=dict(os="macos", mem_avail_mb=4700, mem_total_mb=8192))
    assert v["upgrade_error"]["code"] == code and v["upgrade_error"]["need_mb"] is None
    assert "/private" not in json.dumps(v["upgrade_error"])
    assert server.worker_load("h:w") == server.host_heavy_running("h", fresh=True) == 3
    assert server.host_mem_room("h", fresh=True)["mem_young_mb"] == 3 * 1536
    assert not server.mem_ok(dict(host="h"), fresh=True)
    assert beat(upgrade_pending=False)["upgrade_error"] is None
