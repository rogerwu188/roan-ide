"""an earlier change 执行器放权: the two switches, and that a task outside them starts exactly as before."""
import asyncio

import pytest

from adapters import claude_code, codex
from common import config, trust


async def _emit(*_):
    return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_CODEX_BIN", "codex")
    monkeypatch.setenv("AGENT_RUNTIME_CLAUDE_BIN", "claude")
    monkeypatch.delenv("AGENT_RUNTIME_TRUST_MODE", raising=False)
    (tmp_path / "t1").mkdir()
    return str(tmp_path / "t1"), monkeypatch


def test_default_and_two_switches(env):
    _, mp = env
    assert config.DEFAULTS["AGENT_RUNTIME_TRUST_MODE"] == "internal" and trust.machine_mode() == "internal"
    assert trust.task_mode({"trusted": True}) == ("internal", "")
    assert trust.task_mode({"trusted": False}) == ("sandbox", "project")
    assert trust.task_mode({}) == ("sandbox", "project")              # an old server sends no field
    assert trust.task_mode({"trusted": 1}) == ("sandbox", "project")  # only a real true counts
    for value in ("sandbox", "", "INTERNALS", "yes"):
        mp.setenv("AGENT_RUNTIME_TRUST_MODE", value)
        assert trust.task_mode({"trusted": True}) == ("sandbox", "machine")
    mp.setenv("AGENT_RUNTIME_TRUST_MODE", " Internal ")
    assert trust.task_mode({"trusted": True}) == ("internal", "")


def commands(workdir, trusted, dev, new_codex, mp):
    mp.setattr(codex, "profiles_supported", lambda _b: new_codex)
    out = []
    for cls in (codex.CodexAdapter, claude_code.ClaudeCodeAdapter):
        a = cls(_emit)
        if trusted is not None:
            a.trusted = trusted
        a.dev_domains = dev
        cmd = a.command(workdir, None)
        settings = a.settings_file.read_text() if getattr(a, "settings_file", None) else ""
        out.append((cmd, settings))
    return out


def test_sandbox_is_unchanged(env):
    """Not trusted starts with the very same arguments and rules as a worker that never heard of 放权."""
    workdir, mp = env
    for dev in (None, ["github.com", "pypi.org"]):
        for new_codex in (False, True):
            before = commands(workdir, None, dev, new_codex, mp)
            assert commands(workdir, False, dev, new_codex, mp) == before
            (cx, _), (cl, rules) = before
            assert "danger-full-access" not in cx and "--dangerously-skip-permissions" not in cl
            assert "--settings" in cl and '"enabled": true' in rules


def test_trusted_is_full_access(env):
    workdir, mp = env
    for new_codex in (False, True):
        (cx, _), (cl, _) = commands(workdir, True, ["github.com"], new_codex, mp)
        assert cx[:5] == ["codex", "exec", "--json", "--sandbox", "danger-full-access"]
        assert not any("network" in x or "permissions" in x for x in cx)
        assert "--dangerously-skip-permissions" in cl and "--settings" not in cl and "acceptEdits" not in cl
    a = codex.CodexAdapter(_emit)
    a.trusted = True
    assert a.command(workdir, "sess-1")[-2:] == ["resume", "sess-1"]
