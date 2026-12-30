"""Real ar.py, workers and CLI processes against a loopback-only lease protocol fixture."""
import asyncio
import json
import os
import plistlib
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from server import install_pkg
from worker import upgrade
from worker.supervisor import FAILED, SWITCH_TIMEOUT, UNHEALTHY

ROOT = Path(__file__).resolve().parents[1]
IDS = [f"t_{i:016x}" for i in range(1, 8)]
# A task writes its parent PID before and after the switch. Files release
# agents individually so that assertions never depend on their relative speed.
AGENT = r'''
import os, sys, json, time
from pathlib import Path
p = sys.stdin.read()
flags = Path(os.environ["FIXTURE_FLAGS"])
name = next((x for x in p.splitlines() if x.startswith("t_")), "append")
if name != "append":
    (flags / f".{name}").write_text(json.dumps([os.getpid(), os.getppid(), os.getcwd(), sys.argv]))
    (flags / f".{name}").replace(flags / name)      # never seen half written
    frame = Path(os.environ["AR_RENDER_DIR"]) / "still-running"
    frame.write_text(name)
    until = time.monotonic() + 200
    while not (flags / ("finish-" + name)).exists() and time.monotonic() < until:
        time.sleep(.05)
    assert frame.read_text() == name
    result = str(os.getppid())
else:
    result = json.dumps(dict(id="extra", state="done", reply="appended"))
print(json.dumps(dict(type="result", session_id="thread-1234", subtype="success",
                      is_error=False, result=result)), flush=True)
'''

# Keep the real self-check loop, installer, threads and state files. Only the
# blocking probes are synthetic. Both generations use the same release gate.
ONBOARDING = '''
def probe_fixture(step):
    flags = Path(os.environ["FIXTURE_FLAGS"])
    (flags / f"{step}-{os.getpid()}").touch()
    if step == os.environ["FIXTURE_BLOCK"]:
        deadline = time.monotonic() + 40
        while not (flags / "resume").exists() and time.monotonic() < deadline:
            time.sleep(.05)
    return {"ok": True}

def check_fixture(*args):
    probe_fixture("check")
    return {"age": {"ok": os.environ["FIXTURE_BLOCK"] != "install"}}

selfcheck.run = check_fixture
selfcheck.run_item = lambda *args: probe_fixture("install")
'''

# A sweep that lasts until released, like the 419 s one of 示例工位 during 0.5.28. Every process logs its own.
SWEEP = '''
async def sweep_fixture(self, policy):
    # The isolated cleaner has a filtered environment. Record the worker
    # generation that owns it, not the transient PID of each new cleaner.
    flags = self.work_root.parent / "flags"
    owner = os.getppid() if self.http is None else os.getpid()
    def note(step):
        with (flags / "sweeps").open("a") as f:
            f.write(f"{owner} {step} {self.cleanup_running}\\n")
    note("start")
    try:
        deadline = time.monotonic() + 60
        while not (flags / "resume").exists() and time.monotonic() < deadline:
            await asyncio.sleep(.05)
    finally:
        note("end")

Worker.sweep = sweep_fixture
if "cleaner" in globals():   # it runs in a process of its own, which sees only what is named
    cleaner.KEEP_ENV.add("FIXTURE_FLAGS")
    async def submit_fixture(worker, submit=cleaner.run_round, **kw):
        (worker.work_root.parent / "flags" / f"submitted-{os.getpid()}").touch()
        return await submit(worker, **kw)
    cleaner.run_round = submit_fixture
'''
SWITCH_LIMIT = 12
# supervisor.py and handover.py as released before UPGRADE_SWITCH_TIMEOUT. The launcher is never reloaded by
# a parallel upgrade, so both mixtures exist in production.
RELEASED = ROOT / "tests/fixtures/handover_0529"


def runtime(path, version):
    path.mkdir()
    for part in upgrade.PARTS:
        src, dst = ROOT / part, path / part
        dst.parent.mkdir(exist_ok=True, parents=True)
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copyfile(src, dst)
    # Speed up timers, identify the actual poller, and confine scratch and
    # sweeps to this fixture. Guard stale-render cleanup is intentionally real.
    main = path / "worker/main.py"
    main.write_text(main.read_text().replace('self.headers = {', 'self.headers = {"X-Test-Pid": str(os.getpid()), ') +
                    f'''
HEARTBEAT_SECONDS = .4
RENEW_SECONDS = .35
tmp_expire.FALLBACK_BASE = os.environ["TMPDIR"]
tmp_expire.bases = lambda *a: []
Worker.space_check = lambda *a, **kw: None
Worker.check_disk = lambda *a: None
resguard.read = lambda *a: dict(disk_free_mb=100000)
# release {version}
''')
    return path


def commit(path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(path), *args], timeout=10, text=True).strip()
    git("init", "-q")
    git("add", *upgrade.GIT_PARTS)
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
    return git("rev-parse", "HEAD")


class Service:
    """Deliberately does not enforce a slot limit, to catch overbooking in the workers."""
    def __init__(self, root, kind):
        self.root, self.kind = root, kind
        self.base = runtime(root / "install", 1)
        self.new = runtime(root / "release", 2)
        self.work = root / "jobs"
        self.work.mkdir()
        self.flags = root / "flags"
        self.flags.mkdir()
        self.log = root / "log"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_RUNTIME_")}
        self.env.update(HOME=str(root), FIXTURE_FLAGS=str(self.flags), TMPDIR=str(root), NO_PROXY="127.0.0.1")
        if kind in ("check", "install"):
            self.env["FIXTURE_BLOCK"] = kind
            for path in (self.base, self.new):
                with (path / "worker/main.py").open("a") as f:
                    f.write(ONBOARDING)
        if kind == "admission":
            # Only the kernel counters are synthetic. Both generations use the
            # same service environment and independently read the same budget.
            for path in (self.base, self.new):
                with (path / "worker/main.py").open("a") as f:
                    f.write('''
def fixture_available_mb(self):
    flags = Path(os.environ["FIXTURE_FLAGS"])
    if (flags / "recovered").exists():
        return 768
    if (flags / "partial").exists():
        return 600
    return 511 if (flags / "low").exists() else 1024

mempressure.CgroupMemory.available_mb = fixture_available_mb
''')
        self.cleanup_on_candidate = False
        if kind.startswith("sweep"):
            for path in (self.base, self.new):
                with (path / "worker/main.py").open("a") as f:
                    f.write(SWEEP)
        self.p = None
        self.queue = [dict(id=i, attempt=2, leased_at="original", adapter="claude_code", prompt=i)
                      for i in IDS[:3]]
        self.queue[0].update(task_append_v1=True, session_key="bound", wb_output_isolation="scope")
        self.reg, self.beats, self.polls, self.done, self.renews, self.appends = [], [], [], [], [], []
        self.leases = {}
        self.live = set()
        self.maximum = self.offline = 0
        self.broken = self.told = None
        self.break_new = False   # the new worker's heartbeats fail once it is the owner
        self.pkg = self.code = None
        self.version = 19
        self.lock = threading.Lock()
        if kind == "git":
            commit(self.base)
            subprocess.run(["git", "-C", self.base, "remote", "add", "origin", self.new], check=True, timeout=5)
        else:
            (self.base / ".package").write_text("v1 " + "a" * 64)
        if kind.endswith(("old-launcher", "old-worker")):
            # The entry installation stays as it was; the live worker runs from an isolated runtime.
            name = "r-" + "0" * 32
            live = upgrade.runtime_path(self.base, name)
            shutil.copytree(self.base, live, ignore=shutil.ignore_patterns(upgrade.RUNTIME_DIR))
            upgrade.select(self.base, name)
            if kind.endswith("old-launcher"):
                # Don't occupy the upgrade task with an entry trial while the first simulated
                # lease is in flight. Once that order starts, normal idle checks govern renewal.
                with (live / "worker/main.py").open("a") as f:
                    f.write(f"""
def due_after_first_lease(self, due=Worker.launcher_due):
    return due(self) and (Path(os.environ["FIXTURE_FLAGS"]) / {IDS[0]!r}).exists()

Worker.launcher_due = due_after_first_lease
""")
                shutil.copyfile(RELEASED / "supervisor.py", self.base / "worker/supervisor.py")
            else:
                shutil.copyfile(RELEASED / "handover.py", live / "worker/handover.py")
                with (live / "worker/main.py").open("a") as f:      # nor did it hold cleanups back for an upgrade
                    f.write("\nWorker.upgrade_first = lambda self: False\n")
        if kind.startswith("sweep"):
            launcher = self.base / "worker/supervisor.py"
            launcher.write_text(launcher.read_text().replace("START_TIMEOUT = 90", f"START_TIMEOUT = {SWITCH_LIMIT}"))
        if kind == "beats":
            launcher = self.base / "worker/supervisor.py"
            launcher.write_text(launcher.read_text().replace("BEAT_TIMEOUT = 90", "BEAT_TIMEOUT = 5"))
        self.bin = root / "claude"
        self.bin.write_text(f"#!{sys.executable}\n" + AGENT)
        self.bin.chmod(0o700)

    def publish(self):
        self.version += 1
        if self.kind == "git":
            self.code = commit(self.new)
        else:
            self.pkg = install_pkg.build(self.new)

    def publish_to(self, pid):
        """Publish, and return once this worker has been told (its next heartbeat is answered even while broken)."""
        self.told = pid
        self.publish()
        self.wait(lambda: self.told is None)

    def request(self, path, pid, body):
        with self.lock:
            if path in ("/w/register", "/w/heartbeat"):
                if path == "/w/register":
                    self.reg.append((pid, body))
                else:
                    self.beats.append((pid, body))
                    if self.break_new and pid != self.reg[0][0] and "code_generation" in body:
                        self.broken = pid
                    if self.told == pid and self.pkg:
                        self.told = None
                    elif self.broken in (pid, "all"):
                        return 503, {}
                pkg = {k: v for k, v in self.pkg.items() if k not in ("data", "files")} if self.pkg else None
                due = {}
                if self.cleanup_on_candidate and any(p != self.reg[0][0] for p, _ in self.reg):
                    due = dict(cleanup_now=True, cleanup_id="during-handover")
                return 200, dict(ok=True, worker_id="same:station", machine_num=3, slot_total=4, package=pkg, **due,
                                 release_version=f"0.5.{self.version}", code=self.code)
            if path == "/w/lease":
                self.polls.append((pid, body["worker_id"]))
                task = self.queue.pop(0) if self.queue else None
                if task:
                    self.leases.setdefault(task["id"], []).append(pid)
                    self.live.add(task["id"])
                    self.maximum = max(self.maximum, len(self.live))
                return 200, {"task": task}
            if path == "/w/offline":
                self.offline += 1
            tid = path.split("/")[-2]
            if path.endswith("/renew"):
                self.renews.append((tid, pid, body))
            if path.endswith("/complete"):
                self.done.append((tid, pid, body))
                self.live.discard(tid)
            if path.endswith("/append"):
                if body["action"] == "reply":
                    self.appends.append((tid, pid, body))
                elif not self.appends:
                    return 200, {"open": True, "items": [dict(id="extra", prompt="follow up")]}
                return 200, {"open": False, "items": [], "ok": True}
            return 200, {"ok": True}

    def health(self, headers):
        return 200, b'{"ok": true}'

    def gate(self, path, pid):
        """Called before a request is looked at; may hold it."""

    def serve(self):
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/healthz":
                    return self.reply(*site.health(self.headers))
                assert self.path == "/install/worker.tar.gz"
                self.reply(200, site.pkg["data"])

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/w/lease":
                    time.sleep(.08)
                    # Like the real server: a poll that was cut short takes no order from the queue.
                    if select.select([self.connection], [], [], 0)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                        self.close_connection = True
                        return
                pid = int(self.headers["X-Test-Pid"])
                site.gate(self.path, pid)
                status, data = site.request(self.path, pid, body)
                if self.path == "/w/register" and site.cleanup_on_candidate and pid != site.reg[0][0]:
                    time.sleep(2)   # still starting: the old worker hears of the cleanup meanwhile
                self.reply(status, json.dumps(data).encode())

            def reply(self, status, data):
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.env.update({"AGENT_RUNTIME_" + k: str(v) for k, v in dict(
            SERVER_URL=f"http://127.0.0.1:{self.http.server_port}", ENV_FILE=self.root / "none",
            WORKER_NAME="station", WORKER_TOKEN="local-only", WORK_ROOT=self.work,
            ADAPTERS="claude_code", CLAUDE_BIN=self.bin, AUTO_UPGRADE=1, PROBE_SECONDS=0,
            SELFCHECK=int("FIXTURE_BLOCK" in self.env), REPOS="", USAGE_BACKFILL=0,
            OPENAI_ENTRY=0, UPGRADE_MIN_FREE_MB=0).items()})

    def start(self):
        argv = [sys.executable, str(self.base / "ar.py"), "worker"]
        template = (self.base / "deploy/install-worker.sh").read_text()
        if self.kind == "package":
            # Simulate launchd's ProgramArguments and KeepAlive restart using
            # the installer template. Never install or unload a real service.
            start = template.index('<?xml version="1.0"')
            xml = template[start:template.index("</plist>", start) + len("</plist>")]
            plist = plistlib.loads(xml.replace("$INSTALL_DIR", str(self.base)).encode())
            assert plist["KeepAlive"] and plist["RunAtLoad"]
            argv = plist["ProgramArguments"]
            assert argv[0] == "$VENV/bin/python" and plist["WorkingDirectory"] == str(self.base)
            argv[0] = sys.executable
        elif self.kind in ("systemd", "admission"):
            section = template.split("[Service]", 1)[1].split("[Install]", 1)[0]
            unit = dict(line.split("=", 1) for line in section.splitlines() if "=" in line)
            assert unit["Restart"] == "always" and unit["KillMode"] == "mixed"
            assert unit["WorkingDirectory"] == "$INSTALL_DIR"
            argv = unit["ExecStart"].split()
            assert argv[0] == "$VENV/bin/python"
            argv = [sys.executable, *(a.replace("$INSTALL_DIR", str(self.base)) for a in argv[1:])]
            if self.kind == "admission":
                env_file = self.root / "worker.env"
                env_file.write_text("AGENT_RUNTIME_MAX_CONCURRENCY=4\nAGENT_RUNTIME_SLOT_CAP=9\n")
                self.env["AGENT_RUNTIME_ENV_FILE"] = str(env_file)
                self.env["AGENT_RUNTIME_SLOT_CAP"] = "2"  # retained by an upgraded service
                example = ROOT / "deploy/systemd/80-admission.conf.example"
                for line in example.read_text().splitlines():
                    if line.startswith(("#", "[")) or not line:
                        continue
                    directive, key, value = line.split("=", 2)
                    assert directive == "Environment"  # no alternate ExecStart
                    self.env[key] = value
        with self.log.open("a") as f:
            self.p = subprocess.Popen(argv, cwd=self.base, env=self.env, stdout=f, stderr=f)

    def wait(self, check, seconds=20):
        until = time.monotonic() + seconds
        while self.p.poll() is None and time.monotonic() < until:
            if check():
                return
            time.sleep(.05)
        pytest.fail(f"service {self.p.poll()}\n{self.log.read_text()[-3000:]}")

    def info(self, i):
        return json.loads((self.flags / IDS[i]).read_text())

    def finish(self, *indexes):
        for i in indexes:
            (self.flags / ("finish-" + IDS[i])).touch()

    def sweeps(self):
        path = self.flags / "sweeps"
        return [(int(pid), step, rid) for pid, step, rid in
                (line.split() for line in path.read_text().splitlines())] if path.exists() else []

    def expect_cleanup(self, owner):
        # The worker must submit promptly. Importing the isolated cleaner on a busy
        # machine has its own cost; still verify the real sweep and its request id.
        self.wait(lambda: (self.flags / f"submitted-{owner}").exists(), 10)
        self.wait(lambda: self.sweeps(), 45)
        assert self.sweeps()[0] == (owner, "start", "during-handover")

    def errors(self, pid):
        return {b["upgrade_error"]["code"] for p, b in self.beats if p == pid and "upgrade_error" in b}

    def add(self, i, **fields):
        self.queue.append(dict(id=IDS[i], attempt=2, leased_at="original", prompt=IDS[i],
                               adapter="claude_code", **fields))

    def stop(self):
        if self.p and self.p.poll() is None:
            self.p.terminate()
            self.p.wait(timeout=25)


@pytest.fixture
def site(tmp_path, request):
    site = Service(tmp_path.resolve(), getattr(request, "param", "package"))
    site.serve()
    try:
        site.start()
        site.wait(lambda: all((site.flags / t).exists() for t in IDS[:3]), 60)
        yield site
    finally:
        (site.flags / "resume").touch()
        site.finish(*range(len(IDS)))
        site.stop()
        site.http.shutdown()
        site.http.server_close()


@pytest.mark.parametrize("site", ["package", "systemd", "git"], indirect=True)
def test_parallel_upgrade_real_workers(site):
    old = site.reg[0][0]
    initial = [site.info(i) for i in range(3)]
    stale = site.work / f"t_{1:016x}" / ".ar-render"
    stale.mkdir(parents=True)
    (stale / "file").write_text("stale")
    site.publish()
    site.wait(lambda: any(pid != old for pid, _ in site.polls))
    new = site.reg[-1][0]
    assert new != old and site.p.poll() is None
    assert not stale.exists()  # real startup guard ran, but left all three agents and their frames alone
    for pid, parent, cwd, _ in initial:
        assert parent == old and (Path(cwd) / ".ar-render/still-running").exists()
        os.kill(pid, 0)
    site.renews.clear()
    site.add(3)
    site.add(4, session_key="bound", native_session_id="thread-1234", wb_output_isolation="scope",
             wb_previous=IDS[0])
    site.wait(lambda: (site.flags / IDS[3]).exists())
    site.wait(lambda: {t for t, pid, body in site.renews if pid == old and body["attempt"] == 2} >= set(IDS[:3]))
    assert site.info(3)[1] == new and IDS[4] not in site.leases
    site.wait(lambda: any(b.get("lease_state", {}).get("running") == 4 for p, b in site.beats if p == new))
    # A continuation of the session on the new worker must use the same cwd and owner record.
    prior = Path(initial[0][2]) / "outputs"
    prior.mkdir(exist_ok=True)
    site.finish(0)
    site.wait(lambda: (site.flags / IDS[4]).exists())
    assert site.info(4)[1:3] == [new, initial[0][2]] and "--resume" in site.info(4)[3]
    assert list(prior.parent.glob(".prior-*/outputs"))
    assert site.appends[0][:2] == (IDS[0], old) and site.appends[0][2]["state"] == "done"
    site.finish(1, 2)
    site.wait(lambda: "handover: leaving without offline" in site.log.read_text())
    assert not site.offline and site.p.poll() is None
    site.finish(3, 4)
    site.wait(lambda: len(site.done) == 5)
    assert site.maximum == 4 and {wid for _, wid in site.polls} == {"same:station"}
    assert site.leases == {t: [old if i < 3 else new] for i, t in enumerate(IDS[:5])}
    for tid, pid, body in site.done:
        assert body["attempt"] == 2 and body["leased_at"] == "original" and body["status"] == "succeeded"
        assert body["worker_id"] == "same:station" and body["result"]["final_text"] == str(pid)
        assert site.leases[tid] == [pid]
    assert (site.base / "worker/main.py").read_text().endswith("# release 1\n")
    site.stop()
    old_regs = len(site.reg)
    site.start()
    site.wait(lambda: len(site.reg) > old_regs)
    assert site.reg[-1][1]["release_version"] == "0.5.20"
    assert site.reg[-1][1]["code_sha"] == site.code


@pytest.mark.skipif(sys.platform != "linux", reason="Linux service cgroup")
@pytest.mark.parametrize("site", ["admission"], indirect=True)
def test_systemd_admission_survives_busy_upgrade(site):
    old = site.reg[0][0]
    assert site.p.pid != old and site.reg[0][1]["max_concurrency"] == 4
    assert site.reg[0][1]["slot_cap_hint"] == 2
    assert site.info(0)[1] == site.info(1)[1] == site.info(2)[1] == old
    (site.flags / "low").touch()
    site.wait(lambda: "admission paused=True group_available_mb=511" in site.log.read_text())
    (site.flags / "partial").touch()
    site.publish()
    site.wait(lambda: any(p != old and b.get("lease_state", {}).get("running") == 3 for p, b in site.beats))
    new, registration = site.reg[-1]
    assert new != old and registration["max_concurrency"] == 4
    assert site.log.read_text().count("cgroup_pause_mb=512 cgroup_resume_mb=768 guard_seconds=3") == 2
    assert not any(b.get("upgrade_wait") == "no_control" for _, b in site.beats)

    # Two slots are free, but a handover in the hysteresis band must not unpause.
    site.add(3)
    site.finish(1)
    site.wait(lambda: sum(p == new and b.get("lease_state", {}).get("running") == 2
                          for p, b in site.beats) >= 2)
    assert IDS[3] not in site.leases and not any(p == new for p, _ in site.polls)
    (site.flags / "recovered").touch()
    site.add(4)
    site.wait(lambda: (site.flags / IDS[3]).exists() and (site.flags / IDS[4]).exists())
    assert site.info(3)[1] == site.info(4)[1] == new
    assert any(t == IDS[0] and p == old for t, p, _ in site.renews)
    site.finish(0, 2, 3, 4)
    site.wait(lambda: len(site.done) == 5 and "handover: leaving without offline" in site.log.read_text())
    assert site.maximum == 4 and not site.offline
    assert all(b["lease_state"]["limit"] == 4 for _, b in site.beats if "lease_state" in b)
    assert all(b["status"] == "succeeded" and b["result"]["final_text"] == str(p) for _, p, b in site.done)


@pytest.mark.parametrize("site", ["check", "install"], indirect=True)
def test_handover_during_onboarding(site):
    old = site.reg[0][0]
    site.wait(lambda: (site.flags / f"{site.kind}-{old}").exists())
    if site.kind == "install":
        # Even with *only* a background installer, don't swap its runtime in place.
        site.finish(0, 1, 2)
        site.wait(lambda: len(site.done) == 3 and any(p == old and b.get("lease_state", {}).get("running") == 0
                                                      for p, b in site.beats))
    site.publish()
    site.wait(lambda: any(pid != old for pid, _ in site.polls))
    new = site.reg[-1][0]
    site.add(3)
    site.wait(lambda: (site.flags / IDS[3]).exists())
    assert site.info(3)[1] == new and not site.offline
    assert not (site.flags / f"check-{new}").exists()  # no competing state writer
    if site.kind == "check":
        site.renews.clear()
        site.wait(lambda: {tid for tid, pid, _ in site.renews if pid == old} == set(IDS[:3]))
    (site.flags / "resume").touch()
    site.wait(lambda: (site.flags / f"check-{new}").exists())
    site.finish(0, 1, 2, 3)
    site.wait(lambda: len(site.done) == 4)
    assert all(pid == (new if tid == IDS[3] else old) and body["status"] == "succeeded"
               for tid, pid, body in site.done)
    assert not site.offline


@pytest.mark.parametrize("site, failure", [("package", "start"), ("beats", "heartbeat")], indirect=["site"])
def test_rollback_real_worker(site, failure):
    old = site.reg[0][0]
    if failure == "start":
        # Valid import, actual process dies before registration.
        (site.new / "ar.py").write_text("raise SystemExit(17)\n")
    else:   # it was ready, and never beats as the owner: only then does the old one take over again
        site.break_new = True
    site.publish()
    if failure == "heartbeat":
        site.wait(lambda: any(pid != old for pid, _ in site.polls))
        new = site.reg[-1][0]
        site.wait(lambda: site.broken == new)
        site.add(3)
        site.wait(lambda: (site.flags / IDS[3]).exists())
    code = FAILED if failure == "start" else UNHEALTHY
    site.wait(lambda: any(pid == old and b.get("upgrade_error", {}).get("code") == code for pid, b in site.beats))
    if failure == "heartbeat":
        assert site.info(3)[1] == new
        site.finish(3)
    site.add(4)
    site.wait(lambda: (site.flags / IDS[4]).exists())
    assert site.info(4)[1] == old and not upgrade.selected(site.base)
    assert not site.offline and site.maximum == 4
    site.finish(0, 1, 2, 4)
    site.wait(lambda: len(site.done) == (4 if failure == "start" else 5))
    assert all(b["status"] == "succeeded" and b["attempt"] == 2 for _, _, b in site.done)
    assert site.log.read_text().count("parallel upgrade failed:") == 1


@pytest.mark.parametrize("when", ["before the switch", "after the switch"])
@pytest.mark.parametrize("site", ["beats"], indirect=True)
def test_server_restarting_during_the_switch_is_not_a_failure(site, when):
    f"""12-24: {4:d}# went back to its old version because the server answered 502 for ten seconds of its own release."""
    old = site.reg[0][0]
    if when == "before the switch":
        site.broken = "all"
    site.publish_to(old)
    if when == "after the switch":
        site.wait(lambda: any(pid != old for pid, _ in site.polls))
        site.broken = "all"
    site.wait(lambda: len(site.reg) > 1)
    seen = len(site.beats)
    site.wait(lambda: len([1 for pid, _ in site.beats[seen:] if pid != old]) >= 2)
    site.broken = None
    site.wait(lambda: any(pid != old for pid, _ in site.polls))
    new = site.reg[-1][0]
    count = len(site.beats)
    site.wait(lambda: len([1 for pid, _ in site.beats[count:] if pid == new]) >= 3)
    site.add(3)
    site.wait(lambda: (site.flags / IDS[3]).exists())
    assert site.info(3)[1] == new and upgrade.selected(site.base) and not site.errors(old)
    assert "parallel upgrade failed" not in site.log.read_text()
    site.finish(0, 1, 2, 3)
    site.wait(lambda: len(site.done) == 4)
    assert all(b["status"] == "succeeded" for _, _, b in site.done) and not site.offline


@pytest.mark.parametrize("site", ["package", "git"], indirect=True)
def test_newer_release_does_not_wait_for_the_previous_one(site):
    """Each release is taken while the earlier workers still run their orders; one that came during a handover
    is not lost, and a replaced runtime goes once nothing runs from it."""
    old = site.reg[0][0]
    site.publish()
    site.wait(lambda: any(pid != old for pid, _ in site.polls))
    middle = site.reg[1][0]
    first_runtime = upgrade.selected(site.base)
    site.add(3)
    site.wait(lambda: (site.flags / IDS[3]).exists())
    for v in (3, 4):
        (site.new / "common/build_marker.py").write_text(f"VERSION = {v}\n")
        site.publish()

    def newest():
        current = upgrade.runtime_path(site.base, upgrade.selected(site.base))
        marker = current / "common/build_marker.py"
        return (marker.exists() and marker.read_text() == "VERSION = 4\n"
                and any(pid == site.reg[-1][0] and "lease_state" in b for pid, b in site.beats))
    site.wait(newest, 60)
    last = site.reg[-1][0]
    assert last not in (old, middle) and site.reg[-1][1]["release_version"] == "0.5.22"
    assert not site.done and not site.offline and upgrade.runtime_path(site.base, first_runtime).exists()
    site.finish(0, 1, 2)
    site.add(4)
    site.wait(lambda: (site.flags / IDS[4]).exists())
    assert site.info(4)[1] == site.reg[-1][0] == last
    site.finish(3, 4)
    site.wait(lambda: len(site.done) == 5)
    site.wait(lambda: not upgrade.runtime_path(site.base, first_runtime).exists())
    assert site.maximum == 4 and all(b["status"] == "succeeded" for _, _, b in site.done)
    assert {t: p for t, p, _ in site.done} == dict.fromkeys(IDS[:3], old) | {IDS[3]: middle, IDS[4]: last}


def test_waiting_for_previous_turn_renews_despite_other_snapshots(monkeypatch):
    from worker import handover
    monkeypatch.setattr(handover, "DIRECTORY_RENEW_SECONDS", .04)

    async def run():
        owner = dict(worker_id="w", attempt=2, leased_at="original")
        calls = []

        async def renew(tid, lease):
            calls.append((tid, lease))
            return 409  # the task was fenced before the previous owner finished

        worker = SimpleNamespace(renew_once=renew, busy_dirs=set())
        ctl = handover.Control(worker, None, None, dict(base=".", python="", worker_id="", target=""))
        task = dict(id="next", session_key="same")
        ctl.reserve(task, None)
        shared = ctl.reservations["next"] - {"next"}
        ctl.peer(dict(dirs=shared))
        waiting = asyncio.create_task(ctl.wait_for_directory(task, owner))
        for i in range(50):
            await asyncio.sleep(.005)
            if waiting.done():
                break
            ctl.peer(dict(dirs=shared | {str(i)}))
            ctl.changed.set()
        ctl.peer({})
        ctl.changed.set()
        assert not await waiting
        assert calls == [("next", owner)]
        assert shared <= worker.busy_dirs
        ctl.release("next")
        assert not worker.busy_dirs

    asyncio.run(run())


def test_other_journal_protects_shared_memory_without_reaping(tmp_path):
    from worker.resguard import Tracker
    shm, proc = tmp_path / "shm", tmp_path / "proc"
    shm.mkdir()
    proc.mkdir()
    old = Tracker(tmp_path / "original", shm, proc)
    new = Tracker(tmp_path / "candidate", shm, proc)
    new.peer_path = old.path
    old.start("old")
    new.start("new")
    shared = shm / "both"
    shared.touch()
    old.tasks["old"]["shm"] = new.tasks["new"]["shm"] = [shared.name]
    old.save()
    before = old.path.read_bytes()
    assert new._clear_shm("new", set()) == (0, 1)
    assert shared in new.active_shm() and shared.exists()
    assert "old" not in new.tasks and old.path.read_bytes() == before
    old.tasks["old"]["ended"] = time.time()
    old.save()
    assert new._clear_shm("new", set()) == (1, 0)
    assert not shared.exists()


def test_staging_failure_preserves_entrypoint(tmp_path):
    base = tmp_path.resolve()
    marker = base / "ar.py"
    marker.write_text("old")
    with pytest.raises(ValueError, match="sha256"):
        upgrade.stage(base, "b" * 64, None, {"sha256": "b" * 64}, b"damaged", source=base)
    assert marker.read_text() == "old"
    assert upgrade.selected(base) == ""
    assert not list((base / upgrade.RUNTIME_DIR).iterdir())
    with pytest.raises(ValueError):
        upgrade.runtime_path(base, "../bad")


def test_mirror_writers_and_cleanup_exclude_other_generation(tmp_path, monkeypatch):
    from worker import prep
    gate = tmp_path / "writers"
    monkeypatch.setattr(prep, "writer_gate", gate)
    probe = """
from pathlib import Path
from worker import prep
import sys
prep.writer_gate = Path(sys.argv[1])
try:
    with prep.mirror_file_lock(prep.writer_gate.with_name('other.git')):
        print('free')
except BlockingIOError:
    print('held')
"""

    def another_worker():
        return subprocess.check_output([sys.executable, "-c", probe, str(gate)], cwd=ROOT,
                                       timeout=10, text=True).strip()

    with prep.mirror_file_lock(tmp_path / "repo.git", prep.Ctx()):
        with prep.mirror_file_lock(tmp_path / "nested.git", prep.Ctx()):
            assert another_worker() == "held"
        assert another_worker() == "held"
    assert another_worker() == "free"


@pytest.mark.parametrize("site", ["sweep", "sweep-old-launcher"], indirect=True)
def test_cleanup_due_while_candidate_starts_waits_for_the_switch(site):
    f"""{2:d}#, 0.5.28: a sweep began while the candidate was starting and kept the poll right past the limit."""
    old = site.reg[0][0]
    site.cleanup_on_candidate = True
    site.publish()
    site.wait(lambda: any(pid != old for pid, _ in site.polls), SWITCH_LIMIT + 25)
    new = site.reg[-1][0]
    # The request was not lost: the new poller does it at once, and the old one never does.
    site.expect_cleanup(new)
    assert not site.errors(old) and not site.offline
    (site.flags / "resume").touch()
    site.finish(0, 1, 2)
    site.wait(lambda: len(site.done) == 3)
    assert {pid for pid, *_ in site.sweeps()} == {new}
    assert {t: p for t, p, _ in site.done} == dict.fromkeys(IDS[:3], old) and set(site.leases) == set(IDS[:3])


@pytest.mark.parametrize("site", ["sweep"], indirect=True)
def test_cleanup_held_during_failed_start_runs_right_after(site):
    old = site.reg[0][0]
    main = site.new / "worker/main.py"   # registers, then dies before it is ready
    main.write_text(main.read_text() + '''
async def register_fixture(self, real=Worker.register):
    await real(self)
    (Path(os.environ["FIXTURE_FLAGS"]) / "dying").touch()
    os._exit(17)
Worker.register = register_fixture
''')
    site.cleanup_on_candidate = True
    site.publish()
    site.wait(lambda: (site.flags / "dying").exists(), 30)
    site.expect_cleanup(old)
    site.wait(lambda: site.errors(old) == {FAILED})
    text = site.log.read_text()
    assert "exit_code=17" in text and "candidate launched pid=" in text
    (site.flags / "resume").touch()
    site.finish(0, 1, 2)
    site.wait(lambda: len(site.done) == 3)
    assert {p for _, p, _ in site.done} == {old} and not site.offline


@pytest.mark.parametrize("site", ["sweep-old-worker"], indirect=True)
def test_old_worker_sweeping_past_the_limit_is_a_switch_timeout(site):
    """It cannot report its sweep, so the limit is not extended, but the candidate is not blamed."""
    old = site.reg[0][0]
    site.cleanup_on_candidate = True
    site.publish()
    site.wait(lambda: site.errors(old), SWITCH_LIMIT + 30)
    assert site.errors(old) == {SWITCH_TIMEOUT}
    assert {pid for pid, *_ in site.sweeps()} == {old} and {pid for pid, _ in site.polls} == {old}
    text = site.log.read_text()
    assert f"timed out pid={site.reg[1][0]} phase=switch" in text and "local-only" not in text
    (site.flags / "resume").touch()
    site.finish(0, 1, 2)
    site.wait(lambda: len(site.done) == 3)
    assert {p for _, p, _ in site.done} == {old} and not site.offline


@pytest.mark.parametrize("site", ["old-launcher", "old-worker"], indirect=True)
def test_mixed_generations_switch(site):
    old = site.reg[0][0]
    site.publish()
    site.wait(lambda: any(pid != old for pid, _ in site.polls), 40)
    new = site.reg[-1][0]
    site.add(3)
    site.wait(lambda: (site.flags / IDS[3]).exists())
    assert site.info(3)[1] == new and not site.errors(old)
    # Keep the successor busy through retirement. Once both are idle an old launcher
    # may legitimately restart to update itself, independently of this handover.
    site.finish(0, 1, 2)
    site.wait(lambda: len(site.done) == 3 and "handover: leaving without offline" in site.log.read_text())
    assert not site.offline and site.p.poll() is None
    site.finish(3)
    site.wait(lambda: len(site.done) == 4)
    assert {t: p for t, p, _ in site.done} == dict.fromkeys(IDS[:3], old) | {IDS[3]: new}
    assert all(body["status"] == "succeeded" for _, _, body in site.done)


@pytest.fixture
def launcher(monkeypatch, tmp_path):
    from worker import supervisor
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(supervisor, "time", SimpleNamespace(
        monotonic=lambda: clock.now, strftime=time.strftime, gmtime=time.gmtime))
    monkeypatch.setattr(supervisor.upgrade, "select", lambda *a: None)
    monkeypatch.setattr(supervisor.upgrade, "discard", lambda *a: None)

    def child(pid):
        c = supervisor.Child(0, "")
        c.sent, c.proc = [], SimpleNamespace(pid=pid, returncode=None)
        c.send = lambda op, **kw: c.sent.append((op, kw))
        return c

    sup = supervisor.Supervisor(tmp_path, None)
    sup.owner, sup.peer = child(1), child(2)
    sup.candidate, sup.target, sup.phase, sup.began = sup.peer, "t", "boot", clock.now
    sup.clock = clock
    asyncio.run(sup.handle(sup.peer, {"op": "ready"}))
    assert sup.phase == "switch" and sup.deadline == 1090
    return sup


def test_switch_limit_grows_only_with_sweep_reports(launcher, monkeypatch):
    def report(at, **snapshot):
        launcher.clock.now = at
        asyncio.run(launcher.handle(launcher.owner, {"op": "snapshot", "snapshot": snapshot}))
        return launcher.deadline

    assert report(1050) == 1090                     # a worker too old to say
    assert report(1050, sweeping=False) == 1090     # its last lease response is no reason either
    assert report(1060, sweeping=True) == 1150      # then silence: 90 seconds from its last word
    assert report(1070, sweeping=False) == 1150
    assert report(1890, sweeping=True) == 1900      # never past the shared cleanup budget
    monkeypatch.setenv("AGENT_RUNTIME_UPGRADE_CLEANUP_WAIT_SECONDS", "0")
    assert report(1895, sweeping=True) == 1900


def test_switch_failures_do_not_say_the_start_failed(launcher, monkeypatch, capsys):
    from worker import supervisor

    async def expire():
        launcher.events, launcher.deadline = asyncio.Queue(), launcher.clock.now
        launcher.state = SimpleNamespace(claim=lambda: None)

        async def same(*args):
            return launcher.owner
        launcher.launch = same
        task = asyncio.create_task(launcher.run())
        while launcher.phase == "switch":
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    monkeypatch.setattr(supervisor.upgrade, "selected", lambda base: "")
    asyncio.run(expire())
    assert ("failed", dict(target="t", error=SWITCH_TIMEOUT)) in launcher.owner.sent
    assert launcher.peer.sent == [("retire", {})]
    assert "timed out pid=2 phase=switch" in capsys.readouterr().out
    launcher.phase, launcher.owner.sent[:] = "switch", []
    launcher.peer.proc.returncode = -9
    asyncio.run(launcher.handle(launcher.peer, {"op": "exit"}))
    assert launcher.owner.sent[0] == ("failed", dict(target="t", error=UNHEALTHY))
    assert "exit_code=-9" in capsys.readouterr().out


def bare_control(**fields):
    """A real Control and Worker without processes; what is sent is kept in ctl.sent."""
    from worker import handover
    from worker.main import Worker
    w = Worker.__new__(Worker)
    w.__dict__.update(running={}, busy_dirs=set(), admission_paused=False, maintenance=False, onboarding_busy=False,
                      cleanup_requested=asyncio.Event(), cleanup_id=None, cleanup_running=None, upgrade_to=None,
                      git_to=None, tracker=SimpleNamespace(log=lambda text: None), upgrade_retry_at=0, **fields)
    ctl = handover.Control(w, None, None, dict(base=".", python="", worker_id="", target="t"))
    ctl.sent = []
    ctl.send = lambda op, **kw: ctl.sent.append((op, kw))
    w.control = ctl
    return w, ctl


def test_old_launcher_failure_after_yield_is_renamed():
    async def run():
        _, ctl = bare_control()
        assert ctl.failure("failed", FAILED) == FAILED              # never became ready
        ctl.yield_at = time.monotonic() - 90
        assert ctl.failure("failed", FAILED) == SWITCH_TIMEOUT
        ctl.yield_at = time.monotonic()
        assert ctl.failure("failed", FAILED) == UNHEALTHY           # it was ready, then exited
        assert ctl.failure("lead", UNHEALTHY) == UNHEALTHY and ctl.failure("lead", None) is None

    asyncio.run(run())


def test_older_control_still_reports_switch_failure(monkeypatch):
    """The old handover module knows neither the new preflight code nor the attempt fields."""
    import runpy
    from worker import main

    old = runpy.run_path(str(RELEASED / "handover.py"))
    monkeypatch.setattr(main, "handover", SimpleNamespace(**old))
    w, _ = bare_control(code=None, upgrade_blocked=None)
    w.git_to = "b" * 40
    w.control = old["Control"](w, None, None, dict(base=".", python="", worker_id="", target=w.git_to))
    monkeypatch.setattr(main.Worker, "upgrade_disk_short", lambda self: None)
    w.control.fail(w.git_to, SWITCH_TIMEOUT)
    report = w.code_report()
    assert report["upgrade_wait"] == "handover_failed"
    assert report["upgrade_error"] == {"code": SWITCH_TIMEOUT}


def test_cleanup_queued_behind_another_cannot_slip_into_a_handover():
    async def run():
        w, ctl = bare_control()
        order, release = [], asyncio.Event()

        async def sweep(name, wait=None):
            async with w.cleanup_scope():
                order.append(name)
                if wait:
                    await wait.wait()
            if wait:
                # The lock is free for this instant although "second" is already queued for it.
                assert not ctl.sweeping()
                ctl.preparing = True

        first = asyncio.create_task(sweep("first", release))
        await asyncio.sleep(0)
        second = asyncio.create_task(sweep("second"))
        await asyncio.sleep(0)
        assert ctl.sweeping()
        release.set()
        await first
        await asyncio.sleep(0.1)
        assert order == ["first"] and not ctl.sweeping() and ctl.snapshot()["cleanup_due"] == {"id": None}
        # Handed over: still nothing here, whatever the new worker does.
        ctl.yielding = True
        assert await ctl.step() == "wait"
        assert [op for op, _ in ctl.sent] == ["yielded"] and ctl.sent[0][1]["snapshot"]["cleanup_due"]
        await asyncio.sleep(0.7)
        assert order == ["first"] and not second.done()
        ctl.active = True   # rolled back
        await asyncio.wait_for(second, 2)
        assert order == ["first", "second"] and ctl.snapshot()["cleanup_due"] is None

    asyncio.run(run())


def test_guard_sweep_in_progress_finishes_when_asked_to_yield():
    async def run():
        w, ctl = bare_control(guard_active=asyncio.current_task())
        ctl.yielding = True

        async def nested():
            async with w.cleanup_scope():
                return True
        assert await nested()
        other = asyncio.create_task(nested())
        await asyncio.sleep(0)
        assert not other.done()  # a queued cleanup does not get the guard's exemption
        ctl.yielding = False
        assert await asyncio.wait_for(other, 2)

    asyncio.run(run())


@pytest.mark.parametrize("sweeping", [False, True])
def test_stage_claims_only_when_nothing_sweeps(monkeypatch, sweeping, tmp_path):
    """A cleanup that began during the download, and has used up its wait budget, still holds the request."""
    from worker import handover

    async def run():
        w, ctl = bare_control(online_version=None, worker_id="w", stopping=False,
                              http=SimpleNamespace(), url="")
        ctl.base = tmp_path
        w.git_to = "b" * 40
        w.running["t"] = None
        w.upgrade_hold = lambda busy_ok=False: None
        discarded = []
        monkeypatch.setattr(handover, "START_TIMEOUT", 0.3)
        monkeypatch.setattr(handover.upgrade, "discard", lambda base, name: discarded.append(name))
        lock = w._cleanup_lock = asyncio.Lock()
        loop = asyncio.get_running_loop()

        def stage(*args, **kwargs):
            if sweeping:
                asyncio.run_coroutine_threadsafe(lock.acquire(), loop).result(2)
            return "r-x"
        monkeypatch.setattr(handover.upgrade, "stage", stage)
        await ctl.stage()
        starts = [kw for op, kw in ctl.sent if op == "start"]
        if sweeping:
            assert not starts and not ctl.preparing and not ctl.paired and discarded == ["r-x"]
            assert w.upgrade_retry_at > time.monotonic() + 500
            assert w.cleanup_cut and ctl.error == "UPGRADE_CLEANUP_TIMEOUT"     # asked to end, and why it is late
            assert ctl.attempt_report() == {"attempt": 1, "trying": False}
        else:
            assert len(starts) == 1 and ctl.preparing and ctl.paired and not discarded

    asyncio.run(run())


def test_upgrade_gets_through_cleanups_that_never_pause(monkeypatch, tmp_path):
    f"""2026-12-29, {2:d}#: one round after the other, for hours, and never a moment for the upgrade between two."""
    from worker import handover, pace
    from worker.main import Worker

    async def run():
        w, ctl = bare_control(online_version=None, worker_id="w", stopping=False, http=SimpleNamespace(), url="")
        w.running["t"], rounds, safe = None, [], []
        monkeypatch.setattr(Worker, "upgrade_disk_short", lambda self: None)
        monkeypatch.setattr(handover.upgrade, "stage", lambda *a, **kw: "r-x")

        async def cleanups():
            while True:
                await Worker.cleanup_turn(w)
                async with w.cleanup_scope():
                    w.cleanup_policy = SimpleNamespace(pace=pace.Pace(busy=lambda: True, free=lambda: 1 << 40))
                    rounds.append(w.cleanup_policy.pace)
                    while w.cleanup_policy.pace.remaining() > 0:    # one directory after the other
                        await asyncio.sleep(0.05)
                    safe.append(True)
                    w.cleanup_policy = None

        task = asyncio.create_task(cleanups())
        await asyncio.sleep(0.2)
        assert len(rounds) == 1 and not safe        # without a new version nothing cuts a round short
        w.git_to = "b" * 40
        assert Worker.upgrade_wait(w) == "cleaning"
        await asyncio.sleep(0.3)
        assert safe == [True] and len(rounds) == 1 and not ctl.sweeping()     # ended by itself, no next one
        assert Worker.upgrade_wait(w) == "handover_pending"
        await asyncio.wait_for(ctl.stage(), 5)
        assert [op for op, _ in ctl.sent if op == "start"] == ["start"] and w.running == {"t": None}
        assert Worker.upgrade_wait(w) == "handover_first"
        assert ctl.snapshot()["cleanup_due"]        # the new worker goes on with it
        task.cancel()

    monkeypatch.chdir(tmp_path)
    asyncio.run(run())


def test_cleanups_and_a_waiting_upgrade_take_turns(monkeypatch):
    from worker import main as wmain
    from worker.main import Worker

    async def run():
        w, ctl = bare_control()
        clock = SimpleNamespace(now=10000.0)
        monkeypatch.setattr(wmain, "time", SimpleNamespace(monotonic=lambda: clock.now))
        monkeypatch.setattr(Worker, "upgrade_disk_short", lambda self: None)
        assert not Worker.cleanup_held(w)
        w.git_to = "b" * 40
        assert Worker.cleanup_held(w)
        assert not Worker.handover_held(w)          # the guard goes on watching the memory
        clock.now += wmain.upgrade_cleanup_wait_seconds() + 1
        assert not Worker.cleanup_held(w)
        clock.now += wmain.upgrade_cleanup_wait_seconds()
        assert Worker.cleanup_held(w)
        for name, value in (("upgrade_retry_at", clock.now + 600), ("upgrade_cleanup_due", True), ("upgrade_sweep", True),
                            ("upgrade_blocked", "x")):
            before = getattr(w, name, None)
            setattr(w, name, value)
            assert not Worker.cleanup_held(w), name
            setattr(w, name, before)
        ctl.full = True
        assert not Worker.cleanup_held(w)

    asyncio.run(run())


@pytest.mark.parametrize("asked,whole", [(None, False), ("c1", False), (None, True)])
def test_which_cleanup_is_cut(asked, whole):
    from worker.main import Worker

    async def run():
        w, _ = bare_control()
        w.cleanup_running = asked
        async with w.cleanup_scope(whole=whole):
            w.cleanup_policy = SimpleNamespace(pace=SimpleNamespace(stopped=False))
            Worker.cut_cleanup(w)
            assert w.cleanup_policy.pace.stopped is (not asked and not whole)
            Worker.cut_cleanup(w, force=True)
            assert w.cleanup_policy.pace.stopped is not whole

    asyncio.run(run())


def test_cleaner_process_ends_its_round_when_asked():
    import io
    from worker import cleaner, pace
    state = cleaner._State()
    state.send = lambda row: None
    state.stop = lambda reason: None  # EOF of the test stream is not a parent failure
    clock = pace.Pace()
    clock.nap = 0
    token = pace.CURRENT.set(clock)
    try:
        with pace.steady():
            w, _ = bare_control(cleanup_cut=True)
            snap = cleaner._snapshot(w, [], "round")
            cleaner._read_stdin(state, io.StringIO(json.dumps(snap) + "\n"))
            cleaner._progress(state, clock)  # cut arrived before the first progress report
            assert clock.stopped and not pace.cut()
            pace.checkpoint("inside")        # deletion finishes normally
        with pytest.raises(pace.TimeUp):
            pace.checkpoint("next")
    finally:
        pace.CURRENT.reset(token)


def test_idle_worker_waits_for_safe_point_even_after_budget(monkeypatch, tmp_path):
    from worker import handover, main

    async def run():
        w, ctl = bare_control(online_version=None, worker_id="w", stopping=False, lease_poll=None)
        ctl.base = tmp_path
        monkeypatch.setattr(main.Worker, "upgrade_disk_short", lambda self: None)
        monkeypatch.setattr(main, "upgrade_cleanup_wait_seconds", lambda: 0)
        monkeypatch.setattr(handover.upgrade, "stage", lambda *a, **kw: "r-x")
        async with w.cleanup_scope(whole=True):
            w.git_to = "b" * 40
            assert w.upgrade_wait() == "cleaning" and not w.cleanup_cut
            task = asyncio.create_task(ctl.stage())
            await asyncio.sleep(.05)
            assert not ctl.paired and not task.done() and not w.cleanup_cut
        await asyncio.wait_for(task, 3)
        assert ctl.preparing and [op for op, _ in ctl.sent if op == "start"] == ["start"]

    asyncio.run(run())


def test_failed_tries_are_counted_spaced_and_kept(tmp_path):
    """Each failure says which try it was, why, and when the next is; a fresh process of this version goes on counting."""
    from worker import handover
    from worker.main import Worker

    async def run():
        said = []

        def control(target, **fields):
            w, ctl = bare_control()
            ctl.base, w.git_to, w.tracker = tmp_path, target, SimpleNamespace(log=said.append)
            ctl.__dict__.update(fields)
            return w, ctl
        (tmp_path / handover.upgrade.RUNTIME_DIR).mkdir()
        target = "b" * 40
        w, ctl = control(target)
        for n, pause in enumerate((600, 1200, 2400, 3600, 3600, 3600), 1):
            ctl.fail(target, SWITCH_TIMEOUT)
            assert pause - 5 < w.upgrade_retry_at - time.monotonic() <= pause
            assert ctl.attempt_report() == {"attempt": n, "trying": False}
        assert len(said) == 6 and f"{SWITCH_TIMEOUT}; attempt 6, next in 60 min" in said[-1]
        ctl.staging, ctl.target, w.upgrade_retry_at = True, target, 0
        assert ctl.attempt_report() == {"attempt": 6, "trying": True}

        w, ctl = control(target, replacement=True)
        ctl.resume()
        assert ctl.failures == 6 and ctl.error == SWITCH_TIMEOUT and w.upgrade_retry_at > time.monotonic() + 3500
        w, ctl = control("c" * 40, replacement=True)
        ctl.resume()
        assert not ctl.failures and not ctl.error
        w, ctl = control(target, replacement=False)     # the machine was restarted: tried at once
        ctl.resume()
        assert not ctl.failures and Worker.pending_target(w) == target

    asyncio.run(run())


def test_handover_retries_only_after_delay_and_keeps_the_reason(monkeypatch, tmp_path):
    """A failed candidate is still paired until it leaves. Only the next actual start is a retry."""
    from worker import handover, main

    async def run():
        w, ctl = bare_control(online_version=None, worker_id="w", stopping=False, code=None, upgrade_blocked=None)
        ctl.base, w.git_to, w.running["task"] = tmp_path, "b" * 40, object()
        monkeypatch.setattr(main.Worker, "upgrade_disk_short", lambda self: None)
        monkeypatch.setattr(handover.upgrade, "stage", lambda *a, **kw: "r-next")
        await ctl.stage()
        assert w.code_report()["upgrade_wait"] == "handover_first"
        ctl.reader = asyncio.StreamReader()
        listener = asyncio.create_task(ctl.receive())

        async def receive(op, **kw):
            ctl.changed.clear()
            ctl.reader.feed_data(handover.encode(op, **kw))
            await asyncio.wait_for(ctl.changed.wait(), 2)

        await receive("failed", target=w.git_to, error=SWITCH_TIMEOUT)
        report = w.code_report()
        assert report["upgrade_wait"] == "handover_failed"
        assert report["upgrade_error"] == dict(code=SWITCH_TIMEOUT, attempt=1, trying=False)
        await receive("solo")
        await ctl.stage()
        starts = lambda: [op for op, _ in ctl.sent if op == "start"]
        assert len(starts()) == 1
        w.upgrade_retry_at = 0
        await ctl.stage()
        assert len(starts()) == 2 and list(w.running) == ["task"]
        report = w.code_report()
        assert report["upgrade_wait"] == "handover"
        assert report["upgrade_error"] == dict(code=SWITCH_TIMEOUT, attempt=1, trying=True)
        await receive("failed", target=w.git_to, error=UNHEALTHY)
        assert w.code_report()["upgrade_error"] == dict(code=UNHEALTHY, attempt=2, trying=False)
        assert 1190 < w.upgrade_retry_at - time.monotonic() <= 1200
        listener.cancel()
        await listener

    asyncio.run(run())


def test_preflight_failure_does_not_hold_a_new_release(monkeypatch, tmp_path):
    from worker import handover, main

    async def run():
        w, ctl = bare_control(code=None, upgrade_blocked=None, auto_upgrade=False, git_upgrade=True, lease_poll=None)
        ctl.base, w.git_to, w.running["task"] = tmp_path, "b" * 40, object()
        monkeypatch.setattr(main.Worker, "upgrade_disk_short", lambda self: None)
        monkeypatch.setattr(main.upgrade, "git_wanted", lambda code, *args: code)

        def unavailable(sha):
            raise RuntimeError("local-only")

        monkeypatch.setattr(main.upgrade, "git_needs_restart", unavailable)
        await w.git_in_place()
        report = w.code_report()
        assert report["upgrade_wait"] == "fetch_failed"
        assert report["upgrade_error"] == dict(code=handover.PREFLIGHT_FAILED, attempt=1, trying=False)
        assert w.upgrade_retry_at > time.monotonic() + 590
        w.note_package({"code": "c" * 40})
        ctl.fail("b" * 40, SWITCH_TIMEOUT)
        assert "upgrade_error" not in w.code_report() and not ctl.failures and w.upgrade_retry_at == 0
        assert list(w.running) == ["task"]

    asyncio.run(run())


def test_package_download_failure_is_not_a_failed_start(tmp_path, monkeypatch):
    from worker import handover, main

    async def unavailable(*args, **kw):
        raise handover.httpx.ReadTimeout("local-only")

    async def run():
        w, ctl = bare_control(http=SimpleNamespace(get=unavailable), url="", code=None, upgrade_blocked=None)
        ctl.base, w.upgrade_to, w.running["task"] = tmp_path, {"sha256": "a" * 64}, object()
        monkeypatch.setattr(main.Worker, "upgrade_disk_short", lambda self: None)
        await ctl.stage()
        report = w.code_report()
        assert report["upgrade_wait"] == "fetch_failed" and report["code_sha"] is None
        assert report["upgrade_error"] == dict(code=handover.PREFLIGHT_FAILED, attempt=1, trying=False)
        assert not ctl.paired and not ctl.sent

    asyncio.run(run())
