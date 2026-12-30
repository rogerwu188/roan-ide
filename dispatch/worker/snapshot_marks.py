"""The marks that hold a directory while its last work snapshot is not confirmed (<work root>/.state/snapshot-pending).

12-30, a shared machine: ten marks up to five days old kept the directories of finished tasks as "running". A mark was
only ever removed by the coroutine that had made it, after a completion the server had just accepted. A killed or
restarted worker, a completion delivered later from the journal, a duplicate or refused completion, an order that went
on elsewhere, a failed last save and an unlink that failed all left it behind for good.

Now whoever finds a mark asks the server. Only "the task has ended and no snapshot waits for another machine" takes it
away. Everything else, no answer included, keeps it with the reason. Its age never matters."""
import asyncio
import json
import os
import re
import stat
import uuid
from pathlib import Path

from common import cleanup_text
from worker import clean_policy, cleanup, pace

BATCH = 200
RELEASE_S = 15      # the next cleanup asks again: a slow server must not hold the slot of an ended order
NAME = re.compile("[0-9a-f]{64}")


def write(root, workdir, tid):
    """A new file every time: whoever checks an older one can tell that an order has started since."""
    marker = clean_policy.snapshot_marker(root, workdir)
    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = marker.parent / ("." + uuid.uuid4().hex)
    try:
        with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "w") as out:
            json.dump({"task": tid, "dir": workdir.relative_to(root).as_posix()}, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, marker)
    finally:
        tmp.unlink(missing_ok=True)
    return marker


def stamp(st):
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size


def read(marker):
    """(identity, content) of one mark. Those of earlier versions are empty."""
    with os.fdopen(os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        data = f.read(8193)
    if not data:
        return stamp(st), {}
    try:
        row = json.loads(data)
        if cleanup.TASK.fullmatch(row["task"]) and isinstance(row["dir"], str):
            return stamp(st), row
    except (ValueError, KeyError, TypeError):
        pass
    return stamp(st), None


def drop(marker, seen):
    """Remove exactly the mark that was checked. One that an order has renewed meanwhile goes back in place."""
    aside = marker.parent / ("." + uuid.uuid4().hex)
    try:
        os.rename(marker, aside)
    except FileNotFoundError:
        return True
    if stamp(aside.lstat()) == seen:
        aside.unlink()
        return True
    try:
        os.link(aside, marker, follow_symlinks=False)
    except FileExistsError:
        pass            # renewed once more: that one holds the directory
    aside.unlink()
    return False


def found(root):
    """[(mark, directory or None, identity, ids of the tasks to ask about, reason it cannot be asked)]"""
    folder = root / ".state" / "snapshot-pending"
    try:
        marks = [folder / n for n in sorted(os.listdir(folder)) if NAME.fullmatch(n)]
    except FileNotFoundError:
        return []
    if not marks:
        return []
    dirs = {clean_policy.snapshot_marker(root, p): p for p in
            [*cleanup.candidates(root), *(p for p in root.iterdir() if not p.name.startswith("."))]}
    rows = []
    for marker in marks:
        path = dirs.get(marker)
        try:
            seen, row = read(marker)
        except FileNotFoundError:
            continue
        except OSError:
            rows.append((marker, path, None, (), "unreadable"))
            continue
        if row and path is None:
            named = root / row["dir"]
            if ".." in Path(row["dir"]).parts or clean_policy.snapshot_marker(root, named) != marker:
                row = None
            else:
                path = named
        ids = set()
        if row:
            ids.add(cleanup.task_id_of(row["task"]))
        if path is not None and cleanup.TASK.fullmatch(path.name):
            ids.add(cleanup.task_id_of(path.name))      # an order can go on in the directory of an earlier one
        rows.append((marker, path, seen, tuple(sorted(ids)), "unreadable" if row is None or not ids else None))
    return rows


def verdict(facts):
    """None: ended, and the server says that nothing waits for a handoff. Else a key of SNAPSHOT_WHY."""
    if not isinstance(facts, dict):
        return "unknown"
    if facts.get("status") in ("leased", "running"):
        return "running"
    if facts.get("status") not in cleanup.TERMINAL or facts.get("snapshot_waiting"):
        return "waiting"
    return None if facts.get("snapshot_waiting") is False else "unanswered"


async def ask(worker, policy, ids):
    """{task id: facts, None for one the server does not know}. An id that is missing was not answered."""
    out = {}
    for start in range(0, len(ids), BATCH):
        part = ids[start:start + BATCH]
        try:
            data = await worker.task_status(policy, [Path(tid) for tid in part])
            if data is None:
                continue
            tasks, unknown = data.get("tasks") or {}, data.get("unknown") or ()
            out.update({tid: tasks.get(tid) for tid in part if tid in tasks or tid in unknown})
        except Exception:       # no connection, an error status, not JSON: nothing was confirmed
            continue
    return out


async def settle(worker, policy, only=None):
    """Checks the marks (only: those of one directory or task id) with the server and removes the confirmed ones.
    -> {directory: key of SNAPSHOT_WHY} of what stays, also in policy.snapshot_held for the report."""
    root = Path(worker.work_root)
    held = policy.__dict__.setdefault("snapshot_held", {})
    try:
        rows = await pace.run(found, root)
    except OSError:
        return held             # clean_policy.snapshot_pending holds the directories by itself
    if only is not None:
        rows = [r for r in rows if r[1] == only or only in r[3]]
    ids = sorted({tid for r in rows if not r[4] for tid in r[3]})
    facts = await ask(worker, policy, ids) if ids else {}
    for marker, path, seen, tids, why in rows:
        whys = [why] if why else [verdict(facts[t]) if t in facts else "failed" for t in tids]
        why = next((w for w in ("running", "waiting", "failed", "unknown", "unanswered", "unreadable") if w in whys), None)
        if why is None and policy.dry_run:
            why = "check"
        if why is None:
            try:
                if not await asyncio.to_thread(drop, marker, seen):
                    why = "running"
            except OSError:
                why = "stuck"
        if path is None:
            continue
        if why:
            held[path] = why
            if why == "failed" and not policy.dry_run and only is None and await pace.run(path.is_dir):
                # The round may end right here for the same reason: its report must have said why.
                await pace.run(cleanup.finished_keep, policy, "snapshot_pending", count=False, path=path)
        else:
            held.pop(path, None)
            policy.log(f"cleanup: {path.name}: 任务已结束，无待续做的进度，解除快照保护")
    return held


async def release(worker, log, only):
    """After a completion the server did not take the usual way, or one delivered later. Never raises."""
    if not hasattr(worker, "task_status"):
        return
    try:
        policy = cleanup.Policy(Path(worker.work_root))
        policy.log = log
        await asyncio.wait_for(settle(worker, policy, only), RELEASE_S)
    except Exception as exc:
        log(f"snapshot protection retained ({type(exc).__name__})")


def reason(policy, path):
    """The sentence for the report."""
    held = getattr(policy, "snapshot_held", None) or {}
    for p in (path, *path.parents):
        if p in held:
            return cleanup_text.SNAPSHOT_WHY[held[p]]
    return None
