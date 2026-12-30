"""Gemini CLI as a controlling agent."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "server/static/connect.sh"
KEY = "ark_c_" + "a" * 32
CODE = "ecc_" + "b" * 32
SUCCESS = "已接入 Gemini CLI。新开 gemini 会话即可用 lab 的派单工具。"


def test_gemini_connect_and_submit(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "gemini-test-admin")
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    from fastapi.testclient import TestClient
    from server import app as s

    assert s.CONNECT_CLIENTS["gemini"] == {"label": "Gemini CLI", "client": "cli", "app": "Gemini CLI"}
    db = s.DB(str(tmp_path / "test.db"))
    monkeypatch.setattr(s, "db", db)
    client = TestClient(s.app, base_url="http://127.0.0.1:8787")
    try:
        created = client.post("/v1/connect", headers={"Authorization": "Bearer gemini-test-admin"},
                              json={"name": "派单终端", "kind": "submitter", "client_type": "gemini", "instance": "lab"})
        assert created.status_code == 201, created.text
        claim = client.post("/v1/connect/claim", json={"code": created.json()["code"]})
        assert claim.status_code == 200
        auth = {"Authorization": "Bearer " + claim.json()["key"]}
        task = client.post("/v1/tasks", headers=auth, json={"prompt": "hello"})
        assert task.status_code in (200, 201), task.text
        assert (task.json()["client"], task.json()["client_app"]) == ("cli", "Gemini CLI")
    finally:
        client.close()
        db.conn.close()


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name in ("bash", "node", "sed", "head", "uname", "dirname", "mkdir", "date", "cp", "chmod"):
        (binaries / name).symlink_to(shutil.which(name))
    for name in ("gemini", "npx"):
        (binaries / name).symlink_to(shutil.which("true"))
    return {"HOME": str(home), "PATH": str(binaries), "ROAN_KEY": KEY}


def run(env, *args):
    result = subprocess.run(["bash", str(SCRIPT), "--server", "https://example.org", "--instance", "lab", *args],
                            env=env, text=True, capture_output=True, timeout=30)
    output = result.stdout + result.stderr
    assert "Bearer" not in output and "ark_c_" not in output
    return result


def entry(key):
    return {"httpUrl": "https://example.org/mcp", "headers": {"Authorization": "Bearer " + key}}


def test_gemini_replace_and_backup(env):
    path = Path(env["HOME"]) / ".gemini/settings.json"
    path.parent.mkdir()
    keep = {"command": "other"}
    path.write_text(json.dumps({"theme": "dark", "mcpServers": {"other": keep}}))
    for count, key in enumerate((KEY, "ark_c_" + "c" * 32), 1):
        before = path.read_bytes()
        result = run(dict(env, ROAN_KEY=key), "--client", "gemini")
        assert result.returncode == 0, result.stderr
        assert SUCCESS in result.stdout
        assert json.loads(path.read_text()) == {"theme": "dark", "mcpServers": {"other": keep, "lab": entry(key)}}
        backups = list(path.parent.glob("settings.json.bak-*"))
        assert len(backups) == count and before in [b.read_bytes() for b in backups]
        assert all(f.stat().st_mode & 0o777 == 0o600 for f in [path, *backups])


def test_gemini_auto_config(env, tmp_path):
    custom = tmp_path / "custom home"
    (Path(env["HOME"]) / ".cursor").mkdir()
    result = run(dict(env, GEMINI_CLI_HOME=str(custom)), "--auto")
    assert result.returncode == 0, result.stderr
    assert json.loads((custom / "settings.json").read_text()) == {"mcpServers": {"lab": entry(KEY)}}
    assert (Path(env["HOME"]) / ".cursor/mcp.json").exists()
    assert not (Path(env["HOME"]) / ".gemini").exists()


def test_gemini_preflight_before_claim(env, tmp_path):
    binaries = Path(env["PATH"])
    (binaries / "gemini").unlink()
    result = run(env, "--client", "gemini")
    assert result.returncode == 1 and "需要 Gemini CLI" in result.stderr
    curl = binaries / "curl"
    curl.write_text("""#!/bin/sh
echo AR_CLIENT_TYPE=gemini
echo AR_INSTANCE=lab
echo AR_SERVER_URL=https://example.org
case "$*" in
  *check=1*) echo check >> "$PATH/requests" ;;
  *) echo claim >> "$PATH/requests"; echo "AR_KEY=$ROAN_KEY" ;;
esac
echo 200
""")
    curl.chmod(0o700)
    result = run(env, "--code", CODE)
    assert result.returncode == 1 and "需要 Gemini CLI" in result.stderr
    assert not list(Path(env["HOME"]).iterdir())
    assert (binaries / "requests").read_text().splitlines() == ["check"]

    (binaries / "gemini").symlink_to(shutil.which("true"))
    result = run(env, "--code", CODE)
    assert result.returncode == 0 and SUCCESS in result.stdout
    assert (binaries / "requests").read_text().splitlines() == ["check", "check", "claim"]
    assert json.loads((tmp_path / "home/.gemini/settings.json").read_text()) == {"mcpServers": {"lab": entry(KEY)}}


def test_gemini_invalid_settings(env):
    path = Path(env["HOME"]) / ".gemini/settings.json"
    path.parent.mkdir()
    path.write_text('{"mcpServers": [1]}')
    result = run(env, "--client", "gemini")
    assert result.returncode == 1
    assert path.read_text() == '{"mcpServers": [1]}'
    assert list(path.parent.iterdir()) == [path]
