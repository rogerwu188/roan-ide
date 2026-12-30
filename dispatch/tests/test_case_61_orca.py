"""Orca as a controlling agent. Orca runs the local claude / codex CLIs, which read their own MCP
configuration; the Orca client type issues keys whose client_app is Orca and connect.sh --client orca writes
Claude Code and/or Codex configuration depending on which commands are installed.

  .venv/bin/python tests/test_case_61_orca.py   (or python -m pytest tests/test_case_61_orca.py)

Part A in-process (FastAPI TestClient): CONNECT_CLIENTS, connect code -> key -> client_app=Orca.
Part B the real connect.sh with temporary HOME and fake commands: only claude / only codex / neither.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "server/static/connect.sh"
ADMIN = {"Authorization": "Bearer orca-test-admin"}
LOCAL = {"Host": "127.0.0.1:8787"}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "orca-test-admin")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    from fastapi.testclient import TestClient
    from server import app as s
    db = s.DB(str(tmp_path / "test.db"))
    monkeypatch.setattr(s, "db", db)
    client = TestClient(s.app)
    try:
        yield s, client
    finally:
        client.close()
        if s.db is not db:
            s.db.conn.close()
        db.conn.close()


def test_connect_clients_has_orca():
    from server import app as s
    assert s.CONNECT_CLIENTS["orca"] == {"label": "Orca", "client": "desktop", "app": "Orca"}


def test_connect_code_key_client_app_is_orca(runtime):
    s, c = runtime
    opts = c.get("/v1/connect/options", headers=ADMIN | {"Host": "agents.example-public.test"}).json()
    assert any(x["id"] == "orca" and x["label"] == "Orca" and x["command"] for x in opts["client_types"])

    r = c.post("/v1/connect", headers=ADMIN | LOCAL,
               json={"name": "Orca 电脑", "kind": "submitter", "client_type": "orca", "instance": "agents"})
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["client_type"] == "orca" and created["client_type_label"] == "Orca"

    chk = c.post("/v1/connect/claim", headers=LOCAL, json={"code": created["code"]}, params={"check": 1})
    assert chk.status_code == 200 and chk.json()["client_type"] == "orca" and "key" not in chk.json()
    sh = c.post("/v1/connect/claim", headers=LOCAL, json={"code": created["code"]}, params={"format": "sh"}).text
    assert "AR_CLIENT_TYPE=orca\n" in sh and "AR_CLIENT_LABEL=Orca\n" in sh and "AR_INSTANCE=agents\n" in sh

    r = c.post("/v1/connect/claim", headers=LOCAL, json={"code": created["code"]})
    assert r.status_code == 200, r.text
    key = r.json()["key"]
    auth = {"Authorization": "Bearer " + key}
    me = c.get("/v1/me", headers=auth).json()
    assert (me["name"], me["client"], me["app"]) == ("Orca 电脑", "desktop", "Orca")
    t = c.post("/v1/tasks", headers=auth, json={"prompt": "hello"})
    assert t.status_code in (200, 201), t.text
    assert (t.json()["submitter"], t.json()["client"], t.json()["client_app"]) == ("Orca 电脑", "desktop", "Orca")
    row = s.db.one("SELECT client, app, client_type FROM client_keys WHERE id=?", r.json()["client_id"])
    assert (row["client"], row["app"], row["client_type"]) == ("desktop", "Orca", "orca")


def _bare_bin(tmp: Path) -> Path:
    bare = tmp / "bin-bare"
    bare.mkdir()
    for tool in ("bash", "curl", "sed", "head", "awk", "date", "cp", "chmod", "mkdir", "mv", "dirname", "uname",
                 "grep", "cat", "rm", "env"):
        (bare / tool).symlink_to(shutil.which(tool))
    return bare


def _with(bare: Path, tmp: Path, name: str, body: str) -> Path:
    d = tmp / ("bin-" + name)
    shutil.copytree(bare, d, symlinks=True)
    exe = d / name
    exe.write_text("#!/bin/sh\n" + body + "\n")
    exe.chmod(0o755)
    return d


def _run(bindir: Path, home: Path, key: str, instance: str = "lab", client: str = "orca"):
    return subprocess.run(
        [str(bindir / "bash"), str(SCRIPT), "--server", "https://example.org", "--client", client,
         "--instance", instance],
        env={"HOME": str(home), "PATH": str(bindir), "ROAN_KEY": key},
        text=True, capture_output=True, timeout=60)


def test_orca_client_only_claude(tmp_path):
    key = "ark_c_" + "a" * 32
    home = tmp_path / "home"
    home.mkdir()
    bindir = _with(_bare_bin(tmp_path), tmp_path, "claude",
                   'printf "%s\\n" "$*" >> "$HOME/claude-calls.txt"\necho "added with header $*"')
    p = _run(bindir, home, key)
    out = p.stdout + p.stderr
    assert p.returncode == 0, out
    assert key not in out and "Bearer" not in out
    calls = (home / "claude-calls.txt").read_text().splitlines()
    assert calls[0] == "mcp remove --scope user lab"
    assert calls[1] == f"mcp add --scope user --transport http lab https://example.org/mcp --header Authorization: Bearer {key}"
    assert not (home / ".codex").exists()
    assert "已接入 Orca。在 Orca 里新开的 Claude Code / Codex 会话即可用 lab 的派单工具；已开的会话需重开。" in out


def test_orca_client_only_codex(tmp_path):
    key = "ark_c_" + "b" * 32
    home = tmp_path / "home"
    home.mkdir()
    bindir = _with(_bare_bin(tmp_path), tmp_path, "codex",
                   'if [ "$1" = mcp ] && [ "$2" = get ]; then echo "http_headers: Authorization"; exit 0; fi\n'
                   'touch "$HOME/codex-called"')
    p = _run(bindir, home, key)
    out = p.stdout + p.stderr
    assert p.returncode == 0, out
    assert key not in out and "Bearer" not in out
    f = home / ".codex/config.toml"
    t = tomllib.loads(f.read_text())
    srv = t["mcp_servers"]["lab"]
    assert srv["url"] == "https://example.org/mcp"
    assert srv["http_headers"]["Authorization"] == "Bearer " + key
    assert (f.stat().st_mode & 0o777) == 0o600
    assert not (home / "claude-calls.txt").exists()
    assert "已接入 Orca。在 Orca 里新开的 Claude Code / Codex 会话即可用 lab 的派单工具；已开的会话需重开。" in out


def test_orca_client_neither(tmp_path):
    key = "ark_c_" + "c" * 32
    home = tmp_path / "home"
    home.mkdir()
    p = _run(_bare_bin(tmp_path), home, key)
    out = p.stdout + p.stderr
    assert p.returncode == 1
    assert "Orca 需要本机装 Claude Code 或 Codex" in out
    assert key not in out and list(home.iterdir()) == []


if __name__ == "__main__":
    tmp = Path(tempfile.mkdtemp(prefix="ar-std61-"))
    os.environ["AGENT_RUNTIME_DB"] = str(tmp / "test.db")
    sys.exit(pytest.main([__file__, "-q"]))
