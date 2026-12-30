"""Tests skip fsync where libeatmydata exists; the order's own git keeps it."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import nosync

TESTS = Path(__file__).parent


@pytest.fixture
def root(tmp_path):
    lib = tmp_path / "usr/lib/x86_64-linux-gnu/libeatmydata.so"
    lib.parent.mkdir(parents=True)
    lib.touch()
    return tmp_path / "usr"


def test_plan(root, tmp_path):
    argv, main = ["python", "-m", "pytest", "-q"], "/env/site-packages/pytest/__main__.py"
    got, env = nosync.plan({"A": "1", "LD_PRELOAD": "x.so"}, argv, main, root, "linux")
    assert got == argv and env["A"] == "1" and env["LD_PRELOAD"] == f"x.so {root}/lib/x86_64-linux-gnu/libeatmydata.so"
    assert nosync.plan({}, ["python", "/env/bin/pytest"], "/env/bin/pytest", root, "linux")
    assert nosync.plan({}, argv, main, tmp_path / "none", "linux") is None      # not installed
    assert nosync.plan({}, argv, main, root, "darwin") is None
    assert nosync.plan({}, ["python", "tool.py"], "/x/tool.py", root, "linux") is None
    for env in ({nosync.DONE: "1"}, {nosync.KEEP: "1"}, {"PYTEST_XDIST_WORKER": "gw0"},
                {"LD_PRELOAD": "libeatmydata.so"}):
        assert nosync.plan(env, argv, main, root, "linux") is None


@pytest.mark.skipif(not sys.platform.startswith("linux") or not nosync.library(), reason="libeatmydata not installed")
@pytest.mark.parametrize("extra,loaded", [({}, True), ({nosync.KEEP: "1"}, False)])
def test_only_the_pytest_process_tree(tmp_path, extra, loaded):
    for name in ("conftest.py", "nosync.py", "node_tool.py"):
        shutil.copy(TESTS / name, tmp_path / name)
    (tmp_path / "test_x.py").write_text(
        "import os, subprocess, sys\n"
        "def test_x():\n"
        "    child = subprocess.check_output([sys.executable, '-c', 'print(open(\"/proc/self/maps\").read())'], text=True)\n"
        "    print('LOADED', 'libeatmydata' in open('/proc/self/maps').read(), 'libeatmydata' in child)\n"
        "    assert 0\n")
    env = {k: v for k, v in os.environ.items() if k not in ("LD_PRELOAD", nosync.DONE, nosync.KEEP)}
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_x.py"], cwd=tmp_path,
                       env=env | extra | {"PYTHONPATH": str(TESTS.parent)}, capture_output=True, text=True, timeout=100)
    assert p.returncode == 1 and f"LOADED {loaded} {loaded}" in p.stdout and p.stdout.count("1 failed") == 1, p.stdout
    assert "LD_PRELOAD" not in env
