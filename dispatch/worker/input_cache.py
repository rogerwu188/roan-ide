"""Large input files this machine already has, by content: <work root>/.input-cache/<sha256>.

Several orders (and every retry) on one machine often need the same large file. It is downloaded once, checked, and
each task gets a copy of its own: never a link, so whatever a task does to its file cannot reach the shared one. The
content is hashed again while it is copied; a shared file that no longer matches its name is thrown away and
downloaded anew. An unfinished download stays as <sha256>.part and is continued, also by a later order.

A lock per file (held by this process, gone with it) lets the second order wait for the first one's download."""
import contextlib
import fcntl
import os
import re
import shutil
import stat
import time
from pathlib import Path

from common import retention
from worker import cleanup, cleanup_audit

DIR = ".input-cache"
LARGE_BYTES = 64 << 20         # smaller files are downloaded as before
KEEP_BYTES = 10 << 30          # all shared files together
NAME = re.compile(r"[0-9a-f]{64}(\.part)?")


def folder(root: Path):
    """The shared directory, or None when it cannot be used safely (then files are downloaded for one task)."""
    d = root / DIR
    try:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        return d if cleanup.inside(root, d) and d.is_dir() else None
    except OSError:
        return None


@contextlib.contextmanager
def _lock(d: Path, sha: str, wait):
    """wait(): called between tries; raises to give up. Lock files are few (by the first two characters) and stay:
    removing one would let two holders in."""
    fd = os.open(d / f".lock-{sha[:2]}", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                wait()
        yield
    finally:
        os.close(fd)


def lock(d: Path, sha: str, wait):
    return _lock(d, sha, wait)


def plain(path: Path):
    """lstat of an ordinary file nothing else is linked to, else None."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 else None


def held(d: Path, sha: str, size: int) -> int:
    """Bytes of this file already on the machine (whole, or the part that was downloaded)."""
    if (st := plain(d / sha)) and st.st_size == size:
        return size
    st = plain(d / f"{sha}.part")
    return min(st.st_size, size) if st else 0


def drop(path: Path) -> None:
    path.unlink(missing_ok=True)


class _Busy(Exception):
    pass


def _busy():
    raise _Busy


def prune(root: Path, need: int = 0, *, days: float = retention.DAYS, tight: int = cleanup.TIGHT_FREE,
          keep=()) -> int:
    """Remove shared files no order used for `days`, the oldest beyond KEEP_BYTES, and, while the disk has less than
    `tight` (or `need`) free, all of them, the oldest first. One in use is left alone. -> how many went."""
    d = root / DIR
    if not (cleanup.inside(root, d) and d.is_dir()):
        return 0
    found = []
    for p in d.iterdir():
        if NAME.fullmatch(p.name) and p.name[:64] not in keep and (st := plain(p)):
            found.append((st.st_mtime, st.st_size, p))
    found.sort(key=lambda x: x[0])
    total, removed, cutoff = sum(size for _, size, _ in found), 0, time.time() - days * 86400
    for used, size, p in found:
        if used >= cutoff and total <= KEEP_BYTES and shutil.disk_usage(d).free >= max(tight, need):
            break
        try:
            with _lock(d, p.name[:64], _busy):
                if cleanup_audit.ACTIVE.get():
                    cleanup_audit.unlink(p, "input_cache")
                else:
                    drop(p)
        except (_Busy, OSError):
            continue
        total, removed = total - size, removed + 1
    return removed
