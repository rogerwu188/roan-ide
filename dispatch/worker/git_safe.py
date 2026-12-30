"""The worker's Git boundary. Callers retain their own deadlines, progress and resource limits.

Local commands run offline. Only worker-selected transports in a clean directory get the
machine's Git authentication. Never start a local transport with a task directory as its
server: upload-pack would read a second, uncontrolled config.
"""
import contextvars
import os
import re
import shutil
import stat
import subprocess
import tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path

from worker import pace
from worker.clean_policy import disk_full, git_dirs

SSH = "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20"
PREVIEW = contextvars.ContextVar("git_preview", default=False)
PROXY_VARS = ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
              "ALL_PROXY", "all_proxy")
PUSH_CREDENTIAL_VARS = ("GH_TOKEN", "GITHUB_TOKEN")
OPTIONS = (
    "core.fsmonitor=false", "core.untrackedCache=false", "core.pager=cat", "core.editor=false",
    "sequence.editor=false", "core.askPass=false", "diff.external=false", "interactive.diffFilter=",
    "commit.gpgSign=false", "tag.gpgSign=false", "push.gpgSign=false", "log.showSignature=false",
    "gpg.program=false", "gpg.ssh.program=false", "gpg.x509.program=false", "gpg.openpgp.program=false",
    # Rename detection can require lazy-fetching excluded blobs in sparse snapshots.
    "status.renames=false", "status.submoduleSummary=false",
    "protocol.ext.allow=never", "core.gitProxy=none",
    "submodule.recurse=false", "fetch.recurseSubmodules=false",
    # Do not spawn Git in a borrowed object store to enumerate its refs.
    "core.alternateRefsCommand=true",
    "push.recurseSubmodules=no", "push.followTags=false", "credential.interactive=false",
    "gc.auto=0", "gc.autoDetach=false", "gc.worktreePruneExpire=never", "maintenance.auto=false",
    "http.lowSpeedLimit=1000", "http.lowSpeedTime=60",
)
# Git has no wildcard -c or way to turn off the repository config. Do not let a command
# that can convert file contents run with a task-defined driver (including via an include).
DRIVERS = re.compile(rb"^(?:include(?:if)?\.|filter\.|core\.worktree$|diff\..+\.(?:command|textconv)$"
                     rb"|merge\..+\.driver$|interactive\.difffilter$|gc\.recentobjectshook$"
                     rb"|tar\..+\.command$|lfs\.(?:extension\.|customtransfer\.|standalonetransferagent$))", re.I)

STANDARD_LFS = {
    "filter.lfs.clean": "git-lfs clean -- %f",
    "filter.lfs.smudge": "git-lfs smudge -- %f",
    "filter.lfs.process": "git-lfs filter-process",
    "filter.lfs.required": "true",
    "lfs.repositoryformatversion": "0",
    "merge.lfs.driver": "git-lfs merge-driver %O %A %B %L",
}


class UnsafeConfig(ValueError):
    code = "UNSAFE_GIT_CONFIG"

    def __init__(self, detail="untrusted repository configuration", *, key=None):
        self.key = key
        detail = str(detail)
        if key and key not in detail:
            detail = f"{detail}: {key}"
        super().__init__(detail)


def _config_entries(file: Path, hooks: str):
    """Read one config file as key/value pairs without following includes."""
    env = environment()
    args = ["config", "--file", str(file.absolute()), "--no-includes", "-z", "--get-regexp", ".*"]
    cmd = _argv(Path("/"), args, hooks, env)
    def read(cmd, seconds):
        try:
            return subprocess.run(cmd, env=env, capture_output=True, stdin=subprocess.DEVNULL,
                                  timeout=pace.left(seconds))
        except subprocess.TimeoutExpired:
            if pace.cut():       # the directory's own time is over, not a verdict on its config
                raise pace.TimeUp from None
            raise
    try:
        result = read(pace.gently(cmd), 10)
    except subprocess.TimeoutExpired:
        # At idle priority a busy disk can keep one tiny read waiting for as long as it is busy.
        if pace.gently(cmd) == cmd:
            raise
        result = read(cmd, 30)
    if result.returncode:
        raise UnsafeConfig("cannot inspect repository config")
    entries = []
    for row in result.stdout.split(b"\0"):
        if not row:
            continue
        key, sep, value = row.partition(b"\n")
        if not sep:
            raise UnsafeConfig("malformed repository config")
        entries.append((key.decode("utf-8", "replace"), value.decode("utf-8", "replace")))
    return entries


def _unsafe_key(key: str, value: str):
    low = key.lower()
    standard = STANDARD_LFS.get(low)
    if standard is not None:
        return None if value == standard else key
    if low.startswith("filter.lfs.") or low == "lfs.repositoryformatversion" or low == "merge.lfs.driver":
        return key
    return key if DRIVERS.match(key.encode()) else None


def _empty_hooks():
    """A private empty hooks directory, including for config inspection during cleanup."""
    if PREVIEW.get():
        return nullcontext(os.devnull)
    try:
        return tempfile.TemporaryDirectory(prefix="ar-git-hooks-")
    except OSError as exc:
        if not disk_full(exc):
            raise
        # Inspection must still work without allocating an inode. No hook
        # name can resolve beneath the null device.
        return nullcontext(os.devnull)


def unsafe_config_key(path, *, retiring=False, strict=False):
    """Return the untrusted config key, or None when repository config is safe.

    This is intentionally independent of Git's include processing. Values are used
    only to recognize Git LFS's documented defaults, never returned to callers.
    strict: a read that failed or timed out is raised, not taken for an unsafe key.
    """
    path = Path(path).absolute()
    dirs = git_dirs(path)
    if not dirs and os.path.lexists(path / ".git"):
        return "gitdir"
    if not dirs:
        return None
    try:
        for directory in dirs:
            for name in ("config", "config.worktree"):
                file = directory / name
                if not os.path.lexists(file):
                    continue
                st = file.lstat()
                if not stat.S_ISREG(st.st_mode) or st.st_size > 8 << 20:
                    return "config"
                # A neutral hook path prevents a task supplied hook from running
                # while Git parses the file.
                with _empty_hooks() as hooks:
                    for key, value in _config_entries(file, hooks):
                        if retiring and (key.lower() in ("core.hookspath", "core.sshcommand", "core.fsmonitor")
                                         or key.lower().startswith("alias.")):
                            return key
                        bad = _unsafe_key(key, value)
                        if bad:
                            return bad
    except (OSError, subprocess.SubprocessError):
        if strict:
            raise
        return "config"
    except (UnicodeError, UnsafeConfig):
        return "config"
    return None


def environment(*, network=False, fresh=False):
    """Construct, never inherit and redact. 'fresh' is the worker's private initial checkout only."""
    env = {k: os.environ[k] for k in ("TMPDIR", "TMP", "TEMP", "TZ") if k in os.environ}
    env.update(PATH=os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p)), LC_ALL="C",
               GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="true", SSH_ASKPASS="true", GCM_INTERACTIVE="never",
               GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_PAGER="cat", GIT_EDITOR="false",
               GIT_SEQUENCE_EDITOR="false", GIT_SSH_COMMAND="false", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, HOME=os.devnull, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    if network in ("file", "anonymous"):
        # A local transfer or an unverified promisor query has no access to machine auth.
        env["GIT_ALLOW_PROTOCOL"] = "file" if network == "file" else "https:file"
        if network == "anonymous":
            for key in PROXY_VARS:
                if key in os.environ:
                    env[key] = os.environ[key]
        return env
    if network:
        # Only the worker's Git configuration, SSH and certificate settings. The
        # task-side repository is never the cwd of a credentialed push.
        for key in ("HOME", "XDG_CONFIG_HOME", "GH_CONFIG_DIR", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM",
                    "SSH_AUTH_SOCK", "SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO"):
            if key == "GIT_CONFIG_NOSYSTEM":
                env[key] = "1"
                continue
            if key in os.environ:
                env[key] = os.environ[key]
            else:
                env.pop(key, None)
        for key in PROXY_VARS:
            if key in os.environ:
                env[key] = os.environ[key]
        # The parent process may carry a restrictive or task supplied value. The
        # worker chooses the protocols for each operation itself.
        protocols = "https:ssh" if network == "remote" else "file:https:ssh:git:http"
        env["GIT_ALLOW_PROTOCOL"] = protocols
        env["GIT_SSH_COMMAND"] = os.getenv("GIT_SSH_COMMAND") or SSH
        if PREVIEW.get():
            # A read-only inventory must not enroll a new host or refresh known_hosts.
            env["GIT_SSH_COMMAND"] = ("ssh -o BatchMode=yes -o StrictHostKeyChecking=yes "
                                      "-o UpdateHostKeys=no -o ConnectTimeout=15")
        if network == "push":
            for key in PUSH_CREDENTIAL_VARS:
                if key in os.environ:
                    env[key] = os.environ[key]
        if fresh:  # sparse_prep populates a private partial clone during checkout
            env.pop("GIT_NO_LAZY_FETCH", None)

    # Preserve worker URL aliases for mirror reads and the worker's LFS filter for
    # initial materialization. Do not forward arbitrary GIT_CONFIG_COUNT entries.
    settings = []
    if network or fresh:
        count = os.getenv("GIT_CONFIG_COUNT", "0")
        for i in range(min(int(count), 256) if count.isdecimal() else 0):
            key = os.getenv(f"GIT_CONFIG_KEY_{i}", "")
            if ((network and re.fullmatch(r"url\..+\.(?:insteadof|pushinsteadof)", key, re.I))
                    or (fresh and re.fullmatch(r"filter\.lfs\.(?:smudge|process|clean|required)", key, re.I))):
                settings.append((key, os.environ[f"GIT_CONFIG_VALUE_{i}"]))
    if fresh and not any(k.lower().startswith("filter.lfs.") for k, _ in settings) and shutil.which(
            "git-lfs", path=env["PATH"]):
        settings.extend((("filter.lfs.process", "git-lfs filter-process"),
                         ("filter.lfs.required", "true")))
    if settings:
        env["GIT_CONFIG_COUNT"] = str(len(settings))
        for i, (key, value) in enumerate(settings):
            env[f"GIT_CONFIG_KEY_{i}"] = key
            env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def _argv(path, args, hooks, env):
    options = [*OPTIONS, f"core.hooksPath={hooks}", "core.sshCommand=false"]
    if env["GIT_SSH_COMMAND"] == "false":
        options.append("credential.helper=")
    if PREVIEW.get() or pace.CURRENT.get() is not None:
        # The default 1 GiB mmap window alone can exceed the whole cleaner budget.
        options.extend(("core.packedGitWindowSize=16m", "core.packedGitLimit=96m",
                        "core.deltaBaseCacheLimit=32m", "index.threads=1", "pack.threads=1", "core.preloadIndex=false"))
    layout = ["--git-dir=.git", "--work-tree=."] if (path / ".git").is_symlink() else []
    return ["git", "--no-pager", "-C", str(path), *layout,
            *(v for option in options for v in ("-c", option)), *args]


def _check_drivers(path, hooks):
    # Inspect the shared config AND the per-worktree config, as data from a neutral cwd.
    # A parser failure, redirect or an unreadable file must not be mistaken for "no keys".
    dirs = git_dirs(path)
    if not dirs and os.path.lexists(path / ".git"):
        raise UnsafeConfig("unresolved git directory")
    if dirs and ((path / ".git").is_file() or os.path.lexists(dirs[0] / "commondir")):
        # Git's interpretation of the indirection must agree with ours (trailing
        # spaces, symlinks and ".." can otherwise point the check at a decoy).
        env = environment()
        args = ["rev-parse", "--absolute-git-dir", "--path-format=absolute", "--git-common-dir"]
        try:
            result = subprocess.run(pace.gently(_argv(path, args, hooks, env)), env=env, capture_output=True,
                                    stdin=subprocess.DEVNULL, timeout=pace.left(10))
        except subprocess.TimeoutExpired:
            if pace.cut():
                raise pace.TimeUp from None
            raise
        actual = os.fsdecode(result.stdout).splitlines()
        if result.returncode or len(actual) != 2 or any(
                Path(name).resolve() != d.resolve() for name, d in zip(actual, (dirs[0], dirs[-1]))):
            raise UnsafeConfig("ambiguous worktree config")
    for directory in dirs:
        for name in ("config", "config.worktree"):
            file = directory / name
            if not os.path.lexists(file):
                continue
            st = file.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > 8 << 20:
                raise UnsafeConfig("invalid repository config")
            env = environment()
            for key, value in _config_entries(file, hooks):
                bad = _unsafe_key(key, value)
                if bad:
                    raise UnsafeConfig("untrusted repository config", key=bad)


@contextmanager
def command(path, args, *, env=None, network=False, fresh=False):
    """One argv / environment for sync, async, prep progress and budgeted cleanup."""
    path = Path(path or "/").absolute()
    if env is None:
        env = environment(network=network, fresh=fresh)
    env["GIT_CEILING_DIRECTORIES"] = str(path.parent)
    with _empty_hooks() as hooks:
        args = list(args)
        i = 0
        while i < len(args) and args[i] in ("-c", "--literal-pathspecs"):
            i += 2 if args[i] == "-c" else 1
        verb = args[i]
        if verb in ("push", "lfs", "ls-remote", "fetch") and os.path.lexists(path / ".git"):
            raise UnsafeConfig("transport in a working tree")
        if verb in ("push", "fetch", "ls-remote", "lfs") and any(
                v.startswith(("/", "file://", "remote.origin.url=/", "remote.origin.url=file://")) for v in args):
            # Even a server-side local hook must not inherit worker authentication.
            for key in ("SSH_AUTH_SOCK", "XDG_CONFIG_HOME", "GH_CONFIG_DIR", *PUSH_CREDENTIAL_VARS):
                env.pop(key, None)
            env.update(HOME=os.devnull, GIT_SSH_COMMAND="false", GIT_CONFIG_NOSYSTEM="1",
                       GIT_CONFIG_GLOBAL=os.devnull)
        if verb in ("add", "commit", "status", "checkout", "read-tree", "update-index", "write-tree",
                    "sparse-checkout", "worktree", "restore", "reset", "merge", "hash-object", "archive",
                    "diff", "diff-index", "switch", "gc", "repack", "prune"):
            _check_drivers(path, hooks)
            if verb == "worktree" and args[i + 1] == "remove":
                _check_drivers(path / args[-1], hooks)
        if PREVIEW.get() and verb in ("status", "diff", "diff-index"):
            # Even 'git status' may populate .git/lfs/objects via a clean filter.
            args[i:i] = ["-c", "filter.lfs.clean=", "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false"]
            i += 6
        elif verb in ("status", "add", "commit", "diff", "diff-index", "update-index") and shutil.which(
                "git-lfs", path=env["PATH"]):
            # The trusted clean filter turns materialized media back into pointers
            # for comparisons and snapshots. No smudge, transfer or task-defined filter.
            args[i:i] = ["-c", "filter.lfs.clean=git-lfs clean -- %f", "-c", "filter.lfs.required=true"]
            i += 4
        if verb in ("diff", "diff-index", "diff-tree", "log", "show"):
            args[i+1:i+1] = ["--no-ext-diff", "--no-textconv"]
        if verb in ("status", "diff", "diff-index"):
            # Never recurse into nested submodules. Project cleanup applies a
            # separate conservative .gitmodules policy.
            args = [v for v in args if v != "--ignore-submodules=none"]
            args.insert(i + 1, "--ignore-submodules=all")
        if verb == "init" and "--template=" not in args:
            args.insert(i + 1, "--template=")
        yield _argv(path, args, hooks, env), env


def borrow(checkout, scratch, shallow=None):
    """Only the object store and shallow boundary cross into a clean, worker-owned bare repo.

    `shallow`: a commit to use as the boundary when the checkout has none of its own (for example after
    the executor ran `git fetch --unshallow origin`: the full history is now local but the borrowed
    mirror still lacks old blobs). Without a boundary the throwaway repository walks past the task's
    base into objects a partial clone never downloaded and the push dies with "unable to read <oid>"."""
    dirs = git_dirs(checkout)
    if not dirs:
        raise UnsafeConfig("missing repository")
    common = dirs[-1].resolve(strict=True)
    objects = common / "objects"
    if objects.is_symlink() or "\n" in str(objects) or "\r" in str(objects):
        raise UnsafeConfig("unsafe object directory")
    info = scratch / "objects/info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "alternates").write_bytes(os.fsencode(objects) + b"\n")
    boundary = common / "shallow"
    if os.path.lexists(boundary):
        if not stat.S_ISREG(boundary.lstat().st_mode):
            raise UnsafeConfig("invalid shallow boundary")
        shutil.copyfile(boundary, scratch / "shallow")
    elif isinstance(shallow, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", shallow):
        (scratch / "shallow").write_text(shallow + "\n")
    else:
        # The checkout borrows a mirror that is still shallow (the boundary was removed by --unshallow).
        # Its cut is what the remote already has; keep it so pack-objects never reads objects it lacks.
        for line in _alternates(objects):
            cut = line.parent / "shallow"
            if line.is_dir() and cut.is_file() and not cut.is_symlink():
                try:
                    entries = [x for x in cut.read_text().split() if re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", x)]
                except (OSError, UnicodeDecodeError):
                    entries = []
                if entries:
                    (scratch / "shallow").write_text("\n".join(entries) + "\n")
                break
    return objects


def _alternates(objects: Path):
    """Object directories this store borrows from (recursively, bounded)."""
    seen, todo = set(), [objects]
    while todo and len(seen) < 8:
        current = todo.pop(0)
        if current in seen:
            continue
        seen.add(current)
        try:
            lines = (current / "info/alternates").read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            target = Path(line)
            if not target.is_absolute():
                target = (current / target).resolve()
            if target.is_dir():
                yield target
                todo.append(target)


def lfs_push_args(checkout, url, sha):
    """Replacement for the executable pre-push hook. Run only in the publication repo.

    Give the worker's git-lfs the original media store and URL, never the task's lfs.url,
    .lfsconfig, transfer adapters, hooks or credentials. The bare HEAD is unborn.
    """
    dirs = git_dirs(checkout)
    if not dirs:
        raise UnsafeConfig("missing LFS storage")
    common = dirs[-1].resolve(strict=True)
    store = common / "lfs"
    if not (store / "objects").is_dir():
        return None
    if store.is_symlink() or (store / "objects").is_symlink():
        raise UnsafeConfig("unsafe LFS storage")
    return ["-c", f"lfs.storage={store}", "-c", f"remote.origin.url={url}", "lfs", "push", "origin", sha]
