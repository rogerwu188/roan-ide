"""Verify code at its origin and data in the worker's configured encrypted archive."""
import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import httpx

from common import dedicated as words
from common.object_store import S3, load_creds
from worker import backup_archive as archive, clean_policy, runtime, salvage
from worker.dedicated_files import original_source, purpose
from worker.dedicated_guard import Retain, credential, opened_dir, secret, stamp


def upload_failure(exc):
    """Send only a bounded reason, never URLs, signed requests, credential paths or stderr."""
    if isinstance(exc, (httpx.TimeoutException, TimeoutError, subprocess.TimeoutExpired)):
        return words.UPLOAD_TIMEOUT
    if isinstance(exc, (httpx.TransportError, ConnectionError)):
        return words.NETWORK_FAILED
    if isinstance(exc, (httpx.HTTPStatusError, archive.StorageError)):
        if isinstance(exc, archive.StorageError):
            if exc.code == "STORAGE_UNREACHABLE":
                return words.NETWORK_FAILED
            if exc.code in {"STORAGE_CONFIG", "STORAGE_CREDS"}:
                return words.NO_STORAGE
            status = exc.status
        else:
            status = exc.response.status_code
        return words.UPLOAD_DENIED if status in (401, 403) else words.UPLOAD_REJECTED
    if isinstance(exc, clean_policy.Keep):
        return words.VERIFY_FAILED
    if isinstance(exc, subprocess.CalledProcessError):
        return words.ENCRYPT_FAILED
    if isinstance(exc, OSError):
        return words.UPLOAD_SPACE if exc.errno == errno.ENOSPC else words.UPLOAD_IO
    return words.FAILED_DATA


def digest(stream):
    h = hashlib.sha256()
    tail = b""
    while block := stream.read(1 << 20):
        if credential(tail + block):
            raise Retain(words.PROTECTED)
        tail = block[-128:]
        h.update(block)
    return stream.tell(), h.hexdigest()


def verified_copy(scope, path, expected, guard):
    original = original_source(path)
    if not original:
        return False
    scope.idle(original, guard, strict=True)
    try:
        with opened_dir(path.parent) as parent:
            def read(p, prior):
                with os.fdopen(os.open(p.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                       dir_fd=parent), "rb") as stream:
                    if stamp(os.fstat(stream.fileno())) != prior:
                        raise Retain(words.CHANGED)
                    value = digest(stream)
                    if stamp(os.fstat(stream.fileno())) != prior:
                        raise Retain(words.CHANGED)
                    return value

            info = os.stat(original.name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise Retain(words.UNSAFE)
            other = scope.inspect(original)[0][original]
            if other[3] != expected[3] or other[:2] == expected[:2]:
                return False
            return (read(path, expected) == read(original, other)
                    and stamp(os.stat(original.name, dir_fd=parent, follow_symlinks=False)) == other)
    except FileNotFoundError:
        return False


def destination(home):
    """Locate the archive and its protected files without opening keys or creating a client."""
    marker = Path(os.environ.get("AGENT_RUNTIME_DEDICATED_ARCHIVE") or
                  home / "agent-runtime-backups/.archive-worker").expanduser()
    try:
        if not marker.is_file() or marker.resolve() != marker:
            return
        age = runtime.find_age()
        if not age:
            return
        conf = archive.settings(marker)
        reserved = (marker, conf["credentials"], conf["identity"], Path(str(conf["identity"]) + ".pub"))
        for p in reserved:
            if not p.is_file() or p.resolve() != p:
                return
        return conf, reserved, age
    except (ValueError, OSError, clean_policy.Keep, archive.StorageError):
        return None


def configured(home):
    target = destination(home)
    if not target:
        return
    conf, reserved, age = target
    try:
        store = S3(conf["endpoint"], conf["bucket"], load_creds(conf["credentials"]),
                   region=conf["region"], timeout=120)
        return Archive(store, conf["prefix"] + "dedicated/", conf["identity"], reserved, age)
    except (ValueError, OSError, clean_policy.Keep, archive.StorageError):
        return None


class Archive:
    def __init__(self, store, prefix, identity, reserved=(), age="age"):
        self.reserved, self.age = reserved, age
        self.store, self.prefix, self.identity = store, prefix, identity

    def verify(self, stream, key, expected):
        """No size-only receipts. Read and decrypt existing objects before accepting a duplicate."""
        store = self.store
        key = self.prefix + key + ".age"
        with tempfile.TemporaryFile() as tmp:
            size = store.head_size(key)
            if size is None:
                stream.seek(0)
                subprocess.run([self.age, "-R", str(self.identity) + ".pub"], stdin=stream, stdout=tmp,
                               stderr=subprocess.DEVNULL, timeout=540, check=True)
                archive.transfer(store, key, tmp, self.identity, expected, self.age)
            else:
                if not 0 < size <= expected[0] * 2 + (1 << 20):
                    raise Retain(words.VERIFY_FAILED)
                with httpx.stream("GET", store.presign("GET", key, 3600), timeout=120,
                                  headers={"accept-encoding": "identity"}) as response:
                    response.raise_for_status()
                    for block in response.iter_raw(archive.CHUNK):
                        if tmp.tell() + len(block) > size:
                            raise Retain(words.VERIFY_FAILED)
                        tmp.write(block)
                if tmp.tell() != size:
                    raise Retain(words.VERIFY_FAILED)
            archive.verify_restore(tmp, self.identity, expected, self.age)

    def save(self, paths, entries, receipt, live):
        manifest = {}
        for p in paths:
            if not live():
                raise Retain(words.STOPPED)
            with opened_dir(p.parent) as parent, os.fdopen(os.open(
                    p.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent), "rb") as stream:
                if stamp(os.fstat(stream.fileno())) != entries[p]:
                    raise Retain(words.CHANGED)
                expected = digest(stream)
                self.verify(stream, "files/" + expected[1], expected)
                if stamp(os.fstat(stream.fileno())) != entries[p]:
                    raise Retain(words.CHANGED)
                manifest[str(p)] = expected
        # Keep the map of original filenames encrypted too. Only the random receipt goes to the scheduler.
        with tempfile.TemporaryFile() as stream:
            stream.write(json.dumps(manifest, sort_keys=True).encode())
            stream.seek(0)
            self.verify(stream, "receipts/" + receipt, archive.digest(stream))


def safe_commits(scratch, heads, known):
    """Include deleted history and stash/index-only blobs. Never trust local tracking refs as proof."""
    listing = "\n".join([*heads, *("^" + k for k in known)]) + "\n"
    out = salvage.run(scratch, "log", "-m", "--root", "--no-renames", "--diff-filter=AMT",
                      "--raw", "--no-abbrev", "-z", "--format=", "--stdin", stdin=listing)
    fields = out.split("\0")
    seen = set()
    for meta, name in zip(fields, fields[1:]):
        if not meta.lstrip("\n").startswith(":"):
            continue
        if any(secret(part) for part in Path(name).parts):
            raise Retain(words.PROTECTED)
        oid = meta.split()[3]
        if oid in seen:
            continue
        seen.add(oid)
        if int(salvage.run(scratch, "cat-file", "-s", oid)) > salvage.MAX_FILE:
            raise Retain(words.FAILED_GIT)
        if credential(os.fsencode(salvage.run(scratch, "cat-file", "blob", oid))):
            raise Retain(words.PROTECTED)


def rescue(repo, receipt, live, data=()):
    """Use the existing isolated Git snapshot, ref/reflog inventory and push verification primitives."""
    url = salvage.origin(repo)
    if not url or salvage.has_unsafe_config(repo):
        raise Retain(words.FAILED_GIT)
    run = salvage.run
    with salvage.budget() as budget, salvage.rescue_directory() as tmp:
        budget.watch(tmp)
        scratch = Path(tmp) / "rescue.git"
        salvage.borrowed(repo, scratch)
        remote = salvage.remote_tips(scratch, url, "remote")
        known = salvage.present(scratch, list(set(remote.values())))
        # Classify index-only paths too. A frame can still be staged after the file was removed.
        # Committed work and stashes retain their original object IDs.
        changed = salvage.changed(repo, each=True)
        exclude = set(data)
        exclude.update(repo / name for name in changed
                       if purpose(repo / name, repo, 0, git=True) != words.REPO)
        dirty = salvage.snapshot(repo, scratch, exclude=exclude)
        local = ([dirty] if dirty else []) + salvage.tips(repo)
        author = ("-c", "user.name=agent-runtime", "-c", "user.email=agent-runtime@localhost")
        # A staged version can differ from both HEAD and the working file.
        staged = set(filter(None, run(repo, "diff", "--cached", "--no-renames", "--name-only", "-z").split("\0")))
        omitted = {name for name in staged if repo / name in exclude
                   or purpose(repo / name, repo, 0, git=True) != words.REPO}
        if staged - omitted:
            index = scratch / "staged.index"
            shutil.copyfile(repo / ".git/index", index)
            env = dict(GIT_INDEX_FILE=str(index), GIT_OBJECT_DIRECTORY=str(scratch / "objects"),
                       GIT_ALTERNATE_OBJECT_DIRECTORIES=str(repo / ".git/objects"))
            parent = salvage.head(repo)
            for group in salvage.batches(omitted):
                if parent:
                    run(repo, "--literal-pathspecs", "restore", "--source=" + parent,
                        "--staged", "--", *group, env=env)
                else:
                    run(repo, "update-index", "--force-remove", "--", *group, env=env)
            tree = run(repo, "write-tree", env=env)
            local.append(run(scratch, *author, "commit-tree", tree, *(["-p", parent] if parent else []),
                             "-m", "agent-runtime: staged work"))
        if not local:
            return False
        pending = set(run(scratch, "rev-list", "--stdin",
                          stdin="\n".join([*local, *("^" + k for k in known)]) + "\n").split())
        heads = [sha for sha in dict.fromkeys(local) if sha in pending]
        if not heads:
            return False
        if len(heads) > 1:
            heads = run(scratch, "merge-base", "--independent", *heads).split()
        safe_commits(scratch, heads, known)
        sha = heads[0]
        if len(heads) > 1:
            tree = run(scratch, "rev-parse", f"{sha}^{{tree}}")
            sha = run(scratch, *author, "commit-tree", tree, *[a for h in heads for a in ("-p", h)],
                      "-m", "agent-runtime: dedicated machine rescue")
        if not live():
            raise Retain(words.STOPPED)
        branch = "refs/heads/ar/dedicated-" + receipt + "-rescue"
        run(scratch, "push", "--quiet", "--no-verify", url, f"{sha}:{branch}",
            timeout=salvage.PUSH_TIMEOUT, network="remote", env=salvage.NEGOTIATE)
        if salvage.remote_tips(scratch, url, "remote").get(branch) != sha:
            raise Retain(words.FAILED_GIT)
        return True
