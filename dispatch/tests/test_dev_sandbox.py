"""开发/测试单的沙箱（Maintainer 2026-12-14）：带 repo 的任务可开本机端口、只连 GitHub/pypi/npm；其他任务照旧无网络。"""
import asyncio
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adapters import claude_code, codex, codex_stream
from common import config

DOMAINS = ["github.com", "pypi.org", "registry.npmjs.org"]

def test_claude():
    plain = claude_code.task_settings("/tmp/x")
    assert "network" not in plain["sandbox"] and plain["sandbox"]["allowUnsandboxedCommands"] is False
    dev = claude_code.task_settings("/tmp/x", "", DOMAINS)
    assert dev["sandbox"]["network"] == {"allowedDomains": DOMAINS, "allowLocalBinding": True}
    assert dev["sandbox"]["enabled"] and dev["sandbox"]["allowUnsandboxedCommands"] is False
    for d in ("WebFetch", "Bash(git push:*)", "Bash(curl:*)", "Read(~/.ssh/**)", "Read(~/.claude/**)"):
        assert d in dev["permissions"]["deny"], d            # credentials and push stay closed

def test_codex(tmp_path, monkeypatch):
    monkeypatch.setitem(codex._PROFILES, config.get(codex.CodexAdapter.bin_env), False)
    a = codex.CodexAdapter(lambda *x: None)
    cmd = a.command(str(tmp_path), None)
    assert "sandbox_workspace_write.network_access=false" in cmd
    a.dev_domains = DOMAINS
    cmd = a.command(str(tmp_path), None)
    assert "sandbox_workspace_write.network_access=true" in cmd and "features.network_proxy.enabled=true" in cmd
    dom = next(c for c in cmd if c.startswith("features.network_proxy.domains="))
    assert '"github.com" = "allow"' in dom and "workspace-write" in cmd
    assert not any("danger" in c or "bypass" in c for c in cmd)

def test_defaults():
    assert config.DEFAULTS["AGENT_RUNTIME_DEV_SANDBOX"] == "1"
    for h in ("github.com", "pypi.org", "files.pythonhosted.org", "registry.npmjs.org"):
        assert h in config.DEFAULTS["AGENT_RUNTIME_DEV_DOMAINS"]


def test_codex_profile_hides_credentials(tmp_path, monkeypatch):
    a = codex.CodexAdapter(lambda *x: None)
    a.dev_domains = DOMAINS
    monkeypatch.setitem(codex._PROFILES, config.get(a.bin_env), True)
    cmd = a.command(str(tmp_path), None)
    assert "--sandbox" not in cmd and 'default_permissions="ar_dev"' in cmd and "features.network_proxy=true" in cmd
    fs = next(c for c in cmd if c.startswith("permissions.ar_dev.filesystem="))
    for p in ("~/.ssh", "~/.codex/auth.json", "~/.config/gh", "~/.git-credentials", "~/.config/agent-runtime"):
        assert f'"{p}" = "deny"' in fs, p
    assert '"github.com" = "allow"' in next(c for c in cmd if c.startswith("permissions.ar_dev.network.domains="))


@pytest.mark.parametrize("resume", [None, "thread"])
def test_offline_profile_hides_worker_files(tmp_path, monkeypatch, resume):
    a = codex.CodexAdapter(AsyncMock())
    monkeypatch.setitem(codex._PROFILES, config.get(a.bin_env), True)
    custom = tmp_path / 'worker "two".env'
    monkeypatch.setattr(config, "ENV_FILE", custom)
    cmd = a.command(str(tmp_path), resume)
    for args in (cmd, codex_stream.command(cmd)):
        assert "--sandbox" not in args and 'default_permissions="ar_dev"' in args
        assert 'permissions.ar_dev.extends=":workspace"' in args
        assert "permissions.ar_dev.network.enabled=false" in args
        assert not any("network_proxy" in v or ".domains=" in v for v in args)
        fs = next(v for v in args if v.startswith("permissions.ar_dev.filesystem="))
        for path in ("~/.config/agent-runtime", "~/.ssh", str(custom.resolve())):
            assert f'{json.dumps(path)} = "deny"' in fs
    rpc = codex_stream.Turn(a, cmd, resume)
    assert "sandbox" not in rpc.options
    rpc.send = AsyncMock()
    rpc.prompt = "test"
    response = {"thread": {"id": "thread"}, "approvalPolicy": "never"}
    for sandbox in ({"type": "dangerFullAccess"}, {"type": "workspaceWrite", "networkAccess": True}):
        with pytest.raises(ValueError, match="thread settings"):
            asyncio.run(rpc.receive({"id": 2, "result": dict(response, sandbox=sandbox)}))
    rpc.send.assert_not_awaited()
    response["sandbox"] = {"type": "workspaceWrite", "networkAccess": False}
    asyncio.run(rpc.receive({"id": 2, "result": response}))
    rpc.send.assert_awaited_once()


def test_profile_opt_out_does_not_enable_network(tmp_path, monkeypatch):
    a = codex.CodexAdapter(None)
    monkeypatch.setitem(codex._PROFILES, config.get(a.bin_env), True)
    monkeypatch.setenv("AGENT_RUNTIME_CODEX_DENY_SECRETS", "0")
    cmd = a.command(str(tmp_path), None)
    assert cmd[cmd.index("--sandbox") + 1] == "workspace-write"
    assert "sandbox_workspace_write.network_access=false" in cmd


def test_codex_version_check_uses_clean_environment(monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "synthetic")
    monkeypatch.setenv("GH_TOKEN", "synthetic")
    monkeypatch.setattr(codex, "_PROFILES", {})
    seen = []

    def version(args, **kwargs):
        seen.append(kwargs["env"])
        return subprocess.CompletedProcess(args, 0, "codex-cli 0.177.4")

    monkeypatch.setattr(subprocess, "run", version)
    assert codex.profiles_supported("fake-codex")
    assert not {"AGENT_RUNTIME_WORKER_TOKEN", "GH_TOKEN"}.intersection(seen[0])


def _home(tmp_path, monkeypatch):
    home = (tmp_path / "home").resolve()
    (home / ".config/agent-runtime").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    return home


def test_settings_file_inside_a_hidden_folder_is_not_named_again(tmp_path, monkeypatch):
    # codex on Linux hid the folder first and then failed on the file in it. No session could start.
    home = _home(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "ENV_FILE", home / ".config/agent-runtime/env")
    assert codex.denied_paths() == codex.SECRET_PATHS and "~/.config/agent-runtime" in codex.SECRET_PATHS


def test_settings_file_elsewhere_or_behind_a_link_stays_hidden(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    outside = tmp_path.resolve() / "elsewhere.env"
    outside.write_text("A=1")
    monkeypatch.setattr(config, "ENV_FILE", outside)
    assert codex.denied_paths()[-1] == str(outside)
    link = home / ".config/agent-runtime/env"
    link.symlink_to(outside)
    monkeypatch.setattr(config, "ENV_FILE", link)
    assert codex.denied_paths()[-1] == str(outside)
    beside = home / ".config/agent-runtime-2/env"        # a similar name is another folder
    monkeypatch.setattr(config, "ENV_FILE", beside)
    assert codex.denied_paths()[-1] == str(beside)
