"""Move a checkout from one commit to another by touching nothing but what differs (docs/spare-checkout.md).

`git read-tree -m -u OLD NEW` first throws away the tree ids its index holds and then reads every tree of both commits:
2,900 directories, one small read each from a disk that is busy. For 93 changed files that was 43 of 47 seconds with
nothing cached; writing the files and the index took 0.2. What differs is known already (`git diff-tree` reads only the
trees that differ), so here the files are written by Git from an index that lists only them, and the large index is
rewritten without asking Git. Before any file is touched the new index is proved to be the commit's tree: every tree id
is computed from its entries, up to the root."""
import hashlib
import os
import stat
from pathlib import Path


class Unusable(Exception):
    """One sentence why."""


def entries(data):
    """(offset, end, skip-worktree, name) of an index of version 2 or 3; Git writes no other without being told to."""
    if data[:4] != b"DIRC" or int.from_bytes(data[4:8], "big") not in (2, 3):
        raise Unusable("备用副本的索引格式不支持")
    at = 12
    for _ in range(int.from_bytes(data[8:12], "big")):
        extended = data[at + 60] & 0x40
        head = 64 if extended else 62
        end = data.index(b"\0", at + head)
        after = at + ((end - at + 8) & ~7)
        yield at, after, bool(extended and data[at + 62] & 0x40), data[at + head:end]
        at = after


def numbers(st) -> list:
    """The first six words of an index entry."""
    return [v & 0xffffffff for v in (st.st_ctime_ns // 10**9, st.st_ctime_ns % 10**9, st.st_mtime_ns // 10**9,
                                     st.st_mtime_ns % 10**9, st.st_dev, st.st_ino)]


def _words(values) -> bytes:
    return b"".join((v & 0xffffffff).to_bytes(4, "big") for v in values)


def _entry(name: bytes, mode: int, oid: bytes, skip: bool, st=None) -> bytes:
    stats = [*numbers(st), mode, st.st_uid, st.st_gid, st.st_size] if st else [0] * 6 + [mode, 0, 0, 0]
    flags = min(len(name), 0xfff) | (0x4000 if skip else 0)
    raw = _words(stats) + oid + flags.to_bytes(2, "big") + (b"\x40\0" if skip else b"") + name
    return raw + bytes(8 - len(raw) % 8)


def _index(rows, trees=b"") -> bytes:
    """rows: the raw entries in order."""
    version = 3 if any(raw[60] & 0x40 for raw in rows) else 2
    data = b"".join([b"DIRC", version.to_bytes(4, "big"), len(rows).to_bytes(4, "big"), *rows,
                     *([b"TREE", len(trees).to_bytes(4, "big"), trees] if trees else [])])
    return data + hashlib.sha1(data).digest()


def _trees(rows) -> tuple:
    """(id of the root tree, the index extension with all tree ids) from (name, mode, id) in index order, which is also
    the order in which a tree lists them."""
    def close():
        prefix, content, count, below = stack.pop()
        body = b"".join(content)
        oid = hashlib.sha1(b"tree %d\0" % len(body) + body).digest()
        name = prefix[:-1].rpartition(b"/")[2]
        below.sort(key=lambda t: (len(t[0]), t[0]))      # the order Git keeps them in
        block = b"%s\0%d %d\n%s%s" % (name, count, len(below), oid, b"".join(b for _, b in below))
        if stack:
            up = stack[-1]
            up[1].append(b"40000 %s\0%s" % (name, oid))
            up[2] += count
            up[3].append((name, block))
        return oid, block
    stack = [[b"", [], 0, []]]
    top = stack[0]
    for name, mode, oid in rows:
        parent, _, base = name.rpartition(b"/")
        if parent:
            parent += b"/"
        if parent != top[0]:
            while not parent.startswith(stack[-1][0]):
                close()
            while len(stack[-1][0]) < len(parent):
                at = len(stack[-1][0])
                stack.append([parent[:parent.index(b"/", at) + 1], [], 0, []])
            top = stack[-1]
        top[1].append(b"%o %s\0%s" % (mode, base, oid))
        top[2] += 1
    while len(stack) > 1:
        close()
    return close()


def possible(changes: dict) -> bool:
    """A change of attributes can change how other files are written, and a submodule is no file: Git's own way."""
    return not any(kind == "commit" or name.rpartition("/")[2] == ".gitattributes"
                   for name, (_, kind, _, _) in changes.items())


def switch(tree: Path, changes: dict, root: str, shown, write) -> int:
    """tree: a private checkout that is exactly what its index says. changes: {name: (mode, kind, id, how)} up to the
    new commit, whose tree is `root`. shown(name): whether that file is to be on the disk. write(): `git checkout-index
    -a -f` in tree. Unusable: the tree may be half switched and must be thrown away. -> how many files were written."""
    index = tree / ".git/index"
    data = index.read_bytes()
    if hashlib.sha1(data[:-20]).digest() != data[-20:]:
        raise Unusable("备用副本的索引已损坏")
    left = {os.fsencode(name): (int(mode, 8), bytes.fromhex(oid), how) for name, (mode, _, oid, how) in changes.items()}
    rows, gone, new, end = [], [], {}, 12        # rows: [name, mode, id, raw]; raw None: to be written
    for at, end, skip, name in entries(data):
        if data[at + 60] & 0x30:
            raise Unusable("备用副本的索引有未合并的条目")
        change = left.pop(name, None)
        if change is None:
            mode, oid = int.from_bytes(data[at + 24:at + 28], "big"), data[at + 40:at + 60]
            if skip and shown(os.fsdecode(name)):
                new[name] = mode, oid
                rows.append((name, mode, oid, None))
            else:
                rows.append((name, mode, oid, data[at:end]))
            continue
        mode, oid, how = change
        if how == "A":
            raise Unusable("备用副本的索引与差异不符")
        if how == "D" and not skip:
            gone.append(name)
        elif how != "D":
            if shown(os.fsdecode(name)):
                new[name] = mode, oid
                rows.append((name, mode, oid, None))
            elif skip:
                rows.append((name, mode, oid, _entry(name, mode, oid, True)))
            else:
                raise Unusable("备用副本的稀疏范围不符")
    while end < len(data) - 20:                  # extensions: only those one may ignore
        if not data[end:end + 1].isupper():
            raise Unusable("备用副本的索引格式不支持")
        end += 8 + int.from_bytes(data[end + 4:end + 8], "big")
    top, added = os.fsencode(tree) + b"/", []
    for name, (mode, oid, how) in left.items():
        if how != "A":
            raise Unusable("备用副本的索引与差异不符")
        if shown(os.fsdecode(name)):
            new[name] = mode, oid
            added.append(name)
            rows.append((name, mode, oid, None))
        else:
            rows.append((name, mode, oid, _entry(name, mode, oid, True)))
    if left:
        rows.sort(key=lambda row: row[0])
    made, trees = _trees(row[:3] for row in rows)
    if made.hex() != root:
        raise Unusable("备用副本切换后的索引与本单起点不符")
    for name in gone:
        os.unlink(top + name)
    for name in gone:
        while name := name.rpartition(b"/")[0]:
            try:
                os.rmdir(top + name)
            except FileNotFoundError:            # by an earlier one: its parents may still be to do
                continue
            except OSError:
                break
    if any(os.path.lexists(top + name) for name in added):      # names that differ in case only
        raise Unusable("备用副本里有不该有的文件")
    # Never onto an existing file: ext4 then writes it out before the rename, on a busy disk for seconds.
    index.unlink()
    if new:
        index.write_bytes(_index([_entry(name, *new[name], False) for name in sorted(new)]))
        write()
        index.unlink()
    out = []
    for name, mode, oid, raw in rows:
        if raw is None:
            st = os.lstat(top + name)
            if (not stat.S_ISLNK(st.st_mode) if mode == 0o120000 else not stat.S_ISREG(st.st_mode)
                    or bool(st.st_mode & 0o100) != (mode == 0o100755)):
                raise Unusable("备用副本切换后的文件类型不符")
            raw = _entry(name, mode, oid, False, st)
        out.append(raw)
    index.write_bytes(_index(out, trees))
    return len(new)
