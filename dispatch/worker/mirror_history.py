"""One-time migration of worker-selected shallow caches without blocking dispatch."""
import asyncio
import filecmp
import os
import re
import signal
import stat
import threading
import time
from contextlib import contextmanager

from worker import prep, prep_cache

BACKFILL_SECONDS = 300    # one cache, download and check included
YIELD_SECONDS = 1         # how soon a running download notices an order
_pending = {}
_guard = threading.Lock()


def schedule(mirror, url):
    # Only prewarm/checkout selects a source. Never learn a network destination
    # from a task's Git config, its alternates, or an arbitrary directory on disk.
    if prep.GIT_DEPTH <= 0 and (mirror / "shallow").is_file():
        with _guard:
            _pending[mirror] = url


@contextmanager
def _try_lock(mirror):
    lock = prep._lock(mirror)
    if not lock.acquire(False):
        raise BlockingIOError
    try:
        with prep.mirror_file_lock(mirror):
            yield
    finally:
        lock.release()


def _verify_cache(mirror, url, ctx):
    if not prep._bare_cache(mirror) or mirror.parent.is_symlink():
        raise ValueError("invalid cache")
    source = prep._marker(mirror, "ar-prep-source")
    if source:
        prep._check_source(mirror, url, ctx)
    else:
        # Explicit sampleproject/ mirrors have a fixed, worker-chosen URL and no origin.
        from worker import sparse_prep
        if (url != sparse_prep.URL or mirror != sparse_prep.mirror_dir(mirror.parent.parent)
                or prep._origin(mirror) is not None):
            raise ValueError("unbound cache")
    return source


def _snapshot(mirror, url, ctx):
    source = _verify_cache(mirror, url, ctx)
    shallow = mirror / "shallow"
    st = shallow.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 8 << 20:
        raise ValueError("invalid boundary")
    objects = (mirror / "objects").stat()
    return (mirror.stat().st_ino, objects.st_dev, objects.st_ino, source, prep._scope(mirror), shallow.read_bytes())


def _download(stage, url, tips, ctx):
    """Empty bare repository, no haves, no shallow boundary, no task config."""
    caps = set()
    if prep._git(["ls-remote", url, "HEAD"], cwd=stage, capabilities=caps, ctx=ctx)[0] or "filter" not in caps:
        raise ValueError("no filter")
    if prep._git(["init", "-q", "--bare", "--template=", str(stage)], ctx=ctx)[0]:
        raise ValueError("init failed")
    with prep._object_list(tips) as stream:
        if prep._git(["fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--filter=blob:none",
                      "--stdin", url], cwd=stage, stdin=stream, ctx=ctx)[0]:
            raise ValueError("download failed")
    # Require all the requested commit and tree chains, not just the tips.
    with prep._object_list(tips) as stream:
        if ((stage / "shallow").exists() or
                prep._git(["rev-list", "--quiet", "--objects", "--filter=blob:none", "--missing=error",
                           "--stdin"], cwd=stage, stdin=stream, ctx=ctx)[0]):
            raise ValueError("incomplete history")


def _install(stage, mirror, *, repair=False, ctx=None):
    # Link only self-contained Git packs, index last. A crash or conflict before
    # removing shallow leaves the old cache usable. Backfill never replaces packs.
    packs = list((stage / "objects/pack").glob("pack-*.pack"))
    if not packs:
        raise ValueError("no pack")
    size = 0
    for pack in packs:
        if not re.fullmatch(r"pack-[0-9a-f]{40}\.pack", pack.name):
            raise ValueError("invalid pack")
        for suffix in (".promisor", ".pack", ".idx"):
            src = pack.with_suffix(suffix)
            dest = mirror / "objects/pack" / src.name
            try:
                os.link(src, dest)
                size += src.stat().st_size
            except FileExistsError:
                if not stat.S_ISREG(dest.lstat().st_mode):
                    raise ValueError("invalid pack target")
                if suffix == ".promisor" or filecmp.cmp(src, dest, shallow=False):
                    continue
                # Only repair a positively corrupt, same-name copy. Keep its
                # inode available for existing readers and later inspection.
                idx = dest.with_suffix(".idx")
                if (not repair or dest.stat().st_nlink != 1 or idx.is_symlink()
                        or not prep._git(["verify-pack", str(idx)], cwd=mirror, ctx=ctx)[0]
                        or prep._git(["verify-pack", str(src.with_suffix(".idx"))], cwd=stage, ctx=ctx)[0]):
                    raise ValueError("conflicting pack")
                os.link(dest, mirror / f"ar-damaged-{time.time_ns()}-{dest.name}")
                os.replace(src, dest)
                size += dest.stat().st_size
    return size


def repair(mirror, url, oid, ctx, *, blobs=()):
    """One retry at the authorized OID under the caller's lock. Never move the refs."""
    with prep._timed(ctx, "拉取基线"):
        prep_cache.forget(mirror)
        try:
            _verify_cache(mirror, url, ctx)
            with prep._private_stage(mirror.parent, ".init-") as (stage, fd):
                _download(stage, url, [oid], ctx)
                if blobs:
                    prep._fetch_blobs(stage, url, sorted(set(blobs)), ctx)
                if not os.path.samestat(os.fstat(fd), stage.lstat()):
                    raise ValueError("stage replaced")
                _install(stage, mirror, repair=True, ctx=ctx)
        except ValueError:
            raise prep.PrepError("REPO_FETCH_FAILED", "无法补齐镜像基线对象") from None


class _Idle(prep.Ctx):
    """The Git commands of a backfill, ended within seconds of an order's arrival."""

    def __init__(self, seconds, idle):
        super().__init__(seconds)
        self.idle, self.yielded, self.over = idle, False, threading.Event()

    def check(self):
        if self.yielded:
            raise BlockingIOError
        super().check()

    def watch(self):
        while not self.over.wait(YIELD_SECONDS):
            if not self.yielded and (self.left() <= 0 or not self.idle()):
                self.yielded = True
            if self.yielded and (child := self.child) is not None and child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)    # its own group; the thread in _communicate reaps it
                except (ProcessLookupError, PermissionError):
                    pass


@contextmanager
def idle_commands(seconds, idle):
    """Bound even a blocked read from an idle Git child's output pipe."""
    ctx = _Idle(seconds, idle)
    watcher = threading.Thread(target=ctx.watch, name="mirror-history", daemon=True)
    watcher.start()
    try:
        yield ctx
    except (ValueError, prep.PrepError):
        if ctx.yielded:
            raise BlockingIOError from None
        raise
    finally:
        ctx.over.set()
        watcher.join()


def backfill(mirror, url, idle=lambda: True):
    """Network and graph traversal take no mirror lock. Losing a race, or an order arriving, means retry later."""
    with idle_commands(BACKFILL_SECONDS, idle) as ctx:
        return _backfill(mirror, url, idle, ctx)


def _backfill(mirror, url, idle, ctx):
    with _try_lock(mirror):
        snapshot = _snapshot(mirror, url, ctx)
    tips = snapshot[-1].decode("ascii").splitlines()
    if not tips or not all(re.fullmatch("[0-9a-f]{40}", oid) for oid in tips):
        raise ValueError("invalid shallow tips")
    with prep._private_stage(mirror.parent, ".init-") as (stage, fd):
        _download(stage, url, tips, ctx)
        if not idle():
            raise BlockingIOError
        with _try_lock(mirror):
            if (not os.path.samestat(os.fstat(fd), stage.lstat()) or _snapshot(mirror, url, ctx) != snapshot
                    or (mirror / "shallow.lock").exists() or (mirror / "gc.pid").exists()):
                raise BlockingIOError
            ctx.check()
            if not idle():
                raise BlockingIOError
            size = _install(stage, mirror)
            ctx.check()
            prep_cache.forget(mirror)
            (mirror / "shallow").unlink()
            return size


async def loop(worker, log):
    def idle():
        return not (worker.stopping or worker.cleanup_held() or worker.parallel_work()
                    or worker.peer_tasks() or worker.cleanup_policy or worker.maintenance)

    retry = {}
    while not worker.stopping:
        await asyncio.sleep(30)
        with _guard:
            jobs = list(_pending.items())
        for mirror, url in jobs:
            if not idle():
                break
            if retry.get(mirror, 0) > time.monotonic():
                continue
            try:
                if await asyncio.to_thread((mirror / "shallow").exists):
                    started = time.monotonic()
                    size = await asyncio.to_thread(backfill, mirror, url, idle)
                    log(f"mirror history: {mirror.name} +{size} bytes in {time.monotonic()-started:.1f}s")
                with _guard:
                    if _pending.get(mirror) == url:
                        _pending.pop(mirror)
                retry.pop(mirror, None)
            except BlockingIOError:
                continue
            except Exception as exc:
                retry[mirror] = time.monotonic() + 3600
                log(f"mirror history: {mirror.name} kept shallow ({type(exc).__name__}), retry in 1h")
