"""Disk pressure follow-up. Only locally issued, unchanged candidates can be confirmed."""
import hashlib
import json
import os
import shutil
import stat
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

from common.disk_goal import GB
from worker import clean_policy, cleanup, cleanup_audit, homecache, pace, project_cleanup, resguard

MAC = sys.platform == "darwin"
VOLUME = Path("/System/Volumes/Data" if MAC else "/")
DAY = 86400
LIMIT = 30
REVIEW = {"outputs", "Downloads", ".colima", ".docker", "Docker"}
PRIVATE = {".ssh", ".gnupg", ".aws", ".config", ".codex", ".claude", ".local", ".sampleproject-cleanup",
           "Library", ".cache", ".kube", ".git"}


def identity(p):
    s = p.lstat()
    return f"{s.st_dev}:{s.st_ino}:{s.st_ctime_ns}"


def run(cmd, timeout=LIMIT):
    try:
        return homecache.run_limited(cmd, timeout)
    except OSError:
        return 1, b""


def measure(p, deadline=None):
    row = {"path": str(p), "bytes": None}
    try:
        row["mtime"] = int(p.stat().st_mtime)
        timeout = LIMIT if deadline is None else min(LIMIT, deadline - time.monotonic())
        result = run(["du", "-skx", str(p)], pace.left(timeout)) if timeout > 0 and not pace.over() else None
        if result is None:
            row["status"] = "未测完"
        else:
            code, data = result
            size = data.split(b"\t", 1)[0]
            if size.isdigit():
                row["bytes"] = int(size) * 1024
            if code or row["bytes"] is None:
                row["status"] = "无权限"
    except FileNotFoundError:
        row["status"] = "不存在"
    except OSError:
        row["status"] = "无权限"
    return row


def large_files(home, busy):
    cmd = ["find", str(home), "-xdev"]
    for path in busy:
        # find -path treats its argument as a glob.
        literal = "".join("\\" + c if c in r"\*?[]" else c for c in str(path))
        cmd += ["-path", literal, "-prune", "-o"]
    result = run(cmd + ["-type", "f", "-size", f"+{GB-1}c", "-print0"], pace.left(LIMIT)) if not pace.over() else None
    if result is None:
        return [], "未测完"
    rows = []
    for name in result[1].split(b"\0"):
        if not name:
            continue
        p = Path(os.fsdecode(name))
        try:
            s = p.lstat()
            if stat.S_ISREG(s.st_mode) and s.st_size >= GB and not any(p.is_relative_to(b) for b in busy):
                rows.append(dict(path=str(p), bytes=s.st_size, mtime=int(s.st_mtime), kind="大文件"))
        except OSError:
            continue
    return sorted(rows, key=lambda r: -r["bytes"]), "无权限" if result[0] else ""


def allowed(p, home, root):
    if (not p.is_relative_to(home) or p == home or p.resolve(strict=True) != p or p.is_mount()
            or p.is_relative_to(root) or root.is_relative_to(p) or any(ord(c) < 32 for c in str(p))):
        return False
    # A large file may itself be inside a checkout or an output directory. No
    # amount of free space or manual confirmation proves it has been delivered.
    if homecache.PROTECTED_TREES.intersection(p.relative_to(home).parts):
        return False
    for parent in p.parents:
        if parent == home:
            break
        if cleanup.git_marker(parent / ".git") or ((parent / "HEAD").is_file() and (parent / "objects").is_dir()):
            return False
    if p in homecache.docker_dirs(home):
        return p.is_dir()
    if p.parent in (home / ".cache", home / ".local/share"):
        return p.is_dir()
    if p.relative_to(home).parts[0] in PRIVATE:
        return False
    return (p.parent == home and p.is_dir()) or (p.is_file() and p.stat().st_size >= GB)


def investigate(home, root, busy, disk, mac=MAC):
    measured, confirm = [], []
    busy = [*busy, root]
    bases = [home, home / ".cache", home / ".local/share"]
    if mac:
        bases.append(home / "Library")
    dirs = []
    for base in bases:
        try:
            if base.resolve() == base:
                dirs.extend(p for p in base.iterdir() if not p.is_symlink() and p.is_dir())
        except FileNotFoundError:
            continue
        except OSError:
            measured.append(dict(path=str(base), status="无权限"))
    docker = homecache.docker_dirs(home)
    if mac and docker[1].is_dir() and docker[1].resolve() == docker[1]:
        dirs.append(docker[1])
    outside = ["/opt", "/usr/local", "/var", "/tmp"]
    outside += (["/Applications", "/Library", "/private/var/folders"] if mac else
                ["/usr", "/srv", "/var/log/journal", "/run/log/journal", "/var/cache/apt", "/var/lib/docker"])
    # Include unrecognised data-volume roots. Skip virtual filesystems and separate mounts.
    known = {Path(p).name for p in outside} | {"dev", "proc", "sys", "run", "Volumes", "System", "private"}
    try:
        for p in VOLUME.iterdir():
            if (p.name not in known and not p.is_symlink() and not p.is_mount()
                    and not home.is_relative_to(p) and p.is_dir()):
                outside.append(str(p))
    except OSError:
        measured.append(dict(path=str(VOLUME), status="无权限"))
    deadline = time.monotonic() + 120
    with pace.Workers(4) as pool:
        big = pool.submit(large_files, home, busy)
        # Give the home and the rest of the data volume separate time budgets.
        prefix = VOLUME / home.relative_to("/")
        excluded = [prefix, *(VOLUME / p.relative_to("/") for p in busy if p.is_absolute())]
        outside_files = pool.submit(large_files, VOLUME, excluded) if home != VOLUME else None
        def separate(p):
            return not p.is_relative_to(root) and not root.is_relative_to(p)
        roots = dict.fromkeys(p for p in [home, *(Path(x).resolve() for x in outside)] if separate(p))
        dirs = [p for p in dirs if separate(p)]
        totals = list(pool.map(lambda p: measure(p, deadline), roots))
        children = sorted(pool.map(lambda p: measure(p, deadline), dirs), key=lambda r: -(r["bytes"] or 0))
        files, error = big.result()
        if outside_files:
            more, status = outside_files.result()
            files.extend(more)
            if status:
                measured.append(dict(path=str(VOLUME), kind="家目录外大文件", status=status))
    # Only disjoint roots on this volume contribute. Drill-down rows never count twice.
    counted = []
    used = 0
    # If du could not finish the home root, count the measured children instead.
    accounting = [*totals, *children]
    for row in sorted(accounting, key=lambda r: len(Path(r["path"]).parts)):
        p = Path(row["path"])
        try:
            if (row["bytes"] is not None and p.stat().st_dev == VOLUME.stat().st_dev
                    and not any(p.is_relative_to(q) or q.is_relative_to(p) for q in counted)):
                used += row["bytes"]
                counted.append(p)
        except OSError:
            pass
    measured.extend(totals)
    measured.extend(children)
    measured.extend(files)
    if error:
        measured.append(dict(path=str(home), kind="大文件", status=error))
    for r in children + files:
        p = Path(r["path"])
        if p not in docker and p.name not in REVIEW and (r["bytes"] or 0) < GB:
            continue
        try:
            if allowed(p, home, root) and not any(p.is_relative_to(b) or b.is_relative_to(p) for b in busy):
                action = ("请先退出 Docker 或 Colima 并备份镜像和卷" if p in docker or p.name in REVIEW - {"outputs", "Downloads"}
                          else "核对内容并备份后删除")
                confirm.append(dict(r, action=action, identity=identity(p),
                                    other_volume=p.stat().st_dev != VOLUME.stat().st_dev))
        except (OSError, RuntimeError):
            continue
    # System roots and protected trees are inspection-only, never deletion targets.
    listed = {r["path"] for r in confirm}
    for r in totals[1:] + children + files:
        p = Path(r["path"])
        if (r["path"] not in listed and (r.get("bytes") or 0) >= GB
                and not any(p.is_relative_to(b) for b in busy)):
            confirm.append(dict(r, inspect_only=True, action="在本机查看明细，按应用规则处理"))
    if mac:
        result = run(["tmutil", "listlocalsnapshots", "/"])
        row = dict(path="/", kind="本地快照", bytes=None, mtime=None)
        if result is None or result[0]:
            row["status"] = "未测完" if result is None else "无权限"
        else:
            names = [x for x in result[1].splitlines() if x.startswith(b"com.apple.TimeMachine.")]
            row["count"] = len(names)
            if names:
                try:
                    stamp = max(names).decode().split(".")[3]
                    row["mtime"] = int(datetime.strptime(stamp, "%Y-%m-%d-%H%M%S").timestamp())
                except (ValueError, IndexError):
                    pass
                confirm.append(dict(row, action="在本机终端执行，需 sudo"))
        measured.append(row)
    measured.sort(key=lambda r: -(r.get("bytes") or 0))
    confirm.sort(key=lambda r: -(r.get("bytes") or 0))
    return dict(id=uuid.uuid4().hex, at=int(time.time()), volume=str(VOLUME), total_bytes=disk.total,
                used_bytes=disk.used, free_bytes=disk.free, measured=measured,
                needs_confirm=confirm, unaccounted_bytes=max(0, disk.used - used))


def raise_error(error):
    raise error


def confirm_delete(deep, command, home, root, busy):
    path = command["path"]
    result = dict(request_id=command["request_id"], path=path, freed_bytes=0, status="已拒绝")
    if not deep or command.get("id") != deep["id"]:
        return result
    if command.get("reviewed"):
        for manual in deep["needs_confirm"]:
            if manual["path"] == path and (manual.get("inspect_only") or manual.get("kind") == "本地快照"):
                deep["needs_confirm"].remove(manual)
                result["status"] = "已核对"
                break
        return result
    row = next((r for r in deep["needs_confirm"] if r["path"] == path and r.get("identity")), None)
    if not row:
        return result
    p = Path(path)
    try:
        guard = homecache.Guard(homecache.in_use_snapshot(), busy())
        if not (allowed(p, home, root) and guard.allows(p, home)) or cleanup.Policy(root).protected(p):
            result["status"] = "受保护或正在使用"
            return result
        before = shutil.disk_usage(p.parent).free
        if identity(p) != row["identity"]:
            result["status"] = "路径已变化"
            return result
        if p.is_dir():
            # Never cross into a nested mount or a protected subtree, even with confirmation.
            policy = cleanup.Policy(root)
            for parent, dirs, files in pace.walk(p, onerror=raise_error):
                if (homecache.PROTECTED_TREES.intersection(dirs + files)
                        or ("HEAD" in files and "objects" in dirs)):
                    return result
                for name in dirs:
                    child = Path(parent, name)
                    if policy.protected(child) or child.is_mount():
                        return result
                for name in files:
                    if policy.protected(Path(parent, name)):
                        return result
            guard = homecache.Guard(homecache.in_use_snapshot(), busy())
            if not guard.allows(p, home) or identity(p) != row["identity"]:
                return result
            with cleanup_audit.removal(p, "waived"):
                cleanup._force_rmtree(p)
        else:
            cleanup_audit.unlink(p, "waived")
        result.update(status="已删除", freed_bytes=max(0, shutil.disk_usage(p.parent).free - before))
        deep["needs_confirm"] = [r for r in deep["needs_confirm"] if not Path(r["path"]).is_relative_to(p)]
    except (OSError, RuntimeError) as exc:
        result["status"] = type(exc).__name__
    return result


def record_temp(path):
    """Record worker creation outside the temporary tree. Keep the directory fd open during use."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        metadata = path.parent / ".ar-meta"
        metadata.mkdir(mode=0o700, exist_ok=True)
        if not metadata.is_symlink():
            s = os.fstat(fd)
            token = uuid.uuid4().hex
            with (path / ".ar-created").open("x") as marker:
                marker.write(token)
            with (metadata / (path.name + ".created")).open("x") as out:
                json.dump([s.st_dev, s.st_ino, token], out)
        return fd
    except Exception:
        os.close(fd)
        raise


def matches_record(p, record):
    marker = p / ".ar-created"
    s = p.lstat()
    return (stat.S_ISDIR(s.st_mode) and not record.parent.is_symlink()
            and not record.is_symlink() and record.is_file() and record.stat().st_size < 256
            and not marker.is_symlink() and marker.is_file() and marker.stat().st_size == 32
            and json.loads(record.read_text()) == [s.st_dev, s.st_ino, marker.read_text()])


def recorded(root):
    meta = root / ".ar-meta"
    if meta.is_symlink():
        return
    for record in meta.glob("*.created"):
        name = record.stem
        if not (name.startswith("tmp-") or name.endswith("-tmp")) or record.is_symlink():
            continue
        p = root / name
        try:
            if matches_record(p, record):
                yield p, record
        except (ValueError, OSError):
            continue


# Unlike the package caches, shared memory can fill up on a host with ample disk space.
TMP_ROOT = Path(os.environ.get("AGENT_RUNTIME_CLEAN_TMP_ROOT") or "/tmp")
SHM_ROOT = Path(os.environ.get("AGENT_RUNTIME_CLEAN_SHM_ROOT") or "/dev/shm")


def tmp_visibility():
    """systemd PrivateTmp=yes bind-mounts a subdirectory. Disconnected mode can mount a new tmpfs."""
    if not sys.platform.startswith("linux") or TMP_ROOT != Path("/tmp"):
        return ""
    private = "执行器使用私有 /tmp，真实 /tmp 不可见，未清理"
    mounts = []
    try:
        mounts = Path("/proc/self/mountinfo").read_text().splitlines()
        for line in mounts:
            fields = line.split()
            if fields[4] == "/tmp" and "systemd-private-" in fields[3]:
                return private
        if not os.path.samestat(TMP_ROOT.stat(), Path("/proc/1/root/tmp").stat()):
            return private
    except (OSError, ValueError, IndexError):
        # A non-root worker often cannot stat PID 1's root. No separate mount means
        # /tmp is inherited with the root filesystem.
        if not mounts or any(line.split()[4:5] == ["/tmp"] for line in mounts):
            return "无法确认是否为私有 /tmp，未清理真实 /tmp"
    return ""


def scratch_tree(path, policy, deadline):
    """Size and identity of the complete tree, including Git metadata. Never follow directory links."""
    top = path.lstat()
    if (not stat.S_ISDIR(top.st_mode) or path.is_mount() or top.st_uid != os.getuid()
            or path.resolve(strict=True) != path or policy.protected(path)):
        raise cleanup.Keep("unsafe_path")
    original = identity(path)
    newest, size, repos = top.st_mtime, top.st_blocks * 512, []
    code = False
    stamp = hashlib.sha256()
    for parent, dirs, files in pace.walk(path, onerror=raise_error):
        base = Path(parent)
        dirs.sort()
        if ".git" in dirs or ".git" in files:
            repos.append(base)
        elif "HEAD" in files and "objects" in dirs and base.name != ".git":
            raise cleanup.Keep("unsafe_repo")
        for name in sorted(dirs + files):
            if time.monotonic() > deadline:
                raise TimeoutError
            item = base / name
            st = item.lstat()
            if (st.st_uid != top.st_uid or st.st_dev != top.st_dev or policy.protected(item)
                    or name in ("outputs", ".codex", ".claude", ".ssh", ".gnupg")
                    or stat.S_ISDIR(st.st_mode) and item.is_mount()
                    or stat.S_ISLNK(st.st_mode) and ".git" in item.parts):
                raise cleanup.Keep("protected")
            newest = max(newest, st.st_mtime)
            size += st.st_blocks * 512 or st.st_size
            stamp.update(os.fsencode(name) + b"\0" + f"{st.st_ino}:{st.st_ctime_ns}\n".encode())
            if stat.S_ISREG(st.st_mode) and name in (
                    "pyproject.toml", "package.json", "Cargo.toml", "go.mod", "CMakeLists.txt", "pom.xml"):
                code = True
    return original, stamp.digest(), newest, size, repos, code


def sweep_scratch(policy, busy):
    """L1 receipts include retained work even if the disk target is already met."""
    rows = []
    visibility = tmp_visibility()
    if visibility:
        rows.append(dict(name="/tmp", removed=0, freed_bytes=0, note=visibility))
    deadline = time.monotonic() + homecache.WALK_BUDGET
    cutoff = time.time() - homecache.TMP_AGE
    for root, shm in ((SHM_ROOT, True), (TMP_ROOT, False)):
        if visibility and not shm:
            continue
        try:
            if root.is_symlink() and not (MAC and root == Path("/tmp") and root.resolve() == Path("/private/tmp")):
                raise OSError
            base = root.resolve(strict=True)
            paths = sorted(base.iterdir())
        except FileNotFoundError:
            continue
        except (OSError, RuntimeError):
            rows.append(dict(name=str(root), removed=0, freed_bytes=0, note="无法检查，已跳过"))
            continue
        for path in paths:
            if (shm and resguard.SYSTEM_SHM.search(path.name)) or (not shm and not path.name.startswith("tmp.")):
                continue
            row = dict(name="共享内存目录" if shm else "临时代码副本", path=str(path), removed=0, freed_bytes=0)
            try:
                st = path.lstat()
                if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or path.is_mount()
                        or path.name in homecache.PROTECTED_TREES or policy.work.is_relative_to(path)
                        or any(r.is_relative_to(path) for r in policy.roots)):
                    continue
                tree = scratch_tree(path, policy, deadline)
                original, _, newest, size, repos, code = tree
                if not shm and not repos and not code:
                    continue
                row["bytes"] = size
                for repo in repos:
                    cleanup.scratch_repo_safe(repo)
                if newest > cutoff:
                    continue
                if not homecache._tmp_idle(path, homecache.Guard(set(), busy())):
                    raise cleanup.Keep("running")
                # A partial lsof or /proc scan is not evidence of idleness. Recheck
                # every nested mtime and the live claims after the Git probes.
                used = homecache.in_use_snapshot()
                if used is None or used == homecache.UNKNOWN:
                    raise cleanup.Keep("unknown")
                if (clean_policy.opened(path, strict=True) or tree != scratch_tree(path, policy, deadline)
                        or not homecache._tmp_idle(path, homecache.Guard(used, busy()))
                        or identity(path) != original):
                    raise cleanup.Keep("running")
                if policy.preview(path):
                    continue
                before = shutil.disk_usage(base).free
                if not os.path.samestat(st, path.lstat()) or identity(path) != original:
                    raise cleanup.Keep("running")
                cleanup._force_rmtree(path)
                row.update(removed=1, freed_bytes=max(0, shutil.disk_usage(base).free - before))
            except cleanup.Keep as exc:
                if exc.code in ("unsafe_repo", "protected") and "bytes" not in row:
                    row["bytes"] = measure(path, deadline)["bytes"]
                policy.reasons[exc.code] += 1
                why = exc.detail if exc.code == "unknown" else None
                row["note"] = "保留，" + (why or cleanup.FINISHED_LABELS.get(exc.code, "无法确认占用或仓库状态"))
            except clean_policy.ERRORS:
                row["note"] = "无法完成检查或删除，未确认清理"
            rows.append(row)
    return rows


def sweep_local(policy, home, busy, active, *, machine_num=None):
    """machine_num: accepted for older callers; every machine follows the same rules."""
    root = policy.work
    rows = sweep_native_sessions(policy, home, busy)
    return rows + sweep_dirs(policy, busy, [(p, None) for p in root.glob("s_*")
                                            if active is not None and p.name not in active])


def sweep_native_sessions(policy, home, busy):
    """an earlier change / C: the session files of this worker's own tasks older than retention.DAYS (cleanup.own_sessions);
    the machine owner's sessions are never touched."""
    before = shutil.disk_usage(home).free
    n = cleanup.own_sessions(home, policy.work, policy, None, busy())
    return [dict(path=str(home / cleanup.SESSION_BASES[0]), removed=n,
                 freed_bytes=max(0, shutil.disk_usage(home).free - before))] if n else []


def sweep_recorded(policy, busy):
    return sweep_dirs(policy, busy, recorded(policy.work))


def sweep_dirs(policy, busy, candidates):
    root = policy.work
    rows = []
    for p, record in candidates:
        try:
            if (not p.is_dir() or p.is_symlink() or p.name in policy.busy
                    or not homecache.Guard(homecache.in_use_snapshot(), busy()).allows(p, root)):
                continue
            if not record and homecache.newest_change(p, time.monotonic() + LIMIT) >= time.time() - 2 * DAY:
                continue
            before = shutil.disk_usage(root).free
            if record and not matches_record(p, record):
                continue
            if cleanup.remove_dir(root, p, policy):
                rows.append(dict(path=str(p), removed=1, freed_bytes=max(0, shutil.disk_usage(root).free - before)))
                if record:
                    record.unlink(missing_ok=True)
        except (ValueError, OSError):
            continue
    return rows


def uploaded_outputs(policy, task, facts, busy):
    """Verify each file independently. An uploaded sibling does not authorize the whole directory."""
    base = task / "outputs"
    if (facts.get("status") not in cleanup.TERMINAL or facts.get("outputs") != "uploaded"
            or facts.get("session_busy") or facts.get("session_latest") or task.name != cleanup.task_id_of(task.name)
            or not base.is_dir() or base.resolve() != base or (task / ".git").exists()):
        return
    hashes = facts.get("ready_hashes", facts.get("uploaded_hashes", {}))
    before = shutil.disk_usage(base).free
    count = 0
    for p in base.iterdir():
        if p.name not in hashes or p.is_symlink() or not p.is_file():
            continue
        policy.check(p)
        with p.open("rb") as stream:
            original = os.fstat(stream.fileno())
            hasher = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                hasher.update(chunk)
            digest = hasher.hexdigest()
        if (digest in hashes[p.name] and homecache.Guard(homecache.in_use_snapshot(), busy()).allows(p, base)
                and task.name not in policy.busy and os.path.samestat(original, p.lstat())
                and original.st_ctime_ns == p.lstat().st_ctime_ns):
            cleanup_audit.unlink(p, "uploaded")
            count += 1
    if count:
        return dict(path=str(base), removed=count, freed_bytes=max(0, shutil.disk_usage(base).free - before))


PYCACHE = "__pycache__"


def tracked_pycache(repo):
    """The __pycache__ directories holding files Git tracks in repo, None when Git cannot tell."""
    try:
        listed = project_cleanup.git(repo, "ls-files", "-z", "--", f":(glob)**/{PYCACHE}/**", local_only=True)
    except (cleanup.Keep, *clean_policy.ERRORS):
        return None
    return {(repo / name).parent for name in listed.split("\0") if name}


def drop_pycache(parent_fd, sources, path):
    """Remove __pycache__ below parent_fd when it holds nothing but bytecode of the files in sources.
    -> bytes freed, None when it stays. The parent keeps its mtime: this is no use of the task directory."""
    fd = os.open(PYCACHE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        names, freed, checked = os.listdir(fd), 0, {}
        for name in names:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (not stat.S_ISREG(st.st_mode) or not name.endswith(".pyc")
                    or name.split(".", 1)[0] + ".py" not in sources):
                return None
            checked[name] = st
            freed += st.st_blocks * 512 if st.st_nlink == 1 else 0
        with cleanup_audit.removal(path, "bytecode", freed):
            for name, info in checked.items():
                os.unlink(name, dir_fd=fd)
                cleanup._add_removed(info)
            before = os.fstat(parent_fd)
            os.rmdir(PYCACHE, dir_fd=parent_fd)
        os.utime(parent_fd, ns=(before.st_atime_ns, before.st_mtime_ns))
    finally:
        os.close(fd)
    return freed


def sweep_pycache(policy, task, facts):
    """The rebuildable __pycache__ directories of one ended task's directory inside the work root. Never outputs/,
    the worker's own .ar-* directories, repository metadata, another file system, or anything Git tracks; a keep
    flag, a protected path or a process with the directory open keeps all of it."""
    if ((facts or {}).get("status") not in cleanup.TERMINAL or facts.get("session_busy") or not cleanup.inside(policy.work, task)
            or not task.is_dir() or task.name in policy.busy):
        return
    cleanup.strip_guard(policy, task)
    policy.idle(task)
    device, count, freed = task.lstat().st_dev, 0, 0
    tracked = {}   # directory -> the tracked __pycache__ directories of the repository it belongs to
    for parent, dirs, files, fd in os.fwalk(task, follow_symlinks=False):
        pace.tick(1 + len(dirs) + len(files))
        here = Path(parent)
        if ".git" in dirs or ".git" in files:
            tracked[here] = tracked_pycache(here)
        elif here != task:
            tracked[here] = tracked[here.parent]
        else:
            tracked[here] = set()
        kept = []
        for name in dirs:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (stat.S_ISDIR(st.st_mode) and st.st_dev == device and name != ".git"
                    and not (here == task and (name == "outputs" or name.startswith(".ar-")))):
                kept.append(name)
        dirs[:] = [name for name in kept if name != PYCACHE]
        known = tracked[here]
        if PYCACHE not in kept or known is None or here / PYCACHE in known or policy.preview(here / PYCACHE):
            continue
        try:
            size = drop_pycache(fd, set(files), here / PYCACHE)
        except OSError:
            continue
        if size is not None:
            count, freed = count + 1, freed + size
    if count:
        policy.removed += count
        return dict(path=str(task), kind=PYCACHE, removed=count, freed_bytes=freed)
