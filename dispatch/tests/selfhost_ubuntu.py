"""Disposable Ubuntu container drill. No apt, pip, external traffic, or host service access.

Mount the repository read-only and three signed releases (1.0.1 through 1.0.3) under
/packages/{1,2,3}, plus the raw Ed25519 public key at /packages/public. Run in a fresh
Ubuntu container with --network none and set ROAN_DISPOSABLE_TEST=1. Requires Python
and OpenSSL 3. Only the package manager, service manager and ACME are simulated.
"""
import base64
import json
import os
import platform
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy/selfhost"))
import bootstrap
import ctl
import onboarding
from support import BACKUPS, BASE, CURRENT, ETC, OPT, SITE, UNITS, Problem, read, version

PACKAGES = Path("/packages")
RELEASE = 1
REQUESTS = []
ACTIONS = []


class FakeMain(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        assert self.path == "/v1/site-link/activate"
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        REQUESTS.append(body)
        assert set(body) == {"code", "hostname", "public_key", "version"}
        assert len(base64.b64decode(body["public_key"])) == 32
        assert body["code"] == "once" and body["hostname"] == "my.example.org"
        assert body["version"] == "1.0.1"
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(dict(site="alpha", instance="one", hostname=body["hostname"],
                                         key_id="key1", server_time_ns=123)).encode())

    def do_GET(self):
        if self.path == "/healthz":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            return
        path = PACKAGES / str(RELEASE) / self.path.lstrip("/")
        self.send_response(200)
        self.end_headers()
        with path.open("rb") as stream:
            shutil.copyfileobj(stream, self.wfile)


def serve_once(port, action):
    with HTTPServer(("127.0.0.1", port), FakeMain) as server:
        server.timeout = 5
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        try:
            return action()
        finally:
            thread.join()
            time.sleep(0.05)  # Let the kernel release the second PID before the next call.


def fake_systemctl(*args):
    ACTIONS.append(args)
    if args == ("start", "roan-setup"):
        with ctl.account():
            assert os.geteuid() != 0
            onboarding.start()
            with closing(sqlite3.connect(SITE / "data/runtime.db")) as db:
                for table in ("workers", "tasks", "events", "sessions"):
                    db.execute(f"CREATE TABLE {table}(id INTEGER)")
                db.execute("INSERT INTO tasks VALUES(1)")
                db.commit()
    if args == ("start", "roan-site") and version() == "1.0.3":
        with ctl.account():
            with closing(sqlite3.connect(SITE / "data/runtime.db")) as db:
                db.execute("DROP TABLE tasks")
            (SITE / "server.env").write_text("BROKEN=1\n")
        raise subprocess.CalledProcessError(1, args)


def fail(fn, key):
    try:
        fn()
    except Problem as exc:
        assert exc.args[0] == key, exc
    else:
        raise AssertionError(key)


def tasks():
    with closing(sqlite3.connect(SITE / "data/runtime.db")) as db:
        return db.execute("SELECT * FROM tasks").fetchall()


def drill():
    global RELEASE
    assert (os.getenv("ROAN_DISPOSABLE_TEST") == "1" and Path("/.dockerenv").exists()
            and bootstrap.supported() and not any(p.exists() for p in (BASE, OPT, ETC, BACKUPS, ctl.CLI)))
    print(platform.freedesktop_os_release()["PRETTY_NAME"])
    os.umask(0o077)
    key = (PACKAGES / "public").read_bytes().hex()
    url = "http://127.0.0.1:18890"
    original = bootstrap.fetch
    health = ctl.healthy

    def fetch(*a, **kw):
        return serve_once(18890, lambda: original(*a, **kw))

    def simulated_packages(*args, **kwargs):
        if args[0][0] == "apt-get":
            return
        return run(*args, **kwargs)

    for port in (80, 443):
        with socket.socket() as sock:
            sock.bind(("0.0.0.0", port))
            sock.listen()
            fail(bootstrap.check_ports, "ports")
    print("occupied 80/443 OK")
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        fail(lambda: bootstrap.manifest(url, key, tmp), "network")
        print("network disabled OK")
        run = subprocess.run
        with patch.object(bootstrap, "fetch", fetch), patch.object(onboarding, "fetch", fetch), \
                patch.object(ctl, "dependencies"), patch.object(subprocess, "run", simulated_packages), \
                patch.object(ctl, "systemctl", fake_systemctl), patch.object(onboarding, "certificate"), \
                patch.object(ctl, "healthy", lambda **kw: serve_once(8790, health)):
            fail(lambda: bootstrap.manifest(url, "00" * 32, tmp), "verify")
            meta = bootstrap.manifest(url, key, tmp)
            fail(lambda: bootstrap.unpack(url, dict(meta, sha256="f" * 64), tmp, tmp / "bad"), "verify")
            bootstrap.unpack(url, meta, tmp, tmp / "release")
            ctl.ROOT = tmp / "release"
            onboarding.ROOT = CURRENT
            print("signature, checksum, unpack OK")
            args = ctl.parse(["install", "--source", url, "--key", key, "--main", url,
                              "--domain", "my.example.org", "--code", "once",
                              "--admin", "admin@example.org", "--mail-from", "mail@example.org"])
            ctl.install(args)
            ctl.install(args)
            assert len(REQUESTS) == 1 and version() == "1.0.1"
            assert "User=roan-self" in (UNITS / "roan-site.service").read_text()
            assert not (ETC / "setup.json").exists()
            assert "once" not in (SITE / "server.env").read_text()
            assert "AGENT_RUNTIME_SITE_MODE=self" in (SITE / "server.env").read_text()
            for name in ("site.key", "activation.json", "server.env", "data/runtime.db"):
                info = (SITE / name).stat()
                assert info.st_mode & 0o777 == 0o600 and info.st_uid != 0
            print("install, repeat, fake activation, modes OK")
            cfg = read(ctl.SETTINGS)
            RELEASE = 2
            ctl.upgrade(cfg, check=True)
            assert read(ctl.STATUS)["latest"] == "1.0.2" and version() == "1.0.1"
            ctl.upgrade(cfg, requested=True)
            assert version() == "1.0.2" and tasks() == [(1,)]
            print("upgrade OK")
            RELEASE = 3
            fail(lambda: ctl.upgrade(cfg), "rollback")
            assert version() == "1.0.2" and tasks() == [(1,)]
            assert "BROKEN" not in (SITE / "server.env").read_text()
            assert len(list(BACKUPS.glob("upgrade-*"))) == 2
            print("failed start, database and program rollback OK")
            with ctl.account():
                old = BACKUPS / "daily-20000101T000000Z-01234567.tar.gz"
                old.touch()
                os.utime(old, (1, 1))
                file = SITE / "data/files/example.txt"
                file.write_text("original")
            ctl.command(ctl.parse(["backup"]), cfg)
            assert not old.exists()
            archive = next(BACKUPS.glob("daily-*"))
            with tarfile.open(archive) as tar:
                assert set(tar.getnames()) == {"server.env", "runtime.db", "index.json"}
            with ctl.account(), closing(sqlite3.connect(SITE / "data/runtime.db")) as db:
                db.execute("DELETE FROM tasks")
                db.commit()
            ctl.command(ctl.parse(["restore", str(archive)]), cfg)
            assert tasks() == [(1,)] and file.read_text() == "original"
            print("backup, retention, restore OK")
            ctl.command(ctl.parse(["export"]), cfg)
            archive = next(BACKUPS.glob("export-*"))
            with tarfile.open(archive) as tar:
                assert "site.key" not in tar.getnames() and "data/files/example.txt" in tar.getnames()
            file.write_text("modified")
            ctl.command(ctl.parse(["import", str(archive)]), cfg)
            assert file.read_text() == "original" and tasks() == [(1,)]
            print("export, import OK")
            ctl.uninstall(False, "en")
            assert not OPT.exists() and not ctl.CLI.exists() and tasks() == [(1,)] and archive.exists()
            ctl.install(args)
            assert len(REQUESTS) == 1
            ctl.uninstall(True, "en")
            assert not any(p.exists() for p in (OPT, ETC, BASE, BACKUPS))
            print("uninstall, reinstall, purge OK")


if __name__ == "__main__":
    drill()
