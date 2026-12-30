"""The worker installs on Python 3.10 (deploy/install-worker.sh). 2026-12-24: 0.5.52 imported tomllib, which 3.10 lacks,
and a machine that was idle switched to it in place and could not start any more."""
import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = [f for d in ("common", "adapters", "worker") for f in sorted((ROOT / d).rglob("*.py"))] + [ROOT / "ar.py"]
NEWER = {"asyncio": {"timeout", "timeout_at", "TaskGroup", "Runner", "Barrier"}, "datetime": {"UTC"},
         "enum": {"StrEnum", "ReprEnum", "verify"}, "hashlib": {"file_digest"}, "contextlib": {"chdir"},
         "itertools": {"batched"}, "typing": {"Self", "Never", "LiteralString", "assert_never", "reveal_type", "override"},
         "builtins": {"ExceptionGroup", "BaseExceptionGroup"}, "logging": {"getLevelNamesMapping", "getHandlerByName"}}
LOAD = """
import importlib, pathlib, sys
if sys.version_info >= (3, 11):
    sys.modules["tomllib"] = None      # what 3.10 answers
root = pathlib.Path(sys.argv[1]); sys.path.insert(0, str(root)); bad = []
for d in ("common", "adapters", "worker"):
    for f in sorted((root / d).rglob("*.py")):
        name = ".".join(f.relative_to(root).with_suffix("").parts).removesuffix(".__init__")
        try: importlib.import_module(name)
        except Exception as e: bad.append(f"{name}: {type(e).__name__} {e}")
print("\\n".join(bad)); sys.exit(bool(bad))
"""


def oldest():
    """A real 3.10 where the machine has one with the worker's only dependency, else this interpreter."""
    for python in (os.environ.get("AGENT_RUNTIME_TEST_PYTHON310"), shutil.which("python3.10")):
        if python and subprocess.run([python, "-c", "import httpx"], capture_output=True).returncode == 0:
            return python
    return sys.executable


def test_every_worker_module_loads(tmp_path):
    done = subprocess.run([oldest(), "-c", LOAD, str(ROOT)], capture_output=True, text=True, timeout=120,
                          cwd=tmp_path, env={**os.environ, "HOME": str(tmp_path)})
    assert done.returncode == 0, done.stdout + done.stderr[-2000:]


def test_nothing_newer_is_named():
    found = []
    for f in FILES:
        tree = ast.parse(f.read_text(encoding="utf-8"), feature_version=(3, 10))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.attr in NEWER.get(node.value.id, ()):
                found.append(f"{f.relative_to(ROOT)}:{node.lineno} {node.value.id}.{node.attr}")
            elif isinstance(node, ast.ImportFrom) and node.module in NEWER:
                found += [f"{f.relative_to(ROOT)}:{node.lineno} {node.module}.{a.name}"
                          for a in node.names if a.name in NEWER[node.module]]
            elif isinstance(node, ast.Name) and node.id in NEWER["builtins"]:
                found.append(f"{f.relative_to(ROOT)}:{node.lineno} {node.id}")
    assert not found


def test_codex_files_read_the_same_without_tomllib():
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib  # pytest dependency on Python 3.10
    from adapters.cli_policy import _tables
    text = '''model = "gpt-6.3-astra"  # main
[agents."code reviewer"]
config_file = "agents/r.toml"
[agents.b]   # second
description = 'd'
'''
    assert _tables(text) == tomllib.loads(text)
