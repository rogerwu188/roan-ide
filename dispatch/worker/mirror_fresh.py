"""Keep the mirrors of the last hour's orders at the remote's latest commits, so that an order finds nothing left to
download (docs/spare-checkout.md). An order still asks the remote itself, every time: what is here only saves the transfer.

The question and the download need no lock: they go into a private repository beside the mirror. Only linking the new
packs and moving the branches is done under the mirror's lock, which is tried and never waited for behind an order. An
order that begins ends the running Git command within a second. AGENT_RUNTIME_MIRROR_FRESH=0 switches it off."""
import asyncio
import json
import os
import re
import stat
import threading
import time
from pathlib import Path

from worker import mempressure, mirror_history, pace, prep, prep_cache, spares

SWITCH = "AGENT_RUNTIME_MIRROR_FRESH"
NOTES, TURN = "ar-orders", "ar-fresh"     # in the mirror: which branches orders began from, and whose turn it is
EVERY_S = 90
USED_S = 3600
BRANCHES = 4
LIMIT_S = 120
RETRY_S = 900
# Everything here runs at the lowest priority. The machine with the most orders is the one that needs it: 示例工位, at 3 to 5
# per processor nearly always, had 33 of 49 seconds of an order's start in GitHub (12-25).
BUSY_LOAD = 8.0         # per processor
BUSY_IO = 40            # percent of the time in which everybody waits for the disk
INSTALL_S = 3
PACKS_MAX = 1000


def enabled() -> bool:
    return (os.environ.get(SWITCH) or "1").strip().lower() not in ("0", "false", "no", "off")


def _times(mirror: Path) -> dict:
    """{branch: when orders began from it within the last hour}"""
    now = time.time()
    return {name: found for name, times in spares._read(mirror / NOTES).items()
            if name.startswith("refs/heads/") and prep.REF_RE.fullmatch(name) and ".." not in name
            and isinstance(times, list)
            and (found := [t for t in times if isinstance(t, (int, float)) and now - USED_S < t <= now])}


def note(mirror: Path, branch: str) -> None:
    """Under the mirror's lock: an order began from this branch."""
    try:
        times = _times(mirror)
        times[branch] = [*times.get(branch, ()), time.time()][-50:]
        spares._write(mirror / NOTES, times)
    except OSError:
        pass


def shared(mirror: Path, branch: str) -> bool:
    """More than one order's: the default branch, or used twice within the last hour."""
    return (len(_times(mirror).get(branch, ())) > 1
            or prep._git(["symbolic-ref", "--quiet", "HEAD"], cwd=mirror) == (0, branch))


def branches(mirror: Path) -> list:
    times = _times(mirror)
    return sorted(times, key=lambda name: (-len(times[name]), -times[name][-1]))[:BRANCHES]


def busy(root: Path) -> bool:
    """The machine has no room for this now. Running orders alone are no reason: they mostly wait for a model."""
    try:
        if os.getloadavg()[0] > BUSY_LOAD * (os.cpu_count() or 1):
            return True
    except OSError:
        pass
    return ((pace.io_pressure() or 0) > BUSY_IO or spares.short_of_room(root)
            or mempressure.read_level()["level"] != mempressure.OK)


def _boundary(repo: Path) -> set:
    try:
        path = repo / "shallow"
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("invalid boundary")
        return set(path.read_text().split())
    except FileNotFoundError:
        return set()


def _identity(mirror: Path, url: str, ctx) -> tuple:
    """Which cache this is, and that it still belongs to this source."""
    source, scope = mirror_history._verify_cache(mirror, url, ctx), prep._scope(mirror)
    if not source or not scope:
        raise ValueError("unbound cache")
    return source, scope, mirror.stat().st_ino, (mirror / "objects").stat().st_ino


def refresh(mirror: Path, idle=lambda: True) -> list:
    """One round for one mirror -> the branches that were moved. BlockingIOError: gave way, or somebody else is at it."""
    names = branches(mirror)
    if not names or len(list((mirror / "objects/pack").glob("*.pack"))) > PACKS_MAX:
        return []
    turn = spares._flock(mirror / TURN)
    if turn is None:
        raise BlockingIOError
    low = pace.LOW.set(True)
    try:
        with mirror_history.idle_commands(LIMIT_S, idle) as ctx:
            return _refresh(mirror, names, idle, ctx)
    finally:
        pace.LOW.reset(low)
        os.close(turn)


def _refresh(mirror, names, idle, ctx) -> list:
    url = prep._origin(mirror)
    if not url:
        raise ValueError("no origin")
    same = _identity(mirror, url, ctx)
    caps = set()
    rc, out = prep._git(["ls-remote", url, *names], timeout=60, ctx=ctx, capabilities=caps)
    if rc or "filter" not in caps:
        raise ValueError("remote not available" if rc else "no filter")
    tips = {name: oid for oid, name in re.findall(r"^([0-9a-f]{40})\t(\S+)$", out, re.M) if name in names}
    old = {name: prep._resolve(mirror, name, ctx) for name in tips}
    new = {name: oid for name, oid in tips.items() if old[name] and old[name] != oid}
    if not new:
        return []
    with prep._private_stage(mirror.parent, ".init-") as (stage, fd):
        if prep._git(["init", "-q", "--bare", "--template=", str(stage)], ctx=ctx)[0]:
            raise ValueError("init failed")
        (stage / "objects/info").mkdir(exist_ok=True)
        (stage / "objects/info/alternates").write_text(str((mirror / "objects").resolve()) + "\n")
        boundary = _boundary(mirror)
        if boundary:
            (stage / "shallow").write_text("".join(oid + "\n" for oid in sorted(boundary)))
        for i, oid in enumerate(sorted({v for v in old.values() if v})):        # what the remote need not send again
            prep._update(stage, f"refs/heads/have-{i}", oid, ctx)
        # The commits just named, not the branches: those may have moved on, and the next round is soon enough.
        if prep._git(["fetch", "--no-tags", "--no-recurse-submodules", "--filter=blob:none",
                      *(["--depth=1"] if boundary else []), url, *sorted(set(new.values()))],
                     cwd=stage, timeout=LIMIT_S, ctx=ctx, stage="提前拉取")[0]:
            raise ValueError("download failed")
        known, files = prep_cache.previous(mirror, same[1], same[0]), {}
        for oid in sorted(set(new.values())):
            files.update((blob, blob) for blob in prep._selection(stage, oid, (), ctx).values())
            missing = prep._missing_blobs(stage, oid, {b: b for b in files if b not in known}, ctx) \
                if files.keys() - known else []
            prep._fetch_blobs(stage, url, missing, ctx)
        if any(p.is_dir() and re.fullmatch("[0-9a-f]{2}", p.name) for p in (stage / "objects").iterdir()):
            raise ValueError("loose objects")
        until = time.monotonic() + INSTALL_S
        while True:
            ctx.check()
            if not idle():
                raise BlockingIOError
            try:
                with mirror_history._try_lock(mirror):
                    if not os.path.samestat(os.fstat(fd), stage.lstat()) or _identity(mirror, url, ctx) != same:
                        raise ValueError("cache changed")
                    return _install(stage, mirror, old, new, same, files, boundary, ctx)
            except BlockingIOError:
                if time.monotonic() > until:
                    raise
                time.sleep(0.1)


def _install(stage, mirror, old, new, same, files, boundary, ctx) -> list:
    """Under the mirror's lock, some milliseconds. Packs first, then the boundary, the branches last: ended anywhere in
    between, the mirror is a complete one that merely has a few objects more."""
    added, cut = _boundary(stage) - boundary, _boundary(mirror)
    if added and not cut:       # it was completed meanwhile: a cut here would hide its history
        raise ValueError("history changed")
    before = prep_cache.generation(mirror)
    if any((stage / "objects/pack").glob("pack-*.pack")):
        mirror_history._install(stage, mirror)
    if added:
        tmp = mirror / "ar-shallow.tmp"
        tmp.write_text("".join(oid + "\n" for oid in sorted(cut | added)))
        os.replace(tmp, mirror / "shallow")
    after = prep_cache.generation(mirror)
    prep_cache.grew(mirror, before, after)
    moved = []
    source, scope = same[:2]
    for name, advertised in new.items():
        if prep._resolve(mirror, name, ctx) != old[name]:
            continue                    # an order was faster
        oid = prep._resolve(mirror, advertised + "^{commit}", ctx)
        if oid != advertised:
            continue
        prep._update(mirror, "refs/runtime/base/" + old[name], old[name], ctx)
        prep._update(mirror, name, oid, ctx)
        # This exact tip was advertised upstream and installed under the same
        # source and scope. A subsequent SHA hit won't ask the remote again.
        prep._checkout_base(mirror, scope, source, oid, advertised)
        moved.append(name)
    prep_cache.extend(mirror, after, same[1], same[0], next(iter(new.values())), files)
    return moved


class Keeper:
    def __init__(self, root: Path, log=lambda text: None):
        self.root, self.log, self.stop, self.retry = root, log, threading.Event(), {}

    def step(self, free) -> None:
        def idle():
            return not self.stop.is_set() and not prep.orders and free()
        try:
            for mirror in sorted((self.root / prep.MIRRORS).glob("*.git")):
                if mirror.is_symlink() or time.monotonic() < self.retry.get(mirror, 0) or not branches(mirror):
                    continue
                if not idle() or busy(self.root):
                    return
                began = time.monotonic()
                try:
                    if moved := refresh(mirror, idle):
                        self.log(f"mirror kept fresh: {mirror.name} {len(moved)} branches in {time.monotonic() - began:.1f}s")
                except BlockingIOError:
                    continue
                except Exception as exc:        # never worth a failure anywhere else; an order asks the remote itself
                    self.retry[mirror] = time.monotonic() + RETRY_S
                    self.log(f"mirror not kept fresh: {mirror.name} ({type(exc).__name__}), again in 15 min")
        except Exception as exc:
            self.log(f"mirrors not kept fresh: {type(exc).__name__}")


async def loop(worker, log, free) -> None:
    """free(): this generation takes the orders, and neither a cleanup nor an update is going on."""
    if not enabled():
        return
    keeper = Keeper(Path(worker.work_root), log)
    while True:
        await asyncio.sleep(EVERY_S)
        if not free():
            continue
        thread = threading.Thread(target=keeper.step, args=(free,), daemon=True, name="mirror-fresh")
        thread.start()          # nobody waits for it at exit
        try:
            while thread.is_alive():
                await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            keeper.stop.set()
            raise
