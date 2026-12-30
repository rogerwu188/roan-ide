"""Offline Git inspection and verified, resumable salvage for expired pool workspaces."""
import functools
import gzip
import hashlib
import io
import json
import os
import re
import select
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

from worker import artifacts, children, cleanup, cloud_cleanup, cloud_rescue, cloud_space as cloud
from worker import dedicated_guard, git_safe, pace, prep, repo_index, rescue_bundle, salvage, storage, task_inventory
from worker.clean_policy import Keep, head_as_data

PART = 8 << 20
BATCH_BYTES = 128 << 20
UNCHANGED = "ar-unchanged.json.gz"      # in a raw archive: the files left out and the published commit they are in
WORKTREE = "ar-worktree.json"            # in the archive of an outside worktree: its commit, branch and deleted files
ORIGIN = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                    r"([a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+?)(?:\.git)?/?", re.I)
AUTH = re.compile(rb"https?://[^/\s]+@|(?:extraheader|password|authorization|token)\s*[:=]", re.I)


def references(policy, task):
    """No other task directory may borrow from this one. The places come from repo_index, their pointers are read
    again before every retirement, including new top-level checkouts."""
    def check(base, value):
        target = Path(os.path.normpath(base / value))
        if target.is_relative_to(task):
            raise Keep("repo_in_use")

    with pace.step("references"):
        _references(policy, task, check)


def _references(policy, task, check):
    places = repo_index.of(policy)
    try:
        for peer in cleanup.candidates(policy.work):
            if peer != task:
                try:
                    pointers(peer, {peer / ".git", peer / "repo/.git"} | places.of(policy, peer), check)
                except FileNotFoundError:
                    if os.path.lexists(peer):    # gone by itself: it borrows nothing any more
                        raise
    finally:
        places.save()


def pointers(peer, dots, check):
    for dot in dots:
        pace.tick()
        if dot.parent != peer and not cleanup.inside(peer, dot.parent):
            if dot.parent.is_symlink():
                check(dot.parent.parent, os.readlink(dot.parent))
            continue
        if dot.is_symlink():
            check(dot.parent, os.readlink(dot))
            continue
        if dot.is_file() and dot.stat().st_size <= 4096:
            with regular(dot) as stream:
                pointer = os.fsdecode(stream.read()).strip()
            if pointer.startswith("gitdir: "):
                check(dot.parent, pointer[8:].strip())
            continue
        common = dot / "commondir"
        if cleanup.inside(peer, common) and common.is_file():
            with regular(common) as stream:
                check(dot, os.fsdecode(stream.read(4096)).strip())
        objects = dot / "objects"
        if objects.is_symlink():
            check(dot, os.readlink(objects))
            continue
        alt = objects / "info/alternates"
        if cleanup.inside(peer, alt) and alt.is_file():
            with regular(alt) as stream:
                for line in stream:
                    check(objects, os.fsdecode(line.rstrip(b"\r\n")))


def remote(plan, repo, dot):
    """A task cannot choose a transport, arbitrary network endpoint or local upload-pack."""
    slug = plan.facts.get("repo") if repo == plan.path / "repo" else None
    if not slug:
        config = dot / "config"
        try:
            if config.is_symlink() or not config.is_file() or config.stat().st_size > 8 << 20:
                return set()
            entries = git_safe._config_entries(config, os.devnull)
            urls = [value for key, value in entries if key.lower() == "remote.origin.url"]
            if len(urls) != 1 or not (match := ORIGIN.fullmatch(urls[0])) or ".." in urls[0]:
                return set()
            slug = match[1]
        except (git_safe.UnsafeConfig, OSError, subprocess.SubprocessError):
            return set()
    if prep.is_local_path(slug) or AUTH.search(os.fsencode(slug)) or any(s and s in slug for s in cloud.own_secrets()):
        return set()
    try:
        return cleanup.remote_heads(plan.policy, slug)
    except Keep:
        return set()


def regular(file):
    if file.resolve(strict=True) != file or not stat.S_ISREG(file.lstat().st_mode):
        raise Keep("unsafe_path")
    return os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW), "rb")


def borrow(dot, scratch, root):
    """Only the object store is shared. No source config, hooks, grafts or replacement refs."""
    objects = dot / "objects"
    if not objects.is_dir() or objects.resolve() != objects or any(c in str(objects) for c in "\n\r"):
        raise salvage.GitError("objects")
    alt = objects / "info/alternates"
    if alt.exists():
        with regular(alt) as stream:
            rows = stream.read(8193)
        if len(rows) > 8192:
            raise salvage.GitError("alternates")
        for line in rows.splitlines():
            mirror = Path(os.fsdecode(line))
            if (mirror.name != "objects" or mirror.parent.parent != root / ".mirrors"
                    or mirror.resolve() != mirror or not mirror.is_dir()
                    or os.path.lexists(mirror / "info/alternates")):
                raise salvage.GitError("alternates")
    (scratch / "objects/info/alternates").write_bytes(os.fsencode(objects) + b"\n")


def metadata(dot, scratch):
    for name in ("HEAD", "packed-refs", "index", "shallow"):
        file = dot / name
        if name == "HEAD" or file.exists():
            with regular(file) as src, (scratch / name).open("wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
    for parent, _, files in pace.walk(dot / "refs", onerror=cloud._fail_walk):
        dest = scratch / Path(parent).relative_to(dot)
        dest.mkdir(parents=True, exist_ok=True)
        for name in files:
            with regular(Path(parent, name)) as src, (dest / name).open("xb") as dst:
                shutil.copyfileobj(src, dst)


@functools.lru_cache(maxsize=1 << 16)
def plain(part):
    """The same few folder names come back for tens of thousands of files."""
    return not cloud._sensitive(part, None) and not dedicated_guard.secret(part)


def safe_name(plan, file):
    rel = file.relative_to(plan.path)
    text = str(rel)
    return (str(file) not in ((plan.job or {}).get("stay") or ())
            and all(map(plain, rel.parts))
            and not any(value and value in text for value in cloud.own_secrets()))


def inspect_file(plan, file, *, metadata=False):
    if not safe_name(plan, file):
        plan.secrets[file] = file.relative_to(plan.path)
        return
    info = file.lstat()
    blob = hashlib.sha1(f"blob {info.st_size}\0".encode(), usedforsecurity=False)
    if file.resolve() != file:
        raise Keep("unsafe_path")
    digest = cloud._inspect_file(file, blob)
    if digest and metadata:
        with regular(file) as stream:
            tail = b""
            for block in iter(lambda: stream.read(1 << 20), b""):
                pace.tick()
                if AUTH.search(tail + block):
                    digest = None
                    break
                tail = block[-512:]
    if not digest:
        plan.secrets[file] = file.relative_to(plan.path)
        return
    return ("100755" if info.st_mode & 0o111 else "100644", blob.hexdigest())


DEBUG = re.compile(r"\s*ctime: (\d+):(\d+)\s+mtime: (\d+):(\d+)\s+dev: \d+\s+ino: (\d+)\s+uid: \d+\s+gid: \d+"
                   r"\s+size: (\d+)\s+flags: [0-9a-f]+(?:\n|$)")


def untouched(repo, dot, scratch, index, files):
    """Tracked files whose time, inode and size are still what Git wrote down with their blob: their bytes need not
    be read again. The flags a task can set (assume-unchanged) are not looked at. Anything unclear is not listed."""
    try:
        # A filter (LFS) keeps something else in the blob than in the file.
        for name in [n for n in index if n.rpartition("/")[2] == ".gitattributes"]:
            if name in files:
                with regular(repo / name) as stream:
                    text = stream.read(1 << 20)
            else:
                text = salvage.run(scratch, "cat-file", "-p", index[name][1]).encode()
            if b"filter" in text or len(text) >= 1 << 20:
                return set()
        if any(os.path.lexists(d / "info/attributes") for d in (dot, dot.parent.parent)):
            return set()        # the second is the common directory when dot belongs to a linked worktree
        written = (dot / "index").lstat().st_mtime_ns
        text, at, same = salvage.run(scratch, "ls-files", "-z", "--debug"), 0, set()
        top = os.path.join(repo, "")
    except (salvage.GitError, Keep, OSError, ValueError, subprocess.SubprocessError):
        return set()
    while at < len(text):
        end = text.find("\0", at)
        found = DEBUG.match(text, end + 1) if end >= 0 else None
        if not found:
            return set()
        name, at = text[at:end], found.end()
        if name not in files or name not in index:
            continue
        pace.tick()
        c, cn, m, mn, inode, size = map(int, found.groups())
        try:
            info = os.lstat(top + name)
        except OSError:
            continue
        mode = "100755" if info.st_mode & 0o111 else "100644"
        if (stat.S_ISREG(info.st_mode) and mode == index[name][0] and info.st_size == size
                and info.st_ino & 0xffffffff == inode and info.st_ctime_ns == c * 10**9 + cn
                and info.st_mtime_ns == m * 10**9 + mn
                and max(info.st_mtime_ns, info.st_ctime_ns) < written):    # written with the index: could be newer
            same.add(name)
    return same


def changes(plan, repo, dot, scratch, tip, files):
    """Compare bytes, unless Git's own record of the file still fits. Never run status, filters or an external diff
    against the task."""
    head, index, skip, edits = {}, {}, set(), {}
    if tip:
        for row in salvage.run(scratch, "ls-tree", "-rz", tip).split("\0"):
            if row:
                meta, name = row.split("\t", 1)
                mode, _, oid = meta.split()
                head[name] = mode, oid
    if tip and not (scratch / "index").exists():
        raise salvage.GitError("missing index")
    for row in salvage.run(scratch, "ls-files", "--stage", "-z").split("\0"):
        if row:
            meta, name = row.split("\t", 1)
            mode, oid, stage = meta.split()
            if stage != "0" or mode == "040000":
                raise salvage.GitError("unmerged or sparse index")
            index[name] = mode, oid
    if (dot / "info/sparse-checkout").exists():
        skip = {row[2:] for row in salvage.run(scratch, "ls-files", "-v", "-z").split("\0")
                if row.startswith("S ")}
    same = untouched(repo, dot, scratch, index, files)
    for name in sorted(files | head.keys() | index.keys()):
        pace.tick()
        if name in same and head.get(name) == index[name]:
            continue      # as committed: saved with the commit, whose names and contents are checked before it is sent
        rel = Path(name)
        if rel.is_absolute() or ".." in rel.parts or ".git" in rel.parts:
            raise Keep("unsafe_path")
        if artifacts.process(rel):
            continue
        before, staged = head.get(name), index.get(name)
        stage = None if staged == before else staged or "-"
        work = None
        file = repo / rel
        if name in files:
            current = inspect_file(plan, file)
            if current and current != staged:
                work = True
        elif staged and name not in skip and staged[0] not in ("120000", "160000"):
            work = "-"
        if stage is not None or work is not None:
            edits[name] = stage, work
    return edits


def build(plan, repo, dot, files, tmp):
    scratch = tmp / "neutral.git"
    with salvage.budget() as limits:
        cloud_rescue.watch_space(limits, plan.policy, tmp)
        salvage.run(tmp, "init", "--bare", "--quiet", str(scratch))
        borrow(dot, scratch, plan.policy.work)
        metadata(dot, scratch)
        tip = salvage.head(scratch)
        local = cloud_cleanup.local_commits(repo, reader=scratch, dot=dot)
        # An expired task is not continued: its HEAD needs no exception.
        local.update(cloud_rescue.own_tips(repo, dot, salvage.tips(scratch), local, keep=tip if plan.early else None))
        known = salvage.present(scratch, remote(plan, repo, dot))
        if dot != repo:
            edits = changes(plan, repo, dot, scratch, tip, files)
            if edits:
                # hash-object -w needs temporary storage for the working blobs.
                # Stream originals and the index instead for large binary edits.
                work_bytes = sum((repo / name).lstat().st_size for name, (_, work) in edits.items() if work is True)
                if work_bytes > min(8 << 20, limits.limit // 2):
                    raise salvage.Deferred("stream working files")
                # Stable synthetic commits let retries recognize already verified parts.
                stamp = "@1000000000 +0000"
                tip = cloud_rescue.versions(repo, scratch, edits, plan.secrets, tip,
                                            dates=dict(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp))
                local.add(tip)
        heads = cloud_rescue.missing(scratch, sorted(local), known)
        if not heads:
            return bool(known and tip) and not cloud_rescue.missing(scratch, [tip], known)
        if (scratch / "shallow").exists() and not known:
            raise salvage.GitError("incomplete history")
        send_heads(plan, scratch, heads, cloud_rescue.edges(scratch, heads, known), identity(plan, repo), tmp, limits)


def send_heads(plan, scratch, heads, known, label, tmp, limits):
    # Only export checked heads. Other copied refs must not expand the pack.
    shutil.rmtree(scratch / "refs")
    (scratch / "refs/heads").mkdir(parents=True)
    (scratch / "packed-refs").unlink(missing_ok=True)
    protected = False
    try:
        cloud_rescue.check_objects(scratch, heads, known, check_names=True)
    except Keep as exc:
        if exc.code != "protected":
            raise
        protected = True
    if protected:
        # Never stream a sensitive object to the remote, even temporarily.
        file = tmp / "code.bundle"
        cloud_rescue.bundle(scratch, heads, sorted(known), file)
        limits.check()
        shutil.move(file, plan.slot("quarantine") / (label + ".bundle"))
        return
    stream_bundle(plan, scratch, heads, sorted(known), label)


def identity(plan, repo):
    """plan.outside: the same files with another commit checked out in the repository elsewhere are another copy."""
    state = json.dumps(plan.outside, sort_keys=True) if getattr(plan, "outside", None) else ""
    return hashlib.sha256(os.fsencode(repo.relative_to(plan.path)) + (plan.before + state).encode()).hexdigest()[:16]


def resume(plan):
    """Receipts live outside the checkout. Reuse needs the same bytes AND a still-live server copy."""
    from worker.task_preserve import private
    directory = private(cloud.state_dir(plan.worker), "verified-parts")
    plan.receipts = directory / (plan.path.name + ".json")
    plan.verified = {}
    plan.uploaded = 0
    plan.part_size = None
    if os.path.lexists(plan.receipts):
        with regular(plan.receipts) as stream:
            try:
                data = json.loads(stream.read(1 << 20))
            except ValueError:
                return
        if isinstance(data, dict):
            size = data.pop("part_size", None)
            if type(size) is int and 0 < size <= PART:
                plan.part_size = size
            ready = plan.facts.get("ready_hashes") or {}
            plan.verified = {k: v for k, v in data.items() if isinstance(v, str) and v in ready.get(k, ())}


def send(plan, file, label, data):
    if plan.policy.overdue():
        raise pace.TimeUp
    pace.checkpoint(plan.path.name)
    name = rescue_bundle.name_for(plan.path.name, suffix="-r" + label)
    digest = hashlib.sha256(data).hexdigest()
    if plan.verified.get(name) == digest:
        plan.sent[name] = digest
        return
    if plan.uploaded >= BATCH_BYTES and (plan.verify or "ready_hashes" in plan.facts):
        raise pace.TimeUp
    # The existing transport (including the parent cleaner's relay) needs a
    # path. Write just this part, never a prefix that already passed readback.
    try:
        with file.open("xb") as part:
            part.write(data)
    except OSError:
        raise Keep("rescue_pack") from None
    try:
        with pace.step("upload"):
            plan.sender(cleanup.task_id_of(plan.path.name), file, name)
    except pace.TimeUp:
        raise
    except Keep as exc:
        if exc.code == "rescue_verify":
            raise
        raise Keep("rescue_upload") from None
    except Exception:
        raise Keep("rescue_upload") from None
    finally:
        file.unlink(missing_ok=True)
    plan.sent[name] = digest
    if digest not in (plan.facts.get("ready_hashes") or {}).get(name, ()):
        plan.uploaded += len(data)
    plan.verified[name] = digest
    try:
        storage._save(plan.receipts, dict(plan.verified, part_size=plan.part_size))
    except OSError:
        # The remote already read back the part. Without a local receipt the
        # next sweep asks the server to verify that copy again before reuse.
        pass


def published_files(plan, repo, dot, files, tmp):
    """{commit: names}: working files whose very path and content are in a commit the remote has right now. A raw
    archive need not carry a second copy of them, a list of them is enough (UNCHANGED)."""
    scratch = tmp / "known.git"
    try:
        salvage.run(tmp, "init", "--bare", "--quiet", str(scratch))
        borrow(dot, scratch, plan.policy.work)
        metadata(dot, scratch)
        tip, known = salvage.head(scratch), salvage.present(scratch, remote(plan, repo, dot))
        if not tip or not known:
            return {}
        bases = [tip] if tip in known else cloud_rescue.edges(scratch, [tip], known)[:8]
        index, there = {}, {}
        for row in salvage.run(scratch, "ls-files", "--stage", "-z").split("\0"):
            if row:
                meta, name = row.split("\t", 1)
                mode, oid, stage = meta.split()
                if stage == "0":
                    index[name] = mode, oid
        same = untouched(repo, dot, scratch, index, files)
        for base in bases:
            names = there[base] = set()
            for row in salvage.run(scratch, "ls-tree", "-rz", base).split("\0"):
                if row:
                    meta, name = row.split("\t", 1)
                    mode, _, oid = meta.split()
                    if name in same and index[name] == (mode, oid) and safe_name(plan, repo / name):
                        names.add(name)
            same -= names
        return {base: names for base, names in there.items() if names}
    except (salvage.GitError, Keep, OSError, ValueError, subprocess.SubprocessError):
        return {}         # nothing is known for certain: everything is archived
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def raw_files(plan, repo, dot, files, tmp):
    """The index or refs failed. Inspect even unreachable compressed contents before sending metadata."""
    if dot is None:       # a linked worktree: its index and HEAD are in the main repository's directory
        for name in sorted(files):
            if not artifacts.process(Path(name)) and inspect_file(plan, repo / name):
                yield repo / name
        return
    opaque = private_index = False
    scratch = tmp / "objects.git"
    try:
        salvage.run(tmp, "init", "--bare", "--quiet", str(scratch))
        # Staged blobs need not be in any tree yet. Check the index paths
        # separately before releasing packs, even if HEAD cannot be read.
        index = dot / "index"
        if index.is_file():
            try:
                names = salvage.run(scratch, "ls-files", "-z", env={"GIT_INDEX_FILE": str(index)})
                private_index = any(not safe_name(plan, repo / name) for name in names.split("\0") if name)
            except salvage.GitError:
                # If even the index is damaged, check its remaining path records.
                with regular(index) as stream:
                    tail = b""
                    for block in iter(lambda: stream.read(1 << 20), b""):
                        data = tail + block
                        if any(dedicated_guard.secret(os.fsdecode(name))
                               for name in re.findall(rb"[ -~]{2,255}(?=\x00)", data)):
                            private_index = True
                            break
                        tail = block[-256:]
        if private_index:
            raise Keep("protected")
        borrow(dot, scratch, plan.policy.work)
        borrowed = (dot / "objects/info/alternates").exists()
        if borrowed:
            # --batch-all-objects would scan all the other tasks' shared history too.
            names = cloud_cleanup.local_objects(dot)
            sizes = salvage.run(scratch, "cat-file", "--batch-check", stdin="".join(n + "\n" for n in names))
        else:
            sizes = salvage.run(scratch, "cat-file", "--batch-all-objects", "--batch-check")
        if sizes:
            cloud_rescue.scan_objects(scratch, sizes, raw=True)
        if not borrowed:
            salvage.run(scratch, "fsck", "--full", "--no-reflogs", "--no-dangling")
    except (salvage.GitError, Keep, OSError, ValueError, subprocess.SubprocessError):
        opaque = True
    for parent, dirs, names in pace.walk(dot, onerror=cloud._fail_walk):
        dirs.sort()
        for name in sorted(names):
            file = Path(parent, name)
            if not stat.S_ISREG(file.lstat().st_mode):
                raise Keep("unsafe_path")
            if (opaque and file.is_relative_to(dot / "objects")) or (private_index and file == dot / "index"):
                plan.secrets[file] = file.relative_to(plan.path)
            elif inspect_file(plan, file, metadata=not file.is_relative_to(dot / "objects")):
                yield file
    there = published_files(plan, repo, dot, files, tmp)
    if there:
        text = json.dumps({base: sorted(names) for base, names in sorted(there.items())}, ensure_ascii=False)
        yield dot / UNCHANGED, gzip.compress(text.encode("utf-8", "surrogateescape"), mtime=0)
    for name in sorted(files.difference(*there.values())):
        if not artifacts.process(Path(name)) and inspect_file(plan, repo / name):
            yield repo / name


class Parts:
    """The uploader only needs a seekable file for the current part, even in the isolated cleaner."""
    def __init__(self, plan, path, label, ext):
        self.plan, self.path, self.data = plan, path, bytearray()
        self.label, self.ext, self.part = label, ext, 0
        if plan.part_size is None:
            free = shutil.disk_usage(path.parent).free
            plan.part_size = min(PART, max(16 << 10, free // 8))

    def flush_part(self, final=False):
        if not self.data:
            return
        self.part += 1
        suffix = "" if final and self.part == 1 else f"-p{self.part:06}"
        send(self.plan, self.path, self.label + suffix + self.ext, self.data)
        self.data.clear()

    def write(self, data):
        while data:
            pace.tick()
            room = self.plan.part_size - len(self.data)
            if not room:
                self.flush_part()
                continue
            self.data.extend(data[:room])
            data = data[room:]


def stream_bundle(plan, scratch, heads, known, label):
    """Git writes the checked range to stdout. Check refs and the pack trailer without storing a second pack."""
    for i, head in enumerate(heads):
        salvage.run(scratch, "update-ref", f"refs/heads/recovery/{i}", head)
    args = ["-c", "pack.window=0", "-c", "pack.threads=1", "bundle", "create", "--quiet",
            "-", "--branches", "--stdin"]
    path = scratch.parent / "part"
    with tempfile.TemporaryFile(dir=scratch.parent) as exclude:
        writer = Parts(plan, path, label, ".bundle")
        for oid in known:
            exclude.write(b"^" + oid.encode() + b"\n")
        exclude.seek(0)
        digest = hashlib.sha1(usedforsecurity=False)
        header, tail = bytearray(), b""
        with git_safe.command(scratch, args) as (cmd, env), children.child(
                pace.gently(cmd), env=env, stdin=exclude, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                idle = time.monotonic()
                while True:
                    if pace.cut() or plan.policy.overdue():
                        raise pace.TimeUp
                    if not select.select([proc.stdout], [], [], 1)[0]:
                        if time.monotonic() - idle > 60:
                            raise Keep("rescue_pack")
                        continue
                    block = os.read(proc.stdout.fileno(), 1 << 20)
                    if not block:
                        break
                    writer.write(block)
                    idle = time.monotonic()
                    if header is not None:
                        header.extend(block)
                        if len(header) > 8 << 20:
                            raise Keep("rescue_pack")
                        split = header.find(b"\n\n")
                        if split < 0 or len(header) < split + 6:
                            continue
                        lines = header[:split].splitlines()
                        advertised = {bytes(line.split()[0]) for line in lines[1:] if not line.startswith(b"-")}
                        block = header[split + 2:]
                        if (not lines or lines[0] != b"# v2 git bundle" or not block.startswith(b"PACK")
                                or advertised != {h.encode() for h in heads}):
                            raise Keep("rescue_pack")
                        header = None
                    data = tail + block
                    digest.update(data[:-20])
                    tail = data[-20:]
                if proc.wait(timeout=pace.left(5)) or header is not None or digest.digest() != tail:
                    raise Keep("rescue_pack")
            except BaseException:
                if proc.poll() is None:
                    children.end(proc)
                raise
        writer.flush_part(final=True)


def archive(plan, label, files, tmp):
    """Feed the tar stream directly into the same verified part uploader as Git."""
    path = tmp / "part"
    writer = Parts(plan, path, label, ".tar")
    with tarfile.open(fileobj=writer, mode="w|", bufsize=1 << 20) as tar:
        for file in files:
            if isinstance(file, tuple):       # made here, not a file of the task
                file, data = file
                header = tarfile.TarInfo(file.relative_to(plan.path).as_posix())
                header.size = len(data)
                tar.addfile(header, io.BytesIO(data))
                continue
            with regular(file) as src:
                info = os.fstat(src.fileno())
                header = tarfile.TarInfo(file.relative_to(plan.path).as_posix())
                header.size, header.mode, header.mtime = info.st_size, stat.S_IMODE(info.st_mode), int(info.st_mtime)
                tar.addfile(header, src)
    writer.flush_part(final=True)


class Outside:
    """A linked worktree of a repository outside the work root. That repository, its registration of this worktree
    included, is only ever read: no Git command runs in it, and nothing is written, locked, pruned or removed."""
    def __init__(self, plan, repo):
        self.repo = repo
        with regular(repo / ".git") as stream:
            pointer = os.fsdecode(stream.read(4097)).strip()
        self.admin = Path(os.path.normpath(repo / pointer[8:].strip()))
        self.common = self.admin.parent.parent

    def state(self):
        """What the saved copy depends on over there. A change between the check and the removal starts again."""
        def stamp(name):
            try:
                info = (self.admin / name).lstat()
            except FileNotFoundError:
                return None
            return [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        try:
            with regular(self.admin / "HEAD") as stream:
                text = os.fsdecode(stream.read(4097)).strip()
        except OSError:
            raise Keep("unsafe_repo", "附属工作树当前的提交无法读取，保留目录") from None
        return [os.fsencode(self.repo).hex(), str(self.admin), text, head_as_data(self.repo)[0],
                sorted(os.listdir(self.admin)), stamp("index"), stamp("logs/HEAD")]

    def check(self):
        names = os.listdir(self.admin)
        if "locked" in names or any(n.endswith(".lock") for n in names):
            raise Keep("unsafe_repo", "附属工作树在原仓库里被锁定或正在操作，解除后再清理")
        with regular(self.admin / "commondir") as stream:
            shared = os.fsdecode(stream.read(4097)).strip()
        if Path(os.path.normpath(self.admin / shared)) != self.common or self.common.resolve() != self.common:
            raise Keep("unsafe_repo", "附属工作树与原仓库的登记不一致，保留目录")
        if os.path.lexists(self.common / "reftable"):
            raise Keep("unsafe_repo", "原仓库的分支记录格式暂不支持自动核对，保留目录")

    def head(self):
        """The commit checked out here, or None for a branch without any commit."""
        oid, _ = head_as_data(self.repo)
        if oid:
            return oid
        with regular(self.admin / "HEAD") as stream:
            text = os.fsdecode(stream.read(4097)).strip()
        name = text[5:].strip()
        packed = self.common / "packed-refs"
        if (not text.startswith("ref: refs/heads/") or ".." in name or os.path.lexists(self.common / name)
                or packed.is_file() and os.fsencode(" " + name + "\n") in packed.read_bytes()):
            raise Keep("unsafe_repo", "附属工作树当前的提交无法读取，保留目录")
        return None

    def logged(self):
        """Commits only this worktree remembers: its own reflog, ORIG_HEAD and the like, and its private refs."""
        names = set()
        kept = [n for n in os.listdir(self.admin) if n.endswith("_HEAD") and n != "FETCH_HEAD"]
        for file in [*(self.admin / n for n in ("logs/HEAD", "MERGE_AUTOSTASH", "rebase-merge/autostash",
                                                "rebase-apply/autostash", *kept)),
                     *(Path(parent, n) for top in ("refs", "logs/refs") if (self.admin / top).is_dir()
                       for parent, _, files in pace.walk(self.admin / top, onerror=cloud._fail_walk) for n in files)]:
            if file.is_file():
                with regular(file) as stream:
                    for line in stream:
                        # In a reflog only the first two fields are commits; the rest is free text.
                        names.update(n for n in re.findall(rb"[0-9a-f]+", line[:81]) if len(n) == 40 and n.strip(b"0"))
        return {n.decode() for n in names}


def outside(plan):
    """Every checkout of this task that belongs to a repository outside the work root."""
    found = []
    for repo in sorted({*plan.tree.other, plan.path / "repo"}):
        if cleanup.inside(plan.path.parent, repo) and cleanup.outside_worktree(plan.path, repo, plan.policy.work):
            found.append(Outside(plan, repo))
    return found


def worktrees(plan, dot):
    """True: the only linked worktrees are inside this task or gone, so they are saved together with it."""
    base = dot / "worktrees"
    if not os.path.lexists(base):
        return False
    if base.is_symlink() or not base.is_dir():
        raise Keep("repo_in_use", "工作树登记目录损坏，无法确认是否有别处在用")
    linked = False
    for admin in base.iterdir():
        linked = True
        if admin.is_dir() and not admin.is_symlink() and not any(
                os.path.lexists(admin / n) for n in ("gitdir", "commondir", "HEAD", "index")):
            continue          # what is left of a removed worktree: Git cannot use it from anywhere, it is saved as it is
        pointer = admin / "gitdir"
        try:
            with regular(pointer) as stream:
                target = Path(os.path.normpath(dot / "worktrees" / admin.name / os.fsdecode(stream.read(4097)).strip()))
        except (OSError, Keep):
            raise Keep("repo_in_use", "工作树登记不完整，无法确认是否有别处在用") from None
        if os.path.lexists(target) and not target.is_relative_to(plan.path):
            raise Keep("repo_in_use", "任务目录外还有工作树在用这个仓库")
    return linked


def inner_worktree(plan, repo):
    """A linked worktree of a repository in this same task. Its files are saved like that repository's own."""
    dot = repo / ".git"
    try:
        with regular(dot) as stream:
            pointer = os.fsdecode(stream.read(4097)).strip()
    except (OSError, Keep):
        return False
    if not pointer.startswith("gitdir: "):
        return False
    admin = Path(os.path.normpath(repo / pointer[8:].strip()))
    return (admin.parent.name == "worktrees" and admin.parent.parent.name == ".git" and admin.is_relative_to(plan.path)
            and admin.is_dir() and admin.resolve() == admin)


def repositories(plan):
    """(checkout, its Git directory or None for a linked worktree, True when only a raw copy keeps everything)."""
    path = plan.path
    repos = set(plan.tree.other)
    if os.path.lexists(path / "repo/.git") and not (path / "repo").is_symlink():
        repos.add(path / "repo")
    for repo in sorted(repos):
        rel = repo.relative_to(path)
        if rel.parts[:1] == ("attachments",) or any(p.casefold() in artifacts.REBUILDABLE for p in rel.parts):
            continue
        dot = repo / ".git"
        if not os.path.lexists(dot):
            dot = repo
        if dot.is_file() and not dot.is_symlink() and inner_worktree(plan, repo):
            yield repo, None, True
            continue
        if cleanup.outside_worktree(path, repo, plan.policy.work):
            away = Outside(plan, repo)
            away.check()
            yield repo, away, False
            continue
        if not dot.is_dir() or dot.is_symlink() or dot.resolve() != dot:
            raise Keep("unsafe_repo", "工作树引用其他仓库，保留目录")
        if dot == repo:
            for parent, dirs, files in pace.walk(dot, onerror=cloud._fail_walk):
                if any(Path(parent, n).is_symlink() for n in dirs + files):
                    raise Keep("unsafe_path")
        if os.path.lexists(dot / "commondir"):
            raise Keep("repo_in_use", "仓库共用另一个 Git 目录")
        modules = dot / "modules"
        if os.path.lexists(modules) and (modules.is_symlink() or not modules.is_dir() or any(modules.iterdir())):
            # Their compressed objects cannot be searched for secrets here.
            raise Keep("unsafe_repo", "子模块带有独立代码库，不能自动核对，需要人工确认")
        # No process has this directory open and its task is over: a lock, grafts, replacements and worktrees
        # that belong to it are saved as they are, together with every file.
        raw = worktrees(plan, dot) | any(os.path.lexists(dot / n) for n in ("index.lock", "info/grafts", "refs/replace"))
        yield repo, dot, raw


def groups_of(plan, roots):
    """The files of each repository, taken out of the inventory: they are saved with it."""
    from worker import task_preserve
    tree = plan.tree
    groups = {repo: set() for repo in roots}
    for names, base in ((tree.files, plan.path), (tree.repo_files, plan.path / "repo")):
        for name in list(names):
            file = base / name
            if file.relative_to(plan.path).parts[0] in task_preserve.TRANSCRIPTS | {"attachments", "outputs"}:
                continue
            repo = next((p for p in file.parents if p in roots), None)
            if repo:
                names.remove(name)
                if roots[repo][0] != repo:
                    groups[repo].add(file.relative_to(repo).as_posix())
    return groups


def save_nested(plan):
    """A task that may still be continued: its other repositories are saved here, the main one, the session and the
    outputs the ordinary way."""
    main = plan.path / "repo"
    roots = {repo: (dot, raw) for repo, dot, raw in repositories(plan) if repo != main}
    if not roots or any(dot is None or isinstance(dot, Outside) for dot, _ in roots.values()):
        raise Keep("unsafe_repo", "附属工作树与主仓库相连，任务到期后一起保存")
    if plan.tree.problem:
        task_inventory.unsafe(plan.tree.problem)
    references(plan.policy, plan.path)
    resume(plan)
    plan.secrets = {}
    save_repositories(plan, roots, groups_of(plan, roots))
    if plan.secrets:
        raise Keep("protected", "附属仓库含疑似密钥，保留到任务到期后在本机隔离")
    plan.tree.other = []
    plan.isolated = True


def save_repositories(plan, roots, groups):
    with pace.step("packing"):
        for repo, (dot, raw) in roots.items():
            _save_repository(plan, repo, dot, raw, groups[repo])


def build_outside(plan, away, files, tmp):
    """The commits the remote does not have and the staged versions go into a bundle, the changed and untracked files
    into an archive with a list of what was deleted. Blobs are not written with the other store in reach: Git would
    touch the times of the same objects over there. -> True when the remote already has everything."""
    repo, admin, common = away.repo, away.admin, away.common
    label, state = identity(plan, repo), away.state()
    scratch = tmp / "neutral.git"
    with salvage.budget() as limits:
        cloud_rescue.watch_space(limits, plan.policy, tmp)
        salvage.run(tmp, "init", "--bare", "--quiet", str(scratch))
        borrow(common, scratch, plan.policy.work)
        first = tip = away.head()
        for file in [admin / "index", common / "shallow", *admin.glob("sharedindex.*")]:
            if os.path.lexists(file):
                with regular(file) as src, (scratch / file.name).open("wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
        if tip:
            (scratch / "HEAD").write_text(tip + "\n")
            if salvage.head(scratch) != tip:
                raise salvage.GitError("missing commit")
        if repo == plan.path:
            # sessions/, outputs/ and attachments/ have rules of their own, unless this checkout tracks files there.
            files = files | (plan.tree.files & set(salvage.run(scratch, "ls-files", "-z").split("\0")))
        edits = changes(plan, repo, admin, scratch, tip, files)
        wanted = {tip} if tip else set()
        wanted |= salvage.present(scratch, away.logged())
        if any(stage is not None for stage, _ in edits.values()):
            link = scratch / "objects/info/alternates"
            link.rename(scratch / "alternates")
            tree = salvage.run(scratch, "write-tree", "--missing-ok")
            (scratch / "alternates").rename(link)
            stamp = "@1000000000 +0000"
            tip = cloud_rescue.commit(scratch, tree, tip, "agent-runtime: rescue index",
                                      dates=dict(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp))
            wanted.add(tip)
        known = salvage.present(scratch, remote(plan, repo, common))
        heads = cloud_rescue.missing(scratch, sorted(wanted), known)
        if heads:
            if (scratch / "shallow").exists() and not known:
                raise salvage.GitError("incomplete history")
            send_heads(plan, scratch, heads, cloud_rescue.edges(scratch, heads, known), label, tmp, limits)
    shutil.rmtree(scratch)
    if edits:
        rows = dict(head=first, index=tip if tip != first else None, branch=state[2],
                    deleted=sorted(n for n, (_, work) in edits.items() if work == "-"))
        text = json.dumps(rows, ensure_ascii=False).encode("utf-8", "surrogateescape")
        archive(plan, label, [*(repo / n for n in sorted(edits) if n in files and repo / n not in plan.secrets),
                              (repo / ".git" / WORKTREE, text)], tmp)
    if away.state() != state:
        raise Keep("dirty")
    return not heads and not edits


def _save_repository(plan, repo, dot, raw, files):
    pace.checkpoint(plan.path.name)
    if isinstance(dot, Outside):
        with tempfile.TemporaryDirectory(prefix="ar-retired-") as folder:
            try:
                if not build_outside(plan, dot, files, Path(folder)):
                    plan.published = False
            except salvage.Deferred:
                raise Keep("salvage_deferred") from None
            except (salvage.GitError, ValueError, subprocess.SubprocessError):
                # No raw copy instead: the history is not in this directory, and that repository is not ours to copy.
                raise Keep("unsafe_repo", "工位目录以外的原仓库读取不完整或索引有冲突，无法保存改动，保留目录") from None
        return
    with tempfile.TemporaryDirectory(prefix="ar-retired-") as folder:
        tmp = Path(folder)
        label = identity(plan, repo)
        try:
            # An earlier round may have begun a raw archive because the bundle failed then. The bundle is tried again
            # all the same: it is a fraction of the size, and the archive's verified parts are still there if it fails.
            if raw:
                raise salvage.Deferred("raw archive")
            if not build(plan, repo, dot, files, tmp):
                plan.published = False
        except (salvage.GitError, OSError, ValueError, Keep, subprocess.SubprocessError) as exc:
            plan.published = False
            if isinstance(exc, Keep) and exc.code not in ("git_error", "unverifiable", "salvage_deferred"):
                raise
            # Free failed temporary packs before allocating the first archive part.
            shutil.rmtree(tmp / "neutral.git", ignore_errors=True)
            (tmp / "code.bundle").unlink(missing_ok=True)
            archive(plan, label, raw_files(plan, repo, dot, files, tmp), tmp)


@cloud.secret_scope()
def save(plan):
    from worker import task_preserve
    tree = plan.tree
    if tree.problem:
        task_inventory.unsafe(tree.problem)
    roots = {repo: (dot, raw) for repo, dot, raw in repositories(plan)}
    if not roots and tree.has_git:
        raise Keep("git_error")
    references(plan.policy, plan.path)
    resume(plan)
    plan.secrets = {}
    groups = groups_of(plan, roots)
    plan.published = bool(roots)
    save_repositories(plan, roots, groups)
    secrets, plan.outputs, plan.sessions = task_preserve.classify(plan.path, plan.facts, plan.job, tree, {})
    if not plan.early:
        plan.sessions = {}  # expired task transcripts are not deliverables
    plan.secrets.update(secrets)
    # When no main checkout exists, do not lose loose source files under repo/.
    if plan.path / "repo" not in roots:
        for name in tree.repo_files:
            file = plan.path / "repo" / name
            if not artifacts.process(Path(name)) and file not in plan.secrets and inspect_file(plan, file):
                plan.outputs.setdefault(file, file.relative_to(plan.path))
    if plan.outputs:
        # An expired multi-repository task must not be retired on the strength
        # of a local retry packet. Preserve unacknowledged data and deliverables too.
        label = hashlib.sha256(b"data:" + plan.before.encode()).hexdigest()[:16]
        with tempfile.TemporaryDirectory(prefix="ar-data-") as folder:
            archive(plan, label, sorted(plan.outputs), Path(folder))
        plan.outputs.clear()
    plan.isolated = True
