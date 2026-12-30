"""STD-57b: before a finished task's directory goes, everything in its Git checkouts must be on a remote.

A checkout whose HEAD is not the worker's own receipt (the agent pushed by itself, or cloned a repository of
its own) is checked against the remote: every local commit (HEAD, every ref, every reflog entry) and every
uncommitted change. What the remote already has is published; what it does not is pushed to
ar/<task id>-rescue first, and the push is checked on the remote. Anything that cannot be pushed stays.

Untrusted checkouts: all network work runs in a throwaway bare repository that borrows the checkout's objects,
so the checkout's own config (hooks, ssh command, credential helper, insteadOf) never runs; a snapshot of an
uncommitted tree is written through a temporary index into the throwaway object store, so the checkout itself
is never changed. Ignored files (build output, caches, virtualenvs) are not part of the snapshot.

A rescue is cheap or it waits (2026-12-23, 示例工位/示例工位: every rescue fetched all branches of the remote, gigabytes into
/tmp, and filled the disk under running tasks). What the remote has is judged by the branch tips it lists; at most
the few branches of this task and its base are fetched, without file contents and only some commits deep; whatever
that does not prove is simply pushed. A rescue has a time limit and a limit for its temporary directory (Budget):
past either it is stopped, its directory removed, and the task directory waits for the next round."""
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from worker import children, git_lookup, git_safe, pace
from worker.clean_policy import PRIVATE, REAL, SECRET, Keep, disk_full, errno_code
from worker.project_cleanup import gently

FETCH_TIMEOUT = float(os.getenv("AGENT_RUNTIME_CLEAN_FETCH_TIMEOUT") or 300)
PUSH_TIMEOUT = float(os.getenv("AGENT_RUNTIME_CLEAN_PUSH_TIMEOUT") or 600)
# Snapshot commands hash and write a working tree: their cost follows the repository, so a fixed 60 s only
# made large checkouts stay forever (read-tree in 示例工位/示例工位, write-tree in 示例工位). Unchanged work is not
# snapshotted at all any more (see snapshot), so this is only the ceiling for one command.
SNAPSHOT_TIMEOUT = float(os.getenv("AGENT_RUNTIME_CLEAN_SNAPSHOT_TIMEOUT") or 1800)
WIP_MESSAGE = "agent-runtime: WIP checkpoint"
MAX_FILE = 95 << 20                       # GitHub refuses files over 100 MB
MAX_TOTAL = int(os.getenv("AGENT_RUNTIME_CLEAN_RESCUE_MAX_MB") or 1024) << 20
SECONDS = float(os.getenv("AGENT_RUNTIME_CLEAN_SALVAGE_SECONDS") or 60)          # one task directory, all of its Git work
SCRATCH_MAX = int(os.getenv("AGENT_RUNTIME_CLEAN_SALVAGE_MAX_MB") or 200) << 20  # its temporary directory, at most
SCRATCH_SHARE = 10                        # ... and never more than this fraction (1/10) of the free space
FETCH_SECONDS, FETCH_DEPTH, FETCH_BRANCHES = 15, 50, 6
POLL = 0.1
LOCAL_REMOTES = False                     # tests only: an agent's own clone of a local path is not a safe place
REMOTE = re.compile(r"(?:https://|ssh://)[^\s]+|[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[^\s]+")
NEGOTIATE = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "push.negotiate", "GIT_CONFIG_VALUE_0": "true"}
RANK = {"already_pushed": 0, "unpushed_rescued": 1, "dirty_rescued": 2, "bundled": 3}
BUNDLE_MAX = 200 << 20                    # one bundle on the ordering side (server/rescue_bundle.py), at most


class GitError(Exception):
    def __init__(self, message, detail=""):
        super().__init__(message)
        self.detail = detail   # a short, sanitized tail of Git's own stderr (push_failed says more)


class Deferred(Keep):
    """This rescue was stopped before it could cost too much: the directory stays and is tried again next round.
    no_room: only because the disk is too full right now (then never the reason to give the work up)."""
    def __init__(self, detail, no_room=False):
        super().__init__("salvage_deferred", detail)
        self.no_room = no_room


class Budget:
    """What the rescue of one task directory may use: seconds, and bytes in its temporary directory."""
    def __init__(self, seconds=None):
        self.seconds = pace.left(SECONDS if seconds is None else seconds)
        self.ends = pace.work_now() + self.seconds
        self.scratch, self.limit, self.free = None, SCRATCH_MAX, None
        self.most = SCRATCH_MAX
        self.borrow = ""       # more object stores for every Git command (lend)

    def left(self):
        return self.ends - pace.work_now()

    def late(self):
        return Deferred(f"rescue stopped after {self.seconds:g}s")

    def watch(self, scratch):
        self.scratch, self.free = scratch, shutil.disk_usage(scratch).free
        self.limit = min(self.most, self.free // SCRATCH_SHARE)

    def fits(self, size):
        """Before anything is written: size is what the snapshot will need at most."""
        if size > self.limit:
            raise self.full(size)

    def full(self, size):
        return Deferred(f"rescue needs {size >> 20} MiB of temporary space, limit {self.limit >> 20} MiB",
                        no_room=size <= self.most)

    def check(self):
        if self.left() <= 0:
            raise self.late()
        if self.scratch is None:
            return
        size = _size(self.scratch)
        if size > self.limit:
            raise self.full(size)
        if shutil.disk_usage(self.scratch).free < self.free // 2:
            raise Deferred("rescue stopped: the disk is filling up", no_room=True)


ACTIVE = ContextVar("rescue_budget", default=None)


@contextmanager
def budget():
    """The limits of one task directory. Nested (the rescue of one of its repositories): the outer one's go on."""
    current = ACTIVE.get()
    if current is not None:
        yield current
        return
    current = Budget()
    token = ACTIVE.set(current)
    try:
        yield current
    finally:
        ACTIVE.reset(token)


# The cleanup report goes to the server: a category, never Git's own output (it holds local paths and URLs).
# Missing objects first: the remote then complains as well ("remote unpack failed"), about a pack that never came whole.
BRIEF = (("unable to read [0-9a-f]{40}|missing objects:|missing necessary objects|bad object [0-9a-f]{40}"
          "|missing (?:blob|object)\\b",
          "objects missing"),
         ("no space left on device|disk quota exceeded", "no space left"),
         ("timed out", "timed out"),
         ("not allowed to (?:push|upload|access)", "no permission / credentials"),
         ("not allowed", "protocol not allowed"),
         ("hook declined|protected branch|pre-receive", "refused by the remote (hook / branch protection)"),
         ("non-fast-forward|fetch first|\\[rejected\\]", "rejected by the remote"),
         ("authentication|permission denied|permission to \\S+ denied|could not read username|\\b40[13]\\b"
          "|access denied|not authorized|repository not found", "no permission / credentials"),
         ("\\[remote rejected\\]|remote unpack failed|unpacker error", "rejected by the remote"),
         ("does not appear to be a git repository|not found|could not resolve|unable to access|connection"
          "|could not read from remote|hung up|early eof|unreachable", "remote unreachable"))


def brief(text):
    low = (text or "").lower()
    return next((label for pattern, label in BRIEF if re.search(pattern, low)), "git failed")


ABS_PATH = re.compile(r"(?<![\w.~-])(?:/|[A-Za-z]:\\)[^\s:'\"<>]+")
SECRET_LINE = re.compile(r"(?i)\b(token|password|passwd|secret|authorization|passphrase|api[_-]?key)\b\s*[:=]\s*\S+")


def summary(text):
    """A short tail of Git's own stderr for the cleanup report: no URL (nor credentials in one), no path.
    The remote's own lines and Git's error lines come first: they are what tells one failure from another."""
    text = REMOTE.sub("<url>", text or "")
    text = SECRET_LINE.sub(r"\1=<hidden>", text)
    text = ABS_PATH.sub("<path>", text)
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    useful = [line for line in lines
              if re.search(r"(?i)^remote:|error|fatal|rejected|refused|denied|not found|permission|timed out", line)]
    return " · ".join(useful or lines)[:240]


def detail(error):
    """Git's own words for the report: the category, then what the remote or Git said (an earlier change push_failed)."""
    tail = getattr(error, "detail", "")
    return f"{error} ({tail})" if tail else str(error)


def _kill(p):
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):   # gone already (macOS says EPERM for a zombie's group)
        pass


def _wait(p, stdin, timeout, extra):
    """communicate() with the rescue's limits looked at by a second thread while the command runs. (Not by calling
    communicate() again and again: after a timeout it does not go on writing a stdin larger than the pipe.)"""
    limits, over, done = ACTIVE.get(), [], threading.Event()
    if limits is None:
        return p.communicate(stdin, timeout=timeout)

    def look_after():
        while not done.wait(POLL):
            try:
                limits.check()
                if extra:
                    extra()
            except Exception as exc:
                over.append(exc)
                _kill(p)
                return
    watcher = threading.Thread(target=look_after, daemon=True)
    watcher.start()
    try:
        result = p.communicate(stdin, timeout=timeout)
    finally:
        done.set()
        watcher.join()
    if over:
        raise over[0]
    return result


def run(cwd, *args, timeout=60, env=None, stdin=None, network=False, watch=None, allow=(0,)):
    """watch(): looked at while the command runs inside a rescue; what it raises ends the command."""
    if ACTIVE.get() is not None:
        ACTIVE.get().check()
    # Credentials are needed only for publication. Remote reads keep SSH and
    # worker URL settings, while GH tokens are withheld until push/LFS.
    kind = network
    if args[0] in ("push", "lfs") and network:
        kind = "push"
    base = git_safe.environment(network=True if kind and LOCAL_REMOTES else kind)
    if env == NEGOTIATE:
        base.update(NEGOTIATE)
    elif env:
        for key in ("GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                    "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            if key in env:
                base[key] = env[key]
    if ACTIVE.get() is not None and ACTIVE.get().borrow:
        base["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = os.pathsep.join(
            filter(None, (base.get("GIT_ALTERNATE_OBJECT_DIRECTORIES"), ACTIVE.get().borrow)))
    try:
        with git_safe.command(cwd, args, env=base) as (cmd, base), children.child(
                gently(cmd), env=base, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
            try:
                out, err = _wait(p, stdin.encode() if stdin is not None else None, pace.left(timeout), watch)
            except BaseException as exc:
                children.end(p)
                if isinstance(exc, subprocess.TimeoutExpired):
                    if pace.cut():
                        raise pace.TimeUp from None
                    raise GitError(f"git {args[0]}: timed out after {int(timeout)}s") from None
                raise
    except git_safe.UnsafeConfig as exc:
        raise GitError(f"{exc.code}: {exc}") from None
    if p.returncode not in allow:
        text = os.fsdecode(err)
        raise GitError(f"git {args[0]}: {brief(text)}", summary(text))
    return os.fsdecode(out).rstrip("\n")


def origin(checkout):
    """The URL an agent's own clone came from, read as data (its config is never executed)."""
    try:
        url = run(checkout, "config", "--file", str(checkout / ".git/config"), "--get", "remote.origin.url")
    except GitError:
        return None
    if url.startswith("-") or "\n" in url:
        return None
    if REMOTE.fullmatch(url) or (LOCAL_REMOTES and Path(url).is_absolute()):
        return url
    return None


def has_unsafe_config(checkout):
    # Keep the same value-aware allowlist as the Git boundary. Git LFS writes
    # standard filter and merge entries into .git/config during installation.
    return git_safe.unsafe_config_key(checkout)


def head(checkout):
    # --quiet exits 1 for an unborn HEAD. A failed command must not turn
    # a rescue into a parentless snapshot or an apparently empty repository.
    return run(checkout, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", allow=(0, 1)) or None


def lent():
    """Object directories this rescue reads besides the repository's own."""
    limits = ACTIVE.get()
    return [d for d in ((limits.borrow if limits else None) or "").split(os.pathsep) if d]


def tips(checkout, alone=False):
    """HEAD, every ref (branches, tags, stash, remote-tracking) and every reflog entry, those of its linked worktrees
    included. alone: only what is checked out here (a worktree of a repository that lives somewhere else)."""
    if alone:
        return [h for h in [head(checkout)] if h]
    found = git_lookup.tips(checkout)
    if found and len(found[0]) + len(found[1]) > git_lookup.FEW:
        named, logged = found
        # Git too passes over a reflog entry whose commit was pruned. A ref without its object is an error:
        # then, as after any other failure here, the complete command below has the last word.
        logged -= git_lookup.absent(git_safe.git_dirs(checkout)[-1] / "objects", logged, lent())
        if not git_lookup.absent(git_safe.git_dirs(checkout)[-1] / "objects", named, lent()):
            try:
                out = run(checkout, "rev-list", "--no-walk", "--stdin", stdin="\n".join(sorted(named | logged)) + "\n")
                return list(dict.fromkeys(out.split()))
            except GitError:
                pass
    out = run(checkout, "rev-list", "--no-walk", "--all", "--reflog", *(["HEAD"] if head(checkout) else []))
    return list(dict.fromkeys(out.split()))


def hidden(checkout):
    """Paths whose changes `git status` is told to hide (assume-unchanged / skip-worktree). In a sparse checkout an
    absent skip-worktree file was left out on purpose: no change, and never a deletion to rescue."""
    out = run(checkout, "ls-files", "-v", "-z", timeout=SNAPSHOT_TIMEOUT)
    sparse = is_sparse(checkout)
    return [entry[2:] for entry in out.split("\0") if entry and (entry[0].islower() or entry[0] == "S")
            and not (sparse and entry[0] == "S" and not os.path.lexists(checkout / entry[2:]))]


def is_sparse(checkout):
    return (Path(checkout) / ".git/info/sparse-checkout").is_file()


def changed(checkout, each=False):
    """each: every untracked file by its own name, not its directory's.
    Working-tree paths Git sees as changed or untracked, honouring the checkout's own .gitignore.
    Hidden entries are added back: the agent can edit a file that status no longer looks at."""
    out = run(checkout, "status", "--porcelain=v1", "-z", f"--untracked-files={'all' if each else 'normal'}",
              timeout=SNAPSHOT_TIMEOUT)
    fields, index, paths = out.split("\0"), 0, []
    while index < len(fields):
        entry = fields[index]
        index += 1
        if not entry:
            continue
        paths.append(entry[3:])
        if entry[0] in "RC" and index < len(fields) and fields[index]:
            paths.append(fields[index])      # a rename's source is a deletion as well
            index += 1
    paths.extend(hidden(checkout))
    return list(dict.fromkeys(paths))


def _size(path):
    """Bytes a path puts in the snapshot (a symlinked directory is not followed)."""
    try:
        if os.path.islink(path) or not os.path.isdir(path):
            return os.lstat(path).st_size
    except OSError:
        return 0
    total = 0
    for root, _, files in pace.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def batches(paths, limit=60000):
    """Path arguments in command-line-sized groups."""
    group, size = [], 0
    for name in paths:
        length = len(os.fsencode(name)) + 1
        if group and size + length > limit:
            yield group
            group, size = [], 0
        group.append(name)
        size += length
    if group:
        yield group


def left_out(checkout, absent, env):
    """Of the changed paths that are not on disk: those that are no work. What a sparse checkout does not hold was
    never checked out; what HEAD does not have either is nowhere to be found (2026-12-23, 示例工位: `git add` fails on such
    a path, "did not match any files"). env: the snapshot's index, holding HEAD."""
    def listed(*args):
        return set(filter(None, (name for group in batches(absent) for name in run(
            checkout, "--literal-pathspecs", "ls-files", "-c", "-z", *args, "--", *group, env=env,
            timeout=SNAPSHOT_TIMEOUT).split("\0"))))
    kept = listed()
    if kept and is_sparse(checkout):
        kept &= listed("-i", "--exclude-from=" + str(Path(checkout).absolute() / ".git/info/sparse-checkout"))
    return set(absent) - kept


def staged_only(checkout, names):
    """[(mode, id, name)] of the index entries among names whose contents are in no commit here: `git add` was all
    that ever recorded them, so they are work although the file itself is not on disk."""
    rows = []
    for group in batches(names):
        for entry in run(checkout, "--literal-pathspecs", "ls-files", "-s", "-z", "--", *group).split("\0"):
            meta, _, name = entry.partition("\t")
            mode, oid, stage = meta.split() if meta else ("", "", "")
            if stage == "0":
                rows.append((mode, oid, name))
    if not rows:
        return rows
    # One walk for all of them, over trees only: what each commit put in place, by object ID. Not --find-object:
    # Git counts it as a pickaxe and first fetches every changed blob a partial clone left out, renames or not
    # (2.43 dies of it offline). A walk that fails raises, and the directory stays.
    committed = set()
    for line in run(checkout, "log", "--all", "--reflog", "-m", "--root", "--raw", "--no-abbrev", "--no-renames",
                    "--format=", timeout=SNAPSHOT_TIMEOUT).split("\n"):
        if line.startswith(":"):      # ":<old mode> <new mode> <old id> <new id> <status>\t<path>"
            committed.add(line.split(" ", 4)[3])
    return [row for row in rows if row[1] not in committed]


def snapshot(checkout, scratch, largest=None, most=None, exclude=(), *, local=False):
    """-> a commit (in scratch) holding the working tree as it is, or None when it matches HEAD.

    `git status` decides whether there is anything to save at all: a checkout with no uncommitted change is
    HEAD and costs one walk instead of hashing the whole tree. Only the changed paths are added, and the
    checkout's own objects are an alternate for the scratch object store, so unchanged blobs and subtrees are
    read from the checkout rather than written again (the old full-tree rehash timed out on 示例工位/示例工位/示例工位).
    exclude: files that never leave this machine (Policy.withhold): the snapshot has them as HEAD has them.
    local: write objects into the checkout for a resumable checkpoint. The index is still private and
    commit-tree still runs in scratch. Neither the checkout's refs nor its index change here."""
    if exclude:
        paths = [name for name in changed(checkout, each=True) if checkout / name not in exclude]
    else:
        paths = changed(checkout)
    if not paths:
        return None
    total = 0
    for name in paths:
        size = _size(checkout / name)
        total += size
        if size > (largest or MAX_FILE) or total > (most or MAX_TOTAL):
            raise Keep("dirty", f"{checkout.name}: uncommitted files too large to push ({name[:80]})")
    if ACTIVE.get() is not None:
        ACTIVE.get().fits(total)
    index = scratch / "snapshot.index"
    objects = Path(run(checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects"))
    env = {"GIT_INDEX_FILE": str(index)}
    if not local:
        env.update(GIT_OBJECT_DIRECTORY=str(scratch / "objects"), GIT_ALTERNATE_OBJECT_DIRECTORIES=str(objects))
    parent = head(checkout)
    run(checkout, "read-tree", *([parent] if parent else ["--empty"]), env=env, timeout=SNAPSHOT_TIMEOUT)
    sparse = ["--sparse"] if is_sparse(checkout) else []
    absent = [name for name in paths if not os.path.lexists(checkout / name)]
    skipped = left_out(checkout, absent, env) if absent else set()
    paths = [name for name in paths if name not in skipped]
    for mode, oid, name in staged_only(checkout, sorted(skipped)) if skipped and sparse else ():
        if SECRET.search(name):
            raise Keep("protected", f"{checkout.name}: {name[:80]}: a credential-like file only the index has")
        run(checkout, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{name}", env=env)
    for group in batches(paths):
        run(checkout, "--literal-pathspecs", "add", "-A", *sparse, "--", *group, env=env, timeout=SNAPSHOT_TIMEOUT)
    # a partial clone lacks the blobs it left out: the remote has them, and the push is checked there afterwards
    tree = run(checkout, "write-tree", *(["--missing-ok"] if sparse else []), env=env, timeout=SNAPSHOT_TIMEOUT)
    if parent and tree == run(checkout, "rev-parse", f"{parent}^{{tree}}"):
        return None
    if largest:      # a bundle: the same work gives the same commit, so a second round does not send it again
        when = run(checkout, "log", "-1", "--format=%ct", parent) if parent else "0"
        env = {"GIT_AUTHOR_DATE": f"@{when} +0000", "GIT_COMMITTER_DATE": f"@{when} +0000"}
    else:
        env = {"GIT_OBJECT_DIRECTORY": str(objects)} if local else None
    ident = ["-c", "user.name=" + (os.getenv("AGENT_RUNTIME_GIT_NAME") or "agent-runtime"),
             "-c", "user.email=" + (os.getenv("AGENT_RUNTIME_GIT_EMAIL") or "agent-runtime@localhost")]
    return run(scratch, *ident, "commit-tree", tree, *(["-p", parent] if parent else []),
               "-m", WIP_MESSAGE if local else
               "agent-runtime: uncommitted work left in the task directory", env=env)


def known_locally(checkout, references):
    """-> True when this checkout has nothing only it knows: no commits at all, or every tip already exists
    (same objects, from the task's own checkout or its mirror) in one of `references`. A checkout with
    uncommitted changes is never called known: its work would go with it."""
    try:
        tips_ = tips(checkout)
    except GitError:      # not a repository any more: nothing provable either way
        return False
    try:
        if changed(checkout):
            return False
    except GitError:
        return False
    if not tips_:    # an unborn branch can still have staged and untracked work
        return True
    for reference in references:
        try:
            if not set(tips_) - present(reference, tips_):
                return True
        except GitError:
            continue
    return False


def present(scratch, shas):
    """Those that are commits on this machine. Git is asked about each, except the ones no pack or directory has."""
    scratch, shas = Path(scratch), set(shas)
    dirs = git_safe.git_dirs(scratch) or ([scratch] if (scratch / "HEAD").is_file() else [])
    if dirs:
        shas -= git_lookup.absent(dirs[-1] / "objects", shas, lent())
    if not shas:
        return set()
    out = run(scratch, "cat-file", "--batch-check=%(objectname) %(objecttype)", stdin="\n".join(shas) + "\n")
    return {line.split()[0] for line in out.splitlines() if line.endswith(" commit")}


def here(repo, shas, sure=()):
    """present(), but only when the thousands that are not here can be told without asking Git for each of them.
    sure: commits known to be here, the answer if not."""
    shas, dirs = set(shas), git_safe.git_dirs(repo)
    found = shas.intersection(sure)
    rest = shas - found
    if not dirs or not rest:
        return found
    gone = git_lookup.absent(dirs[-1] / "objects", rest, lent())
    if gone or len(rest) <= git_lookup.FEW:
        try:
            found |= present(repo, rest - gone)
        except GitError:       # in a partial clone even one absent object can end the command
            pass
    return found


def remote_tips(scratch, url, net):
    out = run(scratch, "ls-remote", url, "refs/heads/*", "refs/tags/*", timeout=FETCH_TIMEOUT, network=net)
    branches = {}
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        branches[ref] = sha
    return branches


def related(checkout, remote, task_id):
    """The few remote branches this task's commits can be on: its own and its rescue branches (named after it), the
    branch checked out here, and the one it started from (its upstream, the remote's default branch, or the only
    remote-tracking refs a worker's checkout has)."""
    def ask(*args):
        try:
            return run(checkout, *args).split()
        except GitError:
            return []
    base = re.match(r"t_[0-9a-f]{16}", task_id)
    own = [ref[11:] for ref in remote if (base[0] if base else task_id) in ref and ref.startswith("refs/heads/")]
    names = [n[11:] for n in ask("symbolic-ref", "-q", "HEAD")]
    tracked = (ask("rev-parse", "--symbolic-full-name", "@{upstream}")
               + ask("symbolic-ref", "-q", "refs/remotes/origin/HEAD"))
    others = ask("for-each-ref", "--count=4", "--format=%(refname)", "refs/remotes")
    names += [ref.split("/", 3)[3] for ref in tracked + (others if len(others) < 4 else [])
              if ref.startswith("refs/remotes/") and ref.count("/") >= 3 and not ref.endswith("/HEAD")]
    return [n for n in dict.fromkeys(names + sorted(own)) if f"refs/heads/{n}" in remote][:FETCH_BRANCHES]


def look(scratch, url, net, branches):
    """Commits and trees of these branches, FETCH_DEPTH deep, no file contents. False: not fetched (nothing proven)."""
    limits = ACTIVE.get()
    before = _size(scratch)

    def watch():
        if _size(scratch) - before > limits.limit // 2:
            raise GitError("git fetch: too large")
    try:
        run(scratch, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", f"--depth={FETCH_DEPTH}",
            "--filter=blob:none", url, *[f"+refs/heads/{b}:refs/seen/{b}" for b in branches],
            timeout=min(FETCH_SECONDS, max(1, limits.left() / 3)), network=net, watch=watch)
        return True
    except GitError:
        return False
    finally:   # what a killed fetch leaves; and no lazy fetch of the contents left out, ever
        for left in (*scratch.glob("objects/pack/tmp_*"), scratch / "shallow.lock", scratch / "config.lock"):
            left.unlink(missing_ok=True)
        for option, key in (("--remove-section", f"remote.{url}"), ("--unset-all", "extensions.partialclone")):
            try:
                run(scratch, "config", "--file", str(scratch / "config"), option, key, timeout=10)
            except GitError:  # absent on versions which did not register a promisor
                pass


def lend(mirrors):
    """Every Git command of this rescue may read this machine's repository caches as well. -> whether that is new."""
    limits = ACTIVE.get()
    stores = os.pathsep.join(str(m / "objects") for m in mirrors
                             if os.pathsep not in str(m) and (m / "objects").is_dir())
    if limits is None or not stores or limits.borrow == stores:
        return False
    limits.borrow = stores
    return True


def lost_store(objects):
    """The checkout borrows objects from a directory that is gone (its cache was deleted)."""
    try:
        lines = (Path(objects) / "info/alternates").read_text(errors="replace").splitlines()
    except OSError:
        return False
    return any(line.strip() and not line.startswith("#") and not (Path(objects) / line.strip()).is_dir()
               for line in lines)


def lacking(scratch, wanted, known):
    """Something `wanted` needs, beyond the `known` commits, is not on this machine. Nothing is fetched. (示例工位: a sparse
    or partial clone leaves file contents out; a push that has to send them ends in "unable to read <id>".)"""
    try:
        out = run(scratch, "rev-list", "--objects", "--missing=print", "--stdin",
                  stdin="\n".join([*wanted, *("^" + k for k in known)]) + "\n", timeout=SNAPSHOT_TIMEOUT)
    except GitError:
        return True
    return any(line.startswith("?") for line in out.splitlines())


@contextmanager
def rescue_directory():
    """Report failures creating or writing the rescue without disclosing local paths."""
    try:
        with tempfile.TemporaryDirectory(prefix="ar-salvage-") as tmp:
            yield tmp
    except OSError as exc:
        if disk_full(exc):
            raise Deferred("no room for the rescue", no_room=True) from None
        raise Keep("git_error", f"rescue I/O failed ({errno_code(exc.errno) or type(exc).__name__})") from None


def borrowed(checkout, scratch, mirrors=(), shallow=None):
    """The throwaway repository: it reads the checkout's objects and has none of its settings."""
    run(scratch.parent, "init", "--bare", "--quiet", str(scratch))
    try:
        objects = git_safe.borrow(checkout, scratch, shallow=shallow)
    except git_safe.UnsafeConfig:
        raise GitError("cannot borrow object store") from None
    if lost_store(objects):
        lend(mirrors)


def published(checkout, scratch, receipt=None):
    """Commits that came from a remote, or went there: what the remote-tracking refs name, the worker's own push
    receipt, and where a shallow history was cut off."""
    known = run(checkout, "for-each-ref", "--format=%(objectname)", "refs/remotes").split()
    if (scratch / "shallow").is_file():
        known += (scratch / "shallow").read_text().split()
    return present(scratch, list(dict.fromkeys(known + ([receipt] if receipt else []))))


def committed_secret(scratch, heads, known, *, strict=False):
    """A credential in its own right (.env, a private key) that a commit about to be sent adds or changes: pushing it
    would take it off this machine for the first time. -> its path, or None. Looks at those commits only."""
    if not heads:
        return None
    out = run(scratch, "log", "-m", "--root", "--no-renames", "--diff-filter=AMT", "--raw", "--no-abbrev", "-z",
              "--format=", "--stdin", stdin="\n".join([*heads, *("^" + k for k in known)]) + "\n",
              timeout=SNAPSHOT_TIMEOUT)
    fields = out.split("\0")
    for meta, name in zip(fields, fields[1:]):
        meta = meta.lstrip("\n")
        if not meta.startswith(":"):
            continue
        base = name.rsplit("/", 1)[-1]
        if REAL.search(base) or (strict and any(SECRET.search(p) for p in Path(name).parts)):
            return name
        if base.lower().endswith((".pem", ".key")):
            try:
                if PRIVATE.search(run(scratch, "cat-file", "blob", meta.split()[3]).encode("utf-8", "replace")):
                    return name
            except GitError:      # its contents are not here to look at
                return name
    return None


def bundle(checkout: Path, label: str, send, *, receipt=None, mirrors=(), alone=False, dry_run=False,
           exclude=(), strict_secrets=False, sparse_restore=False, verified_bases=None) -> str:
    """There is no remote to push to: the commits no remote has and a snapshot of the uncommitted changes go into one
    git bundle, and send(file) hands it over (it raises when it could not). -> "already_pushed" when there is nothing
    of the kind, else "bundled"."""
    with budget() as limits, rescue_directory() as tmp:
        before, limits.most = limits.most, 4 * BUNDLE_MAX
        too_large = Keep("bundle_too_large", f"{label}: unpushed work over {BUNDLE_MAX >> 20} MiB")
        try:
            limits.watch(tmp)
            scratch, out = Path(tmp) / "s.git", Path(tmp) / "work.bundle"
            borrowed(checkout, scratch, mirrors)
            unsafe_key = has_unsafe_config(checkout)
            if unsafe_key:
                # A rejected filter/include must never execute while making the
                # rescue. Read only refs through the neutral bare repository and
                # bundle the committed objects that are already present.
                dirs = git_safe.git_dirs(checkout)
                gitdir = dirs[0].resolve() if dirs else None
                if gitdir is None:
                    raise Keep("UNSAFE_GIT_CONFIG", f"{label}: {unsafe_key}")
                dirty = _unsafe_snapshot(checkout, scratch, gitdir, exclude)
                heads = run(scratch, f"--git-dir={gitdir}", "rev-list", "--no-walk", "--all", "--reflog").split()
                head = run(scratch, f"--git-dir={gitdir}", "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
                if dirty:
                    heads.append(dirty)
                if head and head not in heads:
                    heads.append(head)
                if not heads:
                    raise Keep("UNSAFE_GIT_CONFIG", f"{label}: {unsafe_key}")
                for n, sha in enumerate(dict.fromkeys(heads), 1):
                    run(scratch, "update-ref", f"refs/rescue/{n}", sha)
                if dry_run:
                    raise Keep("UNSAFE_GIT_CONFIG", f"{label}: {unsafe_key}")
                run(scratch, "bundle", "create", "--quiet", str(out), "--all", timeout=SNAPSHOT_TIMEOUT)
                if out.stat().st_size > BUNDLE_MAX:
                    raise Keep("bundle_too_large", f"{label}: untrusted-config bundle over {BUNDLE_MAX >> 20} MiB")
                run(scratch, "bundle", "verify", "--quiet", str(out), timeout=SNAPSHOT_TIMEOUT)
                send(out)
                return "bundled"
            try:
                dirty = snapshot(checkout, scratch, limits.most, limits.most, exclude)
            except Keep as exc:
                raise too_large if exc.code == "dirty" else exc
            local = ([dirty] if dirty else []) + tips(checkout, alone)
            if not local:
                return "already_pushed"
            # An explicit set (even empty) must not be extended by writable tracking refs
            # or shallow boundaries. Without a verified base a truncated walk is unsafe.
            known = published(checkout, scratch, receipt) if verified_bases is None else verified_bases
            if verified_bases is not None and not known and (scratch / "shallow").is_file():
                raise Keep("unpushed_kept", f"{label}: unverified shallow history")
            listed = "\n".join([*local, *("^" + k for k in known)]) + "\n"
            pending = set(run(scratch, "rev-list", "--stdin", stdin=listed).split())
            heads = [t for t in dict.fromkeys(local) if t in pending]
            if not heads:
                return "already_pushed"
            secret = committed_secret(scratch, heads, known, strict=strict_secrets)
            if secret:
                raise Keep("protected", f"{label}/{secret[:120]}: a credential in a commit no remote has")
            if dry_run:
                raise Keep("unpushed_kept", f"{label}: bundle required (dry run)")
            if len(heads) > 1:
                heads = run(scratch, "merge-base", "--independent", *heads).split()
            if lacking(scratch, heads, known) and not (lend(mirrors) and not lacking(scratch, heads, known)):
                raise Keep("objects_missing", f"{label}: objects of the unpushed work are not on this machine")
            edge = [line[1:] for line in run(scratch, "rev-list", "--boundary", "--stdin", stdin="\n".join(
                [*heads, *("^" + k for k in known)]) + "\n").splitlines() if line.startswith("-")]
            names = [f"refs/heads/rescue{'-%d' % n if n > 1 else ''}" for n in range(1, len(heads) + 1)]
            for name, sha in zip(names, heads):
                run(scratch, "update-ref", name, sha)
            # A partial checkout can verify every prerequisite commit yet lack a blob
            # used as a thin delta base. Older Git has no bundle create --no-thin.
            # Disable delta search for this invocation only, retaining the exclusions.
            packing = ("-c", "pack.window=0") if sparse_restore and edge else ()
            run(scratch, *packing, "bundle", "create", "--quiet", str(out), *names, "--stdin",
                stdin="".join(f"^{e}\n" for e in edge), timeout=SNAPSHOT_TIMEOUT)
            if out.stat().st_size > BUNDLE_MAX:
                raise too_large
            run(scratch, "bundle", "verify", "--quiet", str(out), timeout=SNAPSHOT_TIMEOUT)
            started = time.monotonic()
            send(out)
            limits.ends += time.monotonic() - started       # the transfer has a limit of its own
            return "bundled"
        except Deferred as exc:
            if not exc.no_room and limits.left() > 0:
                raise too_large from None
            raise Deferred(f"{label}: {exc.detail}", exc.no_room) from None
        except GitError as exc:
            raise Keep("git_error", f"{label}: bundle: {detail(exc)}"[:400]) from None
        finally:
            limits.scratch, limits.most = None, before


def cost(checkout):
    """Bytes of uncommitted work, for doing the cheap rescues first (unreadable: last)."""
    try:
        if has_unsafe_config(checkout):
            return SCRATCH_MAX
        return sum(_size(checkout / name) for name in changed(checkout))
    except (GitError, Keep, OSError):
        return SCRATCH_MAX


def _unsafe_snapshot(checkout: Path, scratch: Path, gitdir: Path, exclude=()):
    """Snapshot a worktree without opening its config driven filters."""
    neutral = lambda *args, env=None: run(
        scratch, f"--git-dir={gitdir}", f"--work-tree={checkout}", *args, env=env,
        timeout=SNAPSHOT_TIMEOUT)
    parent = neutral("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    index = scratch.parent / "unsafe-snapshot.index"
    env = {"GIT_INDEX_FILE": str(index), "GIT_OBJECT_DIRECTORY": str(scratch / "objects"),
           "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(scratch / "objects")}
    run(scratch, "read-tree", *([parent] if parent else ["--empty"]), env=env)
    rows = neutral("ls-files", "--cached", "--stage", "-z")
    flags = neutral("ls-files", "-v", "-z")
    skip = {row[2:] for row in flags.split("\0") if row.startswith("S ")}
    entries = {}
    for row in rows.split("\0"):
        meta, sep, name = row.partition("\t")
        if not sep:
            continue
        fields = meta.split()   # "<mode> <object> <stage>"
        if len(fields) != 3:
            raise GitError("unexpected index listing")
        if fields[2] == "0":
            entries[name] = (fields[0], fields[1])
            run(scratch, "update-index", "--add", "--cacheinfo", fields[0], fields[1], name, env=env)
        else:   # unmerged: the working-tree file is what the snapshot keeps
            entries.setdefault(name, (fields[0], None))
    excluded = set()
    for item in exclude or ():
        try:
            excluded.add(str(Path(item).relative_to(checkout)))
        except (ValueError, TypeError):
            excluded.add(str(item))

    def hash_path(path):
        if path.is_symlink():
            data = os.fsencode(os.readlink(path))
            with git_safe.command(scratch, ["hash-object", "--stdin", "-w"], env=git_safe.environment()) as (cmd, e):
                proc = subprocess.run(gently(cmd), input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      env=e, check=False)
            if proc.returncode:
                raise GitError("cannot hash symlink")
            return os.fsdecode(proc.stdout).strip()
        return run(scratch, "hash-object", "-w", "--no-filters", "--", str(path), env=env,
                   timeout=SNAPSHOT_TIMEOUT)

    def apply(name, mode=None):
        if name in excluded:
            return
        path = checkout / name
        if not os.path.lexists(path):
            if name not in skip:
                run(scratch, "update-index", "--remove", "--", name, env=env)
            return
        if path.is_dir():
            return
        oid = hash_path(path)
        old_mode = entries.get(name, (None, None))[0]
        if path.is_symlink():
            mode = "120000"
        elif mode is None:
            mode = "100755" if os.access(path, os.X_OK) else "100644"
            if old_mode == "100755" and mode == "100644":
                mode = "100755" if os.stat(path).st_mode & 0o111 else "100644"
        if entries.get(name) != (mode, oid):
            run(scratch, "update-index", "--add", "--cacheinfo", mode, oid, name, env=env)

    for name in list(entries):
        apply(name)
    untracked = neutral("ls-files", "--others", "--exclude-standard", "-z")
    for name in untracked.split("\0"):
        if name and name not in entries:
            apply(name, "120000" if (checkout / name).is_symlink() else None)
    tree = run(scratch, "write-tree", env=env)
    if parent and tree == run(scratch, "rev-parse", f"{parent}^{{tree}}"):
        return None
    return run(scratch, "-c", "user.name=agent-runtime", "-c", "user.email=agent-runtime@localhost",
               "commit-tree", tree, *( ["-p", parent] if parent else []),
               "-m", "agent-runtime: uncommitted work left in the task directory")


def salvage(checkout: Path, url: str, task_id: str, label: str, trusted=False, *, dry_run=False,
            mirrors=(), alone=False, exclude=(), receipt=None) -> str:
    """-> already_pushed / unpushed_rescued / dirty_rescued; Keep(push_failed / dirty / git_error) otherwise, or
    Deferred when it would take too long or too much room."""
    with budget() as limits:
        try:
            return _salvage(checkout, url, task_id, label, trusted, dry_run, limits, mirrors, alone, exclude, receipt)
        except Deferred as e:
            raise Deferred(f"{label}: {e.detail}", e.no_room) from None
        finally:
            limits.scratch = None


def _salvage(checkout, url, task_id, label, trusted, dry_run, limits, mirrors=(), alone=False, exclude=(),
             receipt=None):
    net = "trusted" if trusted else "remote"
    unsafe_key = has_unsafe_config(checkout)
    if unsafe_key:
        raise Keep("UNSAFE_GIT_CONFIG", f"{label}: {unsafe_key}")
    with rescue_directory() as tmp:
        limits.watch(tmp)
        scratch = Path(tmp) / "s.git"
        try:
            borrowed(checkout, scratch, mirrors)
            dirty = snapshot(checkout, scratch, exclude=exclude)
            local = tips(checkout, alone) + ([dirty] if dirty else [])
        except GitError as e:
            raise Keep("git_error", f"{label}: {e}")
        if not local:
            return "already_pushed"          # an empty repository: nothing to lose
        try:
            remote = remote_tips(scratch, url, net)
        except GitError as e:
            raise Keep("push_failed", f"{label}: cannot list the remote ({detail(e)})")
        try:
            def unknown():
                known = present(scratch, list(set(remote.values())))
                return set(run(scratch, "rev-list", "--stdin",
                               stdin="\n".join(local + ["^" + k for k in known]) + "\n").split())
            pending = unknown()
            if pending and not dirty:   # the remote may have moved past what is here (merged, then more on top)
                names = related(checkout, remote, task_id)
                here = present(scratch, [remote[f"refs/heads/{n}"] for n in names])
                names = [n for n in names if remote[f"refs/heads/{n}"] not in here]
                if names and look(scratch, url, net, names):
                    pending = unknown()
            if not pending:
                return "already_pushed"
            heads = [t for t in local if t in pending]
            if len(heads) > 1:
                heads = run(scratch, "merge-base", "--independent", *heads).split()
            def secret():
                known = present(scratch, list(set(remote.values()))) | published(checkout, scratch, receipt)
                return committed_secret(scratch, heads, known)
            found = secret()
            names = related(checkout, remote, task_id) if found else []
            if names and look(scratch, url, net, names):
                found = secret()      # the remote has moved on: what it already has is no news to it
            if found:
                raise Keep("protected", f"{label}/{found[:120]}: a credential in a commit the remote does not have")
            sha = heads[0]
            if len(heads) > 1:   # several unpublished lines of work: one commit that holds them all
                tree = run(scratch, "rev-parse", f"{sha}^{{tree}}")
                sha = run(scratch, "-c", "user.name=agent-runtime", "-c", "user.email=agent-runtime@localhost",
                          "commit-tree", tree, *[a for h in heads for a in ("-p", h)],
                          "-m", f"agent-runtime: rescue of {len(heads)} unpublished heads")
            if not dry_run:
                def short():
                    return lacking(scratch, [sha], present(scratch, list(set(remote.values()))))
                missing = short()
                if missing:     # commits and trees of the task's branches show which contents need not be sent
                    names = related(checkout, remote, task_id)
                    missing = not (names and look(scratch, url, net, names)) or short()
                if missing and lend(mirrors):
                    missing = short()
                if missing:
                    raise Keep("objects_missing", f"{label}: objects of the unpushed work are not on this machine")
        except GitError as e:
            raise Keep("git_error", f"{label}: {e}")
        if dry_run:
            raise Keep("unpushed_kept", f"{label}: rescue push required (dry run)")
        try:
            lfs = git_safe.lfs_push_args(checkout, url, sha)
            if lfs:
                run(scratch, *lfs, timeout=PUSH_TIMEOUT, network=net)
        except (GitError, git_safe.UnsafeConfig):
            raise Keep("push_failed", f"{label}: Git LFS upload failed") from None
        branch = f"ar/{task_id}-rescue"
        error = ""
        for name in (branch, f"{branch}-{sha[:10]}"):
            try:
                # negotiate: what the remote has is asked for, so an old base does not send its whole history
                run(scratch, "push", "--quiet", "--no-verify", url, f"{sha}:refs/heads/{name}",
                    timeout=PUSH_TIMEOUT, network=net, env=NEGOTIATE)
            except GitError as e:
                error = detail(e)          # what Git and the remote said, sanitized
                continue     # a rescue branch that diverged is never forced: a second name
            try:
                if remote_tips(scratch, url, net).get(f"refs/heads/{name}") == sha:
                    return "dirty_rescued" if dirty and dirty in pending else "unpushed_rescued"
                error = f"{name} is not {sha[:12]} on the remote after the push"
            except GitError as e:
                error = f"push not confirmed: {detail(e)}"
            break
        raise Keep("push_failed", f"{label}: {error}"[:400])
