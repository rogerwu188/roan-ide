"""Present only unsaved packets to the existing cleanup confirmation workflow."""
import asyncio
import hashlib
import json
import os
import stat
from pathlib import Path

from common import recovery_review as review
from worker import clean_policy, cleanup, cleanup_audit, cloud_cleanup, cloud_space, dedicated_guard, kept_outputs, task_preserve

ERRORS = (OSError, ValueError, KeyError, TypeError, cleanup.Keep)


def _slots(worker):
    for slot in task_preserve.packets(worker, "recovery"):
        yield slot, task_preserve.RECORD
    for slot in kept_outputs.slots(worker.work_root):
        yield slot, kept_outputs.RECORD


def _describe(slot, meta):
    """Bind the receipt, the complete file set and nanosecond change times to the confirmation."""
    record = slot / meta
    if not stat.S_ISREG(record.lstat().st_mode):
        raise cleanup.Keep("unsafe_path")
    data = json.loads(record.read_bytes())
    reason = data.get("reason")
    since = data.get("retry_since")
    # Legacy reasons have no retry clock. Give these packets a full automatic retry window.
    if (not reason or not isinstance(reason, str) or type(since) is not int
            or kept_outputs.time.time() - since < kept_outputs.DAY):
        return
    names = {p.name for p in slot.iterdir()}
    if names - {meta, "outputs", "code.bundle"} or ("code.bundle" in names) != bool(data.get("code")):
        raise cleanup.Keep("unsafe_path")
    lines, named, total = [], [], 0
    digest = hashlib.sha256()
    device = slot.stat().st_dev
    protected = cloud_space.own_secrets()
    for parent, dirs, files in os.walk(slot, onerror=cloud_space._fail_walk):
        dirs.sort()
        here = Path(parent)
        digest.update(os.fsencode(here) + str(cloud_space._stamp(here)).encode())
        for name in dirs:
            # Pre-upgrade slots have a private root but the original output
            # directories can have mode 0755.
            child = here / name
            st = child.lstat()
            if (not stat.S_ISDIR(st.st_mode) or st.st_dev != device or child.is_mount()
                    or not cleanup.inside(slot, child)):
                raise cleanup.Keep("unsafe_path")
        for name in sorted(files):
            file = here / name
            st = file.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_dev != device:
                raise cleanup.Keep("unsafe_path")
            digest.update(os.fsencode(file) + str(cloud_space._stamp(file)).encode())
            if file == record:
                continue
            total += st.st_size
            rel = file.relative_to(slot).as_posix()
            if (any(dedicated_guard.secret(part) for part in Path(rel).parts)
                    or any(value and value in rel for value in protected)):
                raise cleanup.Keep("protected")
            lines.append(f"{json.dumps(rel, ensure_ascii=False)} ({st.st_size} B)")
            named.append([rel.encode("utf-8", "replace").decode()[:review.NAME], st.st_size])
    if lines:
        due = None if data.get("final") == kept_outputs.REFUSED else data.get("next_retry")
        return (digest.hexdigest(), total, reason, lines, int(record.stat().st_mtime),
                (named, due if type(due) is int else None, data.get("final") == kept_outputs.REFUSED))


def entries(worker, *, only=None, fresh=False, uploading=None):
    """One live checklist entry per task, including retries and bundles. No historical alerts."""
    groups = {}
    cache = worker.__dict__.setdefault("_review_cache", {})
    seen = set()
    for slot, meta in _slots(worker):
        tid = cleanup.task_id_of(slot.name)
        if only and tid != only:
            continue
        seen.add(slot)
        try:
            stamp = cloud_space._stamp(slot / meta), cloud_space._stamp(slot)
            if fresh or cache.get(slot, (None,))[0] != stamp:
                item = _describe(slot, meta)
                if item:
                    cache[slot] = stamp, item
                else:
                    cache.pop(slot, None)
                    if uploading is not None:
                        uploading.add(tid)
                    continue
            groups.setdefault(tid, []).append((slot, cache[slot][1]))
        except ERRORS:
            if fresh:
                raise
    if not only:
        for old in cache.keys() - seen:
            del cache[old]
    for tid, items in sorted(groups.items()):
        parts = sorted(items)
        proof = hashlib.sha256()
        reasons, lines, size, at = [], [], 0, 0
        listed, due, final = [], [], True
        for slot, (digest, length, reason, files, mtime, (named, next_retry, refused)) in parts:
            listed += named
            final = final and refused
            if next_retry:
                due.append(next_retry)
            proof.update(digest.encode())
            if reason not in reasons:
                reasons.append(reason)
            lines.extend(files)
            size += length
            at = max(at, mtime)
        key = f"{review.PREFIX}{review.station(worker.worker_id)}/{tid}/{proof.hexdigest()}"
        text = "、".join(reasons) + "。未保存，确认后将永久删除。\n" + "\n".join(lines[:5])
        # For the page: what is still here, and when it is tried again. `action` is what older main sites read.
        row = dict(kind=review.KIND, path=key, bytes=size, mtime=at, action=text, files=listed[:review.FILES],
                   total=len(lines))
        if final:
            row["final"] = True
        if due:
            row["next_retry"] = min(due)
        if len(lines) > 5:
            row["count"] = len(lines)
        if len(text) > review.LIMIT:
            # Bound the heartbeat preview, not the manifest covered by the
            # authorization. Show the full count and scope in both UI prompts.
            row.update(action=text[:review.LIMIT - 1].rsplit("\n", 1)[0] + "\n…", count=len(lines))
        yield row, [slot for slot, item in parts]


def report(worker, previous):
    """Also cover sweeps in a separate process, background retries and worker restarts."""
    if not getattr(worker, "work_root", None) or not getattr(worker, "worker_id", None):
        return previous
    try:
        uploading = set()
        rows = [row for row, _ in entries(worker, uploading=uploading)]
    except (*ERRORS, RuntimeError, AttributeError):
        return previous
    ack = getattr(worker, "_review_ack", None)
    result = dict(previous or {})
    deep = dict(result.get("deep") or {})
    others = [r for r in deep.get("needs_confirm", []) if not str(r.get("path", "")).startswith(review.PREFIX)]
    # Send one empty snapshot on boot too. The preceding worker may have exited after the last unlink.
    if (not rows and not uploading and not ack and not getattr(worker, "_had_reviews", True)
            and len(others) == len(deep.get("needs_confirm", [])) and not deep.get("uploading")):
        return previous
    worker._had_reviews = True
    deep.setdefault("id", review.station(worker.worker_id) * 2)
    deep["needs_confirm"] = [*rows, *others]
    deep["uploading"] = len(uploading)
    result["deep"] = deep
    if ack:
        result["confirmed"] = ack
    return result


def acknowledged(worker, receipt):
    if receipt.get("confirmed") is getattr(worker, "_review_ack", None):
        worker.__dict__.pop("_review_ack", None)
    if getattr(worker, "_had_reviews", False) and not (receipt.get("deep") or {}).get("uploading") and not any(
            row.get("kind") == review.KIND for row in (receipt.get("deep") or {}).get("needs_confirm", [])):
        worker._had_reviews = False


def _remove(worker, tid, key, reserved):
    # Rebuild from private roots. Never pass a path supplied by the server to a deletion primitive.
    row, slots = next(entries(worker, only=tid, fresh=True), (None, []))
    if not row or row["path"] != key or slots != reserved:
        raise cleanup.Keep("dirty")
    for slot in slots:
        if clean_policy.opened(slot, strict=True):
            raise cleanup.Keep("running")
    current, paths = next(entries(worker, only=tid, fresh=True), (None, []))
    if current != row or paths != slots:
        raise cleanup.Keep("dirty")
    for slot in slots:
        with cleanup_audit.removal(slot, "waived"):
            cleanup._force_rmtree(slot)
        if slot.exists():
            raise cleanup.Keep("delete_failed")
        if slot.parent.name != kept_outputs.BASE:
            try:
                slot.parent.rmdir()
            except OSError:
                pass
    return row["bytes"]


async def confirm(worker, command):
    """Only a reserved, unchanged private payload of a finished task may be discarded."""
    key = command.get("path", "")
    if not key.startswith(review.PREFIX):
        return False
    if getattr(worker, "_review_ack", {}).get("request_id") == command["request_id"]:
        return True
    result = dict(path=key, request_id=command["request_id"], freed_bytes=0, status="已拒绝")
    match = review.ENTRY.fullmatch(key)
    locks = {}
    try:
        if not match or match[1] != review.station(worker.worker_id) or command.get("reviewed"):
            return True
        tid = match[2]
        row, slots = await asyncio.to_thread(lambda: next(entries(worker, only=tid, fresh=True), (None, [])))
        if not row or row["path"] != key:
            result["status"] = "文件清单已变化"
            worker._review_cache.clear()
            return True
        names = {tid, *(slot.name for slot in slots)}
        if any(name in worker.busy_dirs or name in worker.cleaning or name in getattr(worker, "running", {})
               or cloud_space._preparing(worker, dict(dir=name, native_ids=[])) for name in names):
            result["status"] = "任务正在使用"
            return True
        locks = {name: asyncio.Event() for name in names}
        worker.cleaning.update(locks)
        policy = cleanup.Policy(worker.work_root, worker.busy_dirs)
        facts = await cloud_cleanup.status(worker, policy, worker.work_root / tid)
        if cloud_cleanup.hold_reason(facts):
            result["status"] = "任务状态不允许删除"
            return True
        with cleanup_audit.sweep(worker, "confirmed"):
            amount = await asyncio.to_thread(_remove, worker, tid, key, slots)
        result.update(status="已删除", freed_bytes=amount)
    except Exception:
        result["status"] = "暂存文件未通过安全复查"
    finally:
        for name, lock in locks.items():
            worker.cleaning.pop(name, None)
            lock.set()
        worker._review_ack = result
    return True
