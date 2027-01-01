"""Runtime cleanup shares the project sweep’s deletion policy."""
import errno
import json
import os
import random
import re
import shutil
import stat
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path

from common import cleanup_text, disk_goal, retention
from worker import cleanup_audit, deps, homecache, pace, project_cleanup, rescue_bundle
from worker import salvage as salvage_mod
from worker.clean_policy import ERRORS, FULL, REAL, Keep, Policy, SECRET, dead_worktree, disk_full, git_marker, undeleted, valid_root

GB = disk_goal.GB
CACHES = (".cache/pip", deps.UV_CACHE, ".npm/_cacache")
# 2026-12-16 (示例工位 down to 382 MB): package and build caches in the home folder that a tool fills again by itself.
# Cleaned when the home folder's disk is this low even though they are outside the work root, since the worker
# could otherwise never get its own machine out of trouble (macOS also stops taking work once swap has no room).
HOME_CACHES = CACHES + (".cache/yarn", ".cache/pnpm", ".cache/go-build", ".cache/node-gyp",
                        "Library/Caches/pip", "Library/Caches/uv", "Library/Caches/Yarn", "Library/Caches/pnpm",
                        "Library/Caches/go-build", "Library/Caches/node-gyp", "Library/Caches/Homebrew",
                        "Library/Developer/Xcode/DerivedData")
HOME_CACHES_BELOW = 5 * GB
# A task directory and the directories of its later attempts (t_<id>-retry-N): the server decides on both by the
# task's own record (an earlier change#: retry directories used to be skipped here and were never deleted).
TASK = re.compile(r"t_[0-9a-f]{16}(?:-retry-[0-9]{1,6})?")
RETRY = re.compile(r"t_[0-9a-f]{16}-retry-[0-9]{1,6}")
# Below this much free space the short keep times apply on the worker's own side too (mirrors, codex sessions).
TIGHT_FREE = 10 * GB
# an earlier change (2026-12-22): a cache no task used or borrowed for 3 days goes (rebuilt from the remote when needed)
MIRROR_DAYS = retention.DAYS
MIRROR_STAMP = "ar-last-used"   # touched by prep.ensure_mirror every time a task uses the mirror
MIRROR_BORROWED = "ar-last-borrowed"   # touched by the cleanup while a kept task checkout borrows the mirror
MIRROR_TMP_S = 3600              # a half-built <cache>.git.tmp untouched this long and open nowhere goes


def inside(root: Path, path: Path) -> bool:
    """Reject traversal, including intermediate symlinks even if they lead back into root."""
    try:
        relative = path.relative_to(root)
        return bool(relative.parts) and ".." not in relative.parts and path.resolve() == root.resolve() / relative
    except (ValueError, OSError, RuntimeError):
        return False


def candidates(root: Path) -> list[Path]:
    parents = [root]
    projects = root / "projects"
    if inside(root, projects) and projects.is_dir():
        parents.extend(d for d in projects.iterdir() if inside(root, d) and d.is_dir())
    found = []
    for parent in parents:
        try:   # one unreadable project directory does not hide the others
            found.extend(d for d in parent.glob("t_*") if TASK.fullmatch(d.name) and inside(root, d) and d.is_dir())
        except OSError as exc:
            undeleted([(parent, exc.errno)])
    return found


def dangling(dot: Path) -> bool:
    """dot is a `gitdir: X` pointer file whose X no longer exists (its repository was deleted)."""
    try:
        if dot.is_symlink() or not dot.is_file():
            return False
        pointer = dot.read_text(errors="replace").strip()
    except OSError:
        return False
    if not pointer.startswith("gitdir: ") or "\n" in pointer:
        return False
    return not Path(os.path.normpath(dot.parent / pointer[8:].strip())).exists()


def orphan_retry(path: Path) -> bool:
    """A retry directory whose checkout is a worktree of a repository that is gone: git cannot use it any
    more, nothing in it can be pushed or resumed, so it goes whatever the server knows (an earlier change#)."""
    return bool(RETRY.fullmatch(path.name)) and (dangling(path / ".git") or dangling(path / "repo/.git"))


def age(path: Path) -> float:
    """Newest mtime of the directory, its direct entries and its checkout's HEAD/index/reflog (cheap: no walk
    of a 3 GB tree; an agent working in it touches at least one of these)."""
    try:
        newest, entries = path.lstat().st_mtime, list(path.iterdir())
    except OSError:
        return time.time()   # cannot tell: treat it as fresh
    for p in (*entries, path / "repo/.git/HEAD", path / "repo/.git/index", path / "repo/.git/logs/HEAD"):
        try:
            newest = max(newest, p.lstat().st_mtime)
        except OSError:
            continue
    return newest


def remove_unowned(root: Path, path: Path, policy, code: str) -> bool:
    """A directory the server does not gate (an orphan retry, an aged directory of no task): saved first, then
    removed, with the usual refusals (symlink, outside the work root, in use by a running task, open in a process).
    What cannot be saved stays for another attempt, regardless of age."""
    policy = policy or Policy(root)

    def go(policy, root, path):
        policy.idle(path)
        if _remove_saved(policy, root, path, aged=True):
            policy.reasons[code] += 1
            return True
        return False
    if policy.dry_run:
        return bool(policy.attempt(go, policy, root, path))
    with pace.deleting(path):
        return bool(policy.attempt(go, policy, root, path))


def sparse_candidate(repo):
    """A damaged or unproven sparse checkout must not fall through to plain deletion or rescue."""
    dot = repo / ".git"
    if repo.is_symlink() or dot.is_symlink():
        return False
    for marker in ("info/sparse-checkout", "config.worktree"):
        try:
            (dot / marker).lstat()
            return True
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return True
    return False


def remove_dir(root: Path, path: Path, policy=None, confirmed=None, remote=None, salvage=False, *, push_own=None,
               aged=False, sparse=False) -> bool:
    """`salvage` (the server-gated sweep only): a checkout that is not exactly the worker's receipt is checked
    against its remote and, if need be, pushed to ar/<task>-rescue before the directory goes (STD-57b).
    `remote`: the task repository's URL as the worker knows it (never the checkout's own config).
    `push_own`, `aged`: see _remove_saved. `sparse`: also a sparse checkout, for its work is looked at and saved like
    any other's (the disk is below its target and the server sent no record that proves it published)."""
    policy = policy or Policy(root)
    if policy.dry_run:
        return _remove_dir(root, path, policy, confirmed, remote, salvage, push_own=push_own, aged=aged, sparse=sparse)
    with pace.deleting(path):
        return _remove_dir(root, path, policy, confirmed, remote, salvage, push_own=push_own, aged=aged, sparse=sparse)


def _remove_dir(root, path, policy, confirmed, remote, salvage, *, push_own=None, aged=False, sparse=False):
    if sparse and sparse_candidate(path / "repo"):
        return policy.attempt(lambda path: _remove_saved(policy, root, path, confirmed, remote, push_own, aged,
                                                         sparse=True), path)
    if sparse_candidate(path / "repo"):
        policy.reasons["unsafe_repo"] += 1  # Worker.remove_idle handles attested sparse checkouts separately.
        return False
    if salvage and not STRICT and not (path / "repo/.git").is_symlink():
        return policy.attempt(lambda path: _remove_saved(policy, root, path, confirmed, remote, push_own, aged), path)
    return policy.attempt(_remove, policy, root, path, confirmed, remote, salvage)


# 2026-12-23: a task directory never goes before its work is saved (the 2026-12-22 rule), by any rule: keep time,
# retention, eviction. Age only decides when to try. AGENT_RUNTIME_CLEAN_STRICT=1 also asks the remote about
# directories whose own remote-tracking refs already prove them pushed.
STRICT = os.getenv("AGENT_RUNTIME_CLEAN_STRICT") == "1"


# shutil.rmtree takes dir_fd only since Python 3.11. 2026-12-22 (示例工位, 3.10.12): every removal raised TypeError.
# 2026-12-23: every Python takes the walk below now, because rmtree also stops at the first file that will not go.
RMTREE_DIR_FD = sys.version_info >= (3, 11)
RMDIR_TRIES = 3   # Finder writes .DS_Store (and Spotlight its own files) into a directory being emptied


def _make_removable(name, dir_fd: int, path: str, number: int) -> None:
    """What stands between the owner and unlink: mode bits, macOS's immutable flag, a full copy-on-write volume."""
    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if number in FULL:
        # APFS needs room to record an unlink. Emptying the file in place gives it some. Never a file with a
        # second hard link: the packs of a repository cache are shared that way.
        if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
            fd = os.open(name, os.O_WRONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
            try:
                os.ftruncate(fd, 0)
            finally:
                os.close(fd)
        return
    if hasattr(os, "lchflags"):   # macOS: 「已锁定」 in Finder (uchg); on the parent it blocks its entries too
        for target, info in ((path, st), (os.path.dirname(path), os.fstat(dir_fd))):
            held = stat.UF_IMMUTABLE | stat.UF_APPEND
            if info.st_flags & held and os.path.samestat(os.lstat(target), info):
                os.lchflags(target, info.st_flags & ~held)
    os.fchmod(dir_fd, 0o700)
    if stat.S_ISDIR(st.st_mode):
        os.chmod(name, 0o700, dir_fd=dir_fd)


_removed = ContextVar("removed_bytes", default=None)


@contextmanager
def count_removed():
    """Count blocks during the unlink pass, including nested releases. No preliminary size walk."""
    counter = _removed.get() or [0, 0]
    token = _removed.set(counter)
    start, files = counter
    try:
        yield lambda *, entries=False: counter[1] - files if entries else counter[0] - start
    finally:
        _removed.reset(token)


def _add_removed(info):
    counter = _removed.get()
    if counter is None:
        return
    counter[1] += 1  # even an empty or multiply linked file counts as a deletion
    if stat.S_ISDIR(info.st_mode) or info.st_nlink == 1:
        counter[0] += info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size


def _rmtree_at(name, dir_fd: int, *, repair=False, path=None, failed=None) -> None:
    """Remove the directory `name` below dir_fd. Every step goes through a descriptor and no symlink is followed.
    One entry that cannot go does not stop the others: everything else is removed first, then the first error is
    raised, and the sweep in progress is told every path that stayed. repair: mode bits, the immutable flag and a
    full volume are worked around, once per entry. path: the directory's full path, for the report."""
    top, path = failed is None, str(name if path is None else path)
    failed = [] if top else failed

    def step(call, target, fd, where, *args, **kwargs):
        try:
            return call(target, *args, dir_fd=fd, **kwargs)
        except OSError as exc:
            if not repair or exc.errno not in (errno.EPERM, errno.EACCES, *FULL):
                raise
            try:
                _make_removable(target, fd, where, exc.errno)
            except OSError:
                pass
            return call(target, *args, dir_fd=fd, **kwargs)

    before = step(os.stat, name, dir_fd, path, follow_symlinks=False)
    fd = step(os.open, name, dir_fd, path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)   # a symlink, a file: OSError
    try:
        if not os.path.samestat(before, os.fstat(fd)):
            raise OSError(errno.EBUSY, "directory changed while it was being removed", path)
        known = len(failed)
        for _ in range(RMDIR_TRIES):
            with os.scandir(fd) as entries:
                children = [(e.name, e.is_dir(follow_symlinks=False)) for e in entries]
            for child, is_dir in children:
                pace.tick()
                where = os.path.join(path, child)
                try:
                    if is_dir:
                        _rmtree_at(child, fd, repair=repair, path=where, failed=failed)
                    else:
                        info = os.stat(child, dir_fd=fd, follow_symlinks=False) if _removed.get() is not None else None
                        step(os.unlink, child, fd, where)
                        if info is not None:
                            _add_removed(info)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    failed.append((where, exc.errno))
            if len(failed) > known:
                break
            try:
                step(os.rmdir, name, dir_fd, path)
                _add_removed(before)
                break
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
        else:
            failed.append((path, errno.ENOTEMPTY))
    finally:
        os.close(fd)
    if top and failed:
        undeleted(failed)
        where, number = failed[0]
        exc = OSError(number, os.strerror(number or 0), where)
        exc.reported = True
        raise exc


def _rmtree(name, *, dir_fd: int, path=None) -> None:
    """Plain removal below dir_fd, without the read-only repair."""
    _rmtree_at(name, dir_fd, path=path)


def _force_rmtree(path: Path, *, dir_fd=None, full=None, interruptible=False) -> None:
    # A retired checkout is already out of service. Its private rename is
    # the durable cursor for interrupted unlinks (evict.leftovers).
    from worker.evict import HOLD_NAME
    detached = dir_fd is None and HOLD_NAME.fullmatch(Path(path).name)
    with (nullcontext() if detached or interruptible else pace.steady()), cleanup_audit.removal(full or path):
        if dir_fd is not None:
            return _rmtree_at(path, dir_fd, repair=True, path=full)
        path = Path(os.path.abspath(path))
        with pace.deleting(path):
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                _rmtree_at(path.name, fd, repair=True, path=path)
            finally:
                os.close(fd)


def drop_file(path: Path) -> bool:
    """Unlink one file, working around what _rmtree_at does; False (and noted) when it stays."""
    try:
        try:
            cleanup_audit.unlink(path, "expired")
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EACCES, *FULL):
                raise
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                _make_removable(path.name, fd, str(path), exc.errno)
            except OSError:
                pass
            finally:
                os.close(fd)
            cleanup_audit.unlink(path, "expired")
        return True
    except FileNotFoundError:
        return True
    except OSError as exc:
        undeleted([(path, exc.errno)])
        return False


def _guard_outputs(path):
    """Legacy paths have no per-file receipt. Even uploaded originals must stay in place."""
    if local_outputs(path):
        raise Keep("protected")


def _remove_task_tree(path, *, force=False):
    """Never give a recursive remover the task root, even after an empty output check."""
    with pace.steady(), pace.deleting(path), cleanup_audit.removal(path, "retired"):
        _remove_children(path, force)


def _remove_children(path, force):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _guard_outputs(path)
        from worker import task_preserve
        task_preserve.guard_legacy(path)
        children = os.listdir(fd)
        if "outputs" in children:
            os.rmdir("outputs", dir_fd=fd)  # only an empty directory, never files or links
            children.remove("outputs")
        first = None
        for name in children:
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    if force:
                        _force_rmtree(name, dir_fd=fd, full=path / name)
                    else:
                        _rmtree(name, dir_fd=fd, path=path / name)
                elif not force:
                    os.unlink(name, dir_fd=fd)
                elif not drop_file(path / name):
                    exc = OSError(errno.EBUSY, os.strerror(errno.EBUSY), str(path / name))
                    exc.reported = True   # drop_file noted the real reason
                    raise exc
                if not stat.S_ISDIR(info.st_mode):
                    _add_removed(info)
            except FileNotFoundError:
                continue
            except OSError as exc:   # the others still go
                if not getattr(exc, "reported", False):
                    undeleted([(path / name, exc.errno)])
                    exc.reported = True
                first = first or exc
        if first is not None:
            raise first
        if not os.path.samestat(os.fstat(fd), path.lstat()):
            raise Keep("running")
        path.rmdir()  # a late outputs/ or draft vetoes removal
    finally:
        os.close(fd)


def withhold(policy, path: Path):
    """First of all, before any longer Git work: the credential-like files of a task directory (Policy.withhold)."""
    from worker import evict
    held = policy.withhold(path, evict.repositories(path)[0])
    if held.stay:
        policy.log(f"{path.name}: 疑似凭据文件 {len(held.stay)} 个不推送、不打包，删除目录时留在原位"
                   + (f"（{held.why}）" if held.why else ""))
    return held


def push_first(push_own, checkout: Path, receipt=None) -> None:
    """The task's own branch gets its commits, unless one of them brings in a credential the remote does not have
    (as far as this machine knows: the rescue asks the remote and decides)."""
    try:
        known = salvage_mod.published(checkout, checkout / ".git", receipt)
        head = salvage_mod.head(checkout)
        if head and salvage_mod.committed_secret(checkout, [head], known):
            return
    except (salvage_mod.GitError, OSError):
        return
    push_own(checkout)


def unsaved(policy, path: Path, code: str, detail: str) -> Keep:
    """The Keep for a directory whose work could not be saved; listed with those the eviction had to leave."""
    policy.unsaved[path] = (code, detail[:400])
    return Keep(code, detail[:400])


def saving(policy, path: Path, repos=()) -> None:
    """Called right before work is pushed. While the disk is below the target that waits (policy.later) until all
    that needs no push is gone; what a package manager or a build makes again goes at once."""
    if not (policy.postpone or policy.defer_rescue) or policy.dry_run:
        return
    from worker import evict
    seen = path.lstat()
    evict.drop_rebuildable(policy, path, [r for r in repos if r.is_relative_to(path)])
    try:
        os.utime(path, ns=(seen.st_atime_ns, seen.st_mtime_ns))   # no change by its owner: age() goes on
    except OSError:
        pass
    policy.postponed.add(path)
    raise Keep("salvage_deferred")


def not_saved(policy, path: Path, exc):
    """What a failed rescue means: a Keep (salvage_deferred: no room to write; salvage_failed), or None when exc is
    about something else (in use, protected by configuration, ...)."""
    if path in policy.postponed:
        return None
    if disk_full(exc) or (isinstance(exc, Keep) and "no space left" in (exc.detail or "")):
        kept = unsaved(policy, path, "salvage_deferred", f"{path.name}: no room to save its work yet")
        kept.no_room = True
        return kept
    if isinstance(exc, salvage_mod.Deferred):   # too slow or too big for one round (salvage.Budget)
        kept = unsaved(policy, path, "salvage_deferred", f"{path.name}: {exc.detail}")
        kept.no_room = exc.no_room
        return kept
    if isinstance(exc, salvage_mod.GitError):
        return unsaved(policy, path, "salvage_failed", f"{path.name}: {exc}")
    if isinstance(exc, Keep) and exc.code in UNSAVED_CODES + UNREADABLE_CODES:
        return unsaved(policy, path, "salvage_failed", f"{path.name}: {exc.code} ({exc.detail})")
    return None


def _remove_saved(policy, root: Path, path: Path, confirmed=None, remote=None, push_own=None, aged=False,
                  sparse=False) -> bool:
    """Nothing unsaved in it (evict.settled): goes. Otherwise its commits and changes are pushed first (push_own: the
    task's own branch, then ar/<task>-rescue). Keep failures in the report even for an aged, unowned directory."""
    from worker import evict
    if path.is_symlink() or not path.is_dir() or not inside(root, path):
        raise Keep("unsafe_path", f"{path.name}: not a directory inside the work root")

    def guard():
        if path.name in policy.busy:
            raise Keep("running", f"{path.name}: in use by a running task")
        policy.check(path)
        policy.idle(path)
        _guard_outputs(path)
        for child in path.iterdir():
            if policy.protected(child):
                raise Keep("protected", policy.rel(child))

    def remover(target):
        guard()
        held = policy.held.get(target)
        if held and held.stay:
            from worker import task_preserve
            task_preserve.guard_legacy(target)
            evict.release_around(target, held.stay)
        else:
            _remove_task_tree(target, force=True)
    guard()
    strip_guard(policy, path)
    if not (path / "repo/.git").is_symlink():
        withhold(policy, path)
    repo = path / "repo"
    if (repo / ".git").is_symlink():
        try:
            return _remove(policy, root, path, confirmed, remote, salvage=True)
        except Keep as exc:
            if exc.code == "unpushed_kept" or isinstance(exc, salvage_mod.Deferred):
                unsaved(policy, path, exc.code, f"{path.name}: {exc.detail}")
            raise
    if sparse_candidate(repo) and not sparse:
        raise Keep("unsafe_repo", path.name)
    try:
        _check_sparse(policy, path / "sampleproject")
    except Keep as exc:
        if exc.code not in ("dirty", "unpushed_kept") or not (policy.postpone or policy.second):
            if exc.code in UNSAVED_CODES:
                unsaved(policy, path, exc.code, f"{path.name}: {exc.detail}")
            raise
    try:
        if dangling(path / ".git") and not dead_worktree(path / ".git"):
            raise Keep("unsafe_repo", "its repository is gone")
        if git_marker(path / ".git") and not dead_worktree(path / ".git"):   # the directory itself is a worktree of a local repository
            return project_cleanup.linked(policy, path, runtime=True)
        repos, odd = evict.repositories(path)
        before = latest(path, repos)
        if not odd and evict.settled(policy, path, repos, confirmed):
            if latest(path, repos) != before:
                raise Keep("running", f"{path.name}: changed while it was being checked")
            if not policy.preview(path):
                remover(path)
            policy.removed += 1
            return True
        # Without a verified remote an unpublished checkout needs a bundle.
        managed = repo if repo in repos and (confirmed or remote) else None
        saving(policy, path, repos)
        with salvage_mod.budget():
            if managed and push_own and not policy.dry_run:
                push_first(push_own, managed, confirmed)
            return _salvage(policy, root, path, confirmed, remote, managed, remover=remover)
    except (Keep, salvage_mod.GitError, OSError) as exc:
        kept = not_saved(policy, path, exc)
        if kept is None:
            raise
        raise kept from None


def _check_sparse(policy, repo: Path) -> bool:
    """A worker-prepared sparse clone has no push receipt. Only an untouched baseline can go.
    Never contact its remote or send sparse omissions through the rescue-push path."""
    marker = repo / ".git/ar-sparse-base"
    if not marker.exists() and not marker.is_symlink():
        return False
    policy.check(marker)
    if not marker.is_file() or marker.stat().st_size != 41:
        raise Keep("unsafe_repo", f"{policy.rel(repo)}: invalid sparse checkout marker")
    policy.trusted(repo)
    base = marker.read_text().strip()

    def git(*args):
        return project_cleanup.git(repo, *args, local_only=True)

    if (not re.fullmatch("[0-9a-f]{40}", base) or (repo / ".git/worktrees").exists()
            or git("rev-parse", "HEAD") != base
            or git("rev-list", "--max-count=1", "--all", "--reflog", "--not", base)):
        raise Keep("unpushed_kept", f"{policy.rel(repo)}: commits outside prepared main")
    flags = git("ls-files", "-v", "-z")
    if (any(entry[0].islower() or (entry[0] == "S" and os.path.lexists(repo / entry[2:]))
            for entry in flags.split("\0") if entry)
            or git("status", "--porcelain=v1", "-z", "--untracked-files=all")):
        raise Keep("dirty", f"{policy.rel(repo)}: local changes")
    return True


def receipted(repo: Path, confirmed) -> bool:
    """The checkout is exactly the worker's own checkout/push receipt: clean, HEAD there, nothing else."""
    head = project_cleanup.clean(repo)
    if not confirmed or head != confirmed:
        return False
    if project_cleanup.git(repo, "rev-list", "--max-count=1", "--reflog", "--not", head):
        return False
    refs = project_cleanup.git(repo, "for-each-ref", "--format=%(objectname)")
    return all(project_cleanup.contains(repo, head_sha, head) for head_sha in refs.splitlines())


def standalone_config(repo):
    # Only ordinary standalone Git settings. Never follow includes, filters or lazy-fetch remotes.
    keys = project_cleanup.git(repo, "config", "--file", ".git/config", "--no-includes", "--name-only", "--list",
                               local_only=True)
    if any(not re.fullmatch(r"core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode)"
                            r"|user\.(name|email)|remote\.origin\.(url|fetch)|branch\..+\.(remote|merge)"
                            r"|extensions\.objectformat", key) for key in keys.splitlines()):
        raise Keep("unsafe_repo", repo.name)


def scratch_repo_safe(repo: Path):
    """Only remove standalone checkouts with local evidence for every commit. No fetch, push or rescue."""
    dot = repo / ".git"
    if (not dot.is_dir() or dot.is_symlink() or any((dot / key).exists() for key in (
            "worktrees", "commondir", "modules", "info/grafts", "objects/info/alternates", "shallow",
            "rebase-apply", "rebase-merge", "MERGE_HEAD", "CHERRY_PICK_HEAD", "index.lock", "gc.pid"))):
        raise Keep("unsafe_repo")
    standalone_config(repo)
    project_cleanup.clean(repo, local_only=True)
    # --remotes is deliberately local. Missing remote-tracking refs leave every local commit unproven.
    if (project_cleanup.git(repo, "rev-list", "-1", "HEAD", "--all", "--reflog", "--not", "--remotes",
                            local_only=True)
            or project_cleanup.git(repo, "fsck", "--connectivity-only", "--no-reflogs", "--unreachable",
                                   local_only=True)):
        raise Keep("unpushed_kept")


def remove_local_pushed(root: Path, path: Path, policy: Policy, confirmed: str) -> bool:
    """Local-only fallback for an exact server push receipt. Never salvage or use _remove_plain."""
    if policy.dry_run:
        return policy.attempt(_local_pushed, root, path, policy, confirmed)
    with pace.deleting(path):
        return policy.attempt(_local_pushed, root, path, policy, confirmed)


def _local_pushed(root, path, policy, confirmed):
    repo, dot = path / "repo", path / "repo/.git"
    if (not valid_root(root) or not inside(root, dot) or not dot.is_dir()
            or path.is_mount() or any(r.is_relative_to(path) for r in policy.roots)
            or not re.fullmatch(r"t_[0-9a-f]{16}", path.name)
            or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", confirmed)):
        raise Keep("unsafe_path", path.name)
    policy.check_git(repo)
    before = path.lstat()
    stamp = latest(path, [repo])
    # The receipt covers only repo/. No sibling data, other repositories or borrowed metadata.
    for child in path.iterdir():
        if child != repo and not (child.name == "outputs" and not child.is_symlink()
                                  and child.is_dir() and not any(child.iterdir())):
            raise Keep("dirty", path.name)
    if (any((dot / name).exists() for name in ("worktrees", "commondir", "modules", "info/grafts"))
            or any((dot / "objects/pack").glob("*.promisor")) or any(p != dot for p in pace.nested_git(repo))):
        raise Keep("unsafe_repo", path.name)
    policy.inspect(path, checkout=repo, metadata=True)
    standalone_config(repo)
    if not receipted(repo, confirmed):
        raise Keep("unpushed_kept", path.name)
    # A dropped branch can still leave a commit even after its reflog has expired.
    unreachable = project_cleanup.git(repo, "fsck", "--connectivity-only", "--no-reflogs", "--unreachable",
                                      local_only=True)
    if unreachable:
        raise Keep("unpushed_kept", path.name)
    policy.idle(path)
    if not os.path.samestat(before, path.lstat()) or stamp != latest(path, [repo]):
        raise Keep("running", path.name)
    if not policy.preview(path):
        _remove_task_tree(path)
    policy.removed += 1
    return True


def worktree_admin(path: Path, child: Path, root: Path = None) -> Path:
    """child/.git is a file: -> its admin directory (<main>/.git/worktrees/<name>) when child is a linked
    worktree of a repository inside this same task directory, or of the dispatcher's own repository under the
    work root (sessions share one), and that repository lists child back. Anything else (a submodule, a
    worktree of a repository outside the work root, a pointer that cannot be verified) raises Keep
    ("unsafe_repo"): its history lives somewhere this cleanup does not see."""
    dot = child / ".git"
    label = f"{child.relative_to(path.parent).as_posix()}/.git"
    try:
        pointer = dot.read_text(errors="replace").strip()
    except OSError:
        raise Keep("unsafe_repo", f"{label}: unreadable")
    if not pointer.startswith("gitdir: ") or "\n" in pointer:
        raise Keep("unsafe_repo", f"{label}: not a gitdir pointer")
    target = Path(os.path.normpath(child / pointer[8:].strip()))
    root = root or path
    if not inside(root, target) or not target.is_dir():
        raise Keep("unsafe_repo", f"{label}: points outside the work root")
    common = target.parent.parent
    if target.parent.name != "worktrees" or common.name != ".git" or not common.is_dir() \
            or common.is_symlink() or not inside(root, common.parent):
        raise Keep("unsafe_repo", f"{label}: not a linked worktree (submodule or unknown layout)")
    try:
        back = (target / "gitdir").read_text(errors="replace").strip()
        shared = (target / "commondir").read_text(errors="replace").strip()
    except OSError:
        raise Keep("unsafe_repo", f"{label}: worktree entry is incomplete")
    if Path(os.path.normpath(target / back)) != dot or Path(os.path.normpath(target / shared)) != common:
        raise Keep("unsafe_repo", f"{label}: the repository does not list this worktree back")
    return target


def outside_worktree(path: Path, child: Path, root: Path = None) -> bool:
    """child is a linked worktree of a readable repository outside the work root (an agent's clone in /private/tmp).
    What is checked out here is saved and deleted like any checkout; that repository is only read, never changed."""
    dot, root = child / ".git", root or path
    try:
        if dot.is_symlink() or not dot.is_file() or dot.stat().st_size > 4096:
            return False
        pointer = dot.read_text(errors="replace").strip()
        if not pointer.startswith("gitdir: ") or "\n" in pointer:
            return False
        admin = Path(os.path.normpath(child / pointer[8:].strip()))
        back = Path(os.path.normpath(admin / (admin / "gitdir").read_text(errors="replace").strip()))
        return (admin.parent.name == "worktrees" and not admin.is_relative_to(root)
                and not admin.resolve().is_relative_to(root.resolve()) and admin.is_dir()
                and (admin.parent.parent / "objects").is_dir()
                and back.parent.resolve() == child.resolve() and back.name == ".git")
    except (OSError, ValueError):
        return False


def checkouts(path: Path, skip=None, root: Path = None) -> list[Path]:
    """Repositories an agent cloned inside its task directory, also inside repo/ or inside one another, and linked
    worktrees of those repositories that live in the task directory too (each is checked on its own; symlinks
    are not followed). A worktree may point at the dispatcher's own repository under the work root."""
    found, pending = [], [path]
    while pending:
        parent = pending.pop()
        with pace.scandir(parent) as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False) or entry.name == ".git":
                    continue
                child = Path(entry.path)
                dot = child / ".git"
                if child == skip:
                    pending.append(child)
                    continue
                if dot.is_symlink():
                    raise Keep("unsafe_repo", f"{child.relative_to(path.parent).as_posix()}/.git: a symlink")
                if dead_worktree(dot):
                    pending.append(child)
                    continue
                if dot.is_file() and git_marker(dot):
                    if not outside_worktree(path, child, root):
                        worktree_admin(path, child, root)
                    found.append(child)
                elif dot.is_dir():
                    found.append(child)
                pending.append(child)
    return sorted(found)


def foreign_worktrees(repo: Path, path: Path, repos, root: Path):
    """The entries of repo/.git/worktrees that are not one of this task directory's verified worktrees.
    -> ([(entry, worktree dir)] inside the work root, [names] outside it). An entry inside the work root is
    the dispatcher's or the agent's own and may be pruned once it holds no unique work. One outside keeps its files:
    its commits are among those saved here (salvage.tips), and nothing outside the work root is touched."""
    admins = {worktree_admin(path, r, root) for r in repos if (r / ".git").is_file()
              and not outside_worktree(path, r, root)}
    inside_root, outside = [], []
    for entry in sorted((repo / ".git/worktrees").iterdir()):
        if entry in admins:
            continue
        try:
            pointer = (entry / "gitdir").read_text(errors="replace").strip()
        except OSError:
            outside.append(entry.name)
            continue
        target = Path(os.path.normpath(entry / pointer))
        worktree = target.parent
        if target.name != ".git" or not inside(root, worktree) or worktree == path:
            outside.append(entry.name)
        else:
            inside_root.append((entry, worktree))
    return inside_root, sorted(outside)


def _remove(policy, root, path, confirmed, remote=None, salvage=False):
    if not valid_root(root):
        raise Keep("unsafe_path", "work root rejected")
    if not inside(root, path) or not path.is_dir():
        raise Keep("unsafe_path", f"{path.name}: not a directory inside the work root")
    policy.check(path)
    _guard_outputs(path)
    if (path / ".git").is_symlink():
        raise Keep("unsafe_path", f"{path.name}/.git: a symlink")
    if (path / ".git").is_file() and git_marker(path / ".git"):
        return project_cleanup.linked(policy, path, runtime=True)
    repo = path / "repo"
    if repo.is_symlink():
        raise Keep("unsafe_path", f"{path.name}/repo: a symlink")
    borrowed = (repo / ".git").is_symlink()
    if borrowed:
        policy.git_link(repo / ".git")
    checkout = repo if (repo / ".git").is_dir() else None
    if salvage or (borrowed and remote):
        try:
            with salvage_mod.budget():
                return _salvage(policy, root, path, confirmed, remote, checkout)
        except Keep as exc:
            if borrowed and exc.code in ("push_failed", "no_remote", "git_error", "dirty"):
                raise Keep("unpushed_kept", exc.detail)
            raise
    policy.inspect(path, checkout=checkout)
    policy.idle(path)
    if checkout:
        policy.check_git(repo)
        label = f"{path.name}/repo"
        if not borrowed and (repo / ".git/worktrees").exists():
            raise Keep("unsafe_repo", f"{label}: has linked worktrees")
        head = project_cleanup.clean(repo)
        # Task checkouts are untrusted. Only trust the worker's own checkout/push receipt.
        if not confirmed or head != confirmed:
            raise Keep("unpushed_kept" if borrowed else ("push_failed" if confirmed else "unknown"),
                       f"{label}: HEAD is not the worker's receipt" if confirmed else f"{label}: no receipt")
        refs = project_cleanup.git(repo, "for-each-ref", "--format=%(objectname)")
        if project_cleanup.git(repo, "rev-list", "--max-count=1", "--reflog", "--not", head):
            raise Keep("unknown", f"{label}: reflog holds commits past the receipt")
        if any(not project_cleanup.contains(repo, head_sha, head) for head_sha in refs.splitlines()):
            raise Keep("unknown", f"{label}: refs hold commits past the receipt")
    if not policy.preview(path):
        _remove_task_tree(path)
    policy.removed += 1
    return True


def latest(path: Path, repos) -> int:
    """Newest change in the tree. Not .git/objects: writing an object that is already there touches it (git
    "freshens" it), and an object alone is not work; refs, logs, the index and the working tree are."""
    skip = {r / ".git/objects" for r in repos}
    newest, pending = path.lstat().st_mtime_ns, [path]
    while pending:
        with pace.scandir(pending.pop()) as entries:
            for entry in entries:
                child = Path(entry.path)
                if child in skip:
                    continue
                newest = max(newest, entry.stat(follow_symlinks=False).st_mtime_ns)
                if entry.is_dir(follow_symlinks=False):
                    pending.append(child)
    return newest


def main_repo(repo: Path) -> Path:
    """A verified internal worktree's own repository (worktree_admin has checked the layout), else repo."""
    dot = repo / ".git"
    if dot.is_file():
        return Path(os.path.normpath(repo / dot.read_text().strip()[8:])).parent.parent.parent
    return repo


def refused_for_good(exc: Keep) -> bool:
    """A known push limitation can use a bundle. A failed local Git operation must stop this attempt."""
    return exc.code in ("objects_missing", "dirty") or (exc.code == "push_failed" and not re.search(
        r"timed out|remote unreachable|no space left", exc.detail or ""))


def _salvage(policy, root, path, confirmed, remote, managed, remover=None):
    """remover: what deletes the directory once its work is saved (default: the walk that never takes outputs)."""
    repos = ([managed] if managed else []) + checkouts(path, skip=managed, root=root)
    # Do not release the backing repository of another task or an external worktree.
    registrations, extra = [], []
    for repo in list(repos):
        if (repo / ".git").is_symlink():
            continue  # borrowed metadata, including its worktree registrations, stays untouched
        if (repo / ".git").is_dir() and (repo / ".git/worktrees").exists():
            held, foreign = foreign_worktrees(repo, path, repos + extra, root)
            if foreign and policy.task_round:
                raise Keep("unsafe_repo", "repository has external worktrees")
            if foreign:
                policy.log(f"{repo.relative_to(root).as_posix()}: linked worktrees outside the work root stay as they "
                           f"are ({', '.join(foreign)[:200]})")
            for _, worktree in held:
                relative = worktree.relative_to(root)
                if (any(TASK.fullmatch(n) or n.startswith("s_") for n in relative.parts)
                        or getattr(policy, "task_round", False)) and not worktree.is_relative_to(path):
                    if worktree.exists() and (policy.task_round or worktree.name not in policy.busy):
                        raise Keep("unsafe_repo", "linked worktree belongs to another directory")
                    continue
                if worktree.name in policy.busy or worktree.is_relative_to(path):
                    continue          # in use, or already part of this task directory: leave it alone
                if (worktree / ".git").is_symlink() or not (worktree / ".git").is_file():
                    continue          # stale registration
                if worktree not in extra:
                    extra.append(worktree)
    repos += extra
    for repo in repos:                # validate each registration before touching it
        if (repo / ".git").is_file():
            main = main_repo(repo)
            if policy.task_round and not main.is_relative_to(path):
                raise Keep("unsafe_repo", "worktree belongs to another repository")
            if not main.is_relative_to(root):
                continue              # somebody else's repository: its list of worktrees is its own business
            if inside(root, main) and not main.is_relative_to(path):
                registrations.append((main, repo, worktree_admin(path, repo, root)))
    held = policy.held.get(path)      # judged before anything else was done (withhold); None: nothing is let past
    unsent = held.unsent if held else ()
    if held and held.stay and remover is None:
        from worker import evict

        def remover(target):
            from worker import task_preserve
            task_preserve.guard_legacy(target)
            evict.release_around(target, held.stay)
    policy.inspect(path, checkout=repos, held=held)
    policy.idle(path)
    outside = {}                      # worktree dir -> newest change when it was checked
    for worktree in extra:
        if not worktree.exists():
            continue
        if worktree.name in policy.busy:
            continue
        _guard_outputs(worktree)
        policy.inspect(worktree, checkout=worktree)
        policy.idle(worktree)
        outside[worktree] = latest(worktree, [worktree])
    before = latest(path, repos)
    outcome, sent = None, 0
    mirrors_here = sorted(p for p in (root / ".mirrors").glob("*.git") if inside(root, p))

    def saved(label, code):
        nonlocal outcome
        if code not in salvage_mod.RANK:
            raise Keep("git_error", f"{label}: rescue did not confirm success")
        if outcome is None or salvage_mod.RANK[code] > salvage_mod.RANK[outcome]:
            outcome = code

    def hand_over(repo, label, receipt, alone):
        """No remote will take it: a git bundle on the ordering side instead (salvage.bundle)."""
        nonlocal sent

        def send(file):
            nonlocal sent
            sent += 1
            policy.send_bundle(task_id_of(path.name), file, rescue_bundle.name_for(path.name, sent))
        return salvage_mod.bundle(repo, label, send, receipt=receipt, mirrors=mirrors_here, alone=alone,
                                  dry_run=policy.dry_run, exclude=unsent)

    for repo in repos:
        policy.check_git(repo)
        label = repo.relative_to(root).as_posix()
        if repo == path / "sampleproject":
            try:
                if _check_sparse(policy, repo):
                    continue
            except Keep as exc:   # work in it: saved below like any other sparse checkout's
                if exc.code not in ("dirty", "unpushed_kept") or not (policy.postpone or policy.second):
                    raise
        unsafe_key = salvage_mod.has_unsafe_config(repo)
        if unsafe_key:   # clean filters / includes would run the agent's commands
            # Keep the key in the receipt. The caller may still hand committed
            # objects to the rescue bundle path without executing the setting.
            if policy.send_bundle is None:
                raise Keep("unsafe_repo", f"{label}: UNSAFE_GIT_CONFIG ({unsafe_key})")
            saving(policy, path, repos)
            try:
                code = hand_over(repo, label, confirmed, outside_worktree(path, repo, root))
            except salvage_mod.Deferred:
                raise
            except Keep as exc:
                raise Keep("UNSAFE_GIT_CONFIG", f"{label}: {unsafe_key}; bundle: {exc.detail}") from None
            saved(label, code)
            continue
        if (repo / ".gitmodules").is_file():
            # Status and publication are non-recursive. Deletion stays
            # conservative because nested checkout state is outside this pass.
            raise Keep("unsafe_repo", f"{label}: .gitmodules state not verified")
        main = main_repo(repo)
        if main == managed:   # the task checkout itself, or one of its worktrees: the worker knows its remote
            try:
                if receipted(repo, confirmed):
                    continue
            except Keep as exc:
                if exc.code not in ("dirty", "git_error"):
                    raise
            url = remote
        else:
            # A nested or unbound repository has no worker-approved push target.
            # Keep its work locally or deliver it to the ordering side as a bundle.
            url = salvage_mod.origin(main) if salvage_mod.LOCAL_REMOTES else None
        if not url:
            # A repository the task made itself (fixture, gates, pristine): it needs no remote when it holds
            # nothing of its own — no commit, or every tip already in this task's checkouts or its mirror.
            if not (repo / ".git").is_symlink() and salvage_mod.known_locally(repo, [r for r in repos if r != repo]):
                continue
            if policy.send_bundle is None:
                raise Keep("no_remote", f"{label}: no remote to push to")
        saving(policy, path, repos)
        alone = outside_worktree(path, repo, root)
        receipt = confirmed if main == managed else None
        try:
            code = (salvage_mod.salvage(repo, url, path.name, label, trusted=main == managed, dry_run=policy.dry_run,
                                        mirrors=mirrors_here, alone=alone, exclude=unsent, receipt=receipt)
                    if url else hand_over(repo, label, receipt, alone))
        except Keep as exc:
            if not url or policy.send_bundle is None or not refused_for_good(exc):
                raise
            try:
                code = hand_over(repo, label, receipt, alone)
            except Keep as second:
                if isinstance(second, salvage_mod.Deferred) or second.code == "bundle_too_large":
                    raise
                raise Keep(exc.code, f"{exc.detail}; bundle: {second.detail}") from None
        saved(label, code)
    if outcome:   # the network took a while: nothing may have changed since the first look
        policy.inspect(path, checkout=repos, held=held)
        policy.idle(path)
        if latest(path, repos) != before:
            raise Keep("running", f"{path.name}: changed while it was being checked")
        for worktree, seen in outside.items():
            if worktree.exists() and latest(worktree, [worktree]) != seen:
                raise Keep("running", f"{policy.rel(worktree)}: changed while it was being checked")
    if policy.preview(path):
        policy.planned.extend(outside)
        return True
    for main, child, admin in registrations:
        # Remove only this verified worktree. A repository-wide prune would affect other registrations.
        if admin != worktree_admin(path, child, root):
            raise Keep("unsafe_repo")
        policy.idle(child)
        policy.idle(admin)
        project_cleanup.git(main, "worktree", "remove", str(child))
    (remover or _remove_task_tree)(path)
    for worktree in outside:
        if worktree.exists():
            policy.idle(worktree)
            _remove_task_tree(worktree)
            policy.removed += 1
    policy.removed += 1
    if outcome:
        policy.reasons[outcome] += 1
    return True


def local_files(root: Path, busy: set[str], policy=None) -> int:
    policy = policy or Policy(root, busy)
    if not valid_root(root):
        raise Keep("unsafe_path", "work root rejected")
    removed = 0
    cutoff = time.time() - 3600
    files = list(root.iterdir())
    state = root / ".state"
    if inside(root, state) and state.is_dir():
        files.extend(state.glob(".agents-*.json.*.tmp"))
    for p in files:
        if not (p.name.startswith(".pull-") or p.name.endswith(".tmp")):
            continue
        if re.search(r"credential|token|secret|password|\.env|\.pem|\.key|id_rsa|id_ed25519|auth|npmrc|netrc|backup|\.db", p.name, re.I):
            policy.reasons["unknown"] += 1
            continue
        try:
            if inside(root, p) and p.is_file() and p.stat().st_mtime < cutoff:
                if not policy.attempt(unlink_idle, policy, p):
                    continue
                removed += 1
        except OSError:
            continue
    envs = root / deps.ENVS
    if inside(root, envs) and envs.is_dir():
        slugs = {p.name.rsplit("-", 1)[0].casefold() for p in envs.iterdir()
                 if re.fullmatch(r"[A-Za-z0-9._-]+-[a-f0-9]{12}", p.name)}
        for slug in slugs:
            removed += deps.prune(envs, slug, None, policy)
        removed += deps.expire(envs, policy)   # an earlier change / C: unused for retention.DAYS
    return removed


def unlink_idle(policy, p):
    policy.idle(p)
    if not policy.preview(p):
        cleanup_audit.unlink(p, "temporary")
    return True


def caches(root: Path, home: Path = None, policy=None) -> int:
    """The regular sweep passes no home directory. Only the task installer cache is eligible there."""
    policy = policy or Policy(root)
    worker_cache = root / deps.UV_CACHE
    if home is None and not worker_cache.is_dir():
        return 0
    if shutil.disk_usage(root).free >= disk_goal.MIN_FREE:
        return 0
    removed = policy.removed
    if (root != home and inside(root, worker_cache) and worker_cache.is_dir()
            and not git_marker(worker_cache / ".git")):
        policy.attempt(project_cleanup.discard, policy, worker_cache, False)
    if home is None:
        return policy.removed - removed
    for name in CACHES:
        p = home / name
        if (any(p.is_relative_to(r) for r in [root, *policy.roots]) and inside(home, p)
                and p.is_dir() and not git_marker(p / ".git")):
            policy.attempt(project_cleanup.discard, policy, p, False)
    try:
        low = shutil.disk_usage(home).free < HOME_CACHES_BELOW
    except OSError:
        low = False
    for name in HOME_CACHES if low else ():
        p = home / name
        if not (inside(home, p) and p.is_dir() and not git_marker(p / ".git")):
            continue
        added = p not in policy.roots
        if added:
            policy.roots.append(p)   # only for this one delete: every other check of the policy still applies
        try:
            policy.attempt(project_cleanup.discard, policy, p, False)
        finally:
            if added:
                policy.roots.remove(p)
    # The staged sweep handles scratch once it has the live task paths. Do not run a
    # separate, age-only deletion here when the home volume is low.
    return policy.removed - removed


def old_temp_files(tmp: Path = None) -> int:
    """Compatibility for older callers. Apply the same whitelist and open-file checks as L2/L3."""
    bases = [Path(tmp)] if tmp is not None else None
    return sum(row["removed"] for row in homecache.clean_tmp(bases=bases))


# ------------------------------------------------------------------ an earlier change#: aged mirrors and codex sessions

def mirror_users(root: Path, without=()) -> set:
    """Mirrors' objects directories some checkout under the work root still borrows (objects/info/alternates).
    without: directories that do not count."""
    used, projects = set(), root / "projects"
    dirs = [d for d in root.iterdir() if not d.name.startswith(".")]
    if inside(root, projects) and projects.is_dir():
        dirs += [d for proj in projects.iterdir() if not proj.is_symlink() and proj.is_dir() for d in proj.iterdir()]
    if inside(root, root / ".spares") and (root / ".spares").is_dir():     # worker/spares.py
        dirs += (root / ".spares").iterdir()
    for d in dirs:
        if d in without or d.is_symlink() or not d.is_dir():
            continue
        for dot in (d / ".git", *d.glob("*/.git")):
            if dot.is_symlink():
                try:
                    used.add(str(dot.resolve(strict=True) / "objects"))
                except (OSError, RuntimeError):
                    pass
                continue
            alt = dot / "objects/info/alternates"
            try:
                for line in alt.read_text(errors="replace").splitlines():
                    if line.strip():
                        # Git resolves relative entries against the object store, not info/.
                        entry = alt.parent.parent / line.strip()
                        used.add(os.path.normpath(entry))
                        used.add(str(entry.resolve()))
            except OSError:
                continue
    return used


def mirror_used_at(mirror: Path, borrowed_too: bool = True) -> float:
    """When a task last used the cache (and, borrowed_too, when a sweep last found a checkout borrowing it)."""
    borrowed = mirror / MIRROR_BORROWED   # the last sweep that found a task checkout borrowing it
    try:
        last = borrowed.lstat().st_mtime if borrowed_too and borrowed.is_file() and not borrowed.is_symlink() else 0.0
    except OSError:
        last = 0.0
    stamp = mirror / MIRROR_STAMP
    if stamp.is_file() and not stamp.is_symlink():
        return max(last, stamp.stat().st_mtime)
    times = []   # a mirror from before the stamp: its own last fetch or write
    for p in (mirror, mirror / "FETCH_HEAD", mirror / "packed-refs", mirror / "refs", mirror / "objects/pack"):
        try:
            times.append(p.lstat().st_mtime)
        except OSError:
            continue
    return max(times + [last])


def _borrow_stamp(mirror: Path, used: set) -> None:
    """Stamp a cache a kept task checkout borrows now (nothing written when nobody borrows it)."""
    if not (os.path.normpath(mirror / "objects") in used or str((mirror / "objects").resolve()) in used):
        return
    stamp = mirror / MIRROR_BORROWED
    try:
        if stamp.is_symlink():
            return
        if stamp.exists():
            stamp.touch()
            return
        before = mirror.lstat()   # creating the stamp must not look like a use of the cache (mirror_used_at)
        stamp.touch()
        os.utime(mirror, ns=(before.st_atime_ns, before.st_mtime_ns), follow_symlinks=False)
    except OSError:
        pass


def mirror_temporaries(root: Path, base: Path, policy) -> int:
    """<cache>.git.tmp directories a cache build left half done (an older prep): untouched for an hour (newest
    change anywhere inside), no process has anything in them open and no task of this worker holds the cache's
    lock -> deleted."""
    from worker import prep
    removed = 0
    for tmp in sorted(base.glob("*.git.tmp")):
        try:
            if tmp.is_symlink() or not tmp.is_dir() or not inside(root, tmp):
                continue
            if _backup_newest(tmp, time.monotonic() + 60) > time.time() - MIRROR_TMP_S:
                continue
        except OSError:
            continue

        def go(policy, tmp):
            mirror = tmp.with_name(tmp.name[:-len(".tmp")])
            lock = prep._lock(mirror)
            if not lock.acquire(blocking=False):
                raise Keep("running", f"{policy.rel(tmp)}: the cache is being built")
            try:
                with prep.mirror_file_lock(mirror):
                    policy.idle(tmp)
                    if not policy.preview(tmp):
                        _force_rmtree(tmp)
            except BlockingIOError:
                raise Keep("running", f"{policy.rel(tmp)}: the cache is being built")
            finally:
                lock.release()
            return True
        if policy.attempt(go, policy, tmp):
            policy.removed += 1
            policy.reasons["mirror_tmp"] += 1
            removed += 1
    return removed


def mirror_freed(policy) -> int:
    return getattr(policy, "mirror_bytes", 0)


def idle_mirror_bytes(root: Path, going) -> int:
    """Size of the caches nobody would borrow once the task directories in `going` are gone (an estimate)."""
    base = root / ".mirrors"
    if not (inside(root, base) and base.is_dir()):
        return 0
    used, total = mirror_users(root, going), 0
    for mirror in base.glob("*.git"):
        if (not mirror.is_symlink() and mirror.is_dir() and os.path.normpath(mirror / "objects") not in used
                and str((mirror / "objects").resolve()) not in used):
            total += dir_bytes(mirror)
    return total


def mirrors(root: Path, policy=None, days: float = MIRROR_DAYS, enough=None) -> int:
    """<work root>/.mirrors/*.git no task has used and no kept task checkout has borrowed for `days` (3; the
    sweep stamps a borrowed cache, so the days count from when the last borrower went): deleted (the next task
    that needs one makes it again). Hard links into other repositories' packs are only unlinked here, the other
    repository keeps its own link. A half-built <cache>.git.tmp untouched for an hour and open nowhere goes too.
    enough (the disk is still below the target): the largest first, until enough() says so; who borrowed a
    cache in the past does not count then, only who borrows it now."""
    policy = policy or Policy(root)
    base = root / ".mirrors"
    if not (inside(root, base) and base.is_dir()):
        return 0
    cutoff, removed = time.time() - days * 86400, 0
    removed += mirror_temporaries(root, base, policy)
    used = mirror_users(root)
    if not policy.dry_run:
        for mirror in sorted(base.glob("*.git")):
            if not mirror.is_symlink() and mirror.is_dir() and inside(root, mirror):
                _borrow_stamp(mirror, used)
    evicting = enough is not None
    order = sorted(base.iterdir())
    if evicting:
        order.sort(key=lambda m: -dir_bytes(m) if m.is_dir() and not m.is_symlink() else 0)
    for mirror in order:
        if mirror.is_symlink() or not mirror.is_dir() or not mirror.name.endswith(".git") \
                or not inside(root, mirror):
            continue
        if evicting and (policy.overdue() or enough()):
            break
        size = dir_bytes(mirror) if evicting else 0
        try:
            if mirror_used_at(mirror, borrowed_too=False) > cutoff:
                continue
            if any(mirror.glob("*.lock")) or (mirror / "gc.pid").exists() \
                    or mirror.with_name(mirror.name + ".tmp").exists():
                policy.reasons["locked"] += 1
                continue
            if used is None:
                used = mirror_users(root)
            if os.path.normpath(mirror / "objects") in used or str((mirror / "objects").resolve()) in used:
                policy.reasons["retention"] += 1
                policy.note("retention", f"{policy.rel(mirror)}: borrowed by a task checkout still kept")
                continue
            if not evicting and mirror_used_at(mirror) > cutoff:   # its last borrower went less than 3 days ago
                policy.reasons["retention"] += 1
                continue
        except OSError:
            continue

        def go(policy, mirror):
            from worker import prep   # its per-mirror lock: a task starting now waits, or we skip
            lock = prep._lock(mirror)
            if not lock.acquire(blocking=False):
                raise Keep("running", f"{policy.rel(mirror)}: a task is using it")
            try:
                with prep.mirror_file_lock(mirror):
                    if mirror_used_at(mirror, borrowed_too=not evicting) > cutoff:
                        raise Keep("running", f"{policy.rel(mirror)}: used just now")
                    # A checkout may have been published since the sweep's first snapshot.
                    if str((mirror / "objects").resolve()) in mirror_users(root):
                        raise Keep("retention", f"{policy.rel(mirror)}: borrowed by a task checkout")
                    policy.idle(mirror)
                    if not policy.preview(mirror):
                        _force_rmtree(mirror)
            except BlockingIOError:
                raise Keep("running", f"{policy.rel(mirror)}: a task is using it")
            finally:
                lock.release()
            return True
        if policy.attempt(go, policy, mirror):
            policy.removed += 1
            policy.reasons["mirror"] += 1
            policy.mirror_bytes = mirror_freed(policy) + size
            removed += 1
    return removed


# an earlier change / C (2026-12-22): only the agent sessions this worker's tasks wrote go, retention.DAYS after their last write:
# a session file under ~/.codex/sessions or ~/.claude/projects whose recorded working directory (codex: the
# session_meta line's payload.cwd; claude: each line's cwd) is inside the work root. The machine owner's own
# sessions (any other cwd, or none recorded) and everything else under ~/.codex / ~/.claude are never touched.
SESSION_HEAD = 256 * 1024
SESSION_BASES = (".codex/sessions", ".claude/projects")


def session_cwd(path: Path):
    """The working directory a session file records in its first lines (None: none found)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(SESSION_HEAD)
    except OSError:
        return None
    for line in head.split(b"\n")[:200]:
        if b'"cwd"' not in line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        for value in (item.get("cwd"), (item.get("payload") or {}).get("cwd")
                      if isinstance(item.get("payload"), dict) else None):
            if isinstance(value, str) and value.startswith("/"):
                return value
    return None


def own_session(root: Path, path: Path, busy=()) -> bool:
    """A session one of this worker's tasks wrote (its cwd inside the work root), not of a running task."""
    cwd = session_cwd(path)
    if not cwd:
        return False
    for here, base in ((Path(os.path.realpath(cwd)), Path(os.path.realpath(root))),
                       (Path(os.path.normpath(cwd)), Path(os.path.normpath(root)))):
        if here.is_relative_to(base):
            return not any(part in busy for part in here.relative_to(base).parts)
    return False


def own_sessions(home: Path, root: Path, policy=None, days: float = None, busy_paths=()) -> int:
    """Session files of this worker's tasks not written for `days` (retention.DAYS), with the directory a Claude
    session keeps next to its file (<id>/: subagents, tool results); then empty directories they leave.
    Symlinks are never followed; a file any process has open stays."""
    days = retention.DAYS if days is None else days
    cutoff, removed = time.time() - days * 86400, 0
    busy = set(policy.busy) if policy is not None else set()
    held = [Path(b) for b in busy_paths]
    guard = homecache.Guard(homecache.in_use_snapshot())
    for rel in SESSION_BASES:
        base = home / rel
        if any(p.is_symlink() for p in (home / rel.split("/")[0], base)) or not base.is_dir():
            continue
        for parent, dirs, files in pace.walk(base, topdown=False, followlinks=False):
            for name in files:
                p = Path(parent, name)
                try:
                    st = p.lstat()
                    if not (name.endswith(".jsonl") and stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff):
                        continue
                    if not own_session(root, p, busy) or not guard.allows(p, base) or any(
                            p.is_relative_to(h) for h in held) or (policy and policy.protected(p)):
                        continue
                    now = p.lstat()   # reading it moved its atime: the rest must be as it was
                    if (now.st_size, now.st_mtime_ns, now.st_ino) != (st.st_size, st.st_mtime_ns, st.st_ino):
                        continue
                    if policy is None or not policy.preview(p):
                        if not drop_file(p):
                            continue
                        side = p.with_suffix("")
                        if side.is_dir() and not side.is_symlink() and guard.allows(side, base):
                            shutil.rmtree(side, ignore_errors=True)
                    removed += 1
                except OSError:
                    continue
            if Path(parent) != base and not (policy and policy.dry_run) and removed:
                try:
                    if guard.allows(Path(parent), base) and not (policy and policy.protected(Path(parent))):
                        Path(parent).rmdir()   # only when empty
                except OSError:
                    pass
    if policy is not None and removed:
        policy.reasons["own_session"] += removed
    return removed


def evidence_archives(root: Path, policy=None, days: float = None) -> int:
    """an earlier change / C: <work root>/.evidence-archive/*.tar.gz older than retention.DAYS (the evidence went to the server)."""
    days = retention.DAYS if days is None else days
    base = root / ".evidence-archive"
    if base.is_symlink() or not base.is_dir() or not inside(root, base):
        return 0
    cutoff, removed = time.time() - days * 86400, 0
    guard = homecache.Guard(homecache.in_use_snapshot())
    for p in base.iterdir():
        try:
            st = p.lstat()
            if (stat.S_ISREG(st.st_mode) and p.name.endswith(".tar.gz") and st.st_mtime < cutoff
                    and guard.allows(p, base) and not (policy and policy.protected(p))):
                if (policy is None or not policy.preview(p)) and not drop_file(p):
                    continue
                removed += 1
        except OSError:
            continue
    if policy is not None and removed:
        policy.reasons["evidence_archive"] += removed
    return removed


# ------------------------------------------------------------------ finished task directories, by fixed rules
# 2026-12-18 (示例工位: 13 GB in work_root/projects, 示例工位: ~100 GB in projects/default left behind: from before an upgrade
# restart, an older version or another worker process, so nothing on this machine knew their state). The worker
# asks the server (POST /w/tasks/status) about every t_<id>[-retry-N] directory it finds and decides here:
FINISHED_KEEP_S = 2 * 3600      # finished (succeeded / failed / cancelled) at least this long ago
CONTINUE_KEEP_S = 24 * 3600     # a finished task nothing continued from yet may still be continued (continue_from)
UNKNOWN_KEEP_S = 7 * 86400      # a task the server does not know (cleared, another site's): untouched this long
TERMINAL = ("succeeded", "failed", "cancelled")
FINISHED_DELETE = {"finished_task", "unknown_old"}


def task_id_of(name: str) -> str:
    """t_<16 hex>[-retry-N] -> t_<16 hex>."""
    return name[:18]


def local_outputs(path: Path) -> bool:
    """False only for a missing or provably empty outputs tree. Never follow links."""
    out = path / "outputs"
    try:
        st = out.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True

    def unreadable(error):
        raise error

    try:
        if not stat.S_ISDIR(st.st_mode) or out.is_mount():
            return True
        for _parent, dirs, files, fd in os.fwalk(out, onerror=unreadable, follow_symlinks=False):
            pace.tick(1 + len(dirs))
            if files or any(not stat.S_ISDIR(os.stat(d, dir_fd=fd, follow_symlinks=False).st_mode) for d in dirs):
                return True
        return not os.path.samestat(st, out.lstat())
    except OSError:
        return True


def dir_bytes(path: Path) -> int:
    """Disk space a tree takes (allocated blocks; symlinks not followed)."""
    total = 0
    for parent, dirs, files in pace.walk(path, followlinks=False):
        for name in dirs + files:
            try:
                st = os.lstat(os.path.join(parent, name))
            except OSError:
                continue
            total += getattr(st, "st_blocks", 0) * 512 or st.st_size
    try:
        total += path.lstat().st_blocks * 512
    except (OSError, AttributeError):
        pass
    return total


def finished_verdict(facts, dir_age_s: float, outputs_here: bool) -> tuple[bool, str]:
    """(delete?, code). facts: the server's answer for the task (None: the server does not know it / not this
    machine's). dir_age_s: seconds since the directory last changed (cleanup.age). outputs_here: local_outputs()."""
    if facts is None:
        return (True, "unknown_old") if dir_age_s >= UNKNOWN_KEEP_S else (False, "unknown_recent")
    if facts.get("status") not in TERMINAL:
        return False, "not_finished"            # queued / leased / running
    age = facts.get("finished_age_s")
    if type(age) is not int or age < FINISHED_KEEP_S:
        return False, "retention"
    if facts.get("session_busy"):
        return False, "session_busy"
    if facts.get("session_latest"):
        return False, "session_latest"          # an open session goes on in this directory
    if age < CONTINUE_KEEP_S and not facts.get("continued"):
        return False, "continuable"             # continue_from may still pick it up
    outputs = facts.get("outputs")
    if outputs == "pending":
        return False, "outputs_pending"
    if outputs not in ("uploaded", "none"):
        return False, "unknown"
    if outputs == "none" and outputs_here:
        return False, "outputs_not_uploaded"
    return True, "finished_task"


def finished_summary(policy) -> dict:
    """The report's 「已结束任务目录」 line: {removed, freed_bytes, kept, kept_reasons}."""
    summary = getattr(policy, "finished", None)
    if summary is None:
        summary = {"retention_days": retention.DAYS, "removed": 0, "freed_bytes": 0, "kept": 0, "kept_reasons": {}}
        policy.finished = summary
    return summary


def known_outcome(policy, path):
    key = str(path)
    code = finished_summary(policy).get("_kept", getattr(policy, "kept_codes", {})).get(key)
    return bool(code and code != "not_reached") or key in getattr(policy, "withheld", {})


def finished_keep(policy, code: str, detail: str = None, count: bool = True, path: Path = None) -> None:
    """A task directory that stays. count: also into policy.reasons (False: policy.attempt counted it already).
    path: recorded with its reason for the receipt's 「保留占用」 line (kept_breakdown)."""
    from worker import evict
    summary = finished_summary(policy)
    if path is not None and str(path) in getattr(policy, "withheld", {}):
        return
    if path is not None and code in ("not_finished", "snapshot_pending", "unknown", "unknown_task"):
        held = (getattr(policy, "snapshot_held", None) or {}).get(path)
        if held and (code == "snapshot_pending" or held != "running"):   # queued for another machine: not running here
            code = "snapshot_pending"
            hold(policy, path, code, cleanup_text.SNAPSHOT_WHY[held])
    if path is not None and path.name not in policy.busy and evict.resume_only(path):    # a few hundred bytes for a continuation: no work, no space
        policy.missed.pop(policy.rel(path), None)
        records = policy.__dict__.setdefault("resume_records", set())
        records.add(str(path))
        summary["resume_records"] = len(records)
        return
    if path is not None:
        if code == "not_reached" and known_outcome(policy, path):
            return
        if code != "not_reached":
            policy.missed.pop(policy.rel(path), None)
        if summary.get("_kept", {}).get(str(path)) == code:
            return
        _uncount(summary, path)
        summary.setdefault("_kept", {})[str(path)] = code
    summary["kept"] += 1
    summary["kept_reasons"][code] = summary["kept_reasons"].get(code, 0) + 1
    if count:
        policy.reasons[code] += 1
    if detail:
        policy.note(code, detail)


def withheld_only(policy, path: Path) -> bool:
    """Nothing left of the directory but credential-like files that are kept for a person to look at: listed on their
    own (files, bytes), not as a directory that stays."""
    from worker import evict
    files = evict.withheld_files(path)
    if not files:
        return False
    rows = policy.__dict__.setdefault("withheld", {})
    rows[str(path)] = (len(files), sum(f.lstat().st_size for f in files))
    summary = finished_summary(policy)
    summary["withheld_dirs"] = len(rows)
    summary["withheld_files"] = sum(n for n, _ in rows.values())
    summary["withheld_bytes"] = sum(b for _, b in rows.values())
    return True


def _uncount(summary: dict, path: Path) -> None:
    """A directory counted as kept earlier in this sweep is gone now."""
    code = (summary.get("_kept") or {}).pop(str(path), None)
    if code is not None:
        summary["kept"] = max(0, summary["kept"] - 1)
        if summary["kept_reasons"].get(code):
            summary["kept_reasons"][code] -= 1
            if not summary["kept_reasons"][code]:
                del summary["kept_reasons"][code]


def uncount_kept(policy, path: Path) -> None:
    """A directory kept earlier in this sweep is looked at again."""
    summary = finished_summary(policy)
    if "_kept" not in summary:   # kept_breakdown has already summed them up: take its list back
        summary["_kept"] = dict(getattr(policy, "kept_codes", {}))
    _uncount(summary, path)
    policy.kept_codes = summary["_kept"]


def why_kept(code: str, detail: str = "") -> str:
    """The reason a directory is summed up under: a rescue that failed says what it failed on."""
    inner = re.search(r": ([a-z_]+) \(", detail or "") if code == "salvage_failed" else None
    return f"{code}:{inner[1]}"[:32] if inner and inner[1] in UNSAVED_CODES + UNREADABLE_CODES else code


def kept_because(policy, path: Path, code: str) -> None:
    """The last word of this round on a directory that stays, in place of what an earlier step kept it for."""
    uncount_kept(policy, path)
    finished_keep(policy, code, count=False, path=path)


def evicted(policy, path: Path, size: int) -> None:
    """a directory that went to make room, before its retention period was over."""
    uncount_kept(policy, path)
    policy.missed.pop(policy.rel(path), None)
    withheld_only(policy, path)
    summary = finished_summary(policy)
    summary["removed"] += 1
    summary["freed_bytes"] += size
    summary["evicted"] = summary.get("evicted", 0) + 1

    policy.reasons["evicted"] += 1


def _allocated(path: Path, seconds: float):
    """Allocated bytes of one tree by a plain walk; None: not finished in time, or not readable."""
    end, seen = time.monotonic() + seconds, set()
    try:
        total, pending = path.lstat().st_blocks * 512, [path]
        while pending:
            if pace.STOP.is_set() or time.monotonic() > end:
                return None
            with os.scandir(pending.pop()) as entries:
                for n, entry in enumerate(entries):
                    if not n % 1000 and time.monotonic() > end:
                        return None
                    st = entry.stat(follow_symlinks=False)
                    if st.st_nlink > 1 and not entry.is_dir(follow_symlinks=False):
                        if (st.st_dev, st.st_ino) in seen:
                            continue
                        seen.add((st.st_dev, st.st_ino))
                    total += st.st_blocks * 512
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
        return total
    except OSError:
        return None


def whole_space(policy, running=(), seconds: float = 20) -> None:
    """2026-12-29 (示例工位: 66 task directories, 27.12 GB; the receipt said 0.6): kept_bytes only counts what this round
    handled. all_dirs counts every task directory of every project, whatever the round got to, also on 示例工位 and 示例工位.
    task_tmp: the /tmp/ar-<task>-* directories of tasks that do not run. Known sizes are free; what is missing is
    measured within `seconds`, in another order each round and remembered, the rest is said to be unmeasured."""
    from worker import tmp_expire
    root, summary, end = policy.sizes.root, finished_summary(policy), time.monotonic() + seconds
    state = root / ".state"
    dirs, temps = candidates(root), tmp_expire.leftovers(running)
    sizes = {p: policy.sizes.get(p) for p in [*dirs, *temps]}
    unknown = [p for p, size in sizes.items() if size is None]
    random.shuffle(unknown)
    for path in unknown:
        left = end - time.monotonic()
        if left <= 0 or pace.STOP.is_set():
            break
        size = _allocated(path, min(left, seconds / 2))
        if size is not None:
            sizes[path] = size
            try:
                policy.sizes.record(path, size)
            except OSError:
                pass
    policy.sizes.save()

    def total(paths):
        known = [sizes[p] for p in paths if sizes[p] is not None]
        return {"n": len(paths), "bytes": sum(known), "unmeasured": len(paths) - len(known)}

    projects = {}
    for path in dirs:
        projects.setdefault("" if path.parent == root else path.parent.name, []).append(path)
    summary["all_dirs"] = {**total(dirs), "projects": {k: total(v) for k, v in sorted(projects.items())}}
    own = tmp_expire.own(state)
    mine = {os.path.realpath(p) for p in own["rows"]}
    old = [p for p in temps if str(p) not in mine]
    summary["task_tmp"] = {"removed": own["removed"], "freed_bytes": own["freed_bytes"], "old": total(old),
                           "waiting": total([p for p in temps if str(p) in mine]),
                           "confirm": bool(getattr(policy, "tasks_only", False))}


def space_text(summary: dict) -> str:
    """「全部任务目录：66 个共 27.12 GB（default 48 个 25.40 GB、…）；任务临时目录：…」"""
    def usage(v):
        return f"{v['n']} 个共 {v['bytes'] / GB:.2f} GB" + (f"（{v['unmeasured']} 个未测）" if v["unmeasured"] else "")
    text = ""
    if every := summary.get("all_dirs"):
        text = f"全部任务目录：{usage(every)}" + "".join(
            f"；{name or '未分项目'} {usage(v)}" for name, v in every["projects"].items())
    if temps := summary.get("task_tmp"):
        text += (f"\n任务临时目录：累计自动删除 {temps['removed']} 个，释放 {temps['freed_bytes'] / GB:.2f} GB；"
                 f"等成果保存 {usage(temps['waiting'])}；以前留下 {usage(temps['old'])}"
                 + ("，等待确认，未删除" if temps["confirm"] and temps["old"]["n"] else ""))
    return text


def recount_kept(policy) -> None:
    """kept_by_reason / kept_top again, without what the eviction took."""
    summary = finished_summary(policy)
    if "_kept" in summary:
        summary.pop("kept_bytes", None)
        summary.pop("kept_by_reason", None)
        summary.pop("kept_top", None)
        kept_breakdown(policy)


def finished_text(summary: dict) -> str:
    """「已结束任务目录：删除 3 个，释放 12.40 GB；保留 2 个（运行中 1、续接保护 1）」"""
    labels = {**FINISHED_LABELS, "directory_open": cleanup_text.open_label(summary)}
    reasons = "、".join(f"{labels.get(k, k)} {n}" for k, n in
                        sorted(summary.get("kept_reasons", {}).items(), key=lambda kv: -kv[1]))
    unsaved = summary.get("unsalvaged") or []
    return (f"保留期 {summary.get('retention_days', retention.DAYS):g} 天：到期删除 {summary.get('expired', 0)} 个"
            + (f"，其中未保全就删 {len(unsaved)} 个（{'、'.join(unsaved)}）" if unsaved else "") + "\n"
            + f"已结束任务目录：删除 {summary.get('removed', 0)} 个，释放 {summary.get('freed_bytes', 0) / GB:.2f} GB；"
            f"保留 {summary.get('kept', 0)} 个" + (f"（{reasons}）" if reasons else "")
            + (f"；另有 {summary['resume_records']} 个只剩续做记录" if summary.get("resume_records") else "")
            + (f"；留下的疑似凭据文件 {summary['withheld_files']} 个，共 {summary.get('withheld_bytes', 0)} 字节"
               if summary.get("withheld_files") else "")
            + (f"；回收部分克隆大包 {summary['promisor_packs']} 份，释放 {summary.get('promisor_freed_bytes', 0) / 2**20:.0f} MB"
               if summary.get("promisor_packs") else "")
            + (f"\n{space}" if (space := space_text(summary)) else "")
            + (f"\n{strip}" if (strip := strip_text(summary)) else "")
            + (f"\n{kept}" if (kept := kept_text(summary)) else "")
            + "".join(f"\n{n} 个目录：{cleanup_text.KEPT[k]}" for k, n in summary.get("kept_reasons", {}).items()
                      if k in cleanup_text.KEPT and k != "directory_open"))


FINISHED_LABELS = {"cloud_pending": "等待云端归档", "cloud_unverified": "归档核验未通过",
                   "cloud_empty": "归档对象为空", "cloud_full": "磁盘已满", "push_failed": "救援分支未核实",
                   "cloud_extra": "有未核实的文件", "unverifiable": "无法核实远端副本", "not_reached": "下轮接着检查",
                   "not_finished": "运行/排队/租约中", "retention": "结束不足 2 小时", "continuable": "24 小时内可续接",
                   "session_latest": "会话最新", "session_slim_kept": "会话检出保留", "outputs_pending": "产物上传中",
                   "outputs_not_uploaded": "产物未上传", "unknown_recent": "无对应任务且 7 天内有改动",
                   "running": "运行中/被进程占用", "directory_open": cleanup_text.KEPT["directory_open"],
                   "protected": "受保护", "unsafe_path": "路径不安全",
                   "unpushed_kept": "未推送", "push_failed": "推送失败", "no_remote": "无远端", "dirty": "有改动",
                   "unsafe_repo": "检查并保存仓库", "UNSAFE_GIT_CONFIG": "隔离读取仓库", "git_error": "打包保存仓库", "unknown": "无法判断",
                   "rescue_pack": "打包失败", "rescue_upload": "上传失败", "rescue_verify": "读回校验失败",
                   "repo_in_use": "其他任务仍在引用",
                   "salvage_failed": "保全失败待重试", "salvage_deferred": "保全延后，下轮再试",
                   "session_busy": "续单要用", "snapshot_pending": "进度待核对"}


# ------------------------------------------------------------------ promisor packs of a kept finished checkout
# 2026-12-22 (one 2.47 GB promisor pack, 19534 objects). A blob:none checkout that fetched
# history on demand keeps those blobs in its own .git/objects/pack long after the task ended, while the directory
# stays for continuation (会话最新 / 可续接). Only blobs the promisor remote proves it still has (reachable from a
# branch or tag tip ls-remote lists right now) go; commits, trees, HEAD's tree, the index and everything reachable
# from local-only history stay, so status / log / diff / commit work offline and Git fetches the rest again lazily.
PROMISOR_MIN = 200 * 2**20
RECLAIM_CODES = ("session_latest", "continuable")
PACK_SIDES = (".pack", ".idx", ".rev", ".bitmap", ".promisor", ".mtimes")
RECLAIM_STAGE = "ar-promisor-reclaim"


def _git_in(repo: Path, args, data: str) -> str:
    return project_cleanup.git(repo, *args, local_only=True, stdin=data, timeout=600).strip()


def _idx_oids(idx: Path, width: int) -> set:
    """Object names in a version 2 pack index (anything else: ValueError, the pack stays)."""
    data = idx.read_bytes()
    if data[:8] != b"\377tOc\0\0\0\2" or len(data) < 8 + 1024:
        raise ValueError(f"{idx.name}: not a v2 pack index")
    count = int.from_bytes(data[8 + 255 * 4:8 + 1024], "big")
    table = data[8 + 1024:8 + 1024 + count * width]
    if len(table) != count * width:
        raise ValueError(f"{idx.name}: truncated")
    return {table[i:i + width].hex() for i in range(0, len(table), width)}


def promisor_packs(dot: Path) -> list:
    """[(base path without suffix, bytes)] for every pack of this repository marked .promisor (and not .keep)."""
    packs = []
    for marker in sorted((dot / "objects/pack").glob("pack-*.promisor")):
        base = marker.with_suffix("")
        pack, idx = base.with_suffix(".pack"), base.with_suffix(".idx")
        if (marker.is_symlink() or pack.is_symlink() or idx.is_symlink() or not pack.is_file() or not idx.is_file()
                or os.path.lexists(base.with_suffix(".keep"))):
            continue
        packs.append((base, pack.stat().st_size))
    return packs


def reclaim_promisor(policy, path: Path):
    """(packs reclaimed, bytes freed) from path/repo's promisor packs; None: nothing to do (also a
    preview). Keep: the repository is left exactly as it was."""
    repo, dot = path / "repo", path / "repo/.git"
    if policy.dry_run or repo.is_symlink() or dot.is_symlink() or not dot.is_dir() or (path / ".ar-session-slim").exists():
        return None
    packs = promisor_packs(dot)
    if sum(size for _, size in packs) <= PROMISOR_MIN:
        return None
    policy.idle(path)
    policy.check_git(repo)
    for name in ("worktrees", "commondir", "modules", "shallow", "info/grafts", "objects/pack/multi-pack-index",
                 "rebase-apply", "rebase-merge", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG",
                 "gc.pid", RECLAIM_STAGE):
        if os.path.lexists(dot / name):
            raise Keep("unsafe_repo", f"{policy.rel(repo)}: {name}")
    if any(dot.glob("*.lock")) or any(dot.glob("refs/**/*.lock")) or any((dot / "objects/pack").glob("*.lock")):
        raise Keep("running", f"{policy.rel(repo)}: git lock present")
    policy.trusted(repo)

    def git(*args, local_only=True, gc=True):
        return project_cleanup.git(repo, *args, local_only=local_only, gc=gc)

    # The remote by its configuration: a promisor remote with a URL (no lazy-fetch remote: not a partial clone).
    config = dict(line.split("\n", 1) for line in git(
        "config", "--file", ".git/config", "--no-includes", "-z", "--list", gc=False).split("\0") if "\n" in line)
    remotes = [m.group(1) for k, v in config.items() if v.lower() == "true"
               and (m := re.fullmatch(r"remote\.(.+)\.promisor", k)) and config.get(f"remote.{m.group(1)}.url")]
    if len(remotes) != 1 or config.get("extensions.partialclone", remotes[0]) != remotes[0]:
        raise Keep("unsafe_repo", f"{policy.rel(repo)}: no single promisor remote")
    width = 32 if config.get("extensions.objectformat") == "sha256" else 20
    stamp = latest(path, [repo])
    try:
        verified = policy.remotes.get(path)
        url = verified or config[f"remote.{remotes[0]}.url"]
        if not url or url.startswith("-") or "::" in url:
            raise Keep("unsafe_repo", "invalid promisor URL")
        listed = project_cleanup.git("/", "ls-remote", "--heads", "--tags", url, anonymous=not verified)
    except (Keep, OSError, ValueError, subprocess.SubprocessError):
        raise Keep("remote_unreachable", f"{policy.rel(repo)}: promisor remote did not answer") from None
    tips = {line.split("\t", 1)[0] for line in listed.splitlines() if "\t" in line}
    tips = {t for t in tips if re.fullmatch("[0-9a-f]{%d}" % (2 * width), t)}
    present = _git_in(repo, ["cat-file", "--batch-check=%(objectname)"], "\n".join(sorted(tips)) + "\n") \
        if tips else ""
    tips = sorted(tips.intersection(present.split()))
    if not tips:
        raise Keep("remote_unreachable", f"{policy.rel(repo)}: no remote tip present locally")

    def oids(*args):
        return {line[:2 * width] for line in git("rev-list", "--objects", "--missing=allow-any", *args).splitlines()}

    # Refetchable: blobs reachable from a tip the remote lists now. Needed: whatever local state reaches.
    remote_blobs = oids(*tips) - oids("--filter=blob:none", *tips)
    needed = oids("--all", "--reflog", "--indexed-objects", "HEAD", "--not", *tips)
    needed |= oids("--no-walk", "HEAD")
    needed |= {entry.split(" ")[1] for entry in git("ls-files", "-s", "-z", gc=False).split("\0") if entry}
    pack_dir = dot / "objects/pack"
    contents = {base: _idx_oids(base.with_suffix(".idx"), width) for base, _ in packs}
    drop = {o for objs in contents.values() for o in objs} & remote_blobs - needed
    rewrite = [base for base, objs in contents.items() if objs & drop]
    if not rewrite:
        return None
    keep = {o for base in rewrite for o in contents[base]} - drop
    elsewhere = {o for base, objs in contents.items() if base not in rewrite for o in objs}
    keep -= elsewhere
    sizes = dict(packs)
    policy.idle(path)
    if stamp != latest(path, [repo]):
        raise Keep("running", f"{policy.rel(repo)}: changed while checking")
    new = None
    if keep:
        new = pack_dir / ("pack-" + _git_in(repo, ["pack-objects", "-q", str(pack_dir / "pack")],
                                             "\n".join(sorted(keep)) + "\n").split()[-1])
        if new in rewrite or _idx_oids(new.with_suffix(".idx"), width) != keep:
            raise Keep("git_error", f"{policy.rel(repo)}: repacked objects differ")
        new.with_suffix(".promisor").write_text("")   # same standing as the packs they came from
    with pace.steady():      # from here on the repository is being changed
        return _swap_packs(policy, repo, dot, git, rewrite, new, drop, tips, sizes, width)


def _swap_packs(policy, repo, dot, git, rewrite, new, drop, tips, sizes, width):
    stage = dot / RECLAIM_STAGE
    stage.mkdir()
    moved = []
    try:
        for base in rewrite:
            for side in PACK_SIDES:
                src = base.with_suffix(side)
                if os.path.lexists(src):
                    os.rename(src, stage / src.name)
                    moved.append(src)
        # Offline: nothing the checkout needs may be missing now.
        git("rev-parse", "--verify", "HEAD^{tree}", gc=False)
        git("log", "-1", "--format=%H", gc=False)
        git("status", "--porcelain=v1", "-z", "--untracked-files=no")
        git("diff", "--stat", "HEAD")
        missing = git("rev-list", "--objects", "--missing=print", "--all", "--reflog", "--indexed-objects", "HEAD",
                      "--not", *tips)
        if any(line.startswith("?") and line[1:1 + 2 * width] in drop for line in missing.splitlines()):
            raise Keep("git_error", f"{policy.rel(repo)}: a needed object went with the pack")
    except BaseException:
        for src in moved:
            os.rename(stage / src.name, src)
        if new is not None:
            for side in PACK_SIDES:
                new.with_suffix(side).unlink(missing_ok=True)
        shutil.rmtree(stage, ignore_errors=True)
        raise
    shutil.rmtree(stage)
    freed = sum(sizes[b] for b in rewrite) - (new.with_suffix(".pack").stat().st_size if new else 0)
    return len(rewrite), max(0, freed)


def dedupe_packs(policy, path):
    from worker import pack_dedupe, prep
    for name in ("repo", "sampleproject"):
        try:
            done = policy.attempt(pack_dedupe.reclaim, policy, path / name)
        except prep.PrepError:
            return False
        if done is False:
            return False
        if done:

            summary = finished_summary(policy)
            summary["promisor_packs"] = summary.get("promisor_packs", 0) + done[0]
            summary["promisor_freed_bytes"] = summary.get("promisor_freed_bytes", 0) + done[1]
            policy.reasons["duplicate_packs"] += done[0]
            policy.log(f"dedupe: {path.name}/{name} reclaimed {done[0]} packs, {done[1]} bytes")
    return True


def reclaim_kept(policy, path: Path, code: str) -> None:
    """an earlier change for a finished task directory cleanup_finished keeps for continuation; counted into the receipt."""
    if path.name in policy.busy:
        return
    if code in (*RECLAIM_CODES, "retention") and not dedupe_packs(policy, path):
        return
    if code not in RECLAIM_CODES:
        return
    if policy.memory.known("reclaim", path):
        return
    before, policy.why, seen = dict(policy.reasons), None, policy.memory.look(path, None)
    done = policy.attempt(reclaim_promisor, policy, path)
    if not done:
        policy.memory.add("reclaim", path, None, seen, next(
            (k for k, n in policy.reasons.items() if n > before.get(k, 0)), "nothing"), policy.why)
    if done:
        summary = finished_summary(policy)
        summary["promisor_packs"] = summary.get("promisor_packs", 0) + done[0]
        summary["promisor_freed_bytes"] = summary.get("promisor_freed_bytes", 0) + done[1]
        policy.reasons["promisor_reclaimed"] += 1


# ------------------------------------------------------------------ code copies of finished, kept task directories
# 2026-12-22 (示例工位: 4.4 GB free, 69 finished directories all kept, 63 as 会话最新, the sweep freed nothing). A directory
# kept only so its session can go on does not need its checkout once every commit is on the remote: below the cleanup
# target the worker removes repo/ and leaves .ar-resume.json (task, branch, commit) and everything else in place; a
# later turn in the same directory checks the branch out again at that commit (Worker.run_task). Oldest first, and
# only until the target is met. Finished under 2 hours: only below the 2 GB alert line.
STRIP_CODES = ("session_latest", "continuable")
STRIP_ALERT = 2 * GB
RESUME_FILE = ".ar-resume.json"
STRIP_PREFIX = ".ar-strip-"
STRIP_LABELS = {"strip_deferred": "核对超时，下轮再试", "dirty": "有未提交改动", "unpushed_kept": "未推送提交", "unverifiable": "核对不了",
                "running": "运行中/被进程占用", "protected": "受保护", "unsafe_path": "路径不安全"}


PROTECT_FLAGS = {".keep", ".protect", ".no-cleanup", ".ar-keep", ".ar-protect", ".ar-no-cleanup"}   # session_slim's


def task_state_dir(worker, policy) -> Path:
    """Use the actual worker registry even outside a foreground cleanup round."""
    return Path(getattr(worker, "state_dir", None) or policy.sizes.storage.parent)


def strip_guard(policy, path: Path, inner: Path = None) -> None:
    """Keep("protected") when the task directory carries a keep flag, or anything under inner (default: the whole
    directory) matches the configured protection patterns (AGENT_RUNTIME_CLEAN_PROTECT)."""
    for flag in PROTECT_FLAGS:
        if os.path.lexists(path / flag) or os.path.lexists(path / "repo" / flag):
            raise Keep("protected", f"{path.name}/{flag}")
    inner = inner or path
    if not getattr(policy, "patterns", None) or inner.is_symlink():
        return
    for parent, dirs, files in pace.walk(inner, followlinks=False):
        for name in dirs + files:
            if policy.protected(Path(parent, name)):
                raise Keep("protected", f"{policy.rel(Path(parent, name))}: AGENT_RUNTIME_CLEAN_PROTECT")


def strip_due(code: str, facts, free: int, total: int) -> bool:
    """Whether a kept finished directory's checkout may go now: only below the cleanup target (finished under 2
    hours: below the 2 GB alert line). From the retention period on the whole directory goes (expire_task)."""
    age = (facts or {}).get("finished_age_s")
    if type(age) is not int:
        return False
    if free >= disk_goal.target(total):
        return False
    return code in STRIP_CODES or (code == "retention" and free < STRIP_ALERT)


def disk_room(path: Path) -> tuple[int, int]:
    """(free, total) bytes of the volume holding path."""
    usage = shutil.disk_usage(path)
    return usage.free, usage.total


def resume_marker(workdir: Path, branch: str):
    """The commit a stripped directory's checkout was at, when it is this directory's own branch (else None)."""
    import json
    try:
        marker = workdir / RESUME_FILE
        if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 4096:
            return None
        data = json.loads(marker.read_text())
        if (isinstance(data, dict) and data.get("version") == 1 and data.get("branch") == branch
                and data.get("task_id") == task_id_of(workdir.name)
                and isinstance(data.get("commit"), str) and re.fullmatch("[0-9a-f]{40}", data["commit"])):
            return data["commit"]
    except (OSError, ValueError):
        pass
    return None


STRIP_SECONDS = float(os.getenv("AGENT_RUNTIME_CLEAN_STRIP_SECONDS") or 30)   # one directory, without the listing


def remote_heads(policy, slug: str) -> set:
    """_remote_heads, asked once a round for each repository (also when it did not answer)."""
    known = policy.remote_heads
    if slug not in known:
        started = time.monotonic()
        try:
            with pace.step("remote"):
                known[slug] = _remote_heads(slug)
        except Keep as exc:
            known[slug] = exc
        policy.log(f"strip: remote of {slug or '?'}: " + (known[slug].detail if isinstance(known[slug], Keep) else
                   f"{len(known[slug])} commits") + f", {time.monotonic() - started:.1f}s")
    if isinstance(known[slug], Keep):
        raise Keep(known[slug].code, known[slug].detail)
    return known[slug]


class RemoteHeads(set):
    """Retain the ref names too so rescue can reuse the discovery request for this exact URL."""
    def __init__(self, url, refs):
        super().__init__(refs.values())
        self.url, self.refs = url, refs


def _remote_heads(slug: str) -> set:
    """Commit ids of every branch and tag on the task's remote, as the worker knows the remote (never the
    checkout's own config). Unreachable: Keep("unverifiable")."""
    import tempfile
    from contextlib import nullcontext
    from worker import prep
    from common import config
    try:
        urls = prep.clone_urls(slug, config.get("AGENT_RUNTIME_GIT_BASE") or "")
    except Exception:
        raise Keep("unverifiable", "repository unknown") from None
    try:
        from worker import git_safe
        neutral_dir = nullcontext("/") if git_safe.PREVIEW.get() else tempfile.TemporaryDirectory(prefix="ar-strip-")
    except OSError:   # a full disk: any directory outside a repository will do, nothing is written there
        neutral_dir = nullcontext("/")
    with neutral_dir as neutral:
        for url in urls:
            try:
                out = salvage_mod.run(neutral, "ls-remote", "--heads", "--tags", url, network="remote",
                                      env={"GIT_CEILING_DIRECTORIES": str(Path(neutral).parent)})
            except salvage_mod.GitError:
                continue
            return RemoteHeads(url, {line[41:]: line[:40] for line in out.splitlines()
                                     if re.fullmatch(r"[0-9a-f]{40}\t\S+", line)})
    raise Keep("unverifiable", "remote did not answer")


def strip_check(policy, path: Path, facts) -> str:
    """HEAD of path/repo when its checkout may go: clean, and every local branch, tag and HEAD on the remote
    (Keep with the reason otherwise: dirty / unpushed_kept / unverifiable / running / ...)."""
    repo, dot = path / "repo", path / "repo/.git"
    ends = time.monotonic() + STRIP_SECONDS

    def left():
        if ends <= time.monotonic():
            raise Keep("strip_deferred", f"not checked within {STRIP_SECONDS:g}s")
        return min(60, ends - time.monotonic())
    policy.idle(path)
    if repo.is_symlink() or dot.is_symlink() or not dot.is_dir() or not repo.is_dir():
        raise Keep("unverifiable", "no plain checkout")
    strip_guard(policy, path, repo)
    for name in ("worktrees", "commondir", "modules", "info/grafts"):   # a shallow checkout is the usual case
        if os.path.lexists(dot / name):
            raise Keep("unverifiable", name)
    if os.path.lexists(repo / ".gitmodules") or any(p != dot for p in pace.nested_git(repo)):
        raise Keep("unverifiable", "nested repository")
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "BISECT_LOG",
                 "refs/stash", "index.lock"):
        if os.path.lexists(dot / name):
            raise Keep("dirty", name)
    try:
        policy.trusted(repo)
    except Keep:
        raise Keep("unverifiable", "repository config") from None

    def git(*args, allow=(0,), stdin=None):
        try:
            return project_cleanup.git(repo, *args, local_only=True, allow=allow, timeout=left(), stdin=stdin)
        except subprocess.TimeoutExpired:
            raise Keep("strip_deferred", f"git {args[0]}: not checked within {STRIP_SECONDS:g}s") from None

    for entry in git("ls-files", "-v", "-z").split("\0"):
        if entry and (entry[0].islower() or (entry[0] == "S" and os.path.lexists(repo / entry[2:]))):
            raise Keep("dirty", "hidden change")
    # A pushed HEAD cannot vouch for ignored files. This legacy step cannot backfill them.
    from worker import cloud_rescue, task_preserve
    for entry in git("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored").split("\0"):
        if entry and not entry.startswith("!! "):
            raise Keep("dirty", "uncommitted or untracked files")
        if entry:
            rel = Path(entry[3:])
            if any(REAL.search(part) or SECRET.search(part) for part in rel.parts):
                raise Keep("dirty", "仓库含未隔离的疑似凭据")
            if task_preserve.business_data(rel) or cloud_rescue.source_path(rel):
                raise Keep("dirty", "仓库含未核实的代码、数据或成果")
    head = git("rev-parse", "--verify", "HEAD")
    if not re.fullmatch("[0-9a-f]{40}", head):
        raise Keep("unverifiable", "HEAD")
    receipt = (facts or {}).get("receipt")
    if not receipt or receipt != head:
        raise Keep("unverifiable", "no push receipt for HEAD")
    if not git("symbolic-ref", "-q", "HEAD", allow=(0, 1)).startswith("refs/heads/"):
        raise Keep("unverifiable", "detached HEAD")
    started = time.monotonic()
    tips = remote_heads(policy, facts.get("repo") or "")
    ends += time.monotonic() - started      # the listing is the round's, not this directory's
    # One process for all of them (2026-12-23, 示例工位: one rev-parse for each of 3900 branches, in every directory).
    # --missing=print: a partial clone must not start a fetch for every commit it does not have.
    if git("rev-list", "-1", "--missing=print", "--ignore-missing", "HEAD", "--branches", "--tags", "--stdin",
           stdin="".join(f"^{t}\n" for t in sorted(tips))):
        raise Keep("unpushed_kept", "commits not on the remote")
    return head


def strip_checkout(policy, path: Path, facts, head: str, stamp: int) -> None:
    """Leave the resume record, then take repo/ out of the directory and delete it."""
    import secrets
    branch = project_cleanup.git(path / "repo", "symbolic-ref", "--short", "HEAD", local_only=True)
    policy.idle(path)
    if stamp != latest(path, [path / "repo"]) or path.name in policy.busy:
        raise Keep("running", "changed while checking")
    written = write_marker(path, branch, head, facts.get("repo"))
    hold = path / (STRIP_PREFIX + secrets.token_hex(8))
    os.rename(path / "repo", hold)
    try:
        with cleanup_audit.removal(path / "repo", "checkout"):
            _force_rmtree(hold)
    finally:
        if not written:   # the disk was full before; the checkout's room is there now
            write_marker(path, branch, head, facts.get("repo"))


def write_marker(path: Path, branch: str, head: str, repo, task: str = None) -> bool:
    """The resume record of a released checkout. False: not written (a full disk never stops the release)."""
    record = {"version": 1, "task_id": task or task_id_of(path.name), "branch": branch, "commit": head,
              "repo": repo, "stripped_at": int(time.time())}
    tmp = path / (RESUME_FILE + ".tmp")
    try:
        tmp.write_text(json.dumps(record, ensure_ascii=False))
        os.replace(tmp, path / RESUME_FILE)
        return True
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def strip_stays(policy, summary, path, size, code, detail, error=None) -> None:
    """A checkout that stays, into the summary and the notes."""
    kept = summary.setdefault("checkout_kept", [])
    if len(kept) < 50:
        kept.append({"task": path.name, "bytes": size, "reason": code})
    reasons = summary.setdefault("checkout_kept_reasons", {})
    reasons[code] = reasons.get(code, 0) + 1
    policy.note("checkout_kept", f"{path.name}: {error or f'{code} ({detail})'}")


def strip_kept(policy, entries, room=None) -> None:
    """an earlier change. entries: [(path, facts, idle seconds, verdict code)] of finished task directories kept by
    cleanup_finished (none the server offers a session slim proof for: session slim governs those). Oldest first;
    stops once free space reaches the cleanup target. A continuation checks the branch out again from the resume
    record (.ar-resume.json); no server state is written."""
    room = room or (lambda: disk_room(policy.work))
    summary = finished_summary(policy)
    kept_now = summary.setdefault("_kept", getattr(policy, "kept_codes", {}))
    for path, facts, idle_s, code in sorted(entries, key=lambda e: -e[2]):
        free, total = room()
        if not strip_due(code, facts, free, total):
            continue
        for leftover in path.glob(STRIP_PREFIX + "*"):   # an earlier strip cut short
            if leftover.is_dir() and not leftover.is_symlink():
                try:
                    _force_rmtree(leftover)
                except OSError:   # noted by _force_rmtree
                    continue
        if not (path / "repo").is_dir():
            continue
        told = [(facts or {}).get("receipt"), (facts or {}).get("repo")]
        row = policy.memory.known("strip", path, told)
        if row:          # found within hours, and neither the directory nor the task's record has changed since
            kept_now[str(path)] = row["reason"]
            strip_stays(policy, summary, path, policy.sizes.get(path / "repo"), row["reason"], row["detail"])
            continue
        started = time.monotonic()
        seen = policy.memory.look(path, told)
        pace.checkpoint(path.name)
        size = policy.sizes.get(path / "repo")

        def done(what):
            spent = time.monotonic() - started
            summary["checkout_checked"] = summary.get("checkout_checked", 0) + 1
            summary["checkout_ms"] = summary.get("checkout_ms", 0) + int(spent * 1000)
            policy.log(f"strip: {path.name}: {what}, {spent:.1f}s")
        try:
            if path.name in policy.busy or path.name != task_id_of(path.name):
                raise Keep("running" if path.name in policy.busy else "unverifiable", path.name)
            stamp = latest(path, [path / "repo"])
            head = strip_check(policy, path, facts)
            if not policy.dry_run:
                with count_removed() as freed:
                    strip_checkout(policy, path, facts, head, stamp)
                    size = freed()
        except Keep as exc:
            code = exc.code if exc.code in STRIP_LABELS else "unverifiable"
            kept_now[str(path)] = code
            strip_stays(policy, summary, path, size, code, exc.detail)
            policy.memory.add("strip", path, told, seen, code, exc.detail, size=size)
            done(f"kept ({code}: {exc.detail})")
            continue
        except (OSError, ValueError, salvage_mod.GitError) as exc:
            kept_now[str(path)] = "unverifiable"
            strip_stays(policy, summary, path, size, "unverifiable", None, type(exc).__name__)
            done(f"kept (unverifiable: {type(exc).__name__})")
            continue
        summary["checkout_removed"] = summary.get("checkout_removed", 0) + 1
        summary["checkout_freed_bytes"] = summary.get("checkout_freed_bytes", 0) + (size or 0)
        policy.reasons["checkout_stripped"] += 1
        done(f"checkout removed, {(size or 0) / 2**20:.0f} MiB")
        if not policy.dry_run:
            kept_now[str(path)] = "checkout_stripped"


def strip_text(summary: dict) -> str:
    """「代码副本：删除 3 份，释放 820 MB；保留 2 份（有未提交改动 1、未推送提交 1）：t_…（120 MB，未推送提交）」"""
    kept = summary.get("checkout_kept") or []
    if not summary.get("checkout_removed") and not kept:
        return ""
    reasons = "、".join(f"{STRIP_LABELS.get(k, k)} {n}" for k, n in
                        sorted(summary.get("checkout_kept_reasons", {}).items(), key=lambda kv: -kv[1]))
    count = sum(summary.get("checkout_kept_reasons", {}).values())
    def label(row):
        return "未测" if row.get("bytes") is None else f"{row['bytes'] / 2**20:.0f} MB"
    rows = "；".join(f"{r['task']}（{label(r)}，{STRIP_LABELS.get(r['reason'], r['reason'])}）"
                    for r in kept)
    return (f"代码副本：删除 {summary.get('checkout_removed', 0)} 份，释放 "
            f"{summary.get('checkout_freed_bytes', 0) / 2**20:.0f} MB；保留 {count} 份"
            + (f"（{reasons}）" if reasons else "") + (f"：{rows}" if rows else ""))


# ------------------------------------------------------------------ why kept task directories still take space
# 2026-12-22: the receipt sums the kept task directories by the reason they stay and names the 5 largest.
KEPT_LABELS = {**FINISHED_LABELS, **STRIP_LABELS, "unpushed_kept": "未推送", "running": "运行中",
               "not_finished": "运行/排队中", "checkout_stripped": "代码副本已释放（留续做记录）",
               "salvage_failed": "保全失败待重试", "not_reached": "本轮没轮到", "unknown_task": "无对应任务",
               "delete_failed": "删除时出错",
               **{"salvage_failed:" + k: "保全失败：" + v for k, v in (
                   ("no_remote", "没有可推的远端"), ("protected", "疑似凭据"), ("dirty", "改动推不上去"),
                   ("push_failed", "推送失败"), ("git_error", "git 出错"), ("unsafe_repo", "仓库不安全"),
                   ("UNSAFE_GIT_CONFIG", "Git 配置不可信"),
                   ("unpushed_kept", "未推送"), ("locked", "被锁"), ("unknown", "无法判断"),
                   ("objects_missing", "本机缺对象"), ("upload_failed", "改动包没传上去"),
                   ("bundle_too_large", "未推送改动超过 200 MiB"))}}


def kept_breakdown(policy) -> None:
    """Only completed measurements count. Unknown rows have no numeric size, even on a cold start."""
    summary = finished_summary(policy)
    kept = summary.pop("_kept", None) or {}
    policy.kept_codes = dict(kept)
    for key in ("kept_bytes", "kept_by_reason", "kept_top", "unmeasured"):
        summary.pop(key, None)
    summary["kept_details"] = kept_details(policy, kept)
    if not kept:
        return
    by, rows, unknown = {}, [], []
    for p, code in kept.items():
        size = policy.sizes.get(Path(p))
        entry = by.setdefault(code, {"n": 0})
        entry["n"] += 1
        if size is None:
            entry["unmeasured"] = entry.get("unmeasured", 0) + 1
            unknown.append(Path(p).name)
        else:
            entry["bytes"] = entry.get("bytes", 0) + size
            rows.append({"task": Path(p).name, "bytes": size, "reason": code})
    summary["kept_by_reason"] = by
    if rows:
        summary["kept_bytes"] = sum(r["bytes"] for r in rows)
    if unknown:
        summary["unmeasured"] = unknown
    summary["kept_top"] = sorted(rows, key=lambda r: -r["bytes"])[:5]


def kept_details(policy, kept) -> list:
    """Why each directory stays and what happens to it next, also of those this round did not
    finish or did not get to. The ones it spent time on first, then the biggest."""
    from common.cleanup_text import KEPT, NEXT
    rows = []
    late = {str(policy.work / p): "not_reached" for p, step in policy.missed.items() if step in ("delete", "rescue")}
    for p, code in {**late, **kept}.items():
        size, hold = policy.sizes.get(Path(p)), getattr(policy, "holds", {}).get(p) or {}
        why = hold.get("why") if hold.get("code") == code else None
        program = policy.open_programs.get(Path(p)) if code == "directory_open" else None
        rows.append({"task": Path(p).name, "reason": code,
                     **({"program": program} if program else {}),
                     "why": (why or KEPT_LABELS.get(code) or KEPT.get(code) or code)[:160],
                     "next": NEXT.get(code, NEXT["unknown"])[:160],
                     **({} if size is None else {"bytes": size}),
                     **({"seconds": hold["seconds"]} if "seconds" in hold else {})})
    # What was looked at and stopped first: it must not fall off the end because its size is not known yet.
    return sorted(rows, key=lambda r: ("seconds" not in r, -r.get("bytes", 0)))[:60]


def hold(policy, path: Path, code: str, why: str = None, seconds: float = None) -> None:
    """What was found out about one directory, for kept_details."""
    policy.__dict__.setdefault("holds", {})[str(path)] = {
        "code": code, **({"why": why} if why else {}), **({} if seconds is None else {"seconds": round(seconds, 1)})}


def kept_text(summary: dict) -> str:
    by = summary.get("kept_by_reason") or {}
    if not by:
        return ""
    def display(v):
        known = f"共 {v['bytes'] / GB:.2f} GB" if "bytes" in v else ""
        return known + (f"（{v['unmeasured']} 个未测）" if v.get("unmeasured") else "")
    labels = {**KEPT_LABELS, "directory_open": cleanup_text.open_label(summary)}
    parts = "、".join(f"{labels.get(k, k)} {v['n']} 个{display(v)}"
                     for k, v in sorted(by.items(), key=lambda kv: -kv[1].get("bytes", 0)))
    top = "、".join(f"{r['task']}（{r['bytes'] / GB:.2f} GB，{labels.get(r['reason'], r['reason'])}）"
                   for r in summary.get("kept_top") or [])
    total = f"已测 {summary['kept_bytes'] / GB:.2f} GB" if "kept_bytes" in summary else "未测"
    return ("保留占用：" + parts + f"；合计 {sum(v['n'] for v in by.values())} 个 {total}"
            + (f"；最大：{top}" if top else ""))


# ------------------------------------------------------------------ finished task directories after the retention period
# 2026-12-22 (维护者): the ordering side keeps every record; a work machine is not an archive. retention.DAYS (3) after
# a task ended its whole directory goes - checkout, attachments, outputs, everything - whatever the disk and whatever
# kept it so far (会话最新, 可续接, outputs). Before it goes, what only this machine has is saved: commits past the
# worker's push receipt are pushed to the task's own branch, anything else (uncommitted work, other local commits)
# to ar/<task>-rescue (salvage). A failed salvage stays for retry at any age. A continuation later checks the
# branch out again at its commit (Worker.run_task) and, its agent session gone, starts a new one with a summary.
UNSAVED_CODES = ("push_failed", "no_remote", "git_error", "dirty", "unpushed_kept", "unsafe_repo", "UNSAFE_GIT_CONFIG", "unknown",
                 "objects_missing", "upload_failed", "bundle_too_large")
# the check before a rescue push met something it will not push or read past: a credential-like file, a
# stale lock. Not saved either (keep flags and AGENT_RUNTIME_CLEAN_PROTECT were looked at before and still hold).
UNREADABLE_CODES = ("protected", "locked")


def expire_due(facts) -> bool:
    age = (facts or {}).get("finished_age_s")
    return ((facts or {}).get("status") in TERMINAL and type(age) is int and age >= retention.SECONDS
            and not facts.get("session_busy"))


def expire_task(policy, root: Path, path: Path, facts, remote=None, push_own=None) -> str:
    """an earlier change -> "salvaged" once the directory is released. Keep otherwise (salvage_failed: next sweep).
    Never: a directory a running task uses, a process has open, a keep flag or AGENT_RUNTIME_CLEAN_PROTECT holds."""
    if policy.dry_run:
        return _expire_task(policy, root, path, facts, remote, push_own)
    with pace.deleting(path):
        return _expire_task(policy, root, path, facts, remote, push_own)


def _expire_task(policy, root: Path, path: Path, facts, remote=None, push_own=None) -> str:
    if (facts or {}).get("session_busy"):
        raise Keep("session_busy")
    if facts and "status" in facts and facts["status"] not in TERMINAL:
        raise Keep("not_finished")
    if path.is_symlink() or not path.is_dir() or not inside(root, path):
        raise Keep("unsafe_path", f"{path.name}: not a directory inside the work root")
    if path.name in policy.busy:
        raise Keep("running", f"{path.name}: in use by a running task")
    policy.check(path)
    strip_guard(policy, path)
    policy.idle(path)
    repo = path / "repo"
    managed = repo if (not repo.is_symlink() and (repo / ".git").is_dir() and not (repo / ".git").is_symlink()) \
        else None
    from worker import evict
    # The ordinary worker has already detached undelivered files. Nested repositories must remain
    # visible to salvage until publication succeeds. Even legacy callers may never discard local outputs.
    missing = not evict.outputs_uploaded(path, facts or {})
    if missing and (not (facts or {}).get("save_outputs_first")
                    and ((facts or {}).get("finished_age_s") or 0) < retention.FORCE_DAYS * 86400):
        raise Keep("outputs_not_uploaded", "本机产物尚未确认上传")
    stay = () if (repo / ".git").is_symlink() else withhold(policy, path).stay

    def release(target):
        from worker import task_preserve
        policy.idle(target)
        task_preserve.guard_legacy(target)
        if missing:
            from worker import kept_outputs
            if any(p.is_relative_to(target / "outputs") for p in stay):
                raise Keep("protected", "产物含需留在原处的疑似凭据")
            if not kept_outputs.stage(policy, target, {"session_busy": False, **facts}, saved=True):
                raise Keep("outputs_not_uploaded", "产物尚未安全移出")
        elif not evict.outputs_uploaded(target, facts or {}):
            raise Keep("outputs_not_uploaded", "产物在清理期间发生变化")
        evict.release(target, stay=stay)

    try:
        # Proven saved without writing or asking anyone: goes as it is, on a full disk too.
        repos, odd = evict.repositories(path)
        if (not policy.dry_run and not odd and (not os.path.lexists(path / ".git") or dead_worktree(path / ".git"))
                and evict.settled(policy, path, repos, (facts or {}).get("receipt"))):
            release(path)
            policy.removed += 1
            return "salvaged"
        saving(policy, path, repos)
        with salvage_mod.budget():
            if managed is not None and push_own is not None and not policy.dry_run:
                push_first(push_own, managed, (facts or {}).get("receipt"))   # what it could not push, salvage rescues

            # Leave existing outputs in place until every checkout is saved. With no outputs,
            # keep the default remover's protection against a late outputs/ appearing.
            outputs, remover = path / "outputs", None
            if not policy.dry_run and outputs.is_dir() and not outputs.is_symlink():
                remover = release
            if _salvage(policy, root, path, (facts or {}).get("receipt"), remote, managed, remover=remover):
                return "salvaged"
        raise Keep("unknown", f"{path.name}: not removed")
    except (Keep, salvage_mod.GitError, OSError) as exc:
        kept = None if policy.dry_run else not_saved(policy, path, exc)
        if kept is None:
            raise
        raise kept from None


def expired(policy, path: Path, outcome: str, size: int) -> None:
    """Count an expired directory into the summary (and out of the kept ones, if an earlier pass kept it)."""
    summary = finished_summary(policy)
    _uncount(summary, path)
    policy.missed.pop(policy.rel(path), None)
    withheld_only(policy, path)
    summary["removed"] += 1
    summary["freed_bytes"] += size
    summary["expired"] = summary.get("expired", 0) + 1
    if outcome == "unsalvaged":
        names = summary.setdefault("unsalvaged", [])
        if len(names) < 50:
            names.append(path.name)
    policy.reasons["expired_" + outcome] += 1


# ------------------------------------------------------------------ ~/agent-runtime-backups holds one snapshot
# 2026-12-22 (维护者: a work machine keeps no backups; the hub's database is kept as its newest snapshot only). In each
# project pull directory the newest snapshot, the pull's state / ownership files, its temporaries (cloudctl pull
# recovers those itself) and, while archiving is enrolled, older snapshots and .archive-pending (the archive deletes
# them after its verified upload) stay; at the top the archive marker and its state. Everything else (an upgrade's
# leftover copy, a directory put there by hand, an older snapshot of an unenrolled pull) goes once nothing changed in
# it for 24 hours and no process has it open. A pull running now holds its directory lock: that directory is skipped.
BACKUPS = "agent-runtime-backups"
BACKUP_KEEP_S = 24 * 3600
BACKUP_SNAP = re.compile(r"[0-9]{8}T[0-9]{6}Z\.sqlite3")
BACKUP_TOP_KEEP = {".archive-worker", ".archive-worker.state"}
BACKUP_PULL_KEEP = {".daily-pull.json", ".daily-owned.json"}
BACKUP_PULL_TEMP = re.compile(r"\.pull-(?:v2-[0-9a-f]{32}|[a-z0-9_]{8})")


def _backup_newest(path: Path, deadline: float) -> float:
    """Newest mtime in a tree under ~/agent-runtime-backups (old code copies with .git included); symlinks are
    not followed, other file systems and an unfinished walk count as new."""
    top = path.lstat()
    newest, pending = top.st_mtime, [path] if stat.S_ISDIR(top.st_mode) else []
    while pending:
        with pace.scandir(pending.pop()) as entries:
            for entry in entries:
                if time.monotonic() >= deadline:
                    return float("inf")
                st = entry.stat(follow_symlinks=False)
                newest = max(newest, st.st_mtime)
                if stat.S_ISDIR(st.st_mode):
                    if st.st_dev != top.st_dev:
                        return float("inf")
                    pending.append(entry.path)
    return newest


def _backup_idle(path: Path, cutoff: float) -> bool:
    from worker.clean_policy import opened
    try:
        if _backup_newest(path, time.monotonic() + 60) >= cutoff:
            return False
        return not opened(path)
    except Exception:   # the process list cannot be read: keep
        return False


def _pull_dir(path: Path) -> bool:
    try:
        return any(BACKUP_SNAP.fullmatch(p.name) or p.name in BACKUP_PULL_KEEP or p.name == ".archive-pending"
                   for p in path.iterdir())
    except OSError:
        return False


def backups(home: Path, policy=None, now: float = None) -> dict:
    """an earlier change -> {"name": "备份目录", "removed": n, "freed_bytes": b} (removed 0: nothing went)."""
    import fcntl
    row = {"name": "备份目录", "removed": 0, "freed_bytes": 0}
    base = home / BACKUPS
    try:
        info = base.lstat()
    except FileNotFoundError:
        return row
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or base.resolve() != base:
        return row
    cutoff = (now or time.time()) - BACKUP_KEEP_S
    enrolled = (base / ".archive-worker").is_file() and not (base / ".archive-worker").is_symlink()

    def drop(path: Path):
        if policy is not None and (policy.protected(path) or policy.dry_run):
            return
        if not _backup_idle(path, cutoff):
            return
        size = dir_bytes(path) if path.is_dir() and not path.is_symlink() else path.lstat().st_blocks * 512
        if path.is_dir() and not path.is_symlink():
            _force_rmtree(path)
        else:
            cleanup_audit.unlink(path, "expired")
        row["removed"] += 1
        row["freed_bytes"] += size

    for entry in sorted(base.iterdir()):
        try:
            st = entry.lstat()
            if entry.name in BACKUP_TOP_KEEP or entry.name.endswith(".lock") or st.st_uid != os.geteuid():
                continue
            if stat.S_ISDIR(st.st_mode) and _pull_dir(entry):
                fd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)   # the same lock cloudctl pull holds
                except BlockingIOError:
                    os.close(fd)
                    continue
                try:
                    snaps = sorted(p for p in entry.iterdir() if BACKUP_SNAP.fullmatch(p.name))
                    newest = snaps[-1] if snaps else None
                    for child in sorted(entry.iterdir()):
                        if (child == newest or child.name in BACKUP_PULL_KEEP or child.name.endswith(".lock")
                                or BACKUP_PULL_TEMP.fullmatch(child.name)
                                or (enrolled and (child.name == ".archive-pending" or child in snaps))
                                or child.lstat().st_uid != os.geteuid()):
                            continue
                        if BACKUP_SNAP.fullmatch(child.name) and any(
                                os.path.lexists(str(child) + s) for s in ("-wal", "-shm", "-journal")):
                            continue
                        if child.name.endswith(("-wal", "-shm", "-journal")) and Path(
                                str(child).rsplit("-", 1)[0]).exists():
                            continue
                        drop(child)
                finally:
                    os.close(fd)
                continue
            drop(entry)
        except OSError:
            continue
    if policy is not None and row["removed"]:
        policy.reasons["backup"] += row["removed"]
    return row


# ------------------------------------------------------------------ one cache per repository and access scope
# 2026-12-22 (示例工位: one repository cached three times, 7.9 GB, as sampleproject / sampleproject / github.com/...). prep names a cache by
# its normalized key now; a cache of the same source under another name that no checkout borrows and no process has
# open goes at the next sweep, without the 14-day wait. If the normalized cache does not exist yet, the most recently
# used old one is renamed into place instead. Caches of other access scopes (<name>.<scope>.git) are compared only
# with the same scope; sparse-checkout caches and .isolated caches are separate by design and never touched.
MIRROR_NAME = re.compile(r"(.+-[0-9a-f]{8})(?:\.([0-9a-f]{64}))?\.git")


def dedupe_mirrors(root: Path, policy=None) -> dict:
    """an earlier change -> {"name": "重复镜像", "removed": n, "freed_bytes": b, "adopted": n}."""
    from worker import prep
    from worker.clean_policy import opened
    row = {"name": "重复镜像", "removed": 0, "freed_bytes": 0}
    base = root / prep.MIRRORS
    if not (inside(root, base) and base.is_dir()) or base.is_symlink():
        return row
    groups = {}
    for mirror in sorted(base.iterdir()):
        match = MIRROR_NAME.fullmatch(mirror.name)
        if (not match or mirror.name.endswith(".isolated.git") or mirror.is_symlink() or not mirror.is_dir()
                or not inside(root, mirror)):
            continue
        try:
            if not prep._bare_cache(mirror):
                continue
            origin = prep._origin(mirror)
            if not origin:
                continue
            sparse = {prep._primary(root, "default:sparse:" + o, "") for o in (origin, origin + ".git")}
            plain = base / (match[1] + ".git")
            if plain in sparse:
                continue
            canonical = prep._primary(root, origin, "")
            if match[2]:
                canonical = prep._scope_path(canonical, match[2])
            if mirror != canonical:
                groups.setdefault(canonical, []).append(mirror)
        except (OSError, prep.PrepError):
            continue
    used = mirror_users(root) if groups else set()
    for canonical, dups in groups.items():
        for mirror in sorted(dups, key=mirror_used_at, reverse=True):
            try:
                objects = mirror / "objects"
                if os.path.normpath(objects) in used or str(objects.resolve()) in used:
                    if policy is not None:
                        policy.note("retention", f"{policy.rel(mirror)}: duplicate cache still borrowed")
                    continue
                if (any(mirror.glob("*.lock")) or (mirror / "gc.pid").exists()
                        or (policy is not None and (policy.dry_run or policy.protected(mirror)))):
                    continue
                lock = prep._lock(mirror)
                if not lock.acquire(blocking=False):
                    continue
                try:
                    with prep.mirror_file_lock(mirror):
                        if opened(mirror) or str(objects.resolve()) in mirror_users(root):
                            continue
                        if not os.path.lexists(canonical):
                            if prep._lock(canonical).acquire(blocking=False):
                                try:
                                    if not os.path.lexists(canonical):
                                        os.rename(mirror, canonical)
                                        prep.mark_used(canonical)
                                        row["adopted"] = row.get("adopted", 0) + 1
                                        continue
                                finally:
                                    prep._lock(canonical).release()
                            continue
                        size = dir_bytes(mirror)
                        _force_rmtree(mirror)
                        row["removed"] += 1
                        row["freed_bytes"] += size
                except BlockingIOError:
                    continue
                finally:
                    lock.release()
            except pace.TimeUp:
                raise
            except Exception as exc:   # one cache that cannot be checked stays; the others go on
                if policy is not None and not isinstance(exc, (Keep, *ERRORS)):
                    policy.fail("dedupe_mirrors", exc)
                continue
    if policy is not None and row["removed"]:
        policy.removed += row["removed"]
        policy.reasons["mirror"] += row["removed"]
    return row
