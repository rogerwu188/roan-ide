"""Isolated heartbeat processes, loopback HTTP, real lease and admission handlers.
Only the synthetic parent in this file is ever stopped. It starts no executors.
"""
import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from server import app as s
from test_lease_admission import WORKER, client, heartbeat, lease, register, submit  # noqa: F401
from worker import beat_manager

ROOT = Path(__file__).resolve().parents[1]
CHILD = ROOT / "worker/beat.py"
TOKEN = WORKER["Authorization"].split()[1]  # synthetic fixture only


@pytest.fixture
def site(client, monkeypatch):
    monkeypatch.setattr(s, "LEASE_SECONDS", 60)
    wid = register(client)
    s.op_set_slots("host3", "codex", 12)
    station = SimpleNamespace(wid=wid, calls=[], status=200, gate=threading.Event())
    station.gate.set()

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            if getattr(station, "tls", None):
                self.request = station.tls.wrap_socket(self.request, server_side=True)
            super().setup()

        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.headers.get("Authorization") != WORKER["Authorization"]:
                self.send_error(401)
                return
            station.calls.append((time.monotonic(), self.path, body, self.headers["Host"]))
            station.gate.wait(12)
            status = station.status
            if status == 200:
                status = client.post(self.path, headers=WORKER, json=body).status_code
            self.send_response(status)
            self.send_header("Content-Length", "11")
            self.end_headers()
            try:
                self.wfile.write(b'{"ok":true}')
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        station.url = f"http://127.0.0.1:{http.server_port}"
        thread = threading.Thread(target=http.serve_forever, args=(.05,), daemon=True)
        thread.start()
        try:
            yield station
        finally:
            station.gate.set()
            http.shutdown()
            thread.join()


def eventually(check, seconds=4):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if value := check():
            return value
        time.sleep(.2 if seconds > 15 else .025)
    assert check()


def gone(pid):
    if sys.platform.startswith("linux"):
        try:
            # An orphan may have exited before PID 1 has collected it.
            return (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
        except FileNotFoundError:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def memory_kb(pid):
    return int(subprocess.check_output(["ps", "-p", str(pid), "-o", "rss="]))


def owners(c, wid, count=1):
    result = {}
    for _ in range(count):
        tid = submit(c, adapter="codex")
        task = lease(c, wid)
        assert task["id"] == tid
        owner = dict(worker_id=wid, attempt=task["attempt"], leased_at=task["leased_at"])
        c.post(f"/w/tasks/{tid}/events", headers=WORKER,
               json=dict(**owner, events=[dict(kind="started", payload={})])).raise_for_status()
        result[tid] = owner
    return result


def worker_row(c, wid):
    return next(w for w in c.get("/v1/workers").json()["workers"] if w["id"] == wid)


# Exercise the actual Worker.post, lease_held, runtime_report and production Beat
# lifecycle without running a CLI, reading a worker configuration or doing cleanup.
PARENT = r"""
import asyncio, json, os, sys
from worker import main, beat_manager

async def run():
    update = json.loads(sys.stdin.readline())
    rate = int(os.environ.get("TEST_BEAT_RATE", 1))
    if rate != 1:
        for key in ("PIPE_SECONDS", "TICK", "PAUSE", "QUIET", "RECOVER"):
            setattr(beat_manager, key, getattr(beat_manager, key) / rate)
        beat_manager.__file__ = os.path.join(os.environ["TMPDIR"], "beat_manager.py")
    w = main.Worker.__new__(main.Worker)
    w.worker_id, w.url, w.control = update["wid"], update["url"], None
    w.retrying, w.work_root_warning, w.lease_poll = {}, None, None
    w.headers = {"Authorization": "Bearer " + update["token"]}
    w.admission_changed = asyncio.Event()
    async with main.httpx.AsyncClient(headers=w.headers, trust_env=False) as w.http:
        async with beat_manager.Beat(w) as w.beat:
            while not w.beat.proc:
                await asyncio.sleep(.01)
            for tid, owner in update["owners"].items():
                w.beat.lease(tid, owner)
            while True:
                w.admission_changed.clear()
                await w.post("/w/heartbeat", dict(worker_id=w.worker_id, **w.runtime_report()))
                for tid, owner in update["owners"].items():
                    await w.post(f"/w/tasks/{tid}/renew", owner)
                print(w.beat.proc.pid, flush=True)
                try:
                    await asyncio.wait_for(w.admission_changed.wait(), 15 / rate)
                except asyncio.TimeoutError:
                    pass

asyncio.run(run())
"""


@contextmanager
def parent(site, leases, tmp_path, rate=1):
    import select
    env = dict(HOME=str(tmp_path), TMPDIR=str(tmp_path), NO_PROXY="*",
               AGENT_RUNTIME_ENV_FILE=str(tmp_path / "none"), PYTHONDONTWRITEBYTECODE="1")
    if rate != 1:
        # Only this disposable test installation changes the intervals.
        env["TEST_BEAT_RATE"] = str(rate)
        (tmp_path / "beat.py").write_text(
            f"import runpy\nrun = runpy.run_path({str(CHILD)!r})['main']\n"
            f"for k in ('SILENCE', 'INTERVAL', 'TIMEOUT'): run.__globals__[k] /= {rate}\nrun()\n")
    with subprocess.Popen([sys.executable, "-c", PARENT], env=env, cwd=ROOT, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as p:
        try:
            print(json.dumps(dict(wid=site.wid, url=site.url, token=TOKEN, owners=leases)), file=p.stdin, flush=True)
            assert select.select([p.stdout], [], [], 10)[0]
            pid = int(p.stdout.readline())
            yield p, pid
        finally:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=2)


def test_real_stop_120s(client, site, tmp_path):
    leases = owners(client, site.wid, 9)
    with parent(site, leases, tmp_path) as (p, pid):
        start = time.monotonic()
        p.send_signal(signal.SIGSTOP)
        since = None
        peak = 0
        try:
            while (elapsed := time.monotonic() - start) < 120:
                s.reap_expired_leases()
                row = worker_row(client, site.wid)
                assert row["status"] == "online"
                for tid, owner in leases.items():
                    current = s.get_task(tid)
                    assert current["status"] == "running" and current["leased_at"] == owner["leased_at"]
                    assert current["lease_expires_at"] > s.now()
                if elapsed > 35:
                    assert row["slow"] and row["slot_available"] == 0
                    since = since or row["slow"]["since"]
                    assert row["slow"]["since"] == since
                peak = max(peak, memory_kb(pid))
                time.sleep(min(2, max(0, 120 - elapsed)))
        finally:
            resumed = time.monotonic()
            p.send_signal(signal.SIGCONT)
        beats = [(at, body) for at, path, body, _ in site.calls if "beat" in body]
        assert len(beats) >= 6 and all(b["retrying"] == leases for _, b in beats)
        assert 28 < beats[0][0] - start < 35
        assert all(14 < b[0] - a[0] < 18 for a, b in zip(beats, beats[1:]))
        assert beats[-1][1]["beat"]["stall_s"] >= 100
        eventually(lambda: worker_row(client, site.wid)["slow"] is None, 15)
        cleared = time.monotonic()
        assert worker_row(client, site.wid)["admission_label"] == beat_manager.REASON
        tid = submit(client, adapter="codex")
        assert lease(client, site.wid) is None
        eventually(lambda: not worker_row(client, site.wid)["admission_paused"], 65)
        assert lease(client, site.wid)["id"] == tid
        print("real stop: beats at", [round(at - start, 2) for at, _ in beats],
              "peak RSS KiB", peak, "clear s", round(cleared - resumed, 2),
              "lease s", round(time.monotonic() - resumed, 2))
        assert not any(at > resumed + 1 and "beat" in b for at, _, b, _ in site.calls)
        if sys.platform.startswith("linux"):
            assert peak <= 20 * 1024
    eventually(lambda: gone(pid), 2)


def test_full_incident_at_10x(client, site, tmp_path, monkeypatch):
    rate = 10
    monkeypatch.setattr(s, "LEASE_SECONDS", 60 // rate)
    monkeypatch.setattr(s, "WORKER_ONLINE_SECONDS", 90 // rate)
    leases = owners(client, site.wid, 9)
    with parent(site, leases, tmp_path, rate) as (p, pid):
        started = time.monotonic()
        p.send_signal(signal.SIGSTOP)
        try:
            while time.monotonic() < started + 862 / rate:
                s.reap_expired_leases()
                assert s.worker_online(s.require_worker(site.wid))
                for tid, owner in leases.items():
                    row = s.get_task(tid)
                    assert row["status"] == "running" and row["lease_expires_at"] > s.now()
                    assert row["leased_at"] == owner["leased_at"] and row["attempt"] == owner["attempt"]
                time.sleep(.3)
            assert worker_row(client, site.wid)["slow"]["stall_s"] >= 80
        finally:
            resumed = time.monotonic()
            p.send_signal(signal.SIGCONT)
        beats = [at for at, _, body, _ in site.calls if "beat" in body]
        assert len(beats) >= 50
        gap = max(b - a for a, b in zip(beats, beats[1:]))
        assert gap < 3
        eventually(lambda: worker_row(client, site.wid)["slow"] is None, 15 / rate)
        tid = submit(client, adapter="codex")
        assert lease(client, site.wid) is None
        eventually(lambda: not worker_row(client, site.wid)["admission_paused"], 10)
        assert lease(client, site.wid)["id"] == tid
        elapsed = time.monotonic() - resumed
        assert 60 / rate <= elapsed < 15
        print("862 s at 10x: fallback requests", len(beats), "max interval s", round(gap, 2),
              "new lease after s", round(elapsed, 2))
    eventually(lambda: gone(pid), 2)


def test_healthy_minute_and_parent_killed(site, tmp_path):
    with parent(site, {}, tmp_path) as (p, pid):
        time.sleep(60)
        assert p.poll() is None and not gone(pid)
        assert len(site.calls) >= 4 and not any("beat" in b for _, _, b, _ in site.calls)
        start = time.monotonic()
        p.kill()
        p.wait(timeout=2)
        eventually(lambda: gone(pid), 2)
        print("healthy fallback requests 0, exit s", round(time.monotonic() - start, 3))
        assert time.monotonic() - start < 2
        n = len(site.calls)
        time.sleep(1)
        assert len(site.calls) == n


def snapshot(site, **fields):
    return dict(url=site.url, worker_id=site.wid, retrying={}, age_s=31,
                active=True, at=time.monotonic()) | fields


def write(p, line):
    print(json.dumps(line), file=p.stdin, flush=True)


@contextmanager
def child(site, *, setup="", **fields):
    args = [sys.executable, "-I", "-S"]
    if setup:
        args.extend(["-c", "import runpy,sys; ns=runpy.run_path(sys.argv[1]); "
                     "scope=ns['main'].__globals__\n" + setup + "\nns['main']()"])
    with subprocess.Popen([*args, str(CHILD)], env={"NO_PROXY": "*"}, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as p:
        try:
            write(p, snapshot(site, token=TOKEN, **fields))
            yield p
        finally:
            p.stdin.close()
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=2)
                raise
            assert p.returncode == 0
            assert not p.stdout.read() and not p.stderr.read()


def test_minute_502_then_recovers(site):
    site.status = 502
    with child(site) as p:
        eventually(lambda: site.calls)
        time.sleep(60)
        assert len(site.calls) >= 4 and p.poll() is None
        assert s.require_worker(site.wid)["slow"] is None
        site.status = 200
        eventually(lambda: s.require_worker(site.wid)["slow"], 17)
        print("502 recovery at", round(site.calls[-1][0] - site.calls[0][0], 2))


@pytest.mark.parametrize("code", [401, 403, 404])
def test_refusal_waits_for_new_snapshot_and_recovery_stops_it(site, code):
    site.status = code
    with child(site, setup="scope['INTERVAL']=.25") as p:
        eventually(lambda: len(site.calls) == 1)
        time.sleep(.65)
        assert len(site.calls) == 1
        site.status = 200
        write(p, snapshot(site))
        eventually(lambda: s.require_worker(site.wid)["slow"])
        write(p, snapshot(site, age_s=0))
        time.sleep(.55)
        assert len(site.calls) == 2


@pytest.fixture
def local_tls(site, tmp_path):
    import ssl
    from datetime import datetime, timedelta, timezone
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "station.invalid")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).serial_number(1)
            .public_key(key.public_key()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(minutes=10))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("station.invalid"), x509.DNSName("localhost")]), False)
            .sign(key, hashes.SHA256()))
    cafile = tmp_path / "local.pem"
    keyfile = tmp_path / "fixture.key"
    cafile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    seen = []
    site.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    site.tls.load_cert_chain(cafile, keyfile)
    site.tls.set_servername_callback(lambda sock, host, ctx: seen.append(host))
    return str(cafile), seen


def test_dns_after_success_preserves_host_and_sni(site, local_tls):
    cafile, seen = local_tls
    # Only this child has a fake resolver. First contact reaches the listener,
    # then every lookup of the original name fails.
    setup = """
import socket
scope['INTERVAL'] = .3
real = socket.getaddrinfo
first = True
def lookup(host, *args, **kwargs):
    global first
    if host == 'station.invalid':
        if not first:
            raise socket.gaierror
        first = False
        host = '127.0.0.1'
    return real(host, *args, **kwargs)
socket.getaddrinfo = lookup
"""
    url = site.url.replace("http://127.0.0.1", "https://station.invalid")
    with child(site, setup=setup, url=url, cafile=str(cafile)):
        eventually(lambda: len(site.calls) >= 3)
        assert all(host == url.split("//")[1] for _, _, _, host in site.calls)
        assert len(seen) >= 3 and set(seen) == {"station.invalid"}


@pytest.mark.parametrize("secure", [False, True])
def test_proxy_connect_to_tls_site(site, local_tls, secure, monkeypatch):
    import select
    import socket
    from urllib.parse import urlsplit

    cafile, seen = local_tls
    connects = []

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            if secure:
                self.request = site.tls.wrap_socket(self.request, server_side=True)
            super().setup()

        def do_CONNECT(self):
            connects.append((self.path, "Authorization" in self.headers))
            # Never use the inbound hostname or port to choose a destination.
            with socket.create_connection(("127.0.0.1", urlsplit(site.url).port), timeout=3) as remote:
                self.send_response(200)
                self.end_headers()
                try:
                    while readable := select.select([self.connection, remote], [], [], 3)[0]:
                        for src in readable:
                            if not (data := src.recv(16384)):
                                return
                            (remote if src is self.connection else self.connection).sendall(data)
                except OSError:
                    pass

    url = "https://station.invalid"
    with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as proxy:
        thread = threading.Thread(target=proxy.serve_forever, args=(.05,), daemon=True)
        thread.start()
        try:
            prefix = "https" if secure else "http"
            address = f"{prefix}://localhost:{proxy.server_port}"
            monkeypatch.setenv("SSL_CERT_FILE", cafile)
            monkeypatch.setenv("https_proxy", address)
            monkeypatch.setenv("no_proxy", "127.0.0.1")
            route = beat_manager.route(url)
            assert route["proxy"] == address
            with child(site, url=url, **route):
                eventually(lambda: site.calls)
                assert connects == [("station.invalid:443", False)]
                assert seen == (["localhost", "station.invalid"] if secure else ["station.invalid"])
        finally:
            proxy.shutdown()
            thread.join()


def test_eof_during_request(site):
    site.gate.clear()
    with child(site) as p:
        eventually(lambda: site.calls)
        before = time.monotonic()
        p.stdin.close()
        assert p.wait(timeout=2) == 0
        assert time.monotonic() - before < 2
        site.gate.set()
    assert len(site.calls) == 1


def fake_worker(site):
    return SimpleNamespace(worker_id=site.wid, control=SimpleNamespace(active=True), url=site.url,
                           retrying={}, headers=WORKER, admission_changed=asyncio.Event(), stop_polling=lambda: None)


async def ready(manager):
    end = time.monotonic() + 8
    while time.monotonic() < end:
        if manager.proc and manager.proc.returncode is None:
            return manager.proc
        await asyncio.sleep(.02)
    pytest.fail("no heartbeat process")


def test_real_invocation_token_and_rss(site, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", TOKEN)
    monkeypatch.setenv("UNRELATED_SECRET", TOKEN)
    monkeypatch.setenv("NO_PROXY", "*")

    async def run():
        async with beat_manager.Beat(fake_worker(site)) as manager:
            proc = await ready(manager)
            await asyncio.sleep(.25)
            idle = memory_kb(proc.pid)
            if sys.platform.startswith("linux"):
                root = Path("/proc") / str(proc.pid)
                args = (root / "cmdline").read_bytes().split(b"\0")
                assert args[1:4] == [b"-I", b"-S", os.fsencode(CHILD)]
                assert TOKEN.encode() not in (root / "environ").read_bytes() + b" ".join(args)
            else:
                info = subprocess.check_output(["ps", "eww", "-p", str(proc.pid), "-o", "command="])
                assert b"-I -S " + os.fsencode(CHILD) in info and TOKEN.encode() not in info
            manager.last_ok -= 31
            manager.publish()
            for _ in range(100):
                if site.calls:
                    break
                await asyncio.sleep(.025)
            assert site.calls and TOKEN not in json.dumps(site.calls)
            beat = site.calls[0][2]["beat"]
            assert set(beat) == {"stall_s", "swap_mb", "mem_level"}
            assert beat["mem_level"] in {"ok", "warn", "critical"} and beat["swap_mb"] >= 0
            await asyncio.sleep(.15)
            active = memory_kb(proc.pid)
            print("child RSS KiB, idle", idle, "after request", active)
            if sys.platform.startswith("linux"):
                assert 0 < max(idle, active) <= 20 * 1024
        assert proc.returncode == 0 and gone(proc.pid)

    asyncio.run(run())


def test_two_generations_and_drain(site, client, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    first, second = owners(client, site.wid, 2).items()

    async def run():
        prev, new = fake_worker(site), fake_worker(site)
        async with beat_manager.Beat(new) as leader:
            async with beat_manager.Beat(prev) as old:
                old_proc, new_proc = await ready(old), await ready(leader)
                assert old_proc.pid != new_proc.pid
                old.lease(*first)
                prev.control.active = False
                old.last_ok -= 31
                prev.retrying[first[0]] = first[1]
                old.publish()
                leader.lease(*second)
                leader.last_ok -= 31
                leader.publish()
                for _ in range(150):
                    if len(site.calls) == 2:
                        break
                    await asyncio.sleep(.02)
                drain, active = sorted((b for _, _, b, _ in site.calls), key=lambda b: not b.get("draining"))
                assert drain["retrying"] == dict([first]) and active["retrying"] == dict([second])
                assert drain["draining"] and "draining" not in active
                old.lease(first[0])
            assert old_proc.returncode == 0 and gone(old_proc.pid)
            assert new_proc.returncode is None
        assert new_proc.returncode == 0 and gone(new_proc.pid)

    asyncio.run(run())


def test_crash_backoff_does_not_block_worker(site):
    async def run():
        async with beat_manager.Beat(fake_worker(site)) as manager:
            for delay in (1, 2, 4):
                proc = await ready(manager)
                start = time.monotonic()
                proc.kill()
                ticks = 0
                while manager.proc is proc or not manager.proc:
                    await asyncio.sleep(.05)
                    ticks += 1
                    assert time.monotonic() - start < delay + 3
                assert ticks >= delay * 10
                assert delay - .1 <= time.monotonic() - start
                assert not manager.held() and not manager.watcher.done()
            final = await ready(manager)
        assert gone(final.pid)

    asyncio.run(run())


def test_guard_boundaries_and_hysteresis(site, monkeypatch):
    w = fake_worker(site)
    stops = []
    w.stop_polling = lambda: stops.append(True)
    now = 0
    monkeypatch.setattr(beat_manager, "time", SimpleNamespace(monotonic=lambda: now))
    guard = beat_manager.Beat(w)

    def step(interval):
        nonlocal now
        now += interval
        result = guard.held()
        guard.last_tick = now
        return result

    assert not step(14.5)
    assert step(15) and w.admission_changed.is_set() and stops == [True]
    w.admission_changed.clear()
    for _ in range(59):
        assert step(1)
    assert step(2)
    for _ in range(59):
        assert step(1)
    assert not step(1) and w.admission_changed.is_set() and stops == [True]


def test_beat_only_renews_own_leases_and_holds_queue(client, site):
    wid = site.wid
    (tid, owner), (stale, other) = owners(client, wid, 2).items()
    before = s.require_worker(wid)
    stale_expiry = s.get_task(stale)["lease_expires_at"]
    report = dict(stall_s=35, mem_level="warn", swap_mb=3072)
    heartbeat(client, wid, beat=report, retrying={tid: owner, stale: dict(other, attempt=-1)},
              admission_paused=True, release_version="0.3.1", features=[], trust_mode="sandbox",
              network_rebuilds=456, lease_state=dict(limit=1, running=1, waiting=False, phase="at_limit"))
    after = s.require_worker(wid)
    assert {k for k in before if before[k] != after[k]} == {"last_heartbeat_at", "slow"}
    assert s.get_task(tid)["lease_expires_at"] > stale_expiry
    assert s.get_task(stale)["lease_expires_at"] == stale_expiry
    row = worker_row(client, wid)
    assert row["slow"] == dict(since=after["last_heartbeat_at"], stall_s=35, why="内存吃紧")
    assert row["slot_available"] == 0 and row["admission_label"] == beat_manager.REASON
    assert client.get("/v1/slots").json()["machines"][0]["slow"] == row["slow"]
    pending = submit(client, adapter="codex")
    assert lease(client, wid) is None
    task = client.get("/v1/tasks/" + pending).json()
    assert task["expected_worker_id"] is None and task["queue_reason"] == "local_slow"
    peer = register(client, 4)
    assert client.get("/v1/tasks/" + pending).json()["expected_worker_id"] == peer
    heartbeat(client, wid, draining=True, retrying={tid: owner})
    assert worker_row(client, wid)["slow"] == row["slow"]
    heartbeat(client, wid, beat=dict(report, stall_s=52))
    assert worker_row(client, wid)["slow"] == dict(row["slow"], stall_s=52)
    heartbeat(client, wid)
    assert worker_row(client, wid)["slow"] is None
    assert lease(client, wid)["id"] == pending


def test_upgrade_real_workers_no_orphans(tmp_path):
    """Two worker installations and one supervisor, all inside the existing loopback fixture."""
    from test_worker_generations import Service
    from test_parallel_upgrade import IDS

    service = Service(tmp_path.resolve(), "package")
    # Record only the PIDs of our helpers in the disposable test installations.
    for root in (service.new, service.base):
        path = root / "worker/beat.py"
        path.write_text("import os\nwith open(" + repr(str(service.flags / "helper-"))
                        + " + str(os.getppid()), 'w') as flag: flag.write(str(os.getpid()))\n" + path.read_text())

    def helper(parent_pid):
        flag = service.flags / f"helper-{parent_pid}"
        service.wait(lambda: flag.exists() and flag.read_text().isdigit())
        return int(flag.read_text())

    service.serve()
    try:
        service.start()
        service.wait(lambda: (service.flags / IDS[0]).exists())
        first = helper(service.pids()[0])
        second = helper(service.upgrade())
        assert first != second and not gone(first) and not gone(second)
        service.finish(0)
        service.wait(lambda: service.done and gone(first))
        assert not gone(second)
    finally:
        service.finish(0)
        service.stop()
        service.http.shutdown()
        service.http.server_close()
    eventually(lambda: gone(second), 2)


def test_first_dns_failure_uses_parent_peer(site):
    setup = """
import socket
def fail(*args, **kwargs):
    raise socket.gaierror
socket.getaddrinfo = fail
"""
    url = site.url.replace("127.0.0.1", "unavailable.invalid")
    with child(site, setup=setup, url=url, peer="127.0.0.1"):
        eventually(lambda: site.calls)
        assert site.calls[0][3] == url.split("//")[1]


def test_live_pipe_failed_heartbeats_keep_current_leases(site, client):
    leases = owners(client, site.wid, 2)
    first, second = leases
    with child(site, setup="scope['INTERVAL']=.35", retrying={first: leases[first]}) as p:
        eventually(lambda: site.calls)
        for _ in range(10):
            write(p, snapshot(site, retrying={second: leases[second]}))
            time.sleep(.09)
        stamps = [t for t, *_ in site.calls]
        assert len(stamps) >= 3 and all(b - a >= .25 for a, b in zip(stamps, stamps[1:])), stamps
        assert all(b["retrying"] == {second: leases[second]} and b["beat"]["stall_s"] == 0
                   for _, _, b, _ in site.calls[1:])


def test_old_generation_renews_without_replacing_leader(client, site):
    ((tid, owner),) = owners(client, site.wid).items()
    before = s.get_task(tid)["lease_expires_at"]
    assert register(client, code_generation="new") == site.wid
    report = dict(stall_s=50, mem_level="critical", swap_mb=3072)
    heartbeat(client, site.wid, beat=report, code_generation="old", retrying={tid: owner})
    assert s.get_task(tid)["lease_expires_at"] > before
    assert not worker_row(client, site.wid)["slow"]
    heartbeat(client, site.wid, beat=report, code_generation="new")
    assert worker_row(client, site.wid)["slow"]["stall_s"] == 50
    heartbeat(client, site.wid, beat=dict(report, stall_s=70), code_generation="old")
    assert worker_row(client, site.wid)["slow"]["stall_s"] == 50
