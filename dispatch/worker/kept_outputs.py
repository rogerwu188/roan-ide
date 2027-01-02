"""Separate undelivered outputs from a finished checkout. A retry owns only its private outputs/."""
import asyncio
import json
import logging
import os
import stat
import time
from pathlib import Path

import httpx

from worker import attachments, cleanup, cleanup_audit, evict, pace, storage, storage_gate

DAY = 86400
BASE = ".kept-outputs"
RECORD = ".record.json"
CODE = "code.bundle"
NO_AREA = "NO_RESCUE_AREA"      # a main site that does not have one yet
STORAGE_WAIT = 600      # the longest wait after a storage failure the main site reported: it may be switched any time
CHECKS = 3              # content checks (size, manifest) that fail this often in a row will not pass later either
ADOPT_GAP, ADOPT_SOON = 3600, 300
ADOPTED = "adopted-outputs.json"

# What the server's answer means for the next attempt. Anything not named here is tried again.
FINAL = {"KEPT_SOURCE_MISMATCH", "KEPT_LEASE_UNVERIFIED", "KEPT_ENROLLMENT", "KEPT_TASK_TYPE", "KEPT_POOL_ACCESS",
         "KEPT_START_UNVERIFIED", "KEPT_BINDING_CHANGED", "NOT_YOUR_TASK", "TASK_DELETED", "TOO_LARGE", "BAD_SHA256",
         "RESCUE_PROJECT", "RESCUE_TASK_UNKNOWN"}
CHECKED = {"RESCUE_READBACK", "KEPT_PART_MISMATCH", "KEPT_ATTACHMENT_MISMATCH", "KEPT_RECEIPT_MISMATCH", "SIZE_MISMATCH"}
STORAGE = {"KEPT_SITE_CHANGED", "ORIGIN_UNREACHABLE", "UPLOAD_RESTART"}
# The task's own outputs do not take these files and never will: the rescue area does (server/rescue_area.py).
RESCUE = (FINAL - {"TOO_LARGE", "BAD_SHA256"}) | {"KEPT_SITE_CHANGED", "KEPT_NOT_FINISHED", "NOT_FOUND",
                                                 "DELIVERY_NOT_AVAILABLE"}
REFUSED = "rescue"      # record["final"]: the rescue area refused too. True, from older programs, is asked again


class Reason(str):
    """A text for people. kind: "final" (refused), "check" (content check), "storage", or None (try again)."""
    kind = code = None

    def __new__(cls, text, kind=None, code=None):
        self = super().__new__(cls, text)
        self.kind, self.code = kind, code
        return self


def due(facts):
    age = facts.get("finished_age_s")
    return (facts.get("status") in cleanup.TERMINAL and type(age) is int and age >= DAY
            and not facts.get("session_busy") and not (facts.get("session_latest") and "session_busy" not in facts))


def _event(policy, slot, action, reason):
    policy.output_events.append(dict(task=slot.name, action=action, reason=reason[:160]))
    policy.log(f"cleanup outputs: {slot.name} {action} {reason[:160]}")


def _private(root, path):
    info = path.lstat()
    return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077
            and cleanup.inside(root, path) and not path.is_mount())


def _check_tree(policy, out, *, saved=False):
    """Reject links, mounts and protected items. Checkouts need a successful Git rescue first."""
    if not cleanup.inside(policy.work, out) or not stat.S_ISDIR(out.lstat().st_mode) or out.is_mount():
        raise cleanup.Keep("unsafe_path")
    device = out.lstat().st_dev
    pending = [out]
    while pending:
        parent = pending.pop()
        with pace.scandir(parent) as entries:
            for e in entries:
                path = Path(e.path)
                info = e.stat(follow_symlinks=False)
                # The ZIP walker skips these even if other members were
                # confirmed. Do not discard a legacy slot on a partial digest.
                if (e.name in (".git", "pyvenv.cfg")
                        or stat.S_ISDIR(info.st_mode) and e.name in attachments.IGNORED_DIRS):
                    raise cleanup.Keep("outputs_repository")
                if e.name in cleanup.PROTECT_FLAGS or policy.protected(path) or info.st_dev != device:
                    raise cleanup.Keep("protected")
                if stat.S_ISDIR(info.st_mode) and not path.is_mount():
                    pending.append(path)
                elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise cleanup.Keep("unsafe_path")


def stage(policy, path, facts, *, saved=False):
    """Write the clock before the rename. A failed move never grants permission to release a checkout."""
    root, out = policy.work, path / "outputs"
    if policy.dry_run or not due(facts) or not cleanup.TASK.fullmatch(path.name):
        return False
    if evict.outputs_uploaded(path, facts):
        return False
    with pace.deleting(path):
        policy.idle(path)
        cleanup.strip_guard(policy, path, out)
        policy.check(out)
        _check_tree(policy, out, saved=saved)
        base, slot = root / BASE, root / BASE / path.name
        base.mkdir(mode=0o700, exist_ok=True)
        if not _private(root, base):
            raise cleanup.Keep("unsafe_path")
        slot.mkdir(mode=0o700)   # no overwriting an earlier attempt, even if its upload failed
        try:
            storage._save(slot / RECORD, dict(version=1, source=str(path), at=int(time.time())))
            policy.idle(path)
            if not cleanup.inside(root, out) or policy.protected(out):
                raise cleanup.Keep("unsafe_path")
            os.rename(out, slot / "outputs")
        except BaseException:
            (slot / RECORD).unlink(missing_ok=True)
            slot.rmdir()
            raise
    _event(policy, slot, "stored", "任务已结束满 24 小时，产物尚未全部交付")
    return True


def slots(root):
    base = root / BASE
    if not base.exists() or not _private(root, base):
        return []
    return sorted(p for p in base.iterdir() if cleanup.TASK.fullmatch(p.name) and _private(root, p))


def metadata(slot):
    meta = slot / RECORD
    if not stat.S_ISREG(meta.lstat().st_mode) or meta.lstat().st_size > 8192:
        raise ValueError
    return json.loads(meta.read_bytes())


def record(policy, slot):
    policy.idle(slot)
    data = metadata(slot)
    source = Path(data["source"])
    parts = source.relative_to(policy.work).parts
    if (data.get("version") != 1 or type(data["at"]) is not int or data["at"] <= 0 or ".." in parts
            or source.name != slot.name or not (len(parts) == 1 or len(parts) == 3 and parts[0] == "projects")):
        raise ValueError
    _check_tree(policy, slot / "outputs", saved=True)
    return data


def failure(reply, step):
    # Only known codes, never raw response bodies, presigned URLs or credentials.
    try:
        body = reply.json()
        detail = body.get("detail", body)
        code = detail.get("reason_code") or detail.get("error_code")
    except (AttributeError, TypeError, ValueError):
        code = None
    code = code if isinstance(code, str) else None
    why = {"KEPT_SOURCE_MISMATCH": "工作目录不符", "KEPT_LEASE_UNVERIFIED": "无法确认这台终端执行过任务",
           "KEPT_SITE_CHANGED": "云端存储位置已变化", "KEPT_ENROLLMENT": "无法核实原工位身份",
           "KEPT_TASK_TYPE": "此任务不支持补传", "KEPT_NOT_FINISHED": "任务尚未结束",
           "KEPT_POOL_ACCESS": "工位权限已变化", "KEPT_START_UNVERIFIED": "无法核实任务启动记录",
           "KEPT_TICKET_EXPIRED": "本次上传授权已失效", "KEPT_BATCH_FULL": "本批文件已满",
           "ATTACHMENT_EXPIRED": "本次上传授权已失效", "NOT_UPLOADING": "本次上传授权已失效",
           "KEPT_PART_MISMATCH": "云端文件清单不一致", "KEPT_ATTACHMENT_MISMATCH": "云端文件清单不一致",
           "NOT_UPLOADED": "仍有附件未确认", "SIZE_MISMATCH": "云端文件清单不一致",
           "KEPT_RECEIPT_MISMATCH": "云端文件清单不一致", "TASK_DELETED": "任务已删除",
           "NOT_FOUND": "找不到原任务或文件", "DELIVERY_NOT_AVAILABLE": "无法核实原任务记录",
           "KEPT_BINDING_CHANGED": "工位或执行批次已变化",
           "TOO_LARGE": "文件超过大小上限", "BAD_SHA256": "文件校验值无效",
           "RESCUE_MACHINE": "无法核实这台机器的身份", "RESCUE_PROJECT": "文件不属于这个项目",
           "RESCUE_TASK_UNKNOWN": "找不到这个任务", "RESCUE_NOT_YET": "任务尚未结束",
           "RESCUE_READBACK": "云端读回的内容不一致", "VERIFYING": "云端正在核对文件",
           "NOT_YOUR_TASK": "任务不归本机", "STORAGE_NOT_READY": "存储未开通",
           "STORAGE_CONFIG": "存储未配置", "STORAGE_UNREACHABLE": "存储暂时无法连接",
           "STORAGE_SCOPE": "没有存储权限", "UPLOAD_RESTART": "附件存储已切换，将重新上传",
           "ORIGIN_UNREACHABLE": "原存储暂时连不上"}.get(code)
    kind = ("final" if code in FINAL else "check" if code in CHECKED
            else "storage" if code and (code in STORAGE or code.startswith("STORAGE_")) else None)
    return Reason(f"{step} HTTP {reply.status_code}" + (f"（{why}）" if why else ""), kind, code)


def timeout_for(size):
    # Allow a slow uplink (128 KiB/s) in addition to connection, hashing and receipt time.
    return 300 + size // (128 << 10)


def backoff(data, reason, problem=None):
    """problem: the upload's own Reason, where `reason` is a longer text built from it."""
    now = int(time.time())
    kind = getattr(reason if problem is None else problem, "kind", None)
    failures = data.get("retry_count", 0) + 1
    delay = min(STORAGE_WAIT if kind == "storage" else 3600, 30 * 2 ** min(7, failures - 1))
    out = dict(data, reason=reason, retry_since=data.get("retry_since") or now,
               retry_count=failures, next_retry=now + delay)
    for key in ("storage", "final"):
        out.pop(key, None)
    out["checks"] = data.get("checks", 0) + 1 if kind == "check" else 0
    # Code that still waits for its push keeps the whole record in the queue.
    if (kind == "final" or out["checks"] >= CHECKS) and not data.get("code"):
        out["final"] = REFUSED      # refused, not unlucky: the files stay here, nobody asks again
    if storage_gate.DOWN in reason:
        out["storage"] = True       # not this file's fault: due as soon as any upload gets through again
    return out


def waiting(data, gate=None):
    if data.get("final") == REFUSED:
        return True
    if data.get("final"):       # an older program stopped before there was a rescue area
        return False
    if gate and data.get("storage"):
        if gate.blocked():
            return True
        if gate.proven:
            return False
    return data.get("next_retry", 0) > time.time()


async def upload(worker, slot, data, *, confirmed=None):
    """The task's own outputs first. What they refuse for good goes to the rescue area, where nothing of the task
    changes. None, or the Reason why something is still only here."""
    confirmed = {} if confirmed is None else confirmed
    reason = await _upload(worker, slot, data, confirmed)
    code, kind = getattr(reason, "code", None), getattr(reason, "kind", None)
    if not (code in RESCUE or kind == "check" and data.get("checks", 0) + 1 >= CHECKS):
        return reason
    rescued = await _upload(worker, slot, data, confirmed, rescue=True)
    return Reason(reason) if getattr(rescued, "code", None) == NO_AREA else rescued


async def save_code(worker, slot, data):
    """code.bundle, which no remote took, into the rescue area. None once the server read all of it back."""
    from worker import cloud_space
    file = slot / CODE
    row = (file.stat().st_size, None, None, await pace.run(cloud_space._sha256_file, file))
    if row[3] != data["code"]["sha"]:
        return Reason("救援文件校验不一致")
    return await _upload(worker, slot, data, {}, rescue=True, code=row)


async def _upload(worker, slot, data, confirmed, *, rescue=False, code=None):
    """Commit bounded batches. Only a receipt for every volume authorizes removal of an original.
    code: the inventory row of code.bundle, sent instead of the outputs."""
    from worker import recovery_stream, rescue_bundle
    tid, wid = cleanup.task_id_of(slot.name), worker.worker_id
    base = f"/w/tasks/{tid}"
    door, area = ("/rescue-area", "/rescue-area/") if rescue else ("/kept-outputs", "/folder-backfill/")
    claim = dict(worker_id=wid, workdir=data["source"], **(data.get("handoff") or {}))
    if rescue and data.get("project"):
        claim["project"] = data["project"]
    gate = storage_gate.of(worker)
    if gate.blocked():
        return Reason(storage_gate.DOWN, "storage")
    grant, done, complete, folders, errors = {}, [], {}, {}, []
    count = used = 0
    refused = [] if code else data.get("refused") or []     # left out of an adopted copy: the order must not look complete
    sent_any = False

    async def renew():
        nonlocal grant, count, used
        reply = await worker.post(base + door, claim)
        if reply.status_code != 200:
            reason = failure(reply, "救援区授权失败" if rescue else "补传授权失败")
            if rescue and reply.status_code == 404 and not reason.code:
                return Reason(reason, code=NO_AREA)
            return reason
        grant = reply.json()
        count = used = 0

    async def post(route, body):
        if pace.over():
            raise pace.TimeUp
        dest = base + area + grant["ticket"]
        response = await worker.post(dest + route.removeprefix(base), body)
        errors.clear()
        if response.status_code >= 400:
            errors.append(failure(response, "补传失败"))
        return response

    async def commit(more):
        problem = errors[-1] if errors else None
        report = dict(worker_id=wid, missing=int(more or bool(errors)) + len(refused),
                      reasons=(errors or refused)[:3],
                      more=more or bool(errors), folder_hashes=folders, uploaded_ids=[a["id"] for a in done])
        reply = await post(base + "/finish", report)
        if reply.status_code != 200 or not reply.json().get("ok"):
            return failure(reply, "补传确认失败")
        confirmed.update(complete)
        complete.clear()
        done.clear()
        folders.clear()
        if not more and not reply.json().get("complete"):
            return problem or "仍有附件未确认"

    if reason := await renew():
        return reason
    if code:
        baseline = {rescue_bundle.name_for(slot.name): code}
    else:
        baseline = await pace.run(attachments.output_baseline, slot, strict=True)
    if not baseline:
        return "没有可安全上传的文件"
    # Historical uploaded_hashes includes expired or deleted objects and is not a live receipt.
    ready = grant.get("ready_hashes", {})
    known = {sha for values in ready.values() for sha in values}
    trees = {digest for sha, digest in grant["folder_hashes"].items() if sha in known}
    # Same content already among the outputs of a task that succeeded: no second copy (the rescue area says which).
    formal = set() if code else set(grant.get("formal_hashes") or ())
    formal_trees = set() if code else set(grant.get("formal_trees") or ())
    limit = min(grant["limit"], grant.get("batch_bytes", grant["limit"]))
    if limit <= 0:
        return "存储未配置"
    names = set(baseline)
    with attachments.secret_scope():
        for name, row in sorted(baseline.items()):
            folder = row[0] is None
            if row[3] in (trees if folder else ready.get(name, ())) or row[3] in (formal_trees if folder else formal):
                confirmed[name] = row
                continue
            label = attachments.safe_local_name(name + ".zip", names) if folder else name
            stream = await pace.run(recovery_stream.Stream, slot / CODE if code else slot / "outputs" / name, folder,
                                    limit)
            try:
                volumes = len(stream.volumes)
                for index in range(volumes):
                    snap = recovery_stream.Volume(stream, index, limit)
                    target = label
                    if volumes > 1:
                        suffix = f".part{index + 1:04d}-of-{volumes:04d}"
                        target = label[:120-len(suffix)] + suffix
                    if snap.sha256 in ready.get(target, ()):
                        continue
                    if count and (count >= min(grant.get("batch_files", 20), 20)
                                  or used + snap.size > grant.get("batch_bytes", limit)):
                        if reason := await commit(True):
                            return reason
                        if reason := await renew():
                            return reason
                    count += 1
                    used += snap.size
                    try:
                        sent = await attachments.upload_outputs(
                            slot, post, tid, wid, limit, prepared=(target, snap),
                            checkpoint=grant.get("resume_parts", False), gate=gate)
                    except (attachments.AttachmentError, TimeoutError, asyncio.TimeoutError,
                            httpx.TransportError) as exc:
                        if getattr(exc, "storage", None):
                            errors[:] = [Reason(storage_gate.DOWN, "storage")]
                        elif not errors and isinstance(exc, attachments.AttachmentError) and not exc.transient:
                            # OUTPUT_UPLOAD without an answer of the main site: the storage said no to its own link.
                            errors.append(Reason("附件存储拒绝写入", "storage") if exc.code == "OUTPUT_UPLOAD"
                                          else Reason("文件未通过上传检查", "check"))
                        elif not errors:
                            errors.append("网关或网络错误")
                        problem = errors[-1]
                        if done:
                            await commit(True)
                        return problem
                    done.extend(sent)
                    sent_any = True
                    if folder and volumes == 1:
                        folders[snap.sha256] = row[3]
                complete[name] = row
            finally:
                stream.close()
    if refused and not sent_any:
        confirmed.update(complete)      # everything else had arrived before: nothing new to tell anybody
    elif reason := await commit(False):
        return reason
    if not code and await pace.run(attachments.output_baseline, slot, strict=True) != baseline:
        return "补传期间成果文件发生变化"
    return None


def prune_confirmed(policy, slot, before, confirmed):
    from worker import task_preserve
    with pace.deleting(slot):
        if not _private(policy.work, slot):
            raise cleanup.Keep("unsafe_path")
        record(policy, slot)
        task_preserve.prune(slot, before, confirmed)
        if (slot / "outputs").exists():
            return False
        (slot / RECORD).unlink()
        slot.rmdir()
        return True


async def retry(worker, policy, stats):
    from worker import cloud_space
    if policy.dry_run:
        return
    try:
        pending = await pace.run(slots, policy.work)
    except OSError as exc:
        policy.fail("kept_outputs", exc)
        return
    queue = policy.cursor.prioritize([slot.relative_to(policy.work).as_posix() for slot in pending])
    for relative in queue:
        slot = policy.work / relative
        if hasattr(policy, "retry_slots") and slot not in policy.retry_slots:
            continue
        if getattr(worker, "stopping", False):
            break
        if (slot.name in worker.busy_dirs or slot.name in worker.cleaning
                or slot.name in getattr(worker, "running", {})):
            continue
        if policy.overdue():
            policy.missed[relative] = "outputs"
            continue
        worker.cleaning[slot.name] = asyncio.Event()
        try:
            data = await pace.run(record, policy, slot)
            if waiting(data, storage_gate.of(worker)):
                continue
            stats["processed"] += 1
            before = await pace.run(cloud_space._inventory, slot / "outputs", [])
            confirmed = {}
            try:
                from worker import task_preserve
                size = await pace.run(task_preserve.size, slot)
                reason = await asyncio.wait_for(upload(worker, slot, data, confirmed=confirmed),
                                                timeout=policy.left(timeout_for(size)))
            except pace.TimeUp:
                raise
            except Exception as exc:
                reason = "补传失败 " + type(exc).__name__
            if reason:
                if confirmed and await pace.run(prune_confirmed, policy, slot, before, confirmed):
                    stats["removed"] += 1
                    _event(policy, slot, "uploaded", "本机暂存文件已全部确认")
                    continue
                updated = backoff(data, reason)
                _event(policy, slot, "pending", reason + ("，已停止重试，文件保留在本机" if updated.get("final") else ""))
                await pace.run(storage._save, slot / RECORD, updated)
                continue
            with cleanup.count_removed() as count:
                if not await cloud_space._upload_write(prune_confirmed, policy, slot, before, confirmed):
                    raise cleanup.Keep("dirty")
                stats["freed_bytes"] += count()
            stats["removed"] += 1
            _event(policy, slot, "uploaded", "主站已确认全部附件")
        except pace.TimeUp:
            policy.cursor.cut(relative)
            policy.missed[relative] = "outputs"
            policy.timed_out = True
        except (OSError, ValueError, KeyError, TypeError, cleanup.Keep, attachments.AttachmentError,
                attachments.TooLarge) as exc:
            _event(policy, slot, "pending", "保留目录无法安全处理 " + type(exc).__name__)
        finally:
            worker.cleaning.pop(slot.name).set()


async def sweep(worker, *, selected=None, log=None):
    """Also run after upgrade, without a disk alarm or any other cleanup being due."""
    from worker import task_preserve
    policy = cleanup.Policy(worker.work_root, worker.busy_dirs)
    if selected is not None:
        policy.retry_slots = selected
    if log:
        policy.log = log
    with cleanup_audit.sweep(worker, "quick"):
        await task_preserve.retry(worker, policy)
        with pace.phase(policy, "outputs") as stats:
            await retry(worker, policy, stats)
    return policy


def ready_slots(worker):
    from worker import task_preserve
    for items, read in ((task_preserve.packets(worker, "recovery"), task_preserve.read_packet),
                        (slots(worker.work_root), metadata)):
        for slot in items:
            try:
                data = read(slot)
                if not waiting(data, storage_gate.of(worker)) or task_preserve.old_previous(slot, data):
                    yield slot
            except (OSError, ValueError, TypeError, cleanup.Keep):
                continue


def pending(worker):
    return any(ready_slots(worker))


def _unsent(worker):
    """Task directories with files in outputs/ and no retry record -> {task id: path}. Of several attempts only the
    newest: an older one may hold what a later one replaced."""
    from worker import task_preserve
    known = {cleanup.task_id_of(s.name) for s in task_preserve.packets(worker, "recovery")}
    known |= {cleanup.task_id_of(s.name) for s in slots(worker.work_root)}
    newest = {}
    for path in cleanup.candidates(worker.work_root):
        tid, _, turn = path.name.partition("-retry-")
        if task_preserve.managed(worker.work_root, path):
            newest[tid] = max(newest.get(tid, (-1, path)), (int(turn or 0), path))
    return {tid: path for tid, (_, path) in sorted(newest.items()) if tid not in known and cleanup.local_outputs(path)}


def _names_until(path, end):
    """-> (items of outputs/ as they were when the task ended, {later changed ones: why they stay}). A later turn
    may have worked in this directory."""
    from worker import output_handoff
    out, names, late = path / attachments.OUT_DIR, [], {}
    for name in sorted(os.listdir(out)):
        if name == ".DS_Store" or name in attachments.IGNORED_DIRS:
            continue
        try:
            changed = any(st and max(st.st_mtime, st.st_ctime) > end for _, st in output_handoff._walk(out / name))
        except OSError:
            changed = False     # take() finds out again and says so
        if changed:
            late[name] = "任务结束后又有改动，未自动补传"
        else:
            names.append(name)
    return names, late


def _ledger(worker):
    from worker import cloud_space
    path = cloud_space.state_dir(worker) / ADOPTED
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        data = {}
    return path, data if isinstance(data, dict) else {}


async def adopt(worker, log=logging.info):
    """Queue what finished tasks still have in outputs/ though the main site lacks it and no retry record exists:
    an older program gave up on the spot, or the files could not be put aside. Independent of the checkout, whose
    Git state only matters for deleting it. The originals stay. -> number of tasks queued"""
    from worker import output_handoff
    found = await pace.run(_unsent, worker)
    book, seen = await pace.run(_ledger, worker)
    seen = {name: at for name, at in seen.items() if (worker.work_root / name).is_dir()}
    queued, ids = 0, list(found)
    for start in range(0, len(ids), 250):
        asked = time.time()
        reply = await worker.post("/w/tasks/status", dict(worker_id=worker.worker_id, ids=ids[start:start + 250]))
        if reply.status_code == 404:
            return queued
        reply.raise_for_status()
        for tid, facts in (reply.json().get("tasks") or {}).items():
            path, age = found.get(tid), facts.get("finished_age_s")
            if (path is None or facts.get("status") not in cleanup.TERMINAL or type(age) is not int
                    or facts.get("outputs") != "pending" or facts.get("session_busy") is not False):
                continue
            key = path.relative_to(worker.work_root).as_posix()
            if seen.get(key) == facts["finished_at"]:
                continue        # once per run: what was left out then is left out for good
            if worker.stopping or worker.cleanup_held():
                return queued
            if any(name in group for name in (tid, path.name)
                   for group in (worker.busy_dirs, worker.cleaning, getattr(worker, "running", {}))):
                continue
            worker.cleaning[path.name] = asyncio.Event()
            try:
                names, late = await pace.run(_names_until, path, asked - age + 1)
                kept = []
                if names:
                    kept, _ = await asyncio.to_thread(output_handoff.take, worker, path.name, path, names, {},
                                                      adopted=late)
                seen[key] = facts["finished_at"]
                await pace.run(storage._save, book, seen)
                if kept:
                    queued += 1
                    log(f"cleanup outputs: {path.name} queued {len(kept)} 项成果未送达主站，已排队补传")
            except (OSError, cleanup.Keep, attachments.AttachmentError, attachments.TooLarge) as exc:
                log(f"cleanup outputs: {path.name} not queued ({type(exc).__name__})")
            finally:
                worker.cleaning.pop(path.name).set()
    return queued


async def loop(worker, log=logging.info):
    scan = 0.0
    while not worker.stopping:
        if time.monotonic() >= scan and not worker.cleanup_held():
            scan = time.monotonic() + ADOPT_SOON
            try:
                await adopt(worker, log)
                scan = time.monotonic() + ADOPT_GAP
            except Exception as exc:
                logging.warning("cleanup: undelivered outputs not looked at (%s)", type(exc).__name__)
        try:
            if not worker.cleanup_held() and await pace.run(pending, worker):
                # Snapshot completed handoffs under the cleanup lock. Network I/O only holds
                # per-task reservations, so another sweep can release unrelated directories.
                async with worker.cleanup_scope():
                    selected = await pace.run(lambda: set(ready_slots(worker)))
                if selected and not worker.stopping and not worker.cleanup_held():
                    await sweep(worker, selected=selected, log=log)
        except Exception as exc:
            logging.warning("cleanup: recovery scan deferred (%s)", type(exc).__name__)
        await asyncio.sleep(30)
