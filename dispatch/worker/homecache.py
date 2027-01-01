"""an earlier change# (2026-12-18, 示例工位/示例工位 freed 0.00 GB): where the disk went, and the home-folder caches a fixed whitelist may
clear. Everything here is a fixed rule: no AI judgement, no path outside the listed bases.

measure(): the usage breakdown of the work root and of the home folder's usual big consumers, one `du` per item
(MEASURE_TIMEOUT seconds each; one that does not finish is reported as such, not as zero).
clean(): the whitelist. Package managers clean their own caches with their own fixed commands (uv cache prune,
pip cache purge, npm cache clean --force, pnpm store prune); old Playwright browser builds, model files nobody
read for 30 days, stale temp downloads, the worker's own old logs, stale developer caches on macOS and trash older
than 7 days are deleted here. Docker data, the system journal and the user's documents are only measured.
A path open in any process (fd, cwd, exe, mapping) or named on a running command line is never deleted; when that
cannot be determined, nothing is deleted directly (the package managers' own commands still run)."""
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

from common import disk_goal, retention
from worker import clean_policy, pace
from worker.clean_policy import undeleted

GB = disk_goal.GB
DAY = 86400
MEASURE_TIMEOUT = 20          # seconds per breakdown item
TOP = 12                      # breakdown items reported
COMMAND_TIMEOUT = 600         # seconds per package-manager command
MODEL_DAYS, TEMP_DAYS, DEV_CACHE_DAYS, TRASH_DAYS = 30, 14, 14, 7
LOG_DAYS = retention.DAYS   # an earlier change / C: the worker's own rotated logs, one retention period
LOG_TAIL = 64 << 20
LOG_ROTATE_AT = 1 << 20       # a live log is rotated once it holds this much           # a rotated log keeps at most its last 64 MB
WALK_BUDGET = 120             # seconds a single walk (temp downloads, staleness) may take
TEMP_NAME = re.compile(r".*\.(?:tmp|temp|part|partial|download|crdownload|incomplete)$|^tmp[A-Za-z0-9_.-]*$", re.I)
PLAYWRIGHT = re.compile(r"(?P<name>[a-z][a-z0-9_]*?)-(?P<rev>[0-9]+)")
# ~/.cache entries handled by their own rule (or measured on their own): the temp-download walk skips them
OWN_CACHE = {"uv", "pip", "huggingface", "torch", "ms-playwright", "pnpm"}
MEASURED_CACHE = {"uv", "pip", "huggingface", "torch", "ms-playwright"}
# macOS ~/Library/Caches entries that belong to developer tools: their entries untouched for DEV_CACHE_DAYS go
MAC_DEV_CACHES = ("pip", "uv", "Yarn", "pnpm", "go-build", "node-gyp", "Homebrew", "electron", "electron-builder",
                  "puppeteer", "typescript", "CocoaPods", "org.carthage.CarthageKit", "JetBrains",
                  "com.microsoft.VSCode.ShipIt", "com.github.Electron.ShipIt", "../Developer/Xcode/DerivedData")
MANUAL = "需人工处理"
SPARES = "备用副本 .spares"


def low_disk(free: int, total: int) -> bool:
    return disk_goal.below_red_line(free)


def cache_dir(home: Path) -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    return Path(xdg) if xdg and Path(xdg).is_absolute() else home / ".cache"


def install_dir() -> Path:
    return Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ breakdown

def docker_dirs(home: Path):
    return (home / ".local/share/docker", home / "Library/Containers/com.docker.docker")


def items(root: Path, home: Path, mac: bool = sys.platform == "darwin") -> list[dict]:
    """[{name, paths, cleanable}] in a fixed order. cleanable False: measured only (需人工处理)."""
    from worker import deps
    cache, lib = cache_dir(home), home / "Library/Caches"

    def children(parent: Path, skip) -> list:
        try:
            return [p for p in parent.iterdir() if p.name not in skip]
        except OSError:
            return []
    task_dirs = [root / "projects"] + sorted(p for p in children(root, ()) if p.name.startswith("t_"))
    worker_uv = root / deps.UV_CACHE
    known_root = {"projects", ".mirrors", ".spares", ".envs", "tools", worker_uv.parent.name}
    other = [p for p in children(root, known_root) if not p.name.startswith("t_")]
    uv = [cache / "uv", lib / "uv"]
    if not worker_uv.parent.is_symlink() and worker_uv.parent != cache:
        other.extend(children(worker_uv.parent, {worker_uv.name}))
        uv.append(worker_uv)
    out = [
        ("任务目录", task_dirs, True),
        ("镜像 .mirrors", [root / ".mirrors"], True),
        (SPARES, [root / ".spares"], True),
        ("依赖环境 .envs", [root / ".envs"], True),
        ("运行时工具 tools", [root / "tools"], False),
        ("工作目录其他", other, False),
        ("uv 缓存", uv, True),
        ("pip 缓存", [cache / "pip", lib / "pip"], True),
        ("HuggingFace 缓存", [cache / "huggingface"], True),
        ("torch 缓存", [cache / "torch"], True),
        ("Playwright 浏览器", [cache / "ms-playwright", lib / "ms-playwright"], True),
        ("npm 缓存", [home / ".npm"], True),
        ("pnpm store", [home / ".pnpm-store", home / ".local/share/pnpm/store", home / "Library/pnpm/store"], True),
        ("~/.cache 其他", children(cache, MEASURED_CACHE), True),
        ("Cargo registry", [home / ".cargo/registry"], False),
        ("Gradle", [home / ".gradle"], False),
        ("Docker 数据", [Path("/var/lib/docker"), *docker_dirs(home)], False),
        ("系统日志 journal", [Path("/var/log/journal")], False),
        ("废纸篓", [home / ".local/share/Trash", home / ".Trash"], True),
        ("worker 日志", [install_dir() / "logs"], True),
        ("用户文档", [home / "Documents", home / "Downloads", home / "Desktop"], False),
    ]
    if mac:
        out.insert(13, ("~/Library/Caches 其他", children(lib, {"uv", "pip", "ms-playwright"}), True))
    return [{"name": n, "paths": [p for p in ps if (p.is_dir() or p.is_file()) and not p.is_symlink()],
             "cleanable": c} for n, ps, c in out]


def du_command(paths) -> list:
    cmd = ["du", "-sk", "--", *map(str, paths)]
    return (["nice", "-n", "15"] + cmd) if shutil.which("nice") else cmd


def run_limited(cmd, timeout):
    """-> (returncode, stdout) or None when it did not finish in time (the process is killed)."""
    proc = subprocess.Popen(pace.gently(cmd), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            pass   # stuck in the kernel (a stalled mount): left to exit on its own
        return None


def measure_one(paths, timeout=MEASURE_TIMEOUT, command=du_command) -> dict:
    """{bytes} or {bytes: None, timeout: True}. du's own errors (unreadable parts) still count what it read,
    marked partial (Docker's and the journal's directories are often not readable by the worker's user)."""
    if not paths:
        return {"bytes": 0}
    result = run_limited(command(paths), timeout)
    if result is None:
        return {"bytes": None, "timeout": True}
    total = 0
    for line in result[1].decode(errors="replace").splitlines():
        head = line.split("\t", 1)[0].strip()
        if head.isdigit():
            total += int(head) * 1024
    return {"bytes": total, "partial": True} if result[0] != 0 else {"bytes": total}


def measure(root: Path, home: Path, *, timeout=MEASURE_TIMEOUT, command=du_command, mac=None,
            usage=shutil.disk_usage) -> list[dict]:
    """The breakdown for the report: [{name, bytes, cleanable[, timeout]}], biggest first, TOP items.
    An item that did not finish comes first (bytes None: 未测完). 「其他（系统/应用）」 is what the home folder's
    disk holds beyond the measured items on it, when every item on that disk finished."""
    listed = items(root, home, sys.platform == "darwin" if mac is None else mac)
    def one(item):
        if item["name"] == "任务目录" and pace.CURRENT.get() is not None:
            # Never run du over projects to fill a cleanup report.
            from worker.clean_policy import CURRENT
            policy = CURRENT.get()
            size = getattr(policy, "task_bytes", None)
            return {"bytes": size} if size is not None else {"bytes": None, "timeout": True}
        return ({"bytes": None, "timeout": True} if pace.over()
                else measure_one(item["paths"], pace.left(timeout), command))
    with pace.Workers(4) as pool:
        sizes = list(pool.map(one, listed))
    out = []
    try:
        dev = os.stat(home).st_dev
        used = usage(home).used
    except OSError:
        dev = used = None
    on_home, complete = 0, True
    for item, size in zip(listed, sizes):
        if not item["paths"]:
            continue
        row = {"name": item["name"], "bytes": size["bytes"], "cleanable": item["cleanable"]}
        for flag in ("timeout", "partial"):
            if size.get(flag):
                row[flag] = True
        same = dev is not None and _device(item["paths"][0]) == dev
        if same:
            if size["bytes"] is None:
                complete = False
            else:
                on_home += size["bytes"]
        if row["bytes"] or row.get("timeout") or row.get("partial"):
            out.append(row)
    if used is not None and complete and used > on_home:
        out.append({"name": "其他（系统/应用/未归类）", "bytes": used - on_home, "cleanable": False})
    out.sort(key=lambda r: (not r.get("timeout"), -(r["bytes"] or 0)))
    spare = [r for r in out[TOP:] if r["name"] == SPARES]      # small, but ours: always listed
    return out[:TOP - len(spare)] + spare


def _device(p: Path):
    try:
        return os.stat(p).st_dev
    except OSError:
        return None


# ------------------------------------------------------------------ in use: open files and running commands

def in_use_snapshot():
    """Every path an existing process has open (fd, cwd, exe, mapping) or names on its command line.
    None: could not be determined (then nothing is deleted directly)."""
    try:
        return clean_policy.process_scan().cache_paths()
    except (OSError, subprocess.SubprocessError):
        return None


def recheck(path):
    """A new user of this temp tree may have appeared since the round started."""
    scan = getattr(clean_policy.CURRENT.get(), "process_scan", None)
    if scan and scan.linux:
        try:
            scan.refresh(str(path))
        except OSError:
            return None
    return in_use_snapshot()


UNKNOWN = "unknown"   # a snapshot that could not be taken (in_use_snapshot() -> None)


class Guard:
    """Refuses a deletion that touches a path in use, a running task's directory, or anything not strictly
    under `base` (no symlink on the way; the entry itself may be a symlink: it goes as a link)."""

    def __init__(self, snapshot, busy_paths=()):
        self.ok = snapshot is not None and snapshot != UNKNOWN
        self.used = list(snapshot) if self.ok else []
        self.busy = [os.path.normpath(str(p)) for p in busy_paths]

    def allows(self, path: Path, base: Path) -> bool:
        if not self.ok:
            return False
        try:
            if base.is_symlink() or not _within(path, base):
                return False
            names = {os.path.normpath(str(path)), os.path.normpath(str(path.parent.resolve() / path.name))}
        except OSError:
            return False
        for target in names:
            prefix = target + "/"
            if any(u == target or u.startswith(prefix) for u in self.used):
                return False          # open, mapped, a cwd, or named on a running command line
            if any(b == target or b.startswith(prefix) or target.startswith(b + "/") for b in self.busy):
                return False          # a running task's directory, inside one, or holding one
        return True


def _within(path: Path, base: Path) -> bool:
    """path is under base with no symlink on the way (path itself may be a symlink: it is removed as a link)."""
    try:
        rel = path.relative_to(base)
    except ValueError:
        return False
    if not rel.parts or ".." in rel.parts:
        return False
    return path.parent.resolve() == base.resolve() / Path(*rel.parts[:-1]) if len(rel.parts) > 1 \
        else path.parent.resolve() == base.resolve()


# ------------------------------------------------------------------ the whitelist

def _which(name):
    extra = [str(Path.home() / p) for p in (".local/bin", ".cargo/bin", ".npm-global/bin")]
    extra += ["/opt/homebrew/bin", "/usr/local/bin"]
    return shutil.which(name, path=os.pathsep.join([os.environ.get("PATH", ""), *extra]))


def commands(home: Path, which=None, python=sys.executable) -> list[tuple[str, list]]:
    """The fixed package-manager commands, each only when the tool is installed and its cache exists."""
    cache, lib = cache_dir(home), home / "Library/Caches"
    which = which or _which
    out = []
    uv = which("uv")
    if uv and ((cache / "uv").is_dir() or (lib / "uv").is_dir() or os.environ.get("UV_CACHE_DIR")):
        out.append(("uv cache prune", [uv, "cache", "prune"]))
    if (cache / "pip").is_dir() or (lib / "pip").is_dir():
        pip = which("pip3") or which("pip")
        out.append(("pip cache purge", [pip, "cache", "purge"] if pip else [python, "-m", "pip", "cache", "purge"]))
    npm = which("npm")
    if npm and (home / ".npm").is_dir():
        out.append(("npm cache clean", [npm, "cache", "clean", "--force"]))
    pnpm = which("pnpm")
    if pnpm and any(p.is_dir() for p in (home / ".pnpm-store", home / ".local/share/pnpm/store",
                                         home / "Library/pnpm/store")):
        out.append(("pnpm store prune", [pnpm, "store", "prune"]))
    return out


def newest_access(path: Path, deadline: float) -> float:
    """Newest max(atime, mtime) of path and everything under it (symlinks not followed). Past the deadline:
    now (cannot tell, so it counts as fresh)."""
    try:
        st = path.lstat()
    except OSError:
        return time.time()
    if not stat.S_ISDIR(st.st_mode):
        return _touched(st)
    newest = st.st_mtime
    for parent, dirs, files in pace.walk(path, followlinks=False):
        if time.monotonic() > deadline:
            return time.time()
        for name in dirs + files:
            try:
                newest = max(newest, _touched(os.lstat(os.path.join(parent, name))))
            except OSError:
                continue
    return newest


def _touched(st) -> float:
    """A file's last read or write; a directory's last change only (listing it, as this walk does, sets its
    access time)."""
    return st.st_mtime if stat.S_ISDIR(st.st_mode) else max(st.st_atime, st.st_mtime)


def remove(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink()
        return

    from worker.cleanup import _force_rmtree   # it imports this module
    _force_rmtree(path)


def stale_entries(base: Path, days: float, guard: Guard, deadline: float, now: float = None) -> list[Path]:
    """Direct entries of base untouched (read or written) for `days`, allowed by the guard."""
    if base.is_symlink() or not base.is_dir():
        return []
    cutoff = (now or time.time()) - days * DAY
    out = []
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return []
    for p in entries:
        if guard.allows(p, base) and newest_access(p, deadline) < cutoff:
            out.append(p)
    return out


def playwright_old(base: Path, guard: Guard) -> list[Path]:
    """Browser builds (<name>-<revision>) older than the newest revision of the same browser."""
    if base.is_symlink() or not base.is_dir():
        return []
    newest, found = {}, []
    for p in base.iterdir():
        m = PLAYWRIGHT.fullmatch(p.name)
        if m and p.is_dir() and not p.is_symlink():
            rev = int(m["rev"])
            found.append((m["name"], rev, p))
            newest[m["name"]] = max(newest.get(m["name"], -1), rev)
    return sorted(p for name, rev, p in found if rev < newest[name] and guard.allows(p, base))


def model_entries(cache: Path, guard: Guard, deadline: float, now: float = None) -> list[Path]:
    """HuggingFace hub repositories (models--*, datasets--*, spaces--*) and torch hub entries/checkpoints
    nobody read for MODEL_DAYS. A whole repository goes, never single blobs under a live snapshot."""
    out = []
    for base in (cache / "huggingface/hub", cache / "torch/hub", cache / "torch/hub/checkpoints"):
        for p in stale_entries(base, MODEL_DAYS, guard, deadline, now):
            if base.name == "hub" and base.parent.name == "torch" and p.name == "checkpoints":
                continue   # handled entry by entry
            if base.parent.name == "huggingface" and not re.match(r"(models|datasets|spaces)--", p.name):
                continue   # .locks, version.txt, ...: tiny and shared
            out.append(p)
    return out


def temp_downloads(cache: Path, guard: Guard, deadline: float, now: float = None) -> list[Path]:
    """Files under ~/.cache (outside the caches with their own rule) named like an unfinished or temporary
    download (*.tmp, *.part, *.incomplete, tmp*, ...) untouched for TEMP_DAYS."""
    if cache.is_symlink() or not cache.is_dir():
        return []
    cutoff, out = (now or time.time()) - TEMP_DAYS * DAY, []
    for parent, dirs, files in pace.walk(cache, followlinks=False):
        if time.monotonic() > deadline:
            break
        if Path(parent) == cache:
            dirs[:] = [d for d in dirs if d not in OWN_CACHE]
        for name in files:
            p = Path(parent, name)
            if not TEMP_NAME.fullmatch(name):
                continue
            try:
                st = p.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and max(st.st_atime, st.st_mtime) < cutoff and guard.allows(p, cache):
                out.append(p)
    hub = cache / "huggingface/hub"   # HuggingFace's own unfinished downloads
    if hub.is_dir() and not hub.is_symlink():
        for p in hub.glob("*/blobs/*.incomplete"):
            try:
                if not p.is_symlink() and p.lstat().st_mtime < cutoff and guard.allows(p, cache):
                    out.append(p)
            except OSError:
                continue
    return out


def mac_dev_caches(home: Path, guard: Guard, deadline: float, now: float = None) -> list[Path]:
    lib = home / "Library/Caches"
    out = []
    for name in MAC_DEV_CACHES:
        base = Path(os.path.normpath(lib / name))
        if not _within(base, home) or base.is_symlink():
            continue
        out += stale_entries(base, DEV_CACHE_DAYS, guard, deadline, now)
    return out


def _trash_date(info: Path):
    try:
        for line in info.read_text(errors="replace").splitlines():
            if line.startswith("DeletionDate="):
                return time.mktime(time.strptime(line[13:].strip()[:19], "%Y-%m-%dT%H:%M:%S"))
    except (OSError, ValueError, OverflowError):
        return None
    return None


def old_trash(home: Path, guard: Guard, now: float = None) -> list[Path]:
    """Trash entries deleted more than TRASH_DAYS ago: the freedesktop trash by its DeletionDate (with its
    .trashinfo), the macOS trash by the entry's change time (moving into the trash sets it)."""
    cutoff, out = (now or time.time()) - TRASH_DAYS * DAY, []
    fd = home / ".local/share/Trash"
    files = fd / "files"
    if not fd.is_symlink() and files.is_dir() and not files.is_symlink():
        for p in sorted(files.iterdir()):
            info = fd / "info" / (p.name + ".trashinfo")
            when = _trash_date(info)
            if when is None:
                try:
                    when = p.lstat().st_ctime
                except OSError:
                    continue
            if when < cutoff and guard.allows(p, files):
                out.append(p)
                if info.is_file() and not info.is_symlink():
                    out.append(info)
    mac = home / ".Trash"
    if mac.is_dir() and not mac.is_symlink():
        try:
            entries = sorted(mac.iterdir())
        except OSError:
            entries = []   # macOS privacy (Full Disk Access) refuses the listing: left alone
        for p in entries:
            try:
                st = p.lstat()
            except OSError:
                continue
            if p.name != ".DS_Store" and max(st.st_ctime, st.st_mtime) < cutoff and guard.allows(p, mac):
                out.append(p)
    return out


# immediate children of the system and per-user temp roots only.
TMP_AGE = 6 * 3600
WORKER_TMP = ("roan-*", "uv-cache-*", "ar-*", "t*-scratch", "t*-src", "t*-venv")
# These trees need independent upload/push evidence or their own history policy.
PROTECTED_TREES = {".git", "outputs", ".codex", ".claude"}


def worker_tmp_name(name: str, user: str = None) -> bool:
    import fnmatch
    user = user or _user()
    return any(fnmatch.fnmatchcase(name, pat) for pat in WORKER_TMP) or bool(user and name == f"pytest-of-{user}")


def _user() -> str:
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError, OSError):
        return os.environ.get("USER") or ""


def tmp_bases() -> list:
    """Resolve /tmp on macOS (/private/tmp), then deduplicate TMPDIR aliases."""
    out = []
    for raw in (os.environ.get("AGENT_RUNTIME_CLEAN_TMP_ROOT") or "/tmp", os.environ.get("TMPDIR")):
        if not raw or not Path(raw).is_absolute():
            continue
        try:
            p = Path(raw).resolve(strict=True)
            if p.is_dir() and p not in out and p not in (Path("/"), Path.home().resolve()):
                out.append(p)
        except (OSError, RuntimeError):
            continue
    return out


def _tree_stats(path: Path, deadline: float, cutoff=None):
    """Allocated bytes and newest mtime. An incomplete walk never authorizes removal."""
    top = path.lstat()
    newest, size = top.st_mtime, top.st_blocks * 512
    pending = [path]
    while pending:
        if cutoff is not None and newest > cutoff:
            return newest, None
        if time.monotonic() >= deadline:
            raise TimeoutError
        parent = Path(pending.pop())
        if (parent / "HEAD").is_file() and (parent / "objects").is_dir():
            raise OSError("bare repository")
        with pace.scandir(parent) as entries:
            for entry in entries:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                if entry.name in PROTECTED_TREES:
                    raise OSError("protected subtree")
                st = entry.stat(follow_symlinks=False)
                newest = max(newest, st.st_mtime)
                if cutoff is not None and newest > cutoff:
                    return newest, None
                size += st.st_blocks * 512
                if stat.S_ISDIR(st.st_mode):
                    if st.st_dev != top.st_dev or os.path.ismount(entry.path):
                        raise OSError("nested mount")
                    pending.append(entry.path)
    return newest, size


def newest_change(path: Path, deadline: float) -> float:
    try:
        return _tree_stats(path, deadline)[0]
    except OSError:
        return float("inf")


def _tmp_entries(bases, user=None):
    bases = tmp_bases() if bases is None else list(bases)
    user = user or _user()
    for base in bases:
        try:
            if base.is_symlink() or PROTECTED_TREES.intersection(base.parts):
                continue
            entries = sorted(base.iterdir())
        except OSError:
            continue
        for p in entries:
            # tmp.*-src etc. and shared memory belong exclusively to the strict L1 sweep.
            if (p.name.startswith("tmp.") or base.is_relative_to("/dev/shm")
                    or not worker_tmp_name(p.name, user) or any(b.is_relative_to(p) for b in bases)):
                continue
            try:
                st = p.lstat()
                if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not p.is_mount():
                    yield p, st
            except OSError:
                continue


def _tmp_idle(path, guard):
    # Legacy tasks used <task id>-src etc. outside their work directories.
    for b in guard.busy:
        name = Path(b).name
        if name.startswith("t") and (path.name in (name + "-src", name + "-venv", name + "-scratch")
                                     or (name.startswith("t_") and name in path.name)):
            return False
    return guard.allows(path, path.parent)


def worker_tmp(guard: Guard, deadline: float, now: float = None, bases=None, user: str = None) -> list[Path]:
    cutoff = (time.time() if now is None else now) - TMP_AGE
    return [p for p, _ in _tmp_entries(bases, user)
            if _tmp_idle(p, guard) and newest_change(p, deadline) <= cutoff]


def clean_tmp(busy_paths=(), *, bases=None, now=None, snapshot=None, dry_run=False, measured=None):
    """Regular and low-disk passes use the same gate. Refresh busy paths before each deletion."""
    steps = []
    cutoff = (time.time() if now is None else now) - TMP_AGE
    deadline = time.monotonic() + WALK_BUDGET
    used = in_use_snapshot() if snapshot is None else snapshot
    if used is None or used == UNKNOWN:
        return [dict(name="/tmp worker 临时目录", removed=0, freed_bytes=0, note="无法确定占用，跳过")]

    def idle(path, opened):
        busy = busy_paths() if callable(busy_paths) else busy_paths
        return _tmp_idle(path, Guard(opened, busy))

    for path, original in _tmp_entries(bases):
        row = dict(path=str(path), bytes=None)
        if measured is not None:
            measured.append(row)
        try:
            if not idle(path, used):
                row["status"] = "使用中"
                continue
            # Regular sweeps can stop at the first recent entry. Deep reports also size retained trees.
            newest, size = (_tree_stats(path, deadline, cutoff) if measured is None
                            else _tree_stats(path, min(deadline, time.monotonic() + 30)))
            row["bytes"] = size
            if newest > cutoff:
                row["status"] = "6 小时内有改动"
                continue
            step = dict(name="/tmp worker 临时目录", path=str(path), removed=0, freed_bytes=0)
            if not dry_run:
                fresh = recheck(path) if snapshot is None else snapshot
                current = path.lstat()
                if (not idle(path, fresh) or not os.path.samestat(original, current)
                        or original.st_ctime_ns != current.st_ctime_ns or current.st_uid != os.getuid()):
                    row["status"] = "使用中或已变化"
                    continue
                before = shutil.disk_usage(path.parent).free
                try:
                    shutil.rmtree(path)
                except OSError:
                    row["status"] = step["note"] = "删除未完成"
                    step["freed_bytes"] = max(0, shutil.disk_usage(path.parent).free - before)
                    steps.append(step)
                    continue
                step["freed_bytes"] = max(0, shutil.disk_usage(path.parent).free - before)
            step["removed"] = 1
            row["status"] = "预览" if dry_run else "已清理"
            steps.append(step)
        except TimeoutError:
            row["status"] = "未测完"
        except OSError:
            row["status"] = "读取或删除失败"
    return steps


def rotate_logs(logs: Path, guard: Guard, dry_run=False, now: float = None) -> tuple[int, list[Path]]:
    """The worker's own logs (<install>/logs): a live *.log is copied to <name>.<date> (its last LOG_TAIL bytes)
    and truncated in place once a day (the service keeps appending to it); rotated copies older than LOG_DAYS
    go. -> (logs rotated, rotated copies to delete)."""
    if logs.is_symlink() or not logs.is_dir():
        return 0, []
    now = now or time.time()
    cutoff, rotated, old = now - LOG_DAYS * DAY, 0, []
    stamp = time.strftime("%Y%m%d", time.localtime(now))
    for p in sorted(logs.iterdir()):
        try:
            st = p.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if re.fullmatch(r".+\.log\.[0-9]{8}(?:\.[0-9]+)?|.+\.log\.[0-9]{1,3}|.+\.log\.[0-9]{8}\.gz", p.name):
            if st.st_mtime < cutoff and guard.allows(p, logs):
                old.append(p)
            continue
        if not p.name.endswith(".log") or st.st_size == 0:
            continue
        target = logs / f"{p.name}.{stamp}"
        if target.exists() or st.st_size < LOG_ROTATE_AT:
            continue   # rotated today already, or still small
        if dry_run:
            rotated += 1
            continue
        try:
            with p.open("rb") as src, target.open("xb") as dst:
                src.seek(max(0, st.st_size - LOG_TAIL))
                shutil.copyfileobj(src, dst, 1 << 20)
            os.truncate(p, 0)   # the service writes with O_APPEND: it continues at the new end
            rotated += 1
        except OSError:
            continue
    return rotated, old


def clean(root: Path, home: Path, busy_paths=(), *, dry_run=False, run=run_limited, snapshot=None,
          mac=None, now=None, logs: Path = None, tmp=None, stage=None) -> list[dict]:
    """Run the whitelist. -> [{name, removed, freed_bytes[, note]}] per step that did anything or failed.
    snapshot: what in_use_snapshot() returns (taken here when not given). tmp: the temp directories to look in
    (default tmp_bases())."""
    mac = sys.platform == "darwin" if mac is None else mac
    cache = cache_dir(home)
    steps = []

    def free():
        try:
            return shutil.disk_usage(home).free
        except OSError:
            return 0

    for name, argv in (commands(home) if stage != 2 else []):
        if dry_run:
            steps.append({"name": name, "removed": 0, "freed_bytes": 0, "note": "预览：未执行"})
            continue
        before = free()
        try:
            result = run(argv, COMMAND_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            result = (-1, b"")
        step = {"name": name, "removed": 0, "freed_bytes": max(0, free() - before)}
        if result is None:
            step["note"] = "超时"
        elif result[0] != 0:
            step["note"] = f"退出码 {result[0]}"
        steps.append(step)

    if stage == 1:
        return steps
    guard = Guard(in_use_snapshot() if snapshot is None else snapshot, busy_paths)
    if not guard.ok:
        steps.append({"name": "缓存文件删除", "removed": 0, "freed_bytes": 0, "note": "无法确定在用文件，跳过"})
        return steps
    deadline = time.monotonic() + WALK_BUDGET
    log_dir = logs or install_dir() / "logs"
    rotated, old_logs = rotate_logs(log_dir, guard, dry_run, now)
    groups = [
        ("Playwright 旧版本", [p for b in (cache / "ms-playwright", home / "Library/Caches/ms-playwright")
                            for p in playwright_old(b, guard)]),
        ("30 天未用的模型", model_entries(cache, guard, deadline, now)),
        ("14 天前的临时下载", temp_downloads(cache, guard, time.monotonic() + WALK_BUDGET, now)),
        ("worker 旧日志", old_logs),
        ("7 天前的废纸篓", old_trash(home, guard, now)),
    ]
    if mac:
        groups.insert(3, ("开发工具缓存（14 天未用）", mac_dev_caches(home, guard, time.monotonic() + WALK_BUDGET, now)))
    for name, paths in groups:
        if not paths:
            continue
        before, removed, failed = free(), 0, 0
        for p in paths:
            if dry_run:
                removed += 1
                continue
            try:
                remove(p)
                removed += 1
            except OSError as exc:
                failed += 1
                if not getattr(exc, "reported", False):
                    undeleted([(p, exc.errno)], name)
        step = {"name": name, "removed": removed, "freed_bytes": max(0, free() - before)}
        if failed:
            step["note"] = f"{failed} 项删除失败"
        steps.append(step)
    if rotated:
        steps.append({"name": "worker 日志轮转", "removed": rotated, "freed_bytes": 0})
    if tmp is None or tmp:
        steps.extend(clean_tmp(busy_paths, bases=tmp, now=now, snapshot=snapshot, dry_run=dry_run))
    return steps
