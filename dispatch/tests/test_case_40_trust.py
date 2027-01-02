"""an earlier change 执行器放权: the two switches, and that a task outside them starts exactly as before."""
import asyncio
import json
import shutil
import subprocess
from contextlib import ExitStack
from pathlib import Path

import pytest

from adapters import claude_code, codex, codex_stream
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


@pytest.mark.parametrize("resume", [None, "sess-1"])
def test_codex_cleanup_only_during_full_access_startup(env, resume):
    workdir, _ = env
    a = codex.CodexAdapter(_emit)
    a.trusted = True
    layer = Path(workdir) / ".codex"
    with ExitStack() as a._startup:
        cmd = a.command(workdir, resume)
        for args in (cmd, codex_stream.command(cmd)):
            assert args.count('approval_policy="never"') == 1 and "--trust" not in args
            key = json.dumps(str(Path(workdir).resolve()), ensure_ascii=False)
            assert 'projects={' + key + '={trust_level="trusted"}}' in args
        rule, = (layer / "rules").glob("*.rules")
        assert rule.read_text().strip() == 'prefix_rule(pattern = ["rm", "-f"], decision = "allow")'
        asyncio.run(a._event({"type": "turn.started"}))
        assert not layer.exists()


@pytest.mark.parametrize("flags", [{}, {"trusted": False}, {"trusted": 1}, {"trusted": True, "trial_scope": True},
                                  {"trusted": True, "inbox_read_only": True}, {"trusted": True, "controller_only": True}])
def test_codex_protected_launch_has_no_cleanup_rule(env, flags):
    workdir, mp = env
    mp.setitem(codex._PROFILES, "codex", True)
    a = codex.CodexAdapter(_emit)
    vars(a).update(flags)
    with ExitStack() as a._startup:
        cmd = a.command(workdir, None)
        for args in (cmd, codex_stream.command(cmd)):
            assert not any("danger-full-access" in x or "trust_level" in x or x == "--trust" for x in args)
        assert not (Path(workdir) / ".codex").exists()


def test_codex_launch_failure_and_preexisting_layer(env, tmp_path):
    workdir, mp = env
    layer = Path(workdir) / ".codex"
    a = codex.CodexAdapter(_emit)
    a.trusted = True
    mp.setenv("AGENT_RUNTIME_CODEX_BIN", str(tmp_path / "missing"))
    with pytest.raises(FileNotFoundError):
        asyncio.run(a.submit("test", workdir))
    assert not layer.exists()
    home = tmp_path / "home" / ".codex"
    home.mkdir(parents=True)
    (home / "config.toml").write_text("# keep")
    layer.symlink_to(home, target_is_directory=True)
    with codex.cleanup_rule(workdir) as args:
        assert not args and list(home.iterdir()) == [home / "config.toml"]
    assert layer.is_symlink() and (home / "config.toml").read_text() == "# keep"


def test_codex_never_installs_rules_in_the_user_home(env, tmp_path):
    _, mp = env
    home = tmp_path / "home"
    home.mkdir()
    mp.setenv("HOME", str(home))
    with codex.cleanup_rule(home) as args:
        assert not args and not (home / ".codex").exists()


@pytest.mark.skipif(not shutil.which("codex"), reason="Codex CLI not installed")
def test_real_codex_cleanup_prefix(env, tmp_path):
    workdir, mp = env
    home = tmp_path / "cli"
    home.mkdir()
    mp.setenv("CODEX_HOME", str(home))
    with codex.cleanup_rule(workdir):
        rule, = (Path(workdir) / ".codex/rules").glob("*.rules")
        for flag in ("-f", "-rf"):
            output = subprocess.check_output(["codex", "execpolicy", "check", "-r", str(rule), "--",
                                              "rm", flag, "sample.csv"], cwd=workdir, timeout=10)
            assert (json.loads(output).get("decision") == "allow") is (flag == "-f")
    assert not (home / "rules").exists()
