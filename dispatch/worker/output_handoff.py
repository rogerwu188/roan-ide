"""Hand the outputs a finished task could not upload in time to the background retry (task_preserve.packets).

The packet is a private copy, so the task can end, its slot is free and a later turn may reuse the directory. The
originals stay: they are only ever removed by the ordinary cleanup, which asks the server first."""
import os
import shutil
import stat
import time
import uuid
from pathlib import Path

from adapters.base import own_secrets, scan_patterns, secret_scope
from worker import attachments as att, clean_policy, cleanup, cloud_space, dedicated_guard, storage, task_preserve

STAGING = ".new-"
STALE_S = 86400
SUSPECT = "疑似含凭据，未上传"
UNREADABLE = "没有权限或无法读取"


class Refused(Exception):
    pass


def foreground_seconds():
    """How long a finished task tries to deliver its outputs itself. Small files then come with its result."""
    try:
        return max(1, int(os.getenv("AGENT_RUNTIME_OUTPUT_FOREGROUND_SECONDS", "20")))
    except ValueError:
        return 20


def _name_ok(rel):
    parts = Path(rel).parts
    return not (any(dedicated_guard.secret(p) or clean_policy.REAL.search(p) for p in parts)
                or any(value and value in rel for value in own_secrets()))


def _walk(top):
    """-> (relative path, None for a directory). The same entries an ordinary folder upload leaves out are left out."""
    st = top.lstat()
    if stat.S_ISREG(st.st_mode):
        yield Path(top.name), st
        return
    if not stat.S_ISDIR(st.st_mode) or top.name in att.IGNORED_DIRS:
        return

    def fail(exc):
        raise exc

    for parent, dirs, files in os.walk(top, onerror=fail):
        here = Path(parent)
        if "pyvenv.cfg" in files:
            dirs.clear()
            continue
        dirs[:] = sorted(d for d in dirs if d not in att.IGNORED_DIRS and not (here / d).is_symlink())
        yield here.relative_to(top.parent), None
        for name in sorted(files):
            st = (here / name).lstat()
            if name != ".git" and not stat.S_ISLNK(st.st_mode):
                yield (here / name).relative_to(top.parent), st


def _read(path, st, sink=None):
    """Pass over one file, looking for credentials. With a sink it is copied in the same pass."""
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise Refused(UNREADABLE)
    secrets, overlap = scan_patterns()
    tail = b""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        if not os.path.samestat(st, os.fstat(src.fileno())):
            raise Refused(UNREADABLE)
        for block in iter(lambda: src.read(att.MB), b""):
            window = tail + block
            if dedicated_guard.credential(window) or any(value in window for value in secrets):
                raise Refused(SUSPECT)
            tail = window[-max(128, overlap):]
            if sink:
                sink.write(block)


def _copy(path, st, dest):
    try:
        with os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            _read(path, st, out)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        dest.unlink(missing_ok=True)
        raise


def _sweep_staging(base):
    """Copies cut off by a crash. Their originals were never touched."""
    for old in base.glob(STAGING + "*"):
        if not old.is_symlink() and time.time() - old.lstat().st_mtime > STALE_S:
            shutil.rmtree(old, ignore_errors=True)


@secret_scope()
def take(worker, tid, workdir, names, lease, *, movable=False, adopted=None):
    """-> (names now waiting for the background upload, {name: why it stays in the task's directory}).
    movable: a directory of this task alone. Its files are moved when there is no room for a second copy.
    adopted: found after the task had ended (kept_outputs.adopt): {item left out before: why}. The record says it."""
    out = Path(workdir) / att.OUT_DIR
    if out.is_symlink() or not cleanup.inside(worker.work_root, out):
        raise cleanup.Keep("unsafe_path")
    base = task_preserve.private(cloud_space.state_dir(worker), "recovery")
    _sweep_staging(base)
    plan, refused = {}, dict(adopted or {})
    for name in dict.fromkeys(names):
        try:
            plan[name] = list(_walk(out / name))
        except OSError:
            refused[name] = UNREADABLE
    total = sum(st.st_size for rows in plan.values() for _, st in rows if st)
    moving = False
    try:
        att._room(base, total)
    except att.AttachmentError:
        if not movable or out.stat().st_dev != base.stat().st_dev:
            raise
        moving = True
    unique = uuid.uuid4().hex
    # A copy becomes visible to the retry only when it is whole. A move is visible at once: each rename is whole,
    # and the packet may be the only place where the file is.
    folder = task_preserve.private(base, unique if moving else STAGING + unique)
    kept = []
    try:
        slot = task_preserve.private(folder, tid)
        target = task_preserve.private(slot, att.OUT_DIR)
        record = dict(version=1, source=str(workdir), at=int(time.time()), code=None, handoff=dict(lease))
        storage._save(slot / task_preserve.RECORD, record)
        for name, rows in plan.items():
            placed = False
            for rel, st in rows:
                if not _name_ok(str(rel)):
                    refused[name] = SUSPECT
                    continue
                if any(not _name_ok(str(p)) for p in rel.parents if p.parts):
                    continue
                try:
                    if st is None:
                        task_preserve.private(target, *rel.parts)
                    elif moving:
                        _read(out / rel, st)
                        task_preserve.move(out / rel, target, rel)
                        placed = True
                    else:
                        _copy(out / rel, st, task_preserve.private(target, *rel.parts[:-1]) / rel.name)
                        placed = True
                except Refused as exc:
                    refused[name] = str(exc)
                except PermissionError:
                    refused[name] = UNREADABLE
            if placed:
                kept.append(name)
            elif (target / name).is_dir():
                if name in refused or len(rows) == 0:
                    shutil.rmtree(target / name)
                else:
                    kept.append(name)   # an empty folder is an output too
        if not kept:
            shutil.rmtree(folder)
        elif not moving:
            if adopted is not None and refused:
                said = [("已隐藏文件名" if why == SUSPECT or not _name_ok(name) else name) + "，" + why for name, why in refused.items()]
                storage._save(slot / task_preserve.RECORD, dict(record, refused=said[:20]))
            os.rename(folder, base / unique)
    except BaseException:
        if not moving:
            shutil.rmtree(folder, ignore_errors=True)
        raise
    return kept, refused
