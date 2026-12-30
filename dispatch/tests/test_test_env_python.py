"""an earlier change test_env: the repository's .python-version picks the Python, and a failed install names the package and
the constraint (2026-12-18: every receipt said only "requirements.txt: No solution found", fastapi needs 3.11)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from worker import deps  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

UV_OUT = """error: No solution found when resolving dependencies
  cause: Because the requested Python version (>=3.10) does not satisfy Python>=3.11 and fastapi==0.167.0 depends on Python>=3.11, we can conclude that fastapi==0.167.0 cannot be used.
         And because you require fastapi==0.167.0, we can conclude that your requirements are unsatisfiable.

hint: The `--python-version` value (>=3.10) includes Python versions that are not supported by your dependencies (e.g., fastapi==0.167.0 only supports >=3.11). Consider using a higher `--python-version` value.
"""

PIP_OUT = """ERROR: Ignored the following versions that require a different python version: 0.167.0 Requires-Python >=3.11
ERROR: Could not find a version that satisfies the requirement fastapi==0.167.0 (from versions: 0.1.0, 0.1.1)
ERROR: No matching distribution found for fastapi==0.167.0
"""


def test_python_version_file(tmp_path):
    assert deps.python_version_file(tmp_path) == 0
    for text, want in (("3.11\n", 11), ("3.12.4\n", 12), ("cpython@3.13\n", 13), ("# x\n3.11\n", 11), ("pypy\n", 0)):
        (tmp_path / ".python-version").write_text(text)
        assert deps.python_version_file(tmp_path) == want, text
    (tmp_path / "requirements.txt").write_text("x\n")
    (tmp_path / ".python-version").write_text("3.11\n")
    assert deps.min_minor(deps.find_files(tmp_path), tmp_path) == 11
    assert deps.min_minor(deps.find_files(tmp_path)) == 0          # without the checkout: as before


def test_python_version_link_out_is_ignored(tmp_path):
    out = tmp_path / "outside"
    out.write_text("3.99\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".python-version").symlink_to(out)
    assert deps.python_version_file(repo) == 0


def test_this_repository_needs_311():
    # requirements.txt pins fastapi / uvicorn / mcp releases that only support Python >= 3.11
    assert deps.python_version_file(ROOT) >= 11


def test_failure_names_package_and_constraint():
    d = deps._last(UV_OUT)
    assert d.startswith("fastapi==0.167.0 需要 Python>=3.11"), d
    assert "No solution found" in d
    p = deps._last(PIP_OUT)
    assert "Requires-Python >=3.11" in p and "fastapi==0.167.0" in p, p
    assert deps._last("error: something else") == "error: something else"
