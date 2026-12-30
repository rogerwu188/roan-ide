"""Bounded private workspace archives. Never follow links or unpack into a live tree."""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import zipfile

from adapters.base import own_secrets, PUSH_CREDENTIAL_VARS
from common.work_snapshot import MAX_BYTES
from worker.clean_policy import PRIVATE, SECRET

BLOCK = 512 << 10
MAX_FILES = 50000
IGNORE = {".git", ".hg", ".svn", "node_modules", "site-packages", "dist-packages", ".venv",
          "venv", "env", ".virtualenv", "virtualenv", ".tox", ".nox", "__pycache__", ".npm",
          ".gradle", ".pnpm-store", ".yarn", "logs", "log", ".ds_store", ".ar-render", ".state",
          ".agent-runtime", ".sampleproject", ".roan", ".gemini", ".gcloud", ".gitconfig", ".git-credentials"}
GENERATED = {"build", "dist", "target", "coverage", ".next", ".nuxt", ".output", ".parcel-cache",
             "generated", "tmp", "temp", "intermediate", ".vite"}
EXTRA = re.compile(r"(?:^|[._-])(?:cache|logs?|keys?|keystore|tokens?|cookies?|passwd|service[_-]?account)"
                   r"(?:$|[._-])|\.(?:py[co]|crt|cer|der|p8|ppk|kdbx|gpg|asc|ovpn)$|^\.env", re.I)


def allowed(name):
    return (name not in ("", ".", "..") and name.casefold() not in IGNORE
            and not name.startswith((".ar-history", ".prior-", ".ar-snapshot-"))
            and not any(c in name for c in "\0/\\:\n\r")
            and not SECRET.search(name) and not EXTRA.search(name))


def forbidden(extra=()):
    values = own_secrets() | set(extra) | {os.getenv(k) for k in (*PUSH_CREDENTIAL_VARS, "AGENT_RUNTIME_WORKER_TOKEN")}
    return tuple(x.encode() for x in values if x)


@dataclass
class Entry:
    path: str
    size: int
    executable: bool
    digest: bytes = b""

    def priority(self):
        generated = (any(p.casefold() in GENERATED for p in self.path.split("/")[:-1])
                     or self.path.lower().endswith((".o", ".class", ".map", ".tmp", ".bak", ".tsbuildinfo")))
        return (not generated, -self.size, self.path)


@contextmanager
def _read(root, entry):
    parent = os.dup(root)
    try:
        *parts, name = entry.path.split("/")
        for part in parts:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != entry.size:
                raise OSError("file changed during snapshot")
            yield f
    finally:
        os.close(parent)


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def input_baseline(workdir, everything=False, previous_folder=None):
    """Skip verified inputs and unpacked originals, but keep files edited in place.
    everything: also what is there besides attachments/, brought back by the cloud space a moment ago."""
    baseline = {}
    root = os.open(workdir, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        for path, dirs, files, fd in os.fwalk(".", dir_fd=root, follow_symlinks=False):
            if path == "." and not everything:
                # A repeat lease prepares the same handoff inputs before restoring the
                # snapshot. Include only the changes the executor made to those inputs.
                dirs[:] = [d for d in dirs if d in ("attachments", previous_folder)]
                continue
            dirs[:] = [d for d in dirs if allowed(d)]
            for name in files:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    baseline[os.path.normpath(os.path.join(path, name))] = _stamp(info)
    except FileNotFoundError:
        pass
    finally:
        os.close(root)
    return baseline


def _candidates(root, secrets, inputs):
    entries = []
    for path, dirs, files, fd in os.fwalk(".", dir_fd=root, follow_symlinks=False):
        if "pyvenv.cfg" in files or "conda-meta" in dirs:
            dirs.clear()
            continue
        dirs[:] = [d for d in dirs if allowed(d) and not (inputs is None and path == "." and d.casefold() == "attachments")]
        for name in files:
            if not allowed(name):
                continue
            rel = os.path.join(path, name)[2:]
            raw = rel.encode("utf8", "replace")
            if (len(raw) > 2048 or raw.decode() != rel or any(x in raw for x in secrets)
                    or rel.casefold() == "attachments"):
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if inputs and inputs.get(rel) == _stamp(info):
                continue
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                entries.append(Entry(rel, info.st_size, bool(info.st_mode & 0o111)))
    return entries


def _hash(f, size, secrets, target=None):
    sha = hashlib.sha256()
    keep = max(128, *(len(x) for x in secrets)) if secrets else 128
    tail = b""
    while size:
        data = f.read(min(size, BLOCK))
        if not data:
            raise OSError("file shrank")
        size -= len(data)
        checked = tail + data
        if PRIVATE.search(checked) or any(x in checked for x in secrets):
            return None
        tail = checked[-keep:]
        sha.update(data)
        if target is not None:
            target.write(data)
    if f.read(1):
        raise OSError("file grew")
    return sha.digest()


@dataclass
class Snapshot:
    tree: str
    dropped: list[str]
    count: int
    size: int = 0
    sha256: str = ""


def pack(workdir, output, previous=None, extra=(), limit=MAX_BYTES, inputs=None):
    """Hash even when mtimes match. Recheck the exact bytes being archived before publishing."""
    root = os.open(workdir, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        secrets = forbidden(extra)
        entries = sorted(_candidates(root, secrets, inputs), key=Entry.priority)
        remaining = sum(e.size for e in entries)
        dropped = []
        while remaining > limit or len(entries) - len(dropped) > MAX_FILES:
            e = entries[len(dropped)]
            dropped.append(e.path)
            remaining -= e.size
        kept = []
        for e in entries[len(dropped):]:
            try:
                with _read(root, e) as src:
                    e.digest = _hash(src, e.size, secrets)
            except (PermissionError, FileNotFoundError):
                continue
            if e.digest:
                kept.append(e)
        while True:
            tree = hashlib.sha256()
            for e in kept:
                tree.update(e.path.encode() + b"\0" + bytes([e.executable]) + e.digest)
            snap = Snapshot(tree.hexdigest(), dropped, len(kept))
            if previous == snap.tree or not kept:
                return snap
            output.seek(0)
            output.truncate()
            with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
                for e in kept:
                    with _read(root, e) as src, archive.open(e.path, "w") as dst:
                        if _hash(src, e.size, secrets, dst) != e.digest:
                            raise OSError("file changed during snapshot")
                    archive.filelist[-1].external_attr = (stat.S_IFREG | (0o700 if e.executable else 0o600)) << 16
            snap.size = output.tell()
            if snap.size <= limit:
                output.seek(0)
                sha = hashlib.sha256()
                while block := output.read(BLOCK):
                    sha.update(block)
                snap.sha256 = sha.hexdigest()
                output.seek(0)
                return snap
            # ZIP headers or incompressible input may put the actual object over the limit.
            excess = snap.size - limit
            for index, item in enumerate(archive.filelist):
                dropped.append(item.filename)
                excess -= item.compress_size + 76 + 2 * len(item.filename.encode())
                if excess <= 0:
                    break
            kept = kept[index+1:]
    finally:
        os.close(root)


def restore(workdir, source, extra=(), limit=MAX_BYTES, inputs=None):
    """Validate paths, file types, decompressed size and CRC before publishing any file."""
    workdir = Path(workdir)
    if workdir.is_symlink() or source.seek(0, os.SEEK_END) > limit:
        raise ValueError("invalid workspace or size")
    secrets = forbidden(extra)
    with tempfile.TemporaryDirectory(dir=workdir, prefix=".ar-snapshot-") as tmp:
        stage = Path(tmp) / "files"
        with zipfile.ZipFile(source) as z:
            if not 0 < len(z.filelist) <= MAX_FILES or sum(i.file_size for i in z.filelist) > limit:
                raise ValueError("invalid archive size")
            for item in z.filelist:
                parts = item.orig_filename.split("/")
                mode = item.external_attr >> 16
                if (stat.S_IFMT(mode) not in (0, stat.S_IFREG) or not all(map(allowed, parts))
                        or (parts[0].casefold() == "attachments" and (inputs is None or len(parts) < 2))
                        or len(item.orig_filename.encode()) > 2048
                        or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                    raise ValueError("invalid archive entry")
                dest = stage.joinpath(*parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(item) as src, dest.open("xb") as dst:
                    if not _hash(src, item.file_size, secrets, dst):
                        raise ValueError("unsafe contents")
                    os.fchmod(dst.fileno(), 0o700 if mode & 0o111 else 0o600)
        # Only overlay files that this lease just prepared (inputs, what the cloud space brought) and
        # that are still untouched. Leave session files alone. Every rename has an inverse on failure.
        moved = []

        def move(src, dest):
            src.rename(dest)
            moved.append((dest, src))

        def prepared(rel):
            return rel in inputs or any(known.startswith(rel + "/") for known in inputs)

        def publish(path):
            rel = path.relative_to(stage)
            dest = workdir / rel
            if dest.is_symlink():
                raise FileExistsError()
            if dest.exists():
                if inputs is None or rel.parts[0] != "attachments" and not prepared(str(rel)):
                    raise FileExistsError()
                if dest.is_dir() and path.is_dir():
                    for child in list(path.iterdir()):
                        publish(child)
                    return
                if path.is_dir() or inputs.get(str(rel)) != _stamp(dest.lstat()):
                    raise FileExistsError()
                move(dest, Path(tmp) / str(len(moved)))
            move(path, dest)

        try:
            for p in list(stage.iterdir()):
                publish(p)
        except Exception:
            for dest, src in reversed(moved):
                dest.rename(src)
            raise
