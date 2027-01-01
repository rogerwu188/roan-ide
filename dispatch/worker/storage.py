"""an earlier change. Checkpoint project usage inside a disposable low-priority process."""
import asyncio
from bisect import bisect_left, bisect_right
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

INTERVAL = 1800
DAY = 24 * 3600
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
LEGACY = re.compile(r"[ts]_[0-9a-f]{16}")


def _load(path, root, apparent):
    state = dict(version=1, root=str(root), apparent=apparent)
    if path is not None:
        try:
            data = json.loads(path.read_bytes())
            if (all(data.get(k) == v for k, v in state.items())
                    and isinstance(data.get("results"), dict) and isinstance(data.get("pending"), dict)):
                return data
        except (OSError, ValueError, AttributeError):
            pass
    return dict(state, results={}, pending={})


def _save(path, state):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, prefix=".storage-", delete=False)
    try:
        with tmp:
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(json.dumps(state, separators=(",", ":")).encode())
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _inventory(root, shared):
    """Map each independently measurable directory to its project (None for legacy, '' for shared)."""
    skipped = 0
    projects, units = set(), {}

    def dirs(parent, pattern):
        nonlocal skipped
        try:
            if not stat.S_ISDIR(parent.lstat().st_mode):
                return
            with os.scandir(parent) as entries:
                for entry in entries:
                    try:
                        if pattern.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                            yield Path(entry.path)
                    except FileNotFoundError:
                        pass
                    except OSError:
                        skipped += 1
        except FileNotFoundError:
            pass
        except OSError:
            skipped += 1

    # Stable attribution across rounds: project directories, then legacy, then shared.
    for project in sorted(dirs(root / "projects", NAME)):
        projects.add(project.name)
        for task in sorted(dirs(project, NAME)):
            units[task] = project.name
    for path in sorted(dirs(root, LEGACY)):
        units[path] = None
    for path in sorted(set(shared)):
        try:
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode) or stat.S_ISREG(mode):
                units.setdefault(path, "")
        except FileNotFoundError:
            pass
        except OSError:
            skipped += 1
    return projects, units, skipped


def _walk(info, children, work, apparent, expired):
    """Resume a depth-first walk. Only a name per open directory crosses the round boundary."""
    cursor = work["cursor"]
    stack = []

    def enter(s, entries):
        depth = len(stack)
        if depth == len(cursor):
            cursor.append("")
            if not apparent:
                work["bytes"] += s.st_blocks * 512
        # Re-open only the unfinished branch. Names come from scandir, never from the state file.
        entries.sort(key=lambda e: e.name)
        if cursor[depth]:
            seek = bisect_left if len(cursor) > depth + 1 else bisect_right
            del entries[:seek(entries, cursor[depth], key=lambda e: e.name)]
        entries.reverse()  # release each DirEntry and its cached stat as we go
        stack.append(entries)

    def add(s):
        n = s.st_size if apparent else s.st_blocks * 512
        if s.st_nlink > 1:
            work["links"][f"{s.st_dev}:{s.st_ino}"] = n
        else:
            work["bytes"] += n

    if stat.S_ISREG(info.st_mode):
        add(info)
        return True
    enter(info, children)
    while stack:
        depth = len(stack) - 1
        if not stack[-1]:
            del cursor[depth:]
            stack.pop()
            continue
        if expired():
            return False
        entry = stack[-1].pop()
        if entry.name != cursor[depth]:   # the previously unfinished child may have disappeared
            del cursor[depth + 1:]
        cursor[depth] = entry.name
        try:
            s = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(s.st_mode):
                with os.scandir(entry.path) as entries:
                    enter(s, list(entries))
                continue
            if stat.S_ISREG(s.st_mode):
                add(s)
        except FileNotFoundError:
            pass
        except OSError:
            work["skipped"] += 1
        del cursor[depth + 1:]
    return True


def _measure_directory(path, state, apparent, expired):
    key = str(path)
    results, pending = state["results"], state["pending"]
    info = path.lstat()
    children = []
    if stat.S_ISDIR(info.st_mode):
        with os.scandir(path) as entries:
            children = list(entries)
    elif not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError
    identity = [info.st_dev, info.st_ino]
    signature = [*identity, info.st_mtime_ns, len(children)]
    old = results.get(key)
    now = time.time()
    if (old and not old["skipped"] and key not in pending and old["signature"] == signature
            and 0 <= now - old["at"] < DAY):
        old["checked"] = now
        return True
    if old and old["signature"][:2] != identity:
        del results[key]
    work = pending.get(key)
    if not work or work["signature"][:2] != identity:
        work = pending[key] = dict(signature=signature, bytes=0, links={}, skipped=0, cursor=[], started=now)
    if not _walk(info, children, work, apparent, expired):
        return False
    work.pop("cursor")
    work["at"] = work["checked"] = time.time()
    results[key] = pending.pop(key)
    return True


def _prune(root, projects, units, state):
    """Discard results of tasks removed or replaced during this round, including unfinished walks."""
    results, pending = state["results"], state["pending"]
    skipped = 0

    def current(path):
        nonlocal skipped
        try:
            return path.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            skipped += 1
            return None

    for project in list(projects):
        info = current(root / "projects" / project)
        if not info or not stat.S_ISDIR(info.st_mode):
            projects.remove(project)
    live = {}
    for path, project in list(units.items()):
        info = current(path) if not project or project in projects else None
        if info and (stat.S_ISDIR(info.st_mode) or (project == "" and stat.S_ISREG(info.st_mode))):
            live[str(path)] = [info.st_dev, info.st_ino]
        else:
            del units[path]
    for cache in (results, pending):
        for key in list(cache):
            if cache[key]["signature"][:2] != live.get(key):
                del cache[key]
    return skipped


def _report(names, units, state, skipped):
    projects = {name: [] for name in sorted(names)}
    # Deduplicate at aggregation time, including cached directories and partial work. If the
    # first owner is deleted, its surviving link in another directory takes over immediately.
    seen = set()
    shared, legacy, done = 0, [], 0
    for path, project in units.items():
        item = state["results"].get(str(path))
        if item:
            done += 1
        else:
            item = state["pending"].get(str(path))
            if not item:
                continue
        total = item["bytes"]
        for inode, size in item["links"].items():
            if inode not in seen:
                seen.add(inode)
                total += size
        skipped += item["skipped"]
        if project == "":
            shared += total
        else:
            entry = dict(name=path.name, modified=item["signature"][2] // 10**9, bytes=total)
            (legacy if project is None else projects[project]).append(entry)
    groups = {name: dict(bytes=sum(d["bytes"] for d in items),
                         top=sorted(items, key=lambda d: -d["bytes"])[:10])
              for name, items in projects.items()}
    return dict(status="ok", projects=groups, legacy=legacy, shared=shared,
                done=done, total=len(units), skipped=skipped)


def scan(root, shared, apparent=False, *, state_path=None, busy=(), deadline=float("inf"), checkpoint=None):
    if not stat.S_ISDIR(root.lstat().st_mode):  # a missing mount is not a successful zero
        raise NotADirectoryError(root)
    projects, units, skipped = _inventory(root, shared)
    state = _load(state_path, root, apparent)
    results, pending = state["results"], state["pending"]

    # During long walks a blocking filesystem call can outlive the hard watchdog.
    # Leave a usable result in the pipe and a matching cursor on disk before that happens.
    start = time.monotonic()
    interval = min(15, max(.1, (deadline - start) / 3))
    save_at = start + interval

    def expired():
        nonlocal save_at
        now = time.monotonic()
        if now >= deadline:
            return True
        if checkpoint is not None and now >= save_at:
            if state_path is not None:
                _save(state_path, state)
            checkpoint(_report(projects, units, state, skipped))
            save_at = time.monotonic() + interval
        return False

    def priority(path):
        old = results.get(str(path))
        # Finish the first pass even if a running task keeps changing. Rotate cache checks too.
        return (bool(old), path.name not in busy, old["checked"] if old else 0,
                str(path) not in pending, units[path] == "", path)

    for path in sorted(units, key=priority):
        if expired():
            break
        try:
            if not _measure_directory(path, state, apparent, expired):
                break
        except FileNotFoundError:
            del units[path]
        except OSError:
            skipped += 1
            del units[path]

    skipped += _prune(root, projects, units, state)
    if state_path is not None:
        _save(state_path, state)
    return _report(projects, units, state, skipped)


SPACE_INTERVAL = 3600   # at most once an hour
SPACE_KEYS = ("tasks", "mirrors", "backups", "code", "repos", "inbox", "other", "disk_total", "disk_free")


def tree_bytes(path, seen):
    """Allocated bytes under path; symlinks not followed, a hard-linked file counted once (seen)."""
    total, pending = 0, [path]
    while pending:
        p = pending.pop()
        try:
            s = p.lstat()
            if stat.S_ISDIR(s.st_mode):
                pending.extend(p.iterdir())
            elif stat.S_ISREG(s.st_mode) and s.st_nlink > 1:
                if (s.st_dev, s.st_ino) in seen:
                    continue
                seen.add((s.st_dev, s.st_ino))
            elif stat.S_ISLNK(s.st_mode):
                continue
            total += s.st_blocks * 512
        except OSError:   # gone meanwhile, or unreadable: not counted
            continue
    return total


# The other repositories in the home directory (the space report; worker/inbox_trim.py finds the mailbox copies)
def git_dir(path: Path):
    """A repository's git directory: path/.git when it is a directory, or path itself when bare; None otherwise
    (a .git file is a linked worktree or a submodule: its objects live elsewhere)."""
    try:
        dot = path / ".git"
        info = dot.lstat()
        if stat.S_ISDIR(info.st_mode):
            return dot if (dot / "objects").is_dir() and (dot / "HEAD").is_file() else None
        return None
    except FileNotFoundError:
        pass
    except OSError:
        return None
    if path.name.endswith(".git") and (path / "objects").is_dir() and (path / "HEAD").is_file() \
            and (path / "refs").is_dir():
        return path
    return None


def is_mailbox(gitdir: Path) -> bool:
    """A checkout of the project mailbox: on the project-inbox branch, or named after it (project-inbox-live, ...)."""
    if gitdir.name != ".git":
        return False
    if gitdir.parent.name.lower().startswith("project-inbox"):
        return True
    try:
        return (gitdir / "HEAD").read_text(errors="replace").strip() == "ref: refs/heads/project-inbox"
    except OSError:
        return False


def _subdirs(path: Path, limit=5000):
    try:
        with os.scandir(path) as entries:
            out = []
            for entry in entries:
                if len(out) >= limit:
                    break
                if entry.name.startswith(".") or entry.name == "Library" or entry.is_symlink() \
                        or not entry.is_dir(follow_symlinks=False):
                    continue
                out.append(Path(entry.path))
            return sorted(out)
    except OSError:
        return []


def home_repos(home: Path, exclude=()) -> list:
    """Git directories of the repositories at most two levels below home, outside the excluded trees."""
    home = Path(home)
    exclude = [Path(e) for e in exclude]

    def outside(p):
        return not any(p == e or p.is_relative_to(e) for e in exclude)

    out = []
    for first in _subdirs(home):
        if not outside(first):
            continue
        found = git_dir(first)
        if found:
            out.append(found)
            if found == first:   # a bare repository: nothing of ours below it
                continue
        for second in _subdirs(first):
            if outside(second):
                found = git_dir(second)
                if found:
                    out.append(found)
    return out


def space(root, home, install):
    """an earlier change (2026-12-22, 示例工位: 116 GB disk, the cleanup saw 13 GB of it): where this machine's space goes. Only
    fixed directories: the work root's top level (task directories, the repository caches, everything else there),
    ~/agent-runtime-backups, the worker's own code and the other git repositories at most two levels below home. Bytes, plus the disk's total and free."""
    root, home, install = Path(root), Path(home), Path(install)
    seen = set()
    out = dict.fromkeys(SPACE_KEYS, 0)
    code_inside = install != root and install.is_relative_to(root)
    if root.is_dir() and not root.is_symlink():
        for child in root.iterdir():
            if code_inside and (child == install or install.is_relative_to(child)):
                continue
            n = tree_bytes(child, seen)
            if child.name == "projects" or LEGACY.fullmatch(child.name) or re.fullmatch(r"t_[0-9a-f]{16}-retry-\d+",
                                                                                         child.name):
                out["tasks"] += n
            elif child.name == ".mirrors":
                out["mirrors"] += n
            else:
                out["other"] += n
    backups = home / "agent-runtime-backups"
    if backups.is_dir() and not backups.is_symlink():
        out["backups"] = tree_bytes(backups, seen)
    if install.is_dir() and not install.is_symlink() and not root.is_relative_to(install):
        out["code"] = tree_bytes(install, seen)
    counted = []
    for gitdir in home_repos(home, [root, backups, install]):   # other repositories, work tree included
        top = gitdir.parent if gitdir.name == ".git" else gitdir
        if not any(top.is_relative_to(c) for c in counted):
            counted.append(top)
            n = tree_bytes(top, seen)
            out["repos"] += n
            if is_mailbox(gitdir):   # part of repos, and never the cleanup's to delete
                out["inbox"] += n
    usage = shutil.disk_usage(root)
    out.update(disk_total=usage.total, disk_free=usage.free)
    return out


_unfinished = {}      # a child that a dead mount keeps from ending, even after SIGKILL


def _still_there(kind):
    loop, prior = _unfinished.get(kind, (None, None))
    if prior is not None and prior.returncode is None and loop is asyncio.get_running_loop():
        return True          # the next round would only leave another one beside it
    _unfinished.pop(kind, None)
    return False


async def measure_space(root, home, install, timeout=300):
    if _still_there("space"):
        return None
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", __file__, "--space", str(root), str(home), str(install),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        data, _ = await asyncio.wait_for(proc.communicate(), timeout)
        report = json.loads(data) if proc.returncode == 0 else None
        if isinstance(report, dict) and all(type(report.get(k)) is int and report[k] >= 0 for k in SPACE_KEYS):
            from common import machine   # not at the top: this file also runs by itself with -I
            if machine.is_wsl():   # the child runs isolated (-I) and only knows the Linux disk
                usage = await asyncio.to_thread(machine.disk_usage, root)
                report.update(disk_total=usage.total, disk_free=usage.free)
            return report
        return None
    except (asyncio.TimeoutError, ValueError):
        return None
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            _unfinished["space"] = asyncio.get_running_loop(), proc


async def space_loop(worker):
    """A low-priority child process, hourly: never on the lease path."""
    from worker import homecache
    await asyncio.sleep(60)
    while True:
        start = asyncio.get_running_loop().time()
        try:
            report = await measure_space(worker.work_root, Path.home(), homecache.install_dir())
            if report:
                worker.space_report = report
        except Exception:
            pass
        await asyncio.sleep(max(60, SPACE_INTERVAL - (asyncio.get_running_loop().time() - start)))


async def measure(root, timeout=120, *, state_dir=None, busy=()):
    if _still_there("storage"):
        return {"status": "timeout"}
    # Leave time for the atomic checkpoint and JSON report before the hard limit on a stuck mount.
    deadline = time.monotonic() + timeout - min(3, timeout * .15)
    state_path = (state_dir or Path(root) / ".state") / "storage.json"
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", __file__, str(root), str(state_path), str(deadline), *busy,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024)
    latest = None

    async def receive():
        nonlocal latest
        async for line in proc.stdout:
            if line.endswith(b"\n"):
                latest = line
        await proc.wait()

    try:
        await asyncio.wait_for(receive(), timeout)
        return json.loads(latest) if latest else {"status": "error"}
    except asyncio.TimeoutError:
        return json.loads(latest) if latest else {"status": "timeout"}
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), 1)
            except asyncio.TimeoutError:
                # A stalled NAS syscall can delay SIGKILL. asyncio reaps the child on exit.
                _unfinished["storage"] = asyncio.get_running_loop(), proc


async def loop(worker):
    while True:
        start = asyncio.get_running_loop().time()
        worker.storage_report = {"status": "scanning"}
        try:
            root = Path(os.getenv("AGENT_RUNTIME_STORAGE_ROOT") or worker.work_root).expanduser()
            timeout = max(1, min(1500, int(os.getenv("AGENT_RUNTIME_STORAGE_TIMEOUT", "120"))))
            worker.storage_report = await measure(root, timeout, state_dir=getattr(worker, "state_dir", None),
                                                  busy=tuple(getattr(worker, "busy_dirs", ())))
        except Exception:
            worker.storage_report = {"status": "error"}
        await asyncio.sleep(INTERVAL - (asyncio.get_running_loop().time() - start))


if __name__ == "__main__":
    if hasattr(os, "nice"):
        os.nice(15)
    if shutil.which("ionice"):
        subprocess.run(["ionice", "-c3", "-p", str(os.getpid())], stdout=subprocess.DEVNULL)
    if sys.argv[1:2] == ["--space"]:
        print(json.dumps(space(*sys.argv[2:5])))
        raise SystemExit(0)
    base = Path(sys.argv[1])
    defaults = ".mirrors:.envs:~/.cache/pip:~/.cache/uv:~/.npm/_cacache"
    if not (base / ".cache").is_symlink():
        defaults += ":.cache/uv"
    paths = os.getenv("AGENT_RUNTIME_STORAGE_SHARED", defaults)

    def emit(report):
        print(json.dumps(report), flush=True)

    options = {}
    if len(sys.argv) > 2:
        options.update(state_path=Path(sys.argv[2]), deadline=float(sys.argv[3]),
                       busy=set(sys.argv[4:]), checkpoint=emit)
    emit(scan(base, [base / Path(p).expanduser() for p in paths.split(":") if p],
              os.getenv("AGENT_RUNTIME_STORAGE_MODE") == "apparent", **options))
