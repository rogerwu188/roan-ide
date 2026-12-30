"""an earlier change (installer): without --python, install-worker.sh picks the first Python >= 3.10 of
python3.13/3.12/3.11/3.10 on PATH, ~/.local/share/uv/python/*/bin/python3, then python3, and says which.

  .venv/bin/python tests/test_fix3_install_python.py

Runs the real script with --print-python (resolve the python, print it, exit; nothing installed)
against fake python binaries on a throwaway PATH and HOME.
"""
import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "install-worker.sh"
TMP = Path(tempfile.mkdtemp(prefix="ar-fix3py-"))


def fake(path: Path, version: str) -> Path:
    """A 'python' that prints its version for the -c probe ('' = broken: prints nothing, exits 1)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = f"echo {version}\n" if version else "exit 1\n"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def run(case: str, path_bins: dict, uv: dict = None, args: list = None, env_python: str = None):
    d = TMP / case
    bindir, home = d / "bin", d / "home"
    for name, ver in path_bins.items():
        fake(bindir / name, ver)
    bindir.mkdir(parents=True, exist_ok=True)
    for name, ver in (uv or {}).items():
        fake(home / ".local/share/uv/python" / name / "bin/python3", ver)
    home.mkdir(parents=True, exist_ok=True)
    env = {"PATH": str(bindir), "HOME": str(home)}
    if env_python:
        env["PYTHON"] = env_python
    p = subprocess.run(["/bin/bash", str(SCRIPT), "--name", "t", "--print-python", *(args or [])],
                       env=env, capture_output=True, text=True, timeout=30)
    return p.returncode, (p.stdout + p.stderr).strip(), bindir, home


def test() -> None:
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0

    rc, out, b, _ = run("mac_like", {"python3": "3.9.6", "python3.11": "3.11.4"})
    assert rc == 0 and out == f"[install-worker] using Python 3.11.4: {b}/python3.11", out
    print("python3 3.9.6 + python3.11 on PATH -> python3.11:", out)

    rc, out, b, _ = run("order", {"python3.10": "3.10.2", "python3.12": "3.12.1", "python3.13": "",
                                  "python3": "3.13.0"})
    assert rc == 0 and out.endswith(f"using Python 3.12.1: {b}/python3.12"), out
    print("python3.13 broken, 3.12 and 3.10 present -> python3.12 (order 3.13, 3.12, 3.11, 3.10):", out)

    rc, out, _, h = run("uv", {"python3": "3.9.6"}, uv={"cpython-3.12.8-macos-aarch64-none": "3.12.8"})
    want = f"{h}/.local/share/uv/python/cpython-3.12.8-macos-aarch64-none/bin/python3"
    assert rc == 0 and out.endswith(f"using Python 3.12.8: {want}"), out
    print("only python3 3.9.6 on PATH + a uv python -> the uv one:", out)

    rc, out, b, _ = run("plain", {"python3": "3.10.0"})
    assert rc == 0 and out.endswith(f"using Python 3.10.0: {b}/python3"), out
    print("only python3 3.10.0 -> python3 (3.10 is enough):", out)

    rc, out, b, h = run("none", {"python3": "3.9.6", "python3.10": ""}, uv={"cpython-3.8.20": "3.8.20"})
    assert rc == 1 and "no Python >= 3.10 found" in out and "python3=3.9.6" in out and "pass --python" in out, out
    print("nothing >= 3.10 -> exit 1:", out)

    rc, out, b, _ = run("given_ok", {"python3": "3.9.6", "mypy": "3.11.9", "python3.12": "3.12.1"},
                        args=["--python", "mypy"])
    assert rc == 0 and out.endswith(f"using Python 3.11.9: {b}/mypy (given)"), out
    rc, out, _, _ = run("given_old", {"python3.12": "3.12.1", "old": "3.9.6"}, args=["--python", "old"])
    assert rc == 1 and "old is 3.9.6; need Python >= 3.10" in out, out
    rc, out, b, _ = run("env_python", {"python3.12": "3.12.1", "py311": "3.11.1"}, env_python="py311")
    assert rc == 0 and out.endswith(f"{b}/py311 (given)"), out
    print("--python / $PYTHON given: used as is if >= 3.10, else exit 1 (no fallback)")

    p = subprocess.run(["bash", str(SCRIPT), "--name", "t", "--print-python"], capture_output=True, text=True,
                       env=dict(os.environ))
    assert p.returncode == 0 and "using Python 3." in p.stdout, p.stdout + p.stderr
    print("this machine:", p.stdout.strip())


if __name__ == "__main__":
    test()
    print("example-change installer python test: ok")
