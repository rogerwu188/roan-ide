"""The node the tests run.

A `node` on the PATH may be a launcher that only works with the real HOME (pip's nodejs-wheel script imports a package
from ~/.local, version managers read their settings there), and conftest.py gives the tests an empty HOME. So the program
itself is found first, with the environment pytest was started in, and put on the PATH of the tests.
"""
import os
import shutil
import subprocess
from pathlib import Path

NOT_RUN = "翻译和文案检查"   # the tests marked page_words; adapters/evidence.py reads the line made by not_run()


def resolve(candidates):
    """-> (the real program of the first candidate that starts, "") or (None, why the last one did not)."""
    why = "没有找到 node"
    for name in filter(None, candidates):
        try:
            run = subprocess.run([name, "-p", "process.execPath"], stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            why = f"node 启动不了（{type(exc).__name__}）"
            continue
        program = run.stdout.strip()
        if run.returncode == 0 and os.path.isfile(program):
            return program, ""
        why = "node 启动不了（" + ((run.stderr.strip().splitlines() or ["没有输出"])[-1])[:200] + "）"
    return None, why


def install(directory: Path, packaged):
    """Put a working node first on this process's PATH. -> "" or why there is none."""
    program, why = resolve([packaged, shutil.which("node")])
    if program:
        directory.mkdir()
        (directory / "node").symlink_to(program)      # node alone: npm and npx stay what they were
        os.environ["PATH"] = str(directory) + os.pathsep + os.environ.get("PATH", os.defpath)
    return why


def not_run(count, why):
    return f"没有运行：{NOT_RUN} {count} 条 · {why}"
