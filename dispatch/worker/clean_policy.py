"""Shared deletion boundaries for runtime and operator-configured project sweeps."""
import base64
import contextvars
import csv
import errno
import fnmatch
import hashlib
import logging
import os
import re
import stat
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path

from common import deployment
from worker import occupancy, pace
from worker.kept import Kept, Sizes

DAY = 86400
PROC = Path("/proc")
SECRET = re.compile(
    r"credential|secret|password|private[_-]?key|(?:^|[._-])(?:token|auth|oauth|api[_-]?key|id_rsa|id_ed25519|id_ecdsa|id_dsa)(?:$|[._-])"
    r"|^\.(?:ssh|aws|gnupg|kube|docker|config|codex|claude|npmrc|netrc|pypirc|azure)(?:$|\.)|\.env(?:$|\.)|\.(?:pem|key|p12|pfx|jks)(?:$|\.)", re.I)
# Rebuildable package trees. Other vendored layouts still require RECORD verification.
PACKAGES = {"site-packages", "dist-packages", "node_modules"}
# Never let go by the package rule: a real credential, whoever shipped it.
REAL = re.compile(r"^\.env(?:$|\.(?!example$|sample$|template$|dist$|defaults?$))|^id_(?:rsa|ed25519|ecdsa|dsa)$"
                  r"|^\.(?:git-credentials|netrc|pypirc|npmrc)$|\.(?:p12|pfx|jks)$", re.I)
PRIVATE = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")
LOCK = {"index.lock", "HEAD.lock", "locked", "gc.pid", "MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD"}
STALE_LOCK_S = 12 * 3600


def git_lock(parts) -> bool:
    """Whether the entry at `parts` below a Git directory says an operation is under way or the worktree is held.
    2026-12-23 (示例工位): only there. A repository's own engine/tests/fixtures/locked is a directory like any other, and
    so is a branch called "locked" (refs/heads/locked)."""
    name = parts[-1]
    if name.endswith(".lock"):        # Git allows no ref to end like that
        return True
    if name == "locked":              # .git/worktrees/<name>/locked
        return len(parts) >= 3 and parts[-3] == "worktrees"
    inner = parts[2:] if parts[0] == "worktrees" else parts
    return name in LOCK and inner[:1] not in (("refs",), ("logs",))


class Keep(Exception):
    def __init__(self, code="unknown", detail=None):
        self.code = code
        self.detail = detail   # why, in words: goes into the cleanup report (no credentials: URLs are redacted)


class Unopened(Keep):
    """The repository is there and has a HEAD, but Git refuses to work in it."""


# The one code for a cleanup step that raised: it goes into the report's notes (heartbeat cleanup.notes).
FAILED = "CLEANUP_FAILED"

ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)

# 2026-12-23 (示例工位, 105 MiB free: 「CLEANUP_FAILED（OSError）」 three times, no path, no reason): what an errno means, in
# words an admin can act on. By name: macOS and Linux number them differently.
ERRNO_TEXT = {
    "ENOSPC": "磁盘已满，写不进去", "EDQUOT": "磁盘配额用完", "EACCES": "没有权限",
    "EPERM": "系统不允许（文件带不可改标记，或归别的用户）", "EBUSY": "正被别的进程占用", "ETXTBSY": "程序正在运行",
    "ENOENT": "路径已消失", "EROFS": "磁盘是只读的", "ENOTEMPTY": "目录里不断有新文件写入",
    "ENAMETOOLONG": "路径太长", "EILSEQ": "文件名编码不合法", "EINVAL": "文件名或参数不合法", "EIO": "磁盘读写出错",
    "EMFILE": "打开的文件太多", "ENFILE": "系统打开的文件太多", "ELOOP": "是符号链接", "ENOTDIR": "不是目录",
    "EISDIR": "是目录", "ESTALE": "网络盘连接失效", "EXDEV": "跨磁盘", "EEXIST": "已存在"}
FULL = {errno.ENOSPC, errno.EDQUOT}
CODE_ROOT = Path(__file__).resolve().parent.parent
UNDELETED_MAX = 200   # rows kept per sweep; the total is counted past it


def errno_code(number):
    return errno.errorcode.get(number, f"errno {number}") if number else ""


def errno_text(number):
    return ERRNO_TEXT.get(errno_code(number)) or (os.strerror(number) if number else "原因不明")


def disk_full(exc):
    """The error is about room, not about this one file (also Python finding no temp directory it can write to)."""
    return isinstance(exc, OSError) and (exc.errno in FULL or "No usable temporary directory" in str(exc))


def raised_at(exc, depth=3):
    """Where an exception came from, innermost first: 「worker/resguard.py:415 save < worker/main.py:1632 sweep」.
    The runtime's own frames only (the standard library's say nothing about the step)."""
    frames, tb = [], getattr(exc, "__traceback__", None)
    while tb is not None:
        code = tb.tb_frame.f_code
        try:
            frames.append(f"{Path(code.co_filename).relative_to(CODE_ROOT).as_posix()}:{tb.tb_lineno} {code.co_name}")
        except ValueError:
            pass
        tb = tb.tb_next
    return " < ".join(frames[::-1][:depth])


def located(exc):
    """An exception for the log: its repr, the path when it has one, and where it was raised."""
    path = getattr(exc, "filename", None) if isinstance(exc, OSError) else None
    return (repr(exc) + (f" path={shown_path(path)}" if isinstance(path, (str, bytes, os.PathLike)) else "")
            + (f" at {raised_at(exc)}" if raised_at(exc) else ""))


def shown_path(path):
    """A path as the report shows it: the home folder as ~, always valid UTF-8 (a name in another encoding would
    otherwise make the whole heartbeat unsendable)."""
    text = os.fsencode(os.fspath(path)).decode("utf-8", "replace")
    home = str(Path.home())
    return ("~" + text[len(home):] if text == home or text.startswith(home + "/") else text)[:400]


# The sweep in progress (asyncio.to_thread carries it into its threads): whatever deletes a tree tells it what stayed.
CURRENT = contextvars.ContextVar("cleanup_policy", default=None)


def undeleted(items, step=""):
    """items: [(path, errno)] that could not be removed. No sweep running: nobody to tell."""
    policy = CURRENT.get()
    if policy is not None:
        for path, number in items:
            policy.keep_failed(path, number, step)


def dependency(path):
    if PACKAGES.intersection(path.parent.parts):
        return True
    for parent in path.parents:
        if parent.parent.name == "uv" and re.fullmatch(r"archive-v[0-9]+", parent.name):
            return True
        if parent.name == "pip" and parent.parent.name in (".cache", "Caches"):
            return True
    return False


def real_secret(path):
    """A credential in its own right (not a name that merely looks like one): .env, a private key, ..."""
    if REAL.search(path.name):
        return True
    if path.suffix.lower() in (".pem", ".key"):
        try:
            with path.open("rb") as handle:
                return bool(PRIVATE.search(handle.read(1 << 20)))
        except OSError:
            return True
    return False


def compiled_source(path):
    """X/__pycache__/name.<tag>.pyc -> X/name.py (bytecode of that source, nothing of its own)."""
    if path.parent.name == "__pycache__" and path.name.endswith(".pyc"):
        return path.parent.parent / (path.name.split(".", 1)[0] + ".py")
    return None


def git_marker(p):
    """p (a `.git`) makes its directory a repository: a directory, a symlink or a gitdir pointer file. A
    zero-byte regular file is no repository (uv leaves one in ~/.cache/uv/sdists-v11; an earlier change#)."""
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return False
    return not (stat.S_ISREG(st.st_mode) and st.st_size == 0)


def dead_worktree(dot):
    """dot is the `gitdir: X` pointer of a linked worktree whose whole repository is gone: there is no object store
    left to read, so nothing here could be compared, committed or pushed. False when only the worktree's entry is
    gone (its repository can still be read), or the target may be on a disk that is not mounted now."""
    try:
        st = os.lstat(dot)
        if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= 4096:
            return False
        pointer = Path(dot).read_text(errors="replace").strip()
    except OSError:
        return False
    if not pointer.startswith("gitdir: ") or "\n" in pointer:
        return False
    admin = Path(os.path.normpath(Path(dot).parent / pointer[8:].strip()))
    if admin.parent.name != "worktrees" or admin.parts[1] in ("Volumes", "mnt", "media", "net"):
        return False
    common = admin.parent.parent
    try:
        return not any(present(p) for p in (admin, common / "objects", common / "HEAD"))
    except OSError:      # cannot tell
        return False


def bare(path):
    """A Git directory by Git's own test: HEAD, objects/ and refs/. A folder that only has a HEAD file and an
    objects/ directory (an asset pack) is none."""
    return (path / "HEAD").is_file() and (path / "objects").is_dir() and (path / "refs").is_dir()


def present(path):
    try:
        os.lstat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def valid_root(path):
    home = Path.home().resolve()
    return (path.is_absolute() and len(path.parts) >= 3 and path.is_dir()
            and path.resolve() == path and not home.is_relative_to(path)
            and path.parts[1] not in ("dev", "proc", "sys", "etc", "bin", "sbin", "System", "Library")
            and str(path) not in ("/var/tmp", "/var/lib", "/var/log", "/private/tmp", "/usr/local", "/usr/bin")
            and not (len(path.parts) == 3 and path.parts[1] in ("Users", "home"))
            and not any(SECRET.search(part) for part in path.parts))


def _path_chain(path):
    """Snapshot every component, including the leaf, before and after the strict procfs scan."""
    if not path.is_absolute() or ".." in path.parts:
        raise Keep("unknown", "无法确认清理路径")
    chain = []
    try:
        for node in (*reversed(path.parents), path):
            st = node.lstat()
            if stat.S_ISLNK(st.st_mode) or (node != path and not stat.S_ISDIR(st.st_mode)):
                raise Keep("unknown", "清理路径包含符号链接或已被替换")
            chain.append((st.st_dev, st.st_ino, st.st_uid, st.st_mode))
    except OSError:
        raise Keep("unknown", "无法复核清理路径") from None
    return chain


def process_scan(*, strict=False, state_dir=None):
    """Reuse one inventory in a sweep. Outside a sweep every call is independent."""
    policy = CURRENT.get()
    scan = getattr(policy, "process_scan", None)
    state_dir = state_dir or (policy.sizes.storage.parent if policy else None)
    if scan is None or scan.state_dir != state_dir:
        scan = occupancy.Scan(PROC, state_dir, strict=strict,
                              log=policy.log if policy else None, worker_unit=getattr(policy, "worker_unit", None))
        if policy:
            policy.process_scan = scan
    return scan


def opened(path, *, strict=False, initial=False, state_dir=None, programs=None):
    path = Path(path)
    chain = _path_chain(path) if strict else None
    cached = getattr(CURRENT.get(), "process_scan", None)
    scan = process_scan(strict=strict, state_dir=state_dir)
    # A cached hit can outlive the process. On macOS there is no incremental
    # procfs refresh, so the final lease guard also needs a new lsof snapshot.
    if strict and cached is scan and (not initial and not scan.linux or
                                      str(path) in scan.names or any(n.startswith(str(path) + "/") for n in scan.names)):
        policy = CURRENT.get()
        scan = policy.process_scan = occupancy.Scan(PROC, scan.state_dir, strict=True, log=policy.log,
                                                    worker_unit=getattr(policy, "worker_unit", None))
    # The early idle check and the final guard share an inventory. A second
    # idle check is the final guard in the non-cloud deletion paths.
    result = scan.check(path, chain, recheck=not initial and cached is not None and (strict or path in scan.checked))
    scan.checked.add(path)
    if strict and chain != _path_chain(path):
        raise Keep("unknown", "检查期间清理路径的身份或权限发生变化")
    if result and not scan.linux and programs is not None:
        programs.update(scan.mac_holders(path))
    return result


def config_files(repo):
    """The config files of a checkout (of the repository a linked worktree belongs to), found without Git."""
    common = git_dirs(repo)
    return [f for f in dict.fromkeys(d / name for d in common for name in ("config", "config.worktree"))
            if f.is_file()]


def git_dirs(repo):
    """[its own Git directory, the common one] of a checkout, read as data; [] when there is none."""
    dot = Path(repo) / ".git"
    try:
        if not os.path.lexists(dot) and (Path(repo) / "HEAD").is_file() and (Path(repo) / "objects").is_dir():
            dot = Path(repo)       # asked about a Git directory itself
        if dot.is_file():
            pointer = dot.read_text(errors="replace").strip()
            if not pointer.startswith("gitdir: ") or "\n" in pointer:
                return []
            dot = Path(os.path.normpath(Path(repo) / pointer[8:]))
        if not dot.is_dir():
            return []
        extra = dot / "commondir"
        common = Path(os.path.normpath(dot / extra.read_text().strip())) if extra.is_file() else dot
        return list(dict.fromkeys((dot, common)))
    except OSError:
        return []


def head_as_data(repo):
    """(commit id of HEAD, object store) of a checkout Git itself will not open; (None, None) when unreadable."""
    dirs = git_dirs(repo)
    try:
        text = (dirs[0] / "HEAD").read_text().strip()
        for _ in range(5):
            if re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", text):
                return text, dirs[-1] / "objects"
            ref = text[5:].strip()
            if not text.startswith("ref: refs/") or ".." in ref:
                break
            loose = next((d / ref for d in dirs if (d / ref).is_file()), None)
            if loose:
                text = loose.read_text().strip()
                continue
            text = next(line.split()[0] for line in (dirs[-1] / "packed-refs").read_text().splitlines()
                        if line.endswith(" " + ref))
    except (OSError, IndexError, StopIteration, ValueError):
        pass
    return None, None


def blob_id(path, mode, width=40):
    """The id Git gives the file's (or symlink's) own bytes; None when it is not what the mode says."""
    h = hashlib.sha256() if width == 64 else hashlib.sha1()
    if mode == "120000":
        if not path.is_symlink():
            return None
        data = os.fsencode(os.readlink(path))
        h.update(b"blob %d\0" % len(data) + data)
        return h.hexdigest()
    if mode not in ("100644", "100755") or path.is_symlink() or not path.is_file():
        return None
    h.update(b"blob %d\0" % path.stat().st_size)
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


class Held:
    """What withhold() found in a task directory. seen: every credential-like file; unsent: those that never leave
    this machine; stay: those that are left in place; why: what kept Git from comparing."""
    def __init__(self, seen=()):
        self.seen, self.unsent, self.stay, self.why = set(seen), set(), set(), ""


def values(key):
    return [s.strip() for s in os.getenv("AGENT_RUNTIME_CLEAN_" + key, "").split(",") if s.strip()]


def snapshot_marker(root, path):
    # This lives outside the task tree, so it survives a crash without entering an
    # archive or being mistaken for output. Retry directories have distinct names.
    key = hashlib.sha256(os.fsencode(path.relative_to(root))).hexdigest()
    return root / ".state" / "snapshot-pending" / key


def snapshot_pending(root, path):
    """Fail closed on unreadable state. Called by disk threads, including the isolated cleaner."""
    if not path.is_relative_to(root):
        return False
    while path != root:
        try:
            snapshot_marker(root, path).lstat()
        except FileNotFoundError:
            path = path.parent
            continue
        except OSError:
            pass
        return True
    return False


def snapshot_keep(policy, path):
    """Not "running": the task has mostly ended, only its last snapshot is not confirmed yet."""
    from worker import snapshot_marks
    return Keep("snapshot_pending", snapshot_marks.reason(policy, path) or "")


def pinned(work, task):
    """Read again at the final guard. A bad local list must never release a task."""
    if task in deployment.CLEAN_KEEP_TASKS:
        return True
    try:
        fd = os.open(work / "cleanup-keep.txt", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        with os.fdopen(fd, encoding="utf-8-sig") as file:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return True
            for line in file:
                tid = line.strip()
                if tid and (tid == task or not re.fullmatch(r"t_[a-f0-9]{16}", tid)):
                    return True
    except (OSError, UnicodeError):
        return True
    return False


class Policy:
    def __init__(self, work, busy=(), *, dry_run=False):
        self.dry_run = dry_run
        self.planned = []
        self.work = work
        self.busy = busy
        self.reasons = Counter()
        self.patterns = [os.path.normpath(os.path.expanduser(s)) for s in values("PROTECT")]
        self.roots = []
        self.removed = 0
        self.notes = []   # [{code, detail}] of what was kept and why, the first 20
        self.raised = []   # where each of the failures was raised (raised_at)
        self.failures = []   # (step, exception type, errno, path) of the steps that raised
        self.undeleted = []   # [{path, errno, code, reason, step}]: single files and directories that would not go
        self.undeleted_total = 0
        self.wanted = None     # callable: an order wants this machine, work that only an idle one does stops now
        self.deadline = None   # pace.work_now() at which this round stops starting new work (None: no limit)
        self.timed_out = False
        # Below the cleanup target: what needs a rescue push waits until everything that needs none is gone.
        self.expire_tried = set()   # what the retention step got to this round
        self.unsaved = {}        # path -> (code, detail) of what the keep time could not save
        self.why = None          # the detail of the last refusal attempt() counted, for the log
        self.second = False      # the rescues at the end of a round are under way
        self.remote_heads = {}   # repository -> the commits its remote lists, asked once a round
        self.postpone = False
        self.postponed = set()   # the removals just refused for that reason
        self.remotes = {}        # path -> its repo/'s remote; asked before its cache may go
        self.log = lambda text: None   # the worker's own log (Worker._cleanup_once)
        self.later = {}          # path -> async callable that tries again -> bool
        self.send_bundle = None  # (task id, file, name): hands unpushed work with no remote to the ordering side
        self.records = {}  # vendored distribution root -> (RECORD path -> hash, lowercase -> path)
        self.held = {}   # task directory -> Held: the credential-like files its removal leaves where they are
        self.memory = Kept()     # verdicts of earlier rounds (Worker._cleanup_once gives the stored ones)
        self.cursor = pace.Cursor()
        self.sizes = Sizes(work)
        self.missed = {}       # relative task path -> phase, in the order to resume
        self.phases = {}
        self.output_events = []
        self.detached = set()
        self.considered = set()   # already counted in the delete pass
        self.deferred_checks = []
        self.remembered = set()    # a retained verdict already checked this round
        self.changed_bytes = {}   # from Git status, for the ordering of rescues
        self.in_use = set()       # active or queued on the server, including fixed sessions
        self.open_programs = {}   # finished task path -> program still holding it open
        self.task_round = self.defer_rescue = False
        self.trusted_repos = set()   # checkouts whose own config passed (cached, per policy)
        try:
            self.keep = int(os.getenv("AGENT_RUNTIME_CLEAN_KEEP_BACKUPS", "2"))
            if self.keep < 0:
                raise ValueError
        except ValueError:
            self.keep = None
            logging.warning("Invalid AGENT_RUNTIME_CLEAN_KEEP_BACKUPS, retaining backups")
        for raw in values("ROOTS"):
            try:
                p = Path(raw).expanduser()
                if valid_root(p):
                    if p not in self.roots:
                        self.roots.append(p)
                    continue
            except ERRORS:
                pass
            logging.warning("Rejected AGENT_RUNTIME_CLEAN_ROOTS entry %r", raw)
            self.reasons["unknown"] += 1

    def preview(self, path):
        if self.dry_run:
            self.planned.append(path)
        return self.dry_run

    def reserved_free(self, where):
        """On a volume under pressure only spend space already recovered during this sweep."""
        floor = getattr(self, "space_floor", None)
        return floor[1] if floor and where.stat().st_dev == floor[0] else 0

    def note(self, code, detail):
        if detail and len(self.notes) < 20:
            self.notes.append({"code": code, "detail": str(detail)[:400]})

    def overdue(self):
        """The round's time is over: what is left waits for the next one."""
        if (self.deadline is not None and pace.work_now() >= self.deadline) or pace.over():
            self.timed_out = True
        return self.timed_out

    def left(self, limit):
        """Seconds one command may take: limit, or what is left of the round."""
        limit = pace.left(limit)
        return limit if self.deadline is None else max(1, min(limit, self.deadline - pace.work_now()))

    def fail(self, step, exc):
        """A cleanup step raised: its fixed name, the exception type and, for an OSError, what the errno means and
        the path. Any other exception's text is not repeated. First in the notes, so the 20 kept directories listed
        there never push it out."""
        if isinstance(exc, pace.TimeUp):   # no failure: the round was only cut short
            self.timed_out = True
            return
        number = exc.errno if isinstance(exc, OSError) else None
        path = shown_path(exc.filename) if number and isinstance(exc.filename, (str, bytes, os.PathLike)) else ""
        failure = (step, type(exc).__name__, number, path)
        if failure not in self.failures:
            self.raised.append(raised_at(exc)[:300])
            why = f" {errno_code(number)} {errno_text(number)}" + (f"：{path}" if path else "") if number else ""
            self.notes.insert(len(self.failures), {"code": FAILED,
                                                   "detail": f"清理失败：{step}（{type(exc).__name__}{why}）"[:400]})
            self.failures.append(failure)
            del self.notes[20:]

    def keep_failed(self, path, number, step=""):
        """One file or directory could not be removed: noted, and the sweep goes on with the next."""
        if number == errno.ENOENT:   # gone by itself: that is what was wanted
            return
        shown = shown_path(path)
        if any(r["path"] == shown and r["errno"] == (number or 0) for r in self.undeleted):
            return
        self.undeleted_total += 1
        if len(self.undeleted) < UNDELETED_MAX:
            self.undeleted.append({"path": shown, "errno": number or 0, "code": errno_code(number),
                                   "reason": errno_text(number), "step": step})

    def failure_rows(self):
        """(rows, total) of the round's failures: steps that raised (with where), then single items."""
        rows = [{"path": path, "errno": number or 0, "code": errno_code(number) or kind,
                 "reason": errno_text(number) if number else "程序出错", "step": step, "where": where}
                for (step, kind, number, path), where in zip(self.failures, self.raised)]
        rows += getattr(self, "anomalies", [])     # nothing raised, but the round did not do its work
        return (rows + self.undeleted)[:50], len(rows) + self.undeleted_total

    def note_undeleted(self):
        """The CLEANUP_FAILED line about single items: with the steps that raised at most 3 paths, the rest is in
        failure_rows (the card's details)."""
        if not self.undeleted_total:
            return
        shown = [f"{r['reason']}（{r['code'] or '无错误码'}）：{r['path']}"
                 for r in self.undeleted[:max(0, 3 - len(self.failures))]]
        more = self.undeleted_total - len(shown)
        detail = f"{self.undeleted_total} 项没删掉" + ("：" + "；".join(shown) if shown else "")
        if more:
            detail += f"；另有 {more} 项见详情" if shown else "，见详情"
        self.notes.insert(len(self.failures), {"code": FAILED, "detail": detail[:400]})

    def rel(self, path):
        """A path for the report: relative to the work root or a configured root, else only its name."""
        try:
            path = Path(path)
        except TypeError:
            return "?"
        for base in (self.work, *self.roots):
            try:
                if path.is_relative_to(base):
                    return path.relative_to(base).as_posix() or "."
            except (TypeError, ValueError):
                continue
        return path.name or "?"

    def attempt(self, fn, *args):
        try:
            return fn(*args)
        except pace.TimeUp:     # nothing was decided: the next round looks again
            self.timed_out = True
            self.reasons["not_reached"] += 1
            self.why = "本轮时间到，下轮接着查"
        except Keep as exc:
            self.reasons[exc.code] += 1
            self.why = exc.detail
            self.note(exc.code, exc.detail)
        except ERRORS as exc:
            self.reasons["unknown"] += 1
            where = getattr(exc, "filename", None) or next((a for a in args if isinstance(a, Path)), None)
            if (isinstance(exc, OSError) and exc.errno and isinstance(where, (str, bytes, os.PathLike))
                    and not getattr(exc, "reported", False)):
                self.keep_failed(where, exc.errno, getattr(fn, "__name__", ""))
            self.note("unknown", f"{getattr(fn, '__name__', 'cleanup')}: {type(exc).__name__}"
                                 + (f" at {self.rel(where)}" if where else ""))
        return False

    def protected(self, p):
        if (p.name.startswith("t_") and (p.parent == self.work or p.parent.parent == self.work / "projects")
                and (task := occupancy.TASK.fullmatch(p.name)) and pinned(self.work, task[1])):
            return True
        return any(str(p) == pat or fnmatch.fnmatchcase(str(p), pat) or fnmatch.fnmatchcase(p.name, pat)
                   or (not pat.startswith("/") and fnmatch.fnmatchcase(str(p), "*/" + pat))
                   for pat in self.patterns)

    def check(self, p, *, idle=()):
        if not any(p.is_relative_to(r) and valid_root(r) for r in [self.work, *self.roots]):
            raise Keep("unsafe_path", f"{self.rel(p)}: outside the work root and the configured roots")
        for node in (p, *p.parents):
            if self.protected(node):
                raise Keep("protected", f"{self.rel(node)}: 已列入清理保护名单")
            if node in self.in_use or (node.name in self.busy and node.name not in idle and node.is_relative_to(self.work)):
                raise Keep("running", f"{self.rel(node)}: in use by a running task")
            if SECRET.search(node.name) and not dependency(node):
                raise Keep("protected", f"{self.rel(node)}: credential-like name")
        if p.resolve(strict=True) != p:
            raise Keep("unsafe_path", f"{self.rel(p)}: reached through a symlink")

    def git_link(self, dot):
        """Only the managed checkout may borrow metadata. Never walk or prune the target."""
        self.check(dot.parent)
        try:
            target = dot.resolve(strict=True)
        except (OSError, RuntimeError):
            raise Keep("unsafe_path", f"{self.rel(dot)}: unresolved git symlink")
        if not target.is_relative_to(self.work) or target == self.work or not target.is_dir():
            raise Keep("unsafe_path", f"{self.rel(dot)}: git link outside work root or not a directory")
        if self.protected(dot):
            raise Keep("protected", self.rel(dot))
        return target

    def check_git(self, repo):
        dot = repo / ".git"
        if dot.is_symlink():
            self.git_link(dot)
        else:
            self.check(dot)

    def inspect(self, p, *, checkout=None, metadata=False, held=None):
        """Preflight the whole subtree before any recursive delete, including ignored files. `checkout`: the
        one checkout (or the checkouts) whose own .git may be inside; any other repository keeps the tree.

        Rebuildable dependency trees skip credential heuristics only. Explicit protection, repository,
        mount, lock and process checks still apply. held (withhold): the credential-like files already judged;
        only one that turned up since keeps the tree."""
        checkouts = set() if checkout is None else {checkout} if isinstance(checkout, Path) else set(checkout)
        self.check(p)
        if not metadata and (self.work.is_relative_to(p) or p.is_mount()
                             or any(r != p and r.is_relative_to(p) for r in self.roots)
                             or ((p / "HEAD").is_file() and (p / "objects").is_dir())):
            raise Keep("unsafe_path", f"{self.rel(p)}: a work root, mount point or bare repository")
        latest = p.stat().st_mtime
        if not p.is_dir():
            if not p.is_file():
                raise Keep("unsafe_path", f"{self.rel(p)}: not a regular file")
            return latest
        committed = {}   # checkout -> [files that must match its HEAD]
        # below: the Git directory a directory lies in (None: a working tree), the only place where locks count
        base = (p.parent.parent if p.parent.name == "worktrees" else p) if metadata else None
        pending = [(p, False, base)]
        while pending:
            parent, sensitive, below = pending.pop()
            with pace.scandir(parent) as entries:
                for entry in entries:
                    child = Path(entry.path)
                    if self.protected(child):
                        raise Keep("protected", f"{self.rel(child)}: AGENT_RUNTIME_CLEAN_PROTECT")
                    if entry.name == ".git" and p.is_relative_to(self.work) and dead_worktree(child):
                        continue   # points at a repository that is gone: nothing of one is here
                    if entry.name == ".git" and parent not in checkouts and git_marker(child):
                        # A repository this sweep did not list (a fixture, a task-level worktree). It may go
                        # when it holds nothing unique; its own work would already have been rescued.
                        if entry.is_symlink() or not self.known(parent, checkouts):
                            raise Keep("unsafe_repo", f"{self.rel(child)}: a repository nobody checked")
                        continue
                    if entry.name == "gc.pid" and parent.name == ".git" and parent.parent in checkouts \
                            and entry.is_file(follow_symlinks=False) \
                            and entry.stat(follow_symlinks=False).st_mtime < time.time() - STALE_LOCK_S:
                        continue   # of a killed run: Git itself takes no notice of one this old
                    if below and git_lock(child.relative_to(below).parts) and (
                            metadata or entry.name in LOCK
                            or entry.stat(follow_symlinks=False).st_mtime >= time.time() - STALE_LOCK_S):
                        raise Keep("locked", f"{self.rel(child)}: lock file")
                    latest = max(latest, entry.stat(follow_symlinks=False).st_mtime)
                    hit = sensitive or bool(SECRET.search(entry.name))
                    if hit and not metadata and dependency(child):
                        hit = False
                    if entry.is_symlink():
                        if entry.name == ".git" and parent in checkouts and not metadata:
                            self.git_link(child)
                            continue
                        if metadata or any(child.is_relative_to(c / ".git") for c in checkouts):
                            raise Keep("unsafe_repo", f"{self.rel(child)}: symlink inside repository metadata")
                        if hit and not (held and child in held.seen):
                            raise Keep("protected", f"{self.rel(child)}: credential-like symlink")
                        continue  # rmtree unlinks the link itself
                    if entry.is_dir(follow_symlinks=False):
                        if child.is_mount() or (child.name != ".git" and bare(child)):
                            raise Keep("unsafe_repo", f"{self.rel(child)}: mount point or bare repository inside")
                        if hit and (metadata or (not self.harmless_dir(p, child, checkouts) and (
                                held is None or ".git" in child.relative_to(p).parts))):
                            raise Keep("protected", self.rel(child))
                        pending.append((child, hit, below or (child if entry.name == ".git" else None)))
                    elif hit:
                        if metadata:
                            raise Keep("protected", self.rel(child))
                        if held and child in held.seen:
                            continue
                        self.vet(p, child, checkouts, committed)
        for repo, files in committed.items():
            self.unchanged(repo, files)
        return latest

    def harmless_dir(self, p, child, checkouts):
        return bool(self.checkout_of(child, checkouts) or self.distribution(p, child))

    @staticmethod
    def checkout_of(child, checkouts):
        inside = [c for c in checkouts if child.is_relative_to(c) and child != c]
        return max(inside, key=lambda c: len(c.parts)) if inside else None

    def vet(self, p, child, checkouts, committed):
        """A credential-like file: let go, queue for the HEAD comparison, or Keep("protected")."""
        repo = self.checkout_of(child, checkouts)
        if real_secret(child):   # .env, id_rsa, a private key: only one the repository itself has, unchanged, may go
            if repo is None or child.is_relative_to(repo / ".git"):
                raise Keep("protected", f"{self.rel(child)}: a credential itself")
            committed.setdefault(repo, []).append((child, [repo]))
            return
        dist = self.distribution(p, child)
        if dist is not None:   # a --target / vendored layout: the RECORD sits beside the packages
            if self.packaged(dist, child):
                return
            raise Keep("protected", f"{self.rel(child)}: not a file of an installed distribution")
        if repo is None:
            raise Keep("protected", self.rel(child))
        if child.is_relative_to(repo / ".git"):
            # ref and reflog names (a branch called fix-auth): a commit id inside, no secret of anyone's
            parts = child.relative_to(repo / ".git").parts
            if parts[0] in ("refs", "logs") or (len(parts) > 2 and parts[0] == "worktrees" and parts[2] in ("refs", "logs")):
                return
            raise Keep("protected", f"{self.rel(child)}: inside repository metadata")
        source = compiled_source(child)
        # Any enclosing checkout may vouch for the file, nearest first. A nested `.git` an agent left in a
        # fixture directory can be unborn or broken: it is not the repository that holds the file.
        cands = sorted((c for c in checkouts if child.is_relative_to(c)),
                       key=lambda c: len(c.parts), reverse=True)
        committed.setdefault(repo, []).append((source if source else child, cands))

    def trusted(self, repo):
        """The checkout's own config may not run anything when git reads its tree (filter, include, worktree)."""
        if repo not in self.trusted_repos:
            from worker import project_cleanup   # it imports this module
            # The files themselves, as data: `git config --local` exits 128 wherever Git does not accept the
            # repository (2026-12-23, 示例工位: sampleproject/; another owner, an extension it does not know, a damaged HEAD).
            files = config_files(repo)
            if not files:
                raise Keep("git_error", f"{self.rel(repo)}: no repository config to read")
            for file in files:
                if project_cleanup.git("/", "config", "--file", str(file), "--no-includes", "--name-only",
                                       "--get-regexp", r"^(filter\.|core\.worktree$|include(if)?\.)", allow=(0, 1)):
                    raise Keep("protected", f"{self.rel(repo)}: repository config not trusted")
            self.trusted_repos.add(repo)

    def identical(self, repo, names):
        """-> {name: (True when HEAD has exactly these bytes, why not)}; raises Keep when Git cannot tell."""
        from worker import project_cleanup   # it imports this module
        self.trusted(repo)
        names = sorted(set(names))
        try:
            if not project_cleanup.git(repo, "rev-parse", "--verify", "--quiet", "HEAD", allow=(0, 1, 128)):
                if head_as_data(repo)[0]:      # there is one, Git only does not open this repository
                    raise Unopened("git_error", f"git does not open {self.rel(repo)}")
                return {name: (False, "not in a commit (no HEAD)") for name in names}
        except Unopened:
            raise
        except Keep:
            return {name: (False, "not in a commit (no HEAD)") for name in names}
        tree = {}
        for i in range(0, len(names), 200):
            out = project_cleanup.git(repo, "--literal-pathspecs", "ls-tree", "-r", "-z", "--full-tree", "HEAD",
                                      "--", *names[i:i + 200])
            for line in filter(None, out.split("\0")):
                meta, _, name = line.partition("\t")
                mode, kind, sha = meta.split()
                tree[name] = (mode, kind, sha)
        state = {}
        plain = []
        for name in names:
            entry = tree.get(name)
            if entry and entry[0] == "120000" and (repo / name).is_symlink():
                same = blob_id(repo / name, entry[0], len(entry[2])) == entry[2]
                state[name] = (same, "" if same else "changed since HEAD")
            elif not entry or entry[0] not in ("100644", "100755"):
                state[name] = (False, "untracked, ignored or not a plain file")
            elif not (repo / name).is_file() or (repo / name).is_symlink():
                state[name] = (False, "untracked, ignored or not a plain file")
            else:
                plain.append(name)
        for i in range(0, len(plain), 200):
            batch = plain[i:i + 200]
            shas = project_cleanup.git(repo, "hash-object", "--no-filters", "--", *batch).split()
            for name, sha in zip(batch, shas, strict=True):
                state[name] = (True, "") if tree[name][2] == sha else (False, "changed since HEAD")
        return state

    def identical_by_objects(self, repo, names):
        """identical() without asking Git to open the repository: HEAD read as a file, its tree from the object
        store and this machine's repository caches through a throwaway repository. Keep when that is not enough."""
        from worker import project_cleanup   # it imports this module
        sha, objects = head_as_data(repo)
        if not sha or not objects:
            raise Keep("git_error", f"{self.rel(repo)}: no readable HEAD")
        stores = [str(objects), *(str(p) for p in sorted((self.work / ".mirrors").glob("*.git/objects")))]
        state = {}
        with tempfile.TemporaryDirectory(prefix="ar-compare-") as tmp:
            project_cleanup.git(tmp, "init", "--bare", "--quiet", ".", local_only=True)
            Path(tmp, "objects/info").mkdir(parents=True, exist_ok=True)
            Path(tmp, "objects/info/alternates").write_text("".join(s + "\n" for s in stores if "\n" not in s))
            for name in sorted(set(names)):
                row = project_cleanup.git(tmp, "--literal-pathspecs", "ls-tree", "-z", "--full-tree", sha, "--", name,
                                          local_only=True).strip("\0")
                mode, _, oid = row.partition("\t")[0].split() if row else ("", "", "")
                same = bool(oid) and blob_id(repo / name, mode, len(oid)) == oid
                state[name] = (same, "" if same else "changed since HEAD" if oid else "untracked or ignored")
        return state

    def compared(self, repo, names):
        """identical(), by whichever way works; Keep when neither does."""
        try:
            return self.identical(repo, names)
        except (Keep, OSError, subprocess.SubprocessError, ValueError) as exc:
            if getattr(exc, "code", None) == "protected":    # its config is not to be trusted: not compared at all
                raise
            try:
                return self.identical_by_objects(repo, names)
            except (Keep, OSError, subprocess.SubprocessError, ValueError):
                raise exc if isinstance(exc, Keep) else Keep("git_error", type(exc).__name__) from None

    def withhold(self, p, checkouts):
        """Before any other Git work on a task directory: its credential-like files. One the checkout has in HEAD,
        byte for byte, is nothing to protect. Any other is left out of everything that is pushed, bundled or uploaded,
        and stays where it is when the directory goes. Only a comparison of those few files is asked of Git.
        -> Held, also remembered for the rest of the round (self.held)."""
        found, pending = [], [(p, False)]
        while pending:
            parent, sensitive = pending.pop()
            with pace.scandir(parent) as entries:
                for entry in entries:
                    if entry.name == ".git":
                        continue      # names in there are refs and the like: inspect() looks at them
                    child = Path(entry.path)
                    hit = sensitive or bool(SECRET.search(entry.name))
                    if hit and dependency(child):
                        hit = False
                    if entry.is_dir(follow_symlinks=False):
                        pending.append((child, hit))
                    elif hit:
                        found.append(child)
        held, by_repo = Held(seen=set(found)), {}
        for child in found:
            repo = self.checkout_of(child, checkouts)
            if repo is None:
                # results the ordering side has (checked by the caller, or their period is over) are not local secrets
                if not child.is_relative_to(p / "outputs"):
                    held.stay.add(child)
                continue
            if not child.is_symlink() and not real_secret(child):
                dist = self.distribution(p, child)
                if dist is not None and self.packaged(dist, child):
                    continue
            by_repo.setdefault(repo, []).append(child)
        for repo, files in by_repo.items():
            try:
                state = self.compared(repo, [c.relative_to(repo).as_posix() for c in files])
            except Keep as exc:
                held.why = held.why or f"{self.rel(repo)}: cannot compare with HEAD ({exc.detail or exc.code})"
                state = {}
            for child in files:
                if state.get(child.relative_to(repo).as_posix(), (False, ""))[0]:
                    continue
                held.unsent.add(child)
                # bytecode is made again from its source, which is judged itself
                if compiled_source(child) is None:
                    held.stay.add(child)
        held.unsent |= held.stay
        self.held[p] = held
        return held

    def known(self, repo, checkouts):
        """A repository this sweep did not list: it holds nothing unique — no commit at all, or every tip is
        already an object of one of `checkouts` (which borrow the task's mirror). Uncommitted work is unique."""
        from worker import salvage   # it imports this module
        try:
            return salvage.known_locally(repo, [c for c in checkouts if c != repo])
        except salvage.GitError:
            return False

    def vouched(self, child, candidates, skip):
        """An enclosing checkout has this file in its HEAD, unchanged (nearest first)."""
        for repo in candidates:
            if repo == skip:
                continue
            try:
                name = child.relative_to(repo).as_posix()
                same, _ = self.identical(repo, [name]).get(name, (False, ""))
            except (Keep, OSError, ValueError):
                continue
            if same:
                return True
        return False

    def unchanged(self, repo, files):
        """Every file is in the checkout's HEAD, byte for byte (no index, no filters: they can lie).

        A checkout that cannot answer (an unborn or broken nested `.git`) does not decide: an enclosing
        checkout of the same task may still vouch for the file, which is what the agent was given."""
        state, error = {}, ""
        try:
            state = self.compared(repo, [target.relative_to(repo).as_posix() for target, _ in files])
        except Keep as exc:
            if exc.code == "protected":
                raise
            error = exc.detail or exc.code
        for target, candidates in files:
            name = target.relative_to(repo).as_posix()
            same, why = state.get(name, (False, ""))
            if same or self.vouched(target, candidates, skip=repo):
                continue
            if name in state:
                raise Keep("protected", f"{self.rel(target)}: {why}")
            raise Keep("protected", f"{self.rel(target)}: cannot compare with HEAD ({error})")

    def packaged(self, site, child):
        """child is a file some installed distribution's RECORD lists, with that hash."""
        index, folded = self.record_index(site)
        source = compiled_source(child)
        if source is not None and child.is_file():
            child = source
        name = os.path.normpath(child.relative_to(site).as_posix())
        if name not in index and name.lower() in folded:   # RECORD path case differs from the installed one
            name = folded[name.lower()]
        if child.is_symlink() or not child.is_file():
            return False
        if name not in index:
            # A package that ships a file it does not list (moto's moto_proxy/cert.key): the distribution
            # still owns the directory, so the file is the package's, not a secret of this machine.
            parent = os.path.dirname(name)
            return bool(parent) and any(key.startswith(parent + "/") for key in index)
        recorded = index[name]
        if not recorded:
            return child.parent.name.endswith(".dist-info") or source is not None
        algorithm, _, digest = recorded.partition("=")
        if algorithm not in ("sha256", "sha384", "sha512"):
            return False
        h = hashlib.new(algorithm)
        with child.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                h.update(block)
        return base64.urlsafe_b64encode(h.digest()).rstrip(b"=").decode() == digest

    def record_index(self, site):
        """(RECORD path -> hash, lowercase path -> the same path) for one installed distribution root."""
        if site not in self.records:
            index, folded = {}, {}
            for record in (*site.glob("*.dist-info/RECORD"), *site.glob("*.egg-info/RECORD")):
                try:
                    with record.open(newline="", encoding="utf-8") as handle:
                        for row in csv.reader(handle):
                            if row and not row[0].startswith(("/", "..")):
                                name = os.path.normpath(row[0].replace("\\", "/"))
                                index[name] = row[1] if len(row) > 1 else ""
                                folded[name.lower()] = name
                except (OSError, UnicodeDecodeError, csv.Error):
                    continue
            self.records[site] = (index, folded)
        return self.records[site]

    def distribution(self, p, child):
        """The nearest directory between p and child that is an installed distribution root: */dist-info/RECORD
        beside the package directories, as pip --target, uv and a vendored runtime/python leave them."""
        for node in child.parents:
            if node == p or not node.is_relative_to(p):
                return None
            found = any(node.glob("*.dist-info/RECORD"))
            if found:
                return node
        return None

    def idle(self, p):
        self.check(p)
        if snapshot_pending(self.work, p):
            raise snapshot_keep(self, p)
        if opened(p):
            raise Keep("running", f"{self.rel(p)}: open in a running process")
