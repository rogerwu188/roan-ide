"""Spare checkouts: the files of the ordinary sparse checkout, written before an order needs them (docs/spare-checkout.md).

    <work root>/.spares/                      0700
        lock, maker                           flock: a change of the list below; the one spare being made on this machine
        orders.json                           when orders came, per mirror: how many spares are worth it, what is unused
        <mirror name>~<hex>/                  one spare: alive (flock: somebody uses it), seal.json, tree/
        .making-<mirror name>~<hex>/          the one being made; `claimed` in it: an order waits for it
        .gone-*                               being deleted

An order takes a spare by renaming tree/ into its own task directory (a clone where the file system can: then the spare
stays). The spare's .git is thrown away except for the index, whose digest is in the seal: what Git runs with is always
made afresh, so a taken checkout differs in nothing from a new one. Then the index, every file and every directory are
compared, and Git switches from the spare's commit to the order's, writing only what differs. worker/prep.checkout does
all its own checks as before. Whatever goes wrong here, the order gets an ordinary checkout and one sentence why.

Who may do what is decided by flock alone, so a second generation of the worker, or one that was killed, needs nothing
else: what nobody holds and has no seal is deleted. AGENT_RUNTIME_SPARE_CHECKOUT=0 switches all of it off."""
import asyncio
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import select
import shutil
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from common import disk_goal
from worker import children, git_safe, mempressure, pace, prep, prep_cache, spare_switch
from worker.spare_switch import Unusable

DIR = ".spares"
SWITCH = "AGENT_RUNTIME_SPARE_CHECKOUT"
VERSION = 1
MAKING, GONE = ".making-", ".gone-"
ROOM = disk_goal.RED_LINE + 5 * disk_goal.GB     # below this none is made and those there are go first
SIZE_GUESS = disk_goal.GB                        # of a repository no spare was made of yet
UNUSED_S = 24 * 3600
START_S, LOOK_S = 20, 5          # after the worker's start; between two looks
SETTLE_S = 15                    # after one was taken: that order's own start comes first
FOLLOW_S, FOLLOW_FILES = 600, 20     # idle: how often the remote is asked for new commits, how many files are worth it
NEAR_S = 60                      # idle: how often a spare is compared with what the mirror has by now
OTHERS_N = 3                     # so many orders in a row that no spare fitted: the next ones are made for those
RETRY_S = 900                    # after a failure
TOGETHER_S, TOGETHER_N = 120, 2  # orders this close count as coming together; so often in an hour: one more spare
MAKE_LIMIT_S = 3600
NAP_S, NAPS_MAX_S = 1.0, 600     # between two batches while the disk is behind
BATCH = 500
RACY_S = 2.1                     # an index this much younger than its files settles every comparison by itself
FAR_MIN = 200                    # differences that are always fine


class Stopped(Exception):
    pass


def enabled() -> bool:
    return (os.environ.get(SWITCH) or "1").strip().lower() not in ("0", "false", "no", "off")


def base_of(mirror: Path):
    """Only a mirror of the worker's own cache has spares."""
    return mirror.parent.parent / DIR if mirror.parent.name == prep.MIRRORS else None


# ---------------------------------------------------------------- locks and records

def _flock(path: Path, how=fcntl.LOCK_EX, wait=0.0):
    """An open, locked file, or None when somebody else has it. Never inherited by a child."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    until = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, how | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= until:
                os.close(fd)
                return None
            time.sleep(0.02)
        except BaseException:
            os.close(fd)
            raise


@contextmanager
def _listed(base: Path, wait=5.0):
    """The right to change the list. Held for renames only, never while files are written or read."""
    fd = _flock(base / "lock", wait=wait)
    if fd is None:
        raise Unusable("备用副本清单正忙")
    try:
        yield
    finally:
        os.close(fd)


def _open_base(root: Path) -> Path:
    base = root / DIR
    try:
        base.mkdir(mode=0o700)
    except FileExistsError:
        pass
    st = base.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise Unusable("备用副本目录不可用")
    if st.st_mode & 0o077:
        prep.restrict_directory(base)
    return base


def _read(path: Path) -> dict:
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            data = json.loads(f.read(8 << 20))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: dict) -> None:
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def _note(base: Path, mirror: Path, **changes) -> None:
    """Under _listed: what is known of a mirror's orders. arrived: one more order."""
    data = _read(base / "orders.json")
    row = data.get(mirror.name)
    row = data[mirror.name] = row if isinstance(row, dict) else {}
    if changes.pop("arrived", False):
        now = time.time()
        times = [t for t in row.get("times") or () if isinstance(t, (int, float)) and now - 3600 < t <= now]
        row.update(times=[*times, now][-200:], last=now)
    row.update(changes)
    _write(base / "orders.json", {k: v for k, v in data.items()
                                  if k == mirror.name or (mirror.parent / k).is_dir()})


def _orders(base: Path, mirror: Path) -> dict:
    row = _read(base / "orders.json").get(mirror.name)
    return row if isinstance(row, dict) else {}


def wanted_spares(row: dict, now=None, clones=False) -> int:
    """clones: one more. The last one is not given away but cloned, and that was 15 of the 24 seconds an order on 示例工位
    took to begin (2026-12-25, 45,927 files). The one more shares its blocks and takes hardly any room."""
    now = now or time.time()
    times = sorted(t for t in row.get("times") or () if isinstance(t, (int, float)) and now - 3600 < t <= now)
    return (2 if sum(b - a <= TOGETHER_S for a, b in zip(times, times[1:])) >= TOGETHER_N else 1) + bool(clones)


def _slots(base: Path, mirror=None, prefix="") -> list:
    """Newest first."""
    out = []
    try:
        with os.scandir(base) as entries:
            for e in entries:
                name = e.name[len(prefix):]
                if (e.name.startswith(prefix) and "~" in name and not name.startswith(".")
                        and e.is_dir(follow_symlinks=False)
                        and (mirror is None or name.rpartition("~")[0] == mirror.name)):
                    out.append((e.stat(follow_symlinks=False).st_mtime, Path(e.path)))
    except OSError:
        pass
    return [p for _, p in sorted(out, reverse=True)]


def ready(root: Path, mirror=None) -> list:
    return [p for p in _slots(root / DIR, mirror) if (p / "seal.json").is_file()]


def _delete(paths) -> None:
    paths = [str(p) for p in paths]
    if paths:
        subprocess.run(pace.quiet(["rm", "-rf", "--", *paths]), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, start_new_session=True)


def _set_aside(base: Path, slot: Path):
    """Under _listed: out of the list if nobody uses it -> where it can be deleted."""
    fd = _flock(slot / "alive")
    if fd is None:
        return None
    try:
        gone = base / (GONE + secrets.token_hex(6))
        os.rename(slot, gone)
        return gone
    finally:
        os.close(fd)


def tidy(root: Path, everything=False) -> int:
    """Delete what a killed worker left half made and what no order has wanted for a day. -> how many spares went."""
    from worker import cleanup_audit
    base, out, n = root / DIR, {}, 0
    if base.is_symlink() or not base.is_dir():
        return 0
    now = time.time()
    try:
        with _listed(base):
            out.update((p, p) for p in base.glob(GONE + "*") if not p.is_symlink())
            for slot in _slots(base, prefix=MAKING):
                if gone := _set_aside(base, slot):
                    out[gone] = slot
            for slot in _slots(base):
                mirror = root / prep.MIRRORS / slot.name.rpartition("~")[0]
                seal = _read(slot / "seal.json")
                last = max(_orders(base, mirror).get("last") or 0, seal.get("made") or 0)
                if (everything or seal.get("v") != VERSION or not mirror.is_dir() or not (slot / "tree").is_dir()
                        or not now - UNUSED_S < last <= now + 60):
                    if gone := _set_aside(base, slot):
                        out[gone] = slot
                        n += 1
    except (OSError, Unusable):
        pass
    if cleanup_audit.ACTIVE.get():
        from worker import cleanup
        for gone, original in out.items():
            try:
                with cleanup_audit.removal(original, "spare"):
                    cleanup._force_rmtree(gone)
            except OSError:
                continue
    else:
        _delete(list(out))
    return n


def short_of_room(root: Path, more=0) -> bool:
    return shutil.disk_usage(root).free - more < ROOM


def sweep(root: Path, policy) -> int:
    """One step of the cleanup. Spares go before anything else when the disk is short: they only save time."""
    if policy.dry_run:
        return 0
    return tidy(root, everything=not enabled() or short_of_room(root))


# ---------------------------------------------------------------- what a spare is made of

def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
            raise Unusable("备用副本的索引不是普通文件")
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _rules() -> str:
    return hashlib.sha256("\n".join(prep.sparse_rules(())).encode()).hexdigest()


def _clean(tree: Path, excluded) -> None:
    """The working tree is exactly what its index says, down to the last empty directory."""
    if any(os.path.lexists(tree / name) for name in excluded):
        raise Unusable("备用副本里有不该检出的文件")
    results = {}

    def ask(*args):
        results[args[0]] = prep._git(list(args), cwd=tree, timeout=600)
    # Index entries carry size, times and inode of each file: any later write, replacement or chmod shows.
    second = threading.Thread(target=ask, args=("ls-files", "--others", "--directory", "-z"), daemon=True)
    second.start()
    ask("diff-files", "--name-only", "-z")
    second.join()
    if results.get("diff-files") != (0, ""):
        raise Unusable("备用副本的文件被改过")
    if results.get("ls-files") != (0, ""):
        raise Unusable("备用副本里有多出来的文件")


def _seal(maker, mirror: Path, scope, source, commit, excluded, files, stamp) -> None:
    slot, tree = maker.slot, maker.slot / "tree"
    index = tree / ".git/index"
    # The index is the commit's tree, entry for entry. This also leaves the tree ids in the index, which spare Git
    # reading every tree when it switches. (Files left out of the checkout are not in the mirror: --missing-ok.)
    rc, made = prep._git(["write-tree", "--missing-ok"], cwd=tree)
    if rc or prep._git(["rev-parse", "--verify", commit + "^{tree}"], cwd=tree) != (0, made):
        raise Unusable("备用副本的索引与提交不符")
    # Git takes a file as old as its index for possibly changed and reads it. Later writes still differ in ctime.
    until = index.stat().st_mtime + RACY_S
    while time.time() < until and not maker.claimed():
        maker.check()
        time.sleep(0.05)
    if not maker.claimed():        # an order that waits compares everything itself, right after this
        os.utime(index)
        _clean(tree, excluded)
    st = tree.lstat()
    size = sum((-(-n // 4096) + 0.25) * 4096 for n in files)       # blocks, and about what a directory entry takes
    seal = dict(v=VERSION, mirror=mirror.name, scope=scope, source=source, commit=commit, rules=_rules(),
                index=_digest(index), tree=[st.st_dev, st.st_ino], excluded=sorted(excluded), made=time.time(),
                files=len(files), bytes=int(size), stamp=stamp and list(stamp))
    _write(slot / "seal.json", seal)


def _restat(tree: Path, original: Path) -> None:
    """A clone has the content and the times of the original, but inodes of its own: write them into its index, or Git
    would read every file again. The original is compared with the index first, as _clean does for a renamed one."""
    path = tree / ".git/index"
    data = bytearray(path.read_bytes())
    old, new = os.fsencode(original) + b"/", os.fsencode(tree) + b"/"
    numbers = spare_switch.numbers
    for at, _, skip, name in spare_switch.entries(bytes(data)):
        if skip:
            continue
        a, b = os.lstat(old + name), os.lstat(new + name)
        have = [int.from_bytes(data[at + i:at + i + 4], "big") for i in range(0, 40, 4)]
        was, now = numbers(a), numbers(b)
        if (have[0], have[2], have[5], have[9]) != (was[0], was[2], was[5], a.st_size & 0xffffffff):
            raise Unusable("备用副本的文件被改过")
        if (a.st_mode, a.st_size, was[2:4]) != (b.st_mode, b.st_size, now[2:4]):
            raise Unusable("克隆出的文件与备用副本不同")
        data[at:at + 24] = b"".join(v.to_bytes(4, "big") for v in now)
    data[-20:] = hashlib.sha1(data[:-20]).digest()
    tmp = path.with_name("index.new")
    tmp.write_bytes(data)
    os.replace(tmp, path)


_clones = {}


def can_clone(base: Path) -> bool:
    """Whether this file system shares the blocks of a copied file (APFS, Btrfs, XFS)."""
    dev = base.stat().st_dev
    if dev not in _clones:
        a, b = (base / f".clone-{secrets.token_hex(6)}" for _ in range(2))
        try:
            a.write_bytes(b"x" * 8192)
            _clone(a, b)
            _clones[dev] = b.read_bytes() == a.read_bytes()
        except (OSError, subprocess.SubprocessError):
            _clones[dev] = False
        finally:
            for p in (a, b):
                p.unlink(missing_ok=True)
    return _clones[dev]


def _clone(src: Path, dst: Path) -> None:
    """A file or a whole directory, times and modes included. OSError: not on this file system."""
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.clonefile(os.fsencode(src), os.fsencode(dst), 1):      # CLONE_NOFOLLOW
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        return
    done = subprocess.run(["cp", "-a", "--reflink=always", "--", str(src), str(dst)], stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600)
    if done.returncode:
        raise OSError(errno.ENOTSUP, "no reflink")


# ---------------------------------------------------------------- making one

class _Maker:
    """The spare being made: its directory, whether an order waits for it, whether the worker is ending."""

    def __init__(self, slot: Path, stop=None):
        self.slot, self.stop, self.naps = slot, stop or threading.Event(), 0.0

    def claimed(self) -> bool:
        return os.path.lexists(self.slot / "claimed")

    def check(self) -> None:
        if self.stop.is_set() and not self.claimed():     # one an order waits for is finished
            raise Stopped

    def command(self, args, tree, *, stdin=subprocess.PIPE):
        """Git with the environment of a first checkout; at the lowest priority until an order waits for it."""
        env = prep.fresh_env()

        @contextmanager
        def run():
            with git_safe.command(tree, args, env=env) as (cmd, env2):
                with children.child(cmd if self.claimed() else pace.quiet(cmd), stdin=stdin, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, env=env2) as p:
                    try:
                        yield p
                    except BaseException:
                        children.end(p)
                        raise
        return run()

    def switch(self, tree, *args) -> None:
        with self.command(args, tree, stdin=subprocess.DEVNULL) as p:
            while p.poll() is None:
                self.check()
                time.sleep(0.05)
        if p.returncode:
            raise Unusable("git 无法写出备用副本")

    def write(self, tree, names) -> None:
        """One Git writes the files as their names arrive. When an order comes, that one gets no more names and a
        second one, at the normal priority, writes the rest: nothing is written twice."""
        names, at = [os.fsencode(n) + b"\0" for n in names], 0
        while at < len(names):
            urgent = self.claimed()
            with self.command(["-c", f"checkout.workers={4 if urgent else 1}", "checkout-index", "-u", "-z", "--stdin"],
                              tree) as p:
                fd = p.stdin.fileno()
                os.set_blocking(fd, False)
                while at < len(names) and (urgent or not self.claimed()):
                    self.check()
                    if not urgent:
                        self.rest()
                    chunk = b"".join(names[at:at + BATCH])
                    at += BATCH
                    while chunk:
                        self.check()
                        if select.select([], [fd], [], 0.2)[1]:
                            try:
                                chunk = chunk[os.write(fd, chunk):]
                            except BlockingIOError:
                                pass
                p.stdin.close()
                raised = urgent
                while p.poll() is None:
                    self.check()
                    if not raised and self.claimed():
                        raised = True
                        _raise_io(p.pid)
                    time.sleep(0.02)
            if p.returncode:
                raise Unusable("git 无法写出备用副本")

    def rest(self) -> None:
        """Beside running orders: a pause after each batch while everybody waits for the disk."""
        if self.naps < NAPS_MAX_S and (pace.io_pressure() or 0) > 15:
            self.naps += NAP_S
            self.stop.wait(NAP_S)


def _raise_io(pid: int) -> None:
    if shutil.which("ionice"):
        subprocess.run(["ionice", "-c", "2", "-n", "4", "-p", str(pid)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _target(mirror: Path) -> tuple:
    """(branch or None, commit or None): where the last order that a spare fitted started. Not simply the default
    branch: 示例工位's orders started from another one, 72 files away. A branch only one order used stands still, or is gone:
    then its commit counts. Neither: the default branch."""
    row = _orders(base_of(mirror), mirror) if base_of(mirror) else {}
    branch, commit = row.get("branch"), row.get("start")
    if not (isinstance(branch, str) and branch.startswith("refs/heads/") and prep.REF_RE.fullmatch(branch)
            and ".." not in branch):
        branch = None
    return branch, commit if isinstance(commit, str) and re.fullmatch("[0-9a-f]{40}", commit) else None


def _tip(mirror: Path, url, ctx) -> tuple:
    """Under the mirror's lock -> (the commit a spare is to be at, the remote), asked from the remote if a branch."""
    branch, commit = _target(mirror)
    resolved = None
    if branch:
        try:
            resolved = prep._fetch_locked(mirror, url, branch, ctx, True)
        except prep.PrepError as exc:
            if exc.code != "BASE_REF_NOT_FOUND":
                raise
    elif commit and prep._resolve(mirror, commit + "^{commit}", ctx) == commit:
        return prep._fetch_locked(mirror, url, commit, ctx, False, local_ok=True)
    if resolved is None:
        resolved = prep._fetch_locked(mirror, url, None, ctx, False)
    # A later pinned checkout can be entirely offline. Save only this upstream
    # confirmation, never the spare's seal or the local commit shortcut above.
    if url and ctx.upstream == resolved[0] and prep._bare_cache(mirror):
        scope, source = prep._scope(mirror), prep._marker(mirror, "ar-prep-source")
        if scope and source:
            prep._checkout_base(mirror, scope, source, resolved[0], ctx.upstream)
    return resolved


def _upstream(mirror: Path, reader, ctx):
    """Under the mirror's lock, at the normal priority (an order may be waiting for it): where the next order is likely
    to start, with every file of the ordinary checkout in the mirror. reader: a repository that borrows its objects."""
    url = prep._origin(mirror)
    scope, source = prep._scope(mirror), prep._marker(mirror, "ar-prep-source")
    if not url or not scope or not source or not prep._bare_cache(mirror):
        raise Unusable("镜像不能用来备副本")
    used = (mirror / "ar-last-used").stat().st_mtime_ns if (mirror / "ar-last-used").exists() else None
    known = prep_cache.previous(mirror, scope, source)
    commit, remote = _tip(mirror, url, ctx)
    if used is not None:        # keeping a spare is no use of the mirror (cleanup.mirrors)
        os.utime(mirror / "ar-last-used", ns=(used, used))
    prep._borrow_tree(mirror, reader)
    wanted = prep._hydrate(mirror, remote, reader, commit, (), ctx, known=known, ahead=False)
    return commit, wanted, scope, source, prep_cache.generation(mirror)


def _fresh_git(tree: Path, mirror: Path, url, aside: Path, paths=()) -> None:
    """Nothing of an existing .git but the index stays: no config, hook, ref or log somebody might have changed."""
    os.rename(tree / ".git", aside)
    prep._init_tree(tree, paths, None)
    prep._add_origin(tree, url)
    prep.borrow_objects(mirror, tree)        # Git compares a very new symbolic link with its object
    os.rename(aside / "index", tree / ".git/index")
    shutil.rmtree(aside, ignore_errors=True)


def _listing(tree: Path, wanted):
    """What the index holds: (names left out, their top directories)."""
    rc, out = prep._git(["ls-files", "--stage", "-z"], cwd=tree)
    if rc or not out.endswith("\0"):
        raise Unusable("无法读取备用副本的索引")
    left, tops = [], set()
    for row in out.split("\0")[:-1]:
        meta, name = row.split("\t", 1)
        if meta.startswith("160000"):
            raise Unusable("仓库带子模块，不备副本")
        if name not in wanted:
            left.append(name)
            parts = name.split("/")
            tops.add("/".join(parts[:parts.index("evidence") + 1]))
    return left, tops


def _uses_lfs(tree: Path, wanted: dict) -> bool:
    """Such files come from another server, with a store of their own in .git: left to the ordinary way."""
    if not shutil.which("git-lfs"):
        return False
    return any("filter=lfs" in prep._git(["cat-file", "blob", oid], cwd=tree)[1]
               for name, oid in wanted.items() if name.rpartition("/")[2] == ".gitattributes")


def _fill(maker: _Maker, mirror: Path, ctx) -> None:
    tree = maker.slot / "tree"
    tree.mkdir(mode=0o700)
    prep._init_tree(tree, (), ctx)
    with prep._locked(mirror, ctx):
        maker.check()
        commit, wanted, scope, source, stamp = _upstream(mirror, tree, ctx)
    _write(maker.slot / "plan.json", {"commit": commit, "files": len(wanted)})
    if _uses_lfs(tree, wanted):
        raise Unusable("仓库使用 Git LFS，不备副本")
    maker.switch(tree, "read-tree", commit)
    left, tops = _listing(tree, wanted)
    if left:
        with prep._object_list(()) as names:
            names.write(b"".join(os.fsencode(n) + b"\0" for n in left))
            names.seek(0)
            if prep._git(["update-index", "--skip-worktree", "-z", "--stdin"], cwd=tree, stdin=names)[0]:
                raise Unusable("无法给备用副本设稀疏范围")
    maker.write(tree, sorted(wanted))
    _seal(maker, mirror, scope, source, commit, tops, _sizes(tree, wanted), stamp)
    prep_cache.remember(mirror, stamp, scope, source, commit, wanted)


def _sizes(tree, wanted) -> list:
    top = str(tree) + "/"
    return [os.lstat(top + name).st_size for name in wanted]


def _copy(maker: _Maker, mirror: Path, model: Path) -> None:
    """A second spare where the file system can clone."""
    tree, seal = maker.slot / "tree", _read(model / "seal.json")
    _identity(model / "tree", seal, mirror)
    _clone(model / "tree", tree)
    _fresh_git(tree, mirror, prep._origin(mirror), maker.slot / "git")
    _restat(tree, model / "tree")
    st = tree.lstat()
    _clean(tree, seal["excluded"])
    _write(maker.slot / "seal.json", dict(seal, index=_digest(tree / ".git/index"), tree=[st.st_dev, st.st_ino]))


def _follow(maker: _Maker, mirror: Path, ctx) -> None:
    """Bring an existing spare to the upstream tip: only the differences are written."""
    tree, seal = maker.slot / "tree", _read(maker.slot / "seal.json")
    if not seal:
        raise Unusable("备用副本没有封签")
    (maker.slot / "seal.json").unlink()
    _identity(tree, seal, mirror)
    _fresh_git(tree, mirror, prep._origin(mirror), maker.slot / "git")
    _clean(tree, seal["excluded"])
    with prep._locked(mirror, ctx):
        maker.check()
        commit, wanted, scope, source, stamp = _upstream(mirror, tree, ctx)
    changes = _changes(mirror, seal["commit"], commit)
    if changes is None:
        raise Unusable("无法比较备用副本与新的起点")
    _switch(tree, mirror, seal["commit"], commit, changes, (), lambda *args, **_: maker.switch(tree, *args))
    _, tops = _listing(tree, wanted)
    _seal(maker, mirror, scope, source, commit, tops, _sizes(tree, wanted), stamp)
    prep_cache.remember(mirror, stamp, scope, source, commit, wanted)


def _identity(tree: Path, seal: dict, mirror: Path) -> None:
    """Ours, and still the same directory with the same index."""
    st, dot = tree.lstat(), (tree / ".git").lstat()
    if (not stat.S_ISDIR(st.st_mode) or not stat.S_ISDIR(dot.st_mode) or st.st_uid != os.geteuid()
            or st.st_mode & 0o077 or [st.st_dev, st.st_ino] != seal.get("tree")):
        raise Unusable("备用副本不是工位备的那一份")
    if (seal.get("v") != VERSION or seal.get("mirror") != mirror.name or seal.get("rules") != _rules()
            or not seal.get("scope") or seal["scope"] != prep._scope(mirror)
            or seal.get("source") != prep._marker(mirror, "ar-prep-source")
            or not re.fullmatch("[0-9a-f]{40}", str(seal.get("commit")))):
        raise Unusable("备用副本与镜像或稀疏规则不符")
    if _digest(tree / ".git/index") != seal.get("index"):
        raise Unusable("备用副本的索引被改过")


def make(root: Path, mirror: Path, *, stop=None, old: Path = None) -> bool:
    """One more spare of this mirror; old: bring that one up to date instead. False: another one is being made."""
    base = _open_base(root)
    turn = _flock(base / "maker")
    if turn is None:
        return False
    slot = alive = gone = None
    try:
        with _listed(base):
            name = old.name if old else f"{mirror.name}~{secrets.token_hex(4)}"
            slot = base / (MAKING + name)
            if old:
                alive = _flock(old / "alive")
                if alive is None:
                    slot = None
                    return False
                os.rename(old, slot)
            else:
                slot.mkdir(mode=0o700)
                alive = _flock(slot / "alive")
        maker, ctx = _Maker(slot, stop), prep.Ctx(MAKE_LIMIT_S)
        if old:
            _follow(maker, mirror, ctx)
        else:
            models = ready(root, mirror) if can_clone(base) else []
            model = _flock(models[0] / "alive", fcntl.LOCK_SH) if models else None
            try:
                if model is not None:
                    _copy(maker, mirror, models[0])
                else:
                    _fill(maker, mirror, ctx)
            finally:
                if model is not None:
                    os.close(model)
        with _listed(base, wait=60):
            _note(base, mirror, bytes=_read(slot / "seal.json").get("bytes") or SIZE_GUESS)
            if not maker.claimed():          # else the order that waits for it takes it from here
                os.rename(slot, base / name)
        slot = None
        return True
    finally:
        if slot is not None:                 # not finished: an order that waits sees the lock go and no seal
            (slot / "seal.json").unlink(missing_ok=True)
            gone = base / (GONE + secrets.token_hex(6))
            try:
                os.rename(slot, gone)
            except OSError:
                gone = None
        if alive is not None:
            os.close(alive)
        os.close(turn)
        if gone is not None and not (stop and stop.is_set()):    # an ending worker leaves it to the next one
            _delete([gone])


# ---------------------------------------------------------------- the order's side

def _changes(mirror: Path, commit: str, start: str):
    """{name: (mode, kind, object id)} of what differs at start (mode 000000: not there), from the trees alone.
    None: one of the two is not here yet."""
    if commit == start:
        return {}
    rc, out = prep._git(["diff-tree", "-r", "--raw", "--no-renames", "--no-abbrev", "-z", commit, start], cwd=mirror)
    if rc:
        return None
    cells, found = out.split("\0"), {}
    for meta, name in zip(cells[::2], cells[1::2]):
        _, mode, _, oid, how = meta.split(" ")
        found[name] = (mode, "commit" if mode == "160000" else "blob", oid, how)
    return found


def _far(changes: dict, files: int) -> bool:
    """Switching would write about as much as a new checkout (another project's branch in the same repository)."""
    how = [v[3] for name, v in changes.items() if "evidence" not in name.split("/")[:-1]]
    return len(how) > max(FAR_MIN, (files + how.count("A") - how.count("D")) / 2)


def _switch(tree: Path, mirror: Path, at: str, start: str, changes: dict, paths, git) -> None:
    """git(*args): runs it in tree or raises."""
    if spare_switch.possible(changes):
        rc, root = prep._git(["rev-parse", "--verify", start + "^{tree}"], cwd=mirror)
        if rc:
            raise Unusable("无法比较备用副本与本单起点")

        def shown(name):
            return ("evidence" not in name or "evidence" not in name.split("/")[:-1]
                    or bool(paths and prep._matches(name, paths, True)))
        spare_switch.switch(tree, changes, root, shown, lambda: git("checkout-index", "-a", "-f", "-q"))
        return
    # Not onto the old index: ext4 writes a file out before it lets it replace another one, and on a busy
    # disk that took 3 to 10 of the 4 to 11 seconds here.
    index = tree / ".git/index"
    new = index.with_name("index.new")
    git("read-tree", "-m", "-u", f"--index-output={new}", at, start, fresh=True)
    index.unlink()
    new.rename(index)


class Order:
    """A spare for one order. begin() returns at once, everything up to the comparison runs beside the order's own
    question to the remote. finish() gives a private stage beside the order's empty one, switched to its commit, or
    raises Unusable with the reason; the empty stage is untouched then."""

    def __init__(self, mirror: Path, ctx):
        self.mirror, self.ctx, self.base = mirror, ctx, base_of(mirror)
        self.ms, self.error, self.quit = {}, None, threading.Event()
        self.near = self.rows = None     # (the spare's commit, where the order starts by what is known, what differs)
        self.wanted = None                               # the ordinary checkout's files at the spare's commit
        self.at = None                                   # the commit the files are at now
        self.moved = threading.Event()                   # view() need not wait any longer
        self.told, self.actual = threading.Event(), None     # where it starts indeed, once the remote has said it
        self.slot = self.alive = self.stage = self.fd = self.thread = self.seal = None
        self.others = 0                                  # orders in a row, this one the last, that no spare fitted
        self.waiting = self.cloned = self.early = False

    def _spent(self, what, since) -> float:
        now = time.monotonic()
        self.ms[what] = self.ms.get(what, 0) + round(1000 * (now - since))
        return now

    def record(self, why=None) -> None:
        """For the prep events: which way it was, why, and what each step took."""
        how = "现做" if why else "从备用副本克隆" if self.cloned else "用备用副本"
        if self.waiting and not why:
            how += "（来单时正在备）"
        self.ctx.timing.checkout = {"source": "fresh" if why else "spare", "text": how + (f"（{why}）" if why else ""),
                                    **({"why": why} if why else {}), "steps_ms": dict(self.ms)}

    def begin(self, parent: Path, paths, ref: str, url: str) -> None:
        self.paths, self.url = paths, url
        self.thread = threading.Thread(target=self._run, args=(parent, paths, ref), daemon=True, name="spare-checkout")
        self.thread.start()

    def _run(self, parent, paths, ref) -> None:
        try:
            self._claim(ref)
            self._take(parent, paths)
        except Unusable as exc:
            self.error = exc
        except BaseException as exc:
            self.error = Unusable(f"用备用副本出错（{type(exc).__name__}）")
        finally:
            self.moved.set()

    def _start(self, ref):
        """Where the order will start, as far as the mirror knows without asking anybody."""
        for name in ([ref + "^{commit}"] if re.fullmatch("[0-9a-f]{40}", ref) else
                     [ref] if ref.startswith("refs/") else [f"refs/heads/{ref}", f"refs/tags/{ref}^{{commit}}"] if ref
                     else ["HEAD"]):
            rc, sha = prep._git(["rev-parse", "--verify", "--quiet", name], cwd=self.mirror)
            if not rc and re.fullmatch("[0-9a-f]{40}", sha):
                return sha
        return None

    def _told(self):
        """Where the order starts, as soon as it has asked. Not a guess: for an order of another line of the same
        repository 46,000 files were cloned, compared and deleted again, 23 of the 29 seconds until it began (示例工位,
        2026-12-25)."""
        since = time.monotonic()
        self.told.wait()
        self._spent("等起点", since)
        if self.quit.is_set():
            raise Unusable("本单不再需要")
        return self.actual

    def _fits(self, start, slot) -> bool:
        plan = _read(slot / "seal.json") or _read(slot / "plan.json")
        commit = plan.get("commit") or self._start("")
        if not start or not commit:
            return True
        changes = _changes(self.mirror, commit, start)
        if changes is None:
            return True
        self.near = commit, start, changes
        return not _far(changes, plan.get("files") or 0)

    def _claim(self, ref, start=None) -> None:
        """Take a finished one out of the list, or the one being made."""
        root = self.base.parent
        _open_base(root)
        slots = ready(root, self.mirror)
        found = [*slots, *_slots(self.base, self.mirror, MAKING)]
        start = start or (self._start(ref) if found else None)
        if found and start is None:
            # Renaming one costs nothing and can be undone: it is compared with its index while the remote is asked.
            self.early = bool(slots) and not (len(slots) == 1 and can_clone(self.base))
            if not self.early:
                start = self._told()
        since = time.monotonic()
        fits = self.early or not found or self._fits(start, found[0])
        with _listed(self.base, wait=2):
            if not fits:
                self._unfit()
            slots = ready(root, self.mirror)
            late = self.early and (not slots or len(slots) == 1 and can_clone(self.base))
            if not late:
                self._pick(slots)
        if late:                                         # another order was faster
            self.early = False
            return self._claim(ref, self._told())
        self._spent("取走", since)

    def _pick(self, slots) -> None:
        """Under _listed."""
        self.cloned = len(slots) == 1 and can_clone(self.base)
        for slot in slots:
            self.alive = _flock(slot / "alive", fcntl.LOCK_SH if self.cloned else fcntl.LOCK_EX)
            if self.alive is not None:
                self.slot = slot
                break
        if self.slot is None:
            self.cloned = False
            for slot in _slots(self.base, self.mirror, MAKING):
                if self._mark(slot):
                    self.slot, self.waiting = slot, True
                    break
        elif not self.cloned:
            taken = self.base / (MAKING + self.slot.name)     # out of the list; ours, and tidy()'s if we die
            os.rename(self.slot, taken)
            self.slot = taken
            self._mark(taken)
        _note(self.base, self.mirror, arrived=not self.early or self.slot is None,
              **({} if self.cloned or self.slot is None else {"taken": time.time()}))
        if self.slot is None:
            raise Unusable("没有备好的副本")

    def _unfit(self) -> None:
        """Under _listed."""
        n = _orders(self.base, self.mirror).get("others")
        self.others = (n if isinstance(n, int) else 0) + 1
        _note(self.base, self.mirror, unfit=time.time(), others=self.others)
        raise Unusable("备用副本与本单起点差别太大")

    def _settle(self) -> None:
        """Taken before it was known where the order starts: now it is. Too far away, the spare goes back unharmed."""
        try:
            fits, gone = self._fits(self._told(), self.slot), None
        except Unusable as exc:
            fits, gone = False, exc
        with _listed(self.base):
            if fits:
                _note(self.base, self.mirror, arrived=True)
                return
            os.rename(self.stage, self.slot / "tree")
            (self.slot / "claimed").unlink()
            os.rename(self.slot, self.base / self.slot.name[len(MAKING):])
            os.close(self.fd)
            os.close(self.alive)
            self.stage = self.fd = self.alive = self.slot = None
            if gone:
                raise gone
            self._unfit()

    def _remember(self) -> None:
        """Where this order started, for the next spare (_target)."""
        if not self.actual or self.others and self.others < OTHERS_N:
            return
        from worker import mirror_fresh
        branch = getattr(self.ctx, "branch", None)
        if branch and not mirror_fresh.shared(self.mirror, branch):
            branch = None
        row = _orders(self.base, self.mirror)
        if (row.get("start"), row.get("branch"), row.get("others") or 0) != (self.actual, branch, 0):
            with _listed(self.base, wait=1):
                _note(self.base, self.mirror, start=self.actual, branch=branch, others=0,
                      **({"arrived": True} if self.others else {}))

    @staticmethod
    def _mark(slot) -> bool:
        try:
            os.close(os.open(slot / "claimed", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return True
        except FileExistsError:
            return False

    def _wait(self) -> None:
        self.moved.set()       # its maker may need the mirror's lock, which this order holds meanwhile
        since = time.monotonic()
        while self.alive is None:
            if self.quit.is_set():
                raise Unusable("本单不再需要")
            try:
                self.alive = _flock(self.slot / "alive", wait=0.2)
            except FileNotFoundError:
                raise Unusable("正在备的副本没有备成") from None
        self._spent("等备好", since)

    def _take(self, parent, paths) -> None:
        if self.waiting:
            self._wait()
        self.seal = _read(self.slot / "seal.json")
        if not self.seal:
            raise Unusable("正在备的副本没有备成")
        since = time.monotonic()
        tree, stage = self.slot / "tree", parent / f".checkout-{secrets.token_hex(6)}"
        if self.cloned:
            _identity(tree, self.seal, self.mirror)
            _clone(tree, stage)
        else:
            os.rename(tree, stage)
        self.stage, self.fd = stage, prep.directory_fd(stage)
        if not self.cloned:
            _identity(stage, self.seal, self.mirror)
        _fresh_git(stage, self.mirror, self.url, self.slot / f"git-{secrets.token_hex(4)}", paths)
        if self.cloned:
            _restat(stage, tree)
        since = self._spent("克隆" if self.cloned else "搬入", since)
        rc, out = prep._git(["ls-files", "--stage", "-z"], cwd=stage)
        if rc or not out.endswith("\0"):
            raise Unusable("无法读取备用副本的索引")
        self.rows = out
        if not paths:           # what takes the most time of the order's own steps, while it asks the remote
            entries = [row.split("\t", 1) for row in out.split("\0")[:-1]]
            if any(not meta.endswith(" 0") for meta, _ in entries):
                raise Unusable("备用副本的索引有未合并的条目")
            self.wanted = prep._selection(stage, self.seal["commit"], (), None, listing="".join(
                f"{meta[:6]} blob {meta[7:47]}\t{name}\0" for meta, name in entries))
        self.moved.set()
        _clean(stage, self.seal["excluded"])
        since = self._spent("核对副本", since)
        self.at = self.seal["commit"]
        if self.early:
            self._settle()
            since = time.monotonic()
        self._ahead(paths, since)

    def _ahead(self, paths, since) -> None:
        """While the remote is being asked: switch to where the order starts by what the mirror knows, which is seldom
        wrong and then costs one more small switch. Only with every file that takes here already."""
        near = self.near
        start = self.actual or (near and near[1])
        if paths or not start or start == self.at:
            return
        changes = near[2] if near and near[:2] == (self.at, start) else _changes(self.mirror, self.at, start)
        if changes is None or _far(changes, self.seal["files"]):
            return
        ids = {oid for name, (mode, _, oid, _) in changes.items()
               if mode != "000000" and "evidence" not in name.split("/")[:-1]}
        if ids:
            with prep._object_list(sorted(ids)) as stream:
                rc, out = prep._git(["cat-file", "--buffer", "--batch-check=%(objectname)"], cwd=self.stage, stdin=stream)
            if rc or out.split("\n") != sorted(ids):
                return
        self._switch(start)
        self._spent("提前切换", since)

    def _switch(self, start, **kw) -> None:
        near = self.near
        changes = near[2] if near and near[:2] == (self.at, start) else _changes(self.mirror, self.at, start)
        if changes is None:
            raise Unusable("无法比较备用副本与本单起点")

        def git(*args, **more):
            if prep._git(list(args), cwd=self.stage, **kw, **more)[0]:
                raise Unusable("无法从备用副本切到本单起点")
        _switch(self.stage, self.mirror, self.at, start, changes, self.paths, git)
        self.at = start

    def _differs(self, start) -> dict:
        near = self.near
        if near is None or near[:2] != (self.seal["commit"], start):
            near = self.near = self.seal["commit"], start, _changes(self.mirror, self.seal["commit"], start)
        if near[2] is None:
            raise Unusable("无法比较备用副本与本单起点")
        if _far(near[2], self.seal["files"]):
            raise Unusable("备用副本与本单起点差别太大")
        return near[2]

    def view(self, start: str, stamp):
        """(every file of start as `git ls-tree -rz` lists it, the ids of those known to be in the mirror, or instead of
        the first the files of the ordinary checkout), from the spare's index and the trees that differ: reading all
        trees takes seconds on a busy disk. None: ask Git."""
        self.actual = start
        self.told.set()
        while not self.moved.wait(0.2):
            self.ctx.check()
        if self.rows is None or self.error:
            return None
        try:
            changes = self._differs(start)
        except Unusable:
            return None
        made = self.seal.get("stamp")       # as worker/prep_cache.py
        same_store = prep_cache.covers(self.mirror, tuple(made) if made else None, stamp)
        fresh = [f"{mode} {kind} {oid}\t{name}\0" for name, (mode, kind, oid, _) in changes.items() if mode != "000000"]
        if self.wanted is not None:
            wanted = {name: oid for name, oid in self.wanted.items() if name not in changes}
            wanted.update(prep._selection(self.stage, start, (), self.ctx, listing="".join(fresh)))
            return None, frozenset(self.wanted.values()) if same_store else frozenset(), wanted
        out, known = [], set()
        for row in self.rows.split("\0")[:-1]:
            meta, name = row.split("\t", 1)
            mode, oid, stage = meta.split(" ")
            if stage != "0":
                return None
            if name not in changes:
                out.append(f"{mode} blob {oid}\t{name}\0")
            # The index also lists what a spare leaves out: nobody looked for those in the mirror.
            if same_store and ("evidence" not in name or "evidence" not in name.split("/")[:-1]):
                known.add(oid)
        return "".join([*out, *fresh]), frozenset(known), None

    def finish(self, plain: Path, start: str) -> tuple:
        """plain: the order's empty stage, whose view of the mirror (alternates, shallow boundary) is the current one."""
        since = time.monotonic()
        while self.thread.is_alive():
            self.thread.join(0.2)
            self.ctx.check()
        since = self._spent("等副本", since)
        if self.error:
            raise self.error
        self._differs(start)
        if (plain / ".git/shallow").exists():
            shutil.copyfile(plain / ".git/shallow", self.stage / ".git/shallow")
        if start != self.at or self.paths:       # else the index and the files are what they have to be
            self._switch(start, ctx=self.ctx, stage="检出代码")
        self._spent("切到起点", since)
        return self.stage, self.fd

    def close(self) -> None:
        """Whatever was not published goes, and what is left of the spare. A clone's original stays, unless it was
        the reason of the failure. tidy() deletes the files: the order does not wait for that."""
        self.quit.set()
        self.told.set()
        if self.thread is not None:
            self.thread.join()
            self.thread = None
        if self.fd is not None:
            try:
                if os.path.samestat(os.fstat(self.fd), self.stage.lstat()):
                    os.rename(self.stage, self.base / (GONE + secrets.token_hex(6)))
            except OSError:
                pass
            prep.discard_created(self.stage, self.fd, recursive=True)       # still there: another file system
            self.fd = None
        if self.alive is not None:
            if not self.cloned:
                shutil.rmtree(self.slot, ignore_errors=True)
            os.close(self.alive)
            self.alive = None
            if self.cloned and self.error:
                try:
                    with _listed(self.base):
                        _set_aside(self.base, self.slot)
                except (OSError, Unusable):
                    pass
        try:
            self._remember()
        except (OSError, Unusable, prep.PrepError):
            pass


@contextmanager
def order(mirror: Path, ctx, ordinary=True):
    """For worker/prep.checkout: an Order, or None when this one is not for spares."""
    if not ctx or not ctx.cache_scope or base_of(mirror) is None:
        yield None
        return
    why = "" if ordinary else "指定范围、全量恢复或分支补救"
    if not enabled():
        why = "已关闭备用副本"
    if why:
        ctx.timing.checkout = {"source": "fresh", "why": why, "text": f"现做（{why}）"}
        yield None
        return
    mine = Order(mirror, ctx)
    try:
        yield mine
    finally:
        mine.close()


# ---------------------------------------------------------------- the background

def _wants(root: Path) -> list:
    """The mirrors orders used within the last day: (mirror, its record), the latest order first."""
    out = []
    for mirror in (root / prep.MIRRORS).glob("*.git"):
        try:
            if mirror.is_symlink() or not prep._scope(mirror) or not prep._marker(mirror, "ar-prep-source"):
                continue
            row = _orders(root / DIR, mirror)
            last = row.get("last") or (0 if row.get("unfit") else (mirror / "ar-last-used").stat().st_mtime)
        except (OSError, prep.PrepError):
            continue
        if time.time() - last < UNUSED_S:
            out.append((last, mirror, row))
    return [(m, row) for _, m, row in sorted(out, key=lambda r: -r[0])]


def _behind(mirror: Path, slot: Path, ask: bool) -> bool:
    """Whether the next order likely starts many files away from this spare. ask: the remote, and bring the trees; else
    by what orders and worker/mirror_fresh.py have brought meanwhile."""
    ctx = prep.Ctx(300)
    if (seal := _read(slot / "seal.json")).get("mirror") != mirror.name:
        return False
    if ask:
        with prep._locked(mirror, ctx):
            used = (mirror / "ar-last-used").stat().st_mtime_ns
            tip, _ = _tip(mirror, prep._origin(mirror), ctx)
            os.utime(mirror / "ar-last-used", ns=(used, used))
    else:
        branch, commit = _target(mirror)
        tip = prep._resolve(mirror, (branch or commit or "HEAD") + "^{commit}", ctx)
    changes = _changes(mirror, seal["commit"], tip) if tip else {}
    if changes is None:
        return ask
    return sum("evidence" not in name.split("/")[:-1] for name in changes) > FOLLOW_FILES


class Keeper:
    """Decides, once per look, what is to be done next. One thing at a time."""

    def __init__(self, root: Path, log=lambda text: None):
        self.root, self.log = root, log
        self.stop = threading.Event()
        self.failed, self.looked, self.asked = {}, {}, {}
        self.thread = None

    def step(self, idle: bool) -> None:
        root, base = self.root, self.root / DIR
        if not (root / prep.MIRRORS).is_dir():
            return
        tidy(root)
        if short_of_room(root):
            if ready(root) and (n := tidy(root, everything=True)):
                self.log(f"spare checkouts: {n} deleted, the disk is short")
            return
        now = time.time()
        rows = [(m, row) for m, row in _wants(root) if now - self.failed.get(m.name, 0) > RETRY_S]
        clones = base.is_dir() and can_clone(base)
        for mirror, row in rows:
            if (len(ready(root, mirror)) >= wanted_spares(row, clones=clones)
                    or now - (row.get("taken") or 0) < SETTLE_S):
                continue
            if short_of_room(root, row.get("bytes") or SIZE_GUESS):
                continue
            if mempressure.read_level()["level"] != mempressure.OK:
                return
            self.attempt(mirror)
            return
        if not idle:
            return
        for mirror, _ in rows:
            slots = ready(root, mirror)
            if not slots or now - self.looked.get(mirror.name, 0) < NEAR_S:
                continue
            self.looked[mirror.name] = now
            if mempressure.read_level()["level"] == mempressure.OK:
                if ask := now - self.asked.get(mirror.name, 0) >= FOLLOW_S:
                    self.asked[mirror.name] = now
                self.attempt(mirror, slots, ask)
            return

    def attempt(self, mirror: Path, slots=(), ask=True) -> None:
        began = time.monotonic()
        try:
            if slots:
                for slot in slots:
                    if (not self.stop.is_set() and _behind(mirror, slot, ask)
                            and make(self.root, mirror, stop=self.stop, old=slot)):
                        self.log(f"spare checkout brought up to date in {time.monotonic() - began:.1f}s")
            elif make(self.root, mirror, stop=self.stop):
                self.log(f"spare checkout ready in {time.monotonic() - began:.1f}s")
        except Stopped:
            pass
        except Exception as exc:      # a spare is never worth a failure anywhere else
            self.failed[mirror.name] = time.time()
            code = getattr(exc, "code", None) or (str(exc) if isinstance(exc, Unusable) else type(exc).__name__)
            self.log(f"spare checkout not made: {code}")

    def _run(self, idle) -> None:
        try:
            self.step(idle)
        except Exception as exc:
            self.log(f"spare checkouts: {type(exc).__name__}")

    async def look(self, idle: bool) -> None:
        """In a thread nobody waits for at exit; cancelled: it ends at the next batch of files."""
        self.thread = threading.Thread(target=self._run, args=(idle,), daemon=True, name="spare-maker")
        self.thread.start()
        try:
            while self.thread.is_alive():
                await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            self.stop.set()
            raise


async def loop(worker, log, held, idle) -> None:
    """The worker's background task. held(): another generation takes the orders, or this one is ending."""
    root = Path(worker.work_root)
    if not enabled():
        await asyncio.to_thread(tidy, root, True)
        return
    keeper = Keeper(root, log)
    await asyncio.sleep(START_S)
    while True:
        if not held():
            await keeper.look(idle())
        await asyncio.sleep(LOOK_S)
