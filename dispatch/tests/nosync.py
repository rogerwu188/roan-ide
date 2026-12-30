"""Test databases and files need not survive a power cut: where libeatmydata is installed, pytest (and what the tests
start) runs with it, so fsync returns at once. On a busy disk each one waits behind everybody else's writes.

Only this pytest process tree: the variable is set by replacing pytest with itself (same pid, same arguments), never in
the order's environment, so git commit and git push there reach the disk as usual. Without the library, off Linux, when
pytest was started from inside another program, or with AR_TESTS_SYNC=1: nothing happens.
"""
import os
import sys
from pathlib import Path

DONE = "AR_TESTS_NOSYNC"   # set in the replacement: never a second one, even if the loader refused the library
KEEP = "AR_TESTS_SYNC"


def library(root=Path("/usr")):
    for pattern in ("lib/*-linux-gnu/libeatmydata.so", "lib64/libeatmydata.so", "lib/libeatmydata.so",
                    "lib/*/libeatmydata.so", "local/lib/libeatmydata.so"):
        for path in sorted(root.glob(pattern)):
            return str(path)
    return None


def plan(environ, argv, main_file, root=Path("/usr"), platform=sys.platform):
    """(argv, environment) of the replacement, or None."""
    if not platform.startswith("linux") or environ.get(DONE) or environ.get(KEEP) == "1":
        return None
    if environ.get("PYTEST_XDIST_WORKER") or "libeatmydata" in environ.get("LD_PRELOAD", ""):
        return None
    main = Path(main_file or "")
    # `pytest` / `py.test` (the console script) or `python -m pytest`; not a program that calls pytest.main()
    if main.name not in ("pytest", "py.test") and not (main.name == "__main__.py" and main.parent.name == "pytest"):
        return None
    lib = library(root)
    if not lib or len(argv) < 2:
        return None
    preload = " ".join(x for x in (environ.get("LD_PRELOAD"), lib) if x)
    return list(argv), {**environ, "LD_PRELOAD": preload, DONE: "1"}


def restart(config, planned, cleanup):
    """In pytest_configure: pytest's capture holds the real stdout until it is stopped."""
    argv, env = planned
    if hasattr(config, "workerinput"):
        return
    capture = config.pluginmanager.getplugin("capturemanager")
    if capture is not None:
        capture.stop_global_capturing()
    sys.stdout.flush()
    sys.stderr.flush()
    cleanup()
    os.execve(sys.executable, [sys.executable, *argv[1:]], env)
