"""The test run itself must never reach a live worker on this machine (see tests/conftest.py)."""
import os
import subprocess
import sys
from pathlib import Path

from conftest import ISOLATED_HOME


def test_no_production_settings_or_home():
    from common import config
    assert Path.home() == ISOLATED_HOME
    assert Path(config.DEFAULTS["AGENT_RUNTIME_WORK_ROOT"]).is_relative_to(ISOLATED_HOME)
    assert not Path(os.environ["AGENT_RUNTIME_ENV_FILE"]).exists()


def test_missing_work_root_falls_back_inside_the_isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path / "not-there"))
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "dummy")
    from worker import main
    monkeypatch.setattr(main, "available", lambda _: ["codex"])
    monkeypatch.setattr(main, "resolve_programs", lambda: {})
    w = main.Worker()
    assert w.work_root_warning and w.work_root.is_relative_to(ISOLATED_HOME)
    assert w.procs.path.is_relative_to(ISOLATED_HOME)


def test_worker_subprocesses_inherit_the_isolation():
    out = subprocess.run([sys.executable, "-c", "from pathlib import Path; print(Path.home())"],
                         env=dict(os.environ), capture_output=True, text=True, check=True).stdout.strip()
    assert Path(out) == ISOLATED_HOME
