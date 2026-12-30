"""Automatic maintenance of explicitly enrolled project trees."""
import fcntl
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path

from worker import children, cleanup_audit, git_safe, pace
from worker.clean_policy import CURRENT, DAY, Keep, SECRET, git_marker, valid_root

TEMP = {"tmp", ".tmp", "dist-tmp", "build-tmp", "__pycache__", ".pytest_cache"}


def gently(cmd):
    """A command of a cleanup round runs at the lowest priority: the tasks on this machine come first."""
    return pace.quiet(cmd) if CURRENT.get() is not None else cmd


def git(path, *args, gc=False, allow=(0,), local_only=False, timeout=60, stdin=None, anonymous=False, stop=None):
    # The maintenance policy for enrolled projects also publishes a worktree tip.
    if args[0] == "push" and (Path(path) / ".git").exists():
        from worker import prep
        with prep.publication(path) as scratch:
            return git(scratch, *args, timeout=timeout, local_only=local_only)
    network = ("push" if args[0] == "push" else ("anonymous" if anonymous else True)) \
              if not local_only and args[0] in ("push", "ls-remote") else False
    try:
        with git_safe.command(path, args, network=network) as (cmd, env):
            with children.child(pace.quiet(cmd) if gc else gently(cmd), env=env,
                                stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
                data, until = None if stdin is None else stdin.encode(), time.monotonic() + pace.left(300 if gc else timeout)
                while True:
                    try:
                        left = max(0, until - time.monotonic())
                        out, err = process.communicate(data, timeout=min(0.5, left) if stop else left)
                        break
                    except subprocess.TimeoutExpired:
                        data = None      # communicate() keeps what it has not sent yet
                        if pace.cut():
                            children.end(process)
                            raise pace.TimeUp from None
                        if stop and stop():
                            children.end(process)
                            raise Keep("running", "an order has come") from None
                        if time.monotonic() >= until:
                            children.end(process)
                            raise
    except git_safe.UnsafeConfig as exc:
        raise Keep("unsafe_repo", f"{Path(path).name}: {exc.code} ({exc.key or 'config'})") from None
    if process.returncode not in allow:
        from worker import salvage      # it imports the module this one does; Git's words without paths or URLs
        why = salvage.summary(os.fsdecode(err))[:120]
        raise Keep("git_error", f"git {args[0]} exited {process.returncode} in {Path(path).name}"
                                + (f": {why}" if why else ""))
    return os.fsdecode(out).rstrip("\n")


def clean(path, *, local_only=False, ignored=True):
    """HEAD of a checkout without changes; Keep("dirty") otherwise. ignored: files Git ignores count as changes."""
    # Runtime Git commands may inspect, commit and push a repository with
    # submodules using --ignore-submodules=all. The enrolled-project cleanup
    # decision stays conservative because nested worktrees are outside this
    # directory's inspection boundary.
    if (Path(path) / ".gitmodules").is_file():
        raise Keep("unsafe_repo", f"{Path(path).name}: .gitmodules requires conservative cleanup")
    def read(*args, **kwargs):
        return git(path, *args, local_only=local_only, **kwargs)

    # A checkout can hide changes from status via skip-worktree or assume-unchanged.
    unsafe_key = git_safe.unsafe_config_key(path)
    if unsafe_key:
        raise Keep("unsafe_repo", f"{Path(path).name}: UNSAFE_GIT_CONFIG ({unsafe_key})")
    flags = read("ls-files", "-v", "-z")
    if any(entry and (entry[0].islower() or entry[0] == "S") for entry in flags.split("\0")):
        raise Keep("dirty", f"{Path(path).name}: assume-unchanged / skip-worktree entries")
    if read("status", "--porcelain=v1", "-z", "--untracked-files=all", *(["--ignored"] if ignored else []),
           "--ignore-submodules=none"):
        raise Keep("dirty", f"{Path(path).name}: uncommitted, untracked or ignored files")
    return read("rev-parse", "--verify", "HEAD")


def contains(repo, head, tip):
    if head == tip:
        return True
    # Unknown remote objects cannot prove ancestry.
    return git(repo, "merge-base", head, tip, allow=(0, 1, 128)) == head


def source_url(repo):
    dirs = git_safe.git_dirs(repo)
    if not dirs:
        raise Keep("unsafe_repo", "missing repository")
    url = git("/", "config", "--file", str(dirs[-1].absolute() / "config"), "--no-includes",
              "--get-all", "remote.origin.url")
    if not url or url.startswith("-") or "\n" in url or "::" in url:
        raise Keep("unsafe_repo", "invalid origin")
    return url


def published(policy, repo, head, branch, push):
    # Only the enrolled project's common repository may name the upstream. Do not
    # resolve an alias, receivepack, pushurl or url.* rewrite in a linked checkout.
    url = source_url(repo)
    lines = git("/", "ls-remote", "--symref", url, "HEAD", "refs/heads/*").splitlines()
    refs = {ref: value for value, ref in (line.split("\t") for line in lines)}
    if "HEAD" in refs and contains(repo, head, refs["HEAD"]):
        return True
    tips = {sha for ref, sha in refs.items() if ref.startswith("refs/heads/")}
    local = set(git(repo, "for-each-ref", "--contains", head, "--format=%(objectname)").splitlines())
    if head in tips or tips.intersection(local):
        return False
    if policy.dry_run or not push or "HEAD" not in refs or not branch or branch in ("ar-release", "master", "main"):
        raise Keep("unknown", f"{Path(repo).name}: HEAD not on the remote and not safe to push")
    ref = "refs/heads/" + branch
    if any(line == f"ref: {ref}\tHEAD" for line in lines):
        raise Keep("unknown", f"{Path(repo).name}: {branch} is the remote's default branch")
    if git(repo, "remote", "get-url", "--push", "--all", "origin") != url:
        raise Keep("unsafe_repo", f"{Path(repo).name}: push URL differs from fetch URL")
    if url.startswith("file:") or ":" not in url:
        # A local push also mutates the receiving repository.
        if not Path(url).is_absolute():
            raise Keep("unsafe_repo", f"{Path(repo).name}: relative local remote")
        policy.inspect(Path(url), metadata=True)
    if git(repo, "config", "--bool", "remote.origin.mirror", allow=(0, 1)) == "true":
        raise Keep("unsafe_repo", f"{Path(repo).name}: mirror remote")
    try:
        # This path is for explicitly enrolled projects only. Runtime tasks never push here.
        git(repo, "push", "--no-verify", "--recurse-submodules=no", url, f"{head}:{ref}")
    except Keep:
        raise Keep("push_failed", f"{Path(repo).name}: push to {branch} failed")
    return False


def linked(policy, path, *, runtime=False):
    dot = path / ".git"
    policy.check(dot)
    pointer = dot.read_text().strip()
    if not pointer.startswith("gitdir: "):
        raise Keep("unsafe_repo", f"{path.name}/.git: not a gitdir pointer")
    admin = path / pointer[8:]
    policy.check(admin)
    policy.check(admin / "gitdir")
    if Path(git(path, "rev-parse", "--absolute-git-dir")) != admin:
        raise Keep("unsafe_repo", f"{path.name}: git dir is not the pointer's")
    if admin.parent.name != "worktrees" or (admin / "gitdir").read_text().strip() != str(dot):
        raise Keep("unsafe_repo", f"{path.name}: not a linked worktree listed back by its repository")
    if (admin / "locked").exists():
        raise Keep("locked", f"{path.name}: worktree locked")
    common = admin.parent.parent
    task = policy.task_round or runtime and re.match(r"t_[0-9a-f]{16}", path.name)
    if task and not common.is_relative_to(policy.work):
        # A task's worktree of somebody else's repository, even one the operator enrolled: `git worktree remove` would change it;
        # worker/retired_repo.py saves the work and deletes only the task directory.
        raise Keep("protected", "external worktree")
    policy.check(common)
    if Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")) != common:
        raise Keep("unsafe_repo", f"{path.name}: common dir mismatch")
    policy.inspect(admin, metadata=True)
    latest = policy.inspect(path, checkout=path)
    policy.idle(path)
    policy.idle(admin)
    head = clean(path, ignored=not runtime)
    branch = git(path, "branch", "--show-current")
    if runtime and not branch:
        # A detached runtime checkout may still be referenced by a permanent local branch.
        if not git(path, "for-each-ref", "--contains", head, "refs/heads"):
            raise Keep("unknown", f"{path.name}: detached HEAD on no local branch")
    else:
        stale = latest < time.time() - 3 * DAY
        merged = published(policy, path, head, branch, not runtime and stale)
        if not runtime and not merged and not stale:
            raise Keep("unknown", f"{path.name}: not merged and not stale yet")
    policy.inspect(admin, metadata=True)
    policy.idle(admin)
    if policy.inspect(path, checkout=path) != latest:
        raise Keep("running", f"{path.name}: changed while it was being checked")
    policy.idle(path)
    if clean(path, ignored=not runtime) != head:
        raise Keep("dirty", f"{path.name}: changed while it was being checked")
    if not policy.preview(path):
        git(common, "worktree", "remove", str(path))
    policy.removed += 1
    return True


def git_running():
    names = subprocess.check_output(pace.gently(["ps", "-eo", "comm="]), text=True, timeout=10)
    return any(n == "git" or n.startswith("git-") or n == "pack-objects" for n in names.splitlines())


def git_idle(admin):
    if (admin / "worktrees").exists() or (admin / "gc.pid").exists() or any(admin.glob("*.lock")):
        raise Keep("locked", "shared or locked Git directory")
    if git_running():
        raise Keep("running", "Git is active")


def collect(policy, admin):
    # A borrower may need objects unreachable from the owner's current refs.
    # Worker caches are append-only even if explicitly enrolled for cleanup.
    from worker import cleanup
    if admin.is_relative_to(policy.work / ".mirrors"):
        raise Keep("retention", f"{admin.name}: shared object store")
    stamp = admin / "agent-runtime-gc"
    if stamp.exists() and not stamp.is_symlink() and stamp.stat().st_size and stamp.stat().st_mtime > time.time() - DAY:
        return
    policy.inspect(admin, metadata=True)
    policy.idle(admin)
    if (admin / "objects/info/alternates").exists():
        raise Keep("unsafe_repo", f"{admin.name}: uses alternates")
    if policy.protected(stamp):
        raise Keep("protected", f"{admin.name}/agent-runtime-gc: AGENT_RUNTIME_CLEAN_PROTECT")
    if policy.dry_run:
        return
    fd = os.open(stamp, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as handle:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(fd)
        if info.st_nlink != 1 or (info.st_size and info.st_mtime > time.time() - DAY):
            return
        git_idle(admin)
        if str((admin / "objects").resolve()) in cleanup.mirror_users(policy.work):
            raise Keep("retention", f"{admin.name}: shared object store")
        # Stamp before gc: a gc that keeps failing runs at most once a day, never every sweep.
        handle.write("1")
        handle.flush()
        git(admin, "gc", "--prune=now", gc=True)


def _pack_age(p):
    return 2 * 3600 if p.name.startswith("tmp_pack_") else DAY


def pack_file(policy, p, *, managed=False):
    policy.check(p)
    before = p.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_uid != os.geteuid()
            or before.st_mtime >= time.time() - _pack_age(p)):
        raise Keep("unknown", f"{p.name}: not a stale pack file")
    admin = p.parents[2]
    if managed:
        # tmp_pack_* is an unpublished download. An unrelated git process on
        # this host says nothing about it. Check this store and this inode.
        if (not p.name.startswith("tmp_pack_") or (admin / "gc.pid").exists()
                or (admin / "objects/maintenance.lock").exists() or any(admin.glob("*.lock"))
                or any(p.parent.glob("*.lock"))):
            raise Keep("locked")
    else:
        git_idle(admin)
    policy.idle(p)
    after = p.lstat()
    if (not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns or before.st_size != after.st_size):
        raise Keep("running", "temporary pack changed")
    if not policy.preview(p):
        cleanup_audit.unlink(p, "temporary")
    policy.removed += 1


def repository(policy, admin, *, task=False):
    policy.check(admin)
    if Path(git(admin, "rev-parse", "--absolute-git-dir")) != admin:
        raise Keep("unsafe_repo", f"{admin.name}: git dir mismatch")
    pack = admin / "objects/pack"
    if pack.exists():
        policy.check(pack)
        pending = [*pack.glob("tmp_*"), *pack.glob(".tmp-*")]
        if pending:
            if not any(p.lstat().st_mtime < time.time() - _pack_age(p) for p in pending):
                return
            git_idle(admin)
            policy.trusted(admin)
            if task:
                # Task remotes are untrusted. The server-gated salvage pass owns network pushes.
                if git(admin, "rev-list", "--max-count=1", "HEAD", "--branches", "--not", "--remotes=origin"):
                    raise Keep("push_failed", "pending task commits require salvage")
                for p in pending:
                    if p.name.startswith(("tmp_pack_", ".tmp-")):
                        policy.attempt(pack_file, policy, p)
                return
            if (admin / "objects/info/alternates").exists():
                raise Keep("unsafe_repo", "uses alternates")
            branches = git(admin, "for-each-ref", "--format=%(objectname) %(refname:strip=2)", "refs/heads")
            for line in branches.splitlines():
                head, branch = line.split(" ", 1)
                # Check only: removing stale temp packs never justifies pushing a local branch.
                published(policy, admin, head, branch, False)
            for p in pending:
                policy.attempt(pack_file, policy, p)
            if any(pack.glob("tmp_*")) or any(pack.glob(".tmp-*")):
                return
        # Repacking shared packs duplicates the entire object store.
        if any(p.stat().st_nlink > 1 for p in pack.glob("*.pack")):
            raise Keep("protected", "hard-linked packs")
    if not task and not getattr(policy, "task_round", False):
        policy.attempt(collect, policy, admin)


def discard(policy, path, temporary):
    latest = policy.inspect(path)
    if temporary and latest > time.time() - DAY:
        raise Keep("retention", f"{path.name}: changed within a day")
    # A project root may itself be a subdirectory of a checkout.
    for parent in path.parents:
        if ((parent / ".git").is_file() and git_marker(parent / ".git")) or (parent / ".git/HEAD").is_file():
            policy.check(parent / ".git")
            rel = path.relative_to(parent).as_posix()
            if git(parent, "--literal-pathspecs", "ls-files", "-z", "--", rel) or git(
                    parent, "--literal-pathspecs", "status", "--porcelain", "-z", "--", rel):
                raise Keep("dirty", f"{path.name}: tracked or changed in the enclosing checkout")
            break
    policy.idle(path)
    if temporary and policy.inspect(path) != latest:
        raise Keep("running", f"{path.name}: changed while it was being checked")
    if policy.preview(path):
        policy.removed += 1
        return
    if path.is_dir():
        from worker.cleanup import _force_rmtree   # it imports this module
        _force_rmtree(path)
    else:
        cleanup_audit.unlink(path, "temporary" if temporary else "rebuildable")
    policy.removed += 1


def scan(policy, path):
    if getattr(policy, "task_round", False) and path.is_relative_to(Path.home() / "agent-runtime"):
        raise Keep("protected", "worker installation")
    policy.check(path)
    if path == policy.work or (path.is_mount() and path not in policy.roots):
        raise Keep("unsafe_path", f"{path.name}: the work root or a mount point")
    dot = path / ".git"
    if dot.is_symlink():
        raise Keep("unsafe_repo", f"{path.name}/.git: a symlink")
    if dot.is_file() and git_marker(dot):
        if getattr(policy, "task_round", False):
            raise Keep("protected", "external worktree")
        linked(policy, path)
        return
    if (path / "HEAD").is_file() and (path / "objects").is_dir():
        repository(policy, path)
        return
    if dot.is_dir():
        policy.attempt(repository, policy, dot)
    elif path in (Path.home() / "agent-runtime-backups", Path.home() / "agent-runtime-backups/main"):
        from worker import backup_archive
        if not policy.dry_run:
            backup_archive.sweep(policy, Path.home() / "agent-runtime-backups/main")
        return
    elif "backup" in path.name.lower():
        if policy.keep is None:
            raise Keep("unknown", "backups: invalid AGENT_RUNTIME_CLEAN_KEEP_BACKUPS")
        entries = sorted(path.iterdir(), key=lambda p: p.lstat().st_mtime_ns, reverse=True)
        for entry in entries[policy.keep:]:
            policy.attempt(discard, policy, entry, False)
        return
    elif path.name in TEMP or (path.name == ".cache" and path.parent.name == "node_modules"):
        discard(policy, path, True)
        return
    for child in path.iterdir():
        if child.name == ".git" or child.is_symlink() or not child.is_dir():
            continue
        if path.name == "node_modules" and child.name != ".cache":
            continue
        if not SECRET.search(child.name) and child not in policy.roots:
            policy.attempt(scan, policy, child)


def interrupted_packs(policy, admin):
    policy.check(admin / "objects/pack")
    for p in (admin / "objects/pack").glob("tmp_pack_*"):
        if p.lstat().st_mtime < time.time() - _pack_age(p):
            policy.attempt(lambda file: pack_file(policy, file, managed=True), p)


def mirror_packs(policy, mirror):
    from worker import mirror_history, prep
    if not any((mirror / "objects/pack").glob("tmp_pack_*")):
        return
    policy.check(mirror)
    with mirror_history._try_lock(mirror):
        if prep._bare_cache(mirror):
            interrupted_packs(policy, mirror)


def checkout_store(root, repo):
    """Read-only object lookup for cleanup. The explicit sampleproject/ cache has no origin."""
    from worker import prep, sparse_prep
    url = prep._origin(repo)
    if not url:
        return None
    if repo.name == "sampleproject":
        mirror = sparse_prep.mirror_dir(root)
        if (not prep._same_source(url, sparse_prep.URL) or mirror.parent.is_symlink()
                or not prep._bare_cache(mirror) or prep._origin(mirror) is not None):
            return None
    else:
        mirror = prep.borrowed_cache(root, repo, url)
    if mirror and prep.managed_checkout(repo, mirror, url):
        return mirror, url
    return None


def task_packs(policy, task, name="repo"):
    policy.check(task)
    admin = task / name / ".git"
    if admin.is_symlink() or not admin.is_dir():
        return
    policy.check(admin)
    pack = admin / "objects/pack"
    if not pack.is_dir():
        return
    policy.check(pack)
    if any(pack.glob("tmp_pack_*")):
        # Managed checkouts normally have no tracking refs. Comparing HEAD
        # against --remotes would keep every interrupted fetch indefinitely.
        if checkout_store(policy.work, admin.parent):
            interrupted_packs(policy, admin)
    if any(pack.glob("tmp_pack_*")) or any(pack.glob(".tmp-*")):
        policy.inspect(admin, metadata=True)
        repository(policy, admin, task=True)


def projects(policy):
    # Whole-directory removal (retry directories too) is the server-gated sweep's (worker.main.cleanup_tasks);
    # here only stale temporary packs of directories still kept.
    for pattern in ("t_*", "projects/*/t_*"):
        for task in policy.work.glob(pattern):
            if task.name in policy.busy or task in policy.in_use or task in policy.remembered:
                continue
            if re.fullmatch(r"t_[0-9a-f]{16}(?:-retry-[0-9]+)?", task.name) and not task.is_symlink():
                for name in ("repo", "sampleproject"):
                    policy.attempt(task_packs, policy, task, name)
    for mirror in (policy.work / ".mirrors").glob("*.git"):
        policy.attempt(mirror_packs, policy, mirror)
    for root in policy.roots:
        if valid_root(root) and not root.is_relative_to(policy.work):
            policy.attempt(scan, policy, root)
        else:
            policy.reasons["unknown"] += 1
