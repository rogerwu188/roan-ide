"""Process-local hints from completed sparse checkouts. Never a source of Git objects or authority."""
import os
import stat
import threading
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple


class _Verified(NamedTuple):
    generation: tuple
    scope: str
    source: str
    commit: str
    ids: frozenset[str]


# One set per mirror. Bound memory across projects, including a worker serving many one-off sources.
_MAX_FILES = 65536
_MAX_MIRRORS = 32
_verified = OrderedDict()
_grown = {}      # mirror -> (its generation now, earlier ones it still holds everything of)
_guard = threading.Lock()


def generation(mirror: Path):
    """Sample under the mirror lock, before our fetch and again after it.

    Cleanup/recreation changes the store identity. Repacking, slimming and external
    pack additions change the pack directory. A loose blob can still disappear
    inside an existing shard, so checkout must always handle a miss.
    """
    try:
        objects = mirror / "objects"
        repo, store, packs = mirror.stat(), objects.stat(), (objects / "pack").stat()
        return (repo.st_dev, repo.st_ino, store.st_dev, store.st_ino, store.st_ctime_ns,
                packs.st_dev, packs.st_ino, packs.st_ctime_ns)
    except OSError:
        return None


def previous(mirror, scope, source):
    current = generation(mirror)
    with _guard:
        entry = _verified.get(mirror)
        if entry:
            if (_covers(mirror, entry.generation, current)
                    and (entry.scope, entry.source) == (scope, source)):
                return entry.ids
            del _verified[mirror]
    return frozenset()


def remember(mirror, stamp, scope, source, sha, wanted):
    """Publish only after successful materialization. A late writer cannot bless a different store."""
    if stamp is None or len(wanted) > _MAX_FILES or not covers(mirror, stamp, generation(mirror)):
        return
    ids = frozenset(wanted.values())
    with _guard:
        _verified[mirror] = _Verified(stamp, scope, source, sha, ids)
        _verified.move_to_end(mirror)
        while len(_verified) > _MAX_MIRRORS or sum(len(v.ids) for v in _verified.values()) > _MAX_FILES:
            _verified.popitem(last=False)


def forget(mirror):
    with _guard:
        _verified.pop(mirror, None)
        _grown.pop(mirror, None)


def grew(mirror, before, after):
    """Under the mirror lock: between these two the worker only added packs. What was there then is there now."""
    with _guard:
        if None in (before, after) or before[:4] != after[:4]:
            _grown.pop(mirror, None)
        elif before != after:
            now, earlier = _grown.get(mirror, (before, ()))
            _grown[mirror] = after, ((*earlier, before) if now == before else (before,))[-256:]


def _covers(mirror, stamp, current):
    if stamp is None or current is None:
        return False
    now, earlier = _grown.get(mirror, (None, ()))
    return stamp == current or (now == current and stamp in earlier)


def covers(mirror, stamp, current) -> bool:
    """Whether everything seen in the mirror at stamp is still to be expected there."""
    with _guard:
        return _covers(mirror, stamp, current)


def extend(mirror, stamp, scope, source, sha, wanted):
    """More files known to be there (another branch's), beside those of the last checkout. Under the mirror lock."""
    ids = previous(mirror, scope, source) | set(wanted.values())
    remember(mirror, stamp, scope, source, sha, {oid: oid for oid in ids})


# Even a WILLNEED hint can block under severe memory pressure. Never wait
# behind one, nor let a backlog of speculative readers outlive their tasks.
_reading = threading.Lock()


@contextmanager
def read_ahead(mirror):
    """Overlap bounded index reads with authorization and resolution, without extending the lock."""
    stop = threading.Event()
    if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_WILLNEED") and _reading.acquire(False):
        directory = None
        try:
            # Pin the verified pack directory. A late reader must not follow a
            # replacement path after cleanup, even if this checkout has finished.
            directory = os.open(mirror / "objects/pack", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            threading.Thread(target=_advise, args=(directory, stop), daemon=True).start()
        except (OSError, RuntimeError):
            if directory is not None:
                os.close(directory)
            _reading.release()
    try:
        yield
    finally:
        stop.set()


def _advise(directory, stop):
    try:
        with os.scandir(directory) as entries:
            indexes = []
            for entry in entries:
                if stop.is_set() or entry.name == "multi-pack-index":
                    return
                if entry.name.endswith(".idx") and entry.is_file(follow_symlinks=False):
                    indexes.append(entry.name)
                    if len(indexes) > 512:
                        return
        if len(indexes) < 32:
            return
        budget = 16 << 20
        for name in indexes:
            if stop.is_set() or not budget:
                return
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                st = os.fstat(fd)
                if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= budget:
                    os.posix_fadvise(fd, 0, st.st_size, os.POSIX_FADV_WILLNEED)
                    budget -= st.st_size
            finally:
                os.close(fd)
    except OSError:
        pass  # Git alone decides whether the pack is usable.
    finally:
        os.close(directory)
        _reading.release()
