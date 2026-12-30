"""Read private recovery files without a second disk copy. Validate every block before sending it."""
import hashlib
import os
import stat
import zipfile
from pathlib import Path

from adapters.base import own_secrets, scan_patterns
from worker import attachments as att, cleanup, dedicated_guard, pace

BLOCK = att.READ_BLOCK


def _safe(rel):
    if (any(dedicated_guard.secret(part) for part in Path(rel).parts)
            or any(value and value in rel for value in own_secrets())):
        raise cleanup.Keep("protected")


def _file(parent, name, st, start=0):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as src:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or not os.path.samestat(st, opened):
            raise cleanup.Keep("unsafe_path")
        src.seek(start)
        yield from iter(lambda: src.read(BLOCK), b"")


class _Sink:
    """Non-seekable ZIP target. Headers and the directory use memory, file contents flow through."""
    def __init__(self):
        self.data = bytearray()

    def write(self, data):
        self.data.extend(data)
        return len(data)

    def flush(self):
        pass

    def drain(self):
        result = bytes(self.data)
        self.data.clear()
        return result


def _archive(parent, name):
    # Store verbatim so the credential scan also covers each member. No timestamp-dependent headers.
    sink = _Sink()
    with zipfile.ZipFile(sink, "w") as archive:
        archive.comment = att.FOLDER_MARK
        for rel, fd, st in att._members(parent, name):
            _safe(rel)
            if st is None:
                archive.writestr(att._directory(rel), b"")
            else:
                info = zipfile.ZipInfo(rel)
                info.file_size = st.st_size
                with archive.open(info, "w") as member:
                    for chunk in _file(fd, Path(rel).name, st):
                        member.write(chunk)
                        yield sink.drain()
            yield sink.drain()
    yield sink.drain()


def _blocks(path, folder, start=0):
    parent = os.open(path.parent, att.DIR_FLAGS)
    try:
        if not folder:
            yield from _file(parent, path.name, os.lstat(path.name, dir_fd=parent), start)
            return
        pending = bytearray()
        pos = 0
        for data in _archive(parent, path.name):
            pending.extend(data)
            while len(pending) >= BLOCK:
                if pos >= start:
                    yield bytes(pending[:BLOCK])
                del pending[:BLOCK]
                pos += BLOCK
        if pending and pos >= start:
            yield bytes(pending)
    finally:
        os.close(parent)


class Stream:
    """The first pass checks secrets across boundaries and records small block fingerprints.
    PUTs read only verified bytes. On a seek regular files start at that block, ZIPs replay locally.
    """
    def __init__(self, path, folder, limit):
        _safe(path.name)
        self.path, self.folder = path, folder
        self.sums, self.volumes = [], []
        self.reader, self.index, self.block = None, -1, b""
        secrets, overlap = scan_patterns()
        digest, size, tail = hashlib.sha256(), 0, b""
        for chunk in _blocks(path, folder):
            if pace.over():
                raise pace.TimeUp
            window = tail + chunk
            if dedicated_guard.credential(window) or any(v in window for v in secrets):
                raise cleanup.Keep("protected")
            tail = window[-max(128, overlap):]
            self.sums.append(hashlib.sha256(chunk).digest())
            while chunk:
                take = min(limit - size, len(chunk))
                digest.update(chunk[:take])
                size += take
                chunk = chunk[take:]
                if size == limit:
                    self.volumes.append((size, digest.hexdigest()))
                    digest, size = hashlib.sha256(), 0
        if size or not self.volumes:
            self.volumes.append((size, digest.hexdigest()))

    def read(self, offset, length):
        result = bytearray()
        while length:
            index, start = divmod(offset, BLOCK)
            if index != self.index:
                if self.reader is None or index != self.index + 1:
                    self.close()
                    self.reader = _blocks(self.path, self.folder, index * BLOCK)
                block = next(self.reader, b"")
                if not block or hashlib.sha256(block).digest() != self.sums[index]:
                    raise cleanup.Keep("dirty")
                self.index, self.block = index, block
            piece = self.block[start:start + length]
            if not piece:
                raise cleanup.Keep("dirty")
            result.extend(piece)
            offset += len(piece)
            length -= len(piece)
        return bytes(result)

    def close(self):
        if self.reader is not None:
            self.reader.close()
            self.reader = None


class Volume:
    holds_secret = False

    def __init__(self, stream, index, limit):
        self.stream, self.offset = stream, index * limit
        self.size, self.sha256 = stream.volumes[index]

    def read(self, offset, length):
        return self.stream.read(self.offset + offset, length)
