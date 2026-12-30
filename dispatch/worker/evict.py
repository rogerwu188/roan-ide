"""an earlier change (2026-12-23, 示例工位: 105 MiB free, 35 GiB of task directories none of which was 3 days old yet): the retention
period is the longest a finished task directory stays, not a promise that it does. While the work disk is below the
cleanup target after the ordinary steps, finished directories go oldest first until the target is met or only running
tasks are left; then repository caches, then other repositories in the home folder that a clone brings back.

What never goes: a directory a running task uses, one a queued or running continuation is about to use, one any
process has open, a keep flag or AGENT_RUNTIME_CLEAN_PROTECT, results the server does not have yet, work that could
not be saved. Proven saved (clean, every commit on the remote or in the worker's push receipt): deleted without
writing anything, so it also works on a full disk. Anything else is saved first (the task's own branch, then
ar/<task>-rescue), after the tasks that need no saving and before repository caches. Until then only
rebuildable directories may go. A rescue that takes too long or too much temporary space
(salvage.Budget) is put off to the next round.

A continuation needs two things: the agent's own session record, which lives under ~/.claude/projects and
~/.codex/sessions and is never touched here (cleanup.own_sessions keeps it for the retention period), and the commit
to check out again, which stays as .ar-resume.json in the otherwise empty directory."""
import asyncio
import errno
import hashlib
import json
import os
import stat
import re
import secrets
import time
from pathlib import Path

from common import config, disk_goal
from worker import cleanup, cleanup_audit, homecache, pace, project_cleanup, salvage, storage
from worker.clean_policy import ERRORS, SECRET, Keep, dead_worktree, disk_full, git_marker, opened

ROUND_SECONDS = 900              # one sweep starts nothing new after this; the next one goes on
SALVAGE_ROOM = 256 << 20         # a round that started with less free tries the expired directories again
IN_USE_S = 600                   # a cache touched this recently may belong to a task being prepared right now
REPO_RECENT_S = 86400            # a home repository somebody worked in within a day is in use
RETRY_ROUNDS, RETRY_S = 6, 1800  # a directory that could not go is looked at again after both, or once it changed
HOLD = ".ar-evicted-"
HOLD_NAME = re.compile(r"\.ar-evicted-t_[0-9a-f]{16}(?:-retry-[0-9]{1,6})?-[0-9a-f]{8}")
# Directories a package manager, an interpreter or a test run makes again.
DEPS = {"node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
        ".ar-render"}
# Build output too, but only where Git itself ignores it.
BUILT = DEPS | {"dist", "build", "target", "out", ".next", ".nuxt", ".turbo", ".parcel-cache", ".gradle", ".cache",
                "coverage", ".DS_Store"}
BUSY_GIT = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "BISECT_LOG",
            "index.lock")


def round_seconds() -> int:
    try:
        return max(60, int(config.get("AGENT_RUNTIME_CLEAN_ROUND_SECONDS") or ROUND_SECONDS))
    except ValueError:
        return ROUND_SECONDS


def hold_reason(facts, busy_field=True):
    """Why a task directory is not up for eviction, by the server's facts alone (None: it is)."""
    if facts is None:
        return "unknown_recent"
    if facts.get("status") not in cleanup.TERMINAL:
        return "not_finished"
    if type(facts.get("finished_age_s")) is not int:
        return "unknown"
    if facts.get("session_busy") or ("session_busy" not in facts and facts.get("session_latest")):
        return "session_busy"     # an older server cannot say whether a continuation is waiting: it may be
    if facts.get("outputs") == "pending":
        return "outputs_pending"
    if facts["finished_age_s"] < cleanup.FINISHED_KEEP_S:
        return "retention"
    return None


def continuable(facts):
    """Somebody may still go on from it (no order does yet, see hold_reason): after all the others."""
    return bool(facts.get("session_latest")
                or (facts["finished_age_s"] < cleanup.CONTINUE_KEEP_S and not facts.get("continued")))


# ------------------------------------------------------------------ is everything in here saved?

def repositories(path: Path):
    """(checkouts, True when there is also a repository this module does not judge: bare, or .git a link or an
    unreadable pointer). Rebuildable directories are not entered; symlinks are not followed."""
    found, odd, pending = [], False, [path]
    while pending:
        parent = pending.pop()
        with pace.scandir(parent) as entries:
            names = {e.name: e for e in entries}
        dot = names.pop(".git", None)
        if dot is not None:
            if dead_worktree(dot.path):
                pass      # its repository is gone: these are plain files
            elif dot.is_symlink() or (dot.is_file(follow_symlinks=False) and git_marker(Path(dot.path))):
                odd = True
            elif dot.is_dir(follow_symlinks=False):
                found.append(parent)
        elif {"HEAD", "objects", "refs"} <= set(names):
            odd = True
        pending.extend(Path(e.path) for n, e in names.items()
                       if n not in DEPS and e.is_dir(follow_symlinks=False))
    return sorted(found), odd


def _read(repo, *args, allow=(0,)):
    return project_cleanup.git(repo, *args, local_only=True, allow=allow)


def unchanged(policy, repo: Path, ignored=None) -> bool:
    """No uncommitted work. A file a sparse checkout left out is no change. ignored: names of ignored entries that
    do not count (None: no ignored entry counts, as they were never going to be saved)."""
    dot = repo / ".git"
    policy.trusted(repo)
    if any(os.path.lexists(dot / name) for name in (*BUSY_GIT, "worktrees", "modules")):
        return False
    for entry in _read(repo, "ls-files", "-v", "-z").split("\0"):
        if entry and (entry[0].islower() or (entry[0] == "S" and os.path.lexists(repo / entry[2:]))):
            return False
    status = _read(repo, "status", "--porcelain=v1", "-z", "--untracked-files=normal",
                   *(["--ignored"] if ignored is not None else []))
    # The checkout check already listed the changes. Estimate the rescue without a second Git
    # status or a size walk. Never descend into an untracked directory for this ordering hint.
    changed = 0
    for entry in status.split("\0"):
        if len(entry) > 3 and entry[2] == " " and not entry.startswith("!! "):
            try:
                changed += (repo / entry[3:]).lstat().st_size
            except OSError:
                pass
    policy.changed_bytes[repo] = changed
    return all(entry.startswith("!! ") and ignored.intersection(Path(entry[3:]).parts)
               or entry.startswith("?? ") and Path(entry[3:]).name in DEPS and (repo / entry[3:]).is_symlink()
               for entry in status.split("\0") if entry)     # node_modules linked from elsewhere: only the link goes


def settled(policy, path: Path, repos, receipt):
    """True: every checkout is clean and all of its commits are on a remote, going by the worker's own push receipt
    (repo/ only) and the remote-tracking refs. Nothing to save means nobody has to know a remote to push to: a commit
    of its own in a repository that never had one is on no such ref. Reads only: no network, nothing written."""
    for repo in repos:
        try:
            managed = repo == path / "repo"
            if not unchanged(policy, repo):
                return False
            known = ["--remotes"]
            if managed and receipt and _read(repo, "rev-parse", "--verify", "-q", receipt + "^{commit}",
                                             allow=(0, 1, 128)) == receipt:
                known.append(receipt)
            head = _read(repo, "rev-parse", "--verify", "-q", "HEAD", allow=(0, 1, 128))
            if _read(repo, "rev-list", "-1", "--all", "--reflog", *(["HEAD"] if head else []), "--not", *known):
                return False
        except (Keep, *ERRORS):
            return False
    return True


def outputs_uploaded(path: Path, facts, *, stay=()) -> bool:
    """Each output has its own matching attachment or folder receipt (or there is none)."""
    out = path / "outputs"
    if not cleanup.local_outputs(path):
        return True
    if (facts.get("outputs") != "uploaded" and not stay) or out.is_symlink():
        return False
    receipts = facts.get("ready_hashes", facts.get("uploaded_hashes")) or {}
    known = {digest for digests in receipts.values() for digest in digests}
    from worker import attachments
    trees = {tree for sha, tree in (facts.get("folder_hashes") or {}).items()
             if sha in known and isinstance(tree, str)}
    try:
        fd = os.open(out, attachments.DIR_FLAGS)
        try:
            for name in os.listdir(fd):
                pace.tick()
                if name == ".DS_Store" or out / name in stay:
                    continue
                if facts.get("outputs") != "uploaded":
                    return False
                st = os.lstat(name, dir_fd=fd)
                folder = stat.S_ISDIR(st.st_mode)
                if not folder and not stat.S_ISREG(st.st_mode):
                    return False
                if attachments._digest(fd, name, folder) not in (trees if folder else receipts.get(name, ())):
                    return False
        finally:
            os.close(fd)
    except (OSError, attachments.TooLarge, UnicodeError):
        return False
    return True


def drop_rebuildable(policy, path: Path, repos) -> int:
    """The rebuildable directories of a directory that has to stay for now -> bytes. Inside a checkout only what
    Git ignores (or, for dependency directories, does not know): never anything tracked."""
    victims, freed = [], 0
    held = policy.held.get(path)
    for repo in repos:
        try:
            status = _read(repo, "status", "--porcelain=v1", "-z", "--untracked-files=normal", "--ignored")
        except (Keep, *ERRORS):
            continue
        for entry in status.split("\0"):
            names = BUILT if entry.startswith("!! ") else DEPS if entry.startswith("?? ") else ()
            if entry.endswith("/") and Path(entry[3:]).name in names:
                victims.append(repo / entry[3:])
    pending = [path]
    while pending:   # outside the checkouts
        try:
            children = [p for p in pending.pop().iterdir() if p.is_dir() and not p.is_symlink()]
        except OSError:
            continue
        for child in children:
            if child.name in DEPS:
                victims.append(child)
            elif child not in repos and child != path / "outputs":
                pending.append(child)
    for victim in victims:
        if victim.is_symlink() or not cleanup.inside(policy.work, victim) or policy.protected(victim):
            continue
        if held and any(f.is_relative_to(victim) for f in held.stay):
            continue
        try:
            from worker import artifacts, task_preserve
            if victim.name not in artifacts.REBUILDABLE and task_preserve.has_business_data(victim):
                continue
            with cleanup.count_removed() as count:
                cleanup._force_rmtree(victim)
                freed += count()
        except OSError:   # noted by _force_rmtree
            continue
    return freed


# ------------------------------------------------------------------ one task directory

def release_around(path: Path, stay, successor: Path = None) -> int:
    """Delete everything in the directory but the files in `stay`, which are never moved or opened -> bytes. The
    record of a continuation (successor) is in place first, then each .git goes, whole, before the files beside it: a
    worker killed half way leaves plain files, never a checkout that looks as if its files had been deleted."""
    with cleanup.count_removed() as count:
        _release_around(path, stay, successor)
        return count()


def _release_around(path, stay, successor):
    if successor:
        os.replace(successor / cleanup.RESUME_FILE, path / cleanup.RESUME_FILE)
        os.rmdir(successor)
    around = {parent for f in stay for parent in f.parents if parent != path and parent.is_relative_to(path)}
    keep, victims, pending = set(stay) | {path / cleanup.RESUME_FILE}, [], [path]
    while pending:
        with pace.scandir(pending.pop()) as entries:
            for entry in entries:
                child = Path(entry.path)
                if child in around and entry.is_dir(follow_symlinks=False):
                    pending.append(child)
                elif child not in keep:
                    victims.append((entry.name != ".git", child, entry.is_dir(follow_symlinks=False)))
    failed = None
    for _, child, folder in sorted(victims):
        try:
            if folder:
                hold = path.with_name(f"{HOLD}{path.name}-{secrets.token_hex(4)}")
                try:
                    os.rename(child, hold)      # leftovers() goes on with it
                except OSError:
                    hold = child
                with cleanup_audit.removal(child, "retired"):
                    cleanup._force_rmtree(hold)
            elif not cleanup.drop_file(child):
                failed = failed or OSError(errno.EBUSY, os.strerror(errno.EBUSY), str(child))
        except OSError as exc:       # noted by _force_rmtree; the others still go
            failed = failed or exc
    if failed is not None:
        failed.reported = True
        raise failed


def withheld_files(path: Path) -> list:
    """The files of a directory that holds nothing but credential-like files (and the resume record); [] otherwise."""
    with pace.steady(hurry=True):       # it ends at the first other file
        return _withheld_files(path)


def _withheld_files(path: Path) -> list:
    found, pending = [], [(path, False)]
    try:
        if path.is_symlink() or not path.is_dir():
            return []
        while pending:
            parent, sensitive = pending.pop()
            with pace.scandir(parent) as entries:
                for entry in entries:
                    if entry.name == ".git":
                        return []
                    hit = sensitive or bool(SECRET.search(entry.name))
                    if entry.is_dir(follow_symlinks=False):
                        pending.append((Path(entry.path), hit))
                    elif hit:
                        found.append(Path(entry.path))
                    elif entry.name != ".DS_Store" and not (parent == path and entry.name == cleanup.RESUME_FILE):
                        return []
    except OSError:
        return []
    return found


ASIDE = ".ar-withheld"      # where they wait while the code is checked out again


def put_aside(path: Path, repo: Path) -> bool:
    """A continuation checks repo/ out again: the credential-like files a cleanup left in there make way for it."""
    if repo.is_symlink() or not repo.is_dir() or not withheld_files(path):
        return False
    if os.path.lexists(path / ASIDE):       # an earlier try was cut short: those first
        put_back(path, repo)
    os.rename(repo, path / ASIDE)
    return True


def put_back(path: Path, repo: Path) -> None:
    """... and come back to where they were, over the repository's own version of them. What finds no way back
    (the path is a file now, a link) stays in ASIDE."""
    aside = path / ASIDE
    if aside.is_symlink() or not aside.is_dir():
        return
    if not os.path.lexists(repo):
        os.rename(aside, repo)
        return
    for parent, dirs, files in pace.walk(aside, topdown=False):
        for name in [*files, *(d for d in dirs if Path(parent, d).is_symlink())]:
            source = Path(parent, name)
            target = repo / source.relative_to(aside)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.parent.resolve() == target.parent and not target.is_dir():
                    os.replace(source, target)
            except OSError:
                continue
        try:
            os.rmdir(parent)
        except OSError:
            continue


def release(path: Path, successor: Path = None, stay=()) -> int:
    """Take the directory out of the way in one rename, then delete it -> bytes. What will not go stays under the
    new name (leftovers() tries again each sweep), so nobody ever sees half a task directory. successor: takes its
    place before anything is deleted (prepare_record), so a worker killed half way has lost no record. stay: files
    that are left where they are (release_around)."""
    if stay:
        return release_around(path, stay, successor)
    hold = path.with_name(f"{HOLD}{path.name}-{secrets.token_hex(4)}")
    try:
        os.rename(path, hold)
    except OSError:   # no room for the new name, ...: delete it where it is
        hold = path
    if successor and hold != path:
        os.rename(successor, path)
    with cleanup.count_removed() as count:
        try:
            with cleanup_audit.removal(path, "retired"):
                cleanup._force_rmtree(hold)
        except (OSError, pace.TimeUp):
            if hold == path:
                raise
        return count()


def leftovers(policy) -> int:
    """What earlier releases could not finish: checked then, only deleted now. -> how many went."""
    root, gone = policy.work, 0
    for pattern in (HOLD + "*", "projects/*/" + HOLD + "*"):
        for p in root.glob(pattern):
            if HOLD_NAME.fullmatch(p.name) and cleanup.inside(root, p) and p.is_dir() and not policy.preview(p):
                try:
                    cleanup._force_rmtree(p)
                    gone += 1
                except OSError:
                    continue
    return gone


def record(path: Path):
    """What a continuation needs to check the code out again: (branch, commit) of repo/, or an earlier record's."""
    try:
        branch = _read(path / "repo", "symbolic-ref", "--short", "-q", "HEAD", allow=(0, 1, 128))
        head = _read(path / "repo", "rev-parse", "--verify", "-q", "HEAD", allow=(0, 1, 128))
        if branch and re.fullmatch("[0-9a-f]{40}", head):
            return branch, head
    except (Keep, *ERRORS):
        pass
    return None


def recorded(path: Path):
    """(branch, commit, repo) of the record an earlier release of the checkout left here, else None."""
    try:
        data = json.loads((path / cleanup.RESUME_FILE).read_text())
        if data.get("task_id") == path.name and re.fullmatch("[0-9a-f]{40}", data["commit"]) and data["branch"]:
            return data["branch"], data["commit"], data.get("repo")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def prepare_record(path: Path, resume):
    """The directory that takes path's place, the record in it written and read back -> its path; None: no room."""
    stage = path.with_name(f"{HOLD}{path.name}-{secrets.token_hex(4)}")
    try:
        stage.mkdir(mode=0o700)
        try:
            if cleanup.write_marker(stage, *resume, task=path.name) and recorded_in(stage, path.name) == resume:
                return stage
        except OSError:
            pass
        cleanup._force_rmtree(stage)
    except OSError:
        pass
    return None


def recorded_in(stage, name):
    try:
        data = json.loads((stage / cleanup.RESUME_FILE).read_text())
        return (data["branch"], data["commit"], data["repo"]) if data["task_id"] == name else None
    except (OSError, ValueError, KeyError):
        return None


def evict(policy, path: Path, facts, remote=None, push_own=None, can_save=True) -> int:
    """One finished task directory -> bytes freed. Keep: it stays, with the reason; "salvage_deferred": there was no
    room to save its work (its rebuildable directories are gone already), try again later."""
    if policy.dry_run:
        return _evict(policy, path, facts, remote, push_own, can_save)
    with pace.deleting(path):
        return _evict(policy, path, facts, remote, push_own, can_save)


def _evict(policy, path: Path, facts, remote=None, push_own=None, can_save=True) -> int:
    root = policy.work
    if facts.get("session_busy"):
        raise Keep("session_busy")
    if "status" in facts and facts["status"] not in cleanup.TERMINAL:
        raise Keep("not_finished")
    if path.is_symlink() or not path.is_dir() or not cleanup.inside(root, path):
        raise Keep("unsafe_path", f"{path.name}: not a directory inside the work root")
    policy.check(path)
    cleanup.strip_guard(policy, path)
    policy.idle(path)
    if not outputs_uploaded(path, facts):
        raise Keep("outputs_not_uploaded", f"{path.name}: outputs/ holds files the server does not have")
    if os.path.lexists(path / ".git") and not dead_worktree(path / ".git"):   # itself a worktree of a local repository
        with cleanup.count_removed() as count:
            project_cleanup.linked(policy, path, runtime=True)
            return count()
    repos, odd = repositories(path)
    receipt = facts.get("receipt")
    stay = cleanup.withhold(policy, path).stay
    resume, own = None, path.name == cleanup.task_id_of(path.name)      # a retry directory is never continued
    if own:
        now = record(path) if path / "repo" in repos else None
        resume = (*now, facts.get("repo")) if now else recorded(path)
        if resume is None and path / "repo" in repos and continuable(facts):
            raise Keep("unverifiable", f"{path.name}: no branch and commit to record for a continuation")
    before = cleanup.latest(path, repos)
    freed = []

    def remover(target):
        policy.idle(target)
        if target.name in policy.busy:
            raise Keep("running", f"{target.name}: in use by a running task")
        from worker import task_preserve
        task_preserve.guard_legacy(target)
        stage = prepare_record(target, resume) if resume else None
        if resume and stage is None and continuable(facts) and proven and not stay:
            # Not even room for that small file: the files of the commit make it, and .git stays until it is written.
            for child in (target / "repo").iterdir() if (target / "repo").is_dir() else ():
                if child.name != ".git":
                    cleanup._force_rmtree(child) if child.is_dir() and not child.is_symlink() else cleanup_audit.unlink(child, "retired")
            stage = prepare_record(target, resume)
        if resume and stage is None and continuable(facts):
            raise Keep("salvage_deferred", f"{target.name}: no room to write the record a continuation needs")
        try:
            freed.append(release(target, stage, stay))
        finally:
            if stage is not None and stage.exists():     # it was deleted in place, or would not go
                try:
                    if target.exists():
                        cleanup._force_rmtree(stage)
                    else:
                        os.rename(stage, target)
                except OSError:
                    pass       # written again below

    proven = not odd and settled(policy, path, repos, receipt)
    if proven:
        if cleanup.latest(path, repos) != before:
            raise Keep("running", f"{path.name}: changed while it was being checked")
        remover(path)
        policy.removed += 1
    else:
        dropped = drop_rebuildable(policy, path, repos)
        if not can_save:
            raise Keep("salvage_deferred", f"{path.name}: no room to save its work yet")
        try:
            managed = path / "repo" if path / "repo" in repos else None
            with salvage.budget():
                if managed and push_own:
                    cleanup.push_first(push_own, managed, receipt)
                cleanup._salvage(policy, root, path, receipt, remote, managed, remover=remover)
        except Keep as exc:
            if "no space left" in (exc.detail or ""):
                raise Keep("salvage_deferred", exc.detail) from None
            if exc.code in cleanup.UNSAVED_CODES + cleanup.UNREADABLE_CODES:
                raise Keep("salvage_failed", f"{path.name}: {exc.code} ({exc.detail})"[:400]) from None
            raise
        except salvage.GitError as exc:
            raise Keep("salvage_failed", f"{path.name}: {exc}"[:400]) from None
        except OSError as exc:
            if disk_full(exc):
                raise Keep("salvage_deferred", f"{path.name}: no room to save its work yet") from None
            raise
        freed.append(dropped)
    if resume and not path.exists():
        try:
            path.mkdir(mode=0o700)
            if not cleanup.write_marker(path, *resume):
                path.rmdir()
        except OSError:
            pass
    return sum(freed)


def only_record(path: Path) -> bool:
    """Nothing left but what evict() leaves for a continuation."""
    try:
        return set(os.listdir(path)) <= {cleanup.RESUME_FILE}
    except OSError:
        return False


def resume_only(path: Path) -> bool:
    """Exactly the resume record. An empty directory is not that: its checkout may have been moved aside only."""
    try:
        return os.listdir(path) == [cleanup.RESUME_FILE]
    except OSError:
        return False


# ------------------------------------------------------------------ the other repositories in the home folder

def home_repo_check(policy, gitdir: Path, used=(), now=None) -> Path:
    """The directory of a repository `git clone` brings back exactly: no change, no ignored file of its own, every
    commit on its remote-tracking refs, nobody using it. Keep otherwise. No network yet (home_repo_drop asks)."""
    top = gitdir.parent if gitdir.name == ".git" else gitdir
    label = top.name
    if top in (Path.home() / "agent-runtime", homecache.install_dir()):
        raise Keep("protected", label)
    if (top.lstat().st_uid != os.geteuid() or top.resolve(strict=True) != top or top.is_mount()
            or any(policy.protected(p) for p in (top, *top.parents))
            or any(os.path.lexists(top / flag) for flag in cleanup.PROTECT_FLAGS)):
        raise Keep("protected", label)
    if storage.is_mailbox(gitdir):
        raise Keep("protected", f"{label}: mailbox checkout")   # worker/inbox_trim.py looks after those
    if top == gitdir:
        raise Keep("unsafe_repo", f"{label}: bare repository")   # others may be cloned from it
    if any(p != top and p.is_relative_to(top) for p in (policy.work, homecache.install_dir(), Path.home(), *policy.roots)):
        raise Keep("protected", label)
    if str(gitdir / "objects") in used or os.path.lexists(gitdir / "objects/info/alternates"):
        raise Keep("retention", f"{label}: shares its objects")
    stamps = []
    for p in (top, gitdir / "HEAD", gitdir / "index", gitdir / "logs/HEAD", gitdir / "FETCH_HEAD"):
        try:
            stamps.append(p.lstat().st_mtime)
        except OSError:
            continue
    if max(stamps, default=0) > (now or time.time()) - REPO_RECENT_S:
        raise Keep("retention", f"{label}: used within a day")
    if salvage.origin(top) is None:
        raise Keep("no_remote", label)
    repos, odd = repositories(top)
    if odd or repos != [top]:
        raise Keep("unsafe_repo", f"{label}: holds another repository")
    if not unchanged(policy, top, ignored=BUILT):
        raise Keep("dirty", label)
    head = _read(top, "rev-parse", "--verify", "-q", "HEAD", allow=(0, 1, 128))
    if _read(top, "rev-list", "-1", "--all", "--reflog", *(["HEAD"] if head else []), "--not", "--remotes"):
        raise Keep("unpushed_kept", label)
    return top


def home_repo_drop(policy, top: Path) -> int:
    """The remote itself confirms every commit now; then the repository goes. -> bytes"""
    if any(top == h or h.is_relative_to(top) for h in policy.busy_paths):
        raise Keep("running", top.name)
    try:
        listed = salvage.remote_tips(Path("/"), salvage.origin(top), "remote")
        tips = salvage.present(top, sorted(set(listed.values())))
    except salvage.GitError:
        raise Keep("unverifiable", f"{top.name}: remote did not answer") from None
    if not tips or _read(top, "rev-list", "-1", "HEAD", "--all", "--reflog", "--not", *sorted(tips)):
        raise Keep("unpushed_kept", f"{top.name}: commits the remote does not have")
    if opened(top) or not homecache.Guard(homecache.in_use_snapshot(), policy.busy_paths).allows(top, top.parent):
        raise Keep("running", top.name)
    # The set used by home_repos was collected before the remote check.
    if (str((top / ".git/objects").resolve()) in cleanup.mirror_users(policy.work)
            or os.path.lexists(top / ".git/objects/info/alternates")):
        raise Keep("retention", f"{top.name}: shares its objects")
    with cleanup.count_removed() as freed:
        cleanup._force_rmtree(top)
        return freed()


def home_repos(policy, home: Path) -> list:
    """[(bytes, directory)] of the repositories that may go, the largest first."""
    root, rows = policy.work, []
    used = cleanup.mirror_users(root)
    for gitdir in storage.home_repos(home, [root, home / cleanup.BACKUPS, homecache.install_dir()]):
        if policy.overdue():
            break
        try:
            top = home_repo_check(policy, gitdir, used)
            rows.append((cleanup.dir_bytes(top), top))
        except (Keep, salvage.GitError, *ERRORS):
            continue   # the owner's own: not ours to judge, or to list
    return sorted(rows, key=lambda r: -r[0])


# ------------------------------------------------------------------ the round

async def collect(worker, policy) -> list:
    """[(path, facts)] of the finished task directories that may go, the longest finished first."""
    from worker import session_slim
    paths = await pace.run(lambda: [
        p for p in cleanup.candidates(policy.work)
        if p.name not in worker.busy_dirs and p.name not in worker.cleaning
        and p not in policy.in_use and not only_record(p)
        and not session_slim.retained(p) and str(p) not in getattr(policy, "withheld", {})])
    rows = []
    for start in range(0, len(paths), 250):
        batch = paths[start:start + 250]
        if hasattr(policy, "status"):
            known = policy.status or {}
        else:
            r = await worker.post("/w/tasks/status", {"worker_id": worker.worker_id, "include_hashes": True,
                                                      "ids": sorted({cleanup.task_id_of(p.name) for p in batch})})
            if r.status_code == 404:
                return []
            r.raise_for_status()
            known = r.json().get("tasks") or {}
        for p in batch:
            facts = known.get(cleanup.task_id_of(p.name))
            if p in policy.detached and facts:
                facts = {**facts, "outputs": "none"}
            if hold_reason(facts) is None:
                if p.name != cleanup.task_id_of(p.name):   # a retry directory is another try: no receipt of its own
                    facts = {**facts, "receipt": None}
                rows.append((p, facts))
    return sorted(rows, key=lambda r: -r[1]["finished_age_s"])


class Refusals:
    """The directories a round tried and had to leave: why, and what they looked like then. The same reason is not run
    into again every round. Kept in the state folder too, for this version of the code only (a newer one may do
    better); a full disk only means it is forgotten at the next start."""
    def __init__(self, worker):
        self.file = worker.work_root / ".state/evict-refused.json"
        self.version = str((getattr(worker, "code", None) or {}).get("sha") or "")
        self.round, self.rows, self.missed = 0, {}, {}
        try:
            data = json.loads(self.file.read_text())
            if data["version"] == self.version:
                self.round = int(data["round"])
                self.missed = {k: v for k, v in data.get("missed", {}).items() if type(v) is int}
                self.rows = {k: v for k, v in data["rows"].items()
                             if isinstance(v, dict) and {"code", "detail", "print", "round", "at"} <= set(v)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    @staticmethod
    def fingerprint(path: Path, facts) -> str:
        """An ordering hint only. Never walk a tree to confirm a refusal."""
        try:
            seen = [cleanup.age(path)]
            for name in ("repo", "sampleproject"):
                repo = path / name
                if repo.is_dir() and not repo.is_symlink():
                    seen.extend(sorted((p.name, p.lstat().st_mtime_ns) for p in repo.iterdir()))
        except OSError:
            return ""
        told = [(facts or {}).get(k) for k in ("outputs", "receipt", "repo")]
        return hashlib.sha256(json.dumps([seen, told], default=str).encode()).hexdigest()[:16]

    def add(self, path: Path, facts, code, detail) -> None:
        self.rows[path.name] = {"code": code, "detail": (detail or "")[:200], "print": self.fingerprint(path, facts),
                                "round": self.round, "at": int(time.time())}

    def standing(self, path: Path, facts):
        """The row of a refusal that would only be repeated now, else None."""
        row = self.rows.get(path.name)
        if (row and (self.round - row["round"] < RETRY_ROUNDS or time.time() - row["at"] < RETRY_S)
                and row["print"] and row["print"] == self.fingerprint(path, facts)):
            return row
        return None

    def save(self, present) -> None:
        self.rows = {k: v for k, v in self.rows.items() if k in present}
        self.missed = {k: v for k, v in self.missed.items() if k in present}
        try:
            self.file.parent.mkdir(mode=0o700, exist_ok=True)
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"version": self.version, "round": self.round,
                                       "rows": self.rows, "missed": self.missed}))
            os.replace(tmp, self.file)
        except OSError:
            pass


def lasting(code, detail, exc=None) -> bool:
    """A refusal the next round would only repeat: not one about a process at work, or about room on the disk,
    and not a rescue that ran out of its time (that one is tried again next round, after all the others)."""
    return code not in ("running", "salvage_deferred", "not_reached") and not getattr(exc, "no_room", False) and not re.search(
        r"no room|no space left|disk is filling up", detail or "")


def list_unsaved(policy) -> None:
    """The directories the keep time and the retention step had to leave because their work could not be saved go
    into the same list as the eviction's own (the card's details)."""
    out = getattr(policy, "eviction", None)
    if out is None:
        return
    listed = {row["task"] for row in out["kept"]}
    for path, (code, detail) in policy.unsaved.items():
        if path.name in listed or not path.is_dir() or only_record(path) or str(path) in getattr(policy, "withheld", {}):
            continue
        out["kept_total"] += 1
        if len(out["kept"]) < 50:
            out["kept"].append({"task": path.name, "bytes": policy.sizes.get(path), "reason": code,
                                "detail": detail[:200]})


async def run(worker, policy, home: Path | None) -> int:
    """Evict until the work disk reaches the target. Leaves policy.eviction = {counts, freed, kept rows,
    reclaimable_bytes (what this round did not get to), repo_bytes}. -> how many directories went."""
    root = policy.work
    out = policy.eviction = {"tasks": 0, "task_bytes": 0, "mirrors": 0, "mirror_bytes": 0, "repos": 0,
                             "repo_bytes": 0, "kept": [], "kept_total": 0, "reclaimable_bytes": 0,
                             "reclaimable_repo_bytes": 0}
    policy.busy_paths = await pace.run(worker.busy_paths)

    def room():
        return cleanup.disk_room(root)

    def enough():
        free, total = room()
        return free >= disk_goal.target(total)

    async def within(otherwise, fn, *args):
        """One step of the round; what it did not finish in time is left to the next."""
        try:
            return await pace.run(fn, *args)
        except pace.TimeUp:
            policy.timed_out = True
            return otherwise

    from worker import cloud_space
    # The cloud sweep owns task directories, including low-space eviction. Still prune unneeded caches.
    with pace.window(policy, .5, first=True), pace.phase(policy, "delete"):
        entries = [] if cloud_space.enabled(worker) else await collect(worker, policy)
    tried, waiting = set(), []
    slow = worker.__dict__.setdefault("slow_saves", set())   # put off in an earlier round: last in this one
    refusals = worker.__dict__.get("refusals")
    if refusals is None:
        refusals = worker.refusals = Refusals(worker)
    refusals.round += 1
    # Only an ordering hint. collect() has already rechecked the server's current verdict.
    def missed(path):
        return refusals.missed.get(path.name, refusals.round)

    def rank(path):
        return policy.cursor.rank(path.relative_to(root).as_posix())

    # Do not make a missed continuation wait for every regular directory
    # again. Only the first (no-save) pass is skipped. one() and evict()
    # repeat all safety, outputs, publication and busy checks on current facts.
    retry_saves = {path for path, facts in entries
                   if path.name in refusals.missed and path.name not in refusals.rows
                   and path not in policy.later and path not in policy.expire_tried}
    asked = bool(getattr(worker, "cleanup_running", None))      # somebody pressed the button: everything is tried
    known_facts = dict(entries)

    async def standing(path):
        if asked:
            return None
        facts = known_facts.get(path) or {}
        row = await pace.run(policy.memory.known, "evict", path, [facts.get(k) for k in ("outputs", "receipt", "repo")])
        if row:
            return {"code": row["reason"], "detail": row["detail"][:200]}
        try:
            return await pace.run(refusals.standing, path, known_facts.get(path))
        except pace.TimeUp:
            policy.timed_out = True
            return None

    remotes = policy.remotes   # known before the caches go: a checkout's remote is verified through its cache

    async def one(path, facts, can_save) -> None:
        started, note, seen = time.monotonic(), "stopped", {}
        told = [facts.get(k) for k in ("outputs", "receipt", "repo")]
        if path.name in worker.busy_dirs or path.name in worker.cleaning or path in policy.in_use:
            return
        worker.cleaning[path.name] = asyncio.Event()   # a continuation waits, then checks the branch out again
        try:
            await pace.run(pace.checkpoint, path.name)
            if await pace.run(cleanup.withheld_only, policy, path):
                note = "仅保留疑似凭据"
                return
            if path not in remotes:
                remotes[path] = await pace.run(worker.repo_remote, facts.get("repo"), path / "repo")
            remote = remotes[path]
            seen = await pace.run(policy.memory.look, path, told)
            push = worker.own_branch_push(path, remote, facts.get("receipt")) if facts.get("receipt") else None
            freed = await pace.run(evict, policy, path, facts, remote, push, can_save)
        except pace.TimeUp:
            policy.timed_out, note = True, "本轮时间到，下轮接着查"
            stays[path] = "not_reached"
            policy.missed[path.relative_to(root).as_posix()] = "rescue" if final else "delete"
            policy.cursor.cut(path.relative_to(root).as_posix())
            return
        except Keep as exc:
            if exc.code == "salvage_deferred" and not final:
                note = "让路：先删不用抢救的，本轮后面第二遍再抢救"
                waiting.append((path, facts))
                return
            note = f"kept ({exc.code}: {(exc.detail or '')[:200]})"
            if exc.code == "salvage_deferred":
                slow.add(path)
            stays[path] = cleanup.why_kept(exc.code, exc.detail)
            if lasting(exc.code, exc.detail, exc.__context__ or exc) and not getattr(exc, "no_room", False):
                await pace.run(policy.memory.add, "evict", path, told, seen, exc.code, exc.detail)
                if not policy.memory.rows.get(policy.memory.key("evict", path)):
                    try:
                        await pace.run(refusals.add, path, facts, exc.code, exc.detail)
                    except pace.TimeUp:
                        policy.timed_out = True
            out["kept_total"] += 1
            if len(out["kept"]) < 50:
                out["kept"].append({"task": path.name, "bytes": await pace.run(policy.sizes.get, path),
                                    "reason": exc.code, "detail": (exc.detail or "")[:200]})
            policy.note(exc.code, exc.detail)
            return
        except Exception as exc:   # one directory never stops the others
            note = f"failed ({type(exc).__name__})"
            stays[path] = "delete_failed"
            if isinstance(exc, OSError) and exc.errno:
                if not getattr(exc, "reported", False):
                    policy.keep_failed(exc.filename or path, exc.errno, "evict")
            else:
                policy.fail("evict", exc)
            return
        else:
            note = f"removed, {freed / 2**20:.0f} MiB"
        finally:
            worker.cleaning.pop(path.name).set()
            policy.log(f"evict{'（第二遍，抢救）' if final else ''}: {path.name}: {note}, {time.monotonic() - started:.1f}s")
        slow.discard(path)
        refusals.rows.pop(path.name, None)
        out["tasks"] += 1
        out["task_bytes"] += freed
        await pace.run(cleanup.evicted, policy, path, freed)

    final, more, late = False, 0, {p for p, facts in entries if continuable(facts)}
    stays, second = {}, {"due": 0, "removed": 0, "kept": 0, "not_reached": 0}

    def repeat(path, row):
        """Left as it was: the same directory, the same reason."""
        policy.remembered.add(path)
        stays[path] = cleanup.why_kept(row["code"], row["detail"])
        out["kept_total"] += 1
        if len(out["kept"]) < 50:
            out["kept"].append({"task": path.name, "bytes": policy.sizes.get(path), "reason": row["code"],
                                "detail": row["detail"]})
        policy.log(f"evict: {path.name}: 上次没成（{row['code']}: {row['detail']}），目录没变化，隔几轮再试")

    async def cheap(rows, stats):
        for path, facts in rows:
            key = path.relative_to(root).as_posix()
            if path in policy.later or (path in policy.expire_tried and not getattr(policy, "started_full", False)):
                tried.add(path)
                continue
            if path in retry_saves:
                tried.add(path)
                waiting.append((path, facts))
                continue
            if policy.overdue():
                stays[path] = "not_reached"
                policy.missed[key] = "delete"
                continue
            if await pace.run(enough):
                break
            tried.add(path)
            policy.missed.pop(key, None)
            row = await standing(path)
            if row:
                await pace.run(repeat, path, row)
            else:
                await one(path, facts, False)
            if stays.get(path) != "not_reached" and path not in policy.considered:
                stats["processed"] += 1

    async def caches():
        if not policy.overdue():
            again = await within({"removed": 0, "freed_bytes": 0}, cleanup.dedupe_mirrors, root, policy)
            out["mirrors"] += again["removed"]
            out["mirror_bytes"] += again["freed_bytes"]
        if not policy.overdue() and not await pace.run(enough):
            recent = IN_USE_S if worker.busy_dirs else 0
            before = cleanup.mirror_freed(policy)
            out["mirrors"] += await within(0, cleanup.mirrors, root, policy, recent / 86400, enough)
            out["mirror_bytes"] += cleanup.mirror_freed(policy) - before

    repos = []
    if not policy.dry_run:
        with pace.window(policy, .5, first=True), pace.phase(policy, "delete") as stats:
            limited = pace.limited()
            entries.sort(key=lambda row: (rank(row[0]), row[0] in late,
                                          limited and policy.cursor.slow(row[0].relative_to(root).as_posix()), missed(row[0])))
            await cheap(entries, stats)
        final, policy.postpone, policy.second = True, False, True
        policy.defer_rescue = False
        rows = [(path, redo, None) for path, redo in policy.later.items()]
        rows += [(path, None, facts) for path, facts in waiting if path not in policy.later]
        # Do not walk all repositories to estimate cost. Missed work wins over every size hint.
        def priority(row):
            path = row[0]
            cost = policy.changed_bytes.get(path / "repo", 0)
            room = max(policy.sizes.get(path) or 0, 1 << 20)
            return (rank(path), missed(path), path.name in refusals.rows, path in slow, path in late,
                    (cost + (64 << 10)) / room)
        with pace.window(policy), pace.phase(policy, "rescue") as stats:
            await pace.run(rows.sort, key=priority)
            second["due"] = len(rows)
            policy.log(f"evict: 第二遍（先抢救再删）开始：{len(rows)} 个")
            for path, redo, facts in rows:
                key = path.relative_to(root).as_posix()
                if not policy.overdue() and not redo and await pace.run(enough):
                    tried.discard(path)
                    second["not_reached"] += 1
                    continue
                before = out["tasks"] + more
                if not policy.overdue():
                    policy.missed.pop(key, None)
                    prior = await standing(path) if redo else None
                    if prior:
                        await pace.run(repeat, path, prior)
                    elif not redo:
                        await one(path, facts, True)
                    elif await redo():
                        slow.discard(path)
                        refusals.rows.pop(path.name, None)
                        more += 1
                    else:
                        code, detail = policy.unsaved.get(path, ("", ""))
                        if code == "salvage_deferred":
                            slow.add(path)
                        if code and lasting(code, detail):
                            await pace.run(refusals.add, path, known_facts.get(path), code, detail)
                    if key not in policy.missed and not (policy.timed_out and out["tasks"] + more == before):
                        refusals.missed.pop(path.name, None)
                        stats["processed"] += 1
                        second["removed" if out["tasks"] + more > before else "kept"] += 1
                        continue
                tried.discard(path)
                second["not_reached"] += 1
                if redo:
                    policy.reasons["salvage_deferred"] += 1
                refusals.missed.setdefault(path.name, refusals.round)
                policy.missed[key] = "rescue"
                stays[path] = "not_reached"
                policy.log(f"evict: 第二遍: {path.name}: 没轮到，下轮再试")
            policy.log("evict: 第二遍结束：删除 {removed}、留下 {kept}、没轮到 {not_reached}".format(**second))
        policy.second = False
        # Never take a mirror away from a pending rescue. Optional checks follow both task passes.
        with pace.window(policy, .75), pace.phase(policy, "repositories") as stats:
            if not policy.missed:
                await caches()
            if home is not None and not policy.overdue() and not await pace.run(enough):
                repos = await within([], home_repos, policy, home)
                for size, top in list(repos):
                    if policy.overdue() or await pace.run(enough):
                        break
                    repos.remove((size, top))
                    freed = await pace.run(policy.attempt, home_repo_drop, policy, top)
                    stats["processed"] += 1
                    if freed:
                        out["repos"] += 1
                        out["repo_bytes"] += freed
            stats["processed"] += out["mirrors"]
            stats["removed"] += out["mirrors"] + out["repos"]
            stats["freed_bytes"] += out["mirror_bytes"] + out["repo_bytes"]
    # What a longer or a needier round could still free: nothing that was looked at and had to stay.
    left = await asyncio.to_thread(lambda: [p for p, _ in entries if p not in tried and p.is_dir()
                                            and policy.unsaved.get(p, ("",))[0] != "salvage_failed"])
    out["reclaimable_repo_bytes"] = sum(size for size, _ in repos)
    sizes = await pace.run(lambda: [policy.sizes.get(p) for p in left])
    out["reclaimable_bytes"] = sum(n for n in sizes if n is not None) + out["reclaimable_repo_bytes"]
    if None in sizes:
        out["unmeasured"] = [p.name for p, n in zip(left, sizes) if n is None]
    out["second_pass"] = second
    if not policy.dry_run:
        await pace.run(refusals.save, {p.name for p, _ in entries} | {p.name for p in policy.later})
    # Stopped by the time limit with directories nobody has tried yet, and it did get somewhere: worker/main.py goes
    # on with them in a minute instead of waiting for the timer.
    out_of_time = policy.timed_out or getattr(policy, "partial", False)
    further = await pace.run(lambda: any(
        code == "not_reached" and p.is_dir() and p.name not in refusals.rows and p not in slow
        for p, code in stays.items()))
    policy.go_on = bool(out_of_time and further
                        and (out["tasks"] + more + second["kept"] > 0 or second["not_reached"]) and not await pace.run(enough))

    def account():
        for path, (code, detail) in policy.unsaved.items():
            if path.is_dir() and not only_record(path) and str(path) not in getattr(policy, "withheld", {}):
                stays[path] = cleanup.why_kept(code, detail)      # what the rescue failed on, not "not reached"
        policy.oversize = [{"task": path.name, "bytes": policy.sizes.get(path)} for path, code in stays.items()
                           if code == "salvage_failed:bundle_too_large" and path.is_dir()]
        try:
            for path, code in stays.items():
                if path.is_dir():
                    cleanup.kept_because(policy, path, code)
            cleanup.recount_kept(policy)
        except OSError:
            pass
    await pace.run(account)
    return out["tasks"] + out["mirrors"] + out["repos"] + more


async def accounting(worker, policy, home: Path, exhausted_possible=True) -> dict:
    """The three numbers of the card: what is the dispatcher's on this disk (the part it can still free is inside
    it), and what is not. exhausted: everything that may go is gone and the target is still not met."""
    root, eviction = policy.work, policy.eviction
    free, total = await pace.run(cleanup.disk_room, root)
    goal = disk_goal.target(total)
    row = {"total_bytes": total, "free_bytes": free, "target_bytes": goal,
           "reclaimable_bytes": eviction["reclaimable_bytes"], "timed_out": policy.timed_out,
           "exhausted": bool(exhausted_possible and free < goal and not policy.timed_out and not policy.failures
                             and not eviction.get("unmeasured") and free + eviction["reclaimable_bytes"] < goal)}
    # Task directories that stay by a rule: then the card says so, and not that everything of ours is gone.
    held = {k: v for k, v in (cleanup.finished_summary(policy).get("kept_by_reason") or {}).items()
            if k not in ("running", "not_finished")}
    row["held_tasks"] = sum(v["n"] for v in held.values())
    if any("bytes" in v for v in held.values()):
        row["held_bytes"] = sum(v.get("bytes", 0) for v in held.values())
    if held:
        row["held_reasons"] = [{"reason": k, **v} for k, v in sorted(held.items(), key=lambda kv: -kv[1].get("bytes", 0))[:3]]
    if getattr(policy, "oversize", None):
        row["oversize"] = policy.oversize[:20]
    # The independent storage sampler owns full task walks. Reuse its last report.
    space = getattr(worker, "space_report", None) or getattr(worker, "space_seen", None)
    if space:
        worker.space_seen = space
        own = sum(space[k] for k in ("tasks", "mirrors", "backups", "code", "other")) \
            + eviction["reclaimable_repo_bytes"]
        row["own_bytes"] = min(own, total - free)
        row["other_bytes"] = max(0, total - free - own)
        row["inbox_bytes"] = min(space.get("inbox", 0), row["other_bytes"])   # part of other_bytes
    return row
