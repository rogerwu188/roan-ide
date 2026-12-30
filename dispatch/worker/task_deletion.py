"""Retryable removal of scheduler-owned copies. Never run git, a shell or a process action."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

from common import exec_model_report, session_usage
from worker import cleanup, cloud_space, homecache, input_cache, kept_outputs, machine_type, outbox, usage_backfill, wb_history

TASK = re.compile(r"t_[0-9a-f]{16}")
SESSION = re.compile(r"s_[0-9a-f]{16}")
PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
NAMED = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")


def _check(ok):
    if not ok:
        raise ValueError("unsafe task cleanup")


def _paths(root, job, *, transcript=False):
    _check(TASK.fullmatch(job["task_id"]) and PROJECT.fullmatch(job["project"]))
    project = root / "projects" / job["project"]
    paths = set()
    if job.get("shared"):
        _check(job["shared"] == job["task_id"] and job["shared"] not in job["directories"])
    for name in job.get("chain", ()) if transcript else job["directories"]:
        if SESSION.fullmatch(name):
            proof = job.get("session_digest")
            _check(proof and wb_history.HEX64.fullmatch(proof) and name == "s_" + proof[:16])
            paths.add(root / name)
        else:
            _check(TASK.fullmatch(name) and (transcript or name == job["task_id"]))
            for parent in (root, project):
                paths.add(parent / name)
                if parent == root or cleanup.inside(root, parent):
                    paths.update(p for p in parent.glob(name + "-retry-*") if cleanup.TASK.fullmatch(p.name))
    if not transcript and (named := job.get("named")):
        _check(NAMED.fullmatch(named) and ".." not in named and not named.lower().startswith(("t_", "s_")))
        key = f"ps:{job['project']}/{named}"
        _check(hashlib.sha256(key.encode()).hexdigest() == job.get("session_digest"))
        paths.add(project / named)
    return paths


def _drop(base, path, guard):
    if not os.path.lexists(path):
        return
    _check(cleanup.inside(base, path) and guard.allows(path, base) and not path.is_mount())
    before = path.lstat()
    _check(not stat.S_ISLNK(before.st_mode))
    # Pin every parent. A checkout can be renamed or replaced by a symlink after validation.
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    fd = os.open(base, flags)
    try:
        for component in path.parent.relative_to(base).parts:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        if stat.S_ISDIR(before.st_mode):
            for parent, dirs, _ in os.walk(path, followlinks=False, onerror=_raise):
                _check(not any((Path(parent) / name).is_mount() for name in dirs))
        _check(os.path.samestat(before, os.stat(path.name, dir_fd=fd, follow_symlinks=False)))
        if stat.S_ISDIR(before.st_mode):
            cleanup._force_rmtree(path.name, dir_fd=fd, full=path)
        else:
            os.unlink(path.name, dir_fd=fd)
    finally:
        os.close(fd)


def _raise(error):
    raise error


def _session_matches(path, fingerprints):
    if not fingerprints:
        return False
    with path.open("rb") as stream:
        for line in stream.read(cleanup.SESSION_HEAD).splitlines()[:200]:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if not isinstance(item, dict):
                continue
            payload = item.get("payload")
            native = (payload.get("id") if item.get("type") == "session_meta" and isinstance(payload, dict)
                      else item.get("sessionId"))
            if isinstance(native, str):
                return hashlib.sha256(native.encode()).hexdigest() in fingerprints
    return False


def _sessions(home, root, paths, job, guard):
    # The native id alone is not an ownership proof. Use the cwd recorded by the executor.
    chain = _paths(root, job, transcript=True)
    _check(all(cleanup.inside(root, p) for p in chain))
    bases = {home / rel for rel in cleanup.SESSION_BASES}
    if home == Path.home():
        bases.update({exec_model_report.codex_home() / "sessions", session_usage.claude_home() / "projects"})
    for base in bases:
        if not base.exists():
            continue
        _check(not base.parent.is_symlink() and cleanup.inside(base.parent, base))
        for parent, _, files in os.walk(base, topdown=False, onerror=_raise):
            for name in files:
                path = Path(parent) / name
                if not name.endswith(".jsonl") or not stat.S_ISREG(path.lstat().st_mode):
                    continue
                cwd = cleanup.session_cwd(path)
                if not cwd:
                    continue
                directory = Path(os.path.normpath(cwd))
                if (any(directory.is_relative_to(p) for p in paths)
                        or (any(directory.is_relative_to(p) for p in chain)
                            and _session_matches(path, job.get("native")))):
                    side = path.with_suffix("")
                    if side.is_dir():
                        _drop(base, side, guard)
                    _drop(base, path, guard)


def _shared(root, job, guard):
    """Never discard a checkout used by a surviving turn. Only remove verified files."""
    if not job.get("shared"):
        return
    _check(TASK.fullmatch(job["shared"]))
    folder = root / "projects" / job["project"] / job["shared"]
    _check(cleanup.inside(root, folder))
    stamp = root / ".wb-owners" / folder.name
    if (cleanup.inside(root, stamp) and stamp.is_file() and stamp.stat().st_size < 128
            and stamp.read_text() == job["owner"] + "/" + job["task_id"]):
        _drop(root, folder / "outputs", guard)
        _drop(root, stamp, guard)
    # Bytes alone do not prove ownership in a shared checkout. Keep unlabelled copies.
    for archive in folder.glob(".prior-*"):
        if not cleanup.inside(root, archive) or not archive.is_dir():
            continue
        if archive.name.startswith(".prior-" + job["task_id"] + "-"):
            _drop(root, archive / "outputs", guard)


def _history(root, job, guard):
    scope = job.get("scope")
    if not scope:
        return
    _check(wb_history.HEX64.fullmatch(scope))
    folder = root / wb_history.CACHE / scope
    if folder.exists():
        _check(cleanup.inside(root, folder))
        ledger = wb_history._ledger(folder, scope)
        for sha in job["hashes"]:
            if sha in ledger:
                _drop(root, folder / sha, guard)
                del ledger[sha]
        wb_history._write_ledger(folder, scope, ledger)


def _journal(worker, job, guard):
    for item in outbox.pending(worker):
        record = outbox.load_completion(worker, item)
        if record and record[0] == job["task_id"]:
            outbox.acknowledge(worker, record[2])
    if job["items"]:
        with outbox.directory(worker) as fd:
            for item in job["items"]:
                _check(outbox.ITEM.fullmatch(item))
                try:
                    os.unlink(item, dir_fd=fd)
                except FileNotFoundError:
                    pass
    for state in cloud_space.all_states(worker):
        turns = [*state.get("history", ()), state]
        removed = [t for t in turns if t.get("task") == job["task_id"]]
        if not removed:
            continue
        _check((state.get("project") or "default") == job["project"])
        name = state["dir"]
        base = cloud_space.state_dir(worker)
        keep = [t for t in turns if t.get("task") != job["task_id"]]
        caches = {t.get("cache", name) for t in keep}
        for turn in removed:
            cache = turn.get("cache", name)
            if cache not in caches:
                _drop(base, cloud_space._tmp(worker, cache), guard)
        # Frozen loose objects are shared by digest among unacknowledged turns of this directory.
        pending = cloud_space._tmp(worker, "pending:" + name)
        pinned = {it.get("sha256") for t in keep for it in t.get("items") or ()}
        if not keep:
            _drop(base, pending, guard)
        else:
            for t in removed:
                for item in t.get("items") or ():
                    sha = item.get("sha256")
                    if sha and sha not in pinned and wb_history.HEX64.fullmatch(sha):
                        _drop(base, pending / sha, guard)
        # Published history is just a receipt. Preserve pending generations if the head is deleted.
        if state in removed:
            keep = [t for t in keep if not t.get("ready")]
        if keep:
            head = keep.pop()
            head["history"] = keep
            cloud_space.save_state(worker, head)
            cloud_space._pending(worker, head)
        else:
            _drop(base, cloud_space._state_file(worker, name), guard)
            worker.__dict__.get("_cloud_pending", {}).pop(name, None)


def erase(worker, job, home=None):
    root = Path(worker.work_root)
    _check(root.is_dir() and root.absolute() == root.resolve())
    paths = _paths(root, job)
    guard = homecache.Guard(homecache.in_use_snapshot())
    for path in paths:
        _check(cleanup.inside(root, path) and guard.allows(path, root))
    if machine_type.active(worker) and sys.platform != "darwin":
        _sessions(home or Path.home(), root, paths, job, guard)
    _shared(root, job, guard)
    for path in paths:
        _drop(root, path, guard)
        if not cleanup.TASK.fullmatch(path.name):
            continue
        _drop(root, root / ".wb-owners" / path.name, guard)
        # A task tombstone is not a cloud receipt. Leave private recovery packets to the uploader.
        slot = root / kept_outputs.BASE / path.name
        if (cleanup.inside(root, slot) and not os.path.lexists(slot / kept_outputs.RECORD)
                and not os.path.lexists(slot / "outputs")):
            _drop(root, slot, guard)
        archives = root / ".evidence-archive"
        if archives.is_dir():
            _check(cleanup.inside(root, archives))
            for item in archives.glob(path.name + "-*.tar.gz"):
                if re.fullmatch(re.escape(path.name) + r"(?:-render)?-\d{8}T\d{6}-\d+\.tar\.gz", item.name):
                    _drop(root, item, guard)
    for lease in job.get("leases", ()):
        for adapter in ("codex", "claude_code", "gemini"):
            _drop(root, usage_backfill._binding(root, job["task_id"], lease, adapter), guard)
    for sha in job["hashes"]:
        _check(wb_history.HEX64.fullmatch(sha))
        cache = root / input_cache.DIR
        if cache.exists():
            _check(cleanup.inside(root, cache))
            with input_cache.lock(cache, sha, lambda: _check(False)):
                for name in (sha, sha + ".part"):
                    _drop(root, cache / name, guard)
    _history(root, job, guard)
    _journal(worker, job, guard)


async def run(worker, jobs):
    for job in jobs:
        try:
            paths = await asyncio.to_thread(_paths, worker.work_root, job)
            names = {p.name for p in paths} | {job["task_id"]}
            names.update(job.get("chain", ()))
            if job.get("shared"):
                names.add(job["shared"])
            if names.intersection(worker.busy_dirs) or names.intersection(worker.cleaning):
                continue
            locks = cloud_space._locks(worker)
            if (any(cloud_space._reading(worker, {"dir": n}) for n in names)
                    or any(locks[k].locked() for n in names for k in (n, ("upload", n)) if k in locks)):
                continue
            if any(names.intersection(active) for active, _ in getattr(worker, "_cloud_preparing", {}).values()):
                continue
            for name in names:
                worker.cleaning[name] = asyncio.Event()
            try:
                await asyncio.to_thread(erase, worker, job)
            finally:
                for name in names:
                    worker.cleaning.pop(name).set()
            await worker.post("/w/tasks/cleanup-complete", {"worker_id": worker.worker_id, "ticket": job["ticket"]})
        except Exception:
            # No acknowledgement. The scheduler retains the ticket across restarts and failover.
            continue


def receive(worker, jobs):
    if jobs and (not (active := getattr(worker, "_task_cleanup", None)) or active.done()):
        worker._task_cleanup = asyncio.create_task(run(worker, jobs))
