"""How many uploads run at once: at most TASK_LANES for one order, MACHINE_LANES for the whole machine.

A lane is a lock on one of MACHINE_LANES empty files shared by worker processes, including across an upgrade.
The kernel releases it on process exit. Use the host lock directory even for workers with different homes."""
import fcntl
import os
import stat
import time
from pathlib import Path

TASK_LANES = 4
MACHINE_LANES = 6
WAIT_S = 0.2


class Stopped(Exception):
    """The upload was given up while it waited."""


def folder() -> Path:
    if path := os.environ.get("AGENT_RUNTIME_UPLOAD_LANES_DIR"):
        return Path(path).expanduser()
    for root in (Path("/run/lock"), Path("/Users/Shared")):
        if root.is_dir():
            return root
    return Path.home() / ".config/agent-runtime/upload-lanes"


def _open(path):
    # No task data or credentials. Other accounts need only read access to lock the same inode.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        fd = os.open(path, flags)
    else:
        try:
            os.fchmod(fd, 0o644)  # a private umask must not give the next worker a separate set of lanes
        except OSError:
            os.close(fd)
            raise
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("not a lock file")
    return os.fdopen(fd, "rb")


def _try(where: Path):
    where.mkdir(mode=0o700, parents=True, exist_ok=True)
    for n in range(MACHINE_LANES):
        f = _open(where / f"sampleproject-output-{n}.lock")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            f.close()
        except BaseException:
            f.close()
            raise
    return None


def take(stopped):
    """Block only in the upload pool. If locking fails, retry through the upload's normal outage budget.
    A per-process fallback would allow every worker on the machine to spend all six lanes independently."""
    where = folder()
    while not stopped():
        lane = _try(where)
        if lane:
            return lane
        time.sleep(WAIT_S)
    raise Stopped
