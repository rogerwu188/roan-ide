"""everything a task needs is put in place by the worker itself, before the agent starts.

The agent runs without a person to approve anything, so it cannot fetch code or unpack files. The worker
does that, and the agent only works inside the task directory:

    <work root>/<task id>/
        attachments/           the task's files (sha256 checked); an archive is also unpacked to
        attachments/<name>/    a directory beside it
        repo/                  the task's repository at base_ref, on its own branch ar/<task id>
        outputs/               what the agent wants to hand back

Repositories: `repo` is owner/name (GitHub) or a clone URL. The machine keeps an object cache per source
and access scope under <work root>/.mirrors. The worker checks the upstream tip and fills missing objects
under lock. Each sparse repo/ borrows the cache read-only. A linked worktree keeps its index and new
objects inside the mirror, outside the task directory, where a sandboxed agent may not write, so
`git add` / `git commit` would fail there.
For push-enabled tasks the worker backs up commits to its own ar/ branch and pushes the delivery target at the end.
"""
import ctypes
import errno
import fcntl
import hashlib
import os
import re
import select
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
from array import array
from bisect import bisect_right
from collections import OrderedDict, deque
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

from common import checkout as checkout_spec, config as settings, push_policy, tool_preview
from worker import children, git_safe, pace, prep_cache, prep_metrics

REPO_DIR = "repo"
MIRRORS = ".mirrors"
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9._-]{1,100}$")
URL_RE = re.compile(r"^(https://|ssh://|git://|file://|[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:)[^\s]+$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
DEFAULT_BASES = ("https://github.com/", "git@github.com:")
SHORT_SHA = re.compile(r"[0-9a-fA-F]{7,39}")
ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".tar", ".zip")
MAX_UNPACK_BYTES = 4 << 30
MAX_UNPACK_FILES = 50000
GIT_TIMEOUT = float(os.environ.get("AGENT_RUNTIME_GIT_TIMEOUT") or 3600)   # one git command, when nothing else limits it
PIN_QUERY_BYTES = 1 << 20  # stdout and stderr together, including unterminated lines
# putting a task's code and files in place has a limit of its own and says how far it has got
PREP_TIMEOUT_S = float(os.environ.get("AGENT_RUNTIME_PREP_TIMEOUT_S") or 600)
# Complete commit/tree history by default. Positive values are an explicit rollback for
# fresh caches. Existing shallow caches keep working until the idle backfill succeeds.
GIT_DEPTH = int(os.environ.get("AGENT_RUNTIME_GIT_DEPTH") or 0)
AUTH_RE = re.compile(r"terminal prompts disabled|could not read (Username|Password)|Authentication failed|"
                     r"unable to (get|read) (username|password) from user|"                 # Apple's Git
                     r"Permission denied \(publickey|Invalid username or (password|token)|HTTP 40[13]\b|"
                     r"returned error: 40[13]|Repository not found|Host key verification failed", re.I)
PROGRESS_RE = re.compile(r"([A-Za-z][A-Za-z ]+):\s+(\d+)% \((\d+)/(\d+)\)(?:, ([\d.]+ [KMG]iB)(?: \| ([\d.]+ [KMG]iB/s))?)?")
STAGES = {"Counting objects": "远端清点", "Compressing objects": "远端压缩", "Receiving objects": "下载",
          "Resolving deltas": "整理", "Updating files": "检出文件", "Checking out files": "检出文件"}
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
_mine = threading.local()       # .mirrors: whose publication lock this thread holds now
LOCK_IDLE_S = 120               # a ref's .lock nobody has touched for so long may be a leftover
LOCK_EXISTS = re.compile(r"Unable to create '([^\n]+\.lock)': File exists")


class PrepError(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code


class Timings:
    """Exclusive elapsed times. Only the foreground preparation path changes phase."""
    def __init__(self, start=None):
        self.start = self.since = time.monotonic() if start is None else start
        self.phase = "目录与租约"
        self.seconds = {}
        self.object_checks = []
        self.parallel = {}      # what ran beside the steps: its own time, not part of the total
        self.checkout = {}      # from a spare checkout or made anew, why, and what its steps took (worker/spares.py)
        self.cloud_restore = None  # optional breakdown of the two restore intervals (worker/cloud_space.py)

    def step(self, phase):
        now = time.monotonic()
        self.seconds[self.phase] = self.seconds.get(self.phase, 0.0) + (now - self.since)
        self.phase, self.since = phase, now

    def snapshot(self, launched):
        self.step(self.phase)
        return {"launched": launched, "total_ms": round(1000 * (self.since - self.start)),
                "steps_ms": {key: round(1000 * value) for key, value in self.seconds.items()},
                **({"object_checks": self.object_checks} if self.object_checks else {}),
                **({"parallel_ms": {key: round(1000 * value) for key, value in self.parallel.items()}}
                   if self.parallel else {}),
                **({"checkout": self.checkout} if self.checkout else {}),
                **({"cloud_restore": self.cloud_restore.snapshot()} if self.cloud_restore else {})}


@contextmanager
def _timed(ctx, phase):
    if ctx is None:
        yield
        return
    previous = ctx.timing.phase
    ctx.timing.step(phase)
    try:
        yield
    finally:
        ctx.timing.step(previous)


class Ctx:
    """One task's preparation: its deadline, and where it has got to (read by the worker's heartbeat)."""

    def __init__(self, limit_s: Optional[float] = None, report=None, *, received=None):
        self.limit_s = PREP_TIMEOUT_S if limit_s is None else limit_s
        self.t0 = time.monotonic()
        self.timing = Timings(received)
        self.stage, self.detail, self.report = "准备", "", report
        self.cache_scope = ""
        self.trial = False
        self.checkout_receipt = None
        self.pending_dest = None     # run_task keeps a new checkout private through start verification
        self.pending_fd = None
        self.resolved_base = None  # this checkout's resolution, even if the branch moves immediately afterwards
        self.upstream = None        # last resolution confirmed by the upstream itself
        self.checkout_base = None   # upstream-confirmed commit of the private checkout, never a retry cache hit
        self.child = None       # the Git command running now, for whoever has to end it (mirror_history)
        self.new_mirror = None  # one-use HEAD advertisement for an empty, just-created cache
        self.order_pin = None   # explicit SHA of a new order, never a resume or a background checkout
        self.branch = None      # refs/heads/... the order starts from, once the remote has confirmed it

    def left(self) -> Optional[float]:
        return None if not self.limit_s else self.limit_s - (time.monotonic() - self.t0)

    def say(self, stage: str, detail: str = "") -> None:
        self.stage, self.detail = stage, detail
        if self.report:
            self.report(stage, detail)

    def text(self) -> str:
        return self.stage + (f" {self.detail}" if self.detail else "")

    def timeout(self) -> PrepError:
        return PrepError("PREP_TIMEOUT", f"备料超过 {int(self.limit_s)} 秒上限，停在：{self.text()}")

    def check(self) -> None:
        left = self.left()
        if left is not None and left <= 0:
            raise self.timeout()


# ---------------------------------------------------------------- repositories

def is_local_path(repo: str) -> bool:
    """An existing directory on this machine (the form used before a worktree of that repository)."""
    return repo.startswith(("/", "~")) and Path(repo).expanduser().is_dir()


def clone_urls(repo: str, base: str = "") -> list[str]:
    """Where to clone `repo` from: itself when it is a URL; for owner/name the configured base
    (AGENT_RUNTIME_GIT_BASE, e.g. git@github.com:) or GitHub over https, then over ssh."""
    repo = (repo or "").strip()
    if URL_RE.match(repo):
        return [repo]
    if SLUG_RE.match(repo) and ".." not in repo:
        name = repo[:-4] if repo.lower().endswith(".git") else repo
        return [b + name + ".git" for b in ([base] if base else DEFAULT_BASES)]
    raise PrepError("BAD_REPO", "repo: owner/name or a clone URL")


def git_env() -> dict:
    """Transport environment for worker-owned mirrors and isolated network operations."""
    return git_safe.environment(network=True)


def fresh_env() -> dict:
    """For writing the files of an unpublished private stage."""
    if not shutil.which("git-lfs"):
        return git_safe.environment(fresh=True)
    # Only the unpublished private stage may authenticate LFS reads.
    # All selected Git blobs have already been fetched by the mirror.
    env = git_safe.environment(network=True, fresh=True)
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1")
    return env


def _git(args: list[str], cwd: Optional[Path] = None, timeout: float = 900, ctx: Optional[Ctx] = None,
         stage: str = "", *, capabilities=None, blobs=False, stdin=None, network=False, fresh=False,
         negotiate=False, metadata_limit=None) -> tuple[int, str]:
    if args[0] == "clone" or network == "file":
        env = git_safe.environment(network="file")
    elif network or args[0] in ("fetch", "ls-remote", "push"):
        # Push credentials are only exposed to the publication command. Fetch
        # and remote discovery still retain the worker's SSH and URL settings.
        env = git_safe.environment(network="push" if args[0] in ("push", "lfs") else (network or True))
    elif fresh and args[0] in ("checkout", "read-tree"):
        env = fresh_env()
    else:
        env = git_safe.environment(fresh=fresh)
    if getattr(ctx, "trial", False):
        # Do not put the workstation identity in the initial checkout's reflog.
        env.update(GIT_AUTHOR_NAME="Trial", GIT_AUTHOR_EMAIL="trial@example.invalid",
                   GIT_COMMITTER_NAME="Trial", GIT_COMMITTER_EMAIL="trial@example.invalid")
    opts = {}
    if stdin is not None:
        opts["stdin"] = stdin
    if capabilities is not None:
        env["GIT_TRACE_PACKET"] = "1"
        opts["capabilities"] = capabilities
    if blobs:
        opts["blobs"] = True
    if negotiate:
        opts["negotiate"] = True
    if metadata_limit is not None:
        opts["metadata_limit"] = metadata_limit
    if args[:2] == ["ls-remote", "--get-url"]:
        # Keep the worker's insteadOf rules for source checks, but never
        # allow a transport or an authentication retry during URL expansion.
        env.update(GIT_ALLOW_PROTOCOL="", GIT_SSH_COMMAND="false")
        return _git_once(args, cwd, timeout, ctx, stage, env, **opts)
    rc, out = _git_once(args, cwd, timeout, ctx, stage, env, **opts)
    # Leave existing authentication alone. Only retry an SSH authentication refusal, and
    # only for an onboarded GitHub repository. A push has not started at this point.
    if (rc != 128 or args[0] not in ("ls-remote", "fetch", "push")
            or "permission denied (publickey" not in out.lower() or os.environ.get("GIT_SSH_COMMAND")):
        return rc, out
    from worker import sshkey
    key = sshkey.key_dir() / sshkey.KEY_NAME
    if not key.is_file():
        return rc, out
    remote = next((v for v in args[1:] if not v.startswith("-") and (v == "origin" or URL_RE.match(v))), "")
    if remote == "origin" and cwd:
        _, remote = _git(["remote", "get-url", "origin"], cwd=cwd)
    from common import config   # the same list the worker prewarms and checks
    allowed = {sshkey.slug(r) for r in config.work_repos()}
    if not remote.startswith(("git@github.com:", "ssh://git@github.com/")) or sshkey.slug(remote) not in allowed:
        return rc, out
    env["GIT_SSH_COMMAND"] += " -o IdentitiesOnly=yes -i " + shlex.quote(str(key))
    if stdin is not None:
        stdin.seek(0)
    return _git_once(args, cwd, timeout, ctx, stage, env, **opts)


def _git_once(args, cwd, timeout, ctx, stage, env, *, capabilities=None, blobs=False, negotiate=False,
              stdin=subprocess.DEVNULL, metadata_limit=None) -> tuple[int, str]:
    if ctx:
        ctx.check()
        if stage:
            ctx.say(stage)
        timeout = min(timeout, ctx.left() or timeout)
    # No haves for explicit missing blob requests, as in Git's own partial-clone lazy fetch.
    extra = ["-c", "checkout.workers=4"]
    if blobs:
        extra += ["-c", "fetch.negotiationAlgorithm=noop"]
    if negotiate:   # a push first asks the remote which commits it has, not only what its branches point at now
        extra += ["-c", "push.negotiate=true"]
    try:
        with git_safe.command(cwd, [*extra, *args], env=env) as (cmd, env):
            with children.child(pace.gently(cmd), stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env) as p:
                if ctx:
                    ctx.child = p
                try:
                    if metadata_limit is not None:
                        return _read_metadata(p, timeout, ctx, metadata_limit)
                    return _communicate(p, args, timeout, ctx, stage, capabilities)
                finally:
                    if ctx:
                        ctx.child = None
    except git_safe.UnsafeConfig as exc:
        return 128, f"{exc.code}: {exc}"


def _read_metadata(p, timeout, ctx, limit):
    """Require a successful, complete reply within one budget for both pipes and process exit."""
    deadline = time.monotonic() + timeout
    out, err = bytearray(), bytearray()
    try:
        with selectors.PollSelector() as reader:
            reader.register(p.stdout, selectors.EVENT_READ, out)
            reader.register(p.stderr, selectors.EVENT_READ, err)
            while reader.get_map():
                left = deadline - time.monotonic()
                if left <= 0 or not (events := reader.select(left)):
                    raise subprocess.TimeoutExpired(p.args, timeout)
                for key, _ in events:
                    chunk = os.read(key.fd, min(65536, limit + 1))
                    if not chunk:
                        reader.unregister(key.fd)
                    elif len(chunk) > limit:
                        children.end(p)
                        return 1, "git metadata output limit exceeded"
                    else:
                        key.data.extend(chunk)
                        limit -= len(chunk)
        rc = p.wait(timeout=deadline - time.monotonic())
    except subprocess.TimeoutExpired:
        children.end(p)
        if ctx:
            ctx.check()
        return 124, "git ls-remote timed out"
    # Git terminates every advertised ref with LF. Discard truncated replies in full.
    if not rc and not out.endswith(b"\n"):
        return 1, "incomplete git metadata"
    # Only diagnostics can prompt the existing SSH auth retry. Never parse them as refs.
    return rc, (err if rc else out).decode(errors="replace").removesuffix("\n")


def _drain(stream, take, stop):
    """Everything stream has, to take(). Ends with the stream, or at the first quiet moment after stop: a descendant
    that lives on (ssh's shared connection) may hold the pipe for hours."""
    fd = stream.fileno()
    ready = select.poll()
    ready.register(fd, select.POLLIN | select.POLLHUP)
    until = None
    while until is None or time.monotonic() < until:
        if stop.is_set() and until is None:
            until = time.monotonic() + 5
        if ready.poll(200):
            data = os.read(fd, 65536)
            if not data:
                return
            take(data)
        elif stop.is_set():
            return


LOCAL_VERBS = ("config", "init", "remote", "for-each-ref", "symbolic-ref", "update-ref")


def _communicate(p, args, timeout, ctx, stage, capabilities):
    # Short local metadata commands need no progress pump and no threads. Only those which never reach the network nor
    # start a helper: anything else may leave a descendant holding the pipes (see _drain).
    if not stage and capabilities is None and args[0] in LOCAL_VERBS:
        try:
            stdout, stderr = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            children.stop(p)               # these write refs and config: no lock file may stay behind
            children.end(p)
            if ctx and ctx.left() is not None and ctx.left() <= 0:
                raise ctx.timeout()
            return 124, f"git {args[0]} timed out"
        return p.returncode, (stdout + (b"\n" if stdout and stderr else b"") + stderr).decode(errors="replace").strip()
    err: deque = deque(maxlen=40)
    outb: list[bytes] = []
    rest = [b""]

    def progress(chunk) -> None:   # git writes progress to stderr, lines ending in \r
        *lines, rest[0] = re.split(rb"[\r\n]", rest[0] + chunk)
        for raw in lines:
            line = raw.decode(errors="replace").strip()
            if capabilities is not None and "packet:" in line:
                # Only retain the advertised feature, never the protocol trace.
                if re.search(r"packet:\s+\S+< (?:fetch=|[0-9a-f]{40} [^ ]+\\0).*\bfilter\b", line):
                    capabilities.add("filter")
                continue
            if not line:
                continue
            m = PROGRESS_RE.search(line)
            if m and ctx and stage:
                what = STAGES.get(m.group(1).replace("remote: ", "").strip(), m.group(1).strip())
                ctx.say(stage, f"{what} {m.group(2)}%" + (f"（{m.group(5)}" + (f"，{m.group(6)}" if m.group(6) else "") + "）"
                                                           if m.group(5) else ""))
            elif not m:
                err.append(line)

    stop = threading.Event()
    readers = [threading.Thread(target=_drain, args=(stream, take, stop), daemon=True)
               for stream, take in ((p.stderr, progress), (p.stdout, outb.append))]
    for t in readers:
        t.start()
    try:
        try:
            if ctx and args[:2] == ["cat-file", "--buffer"] and ctx.timing.object_checks:
                prep_metrics.wait_batch(p, timeout, ctx.timing.object_checks[-1])
            else:
                p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass
        if late := p.poll() is None:   # the whole group: git starts helpers (git-remote-https, ssh) of its own
            children.stop(p)
            try:
                p.wait(children.END_S)
            except subprocess.TimeoutExpired:
                pass                   # stuck in the kernel
    finally:
        readers[0].join(5)
        readers[1].join(5)
        stop.set()                     # they end before the pipes are closed (the caller does)
        for t in readers:
            t.join()
    if late:
        if ctx and ctx.left() is not None and ctx.left() <= 0:
            raise ctx.timeout()
        return 124, f"git {args[0]} timed out"
    if rest[0].strip() and not (capabilities is not None and b"packet:" in rest[0]):
        err.append(rest[0].decode(errors="replace").strip())
    out = b"".join(outb).decode(errors="replace")
    if args[0] == "ls-remote" and not p.returncode:
        return 0, out.removesuffix("\n")
    return p.returncode, (out + ("\n" if out and err else "") + "\n".join(err)).strip()


def _check_disk_error(out):
    if re.search(r"\b(?:ENOSPC|EDQUOT|no space left on device|disk quota exceeded)\b", out or "", re.I):
        raise PrepError("PREP_DISK_FULL", "检出代码磁盘空间或配额不足")


def _auth_or(code: str, out: str, repo: str = "") -> PrepError:
    """The reason in words when git was refused for lack of a credential."""
    _check_disk_error(out)
    text = _redact(out)[-600:]
    if AUTH_RE.search(out or ""):
        return PrepError("REPO_AUTH", f"这台机器没有访问该仓库的 git 凭证（或凭证无权限）{('：' + repo) if repo else ''}。git：{text[-300:]}")
    return PrepError(code, text)


def _redact(text: str) -> str:
    """A URL may carry a token (https://user:token@host/...): never into an error message or an event."""
    return re.sub(r"(https?://)[^/@\s]+@", r"\1***@", text or "")


def _github(value: str) -> str:
    """Only GitHub's standard machine-authenticated addresses are aliases."""
    match = re.fullmatch(r"(?:(?:https://|ssh://git@)(?i:github\.com)/|git@(?i:github\.com):)?"
                         r"([a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_.-]+?)(?i:\.git)?/?", value)
    return match[1].lower() if match and ".." not in value else ""


def _mirror_key(raw: str) -> str:
    """an earlier change (2026-12-22, 示例工位: one repository cached three times as sampleproject / sampleproject / github.com/...): the name a
    repository's machine cache is keyed by. GitHub: owner/name in lower case, however written (https, ssh, scp form,
    a bare github.com/ prefix, .git or not). Other hosts: host[:port]/path in lower case, without scheme, git@ and
    .git; another user name stays (another account). Local paths and file:// URLs stay as they are (a file system
    may tell case apart)."""
    slug = _github(raw)
    if slug:
        return slug
    match = re.fullmatch(r"(?:(?:https?|ssh|git)://)?(?:([^@/\s]+)@)?([A-Za-z0-9.-]+\.[A-Za-z0-9.-]+)(?::([0-9]+))?"
                         r"[:/]+([^\s?#]+?)(?:\.git)?/*", raw)
    if not match or raw.startswith(("file:", "/")) or ".." in raw:
        return raw
    user = "" if match[1] in (None, "git") else match[1] + "@"   # another account is another access: kept apart
    host, port, path = match[2].lower(), match[3], match[4].lower()
    if host == "github.com" and not port and not user and re.fullmatch(r"[a-z0-9][a-z0-9-]*/[a-z0-9_.-]+", path):
        return path
    return user + host + (":" + port if port else "") + "/" + path


def _same_source(a: Optional[str], b: str) -> bool:
    return a == b or bool(a and b and URL_RE.fullmatch(a) and URL_RE.fullmatch(b)
                          and _github(a) and _github(a) == _github(b))


def _cache_path(work_root: Path, key: str) -> Path:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", key.split(":")[-1].split("//")[-1]).strip("-")[-60:] or "repo"
    return work_root / MIRRORS / f"{name}-{hashlib.sha256(key.encode()).hexdigest()[:8]}.git"


def _primary(work_root: Path, repo: str, base: str) -> Path:
    raw = repo.strip()
    if raw.startswith("default:sparse:"):
        return _cache_path(work_root, raw.removesuffix(".git"))
    if SLUG_RE.fullmatch(raw) and base:
        raw = clone_urls(raw, base)[0]
    return _cache_path(work_root, _mirror_key(raw))


def mirror_dir(work_root: Path, repo: str, base: Optional[str] = None) -> Path:
    """Shared by the worker self-check and legacy callers."""
    if base is None:
        base = os.getenv("AGENT_RUNTIME_GIT_BASE", "")
    primary = _primary(work_root, repo, base)
    if not (URL_RE.fullmatch(repo) or SLUG_RE.fullmatch(repo)):
        return primary
    return _existing_path(primary, repo, clone_urls(repo, base))


def _existing_path(primary: Path, repo: str, urls: list[str]) -> Path:
    """Find an old spelling without moving or merging any cache. Validate its name AND origin."""
    root = primary.parent.parent
    if primary.parent.is_symlink() or not primary.parent.is_dir() or primary.exists() or primary.is_symlink():
        return primary
    slug = _github(urls[0])
    if not slug:
        # Before an earlier change the key was the address as written (with or without .git).
        for old in (_cache_path(root, re.sub(r"\.git$", "", repo.strip().rstrip("/"))), _cache_path(root, repo.strip()),
                    _cache_path(root, urls[0])):
            if old != primary and _bare_cache(old) and _origin(old) in urls:
                return old
        return primary
    # Older workers hashed the input verbatim, even for owner/Repo vs Owner/repo.
    prefixes = {_cache_path(root, prefix + slug).name[:-13].lower()
                for prefix in ("", "https://github.com/", "ssh://git@github.com/")}
    for path in sorted(primary.parent.iterdir()):
        if path.name[:-13].lower() not in prefixes or not path.name.endswith(".git") or not _bare_cache(path):
            continue
        origin = _origin(path)
        if origin and _github(origin) == slug:
            name = re.sub(r"(?i)\.git$", "", origin.rstrip("/"))
            original = "/".join(name.split(":")[-1].split("/")[-2:])
            if path in (_cache_path(root, name), _cache_path(root, original)):
                return path
    return primary


def cache_scope(task: dict, mode: str, subdir: str) -> str:
    """The server's project and effective trust boundary. Never use a path supplied in the prompt."""
    project = task.get("project") or (subdir.split("/")[1] if subdir else "default")
    return hashlib.sha256(f"{os.geteuid()}\0{project}\0{mode}\0{task.get('trusted') is True}".encode()).hexdigest()


def _scope_path(mirror: Path, scope: str) -> Path:
    return mirror.with_suffix(f".{scope}.git")


def _marker(mirror: Path, name: str) -> str:
    marker = mirror / name
    try:
        st = marker.lstat()
    except FileNotFoundError:
        return ""
    if (not stat.S_ISREG(st.st_mode) or st.st_size != 64 or st.st_nlink != 1 or st.st_uid != os.geteuid()):
        raise PrepError("PREP_PATH_CONFLICT", "镜像权限标识无效")
    with os.fdopen(os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        if not os.path.samestat(st, os.fstat(f.fileno())):
            raise PrepError("PREP_PATH_CONFLICT", "镜像权限标识已变化")
        value = f.read(65)
    if not re.fullmatch(b"[0-9a-f]{64}", value):
        raise PrepError("PREP_PATH_CONFLICT", "镜像权限标识无效")
    return value.decode("ascii")


def _scope(mirror: Path) -> str:
    return _marker(mirror, "ar-prep-scope")


def _advertised_tip(out, sha):
    # ls-remote patterns can match the tail of a ref outside refs/heads/.
    # Split on Git's literal LF and TAB only, never arbitrary whitespace in a ref.
    for line in out.split("\n"):
        oid, _, ref = line.partition("\t")
        if oid != sha:
            continue
        if ref == "HEAD":
            return True
        if (ref.startswith("refs/heads/") and not ref.endswith(".")
                and not re.search(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{", ref)
                and all(part and not part.startswith(".") and not part.endswith(".lock") for part in ref.split("/"))):
            return True
    return False


def _confirm_cached_pin(mirror, url, scope, source, sha, ctx) -> bool:
    """Ask for visible upstream tips. Never send a local OID, ref or negotiation history.

    A fetch by SHA in this mirror could write FETCH_HEAD without the server
    ever seeing the request. A different advertised tip proves nothing.
    """
    with _timed(ctx, "查询远端"):
        rc, retry = _git(["for-each-ref", "--count=1", "--format=%(refname)", "--points-at=" + sha,
                          "refs/runtime/retry"], cwd=mirror, ctx=ctx)
        before = prep_cache.generation(mirror)
        if rc or retry or not before:
            return False
        # Use the same literal URL and neutral directory as _check_source's
        # requested spelling, without any mirror-local transport settings.
        rc, out = _git(["ls-remote", "--exit-code", url, "HEAD", "refs/heads/*"], cwd=mirror.parent, ctx=ctx,
                       timeout=min(GIT_TIMEOUT, 20), stage="核实缓存基线", metadata_limit=PIN_QUERY_BYTES)
        ctx.check()
        if (prep_cache.generation(mirror) != before or not _bare_cache(mirror) or _scope(mirror) != scope
                or _marker(mirror, "ar-prep-source") != source):
            raise PrepError("PREP_PATH_CONFLICT", "核实基线期间镜像已变化")
        _check_source(mirror, url, ctx)
        return rc == 0 and _advertised_tip(out, sha)


def _receipt_identity(st, digest):
    return hashlib.sha256(f"{digest}\0{st.st_dev}\0{st.st_ino}\0{st.st_ctime_ns}".encode()).hexdigest()


def _checkout_base(mirror: Path, scope: str, source: str, sha: str, upstream: Optional[str],
                   *, pin_url=None, ctx=None) -> Optional[str]:
    """Under the mirror lock, retain an upstream confirmation across pinned checkouts.

    Only the worker writes these markers, outside Git's refs. A local retry can
    have both the object and a runtime/base ref, but cannot mint a confirmation.
    Bind the contents as well as the filename so a copied marker cannot vouch
    for another commit, source or access scope.
    """
    name = "ar-upstream-v1-" + sha
    issued = "ar-upstream-issued-" + sha
    digest = hashlib.sha256(f"{source}\0{scope}\0{sha}".encode()).hexdigest()
    try:
        recorded = _marker(mirror, name)
        # Pre-existing v1 receipts stand on their own. For new ones, retain
        # the original file identity too. It can only veto a replacement or
        # deletion, never stand in for the receipt itself.
        identity = _marker(mirror, issued)
        if recorded:
            if identity and identity != _receipt_identity((mirror / name).lstat(), digest):
                return None
            return sha if recorded == digest else None
    except (OSError, PrepError):
        return None
    if upstream != sha:
        if not pin_url or identity or not _confirm_cached_pin(mirror, pin_url, scope, source, sha, ctx):
            return None
    try:
        with (mirror / name).open("x") as marker:
            marker.write(digest)
            marker.flush()
            stamp = _receipt_identity(os.fstat(marker.fileno()), digest)
        if identity:
            # Only a new, direct upstream resolution (e.g. by branch) can
            # reissue a deleted receipt. Never overwrite an existing receipt.
            with _private_stage(mirror, ".receipt-") as (stage, _):
                (stage / issued).write_text(stamp)
                os.replace(stage / issued, mirror / issued)
        else:
            with (mirror / issued).open("x") as note:
                note.write(stamp)
        if (_marker(mirror, name) == digest and _marker(mirror, issued) == stamp
                and _receipt_identity((mirror / name).lstat(), digest) == stamp):
            return sha
    except (OSError, PrepError):
        pass  # An unverifiable receipt must never exclude history from salvage.
    return None


def _lock(mirror: Path) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(str(mirror), threading.Lock())


class _held:
    """The mirror's lock; a task waiting behind another task's download says so and gives up at its deadline."""

    def __init__(self, mirror: Path, ctx: Optional[Ctx]):
        self.lock, self.ctx = _lock(mirror), ctx

    def __enter__(self):
        if not self.ctx:
            self.lock.acquire()
            return self
        if not self.lock.acquire(blocking=False):
            self.ctx.say("等待同一仓库的另一次拉取")
            while not self.lock.acquire(timeout=1):
                self.ctx.check()
        return self

    def __exit__(self, *exc):
        self.lock.release()


# One generation may publish to this worker's mirror cache at a time.
# A process can have concurrent preparations for unrelated repositories, and
# ensure_mirror itself nests locks when adopting or binding a scoped cache.
writer_gate = None
_writer_fd = None
_writers = 0


@contextmanager
def _writer(ctx):
    global _writer_fd, _writers
    if writer_gate is None:
        yield
        return
    while True:
        with _locks_guard:
            if _writer_fd is None:
                fd = os.open(writer_gate, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    _writer_fd = fd
                except OSError as exc:
                    os.close(fd)
                    if not ctx or not isinstance(exc, BlockingIOError):
                        raise
            if _writer_fd is not None:
                _writers += 1
                break
        ctx.say("等待本机另一进程写入镜像")
        ctx.check()
        time.sleep(.2)
    try:
        yield
    finally:
        with _locks_guard:
            _writers -= 1
            if not _writers:
                os.close(_writer_fd)
                _writer_fd = None


@contextmanager
def mirror_file_lock(mirror: Path, ctx: Optional[Ctx] = None, *, create=False):
    """Serialize checkout publication and eviction across processes. Cleanup never waits."""
    with _writer(ctx), _publication_lock(mirror, ctx, create=create) as lock:
        yield lock


@contextmanager
def _publication_lock(mirror, ctx, *, create=False):
    path = mirror.with_name(mirror.name + ".lock")
    if not ctx and not create and not path.exists():  # Cleanup of an old mirror without a publication lock.
        yield
        return
    with os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "w") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not ctx:
                    raise
                ctx.say("等待同一仓库的另一次拉取")
                ctx.check()
                time.sleep(1)
        held = _mine.__dict__.setdefault("mirrors", [])
        held.append(str(mirror))
        try:
            yield lock
        finally:
            held.remove(str(mirror))


def mark_used(mirror: Path) -> None:
    """an earlier change#: when a task last used this mirror (cleanup.mirrors deletes one unused and unborrowed for 3 days)."""
    try:
        (mirror / "ar-last-used").touch()
    except OSError:
        pass


def path_error(stage: str, exc: OSError) -> PrepError:
    # OSError text can include absolute paths and URLs. Only report fixed labels.
    if isinstance(exc, TimeoutError):
        return PrepError("PREP_TIMEOUT", f"{stage}超时")
    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return PrepError("PREP_DISK_FULL", f"{stage}磁盘空间或配额不足（{errno.errorcode[exc.errno]}）")
    if (not isinstance(exc, (FileExistsError, NotADirectoryError, IsADirectoryError))
            and exc.errno not in (errno.ELOOP, errno.ENOTEMPTY)):
        return PrepError("PREP_IO_ERROR", f"{stage}读写失败（{type(exc).__name__}）")
    return PrepError("PREP_PATH_CONFLICT", f"{stage}路径不可用（{type(exc).__name__}），已保留原内容")


def _publish(src: Path, dest: Path) -> None:
    """Plain POSIX rename can overwrite even a newly arrived empty directory."""
    libc = ctypes.CDLL(None, use_errno=True)
    if hasattr(libc, "renamex_np"):  # Darwin RENAME_EXCL
        rc = libc.renamex_np(os.fsencode(src), os.fsencode(dest), 4)
    elif hasattr(libc, "renameat2"):  # Linux AT_FDCWD, RENAME_NOREPLACE
        rc = libc.renameat2(-100, os.fsencode(src), -100, os.fsencode(dest), 1)
    else:
        raise OSError(errno.ENOTSUP, "exclusive rename unavailable")
    if rc:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def directory_fd(path: Path) -> int:
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def restrict_directory(path: Path) -> None:
    """Remove group/other access only on a worker directory we own, never through a link."""
    path = path.absolute()
    st = path.lstat()
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or not st.st_mode & 0o077
            or ".." in path.parts or path == path.parent or path.resolve(strict=True) != path):
        return
    # Pin each parent while opening the next one. fchmod cannot be redirected by a rename.
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    search = getattr(os, "O_PATH", os.O_RDONLY)
    with ExitStack() as stack:
        fd = None
        for i, name in enumerate(path.parts):
            fd = os.open(name, flags | (os.O_RDONLY if i == len(path.parts) - 1 else search), dir_fd=fd)
            stack.callback(os.close, fd)
        current = os.fstat(fd)
        if os.path.samestat(st, current) and current.st_uid == os.geteuid():
            os.fchmod(fd, current.st_mode & 0o700)


def discard_created(path: Path, fd: int, *, recursive=False) -> None:
    """An open descriptor pins the original inode even across unlink/recreation."""
    try:
        if os.path.samestat(os.fstat(fd), path.lstat()):
            if recursive:
                shutil.rmtree(path)
            else:
                path.rmdir()  # never recurse into a task directory
    except OSError:
        pass  # disappeared, replaced or nonempty: preserve the original failure
    finally:
        os.close(fd)


@contextmanager
def _private_stage(parent: Path, prefix: str):
    path = Path(tempfile.mkdtemp(dir=parent, prefix=prefix))
    fd = directory_fd(path)
    try:
        yield path, fd
    finally:
        discard_created(path, fd, recursive=True)


def _origin(path: Path) -> Optional[str]:
    # No inherited origin or ambiguous multivalue. Never log the value.
    rc, value = _git(["config", "--local", "--no-includes", "--get-all", "remote.origin.url"], cwd=path)
    return value if not rc and value and "\n" not in value else None


def managed_checkout(dest: Path, mirror: Path, url: str) -> bool:
    """Independent evidence from the worker-selected object store and the checkout."""
    dot = dest / ".git"
    alt = dot / "objects/info/alternates"
    try:
        return (not dest.is_symlink() and not dot.is_symlink() and dot.is_dir()
                and not (dot / "commondir").exists() and not (dot / "config").is_symlink()
                and (dot / "HEAD").is_file() and not (dot / "HEAD").is_symlink()
                and alt.is_file() and alt.resolve() == dest.resolve() / alt.relative_to(dest)
                and alt.read_bytes() == os.fsencode((mirror / "objects").resolve()) + b"\n"
                and _same_source(_origin(dest), _redact(url)))
    except (OSError, RuntimeError):
        return False


def linked_checkout(source: Path, path: Path, branch: str) -> bool:
    """Match the source registration, both gitdir pointers and the actual symbolic HEAD."""
    try:
        dot = path / ".git"
        if not dot.is_file() or dot.is_symlink():
            return False
        rc, common = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=source)
        pointer = dot.read_text().strip()
        if rc or not pointer.startswith("gitdir: "):
            return False
        admin = (path / pointer[8:]).resolve(strict=True)
        back = admin / "gitdir"
        if (admin.parent != Path(common).resolve() / "worktrees" or back.is_symlink()
                or (admin / back.read_text().strip()).resolve(strict=True) != dot.resolve()
                or (admin / "commondir").is_symlink()
                or (admin / (admin / "commondir").read_text().strip()).resolve() != Path(common).resolve()):
            return False
        ref = "refs/heads/" + branch
        if _git(["symbolic-ref", "-q", "HEAD"], cwd=path) != (0, ref):
            return False
        rc, listing = _git(["worktree", "list", "--porcelain", "-z"], cwd=source)
        if rc == 129 and "unknown switch" in listing and "\n" not in str(path) and "\r" not in str(path):
            # Older Git has line-delimited porcelain only. Require the exact path and branch in
            # the same record, in addition to the two verified administrative pointers above.
            rc, listing = _git(["worktree", "list", "--porcelain"], cwd=source)
            return not rc and any(entry.startswith(f"worktree {path.resolve()}\n")
                                  and "branch " + ref in entry.split("\n") for entry in listing.split("\n\n"))
        return not rc and any(entry.startswith(f"worktree {path.resolve()}\0")
                              and "branch " + ref in entry.split("\0") for entry in listing.split("\0\0"))
    except (ValueError, RuntimeError, OSError):
        return False


def _bare_cache(path: Path) -> bool:
    return (not path.is_symlink() and path.is_dir() and path.stat().st_uid == os.geteuid()
            and all(not (path / name).is_symlink() for name in
                    ("HEAD", "config", "objects", "objects/info", "objects/pack", "refs", "refs/heads",
                     "refs/tags", "refs/runtime", "refs/runtime/base", "refs/runtime/retry",
                     "shallow", "ar-last-used", "ar-prep-scope", "ar-prep-source"))
            and not os.path.lexists(path / "objects/info/alternates")
            and not os.path.lexists(path / "commondir")
            and (path / "HEAD").is_file() and (path / "objects").is_dir()
            and (path / "refs").is_dir() and not (path / ".git").exists()
            and _git(["rev-parse", "--is-bare-repository"], cwd=path) == (0, "true"))


def cached_mirror(mirror: Path, urls: list[str]) -> tuple[Path, Optional[str]]:
    """Select the same verified cache for preparation and later recovery."""
    if mirror.parent.is_symlink():
        raise PrepError("PREP_PATH_CONFLICT", "镜像缓存目录是链接")
    if mirror.is_symlink() or (mirror.exists() and not _bare_cache(mirror)):
        mirror = mirror.with_suffix(".isolated.git")
        if mirror.is_symlink() or (mirror.exists() and not _bare_cache(mirror)):
            raise PrepError("PREP_PATH_CONFLICT", "隔离镜像路径已占用")
    if not mirror.exists():
        return mirror, None
    origin = _origin(mirror)
    if not origin or not any(_same_source(origin, u) for u in urls):
        raise PrepError("PREP_PATH_CONFLICT", "镜像来源不匹配")
    if origin in urls:
        return mirror, origin
    ssh = origin.startswith(("git@", "ssh://"))
    return mirror, next((u for u in urls if u.startswith(("git@", "ssh://")) == ssh), urls[0])


def recovery_cache(root, repo, base, checkout):
    """Match only worker-derived paths and a verified origin, including scoped and legacy caches."""
    urls = clone_urls(repo, base)
    primary = _primary(root, repo, base)
    original = _existing_path(primary, repo, urls)
    mirror, url = cached_mirror(original, urls)
    if checkout is None or not (checkout / ".git").exists():
        return url or urls[0]
    parts = checkout.relative_to(root).parts
    project = parts[1] if len(parts) >= 4 and parts[0] == "projects" else "default"
    scopes = [cache_scope(dict(project=project, trusted=trusted), mode, "")
              for mode, trusted in (("sandbox", False), ("sandbox", True), ("internal", True))]
    if url and managed_checkout(checkout, mirror, url):
        bound = _scope(mirror)
        if bound and bound not in scopes:
            return None
        _check_source(mirror, url, None)
        return url
    for scope in scopes:
        mirror, url = cached_mirror(_scope_path(primary, scope), urls)
        if url and _scope(mirror) == scope and managed_checkout(checkout, mirror, url):
            _check_source(mirror, url, None)
            return url
    return None


@contextmanager
def _locked(mirror: Path, ctx: Optional[Ctx]):
    with ExitStack() as locks:
        with _timed(ctx, "等镜像锁"):
            locks.enter_context(_held(mirror, ctx))
            locks.enter_context(mirror_file_lock(mirror, ctx or Ctx()))
        yield


def _can_bind(mirror, scope, ctx):
    bound = _scope(mirror)
    if bound:
        return bound == scope
    # An unscoped worker prewarm can be bound in place. An old private retry cannot
    # be attributed to this project, even if its upstream happens to be the same.
    rc, refs = _git(["for-each-ref", "--count=1", "--format=%(refname)", "refs/runtime/retry"],
                    cwd=mirror, ctx=ctx)
    if rc:
        raise PrepError("PREP_PATH_CONFLICT", "无法核实旧镜像权限")
    return not refs


def _check_source(mirror, url, ctx, *, bind=False):
    """An insteadOf rewrite must not turn an alias into an unrelated upstream."""
    origin = _origin(mirror)
    if not _same_source(origin, url):
        raise PrepError("PREP_PATH_CONFLICT", "镜像来源已变化")
    rc, stored = _git(["ls-remote", "--get-url", "origin"], cwd=mirror, ctx=ctx)
    rc2, requested = _git(["ls-remote", "--get-url", url], cwd=mirror.parent, ctx=ctx)
    if rc or rc2 or not stored or not _same_source(stored, requested):
        raise PrepError("PREP_PATH_CONFLICT", "仓库别名指向不同来源")
    # Retain no rewritten URL or auth material. A changed rewrite must not silently
    # relabel objects fetched from a different site.
    canonical = _github(stored) if URL_RE.fullmatch(stored) else ""
    fingerprint = hashlib.sha256((canonical or stored).encode()).hexdigest()
    previous = _marker(mirror, "ar-prep-source")
    if previous and previous != fingerprint:
        raise PrepError("PREP_PATH_CONFLICT", "镜像实际来源已变化")
    if bind and not previous:
        with (mirror / "ar-prep-source").open("x") as marker:
            marker.write(fingerprint)
    return "origin" if origin == url else url


orders = 0      # being prepared now: worker/mirror_fresh.py keeps out of their way


@contextmanager
def _an_order(ctx):
    global orders
    mine = bool(ctx and ctx.cache_scope)
    with _locks_guard:
        orders += mine
    try:
        yield
    finally:
        with _locks_guard:
            orders -= mine


def ensure_mirror(work_root: Path, repo: str, base: str = "", ctx: Optional[Ctx] = None) -> tuple[Path, str]:
    """This machine's mirror of `repo` (a bare repository that only ever fetches). -> (mirror dir, its URL).
    Made the first time the repository is asked for; it holds what tasks have needed so far: each task
    fetches the one ref it starts from (see checkout), so a repository with thousands of branches costs
    the history of the branches actually used, not all of them."""
    urls = clone_urls(repo, base)
    for u in urls:
        if ("?" in u or "#" in u or _redact(u) != u or re.match(r"ssh://[^/]*:[^/]*@", u)
                or re.match(r"(?:git|file)://[^/]*@", u)
                or u.startswith("-") or "\0" in u):
            raise PrepError("BAD_REPO", "仓库地址不能带凭据或查询参数")
    primary = _primary(work_root, repo, base)
    scope = ctx.cache_scope if ctx else ""
    if ctx:
        ctx.say("镜像缓存")
    if primary.parent.is_symlink():
        raise PrepError("PREP_PATH_CONFLICT", "镜像缓存目录是链接")
    try:
        primary.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise path_error("镜像缓存", exc) from None
    with _an_order(ctx), _locked(primary, ctx), ExitStack() as locks:
        found = _existing_path(primary, repo, urls)
        # new tasks use the normalized cache only. An old spelling no checkout borrows is renamed into
        # place (nothing downloaded again); one still borrowed stays for those checkouts and the normalized cache
        # is made beside it (cleanup.dedupe_mirrors deletes the old one once nothing borrows it).
        if found != primary:
            _adopt(work_root, found, primary, ctx)
            found = primary
        mirror, origin = cached_mirror(found, urls)
        if mirror != primary:
            locks.enter_context(_locked(mirror, ctx))
            mirror, origin = cached_mirror(mirror, urls)
        if scope:
            # The first project can use the machine's verified prewarm in place. Other projects
            # and trust levels never borrow it (including unpublished retry objects).
            scoped = _scope_path(primary, scope)
            if os.path.lexists(scoped) or (origin and not _can_bind(mirror, scope, ctx)):
                locks.enter_context(_locked(scoped, ctx))
                mirror, origin = cached_mirror(scoped, urls)
        if origin:
            _check_source(mirror, origin, ctx, bind=True)
            if scope:
                previous = _scope(mirror)
                if not previous:
                    with (mirror / "ar-prep-scope").open("x") as marker:
                        marker.write(scope)
                elif scope != previous:
                    raise PrepError("PREP_PATH_CONFLICT", "镜像权限域不匹配")
            from worker import mirror_history
            mirror_history.schedule(mirror, origin)
            mark_used(mirror)
            return mirror, origin
        last = ""
        for url in urls:                                 # the first address that answers
            caps = set()
            with _timed(ctx, "查询远端"):
                rc, last = _git(["ls-remote", "--symref", url, "HEAD"], timeout=120, ctx=ctx,
                                stage="连接仓库", capabilities=caps)
            if rc == 0:
                advertisement = last
                if ctx:
                    ctx.say("建立镜像")
                with _private_stage(mirror.parent, ".init-") as (staging, fd):
                    tmp = staging / "bare"
                    rc, last = _git(["init", "--quiet", "--template=", "--bare", str(tmp)])
                    if rc == 0:
                        # URL only. A wildcard fetch refspec would bring every branch into the cache.
                        rc, last = _git(["config", "remote.origin.url", url], cwd=tmp)
                    if rc == 0:
                        _check_source(tmp, url, ctx, bind=True)
                        if scope:
                            (tmp / "ar-prep-scope").write_text(scope)
                        mark_used(tmp)
                        if not os.path.samestat(os.fstat(fd), staging.lstat()) or mirror.exists() or mirror.is_symlink():
                            raise PrepError("PREP_PATH_CONFLICT", "镜像发布路径已占用")
                        _publish(tmp, mirror)
                        if ctx and (stamp := prep_cache.generation(mirror)):
                            ctx.new_mirror = (mirror, url, stamp, advertisement, caps)
                        return mirror, url
                    _check_disk_error(last)   # a second remote cannot fix a local init/config failure
        raise _auth_or("REPO_CLONE_FAILED", last, repo if SLUG_RE.match(repo) else "")


def _adopt(work_root: Path, old: Path, primary: Path, ctx: Optional[Ctx]) -> bool:
    """Rename an old spelling of this repository's cache to its normalized name (both locks held). False: it stays
    where it is (borrowed by a checkout, open in a process, locked or not a plain cache)."""
    from worker import cleanup, clean_policy
    try:
        if os.path.lexists(primary) or not _bare_cache(old) or old.parent != primary.parent:
            return False
        with _locked(old, ctx):
            objects = old / "objects"
            used = cleanup.mirror_users(work_root)
            if (os.path.normpath(objects) in used or str(objects.resolve()) in used or clean_policy.opened(old)
                    or any(old.glob("*.lock")) or (old / "gc.pid").exists() or os.path.lexists(primary)):
                return False
            os.rename(old, primary)
            mark_used(primary)
            return True
    except (OSError, PrepError, subprocess.SubprocessError):
        return False


def borrowed_cache(work_root: Path, dest: Path, url: str) -> Optional[Path]:
    """The machine cache an existing checkout borrows objects from, when it is a worker cache of the same source
    (an old spelling kept for that checkout after an earlier change). None otherwise."""
    try:
        alt = dest / ".git/objects/info/alternates"
        if alt.is_symlink() or not alt.is_file():
            return None
        lines = alt.read_text().splitlines()
        if len(lines) != 1:
            return None
        mirror = Path(lines[0]).parent
        if (mirror.parent != (work_root / MIRRORS).resolve() and mirror.parent != work_root / MIRRORS) \
                or not _bare_cache(mirror):
            return None
        origin = _origin(mirror)
        return mirror if origin and _same_source(origin, _redact(url)) or origin == url else None
    except (OSError, UnicodeDecodeError):
        return None


def _depth(mirror: Path) -> list[str]:
    """Never deepen an old cache on the dispatch path or truncate a complete cache."""
    if (mirror / "shallow").exists():
        return [f"--depth={max(1, GIT_DEPTH)}"]
    if GIT_DEPTH <= 0:
        return []
    rc, refs = _git(["for-each-ref", "--count=1", "--format=%(refname)"], cwd=mirror)
    if rc:
        raise PrepError("REPO_FETCH_FAILED", "无法核实镜像历史")
    return [] if refs else [f"--depth={GIT_DEPTH}"]


def _filter(mirror, remote, capabilities, ctx):
    if "filter" in capabilities:
        return ["--filter=blob:none"]
    # Small local fixtures and legacy file servers may not advertise filtering. Never let
    # Git silently ignore a filter on the network. Bound even the local fallback.
    rc, url = _git(["ls-remote", "--get-url", remote], cwd=mirror, ctx=ctx)
    path = unquote(url[7:]) if url.startswith("file:///") else url
    if not rc and path.startswith("/") and Path(path).is_dir():
        rc, out = _git(["count-objects", "-v"], cwd=Path(path), ctx=ctx)
        sizes = dict(re.findall(r"^(size|size-pack): (\d+)$", out, re.M))
        if (not rc and "alternate:" not in out and len(sizes) == 2
                and sum(map(int, sizes.values())) <= 8192):
            if ctx:
                ctx.say("本地小仓库不支持过滤，限 8 MiB 对象库，仍稀疏检出")
            return []
    raise PrepError("REPO_FILTER_UNSUPPORTED", "仓库不支持按需取对象，已停止备料")


def _resolve(mirror, value, ctx):
    rc, sha = _git(["rev-parse", "--verify", "--quiet", value], cwd=mirror, ctx=ctx)
    if rc == 1:
        return None
    if rc or not re.fullmatch("[0-9a-f]{40}", sha):
        raise PrepError("REPO_FETCH_FAILED", "无法核实镜像引用")
    return sha


def _git_detail(out, repo) -> str:
    """What Git said, on one line of at most 300 characters, without credentials or the user's directory."""
    text = re.sub(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@", r"\1***@", out or "")
    text = re.sub(r"(?i)\b(authorization\s*[:=]\s*)(?:(?:basic|bearer|token)\s+)?[^\s'\"]+", r"\1***", text)
    text = re.sub(r"(?i)([\w-]*(?:token|passwd|password|secret)[\w-]*\s*[:=]\s*)[^\s'\"&]+", r"\1***", text)
    text = tool_preview.redact_text(text)
    text = re.sub(r"(?m)^(fatal|error): update_ref failed for ref '[^']*': ", r"\1: ", text)     # the message names it
    for path, short in ((os.path.realpath(repo), "镜像目录" if Path(repo).parent.name == MIRRORS else "仓库目录"),
                        (os.path.realpath(Path.home()), "~"), (str(Path.home()), "~")):
        if len(path) > 1:
            text = re.sub(re.escape(path) + r"(?=[/'\"\s:]|$)", lambda _: short, text)
    text = re.sub(r"/(?:Users|home)/[^/\s'\":]+|/root(?=[/\s'\":]|$)", "~", text)
    return " ".join(text.split())[:300]


def _ref_error(what, name, rc, out, repo, note="") -> str:
    return (f"{what}（目标引用 {name}，git 退出码 {rc}）" + (f"。{note}" if note else "")
            + f"。git：{_git_detail(out, repo) or '没有输出'}")


def _lock_in_use(path: str) -> str:
    """Why this lock file may be open in a process, "" when it certainly is not. Asked before we open it ourselves."""
    try:
        if sys.platform == "darwin":
            p = subprocess.run(["/usr/sbin/lsof", "-nP", "-Fp", "--", path], capture_output=True, timeout=30,
                               stdin=subprocess.DEVNULL)
            if p.returncode == 0:
                return "有进程正在使用"
            return "" if p.returncode == 1 and not p.stdout and not p.stderr else "查不出是否有进程占用"
        for proc in os.listdir("/proc"):
            if not proc.isdigit():
                continue
            try:
                for fd in os.listdir(f"/proc/{proc}/fd"):
                    try:
                        if os.readlink(f"/proc/{proc}/fd/{fd}") == path:
                            return "有进程正在使用"
                    except OSError:
                        pass
            except OSError:
                pass        # ended, or another user's: the kernel answers for all of them (_lock_leased)
        return ""
    except (OSError, subprocess.SubprocessError):
        return "查不出是否有进程占用"


def _lock_leased(fd) -> str:
    """Linux: a write lease is granted only on a file nobody else has open, in whichever user's process."""
    if sys.platform == "darwin":
        return ""
    try:
        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)      # ignored by default; SIGIO would end the worker
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
        return ""
    except BlockingIOError:
        return "有进程正在使用"
    except (OSError, AttributeError):
        return "查不出是否有进程占用"


def _drop_stale_lock(mirror: Path, found: str) -> str:
    """Remove the one ref lock Git names, when a Git command that was killed must have left it: "" when it is gone, else
    why it stays. Only while this thread holds the mirror's lock, so no other preparation is writing here."""
    if str(mirror) not in getattr(_mine, "mirrors", ()):
        return "没有持有镜像互斥锁"
    try:
        own = Path(settings.get("AGENT_RUNTIME_WORK_ROOT")).expanduser() / MIRRORS
        base = os.path.realpath(mirror)
        path = os.path.normpath(os.path.join(base, found))
        parts = Path(os.path.relpath(path, base)).parts
        if (mirror.is_symlink() or not os.path.samefile(mirror.parent, own) or ".." in Path(found).parts
                or not path.startswith(base + os.sep) or not (parts[0] == "refs" or parts == ("HEAD.lock",))):
            return "锁不在本工位的镜像目录内"
        with ExitStack() as stack:
            fd = directory_fd(Path(base))
            stack.callback(os.close, fd)
            for name in parts[:-1]:         # no link on the way may lead out of the mirror
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                stack.callback(os.close, fd)

            def look():
                return os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)

            def same(a, b):
                return os.path.samestat(a, b) and (a.st_size, a.st_mtime_ns, a.st_ctime_ns) == (
                    b.st_size, b.st_mtime_ns, b.st_ctime_ns)
            st = look()
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
                return "锁不是本工位的普通文件"
            if time.time() - max(st.st_mtime, st.st_ctime) <= LOCK_IDLE_S:
                return f"锁在最近 {LOCK_IDLE_S // 60} 分钟内有变动"
            if why := _lock_in_use(path):
                return why
            lock = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            try:
                if not same(st, os.fstat(lock)):
                    return "检查期间锁有变化"
                if why := _lock_leased(lock):
                    return why
            finally:
                os.close(lock)
            if not same(st, look()):
                return "检查期间锁有变化"
            os.unlink(parts[-1], dir_fd=fd)
            return ""
    except FileNotFoundError:
        return "检查期间锁有变化"
    except (OSError, ValueError) as exc:
        return f"无法检查锁（{type(exc).__name__}）"


def _write_ref(mirror, args, name, what, ctx):
    """One ref of a mirror. A lock left by a Git command that was killed is removed, and the write tried once more."""
    rc, out = _git(args, cwd=mirror, ctx=ctx)
    note = ""
    if rc and (found := LOCK_EXISTS.search(out)):
        why = _drop_stale_lock(mirror, found[1])
        if why:
            note = f"引用锁已存在，没有清理：{why}"
        else:
            note = "已清理残留的引用锁并重试一次，仍然失败"
            rc, out = _git(args, cwd=mirror, ctx=ctx)
    if rc:
        raise PrepError("REPO_FETCH_FAILED", _ref_error(what, name, rc, out, mirror, note))


def _update(mirror, name, sha, ctx):
    _write_ref(mirror, ["update-ref", name, sha], name, "无法记录已核实的基线", ctx)


def has_checkpoint(mirror, sha, ctx):
    """A holder must already have this object. A promisor must never go looking for it."""
    with _locked(mirror, ctx):
        return _resolve(mirror, sha + "^{commit}", ctx) == sha


def _expand_sha(mirror, remote, ref, caps, ctx) -> str:
    """The full number of a short commit number. Git cannot fetch a short one and a cache hit does not prove uniqueness, so
    every branch's and tag's commits (no trees, no files) go into a private repository that is dropped again."""
    rc, url = _git(["ls-remote", "--get-url", remote], cwd=mirror, ctx=ctx)
    if rc or not url:
        raise PrepError("REPO_FETCH_FAILED", "无法核实仓库地址")
    only = ["--filter=tree:0"] if _filter(mirror, remote, caps, ctx) else []
    with _private_stage(mirror.parent, ".init-") as (stage, _):
        tmp = stage / "commits"
        rc, out = _git(["init", "--quiet", "--template=", "--bare", str(tmp)], ctx=ctx)
        if not rc:
            rc, out = _git(["fetch", "--progress", "--no-tags", "--no-recurse-submodules", *only, url,
                            "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"],
                           cwd=tmp, timeout=GIT_TIMEOUT, ctx=ctx, stage="查找提交号")
        if rc:
            raise _auth_or("REPO_FETCH_FAILED", out)
        rc, out = _git(["rev-list", "--all"], cwd=tmp, ctx=ctx)
        if rc:
            raise PrepError("REPO_FETCH_FAILED", "无法读取提交记录")
    hits = {line for line in out.splitlines() if line.startswith(ref.lower())}
    if len(hits) == 1:
        return hits.pop()
    raise PrepError("BASE_REF_NOT_FOUND", (f"提交号 {ref} 有歧义，对应 {len(hits)} 个提交" if hits else
                                           f"找不到这个代码版本 {ref}") + "，请填分支名或 40 位完整提交号")


def _one_trip(mirror, remote, ref, raw, names, ctx):
    """Ask the remote and download what is new over one connection: Git asks for the branch's tip itself before it
    fetches, with the same credentials. Only for a branch (or commit number) in a mirror already in use.
    -> (branch or None, its tip here until now or None, the tip there). None: any doubt or failure at all. The caller then asks
    the ordinary questions, and it is their answer, or their error, that counts."""
    # Git notes this down when it is first told to filter, which happens only after the remote has offered that.
    promisor = f"remote.{remote}.promisor"
    if _git(["config", "--local", "--no-includes", "--bool", promisor], cwd=mirror, ctx=ctx) != (0, "true"):
        return None
    full = old = None
    if raw:         # Git asks nobody for a commit it has: that would pass for a permission
        if _resolve(mirror, ref + "^{commit}", ctx):
            return None
    else:
        if ref:
            full = names[0] if names else ""
        else:           # HEAD says where to start; the name it had here last time must still be the same commit
            full = _git(["symbolic-ref", "--quiet", "HEAD"], cwd=mirror, ctx=ctx)[1]
        if not full.startswith("refs/heads/") or not REF_RE.fullmatch(full) or ".." in full:
            return None
        old = _resolve(mirror, full, ctx)
        if not old and (not ref or SHORT_SHA.fullmatch(ref)):
            return None         # a name new here is most likely a branch; if not, this fails and the other way is asked
    asked = [ref] if raw else [full] if ref else ["HEAD", full]
    with _timed(ctx, "拉取基线"):
        rc, out = _git(["fetch", "--progress", "--no-tags", "--no-recurse-submodules", "--filter=blob:none",
                        *_depth(mirror), remote, *asked], cwd=mirror, timeout=120, ctx=ctx, stage="拉取代码")
    if "filtering not recognized" in out:
        _git(["config", "--unset-all", promisor], cwd=mirror, ctx=ctx)
    if rc:
        return None
    rows = [line.split("\t") for line in (mirror / "FETCH_HEAD").read_text(errors="replace").splitlines()]
    tips = {row[0] for row in rows}
    if len(rows) != len(asked) or len(tips) != 1 or not re.fullmatch("[0-9a-f]{40}", want := tips.pop()):
        return None
    if (raw and want != ref) or _resolve(mirror, want + "^{commit}", ctx) != want:
        return None
    return full, old, want


def _fetch_locked(mirror, url, base_ref, ctx, branch_only, *, strict_filter=False, local_ok=False, direct=False):
    """Resolve and authorize *inside* the interprocess lock, even on a hit. local_ok: a full commit number this
    scoped mirror already holds needs no question to the remote (files it lacks are still fetched, with the
    machine's access). direct: one connection for question and download where that is possible."""
    ref = (base_ref or "").strip()
    if ref and (not REF_RE.fullmatch(ref) or ".." in ref):
        raise PrepError("BAD_BASE_REF", "base_ref: a branch, tag or commit")
    if ctx:
        ctx.timing.seconds.setdefault("拉取基线", 0.0)
        ctx.upstream = None
    raw = bool(not branch_only and re.fullmatch("[0-9a-f]{40}", ref))
    if raw and not url and not _origin(mirror):  # standalone local checkpoint, no managed remote
        if _resolve(mirror, ref + "^{commit}", ctx) == ref:
            return ref, None
        raise PrepError("BASE_REF_NOT_FOUND", "本地检查点不可用")
    remote = _check_source(mirror, url, ctx) if url else "origin"
    if local_ok and raw and _resolve(mirror, ref + "^{commit}", ctx) == ref:
        _update(mirror, "refs/runtime/base/" + ref, ref, ctx)
        mark_used(mirror)
        return ref, remote
    names = []
    if ref and not raw:
        if ref.startswith(("refs/heads/", "refs/tags/")):
            names = [ref] if not branch_only or ref.startswith("refs/heads/") else []
        else:
            names = ["refs/heads/" + ref] + ([] if branch_only else ["refs/tags/" + ref])
    # ensure_mirror already queried HEAD for this task. Only reuse that
    # advertisement when the very next operation needs exactly that query
    # and must still fetch/verify the tip. Never reuse a warm authorization.
    initial = ctx.new_mirror if ctx else None
    if ctx:
        ctx.new_mirror = None
    fresh = bool(initial and (raw or not ref) and initial[:3] == (mirror, url, prep_cache.generation(mirror)))
    trip = None
    if direct and url and ctx and not fresh and not branch_only:
        try:
            trip = _one_trip(mirror, remote, ref, raw, names, ctx)
        except (PrepError, OSError):
            ctx.check()
    if trip:
        full, old, want = trip
        ctx.upstream = want  # _one_trip checked the actual FETCH_HEAD, including for a missing raw SHA
        if full and old != want:
            if old:
                _update(mirror, "refs/runtime/base/" + old, old, ctx)
            _update(mirror, full, want, ctx)
            if _resolve(mirror, full, ctx) != want:
                raise PrepError("REPO_FETCH_FAILED", "拉取期间远端基线已变化")
        return _based(mirror, ref, raw, full, want, ctx), remote
    if fresh:
        out, caps = initial[3:]
    else:
        caps = set()
        with _timed(ctx, "查询远端"):
            rc, out = _git(["ls-remote", "--symref", remote, "HEAD", *names], cwd=mirror, timeout=120,
                           ctx=ctx, stage="连接仓库", capabilities=caps)
        if rc:
            raise _auth_or("REPO_FETCH_FAILED", out)
    advertised = {name: oid for oid, name in re.findall(r"^([0-9a-f]{40})\t(\S+)$", out, re.M)}
    if not ref:
        default = re.search(r"^ref: (refs/heads/\S+)\tHEAD$", out, re.M)
        if default and REF_RE.fullmatch(default[1]) and ".." not in default[1] and "HEAD" in advertised:
            names = [default[1]]
            advertised[names[0]] = advertised["HEAD"]
    full = next((n for n in names if n in advertised), None)
    if not raw and not full and not branch_only and SHORT_SHA.fullmatch(ref):
        with _timed(ctx, "展开短提交号"):
            ref, raw = _expand_sha(mirror, remote, ref, caps, ctx), True
    if (raw and "HEAD" not in advertised) or (not raw and not full):
        raise PrepError("BASE_REF_NOT_FOUND", f"base_ref {ref or '(default branch)'} is not in the repository")
    want = ref if raw else advertised[full]
    # A lookup of HEAD authorizes the source, not an arbitrary cached retry SHA.
    confirmed = want in advertised.values()
    old = _resolve(mirror, full, ctx) if full and not fresh else None
    sha = None
    if old == want or (raw and not fresh and (mirror / "refs/runtime/base" / want).is_file()):
        # A ref alone is no proof the pack survived. A normal fetch may
        # negotiate the missing commit as a have or fail on a dangling ref.
        try:
            sha = _resolve(mirror, want + "^{commit}", ctx)
        except PrepError as exc:
            if exc.code != "REPO_FETCH_FAILED" or not url or "filter" not in caps:
                raise
        if not sha and url and "filter" in caps:
            from worker import mirror_history
            mirror_history.repair(mirror, url, want, ctx)
    else:
        # Keep a previous tip reachable for older shallow checkouts, including after force updates.
        if old:
            _update(mirror, "refs/runtime/base/" + old, old, ctx)
        sha = None if fresh else _resolve(mirror, want + "^{commit}", ctx)
        if not sha:
            if strict_filter and "filter" not in caps:
                raise PrepError("REPO_FILTER_UNSUPPORTED", "指定范围检出需要仓库支持对象过滤")
            # Do not advance the named ref until we have checked the fetched object.
            with _timed(ctx, "拉取基线"):
                rc, out = _git(["fetch", "--progress", "--no-tags", "--no-recurse-submodules",
                                *_filter(mirror, remote, caps, ctx), *_depth(mirror), remote, ref if raw else full],
                               cwd=mirror, timeout=GIT_TIMEOUT, ctx=ctx, stage="拉取代码")
            if rc:
                raise _auth_or("BASE_REF_NOT_FOUND" if raw else "REPO_FETCH_FAILED", out)
            if _resolve(mirror, "FETCH_HEAD", ctx) != want:
                raise PrepError("REPO_FETCH_FAILED", "拉取期间远端基线已变化")
            confirmed = True
        if full:
            _update(mirror, full, want, ctx)
            if _resolve(mirror, full, ctx) != want:
                raise PrepError("REPO_FETCH_FAILED", "拉取期间远端基线已变化")
    sha = sha or _resolve(mirror, want + "^{commit}", ctx)
    if not sha or (raw and sha != want):
        raise PrepError("BASE_REF_NOT_FOUND", "基线不是有效提交")
    if ctx and url and confirmed and sha == want:
        ctx.upstream = sha
    return _based(mirror, ref, raw, full, sha, ctx), remote


def _based(mirror, ref, raw, full, sha, ctx):
    if raw:
        _update(mirror, "refs/runtime/base/" + sha, sha, ctx)
    if not ref:
        _write_ref(mirror, ["symbolic-ref", "HEAD", full], f"HEAD 到 {full}", "无法记录默认分支", ctx)
    if ctx and not raw and full.startswith("refs/heads/"):
        ctx.branch = full
    mark_used(mirror)
    return sha


def fetch_ref(mirror: Path, base_ref: Optional[str], ctx: Optional[Ctx] = None, *, branch_only=False) -> str:
    """Refresh a baseline in the machine cache without materializing a task checkout."""
    with _locked(mirror, ctx):
        sha, _ = _fetch_locked(mirror, None, base_ref, ctx, branch_only)
        return sha


def borrow_objects(mirror: Path, dest: Path) -> None:
    info = dest / ".git/objects/info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "alternates").write_text(str((mirror / "objects").resolve()) + "\n")


def requested_paths(task: dict, order: str) -> tuple[str, ...]:
    """Old servers send only the prompt. Accept a reserved first line, never infer from prose."""
    try:
        return checkout_spec.additions(task.get("checkout_paths"), order)
    except ValueError as exc:
        raise PrepError("BAD_CHECKOUT_PATHS", str(exc)) from None


def validate_paths(value, *, only=False) -> tuple[str, ...]:
    try:
        return checkout_spec.paths(value, only=only)
    except ValueError as exc:
        raise PrepError("BAD_CHECKOUT_ONLY" if only else "BAD_CHECKOUT_PATHS", str(exc)) from None


# Versioned by the receipt's sparse rules and metadata. Never include arbitrary root data files.
ROOT_FILES = (".gitattributes", ".gitignore", "AGENTS.md", "TASK-RULES.md", "README.md",
              ".python-version", "pyproject.toml", "requirements.txt", "requirements-dev.txt",
              "pytest.ini", "setup.cfg", "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock")


def _named(names):
    """The first few names for a refusal: whoever sent the order corrects it at once."""
    names = sorted(names)
    return "、".join(names[:3]) + (f" 等 {len(names)} 处" if len(names) > 3 else "")


def _matches(name, requested, evidence):
    return [p for p in requested if (name == p or name.startswith(p + "/"))
            and (not evidence or "evidence" in p.split("/"))]


def _selection(repo, sha, paths, ctx, *, full=False, only=(), listing=None):
    """Read trees only. Excluded blobs must never be opened just to learn their names or sizes.
    listing: what Git would answer, when a spare checkout has it already."""
    if full and only:
        raise PrepError("BAD_CHECKOUT_ONLY", "指定范围与全量恢复冲突")
    requested = set(paths) | set(only)
    rc = 0
    if listing is None:
        rc, listing = _git(["ls-tree", "-rz", "--full-tree", sha], cwd=repo, ctx=ctx)
    if rc or (listing and not listing.endswith("\0")):
        raise PrepError("REPO_CHECKOUT_FAILED", "无法读取基线文件清单")
    wanted = {}
    found, links = set(), []
    for row in listing.split("\0")[:-1]:
        meta, _, name = row.partition("\t")
        if not name or not re.fullmatch(r"[0-7]{6} (?:blob|commit) [0-9a-f]{40}", meta):
            raise PrepError("REPO_CHECKOUT_FAILED", "基线文件清单无效")
        mode, kind, oid = meta.split()
        evidence = "evidence" in name and "evidence" in name.split("/")[:-1]
        matches = _matches(name, requested, evidence) if requested else ()
        root = bool(only) and name in ROOT_FILES
        if (matches or root) and (kind != "blob" or mode == "120000"):
            links.append(name)
            continue
        found.update(matches)
        if kind == "blob" and (full or (not only and not evidence) or root or matches):
            wanted[name] = oid
    if links:
        raise PrepError("BAD_CHECKOUT_PATHS", f"检出范围包含链接或子模块：{_named(links)}")
    if found != requested:
        raise PrepError("CHECKOUT_PATH_MISSING", f"起点提交中没有这些路径：{_named(requested - found)}")
    return wanted


def verify_paths(repo, sha, paths, ctx, only=()):
    """On resume inspect only. Never reapply sparse rules, restore deletions or disturb the index."""
    if not paths and not only:
        return
    files = _selection(repo, sha, paths, ctx, only=only)
    deleted = set()
    if only:
        # Never reconfigure, refresh or reset an occupied session, even on a scope change.
        if _git(["config", "--bool", "core.sparseCheckout"], cwd=repo, ctx=ctx) == (0, "false"):
            return      # its executor needed all of it (git sparse-checkout disable)
        rc, listed = _git(["sparse-checkout", "list"], cwd=repo, ctx=ctx)
        rules = sparse_rules(paths, only)
        if rc or listed.split("\n")[:len(rules)] != rules:     # more than asked (git sparse-checkout add) is fine
            raise PrepError("CHECKOUT_SCOPE_MISMATCH", "原工作副本范围不符，已保留本地修改")
        files, deleted = _verify_index(repo, files, ctx, resume=(*only, *paths), sha=sha)
    for name in files:
        if only or any(name == p or name.startswith(p + "/") for p in paths):
            if not _resume_file(repo, name, name in deleted):
                raise PrepError("CHECKOUT_PATH_MISSING", "原工作副本缺少指定文件，已保留本地修改")


def _resume_file(repo, name, deleted):
    """Allow only a Git-reported absence. A link, even a dangling ancestor, is never a deletion."""
    path = repo
    parts = name.split("/")
    for i, part in enumerate(parts):
        if part in ("", ".", ".."):
            return False
        path = path / part
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return deleted
        except OSError:
            return False
        if not (stat.S_ISREG(mode) if i == len(parts) - 1 else stat.S_ISDIR(mode)):
            return False
    return True


def sparse_rules(paths, only=()):
    if only:
        # A literal /dir selects its descendants by inheritance. /dir/** would
        # override the evidence exclusion. Root allowlist entries must be files.
        rules = [*("/" + name for name in ROOT_FILES), "!/*/"]
        paths = tuple(dict.fromkeys((*only, *paths)))
        rules.extend("/" + p for p in paths if "evidence" not in p.split("/"))
        rules.append("!evidence/")
    else:
        rules = ["/*", "!evidence/"]
    for path in paths:
        if "evidence" in path.split("/"):
            rules.extend(("/" + path, "/" + path + "/**"))
    return rules


def _verify_index(repo, wanted, ctx, *, resume=(), sha="HEAD"):
    """Fresh checkouts must exactly match the selection. On resume also account for local changes."""
    error = PrepError("SPARSE_UNSUPPORTED", "无法确认稀疏检出范围")
    args = ["ls-files", "-v", "--stage", "--cached", "-z"]
    if resume:
        # A missing index would make every HEAD entry look like a staged deletion.
        try:
            st = (repo / ".git/index").lstat()
        except OSError:
            raise error from None
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or os.path.lexists(repo / ".git/index.lock"):
            raise error
        args.append("--deleted")
    rc, index = _git(args, cwd=repo, ctx=ctx)
    if rc or (index and not index.endswith("\0")):
        raise error
    present, deleted = set(), set()
    for row in index.split("\0")[:-1]:
        meta, _, name = row.partition("\t")
        entry = re.fullmatch(r"([HSR]) ([0-7]{6}) [0-9a-f]{40} 0", meta)
        if not name or not entry:
            raise error
        flag, mode = entry.groups()
        if flag == "S":
            if name in wanted:
                raise error
            continue
        if mode not in ("100644", "100755"):
            raise error
        # --cached --deleted emits H plus R for a tracked but locally removed file.
        (deleted if flag == "R" else present).add(name)
    if not resume:
        if deleted or present != wanted.keys():
            raise error
        return
    extra = present - wanted.keys()
    if not deleted <= present or any(name not in ROOT_FILES and
            not _matches(name, resume, "evidence" in name.split("/")[:-1]) for name in extra):
        raise error
    missing = wanted.keys() - present
    if missing:
        # Treat a rename as delete + add. No similarity scan, blob reads or index refresh.
        rc, staged = _git(["diff-index", "--cached", "--no-renames", "--diff-filter=D",
                           "--name-only", "-z", sha, "--"], cwd=repo, ctx=ctx)
        if rc or not staged.endswith("\0") or set(staged.split("\0")[:-1]) != missing:
            raise error
    return present | missing, deleted | missing


def checkout_metadata(repo, *, without_shallow=False):
    """Seal only immutable preparation inputs. HEAD's branch stays fixed, its target and index can advance."""
    h = hashlib.sha256()
    for name in ("HEAD", "config", "config.worktree", "info/sparse-checkout", "shallow", "objects/info/alternates"):
        if name == "shallow" and without_shallow:
            h.update(b"-")
            continue
        path = repo / ".git" / name
        try:
            st = path.lstat()
        except FileNotFoundError:
            h.update(b"-")
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 8 << 20:
            raise PrepError("PREP_PATH_CONFLICT", "工作副本元数据无效")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            if not os.path.samestat(st, os.fstat(f.fileno())):
                raise PrepError("PREP_PATH_CONFLICT", "工作副本元数据已变化")
            h.update(b"+" + hashlib.sha256(f.read()).digest())
    return h.hexdigest()


_layouts = OrderedDict()     # what Git wrote into an empty checkout, and has confirmed, by everything it depends on


def _init_tree(stage, paths, ctx, *, full=False, only=()):
    """An empty repository with the sparse rules. Four to eight Git processes the first time; the same files again for
    the next checkout with the same rules, by the same Git, on the same file system."""
    try:
        git, at = os.stat(shutil.which("git")), os.lstat(stage if stage.is_dir() else stage.parent)
        key = (git.st_dev, git.st_ino, git.st_mtime_ns, at.st_dev, full, tuple(only), tuple(paths))
    except (OSError, TypeError):
        key = None
    dot = stage / ".git"
    if ctx:
        ctx.check()
    with _locks_guard:
        layout = _layouts.get(key)
    if layout and not os.path.lexists(dot):
        stage.mkdir(mode=0o700, exist_ok=True)
        for name, mode, data in layout:
            if data is None:
                (dot / name).mkdir()
                (dot / name).chmod(mode)
            else:
                with (dot / name).open("xb") as f:
                    f.write(data)
                    os.fchmod(f.fileno(), mode)
        return
    _init_by_git(stage, paths, ctx, full=full, only=only)
    layout = []
    for path in [dot, *sorted(dot.rglob("*"))]:
        st = path.lstat()
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode) and st.st_size < 1 << 20):
            return
        layout.append((path.relative_to(dot), stat.S_IMODE(st.st_mode),
                       None if stat.S_ISDIR(st.st_mode) else path.read_bytes()))
    if key and len(layout) < 64:
        with _locks_guard:
            _layouts[key] = layout
            while len(_layouts) > 32:
                _layouts.popitem(last=False)


def _init_by_git(stage, paths, ctx, *, full=False, only=()):
    # No promisor during checkout. Only the worker may populate the shared cache.
    rc, out = _git(["init", "--quiet", "--template=", str(stage)], ctx=ctx)
    if rc:
        _check_disk_error(out)
        raise PrepError("REPO_CHECKOUT_FAILED", "无法初始化工作副本")
    (stage / ".git/info").mkdir(exist_ok=True)  # --template= does not create it
    if full:  # Only a verified pre-sparse session pin can request the historical full tree.
        return
    rules = sparse_rules(paths, only)
    # Init reads existing patterns, including on Git 2.34 where set --no-cone
    # would interpret the option as another pattern. Still verify Git's view.
    with (stage / ".git/info/sparse-checkout").open("x") as patterns:
        patterns.write("\n".join(rules) + "\n")
    if (_git(["sparse-checkout", "init", "--no-cone"], cwd=stage, ctx=ctx)[0]
            or _git(["config", "--bool", "core.sparseCheckout"], cwd=stage, ctx=ctx) != (0, "true")
            or _git(["sparse-checkout", "list"], cwd=stage, ctx=ctx) != (0, "\n".join(rules))):
        raise PrepError("SPARSE_UNSUPPORTED", "无法启用稀疏检出，已停止备料")


def _borrow_tree(mirror, stage):
    borrow_objects(mirror, stage)
    if (mirror / "shallow").exists():
        shutil.copyfile(mirror / "shallow", stage / ".git/shallow")


def _runtime_files(files):
    """Discover the self-check inputs from the same profile reader, without opening any blobs."""
    from worker import runtime

    selected = {}

    def read(name):
        if name in files:
            selected[name] = files[name]
            return b""  # profile branches on file presence, not on tool/version values

    if runtime.profile(read)["engine"]:
        # runtime.check_repo exports these two trees for engine preflight.
        selected.update((name, oid) for name, oid in files.items()
                        if name.startswith(("engine/sampleproject_engine/", "contracts/")))
    return selected


@contextmanager
def _object_list(ids):
    # Regular input avoids both ARG_MAX and a pipe writer blocking on Git's output.
    with tempfile.TemporaryFile() as stream:
        stream.writelines((oid + "\n").encode("ascii") for oid in ids)
        stream.seek(0)
        yield stream


@contextmanager
def _blob_reader(mirror, stage, ctx):
    """Read object IDs without ever consulting a promisor remote."""
    if stage is not None and stage != mirror:
        # _borrow_tree has already set up an isolated repository borrowing the
        # mirror. Its remote and promisor settings are added only in _populate.
        yield stage
        return

    # Prewarm and session restoration run against the partial mirror itself.
    # Older Git may try to fetch a missing blob even with GIT_NO_LAZY_FETCH,
    # then abort the entire batch because transports are disabled. Give Git a
    # separate config and let it follow the mirror's own alternates recursively.
    # Type checks by full oid never traverse parents, including at shallow tips.
    with tempfile.TemporaryDirectory(prefix="ar-blob-reader-") as tmp:
        reader = Path(tmp)
        if _git(["init", "--bare", "--quiet", "--template=", str(reader)], ctx=ctx)[0]:
            raise PrepError("REPO_CHECKOUT_FAILED", "无法初始化本地对象检查目录")
        info = reader / "objects/info"
        info.mkdir(exist_ok=True)
        (info / "alternates").write_text(str((mirror / "objects").resolve()) + "\n")
        yield reader


def _missing_blobs(mirror, start, wanted, ctx, *, stage=None):
    # rev-list --missing probes every excluded blob too. Check only selected IDs.
    # The type of an object is in its pack, not in the index: asking for it reads tens of thousands of scattered
    # places of the disk, one after another and under the mirror lock (17 s cold for 43,000 files). A task checkout
    # (its own stage; the caller has resolved `start` to a commit) opens every one of these objects right after,
    # as a blob, or fails: there only their presence is asked for. Without a checkout to follow, the type is checked.
    typed = stage is None or stage == mirror
    kinds = (" commit", " blob") if typed else ("", "")
    ids = sorted(set(wanted.values()))
    if ctx and ctx.timing.object_checks:
        ctx.timing.object_checks[-1]["checked_ids"] = len(ids)
    with _blob_reader(mirror, stage, ctx) as reader, _object_list([start, *ids]) as stream:
        rc, out = _git(["cat-file", "--buffer", "--batch-check=%(objectname)" + (" %(objecttype)" if typed else "")],
                       cwd=reader, ctx=ctx, stdin=stream)
    rows = out.splitlines()  # _git appends diagnostics after stdout
    if rc or len(rows) < len(ids) + 1 or rows[0] != start + kinds[0]:
        raise PrepError("REPO_CHECKOUT_FAILED", "无法核实基线对象")
    missing = []
    for oid, row in zip(ids, rows[1:]):
        if row == oid + " missing":
            missing.append(oid)
        elif row != oid + kinds[1]:
            raise PrepError("REPO_CHECKOUT_FAILED", "无法核实基线文件对象")
    return missing


READ_AHEAD_MAX = 512 << 20     # bytes asked for at most: a small machine's memory is not for this alone
READ_AHEAD_S = 20
READ_AHEAD_STEP = 128 << 10    # Linux cuts one request to the device's read-ahead size, 128 KiB unless changed
READ_AHEAD_GAP = 128 << 10     # pieces closer than this are asked for as one


def _pack_pieces(idx: Path, wanted: set) -> list[tuple[int, int]]:
    """Where the wanted objects are in this pack: [(start, end)] sorted. Those found are taken out of `wanted`."""
    data = idx.read_bytes()
    if data[:8] != b"\xfftOc\0\0\0\2":
        return []
    count = int.from_bytes(data[1028:1032], "big")
    names, small, large = 1032, 1032 + 24 * count, 1032 + 28 * count
    hits = [i for i in range(count) if data[names + 20 * i:names + 20 * i + 20] in wanted]
    if not hits:
        return []
    offsets = array("I", data[small:large])
    if offsets.itemsize != 4:
        return []
    if sys.byteorder == "little":
        offsets.byteswap()

    def place(i):
        v = offsets[i]
        return v if v < 1 << 31 else int.from_bytes(data[large + 8 * (v - (1 << 31)):large + 8 * (v - (1 << 31)) + 8], "big")

    places = sorted(place(i) for i in range(count))
    places.append(idx.with_suffix(".pack").stat().st_size - 20)
    pieces = []
    for start in sorted(place(i) for i in hits):
        end = places[bisect_right(places, start)]
        if pieces and start - pieces[-1][1] <= READ_AHEAD_GAP:
            pieces[-1] = (pieces[-1][0], end)
        else:
            pieces.append((start, end))
    wanted.difference_update(data[names + 20 * i:names + 20 * i + 20] for i in hits)
    return pieces


def _read_ahead(mirror: Path, wanted: dict, ctx) -> None:
    """Ask the kernel to load what the object check and the checkout are about to read, in the order it has on the disk.

    The files of one baseline are scattered over all packs of the mirror (2026-12-24: 43,000 files in 184 packs). Git
    reads them in name order, one place after another, and a busy disk seeks for each. Only a hint: nothing is trusted
    or skipped because of it, and any failure here is ignored; the check and the checkout then read as before."""
    if len(wanted) < 200 or not hasattr(os, "posix_fadvise") or not hasattr(os, "POSIX_FADV_WILLNEED"):
        return
    try:
        until, budget = time.monotonic() + READ_AHEAD_S, READ_AHEAD_MAX
        left = {bytes.fromhex(oid) for oid in wanted.values()}
        packs = sorted((mirror / "objects/pack").glob("pack-*.idx"), key=lambda p: p.stat().st_mtime, reverse=True)
        for idx in packs:              # newest first, as Git looks for an object
            if not left:
                return
            pieces = _pack_pieces(idx, left)
            if not pieces:
                continue
            fd = os.open(idx.with_suffix(".pack"), os.O_RDONLY | os.O_CLOEXEC)
            try:
                for start, end in pieces:
                    budget -= end - start
                    if budget < 0 or time.monotonic() > until:
                        return
                    for at in range(start, end, READ_AHEAD_STEP):
                        os.posix_fadvise(fd, at, min(READ_AHEAD_STEP, end - at), os.POSIX_FADV_WILLNEED)
            finally:
                os.close(fd)
            if ctx:
                ctx.check()
    except (OSError, ValueError, IndexError):
        pass


def _hydrate(mirror, remote, stage, start, paths, ctx, *, full=False, only=(), runtime_only=False, known=frozenset(),
             ahead=True, view=lambda start: None):
    """Under the mirror lock, fetch only missing selected blobs. Batch over stdin."""
    with _timed(ctx, "筛选文件"):
        viewed = view(start)
        listing, seen, wanted = viewed or (None, (), None)
        known = known or seen
        if wanted is None:
            wanted = _selection(stage, start, paths, ctx, full=full, only=only, listing=listing)
        if runtime_only:
            wanted = _runtime_files(wanted)
    if ahead and not viewed:       # with a spare hardly any file is read
        with _timed(ctx, "预读文件"):
            _read_ahead(mirror, wanted, ctx)
    with _timed(ctx, "核对对象"):
        # start has already been resolved as a commit. Compare object IDs, so moves,
        # copies and changes of the requested paths need no second tree traversal.
        check = {name: oid for name, oid in wanted.items() if oid not in known} if known else wanted
        missing = _check_objects(mirror, stage, start, check, ctx, len(wanted))
    _fetch_blobs(mirror, remote, missing, ctx)
    return wanted


def _check_objects(mirror, stage, start, files, ctx, selected):
    record = {"files": selected, "checked_ids": 0}
    if ctx:
        ctx.timing.object_checks.append(record)
    missing = _missing_blobs(mirror, start, files, ctx, stage=stage) if files or not selected else []
    record["missing"] = len(missing)
    return missing


TOGETHER_MIN = 64


def _fetch_half(mirror, remote, missing, ctx):
    """Two connections, half of the files each: the remote packs the files one by one, and that is most of the wait.
    -> what is still to be fetched, in the ordinary way and with its errors: nothing, or a half that failed."""
    halves, results = (missing[::2], missing[1::2]), [None, None]
    side = Ctx(ctx.left() or 0)

    def fetch(n, own):
        try:
            with _object_list(halves[n]) as stream:
                results[n] = _git(["fetch", "--progress", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                                   "--filter=blob:none", "--stdin", remote], cwd=mirror, timeout=GIT_TIMEOUT, ctx=own,
                                  stage="拉取所需文件", blobs=True, stdin=stream)[0]
        except Exception:
            results[n] = 1
    second = threading.Thread(target=fetch, args=(1, side), daemon=True, name="files")
    second.start()
    try:
        fetch(0, ctx)
    finally:
        second.join()
    ctx.check()
    return [oid for half, rc in zip(halves, results) if rc != 0 for oid in half]


def _fetch_blobs(mirror, remote, missing, ctx):
    if ctx:
        ctx.timing.seconds.setdefault("拉取文件", 0.0)
    batch = 16384
    if ctx and TOGETHER_MIN <= len(missing) <= batch:
        with _timed(ctx, "拉取文件"):
            missing = _fetch_half(mirror, remote, missing, ctx)
    for i in range(0, len(missing), batch):
        with _timed(ctx, "拉取文件"), _object_list(missing[i:i + batch]) as stream:
            rc, out = _git(["fetch", "--progress", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                            "--filter=blob:none", "--stdin", remote], cwd=mirror, timeout=GIT_TIMEOUT,
                           ctx=ctx, stage="拉取所需文件", blobs=True, stdin=stream)
            if rc:
                raise _auth_or("REPO_FETCH_FAILED", out)


def checkout(mirror: Path, url: str, dest: Path, base_ref: Optional[str], branch: str,
             ctx: Optional[Ctx] = None, *, branch_only=False, checkout_paths=None, checkout_only=None, full=False) -> dict:
    """Publish a private sparse checkout. Only upstream reads and shared object writes serialize."""
    if ctx:
        ctx.checkout_base = None
    if dest.exists() or dest.is_symlink():
        raise PrepError("PREP_PATH_CONFLICT", "工作副本路径已占用")
    paths = validate_paths(checkout_paths)
    only = validate_paths(checkout_only, only=True)
    if only and full:
        raise PrepError("BAD_CHECKOUT_ONLY", "指定范围与全量恢复冲突")
    ref = (base_ref or "").strip()
    try:
        if not dest.parent.exists():
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Restoration and checkout_only retain their independent, exhaustive checks.
        reuse = not (full or only or branch_only)
        from worker import spares
        with _an_order(ctx), spares.order(mirror, ctx, reuse) as spare, ExitStack() as stages:
            if spare:       # taken and compared beside what follows
                spare.begin(dest.parent, paths, ref, url)
            stage, fd = stages.enter_context(_private_stage(dest.parent, ".checkout-"))
            # Initialize the empty stage independently, before taking the shared lock.
            with _timed(ctx, "初始化副本"):
                _init_tree(stage, paths, ctx, full=full, only=only)
            with _locked(mirror, ctx):
                if not _bare_cache(mirror):
                    raise PrepError("PREP_PATH_CONFLICT", "无法核实镜像")
                scope = _scope(mirror)
                # A standalone local repository used by legacy callers has no shared cache domain.
                standalone = not scope and mirror.parent.name != MIRRORS and os.path.isabs(url)
                if ctx and ctx.cache_scope and not standalone and scope != ctx.cache_scope:
                    raise PrepError("PREP_PATH_CONFLICT", "镜像权限域不匹配")
                source = _marker(mirror, "ar-prep-source")
                known = prep_cache.previous(mirror, scope, source) if reuse else frozenset()
                before = prep_cache.generation(mirror)
                with _timed(ctx, "解析基线"), prep_cache.read_ahead(mirror):
                    start, remote = _fetch_locked(mirror, url, ref, ctx, branch_only, strict_filter=bool(only),
                                                  local_ok=bool(reuse and ctx and ctx.cache_scope), direct=reuse)
                checkout_base = None
                if ctx and ctx.cache_scope and scope and source and url:
                    pin = reuse and ctx.order_pin == ref == start and mirror.parent.name == MIRRORS
                    checkout_base = _checkout_base(mirror, scope, source, start, ctx.upstream,
                                                   pin_url=url if pin else None, ctx=ctx)
                if ctx:
                    ctx.say("创建工作副本")
                with _timed(ctx, "初始化副本"):
                    _borrow_tree(mirror, stage)
                try:
                    wanted = _hydrate(mirror, remote, stage, start, paths, ctx, full=full, only=only, known=known,
                                      **({"view": lambda sha: spare.view(sha, before)} if spare else {}))
                    if reuse:
                        prep_cache.grew(mirror, before, prep_cache.generation(mirror))
                except PrepError as exc:
                    if exc.code != "REPO_CHECKOUT_FAILED" or not source or not remote:
                        raise
                    from worker import mirror_history
                    mirror_history.repair(mirror, url, start, ctx)
                    wanted = _hydrate(mirror, remote, stage, start, paths, ctx, full=full, only=only)
                stamp = prep_cache.generation(mirror) if reuse else None
                if reuse and ctx and ctx.cache_scope and ctx.branch:
                    from worker import mirror_fresh
                    mirror_fresh.note(mirror, ctx.branch)
            taken = _from_spare(spare, mirror, url, stage, start, branch, ctx, wanted) if spare else None
            try:
                if taken:
                    stage, fd = taken
                else:
                    _materialize(mirror, url, stage, start, branch, ctx, wanted, only)
            except PrepError as exc:
                if exc.code not in ("REPO_CHECKOUT_FAILED", "CHECKOUT_PATH_MISSING") or not remote:
                    raise
                # Never reset a failed checkout or retry a moving branch by name. Use
                # another private, non-promisor stage and the exact original selection.
                with _locked(mirror, ctx):
                    prep_cache.forget(mirror)
                    if (not _bare_cache(mirror) or _scope(mirror) != scope
                            or _marker(mirror, "ar-prep-source") != source):
                        raise PrepError("PREP_PATH_CONFLICT", "补拉前镜像已变化") from None
                    remote = _check_source(mirror, url, ctx)
                    stage, fd = stages.enter_context(_private_stage(dest.parent, ".checkout-"))
                    with _timed(ctx, "初始化副本"):
                        _init_tree(stage, paths, ctx, full=full, only=only)
                        _borrow_tree(mirror, stage)
                    with _timed(ctx, "核对对象"):
                        missing = _check_objects(mirror, stage, start, wanted, ctx, len(wanted))
                    # A concurrent repair may have completed while we waited.
                    repaired = known and prep_cache.generation(mirror) != stamp
                    if (source and exc.code == "REPO_CHECKOUT_FAILED"
                            and re.search(r"corrupt|inflate|failed to unpack|unable to read|packfile", str(exc), re.I)):
                        # An intact index may still point into damaged compressed data.
                        from worker import mirror_history
                        mirror_history.repair(mirror, url, start, ctx, blobs=wanted.values())
                    elif missing:
                        _fetch_blobs(mirror, remote, missing, ctx)
                    elif not repaired and exc.code != "CHECKOUT_PATH_MISSING":
                        raise
                    stamp = prep_cache.generation(mirror) if reuse else None
                _materialize(mirror, url, stage, start, branch, ctx, wanted, only)
            if getattr(ctx, "trial", False):
                _trial_objects(stage, start, wanted, ctx)
            if branch_only:
                rc, status = _git(["status", "--porcelain", "--untracked-files=all"], cwd=stage)
                if rc or status.strip() or head(stage) != start:
                    raise PrepError("BAD_CHECKPOINT", "补救工作副本起点不符或存在本地修改")
            if not os.path.samestat(os.fstat(fd), stage.lstat()) or dest.exists() or dest.is_symlink():
                raise PrepError("PREP_PATH_CONFLICT", "工作副本发布路径已变化")
            if ctx and ctx.cache_scope and scope and source:
                ctx.checkout_receipt = dict(sparse=not full, paths=list(paths), source=source,
                                            metadata=checkout_metadata(stage))
                if only:
                    ctx.checkout_receipt["only"] = list(only)
                ctx.checkout_base = checkout_base
            _publish(stage, dest)
            if ctx:
                if ctx.pending_dest == dest:
                    # Pin the stage's inode, never reopen the published name.
                    ctx.pending_fd = os.dup(fd)
                ctx.resolved_base = (mirror, dest, ref, start)
            if reuse:
                prep_cache.remember(mirror, stamp, scope, source, start, wanted)
    except OSError as exc:
        raise path_error("工作副本", exc) from None
    return {"commit": start, "branch": branch, "base_ref": ref or None}


def _from_spare(spare, mirror, url, plain, start, branch, ctx, wanted):
    """The checkout from files written before the order came, with every check of a new one -> (stage, fd).
    None: not possible, the reason is recorded, `plain` is still empty and the ordinary way goes on."""
    from worker import spares
    try:
        with _timed(ctx, "检出代码"):
            ready = spare.finish(plain, start)
        _materialize(mirror, url, ready[0], start, branch, ctx, wanted, (), filled=True)
        spare.record()
        return ready
    except Exception as exc:    # whatever it is: a spare only saves time, it never fails an order
        spare.close()       # its room is given back first
        ctx.check()
        spare.record(str(exc) if isinstance(exc, spares.Unusable) else
                     f"用备用副本出错（{getattr(exc, 'code', type(exc).__name__)}）")
        return None


def _trial_objects(stage, start, wanted, ctx):
    """Give Git the selected tree without mounting the station's shared object database.

    Run only on the worker's unpublished checkout. Keep alternates for worker-side
    publication and recovery. The CLI cannot reach that path inside its sandbox.
    """
    def git(*args, stdin=None):
        rc, out = _git(list(args), cwd=stage, ctx=ctx, stdin=stdin)
        if rc:
            raise PrepError("REPO_CHECKOUT_FAILED", "无法准备独立的 Git 工作副本")
        return out

    trees = git("ls-tree", "-r", "-d", "-z", start)
    objects = {start, git("rev-parse", start + "^{tree}"), *wanted.values()}
    objects.update(row.split("\t", 1)[0].split()[-1] for row in trees.split("\0") if row)
    with _object_list(objects) as stream:
        git("pack-objects", "--window=0", "--threads=1", "-q", ".git/objects/pack/pack", stdin=stream)
    git("config", "user.name", "Trial")
    git("config", "user.email", "trial@example.invalid")


def _materialize(mirror, url, stage, start, branch, ctx, wanted, only, *, filled=False):
    with _timed(ctx, "检出代码"):
        _populate(mirror, url, stage, start, branch, ctx, **({"filled": True} if filled else {}))
    if only:
        _verify_index(stage, wanted, ctx)
    else:
        rc, index = _git(["ls-files", "-t", "-z"], cwd=stage, ctx=ctx)
        if rc or any(row.startswith("H ") and "evidence" in row and "evidence" in row[2:].split("/")[:-1]
                     and row[2:] not in wanted for row in index.split("\0")):
            raise PrepError("SPARSE_UNSUPPORTED", "无法确认稀疏检出范围")
    if not _all_there(stage, wanted):
        raise PrepError("CHECKOUT_PATH_MISSING", "稀疏工作副本缺少必要文件")


def _all_there(stage, names) -> bool:
    """Every name is in its directory. One look at each directory, not one for each of 46,000 files."""
    held = {}
    for name in names:
        at, _, last = name.rpartition("/")
        if at not in held:
            try:
                held[at] = frozenset(os.listdir(f"{stage}/{at}"))
            except OSError:
                return False
        if last not in held[at] and not os.path.lexists(f"{stage}/{name}"):     # macOS may spell it differently
            return False
    return True


def _attach(dest, start, branch, ctx):
    """What `git checkout -B` leaves in HEAD, the branch and their logs, where index and files are at start already."""
    ref = "refs/heads/" + branch
    name = "HEAD"
    rc, out = _git(["symbolic-ref", "--short", "HEAD"], cwd=dest, ctx=ctx)
    if not rc:
        old, name = out, ref
        rc, out = _git(["update-ref", "--create-reflog", "-m", f"branch: Created from {start}", ref, start, ""],
                       cwd=dest, ctx=ctx)
    if not rc:
        name = f"HEAD 到 {ref}"
        rc, out = _git(["symbolic-ref", "-m", f"checkout: moving from {old} to {branch}", "HEAD", ref], cwd=dest, ctx=ctx)
    return (1, _ref_error("无法创建工作分支", name, rc, out, dest)) if rc else (0, out)


def _add_origin(dest, url):
    url = _redact(url)
    if re.fullmatch(r"[A-Za-z0-9@:/._~+-]+", url):      # what Git writes, without replacing the file once more
        with (dest / ".git/config").open("a") as config:
            config.write(f'[remote "origin"]\n\turl = {url}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n')
    else:
        rc, out = _git(["remote", "add", "origin", url], cwd=dest)
        if rc:
            _check_disk_error(out)
            raise PrepError("REPO_CHECKOUT_FAILED", "无法记录工作副本来源")


def _populate(mirror, url, dest, start, branch, ctx, *, filled=False):
    # A machine-installed LFS smudge filter needs the original remote during checkout.
    if not filled:
        _add_origin(dest, url)
    rc, out = _attach(dest, start, branch, ctx) if filled else \
        _git(["checkout", "--progress", "-B", branch, start], cwd=dest, timeout=GIT_TIMEOUT,
             ctx=ctx, stage="检出代码", fresh=True)
    if rc != 0:
        if rc == 124:
            raise PrepError("PREP_TIMEOUT", "检出代码超时")
        _check_disk_error(out)
        raise PrepError("REPO_CHECKOUT_FAILED", _redact(out)[-600:])
    # Only the unpublished --template= stage, with global and system config
    # disabled. Install fixed defaults in one write, after checkout so that Git
    # cannot lazy-fetch. Leave all user-provided quoting to git config.
    name = os.environ.get("AGENT_RUNTIME_GIT_NAME")
    email = os.environ.get("AGENT_RUNTIME_GIT_EMAIL")
    # A full working tree still borrows a blobless *history*. This belongs to
    # the executor only. _blob_reader and worker Git commands stay offline.
    settings = '\n[remote "origin"]\n\tpromisor = true\n\tpartialclonefilter = blob:none\n'
    if not name and not email:
        settings += "\n[user]\n\tname = agent-runtime\n\temail = agent-runtime@localhost\n"
    config = dest / ".git/config"
    with os.fdopen(os.open(config, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK), "w") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise PrepError("PREP_PATH_CONFLICT", "工作副本配置文件无效")
        f.write(settings)
    if name or email:
        _git(["config", "user.name", name or "agent-runtime"], cwd=dest, ctx=ctx)
        _git(["config", "user.email", email or "agent-runtime@localhost"], cwd=dest, ctx=ctx)


def prewarm(work_root: Path, repos: str, base: str = "", *, runtime_only=False) -> list:
    """Bring the mirrors of the repositories this worker works on (comma separated; Worker.repos) up to date at their
    default branch. Automatic startup only requests self-check inputs. Explicit legacy prewarms
    still fill the ordinary checkout. -> [(repo, commit or error)]."""
    out = []
    for repo in [r.strip() for r in (repos or "").split(",") if r.strip()]:
        try:
            mirror, url = ensure_mirror(work_root, repo, base)
            with _locked(mirror, None):
                start, remote = _fetch_locked(mirror, url, None, None, False)
                _hydrate(mirror, remote, mirror, start, (), None, runtime_only=runtime_only)
                out.append((repo, start))
        except PrepError as e:
            out.append((repo, f"{e.code}: {e}"[:300]))
    return out


def head(dest: Path) -> Optional[str]:
    rc, sha = _git(["rev-parse", "HEAD"], cwd=dest)
    return sha if not rc and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha) else None


def contains(dest: Path, sha: str, url: Optional[str], ctx: Optional[Ctx] = None, *, tip: Optional[str] = None) -> bool:
    """Is sha in the history of tip (default HEAD)? PrepError when that cannot be established."""
    if tip is None:
        tip = head(dest)
    if not all(re.fullmatch("[0-9a-f]{40}", x or "") for x in (sha, tip)):
        return False
    if sha == tip:
        return True

    def ancestor(repo):
        if any(_git(["cat-file", "-e", x + "^{commit}"], cwd=repo, ctx=ctx)[0] for x in (sha, tip)):
            return None
        rc, _ = _git(["merge-base", "--is-ancestor", sha, tip], cwd=repo, ctx=ctx)
        return {0: True, 1: False}.get(rc)

    found = ancestor(dest)
    if found:
        return True
    rc, shallow = _git(["rev-parse", "--is-shallow-repository"], cwd=dest, ctx=ctx)
    if not rc and shallow == "false":
        return False   # the whole history is here, and sha is not in it
    found = None
    if url:   # the cache keeps one commit per ref: read the commits alone, privately, plus this checkout's own
        with tempfile.TemporaryDirectory(prefix="ar-start-") as tmp:
            repo = Path(tmp) / "commits"
            rc, out = _git(["init", "--quiet", "--template=", "--bare", str(repo)], ctx=ctx)
            if not rc:
                rc, out = _git(["fetch", "--no-tags", "--no-recurse-submodules", "--filter=tree:0", url,
                                "+refs/heads/*:refs/heads/*"], cwd=repo, timeout=GIT_TIMEOUT, ctx=ctx,
                               stage="核对起点")
            if rc:
                raise _auth_or("REPO_FETCH_FAILED", out)
            (repo / "objects/info").mkdir(exist_ok=True)
            (repo / "objects/info/alternates").write_text(str((dest / ".git/objects").resolve()) + "\n")
            found = ancestor(repo)
    if found is None:
        raise PrepError("START_MISMATCH", f"无法核实当前代码 {tip[:10]} 是否包含父单提交 {sha[:10]}，没有启动执行器")
    return found


def verify_start(dest: Path, start: dict, url: Optional[str], ctx: Optional[Ctx] = None) -> dict:
    """Before the executor starts: the checkout has what the parent order delivered."""
    sha = start["commit"]
    if not contains(dest, sha, url, ctx):
        raise PrepError("START_MISMATCH", f"实际检出 {(head(dest) or '未知')[:10]}，不包含父单 {start['task']} 交付的"
                                          f"提交 {sha[:10]}，没有启动执行器")
    return {"commit": sha, "contained": True}


def code_changed(dest, base, head_sha, inherited):
    """Require a new non-merge commit and a net tree change from this checkout."""
    if not all(isinstance(x, str) and re.fullmatch(r"[0-9a-f]{40}", x)
               for x in (base, head_sha, *inherited)):
        return None
    if base == head_sha:
        return False
    rc, _ = _git(["merge-base", "--is-ancestor", base, head_sha], cwd=dest)
    if rc:
        return False if rc == 1 else None
    inputs = {base}
    for sha in inherited:
        if not _git(["cat-file", "-e", sha + "^{commit}"], cwd=dest)[0]:
            inputs.add(sha)
    # A merge can bring all the work in through its second (or later) parent.
    # Traverse every parent, still excluding merge-only history and inherited inputs.
    rc, commits = _git(["rev-list", "--no-merges", "-1", head_sha, "--not", *inputs], cwd=dest)
    if rc or not commits.strip():
        return None if rc else False
    # A rebase or cherry-pick can reproduce the parent tree exactly. Inherited
    # commits constrain provenance above, but only this turn's base is a baseline.
    rc, _ = _git(["diff", "--quiet", "--no-ext-diff", "--ignore-submodules=none", base, head_sha, "--"], cwd=dest)
    return rc == 1 if rc in (0, 1) else None


def paper_only(dest, base, head_sha):
    """True: this turn only added patches or notes, so its commit is no start for further code. None: unknown."""
    rc, names = _git(["diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", base, head_sha, "--"], cwd=dest)
    names = [n for n in names.split("\0") if n] if not rc else []
    return all(re.search(r"\.(?:patch|diff|md|txt)$|(?:^|/)(?:deliverables|outputs)/", n, re.I)
               for n in names) if names else None


def restore_published(mirror: Path, url: str, dest: Path, sha: str, branch: str, ctx: Ctx, checkout_paths=None,
                      checkout_only=None) -> dict:
    """Stage the task's published checkpoint before replacing a stale checkout. Keep the old copy."""
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise PrepError("BAD_CHECKPOINT", "无效的本单检查点")
    staging = Path(tempfile.mkdtemp(prefix=".checkpoint-", dir=dest.parent))
    fresh, old = staging / "new", staging / "previous"
    fd = directory_fd(staging)
    try:
        info = checkout(mirror, url, fresh, sha, branch, ctx, checkout_paths=checkout_paths, checkout_only=checkout_only)
    finally:
        discard_created(staging, fd)  # empty only on failure
    _publish(dest, old)
    try:
        _publish(fresh, dest)
    except OSError:
        if not dest.exists() and not dest.is_symlink():
            _publish(old, dest)
        raise
    return info


def checkpoint(mirror: Path, dest: Path, tid: str, sha: str) -> bool:
    """Keep a committed HEAD locally through workdir cleanup, without publishing partial work."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", tid) or not re.fullmatch("[0-9a-f]{40}", sha):
        return False
    # Do not let git-upload-pack open the executor's repository, even over a local path.
    try:
        with _locked(mirror, None), publication(dest) as scratch:
            if _git(["update-ref", "refs/heads/checkpoint", sha], cwd=scratch)[0]:
                return False
            rc, _ = _git(["fetch", "--no-tags", "--no-recurse-submodules", str(scratch),
                          f"+refs/heads/checkpoint:refs/runtime/retry/{tid}"], cwd=mirror, timeout=60, network="file")
            return rc == 0
    except (OSError, git_safe.UnsafeConfig):
        return False


@contextmanager
def publication(dest, shallow=None):
    """Push only from a new bare repo. No task config, refs, hook or template is copied."""
    from worker import salvage

    with tempfile.TemporaryDirectory(prefix="ar-publish-") as tmp:
        scratch = Path(tmp) / "repo.git"
        try:
            # git_safe.command adds --template=; only objects and the shallow boundary are borrowed.
            salvage.borrowed(dest, scratch, shallow=shallow)
        except salvage.GitError:
            raise git_safe.UnsafeConfig("cannot initialize publication repository") from None
        yield scratch


OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
ASK_SECONDS = 60          # one question to the remote before a push
FILL_SECONDS = 300        # one download of what the outgoing range lacks
CACHES: dict = {}         # checkout -> the worker's own mirror of its repository, while the order runs


def lend_cache(dest: Path, mirror: Optional[Path]) -> None:
    """Which worker-owned mirror may fill gaps when `dest` is published. Named by the worker, never read from the
    checkout. None: the order is over."""
    if mirror is None:
        CACHES.pop(str(dest), None)
    else:
        CACHES[str(dest)] = mirror


def remote_has(repo: Path, url: str, sha: str, timeout: float = ASK_SECONDS) -> Optional[set]:
    """Commits in the history of `sha` which the remote itself says it has, wherever its branches are by now. The
    checkout's remote-tracking refs and FETCH_HEAD are not asked: the task can write them. It may also have
    commits no branch shows any more, so this never excuses a commit from the credential scan. None: no usable answer
    (offline, or a server without protocol v2)."""
    rc, out = _git(["fetch", "--negotiate-only", f"--negotiation-tip={sha}", url], cwd=repo,
                   timeout=min(timeout, ASK_SECONDS))
    return None if rc else {line for line in out.splitlines() if OID.fullmatch(line)}


def missing_objects(repo: Path, sha: str, known=(), timeout: float = 900) -> Optional[set]:
    """Objects `sha` needs beyond the `known` commits that cannot be read here. None: the range cannot be walked."""
    with _object_list([sha, *("^" + k for k in sorted(known))]) as stream:
        rc, out = _git(["rev-list", "--objects", "--no-object-names", "--missing=print", "--stdin"], cwd=repo,
                       timeout=timeout, stdin=stream)
    return None if rc else {line[1:] for line in out.splitlines() if line.startswith("?") and OID.fullmatch(line[1:])}


def _fill(dest, repo, url, sha, known, lacking, timeout):
    """Bring `lacking` into the isolated repository: from the worker's mirror, then in one request from the remote
    (again only for what a fetched tree turned out to need). -> (what is still missing, the remote's refusal)"""
    mirror = CACHES.get(str(dest))
    if mirror and (mirror / "objects").is_dir() and "\n" not in str(mirror):
        with (repo / "objects/info/alternates").open("ab") as f:
            f.write(os.fsencode((mirror / "objects").resolve()) + b"\n")
        lacking = missing_objects(repo, sha, known, timeout)
    why = ""
    for _ in range(3):
        if not lacking:
            break
        with _object_list(sorted(lacking)) as stream:
            rc, why = _git(["fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                            "--stdin", url], cwd=repo, timeout=min(timeout, FILL_SECONDS), blobs=True, stdin=stream)
        if rc:
            break
        why, before = "", lacking
        lacking = missing_objects(repo, sha, known, timeout)
        if lacking == before:
            break
    return lacking, why


def _complete(dest, repo, url, sha, timeout, ask=True):
    """Before a push from a checkout that does not hold everything (blob:none): -> (negotiate, error).
    The range is what the remote does not have, by its own word; what that range lacks is fetched. error: the push
    would only end in "unable to read <id>". ask=False: count on nothing but the remote's present branch tips."""
    from worker import salvage
    if ask and missing_objects(repo, sha, timeout=timeout) == set():
        return False, ""      # a complete copy: any range can be sent
    known = (remote_has(repo, url, sha, timeout) if ask else None) or set()
    lacking = missing_objects(repo, sha, known, timeout)
    if not lacking:           # nothing missing; or not to be told: the push says what is wrong
        return True, ""
    # git push leaves out the present branch tips as well, and without negotiation nothing else
    rc, out = _git(["ls-remote", url, "refs/heads/*", "refs/tags/*"], cwd=repo, timeout=min(timeout, ASK_SECONDS))
    if rc:
        return True, ""       # not reachable: the push itself reports that
    known |= salvage.present(repo, sorted({line.split("\t")[0] for line in out.splitlines() if "\t" in line}))
    lacking = missing_objects(repo, sha, known, timeout)
    if lacking:
        lacking, why = _fill(dest, repo, url, sha, known, lacking, timeout)
        if lacking:
            if salvage.brief(why) in ("remote unreachable", "timed out", "no space left"):
                return True, why
            return True, _lacks(lacking)
    return True, ""


def _lacks(ids) -> str:
    return (f"fatal: missing objects: {len(ids)} not in this checkout, the machine cache or the remote: "
            + ", ".join(sorted(ids)[:3]))


class _LeaseLost(Exception):
    """The push authorization check found that this round no longer holds the order."""


def round_branch(branch, round_):
    """Where an old round publishes when it no longer holds the lease: the branch name carries the round."""
    return f"{branch}-r{round_}" if type(round_) is int and round_ >= 0 else None


def _publish_commit(dest, repo, url, sha, branch, timeout, authorize=None):
    def check():
        if authorize and not authorize():
            raise _LeaseLost()

    negotiate, error = _complete(dest, repo, url, sha, timeout)
    if error:
        return 128, error
    lfs = git_safe.lfs_push_args(dest, url, sha)
    if lfs:
        check()
        rc, _ = _git(lfs, cwd=repo, timeout=timeout, network=True)
        if rc:
            return rc, "Git LFS upload failed"
    command = ["push", "--quiet", "--no-verify", "--recurse-submodules=no", url, f"{sha}:refs/heads/{branch}"]
    check()
    if not negotiate:
        return _git(command, cwd=repo, timeout=timeout)
    rc, out = _git(command, cwd=repo, timeout=timeout, negotiate=True)
    if rc and push_cause(out) == "missing_objects":
        # Git goes on without a word when its own negotiation fails, and then sends more than was checked above.
        _, error = _complete(dest, repo, url, sha, timeout, ask=False)
        if error:
            return 128, error
        check()                # filling the gaps took its time: ask again before the second write
        rc, out = _git(command, cwd=repo, timeout=timeout)
    return rc, out


def rescue(dest: Path, url: Optional[str], task_id: str, source: Optional[str] = None) -> dict:
    """Save a stranded HEAD without executing hooks or using a managed checkout's remote config."""
    from worker.project_cleanup import git, source_url

    branch = f"ar/{task_id}-rescue"
    outcome = {"branch": branch, "pushed": False}
    sha = git(dest, "rev-parse", "--verify", "HEAD^{commit}")
    if not url:  # legacy linked worktree
        url = source_url(Path(source).expanduser())
    if not REF_RE.fullmatch(branch) or not url or url.startswith("-"):
        return outcome | {"error": "BAD_RESCUE_TARGET"}
    # Run network operations in a clean repository. Borrow objects, never mutate
    # the previous checkout, and never force a divergent rescue branch.
    with publication(dest) as repo:
        refs = git(repo, "ls-remote", url, "refs/heads/*", "refs/tags/*")
        tips = {line.split("\t")[0] for line in refs.splitlines()}
        if sha in tips or (tips and not git(repo, "rev-list", "--ignore-missing", "--max-count=1",
                                           sha, "--not", *tips)):
            return outcome | {"reason": "already published"}
        # A retry must not publish a commit withheld by the original attempt.
        from worker import salvage
        if salvage.committed_secret(repo, [sha], salvage.present(repo, tips)):
            return outcome | {"error": "PUSH_CREDENTIAL"}
        rc, out = _publish_commit(dest, repo, url, sha, branch, 60)
        if rc:
            return outcome | {"error": "PUSH_FAILED", "cause": push_cause(out), "detail": salvage.summary(out)}
        return outcome | {"pushed": True, "commit_sha": sha}


@contextmanager
def checked_commits(dest, sha, start, url=None, shallow=None):
    """Only immutable commits, in a repository without the agent's hooks, config or refs."""
    from worker import salvage

    known = [start] if start is not None else []
    if not all(re.fullmatch("[0-9a-f]{40}", value or "") for value in [sha, *known]):
        raise PrepError("PUSH_CHECK_FAILED", "无法核对提交")
    # The same clean publication repository is used for the scan and for the push or bundle that follows.
    with publication(dest, shallow=shallow) as scratch:
        # Check the entire outgoing range, including files added and then removed.
        found = salvage.committed_secret(scratch, [sha], known)
        if found and url:
            found = _still_secret(dest, scratch, sha, known, url)
        if found:
            raise PrepError("PUSH_CREDENTIAL", f"提交含疑似凭证文件，已阻止推送和打包：{found[:120]}")
        yield scratch


def _still_secret(dest, scratch, sha, known, url):
    """The checkout is shallow, so a task that merged the base branch again brings years of its history into
    `start..sha`, old test certificates included. What the remote itself lists is no news to it: ask it, and look at
    the rest. Nothing learned (no answer, fetch refused): the first finding stands."""
    from worker import salvage
    with salvage.budget():
        try:
            remote = salvage.remote_tips(scratch, url, "trusted")
            names = [n for n in dict.fromkeys(["main", "master", *salvage.related(dest, remote, "")])
                     if f"refs/heads/{n}" in remote][:salvage.FETCH_BRANCHES]
            if names:
                salvage.look(scratch, url, "trusted", names)
            seen = salvage.present(scratch, list(set(remote.values())))
        except (OSError, salvage.GitError, salvage.Keep):
            seen = set()
        return salvage.committed_secret(scratch, [sha], [*known, *seen])


def _outgoing(dest, scratch, sha, start, url):
    """-> (commits the receiver of an export has, objects the rest still lacks here). Gaps are filled as for a push."""
    from worker import salvage

    trusted = {start} if start else set()
    known = trusted | ((remote_has(scratch, url, sha) or set()) if url else set())
    if known != trusted and salvage.run(scratch, "rev-list", "--count", sha, *("^" + k for k in known)) == "0":
        known = trusted       # all of it is there under another name: the whole order's work, then
    lacking = missing_objects(scratch, sha, known)
    if lacking and url:
        lacking, _ = _fill(dest, scratch, url, sha, known, lacking, ASK_SECONDS)
    if lacking or lacking is None:
        # Offline: what the checkout says it fetched. Never good enough for the credential scan, only for this.
        try:
            fetched = [line.split()[0] for line in (dest / ".git/FETCH_HEAD").read_text().splitlines() if line]
        except (OSError, UnicodeError):
            fetched = []
        claimed = known | salvage.published(dest, scratch) | salvage.present(
            scratch, [x for x in fetched if OID.fullmatch(x)])
        if salvage.run(scratch, "rev-list", "--count", sha, *("^" + k for k in claimed)) != "0":
            known, lacking = claimed, missing_objects(scratch, sha, claimed)
    return known, lacking


def commit_bundle(dest, sha, start, branch, path, url=None) -> int:
    """An incremental bundle against the task base and, with url, what the remote has. Never snapshot the index or
    work tree. -> the number of commits in it. PrepError(OBJECTS_MISSING): only commit_patch can help."""
    from worker import salvage

    with checked_commits(dest, sha, start, url, shallow=_shallow_boundary(dest, start)) as scratch:
        known, lacking = _outgoing(dest, scratch, sha, start, url)
        if lacking or lacking is None:
            raise PrepError("OBJECTS_MISSING", _lacks(lacking or ()))
        ref = "refs/heads/" + branch
        salvage.run(scratch, "update-ref", ref, sha)
        exclude = ["^" + k for k in sorted(known)]
        salvage.run(scratch, "bundle", "create", "--quiet", str(path), ref, *exclude,
                    timeout=salvage.SNAPSHOT_TIMEOUT)
        salvage.run(scratch, "bundle", "verify", "--quiet", str(path))
        return int(salvage.run(scratch, "rev-list", "--count", sha, *exclude))


def commit_patch(dest, sha, start, path, url=None) -> tuple[int, int]:
    """For a range with objects that are nowhere to be found: every commit as a mail for `git am`, without the files
    whose contents are gone. -> (commits written, commits left out or incomplete); those are listed at the end."""
    from worker import salvage

    with checked_commits(dest, sha, start, url) as scratch:
        known, _ = _outgoing(dest, scratch, sha, start, url)
        rows = salvage.run(scratch, "rev-list", "--reverse", "--topo-order", "--parents", sha,
                           *("^" + k for k in sorted(known))).splitlines()
        written, notes = 0, []
        with path.open("wb") as out:
            for row in rows:
                commit, *parents = row.split()
                if len(parents) > 1:
                    notes.append(f"{commit} merge of {' '.join(parents[1:])}: not in this file")
                    continue
                gone = _unreadable(scratch, commit)
                try:
                    text = salvage.run(scratch, "format-patch", "--stdout", "--binary", "--full-index",
                                       "--no-renames", "--no-ext-diff", "--no-textconv",
                                       # a range, not -1: with paths, -1 would go on to an earlier commit
                                       *([f"{parents[0]}..{commit}"] if parents else ["--root", commit]), "--", ".",
                                       *(f":(exclude,literal,top){name}" for name in gone),
                                       timeout=salvage.SNAPSHOT_TIMEOUT)
                except salvage.GitError:
                    text = ""
                if text:
                    out.write(os.fsencode(text) + b"\n\n")
                    written += 1
                if gone or not text:
                    notes.append(f"{commit} " + (f"contents missing: {', '.join(gone)}" if gone else "not written"))
            if notes:
                out.write(os.fsencode("Not complete:\n" + "".join(f"  {note}\n" for note in notes)))
        return written, len(notes)


def _unreadable(scratch, commit) -> list:
    """Files of this commit whose old or new contents are not here."""
    from worker import salvage
    fields = salvage.run(scratch, "diff-tree", "-r", "--root", "--no-commit-id", "--raw", "--no-abbrev", "--no-renames",
                         "-z", commit).split("\0")
    files = {}
    for meta, name in zip(fields[::2], fields[1::2]):
        old_mode, mode, old, new, _ = meta.lstrip(":").split()
        files[name] = {oid for m, oid in ((old_mode, old), (mode, new)) if m not in ("000000", "160000")}
    ids = sorted(set().union(*files.values()))
    if not ids:
        return []
    out = salvage.run(scratch, "cat-file", "--batch-check=%(objectname)", stdin="\n".join(ids) + "\n")
    absent = {line.split()[0] for line in out.splitlines() if line.endswith(" missing")}
    return [name for name, oids in files.items() if oids & absent]


def limit_snapshot(dest: Path, expected: str) -> Optional[str]:
    """Create a WIP object without changing HEAD or the user's index on a failed publication."""
    from worker import clean_policy, salvage

    dot = dest / ".git"
    if (dest.is_symlink() or dot.is_symlink() or not dot.is_dir() or os.path.lexists(dot / "commondir")
            or salvage.has_unsafe_config(dest) or not expected or head(dest) != expected):
        raise PrepError("PUSH_CHECK_FAILED", "无法核对工作副本")
    held = clean_policy.Policy(dest.parent).withhold(dest, [dest])
    if held.stay:
        raise PrepError("PUSH_CREDENTIAL", "工作副本含疑似凭证")
    with publication(dest) as scratch, salvage.budget() as limits:
        limits.watch(scratch)
        try:
            return salvage.snapshot(dest, scratch, exclude=held.unsent, local=True)
        except clean_policy.Keep as exc:
            reason = {"dirty": "CHECKPOINT_SIZE", "protected": "PUSH_CREDENTIAL"}
            raise PrepError(reason.get(exc.code, "PUSH_CHECK_FAILED"), "无法保全改动") from None


def acknowledge_snapshot(dest: Path, previous: str, sha: str) -> None:
    """Align this checkout with its push receipt for ordinary cleanup. Never rewrite working files."""
    from worker import salvage

    salvage.run(dest, "update-ref", "HEAD", sha, previous)
    salvage.run(dest, "read-tree", "-i", "-m", sha)


def _shallow_boundary(dest: Path, start: Optional[str]) -> Optional[str]:
    """The task base is what the remote already has. A checkout that lost its shallow boundary
    (`git fetch --unshallow origin`) or borrows a still-shallow mirror keeps it as the publication
    boundary so pack-objects never walks into objects a partial clone never downloaded."""
    if not isinstance(start, str) or not re.fullmatch("[0-9a-f]{40}", start):
        return None
    if os.path.lexists(dest / ".git/shallow"):
        return None
    return start


def push(dest: Path, url: str, branch: str, start: Optional[str], timeout: float = 900, *,
         allow_protected_push: bool = False, protected_branches: Optional[list[str]] = None,
         checkpoint_sha: Optional[str] = None, authorize=None, round=None, round_base=None) -> dict:
    """Push the task's commits to `branch` on the real remote. Never forced. Nothing new: nothing pushed.
    When `authorize` reports that this round no longer holds the order, the commits go to a separate
    branch named for the round (`<branch>-r<attempt>`) instead of the shared one, and the proof says so."""
    if protected_branches is None:
        protected_branches = push_policy.protected_branches(url)
    if branch in protected_branches and allow_protected_push is not True:
        return {"pushed": False, "branch": branch, "error": "PUSH_PROTECTED", "detail": push_policy.MESSAGE}
    if not REF_RE.match(branch) or branch.startswith("-"):
        return {"pushed": False, "error": "BAD_PUSH_BRANCH"}
    dot = dest / ".git"
    if (dest.is_symlink() or dot.is_symlink() or not dot.is_dir() or os.path.lexists(dot / "commondir")
            or not url or url.startswith("-")):
        return {"pushed": False, "branch": branch, "error": "PREP_PATH_CONFLICT"}
    sha = checkpoint_sha or head(dest)
    if not sha:
        return {"pushed": False, "branch": branch, "error": "PREP_PATH_CONFLICT"}
    if sha == start:
        return {"pushed": False, "branch": branch, "reason": "no new commits"}
    from worker import salvage
    target, lease_lost = branch, False
    try:
        # One clean publication repository: scan the outgoing range, then push from it.
        with checked_commits(dest, sha, start, url, shallow=_shallow_boundary(dest, start)) as repo:
            try:
                rc, out = _publish_commit(dest, repo, url, sha, branch, timeout, authorize)
            except _LeaseLost:
                target = round_branch(round_base or branch, round)
                if not target or not REF_RE.match(target) or target.startswith("-"):
                    raise PrepError("PUSH_LEASE_LOST", "当前租约未获确认，未推送") from None
                if target in protected_branches:
                    raise PrepError("PUSH_PROTECTED", push_policy.MESSAGE) from None
                lease_lost = True
                rc, out = _publish_commit(dest, repo, url, sha, target, timeout)
    except PrepError as e:
        return {"pushed": False, "branch": target, "error": e.code, "detail": str(e)}
    except salvage.GitError:
        return {"pushed": False, "branch": target, "error": "PUSH_CHECK_FAILED"}
    except (OSError, git_safe.UnsafeConfig):
        return {"pushed": False, "branch": branch, "error": "PREP_PATH_CONFLICT"}
    if rc != 0:
        failed = {"pushed": False, "branch": target, "error": "PUSH_FAILED", "cause": push_cause(out),
                  "detail": salvage.summary(out)}
        if lease_lost:
            failed.update(lease_lost=True, round=round)
        # Not a fast-forward: the remote branch has commits this HEAD does not contain (amend, rebase, reset).
        return failed | ({"diverged": True} if DIVERGED.search(out) else {})
    proof = {"pushed": True, "branch": target, "commit_sha": sha}
    if lease_lost:
        proof.update(lease_lost=True, round=round)
    return proof


DIVERGED = re.compile(r"\[rejected\].*\((?:non-fast-forward|fetch first)\)")
PUSH_REASONS = {
    "PUSH_LEASE_LOST": "当前租约未获确认，未推送",
    "PUSH_CREDENTIAL": "提交里有疑似凭证文件，已阻止推送",
    "PUSH_PROTECTED": "目标分支受保护，不能推送",
    "BAD_PUSH_BRANCH": "目标分支名无效",
    "PUSH_CHECK_FAILED": "推送前的安全检查没有完成",
    "PREP_PATH_CONFLICT": "无法核对工作副本",
}
GIT_REASONS = {
    "objects missing": "要推送的提交缺少文件内容，本机缓存和远端都没有补到",
    "timed out": "推送超时",
    "no space left": "磁盘空间不足",
    "refused by the remote (hook / branch protection)": "远端规则拒绝了推送",
    "rejected by the remote": "远端拒绝了推送",
    "no permission / credentials": "没有推送权限或凭证失效",
    "remote unreachable": "连不上远端仓库",
}
CAUSES = {   # salvage.brief -> what the server words the failure by (server/fail_reasons.py PUSH_CAUSES)
    "objects missing": "missing_objects",
    "no permission / credentials": "no_permission",
    "refused by the remote (hook / branch protection)": "remote_rejected",
    "rejected by the remote": "remote_rejected",
    "remote unreachable": "network",
    "timed out": "network",
    "no space left": "disk_full",
}


def push_cause(out: str) -> str:
    from worker import salvage
    return CAUSES.get(salvage.brief(out), "other")


def push_reason(proof: dict) -> str:
    """One fixed sentence for the order's detail page. Git's own words stay in the worker's log."""
    from worker import salvage
    if proof.get("diverged"):
        return "远端分支含有本地没有的提交（历史可能被 amend、rebase 或 reset 改写），换新分支也没有推上"
    return (PUSH_REASONS.get(proof.get("error"))
            or GIT_REASONS.get(salvage.brief(proof.get("detail")), "Git 推送失败"))


def push_generated(dest: Path, url: str, base: str, start: Optional[str], current: Optional[str] = None, *,
                   own: bool = True, **options) -> dict:
    """push() to the branch the worker made for this order. When the remote holds a history that HEAD no longer
    contains, the commits go to <base>-2, -3 ... instead: nothing is forced and the earlier commits stay there.
    current: where this run's last push went. own: the name carries the order's id, so a numbered branch that is
    already there is this order's too and may be fast-forwarded; otherwise only a new name is taken."""
    name, tried = current or base, set()
    proof = push(dest, url, name, start, round_base=base, **options)
    while proof.get("diverged") and len(tried) < 4:
        tried.add(proof["branch"])
        lost = proof.get("lease_lost")
        root = round_branch(base, proof["round"]) if lost else base
        name = _next_branch(url, root, tried, own and not lost, min(options.get("timeout", 120), 120))
        if not name:
            break
        if lost:
            # Already fenced. Number the private round branch exactly once, even
            # if a previous live push was itself on a numbered branch.
            proof = push(dest, url, name, start, **dict(options, authorize=None))
            proof.update(lease_lost=True, round=options["round"])
        else:
            proof = push(dest, url, name, start, round_base=base, **options)
    return proof


def _next_branch(url: str, base: str, tried: set, own: bool, timeout: float) -> Optional[str]:
    rc, out = _git(["ls-remote", url, f"refs/heads/{base}-*"], timeout=timeout)
    if rc:
        return None
    names = {line.partition("\trefs/heads/")[2] for line in out.splitlines()} | tried
    last = max((int(n.rsplit("-", 1)[1]) for n in names if push_policy.numbered(n, base)), default=1)
    if own and last > 1 and f"{base}-{last}" not in tried:
        return f"{base}-{last}"
    return f"{base}-{last + 1}" if last < 999 else None


# ---------------------------------------------------------------- archives

def archive_stem(name: str) -> Optional[str]:
    low = name.lower()
    for suf in ARCHIVE_SUFFIXES:
        if low.endswith(suf) and len(name) > len(suf):
            return name[:-len(suf)]
    return None


def _inside(root: Path, name: str) -> Path:
    p = Path(name)
    if p.is_absolute() or ".." in p.parts:
        raise PrepError("ATTACHMENT_UNPACK", f"archive entry leaves the directory: {name[:80]!r}")
    return root / p


def unpack(archive: Path, dest: Path) -> int:
    """Unpack a tar (plain / gz / bz2 / xz) or zip into `dest`. Only regular files and directories, only
    inside `dest`, within the size and count limits. -> number of files. PrepError(ATTACHMENT_UNPACK)."""
    dest.mkdir(parents=True, exist_ok=False)
    total = count = 0
    try:
        if archive.name.lower().endswith(".zip"):
            with zipfile.ZipFile(archive) as z:
                for info in z.infolist():
                    target = _inside(dest, info.filename)
                    if info.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    if (info.external_attr >> 16) & 0o170000 == 0o120000:   # a symlink entry: skipped
                        continue
                    total += info.file_size
                    count += 1
                    if total > MAX_UNPACK_BYTES or count > MAX_UNPACK_FILES:
                        raise PrepError("ATTACHMENT_UNPACK", "archive is too large to unpack")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(info) as src, target.open("wb") as out:
                        shutil.copyfileobj(src, out, 1024 * 1024)
                    mode = info.external_attr >> 16
                    target.chmod(0o700 if mode & 0o111 else 0o600)
        else:
            with tarfile.open(archive, mode="r:*") as tar:
                for m in tar:
                    target = _inside(dest, m.name)
                    if m.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    if not m.isfile():          # links, devices, fifos: skipped
                        continue
                    total += m.size
                    count += 1
                    if total > MAX_UNPACK_BYTES or count > MAX_UNPACK_FILES:
                        raise PrepError("ATTACHMENT_UNPACK", "archive is too large to unpack")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src = tar.extractfile(m)
                    with target.open("wb") as out:
                        shutil.copyfileobj(src, out, 1024 * 1024)
                    target.chmod(0o700 if m.mode & 0o111 else 0o600)
    except PrepError:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    except (tarfile.TarError, zipfile.BadZipFile, OSError, EOFError, RuntimeError, ValueError) as e:
        shutil.rmtree(dest, ignore_errors=True)
        raise PrepError("ATTACHMENT_UNPACK", f"{archive.name}: cannot unpack ({type(e).__name__})") from None
    return count


def unpack_archives(got: list[dict], workdir: Path) -> list[dict]:
    """For every downloaded file that is an archive: unpack it to a directory beside it (the archive stays).
    `got` rows gain {'unpacked': 'attachments/<name>', 'files': n}. -> the rows that were unpacked."""
    done = []
    for g in got:
        path = workdir / g["path"]
        stem = archive_stem(path.name)
        if not stem:
            continue
        dest, i = path.parent / stem, 1
        while dest.exists():
            dest = path.parent / f"{stem}-{i}"
            i += 1
        g["files"] = unpack(path, dest)
        g["unpacked"] = str(dest.relative_to(workdir))
        done.append(g)
    return done


# ---------------------------------------------------------------- what the agent is told

def repo_note(info: dict, push_branch: Optional[str], *, project_deps: bool = False) -> str:
    lines = ["", "", f"代码仓库已检出到工作目录的 {REPO_DIR}/（分支 {info['branch']}，基于 {(info.get('base_ref') or '默认分支')} "
             f"的 {info['commit'][:7]}）。", f"可以在 {REPO_DIR}/ 里读写文件、git status / diff / add / commit、跑仓库自带的测试。"]
    lines.append("请直接使用托管的 repo/，不要手动 git clone、重置或全量检出。新工作副本默认排除各层 evidence/，仅按指定路径补充。")
    if start := info.get("start_from"):
        lines.append(f"代码从父单 {start['task']} 交付的提交 {start['commit'][:10]} 开始，父单的改动已在其中。")
    if info.get("checkout_only"):
        lines.append("本单仅检出指定范围、增补路径及必要根文件。可用 git sparse-checkout list 查看范围，未展开的文件仍在仓库中。")
    if push_branch:
        lines.append(f"不要 push：任务结束后系统会把你的提交推到远端分支 {push_branch}。")
    else:
        lines.append("不要 push。" if project_deps else "不要 push，也不要联网取代码：需要的都已经在工作目录里。")
    return "\n".join(lines)


def unpack_note(done: list[dict]) -> str:
    if not done:
        return ""
    return "\n" + "\n".join(f"- {g['path']} 已解包到 {g['unpacked']}/（{g['files']} 个文件）" for g in done) + \
        "\n压缩包已经解开，不需要再解压。"
