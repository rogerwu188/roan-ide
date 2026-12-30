"""Release only verified tracked bytes. Keep session data, the index and the object store."""
import asyncio
import ctypes
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from common import trust
from worker import clean_policy, cleanup, cleanup_audit, managed_checkout as managed, pace, prep, salvage, sparse_prep
from worker.clean_policy import Keep, REAL, git_lock
from worker.managed_checkout import SOCKET, digest, require, stale_lock

STAGE = ".ar-session-slim"
PROTECT = {".keep", ".protect", ".no-cleanup", ".ar-keep", ".ar-protect", ".ar-no-cleanup"}
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def exclusive(project):
    """A stable inode outside the directory being inspected. No stale lock files."""
    fd = prep.directory_fd(project)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(os.path.samestat(os.fstat(fd), project.lstat()), "running")
        yield fd
    finally:
        os.close(fd)


def retained(path):
    """A partial exchange must never fall through to the ordinary whole-task sweep."""
    try:
        stage = path / STAGE
        try:
            st = stage.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(st.st_mode) or set(os.listdir(stage)) != {".git"}:
            return True
        marker = (path / "repo").lstat()
        return (not stat.S_ISREG(marker.st_mode) or marker.st_nlink != 1 or marker.st_size != len(b"session-slim-v1 ") + 41
                or not stat.S_ISDIR((stage / ".git").lstat().st_mode)
                or max(st.st_mtime, marker.st_mtime) >= time.time() - 7 * 86400)
    except OSError:
        return True


def stamp(st):
    return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def snapshot(policy, path, *, exchanged=False):
    """Include ignored files and metadata. No glob/walk that can silently omit unreadable subtrees."""
    if policy is not None:
        policy.check(path)
        require(not clean_policy.opened(path, strict=True), "running")
    require(path.lstat().st_uid == os.geteuid() and not path.is_mount()
            and (policy is None or not any(r.is_relative_to(path) for r in policy.roots)), "protected")

    def unreadable(error):
        raise error

    files = {}
    root = path if policy is not None else path / "repo"  # restoring a live task: inspect only its checkout
    if policy is None:
        st = root.lstat()
        require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and root.resolve(strict=True) == root
                and not root.is_mount())
        files[Path("repo")] = stamp(st)
    for parent, dirs, names, fd in os.fwalk(root, onerror=unreadable, follow_symlinks=False):
        pace.tick(1 + len(dirs) + len(names))
        for name in dirs + names:
            p = Path(parent) / name
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            # a keep flag counts where cleanup.strip_guard looks for it; deeper down .keep is an ordinary placeholder
            flag = p.name in PROTECT and p.parent in (path, path / "repo", path / STAGE)
            require(st.st_uid == os.geteuid() and (policy is None or not policy.protected(p))
                    and not flag and not REAL.search(p.name)
                    and p.suffix.lower() not in (".pem", ".key"), "protected", f"{p.relative_to(path)}: protected name")
            relative = p.relative_to(path)
            below = relative.parts[relative.parts.index(".git") + 1:] if ".git" in relative.parts else ()
            require(not below or stale_lock(relative, st) or not git_lock(below), "locked", f"{relative}: lock file")
            if exchanged and relative.parts[0] == STAGE:
                relative = Path("repo", *relative.parts[1:])
            elif exchanged and relative == Path("repo"):
                require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
                continue
            if stat.S_ISDIR(st.st_mode):
                require(not p.is_mount() and (p.name != ".git" or relative == Path("repo/.git")),
                        detail=f"{relative}: a mount point or another repository")
            elif not (relative == SOCKET and stat.S_ISSOCK(st.st_mode)):   # the file-system monitor's own socket
                require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, "unsafe_path",
                        f"{relative}: " + ("symlink" if stat.S_ISLNK(st.st_mode) else "hard link"
                                           if stat.S_ISREG(st.st_mode) else "not a regular file"))
            files[relative] = stamp(st)
    return files


def published(mirror, url, proof):
    """No network operation is run inside the task's writable checkout."""
    ref = "refs/heads/" + proof["branch"]
    require(prep._same_source(managed.local(mirror, "remote", "get-url", "--all", "origin"), url)
            and prep._same_source(managed.local(mirror, "ls-remote", "--get-url", url), url), "no_remote")
    tip = salvage.run(mirror, "ls-remote", "--exit-code", "--refs", url, ref, network="remote")
    if tip == proof["sha"] + "\t" + ref:
        return
    # A later worker can advance the branch. Only a verified ancestor of the authorized
    # remote branch may stand in for its current tip, never a local tracking ref.
    require(proof.get("checkpoint") is True, "no_remote")
    with salvage.budget() as limits, salvage.rescue_directory() as tmp:
        limits.watch(tmp)
        history = Path(tmp) / "history.git"
        salvage.run(Path(tmp), "init", "--bare", "--quiet", str(history))
        require(salvage.look(history, url, "remote", [proof["branch"]]), "no_remote")
        salvage.run(history, "merge-base", "--is-ancestor", proof["sha"], "refs/seen/" + proof["branch"])


def verify(repo, cache, proof, files):
    sha, record = proof["sha"], proof["checkout"]
    mirror, url = cache[:2]
    ctx = prep.Ctx(120)
    with prep._locked(mirror, ctx):
        managed.check_cache(cache)
        wanted = managed.audit(repo, mirror, url, sha, proof["branch"], record, files)
        published(mirror, url, proof)
        # Fetch the published commit from the authorized upstream. Never trust
        # local checkout objects as the source of a shared cache update.
        only = managed.checkout_only(record)
        start, remote = prep._fetch_locked(mirror, url, sha, ctx, False, strict_filter=bool(only))
        require(start == sha and remote, "no_remote")
        prep._hydrate(mirror, remote, mirror, sha, record["paths"], ctx, full=not record["sparse"], only=only)
        managed.check_blobs(mirror, sha, record, wanted)
    return wanted


@contextmanager
def pinned_dir(parent, name, identity):
    fd = os.open(name, DIR, dir_fd=parent)
    try:
        require(stamp(os.fstat(fd))[:2] == identity[:2], "running")
        yield fd
    finally:
        os.close(fd)


def check_outputs(path, proof, files):
    """Receipts permit releasing the checkout only. Output files are never part of its manifest."""
    root = Path("outputs")
    receipts = proof["outputs"]
    require(isinstance(receipts, list), "outputs_not_uploaded")
    outputs = {r["name"]: (r["size"], r["sha256"]) for r in receipts}
    local = {p: st for p, st in files.items() if p.parent == root}
    require(len(local) == len(outputs) == len(receipts), "outputs_not_uploaded")
    if not local:
        return False
    with pinned_dir(None, path / root, files[root]) as fd:
        for name, entry in local.items():
            require(stat.S_ISREG(entry[2]) and name.name in outputs
                    and type(outputs[name.name][0]) is int
                    and outputs[name.name] == (entry[3], digest(name.name, dir_fd=fd)), "outputs_not_uploaded")
    return True


def preflight(worker, policy, path, proof):
    tid, project = path.name, path.parent.name
    require(type(proof["version"]) is int and proof["version"] == 1
            and type(proof["attempt"]) is int and proof["attempt"] >= 0
            and type(proof["generation"]) is int and proof["generation"] > 0
            and proof["worker_id"] == worker.worker_id and proof["task_id"] == tid
            and re.fullmatch(r"t_[0-9a-f]{16}", tid) and proof["project"] == project
            and path == worker.work_root / "projects" / project / tid
            and hashlib.sha256(str(path).encode()).hexdigest() == proof["directory"]
            and proof["branch"] == f"ar/{project}-{tid}" and re.fullmatch("[a-f0-9]{40}", proof["sha"])
            and prep.SLUG_RE.fullmatch(proof["repo"]) and ".." not in proof["repo"])
    files = snapshot(policy, path)
    require(not policy.protected(path / STAGE) and Path(STAGE) not in files and Path("repo/.git") in files
            and (Path("outputs") not in files or stat.S_ISDIR(files[Path("outputs")][2])))
    check_outputs(path, proof, files)
    cache = managed.cache_for(worker.work_root, proof, path / "repo")
    wanted = verify(path / "repo", cache, proof, files)
    require(files == snapshot(policy, path), "running")
    return files, wanted, cache


LIBC = ctypes.CDLL(None, use_errno=True)


def atomic_move(fd, old, new, *, swap=False, dest_fd=None):
    # Linux RENAME_NOREPLACE / Darwin RENAME_EXCL. Both use 2 for exchange.
    move = getattr(LIBC, "renameat2", None) or getattr(LIBC, "renameatx_np", None)
    flags = 2 if swap else (1 if hasattr(LIBC, "renameat2") else 4)
    require(move and move(fd, os.fsencode(old), fd if dest_fd is None else dest_fd,
                          os.fsencode(new), flags) == 0, "unsafe_path")


def exchange(fd):
    # An older worker must see a complete checkout or a path conflict.
    atomic_move(fd, "repo", STAGE, swap=True)
    os.fsync(fd)


def prune(fd, parent, files, tracked, *, include_git=False):
    """Unlink only the preflight manifest. Session slim never descends into Git metadata."""
    for name in os.listdir(fd):
        if not include_git and parent == Path("repo") and name == ".git":
            continue
        item = parent / name
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        require(files.get(item) == stamp(st), "running")
        if stat.S_ISDIR(st.st_mode):
            sub = os.open(name, DIR, dir_fd=fd)
            try:
                require(os.path.samestat(st, os.fstat(sub)), "running")
                prune(sub, item, files, tracked, include_git=include_git)
            finally:
                os.close(sub)
            require(os.path.samestat(st, os.stat(name, dir_fd=fd, follow_symlinks=False)), "running")
            os.rmdir(name, dir_fd=fd)
        else:
            require(item in tracked, "dirty")
            # Claim an unpredictable, exclusive name first. A replacement
            # between stat and rename is retained, never unlinked by its old name.
            claimed = ".slim-" + secrets.token_hex(16)
            atomic_move(fd, name, claimed)
            moved = os.stat(claimed, dir_fd=fd, follow_symlinks=False)
            require(stamp(moved)[:-1] == stamp(st)[:-1] and moved.st_nlink == 1, "running")
            # A rename overwrites ctime. Recheck the bytes in case a concurrent
            # writer edited the same inode and restored its original mtime.
            expected = tracked[item]
            require(stat.S_ISSOCK(moved.st_mode) if expected == "socket" else digest(claimed, dir_fd=fd, blob=len(expected) == 40) == expected
                    and stamp(os.stat(claimed, dir_fd=fd, follow_symlinks=False)) == stamp(moved), "running")
            os.unlink(claimed, dir_fd=fd)
            del tracked[item]
        cleanup._add_removed(st)


def reclaim_checkout(policy, parent, path, before, files, manifest):
    with pace.steady():
        return _reclaim_checkout(policy, parent, path, before, files, manifest)


def _reclaim_checkout(policy, parent, path, before, files, manifest):
    """Only repo crosses the quarantine boundary. Never rename the task or its outputs."""
    checkout = {p: st for p, st in files.items() if p.is_relative_to("repo")}
    siblings = {p: st for p, st in files.items() if p not in checkout}
    original = checkout[Path("repo")]
    hold = ".ar-finished-" + secrets.token_hex(16)
    claimed = path.with_name(hold)
    os.mkdir(hold, 0o700, dir_fd=parent)
    identity = stamp(os.stat(hold, dir_fd=parent, follow_symlinks=False))
    with pinned_dir(parent, path.name, before) as task, pinned_dir(parent, hold, identity) as target:
        require(stamp(os.fstat(task)) == before, "running")
        require(stamp(os.stat("repo", dir_fd=task, follow_symlinks=False)) == original, "running")
        require(not identity[2] & 0o077 and os.fstat(target).st_uid == os.geteuid() and not os.listdir(target),
                "unsafe_path")
        atomic_move(task, "repo", "repo", dest_fd=target)
    # Close our own descriptors before the strict process checks on both sides.
    try:
        moved = snapshot(policy, claimed)
        current = moved.get(Path("repo"))
        require(current and current[:-1] == original[:-1], "running")  # rename changes ctime
        checkout[Path("repo")] = current
        require(moved == checkout and snapshot(policy, path) == siblings
                and stamp(path.lstat())[:2] == before[:2] and stamp(claimed.lstat())[:2] == identity[:2], "running")
    except Exception:
        # Before the first unlink, put the original checkout back if its slot is still free.
        with pinned_dir(parent, path.name, before) as task, pinned_dir(parent, hold, identity) as target:
            require(stamp(os.stat("repo", dir_fd=target, follow_symlinks=False))[:2] == original[:2], "running")
            atomic_move(target, "repo", "repo", dest_fd=task)
        os.rmdir(hold, dir_fd=parent)
        raise
    with pinned_dir(parent, hold, identity) as target:
        with pinned_dir(target, "repo", original) as fd:
            require(stamp(os.fstat(fd)) == current, "running")
            prune(fd, Path("repo"), checkout, manifest, include_git=True)
            require(not manifest and os.path.samestat(os.fstat(fd), (claimed / "repo").lstat()), "running")
        os.rmdir("repo", dir_fd=target)
        require(os.path.samestat(os.fstat(target), claimed.lstat()), "running")
    os.rmdir(hold, dir_fd=parent)
    return siblings


def remove_empty_task(parent, path, before, siblings):
    # Even if a writer arrived after the last snapshot, rmdir cannot remove its file.
    with pinned_dir(parent, path.name, before) as task:
        for name, entry in siblings.items():
            require(name in (Path("outputs"), Path(".ar-render")) and
                    stamp(os.stat(name, dir_fd=task, follow_symlinks=False)) == entry, "running")
            os.rmdir(name, dir_fd=task)
        require(os.path.samestat(os.fstat(task), path.lstat()), "running")
    os.rmdir(path.name, dir_fd=parent)


def remove_finished(policy, path, proof, confirmed, slug):
    """Only server-eligible, independent tasks. No sparse omissions enter the rescue-push path."""
    if policy.dry_run:
        return _remove_finished(policy, path, proof, confirmed, slug)
    with pace.deleting(path):
        return _remove_finished(policy, path, proof, confirmed, slug)


def _remove_finished(policy, path, proof, confirmed, slug):
    try:
        require(isinstance(proof, dict) and proof["task_id"] == path.name
                and re.fullmatch("t_[a-f0-9]{16}", path.name) and proof["repo"] == slug
                and re.fullmatch("[a-f0-9]{40}", confirmed or "") and proof["sha"] == confirmed
                and proof["checkout"]["sparse"] is True and proof["checkout"]["metadata"]
                and type(proof["pushed"]) is bool and proof["status"] in ("succeeded", "failed", "cancelled")
                and hashlib.sha256(str(path).encode()).hexdigest() == proof["directory"])
        project = proof["project"]
        require((path == policy.work / "projects" / project / path.name
                 and proof["branch"] == f"ar/{project}-{path.name}") or
                (path.parent == policy.work and project == "default" and proof["branch"] == f"ar/{path.name}"))
        before = stamp(path.lstat())
        files = snapshot(policy, path)
        other = next((name for name, entry in files.items() if name.parts[0] not in ("repo", "outputs")
                      and not (name == Path(".ar-render") and stat.S_ISDIR(entry[2]))), None)
        require(other is None, "dirty", f"{other}: beside the checkout")
        require( (Path("outputs") not in files or stat.S_ISDIR(files[Path("outputs")][2])), "dirty")
        if Path("repo") not in files and Path("outputs") in files:
            raise Keep("protected")
        require(Path("repo/.git") in files)
        keep_outputs = check_outputs(path, proof, files)
        repo = path / "repo"
        cache = managed.cache_for(policy.work, proof, repo)
        mirror, url = cache[:2]
        with exclusive(path.parent) as parent, prep.mirror_file_lock(mirror):
            managed.check_cache(cache)
            wanted = managed.audit(repo, mirror, url, confirmed, proof["branch"], proof["checkout"], files)
            if proof["pushed"]:
                published(mirror, url, proof)
                if Path("repo/.git/COMMIT_EDITMSG") in files:
                    message = managed.local(repo, "log", "-1", "--format=%B", confirmed)
                    saved = (repo / ".git/COMMIT_EDITMSG").read_bytes().rstrip(b"\n")
                    if proof.get("checkpoint") is True and message == salvage.WIP_MESSAGE:
                        # commit-tree did not open an editor. The file still describes the parent.
                        message = managed.local(repo, "log", "-1", "--format=%B", confirmed + "^")
                    require(saved == os.fsencode(message), "dirty")
            else:
                require(Path("repo/.git/COMMIT_EDITMSG") not in files, "dirty")
                managed.check_blobs(mirror, confirmed, proof["checkout"], wanted)
            manifest = {Path("repo") / name: oid for name, oid in wanted.items()}
            for name, entry in files.items():
                if name == SOCKET and stat.S_ISSOCK(entry[2]):
                    manifest[name] = "socket"
                elif name.is_relative_to(managed.DOT) and stat.S_ISREG(entry[2]):
                    manifest[name] = digest(path / name)
            require(files == snapshot(policy, path) and before == stamp(path.lstat()), "running")
            preview = policy.preview(repo if keep_outputs else path)
            if not preview:
                with cleanup_audit.removal(repo if keep_outputs else path, "checkout" if keep_outputs else "verified"):
                    siblings = reclaim_checkout(policy, parent, path, before, files, manifest)
                    if not keep_outputs:
                        require(snapshot(policy, path) == siblings, "running")
                        remove_empty_task(parent, path, before, siblings)
            if keep_outputs:
                # The caller counts whole task directories and their full preflight sizes.
                raise Keep("protected", "outputs/")
        policy.removed += 1
        return True
    except (prep.PrepError, salvage.GitError, KeyError, TypeError, AttributeError) as exc:
        raise Keep("unsafe_repo", f"{type(exc).__name__}: {salvage.summary(str(exc))[:160]}") from None


def release(policy, path, project_fd, before, plan, proof, deadline):
    with pace.steady(hurry=True):      # the server's word is good for 15 s; then the checkout is exchanged
        return _release(policy, path, project_fd, before, plan, proof, deadline)


def _release(policy, path, project_fd, before, plan, proof, deadline):
    files, wanted, cache = plan
    mirror, url = cache[:2]
    tracked = {Path("repo") / name: oid for name, oid in wanted.items()}
    with prep.mirror_file_lock(mirror):
        managed.check_cache(cache)
        published(mirror, url, proof)
        managed.check_blobs(mirror, proof["sha"], proof["checkout"], wanted)
        managed.check_cache(cache)
    require(snapshot(policy, path) == files and time.monotonic() < deadline, "running")
    task_fd = os.open(path.name, DIR, dir_fd=project_fd)
    try:
        require(os.path.samestat(os.fstat(task_fd), before) and os.path.samestat(before, path.lstat()), "running")
        with os.fdopen(os.open(STAGE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                               dir_fd=task_fd), "w") as marker:
            marker.write("session-slim-v1 " + proof["sha"] + "\n")
            marker.flush()
            os.fsync(marker.fileno())
            identity = os.fstat(marker.fileno())
        require(stamp(os.stat("repo", dir_fd=task_fd, follow_symlinks=False)) == files[Path("repo")], "running")
        exchange(task_fd)
    finally:
        os.close(task_fd)
    try:
        moved = snapshot(policy, path, exchanged=True)
        require(os.path.samestat(before, path.lstat()) and os.path.samestat(identity, (path / "repo").lstat())
                and moved[Path("repo")][:-1] == files[Path("repo")][:-1], "running")
        moved[Path("repo")] = files[Path("repo")]  # rename changes the directory's ctime
        require(moved == files, "running")
        fd = prep.directory_fd(path / STAGE)
        try:
            require(stamp(os.fstat(fd))[:2] == files[Path("repo")][:2], "running")
            with cleanup_audit.removal(path / "repo", "session_slimmed"):
                prune(fd, Path("repo"), files, tracked)
                require(not tracked, "running")
        finally:
            os.close(fd)
    except Exception:
        return "session_slim_partial"
    return "session_slimmed"


async def slim(worker, policy, path, proof):
    """Only called on an earlier change holds. An old server, missing evidence or a failed check keeps everything."""
    if policy.dry_run or path.name in worker.cleaning or path.name in worker.busy_dirs:
        return "session_slim_kept"
    worker.cleaning[path.name] = asyncio.Event()
    try:
        await pace.run(policy.check, path)
        before = await pace.run(path.lstat)
        plan = await pace.run(preflight, worker, policy, path, proof)
        with exclusive(path.parent) as fd:
            start = time.monotonic()
            r = await worker.post(f"/w/tasks/{path.name}/session-slim", {"worker_id": worker.worker_id, "proof": proof})
            require(r.status_code == 200 and time.monotonic() - start < 15 and
                    json.dumps(r.json().get("authorized"), sort_keys=True) == json.dumps(proof, sort_keys=True))
            # Cancelling an asyncio waiter does not stop the filesystem thread.
            # Keep the flock and the pinned descriptor until it actually returns.
            job = asyncio.create_task(pace.run(release, policy, path, fd, before, plan, proof, start + 15))
            try:
                return await asyncio.shield(job)
            except asyncio.CancelledError:
                await job
                raise
    except Exception as e:
        code = e.code if isinstance(e, Keep) else "unknown"
        if isinstance(e, (salvage.GitError, prep.PrepError)):
            code = "no_remote"
        if isinstance(e, pace.TimeUp):
            code = "not_reached"
        policy.why = code
        policy.note("session_slim_kept", e.detail if isinstance(e, Keep) and code == "unknown" and e.detail else code)
        return "session_slim_kept"
    finally:
        worker.cleaning.pop(path.name).set()


def restore_scope(task, mirror, url, paths):
    record = task["session_restore"]["checkout"]
    require(type(record["sparse"]) is bool)
    inherited = prep.validate_paths(record["paths"])
    require(list(inherited) == record["paths"])
    mode, _ = trust.task_mode(task)
    if "metadata" in record:
        require(record["trusted"] is (task.get("trusted") is True) and record["mode"] == mode)
    else:
        require(record == {"sparse": False, "paths": []})
    scope = prep.cache_scope(task, mode, task["work_subdir"])
    source = prep._marker(mirror, "ar-prep-source")
    require(source and record.get("source", source) == source)
    managed.cache_identity(mirror, url, scope, source)
    only = managed.checkout_only(record)
    require(only == prep.validate_paths(task.get("checkout_only"), only=True))
    return prep.validate_paths(tuple(dict.fromkeys((*inherited, *paths)))), only


def verify_restore(task, repo, branch, mirror, url, paths, receipt):
    pin = task["session_restore"]
    selected, only = restore_scope(task, mirror, url, paths)
    record = {"paths": list(selected), "sparse": pin["checkout"]["sparse"]}
    if only:
        record["only"] = list(only)
    files = snapshot(None, repo.parent)
    if receipt is not None:
        # The new branch and mirror path may legitimately differ from the parent.
        # Compare against the child's own seal, including between started and submit.
        require(managed.checkout_only(receipt) == only and receipt["paths"] == record["paths"]
                and receipt["sparse"] is record["sparse"]
                and receipt["source"] == prep._marker(mirror, "ar-prep-source"))
        record["metadata"] = receipt["metadata"]
    wanted = managed.audit(repo, mirror, url, pin["sha"], branch, record, files)
    managed.check_blobs(mirror, pin["sha"], record, wanted)
    require(files == snapshot(None, repo.parent), "running")
    return files


def restore(task, mirror, url, repo, branch, ctx, paths=()):
    """Restore to the new turn's private workdir. Do not reset or replace existing work."""
    try:
        pin = task["session_restore"]
        sha = pin["sha"]
        require(re.fullmatch("t_[a-f0-9]{16}", pin["parent"]) and pin["parent"] != task["id"]
                and re.fullmatch("[0-9a-f]{40}", sha) and sha == task["base_ref"]
                and not task.get("resume_commit") and task.get("session_key")
                and repo.parent.name == task["id"] and repo.parent.parent.name == task["project"]
                and task.get("work_subdir") == f"projects/{task['project']}/{task['id']}")
        with exclusive(repo.parent.parent):
            selected, only = restore_scope(task, mirror, url, paths)
            if not os.path.lexists(repo):
                prep.checkout(mirror, url, repo, sha, branch, ctx, checkout_paths=selected,
                              checkout_only=only or None, full=not pin["checkout"]["sparse"])
                require(ctx.checkout_receipt)
            verify_restore(task, repo, branch, mirror, url, paths, ctx.checkout_receipt)
            return {"commit": sha, "branch": branch, "base_ref": sha}
    except Exception:
        raise prep.PrepError("BAD_CHECKPOINT", "会话代码未能按原提交完整恢复，已保留现场") from None


async def authorized(worker, task, owner, phase):
    """Check before fetching and again before launch. A stale acknowledgment cannot change the scope."""
    try:
        pin = task["session_restore"]
        require(type(owner["attempt"]) is int and owner["attempt"] >= 0 and owner["leased_at"]
                and type(pin["generation"]) is int and pin["generation"] > 0
                and type(task.get("executor_lease", pin["generation"])) is int
                and task.get("executor_lease", pin["generation"]) == pin["generation"]
                and set(pin) == {"parent", "sha", "generation", "checkout"} and pin["sha"] == task["base_ref"])
        record = pin["checkout"]
        if "metadata" in record:
            require(record["trusted"] is (task.get("trusted") is True) and record["mode"] == trust.task_mode(task)[0])
        request = {**owner, **pin, "phase": phase, "project": task["project"], "repo": task["repo"]}
        expected = json.dumps(request, sort_keys=True)
        r = await worker.post(f"/w/tasks/{task['id']}/session-restore", request)
        return (r.status_code == 200 and r.json().get("confirmed") == pin["sha"]
                and json.dumps(r.json().get("authorized"), sort_keys=True) == expected)
    except Exception:
        return False


async def confirm_restore(worker, task, owner, repo, branch, mirror, url, receipt):
    try:
        paths = prep.requested_paths(task, sparse_prep.split_prefix(task)[1])
        with exclusive(repo.parent.parent):
            files = await asyncio.to_thread(verify_restore, task, repo, branch, mirror, url, paths, receipt)
            start = time.monotonic()
            if not await authorized(worker, task, owner, "start"):
                return False
            require(files == await asyncio.to_thread(snapshot, None, repo.parent), "running")
            await asyncio.to_thread(restore_scope, task, mirror, url, paths)
            return time.monotonic() - start < 15
    except Exception:
        return False
