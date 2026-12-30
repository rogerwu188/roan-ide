"""Answer two questions about a task repository without making Git search for every single object.

2026-12-29 (示例工位): a checkout borrows a cache of 592 packs. For every object that is NOT there Git lists and searches all
packs again (32 ms each; in a partial clone it also starts a transport), and the remote has thousands of branches. A
checkout with 7,284 refs and 7,155 reflogs took 23-60 s to name its commits, so no directory ever got past this check.

Nothing here decides that something is saved. Whatever is unusual makes the caller ask Git the slow way."""
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from worker import git_safe, pace

OID = re.compile(r"[0-9a-f]{40}")
FEW = 32             # so few objects are quicker asked one by one
STORES = 8
READERS = 4         # cold: 11,072 small files took one reader 22.8 s, and four readers 4.4 s for 12,086
LINE = re.compile(rb"([0-9a-f]{40}) ([0-9a-f]{40}) ")


class Unsure(Exception):
    """Ask Git."""


def _stores(objects, more=()):
    """Every object directory Git would read, or Unsure."""
    found, todo = [], [Path(objects), *map(Path, more)]
    while todo:
        store = Path(os.path.realpath(todo.pop(0)))
        if store in found:
            continue
        if len(found) >= STORES:
            raise Unsure
        found.append(store)
        try:
            lines = (store / "info/alternates").read_bytes().splitlines()
        except FileNotFoundError:
            continue
        for line in lines:
            if not line or line.startswith(b"#"):
                continue
            if line.startswith(b'"'):       # Git's quoted form
                raise Unsure
            todo.append(store / os.fsdecode(line))
    return found


def _packs(store):
    try:
        return {e.name for e in os.scandir(store / "pack") if e.name.endswith((".idx", ".pack"))}
    except FileNotFoundError:
        return set()


def _in_index(file, wanted):
    """The wanted (binary) names in one version 2 pack index."""
    with open(file, "rb") as stream:
        head = stream.read(8 + 1024)
        if head[:8] != b"\377tOc\0\0\0\2" or len(head) != 8 + 1024:
            raise Unsure
        left, found = int.from_bytes(head[-4:], "big"), set()
        while left:
            pace.tick()
            count = min(left, 1 << 15)
            table = stream.read(count * 20)
            if len(table) != count * 20:
                raise Unsure
            found.update(wanted.intersection(table[i:i + 20] for i in range(0, len(table), 20)))
            left -= count
    return found


def absent(objects, names, more=()):
    """Those of `names` that are certainly in none of the object directories. In doubt: none of them."""
    names = set(names)
    if len(names) <= FEW or not all(OID.fullmatch(n) for n in names):
        return set()
    try:
        left = {bytes.fromhex(n) for n in names}
        stores = _stores(objects, more)
        before = [_packs(s) for s in stores]
        for store, files in zip(stores, before):
            for name in files:
                if name.endswith(".idx") and left:
                    left -= _in_index(store / "pack" / name, left)
        for store in stores:
            fans = {e.name for e in os.scandir(store) if len(e.name) == 2}
            for name in [n for n in left if n[:1].hex() in fans]:
                if os.path.lexists(store / name[:1].hex() / name[1:].hex()):
                    left.discard(name)
        if [_packs(s) for s in stores] != before:      # repacked meanwhile: an object may have moved past us
            return set()
        return {n.hex() for n in left}
    except (Unsure, OSError, ValueError):
        return set()


def received(objects, names):
    """Those of `names` that a shared cache (.mirrors) got from the remote, by the mark Git puts on such a pack. What
    the worker copies into a cache from a task has no such mark."""
    names, found = {n for n in names if OID.fullmatch(n)}, set()
    try:
        left = {bytes.fromhex(n) for n in names}
        for store in _stores(objects)[1:]:
            if store.parent.parent.name != ".mirrors":
                continue
            files = {e.name for e in os.scandir(store / "pack")}
            for name in files:
                if left and name.endswith(".idx") and {name[:-4] + ".promisor", name[:-4] + ".pack"} <= files:
                    hit = _in_index(store / "pack" / name, left)
                    left -= hit
                    found |= hit
    except (Unsure, OSError):
        return set()
    return {n.hex() for n in found}


def _files(top):
    """Regular files below a refs or logs directory."""
    def stop(exc):
        if not isinstance(exc, FileNotFoundError):
            raise exc
    if os.path.islink(top):
        raise Unsure
    for parent, folders, files in os.walk(top, onerror=stop):
        if any(os.path.islink(os.path.join(parent, d)) for d in folders):
            raise Unsure
        for name in files:
            pace.tick()
            file = os.path.join(parent, name)
            if os.path.islink(file):
                raise Unsure
            if not name.endswith(".lock"):
                yield file


def _log(file):
    names = set()
    with open(file, "rb") as stream:
        for line in stream:
            match = LINE.match(line)
            if not match:
                raise Unsure
            names.update(match.groups())
    return names


def _ref(file):
    with open(file, "rb") as stream:
        text = stream.read(4096).decode("ascii").strip()
    if text.startswith("ref: refs/"):
        return None         # its target is in the same listing
    if not OID.fullmatch(text):
        raise Unsure
    return text


def tips(checkout):
    """(what HEAD and every ref name, what every reflog names besides), linked worktrees included; None: ask Git."""
    try:
        dirs = git_safe.git_dirs(checkout)
        if not dirs:
            raise Unsure
        common = Path(dirs[-1])
        if os.path.lexists(common / "reftable"):
            raise Unsure
        roots = list(dict.fromkeys([*map(Path, dirs), common]))
        if (common / "worktrees").is_dir():
            roots += [p for p in (common / "worktrees").iterdir() if p not in roots]
        named, logged, refs, logs = set(), set(), [], []
        for root in roots:
            if os.path.lexists(root / "HEAD"):
                if os.path.islink(root / "HEAD"):
                    raise Unsure
                named.add(_ref(root / "HEAD"))
            refs += _files(root / "refs")
            logs += _files(root / "logs")
        with ThreadPoolExecutor(READERS) as pool:
            for read, files, add in ((_ref, refs, named.add), (_log, logs, logged.update)):
                for start in range(0, len(files), 512):
                    pace.tick()
                    for value in pool.map(read, files[start:start + 512]):
                        add(value)
        if os.path.lexists(common / "packed-refs"):
            with open(common / "packed-refs", "rb") as stream:
                for line in stream:
                    if line[:1] not in b"#^":
                        name = line[:40].decode("ascii")
                        if not OID.fullmatch(name) or line[40:41] != b" ":
                            raise Unsure
                        named.add(name)
        named.discard(None)
        logged = {n.decode("ascii") for n in logged} - {"0" * 40} - named
        return named, logged
    except (Unsure, OSError, ValueError, git_safe.UnsafeConfig):
        return None
