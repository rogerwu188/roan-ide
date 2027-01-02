"""Disk pressure can shorten local retention, never the proof that the work is safe."""
import asyncio
import os
import re
import subprocess
from pathlib import Path

import httpx

from common import disk_goal
from worker import clean_policy, cleanup, cloud_space as cloud, evict, pace, project_cleanup, salvage, task_preserve
from worker.clean_policy import Keep

EMPTY = "CLOUD_READY_EMPTY"
RESCUE_FAILURES = {"rescue_upload", "rescue_verify", "rescue_pack"}
UNVERIFIED = {"CLOUD_GIT_BASE_UNVERIFIED", "CLOUD_SOURCE_UNVERIFIED", "CLOUD_GIT_UNVERIFIED",
              "CLOUD_SOURCE_CHANGED", "CLOUD_SNAPSHOT_EMPTY", EMPTY, "NOT_YOUR_TASK", "salvage:protected",
              "unpushed_kept", "salvage:unpushed_kept"}
REBUILDABLE = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
PROOF_FIELDS = ("finished_at", "receipt", "repo", "outputs", "uploaded_hashes", "ready_hashes", "folder_hashes",
                "previous_hashes")


def blocked(job):
    if not job:
        return None
    if job.get("ready") and job.get("items") in ([], None):
        return EMPTY
    return job.get("blocked") or job.get("build_blocked")


def pressure(root):
    free, total = cleanup.disk_room(root)
    return free < max(cloud.low_free_bytes(), disk_goal.target(total))


def largest(policy, paths):
    """Completed storage measurements first. For a cold start sample without a whole-tree walk."""
    def estimate(path):
        size = policy.sizes.get(path)
        if size is not None:
            return size
        total = 0
        for folder in (path, path / "outputs", path / "repo/.git/objects/pack", path / "repo"):
            if not cleanup.inside(policy.work, folder):
                continue
            try:
                with os.scandir(folder) as entries:
                    for i, entry in enumerate(entries):
                        if i >= 256:
                            break
                        if entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            total += st.st_size if st.st_nlink == 1 else 0
            except OSError:
                continue
        return total

    # A large directory that stalled last time must not starve the ones the
    # round missed. Within each group process the biggest directories first.
    def priority(path):
        key = policy.rel(path)
        size = estimate(path)
        # The index is a cheap proxy for the number of worktree entries to verify.
        # Prefer the faster checkout when two directories are the same size.
        try:
            index = path / "repo/.git/index"
            cost = index.lstat().st_size if cleanup.inside(policy.work, index) else 0
        except OSError:
            cost = 0
        return policy.cursor.slow(key), policy.cursor.rank(key), -size, cost

    return sorted(paths, key=priority)


def release_order(worker, policy, paths):
    # What frees space soonest always goes first, whatever the last round was stopped at: its progress is kept
    # apart from this order. Within a group the pending list goes on in its order, without sampling sizes again.
    pending, fresh = [], []
    for path in paths:
        (pending if policy.rel(path) in policy.cursor.ranks else fresh).append(path)
    pending.sort(key=lambda path: policy.cursor.rank(policy.rel(path)))
    worker._cloud_full = False
    with pace.step("sizing"):
        paths = pending + (largest(policy, fresh) if fresh else [])
    # Apply across the entire queue before the 250-task status requests. A large
    # payload is expensive to inspect even when its upload is deferred.
    complete = {s["workdir"] for s in cloud.all_states(worker) if s.get("workdir")
                and s.get("ready") and s.get("items") and not s.get("released")}
    clean = set()
    try:
        base = cloud.state_dir(worker, readonly=True)
        folder = base / "clean-checkouts"
        if cleanup.inside(base, folder):
            clean = set(os.listdir(folder))
    except OSError:
        pass

    def group(path):
        key = policy.rel(path)
        if policy.cursor.slow(key) or policy.cursor.refused(key):
            return 3        # did not fit into its time twice, or was looked at and kept within the last hours
        if path.name in clean or str(path) in complete:
            return 0
        if policy.cursor.tries(key):
            return 3        # already had its time once: those not looked at yet come first
        out = path / "outputs"
        try:
            if cleanup.inside(policy.work, out) and out.is_dir():
                with os.scandir(out) as entries:
                    if next(entries, None):
                        return 2
        except OSError:
            return 2
        return 1

    paths.sort(key=group)
    return paths


def reclaim_caches(worker, policy, path, job):
    """Only disposable, ignored caches. Never walk attachments or outputs as build trees."""
    repo = path / "repo"
    if not (repo / ".git").is_dir() or not cleanup.inside(policy.work, repo / ".git"):
        return
    policy.check(path)
    policy.trusted(repo)
    before = cloud._inventory(path, [])
    held = policy.withhold(path, [repo])
    policy.inspect(path, checkout=[repo], held=held)
    ignored = project_cleanup.git(repo, "ls-files", "--others", "--ignored", "--exclude-standard",
                                  "--directory", "-z", local_only=True)
    victims = []
    for rel in ignored.split("\0"):
        item = repo / rel
        if (not rel.endswith("/") or item.name not in REBUILDABLE
                or not cleanup.inside(repo, item) or any(f.is_relative_to(item) for f in held.stay)):
            continue
        if project_cleanup.git(repo, "--literal-pathspecs", "ls-files", "-z", "--", rel, local_only=True):
            continue
        if any(any((Path(base) / name).is_symlink() for name in dirs + files)
               or any(not generated((Path(base) / name).relative_to(repo)) for name in files)
               for base, dirs, files in os.walk(item, onerror=cloud._fail_walk)):
            continue
        if not project_cleanup.git(repo, "--literal-pathspecs", "ls-tree", "-z", "HEAD", "--", rel, local_only=True):
            victims.append(item)
    if (not victims or before != cloud._inventory(path, []) or not owned(worker, path, job)
            or cloud.load_state(worker, path.name) != job or cloud._release_guards(worker, path, policy, True)):
        return
    for item in victims:
        if cleanup.inside(repo, item) and item.is_dir() and not item.is_symlink():
            cleanup._force_rmtree(item)


async def recover_space(worker, policy, path, facts):
    """An ENOSPC affects one writer. Start with trees already retired and reproducible files."""
    worker._cloud_full = True
    policy.note("cloud_full", f"{path.name}: 磁盘已满，先清理已备份目录和缓存")
    if not getattr(policy, "cloud_recovered", False):
        policy.cloud_recovered = True
        await pace.run(evict.leftovers, policy)
    name = path.name
    upload = cloud._lock(worker, ("upload", name))
    if (name in worker.busy_dirs or name in worker.cleaning or hold_reason(facts)
            or not hasattr(worker, "task_status") or upload.locked() or cloud._lock(worker, name).locked()):
        return
    worker.cleaning[name] = asyncio.Event()
    try:
        async with upload, cloud._lock(worker, name):
            job = cloud.load_state(worker, name)
            if owned(worker, path, job) and not hold_reason(await status(worker, policy, path)):
                await cloud._upload_write(reclaim_caches, worker, policy, path, job)
    finally:
        worker.cleaning.pop(name).set()


def hold_reason(facts):
    if facts == task_preserve.orphan():
        return None
    if not facts or facts.get("status") not in cleanup.TERMINAL:
        return "not_finished" if facts else "unknown_task"
    if facts.get("session_busy") is not False:
        return "session_busy"
    return None


async def status(worker, policy, path):
    with pace.step("status"):
        data = await worker.task_status(policy, [path])
    tid = cleanup.task_id_of(path.name)
    facts = ((data or {}).get("tasks") or {}).get(tid)
    if facts is None and tid in ((data or {}).get("unknown") or ()):
        return task_preserve.orphan()
    return facts


def local_objects(dot):
    """Only the objects physically present in this task, never those in a borrowed mirror."""
    objects = dot / "objects"
    if objects.is_symlink():
        raise Keep("unsafe_repo")
    names = set()
    for folder in objects.iterdir():
        if folder.is_symlink():
            raise Keep("unsafe_repo")
        if re.fullmatch("[0-9a-f]{2}", folder.name):
            for p in folder.iterdir():
                pace.tick()
                if not re.fullmatch("[0-9a-f]{38}", p.name):
                    raise Keep("unverifiable")
                names.add(folder.name + p.name)
        elif folder.name == "pack":
            for pack in folder.iterdir():
                if pack.suffix == ".pack":
                    names.update(cleanup._idx_oids(pack.with_suffix(".idx"), 20))
    return names


def local_commits(repo, *, reader=None, dot=None):
    """Also cover commits whose refs *and* reflogs disappeared."""
    names = local_objects(dot or repo / ".git")
    if not names:
        return set()
    info = project_cleanup.git(reader or repo, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                               local_only=True, stdin="".join(n + "\n" for n in names))
    commits = set()
    for line in info.splitlines():
        name, kind = line.split()
        if kind not in ("commit", "tree", "blob", "tag"):
            raise Keep("unverifiable")
        names.remove(name)
        if kind == "commit":
            commits.add(name)
    if names:
        raise Keep("unverifiable")
    return commits


def missing_commits(repo, verified, *, include_refs, local=None):
    """Subtract the verified ancestry in one walk, including any local commits with no refs."""
    if local is None:
        local = local_commits(repo)
    if not local and not include_refs:
        return False
    revisions = "".join(c + "\n" for c in local) + "".join("^" + t + "\n" for t in verified)
    refs = ("--all", "--reflog", "HEAD") if include_refs else ()
    return bool(project_cleanup.git(repo, "rev-list", "-1", *refs, "--stdin",
                                    local_only=True, stdin=revisions))


def check_snapshot_history(repo):
    """Salvage covers HEAD, refs and reflogs. Unreferenced commits aren't in its bundle."""
    if not os.path.lexists(repo / ".git"):
        return
    if not (repo / ".git").is_dir() or (repo / ".git").is_symlink() or repo.is_symlink():
        raise Keep("unsafe_repo")
    if missing_commits(repo, salvage.tips(repo), include_refs=False):
        raise Keep("unpushed_kept")


def generated(file):
    """Only recognizable cache entries. A draft placed beside a cache must survive."""
    parts = file.parts
    if "__pycache__" in parts[:-1]:
        return file.suffix == ".pyc"
    if not REBUILDABLE.intersection(parts[:-1]):
        return False
    if file.name in {"CACHEDIR.TAG", ".gitignore"}:
        return True
    if ".pytest_cache" in parts[:-1]:
        return file.name in {"README.md", "nodeids", "lastfailed", "stepwise"}
    if ".mypy_cache" in parts[:-1]:
        return file.name.endswith((".data.json", ".meta.json", ".db"))
    return ".ruff_cache" in parts[:-1] and file.name.isdigit()


async def reclaim(worker, policy, path, facts, *, low):
    try:
        return await _reclaim(worker, policy, path, facts, low=low)
    except salvage.Deferred as exc:
        if not exc.no_room:
            cleanup.hold(policy, path, exc.code, exc.detail)
            return exc.code
    except Keep as exc:
        cleanup.hold(policy, path, exc.code, exc.detail)
        if exc.code in RESCUE_FAILURES:
            from common.cleanup_text import KEPT
            policy.notes.insert(0, dict(code=exc.code, detail=f"{path.name} {KEPT[exc.code]}"))
            del policy.notes[20:]
        if exc.detail and exc.code == "unknown":
            policy.note(exc.code, exc.detail)
        return exc.code
    except salvage.GitError as exc:
        if "no space left" not in str(exc):
            return "git_error"
    except (ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError,
            httpx.HTTPError, cloud.CloudRefused) as exc:
        policy.note("unverifiable", f"{path.name} 无法核实文件，下轮重试（{type(exc).__name__}）")
        return "unverifiable"
    except OSError as exc:
        if not clean_policy.disk_full(exc):
            policy.note("unverifiable", f"{path.name} 无法核实文件，下轮重试（{type(exc).__name__}）")
            return "unverifiable"
    if low:
        try:
            await recover_space(worker, policy, path, facts)
        except (Keep, *clean_policy.ERRORS, httpx.HTTPError, salvage.GitError, cloud.CloudRefused):
            pass
    return "cloud_full"


def owned(worker, path, job):
    return (task_preserve.managed(worker.work_root, path) and (not job or
            job.get("workdir") == str(path) and not cloud._busy(worker, job) and not cloud._preparing(worker, job)))


def continuable(facts):
    return not facts.get("orphan") and (type(facts.get("finished_age_s")) is not int or evict.continuable(facts))


async def _reclaim(worker, policy, path, facts, *, low):
    if task_preserve.reserved(worker, path.name) or path.name in worker.cleaning:
        return "running"
    if not hasattr(worker, "task_status"):
        # Legacy archive clients have no scheduler status API. Only the existing
        # checked publication and release sequence is available to them.
        if not cloud.active(worker) or facts and (
                facts.get("status") not in cleanup.TERMINAL or facts.get("session_busy")):
            return "unknown_task"
        ready, _ = await cloud.ensure_ready(worker, path, cleanup.task_id_of(path.name))
        if ready and await cloud.release_verified(worker, path, policy):
            return None
        return "cloud_pending"
    if facts is None:
        facts = await status(worker, policy, path)
    if reason := hold_reason(facts):
        return reason
    from worker import machine_type
    if machine_type.tasks_only(worker) and facts.get("orphan"):
        return "unknown_task"
    if cleanup.expire_due(facts):
        labels = {path.name, cleanup.task_id_of(path.name)}
        policy.idle_labels = {n for n in labels & worker.busy_dirs if not task_preserve.reserved(worker, n)}
    else:
        policy.idle_labels = set()
    await task_preserve.run(worker, policy, path, facts)
    return None
