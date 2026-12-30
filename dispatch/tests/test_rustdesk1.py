"""the worker reports RustDesk (installed + ID, never a password); only an admin sees the ID.

  python -m pytest tests/test_rustdesk1.py

All IDs here are fake. The worker part uses a fake `rustdesk` program and a fake RustDesk.toml in tmp_path.
The server integration part needs fastapi (skipped where requirements.txt is not installed); the rules it
relies on (server/remote_desk.py) are tested without it.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server import remote_desk  # noqa: E402
from worker import rustdesk  # noqa: E402

FAKE_ID = "100200300"
SECRET = "Pa55-should-never-leave"
TOML = f"""rendezvous_server = 'rs.example.invalid:21116'
id = '{FAKE_ID}'
password = '{SECRET}'
salt = 'abc123'
key_pair = [[1, 2, 3], [4, 5, 6]]
[options]
permanent-password = '{SECRET}'
"""


def fake_install(tmp_path, monkeypatch, prints: str = ""):
    """A `rustdesk` on PATH whose --get-id prints `prints`, and a RustDesk.toml with a password in it."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "rustdesk"
    exe.write_text(f"#!/bin/sh\n[ \"$1\" = --get-id ] && printf '%s' '{prints}'\n")
    exe.chmod(0o755)
    home = tmp_path / "home"
    (home / ".config/rustdesk").mkdir(parents=True)
    (home / ".config/rustdesk/RustDesk.toml").write_text(TOML)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(home))


# ---------------------------------------------------------------- worker: detection

def test_detect_not_installed(monkeypatch):
    monkeypatch.setattr(rustdesk, "binary", lambda platform=None: None)
    assert rustdesk.detect("linux") == {"installed": False}


def test_detect_id_from_command(tmp_path, monkeypatch):
    fake_install(tmp_path, monkeypatch, prints=FAKE_ID + "\n")
    assert rustdesk.detect("linux") == {"installed": True, "id": FAKE_ID}


def test_detect_id_from_config_never_reads_password(tmp_path, monkeypatch):
    fake_install(tmp_path, monkeypatch, prints="")        # --get-id says nothing (service not running)
    got = rustdesk.detect("linux")
    assert got == {"installed": True, "id": FAKE_ID}
    assert SECRET not in json.dumps(got) and "password" not in json.dumps(got).lower()


def test_detect_installed_without_id_and_errors_are_codes(tmp_path, monkeypatch):
    fake_install(tmp_path, monkeypatch, prints="")
    (Path(os.environ["HOME"]) / ".config/rustdesk/RustDesk.toml").write_text(f"password = '{SECRET}'\n")
    assert rustdesk.detect("linux") == {"installed": True, "error_code": "RUSTDESK_ID_UNAVAILABLE"}
    monkeypatch.setattr(rustdesk, "binary", lambda platform=None: 1 / 0)
    assert rustdesk.detect("linux") == {"installed": False, "error_code": "RUSTDESK_DETECT_FAILED"}


def test_heartbeat_payload_has_rustdesk_and_no_password(tmp_path, monkeypatch):
    """What send_heartbeat adds: {"rustdesk": {...}} only; a detection crash is a code, never an exception."""
    from worker.main import Worker
    fake_install(tmp_path, monkeypatch, prints="")
    stand_in = type("W", (), {})()
    report = asyncio.run(Worker.rustdesk_report(stand_in))
    assert report == {"rustdesk": {"installed": True, "id": FAKE_ID}}
    text = json.dumps(report)
    assert SECRET not in text and "password" not in text.lower() and "salt" not in text and "key" not in text
    broken = type("W", (), {})()
    monkeypatch.setattr(rustdesk, "detect", lambda: 1 / 0)
    assert asyncio.run(Worker.rustdesk_report(broken)) == {
        "rustdesk": {"installed": False, "error_code": "RUSTDESK_DETECT_FAILED"}}


# ---------------------------------------------------------------- server rules (no fastapi needed)

def test_server_clean_drops_password_and_odd_fields():
    got = remote_desk.clean({"installed": True, "id": FAKE_ID, "password": SECRET, "permanent_password": SECRET,
                             "key": "x", "error_code": "lower-case is not a code"})
    assert got == {"installed": True, "id": FAKE_ID}
    assert remote_desk.clean(None) is None and remote_desk.clean("yes") is None     # older worker: keep stored
    assert remote_desk.clean({"installed": False, "id": FAKE_ID}) == {"installed": False}
    assert remote_desk.clean({"installed": True, "id": "1; rm -rf /"}) == {"installed": True}


def test_server_view_id_for_admin_only():
    stored = {"installed": True, "id": FAKE_ID, "at": "2026-12-17T00:00:00Z"}
    admin = remote_desk.view(stored, True, "rd.example.invalid")
    assert admin["rustdesk"] == {"installed": True, "reported": True, "id": FAKE_ID}
    assert admin["id_server"] == "rd.example.invalid" and admin["download_url"].startswith("https://rustdesk.com")
    member = remote_desk.view(stored, False, "rd.example.invalid")
    assert member["rustdesk"] == {"installed": True, "reported": True}
    assert FAKE_ID not in json.dumps(member) and "id_server" not in member
    assert remote_desk.view(None, True)["rustdesk"] == {"installed": False, "reported": False}
    assert "id_server" not in remote_desk.view(stored, True, "")                    # not configured: no line
    assert "id_server" not in remote_desk.view(stored, True, "bad host; <script>")


# ---------------------------------------------------------------- install script

def test_install_script_option():
    sh = (ROOT / "deploy/install-worker.sh").read_text()
    assert "--with-rustdesk) WITH_RUSTDESK=1" in sh and "github.com/repos/rustdesk/rustdesk/releases/latest" in sh
    assert "需要远程进入这台机器时安装 RustDesk：$RUSTDESK_DOWNLOAD" in sh
    assert "--password" not in sh            # never sets a RustDesk password
    assert subprocess.run(["bash", "-n", str(ROOT / "deploy/install-worker.sh")]).returncode == 0


# ---------------------------------------------------------------- the server (needs fastapi)

def test_server_heartbeat_with_and_without_rustdesk(monkeypatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed: the server part runs where requirements.txt is installed")
    if "server.app" in sys.modules:   # the MCP lifespan runs once per process: own process, own DB
        subprocess.run([sys.executable, "-m", "pytest", "-q", __file__ + "::test_server_heartbeat_with_and_without_rustdesk"],
                       cwd=ROOT, check=True)
        return
    tmp = Path(tempfile.mkdtemp(prefix="ar-rustdesk1-"))
    os.environ["AGENT_RUNTIME_DB"] = str(tmp / "t.db")
    os.environ.setdefault("AGENT_RUNTIME_API_KEY", "admin-key-for-rustdesk1")
    monkeypatch.setenv("ROAN_RUSTDESK_SERVER", "rd.example.invalid")
    from common import config
    from server import app as ar
    KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}
    with TestClient(ar.app) as c:
        def add(name):
            code = c.post("/v1/enroll", headers=KEY, json={}).json()["code"]
            tok = c.post("/w/enroll", json={"code": code, "name": name, "host": name}).json()["worker_token"]
            h = {"Authorization": "Bearer " + tok}
            r = c.post("/w/register", headers=h, json={"name": name, "host": name, "adapters": ["codex"]})
            assert r.status_code == 200, r.text
            return r.json()["worker_id"], h
        old, new = add("old-box"), add("new-box")
        assert c.post("/w/heartbeat", headers=old[1], json={"worker_id": old[0]}).json()["ok"]
        r = c.post("/w/heartbeat", headers=new[1], json={"worker_id": new[0], "rustdesk": {
            "installed": True, "id": FAKE_ID, "password": SECRET}})
        assert r.status_code == 200 and r.json()["ok"]
        bad = c.post("/w/heartbeat", headers=old[1], json={"worker_id": old[0], "rustdesk": "garbage"})
        assert bad.status_code == 200 and bad.json()["ok"]      # a bad report never fails the heartbeat
        stored = ar.db.one("SELECT rustdesk FROM workers WHERE id=?", new[0])["rustdesk"]
        assert SECRET not in stored and "password" not in stored
        views = {w["id"]: w for w in c.get("/v1/workers", headers=KEY).json()["workers"]}
        assert views[new[0]]["remote"]["rustdesk"]["id"] == FAKE_ID
        assert views[new[0]]["remote"]["id_server"] == "rd.example.invalid"
        assert views[old[0]]["remote"]["rustdesk"] == {"installed": False, "reported": False}
        assert SECRET not in json.dumps(views) and "rustdesk\": \"" not in json.dumps(views)
        # a member (not an admin): installed, but no ID and no ID server
        email = "member@example.org"
        ar.db.run("INSERT INTO members(project,email,name,role) VALUES(?,?,?,?)", ar.project(), email, "m", "member")
        ar.db.run("INSERT INTO sessions_web(token_hash,project,email,expires_at) VALUES(?,?,?,?)",
                  ar.token_hash("member-tok"), ar.project(), email, ar.now(3600))
        member = {"Cookie": ar.SESSION_COOKIE + "=member-tok", "X-AR-Session": "1"}
        r = c.get("/v1/workers", headers=member)
        assert r.status_code in (200, 403), r.text
        mv = r.json().get("workers", []) if r.status_code == 200 else []
        for w in mv:
            assert FAKE_ID not in json.dumps(w) and "id_server" not in (w.get("remote") or {})
