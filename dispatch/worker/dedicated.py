"""Only a live machine-type lease authorizes the out-of-workspace sweep."""
import asyncio
import hashlib
import os
import shutil
import stat
import time
import uuid
from pathlib import Path

from common import dedicated as words
from worker import cleanup_audit, dedicated_save, machine_type, pace, salvage
from worker.dedicated_files import UNCERTAIN, partition
from worker.dedicated_guard import Retain, Scope, mounts


def fingerprint(entries, changed_dirs=()):
    h = hashlib.sha256()
    for p in sorted(entries):
        # A sibling removal changes the parent directory's size and times, never its identity.
        stamp = entries[p][:3] if p in changed_dirs else entries[p]
        h.update(os.fsencode(p) + b"\0" + repr(stamp).encode())
    return h.hexdigest()


def plans(scope, root, guard, *, allocated=None):
    scope.idle(root, guard)
    entries, repos, _, _ = scope.inspect(root, allocated=allocated)
    ignored = set()
    for repo in repos:
        files = salvage.run(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-standard")
        ignored.update(repo / name for name in files.split("\0") if name)
    yield from partition(scope, root, entries, repos, ignored)


def classify_copy(scope, path, kind, entries, data, guard):
    if kind == words.CODE and dedicated_save.verified_copy(scope, path, entries[path], guard):
        return words.COPY, []
    return kind, data


def describe(path, kind, entries, data, store):
    size = sum(info[3] for info in entries.values() if stat.S_ISREG(info[2]))
    mtime = max(0, max(info[5] for info in entries.values()) // 10**9)
    if kind in UNCERTAIN:
        action = words.DECIDE if store and stat.S_ISREG(entries[path][2]) else words.UNCLEAR
    else:
        action = words.RESCUE if kind == words.REPO else words.MIGRATE if data else words.REMOVE
    types = sorted({p.suffix.lower() for p in data})
    group = hashlib.sha256(repr((kind, action, types)).encode()).hexdigest()[:32]
    mode = "once" if kind in UNCERTAIN else "auto"
    row = dict(path=str(path), bytes=size, mtime=mtime, kind=kind, action=action, mode=mode, group=group,
               status=words.ONCE if mode == "once" else words.LOW)
    return row


def execute(scope, root, path, row, expected, data, store, live, changed_dirs):
    repo = row["kind"] == words.REPO
    discard = row["action"] == words.DIRECT
    if discard and (row["mode"] != "once" or row["kind"] not in words.CLOUD
                    or row["status"] not in words.UPLOAD_ERRORS or data != [path]):
        raise Retain(words.CHANGED)

    def recheck():
        if not live():
            raise Retain(words.STOPPED)
        scope.boundaries = mounts()
        scope.check_base(scope.home if path.is_relative_to(scope.home) else scope.tmp)
        current = scope.inspect(path)[0]
        guard = scope.guard()
        if root != path:
            scope.idle(root, guard)
        scope.idle(path, guard, strict=True)
        if not live():
            raise Retain(words.STOPPED)
        return current

    entries = recheck()
    if fingerprint(entries, changed_dirs) != expected:
        raise Retain(words.REMAINING if changed_dirs else words.CHANGED)
    receipt = uuid.uuid4().hex
    if row["kind"] == words.COPY and not dedicated_save.verified_copy(scope, path, entries[path], scope.guard()):
        raise Retain(words.CHANGED)
    if repo:
        try:
            if dedicated_save.rescue(path, receipt, live, data):
                row["branch"] = f"ar/dedicated-{receipt}-rescue"
            else:
                row.update(kind=words.COPY, action=words.REMOVE)
        except Retain:
            raise
        except Exception:
            raise Retain(words.FAILED_GIT) from None
    if data and not discard:
        if not store:
            raise Retain(words.NO_STORAGE)
        try:
            store.save(data, entries, receipt, live)
        except Retain:
            raise
        except Exception as exc:
            raise Retain(dedicated_save.upload_failure(exc)) from None
    # Long operations can race new tasks, new mounts, edits, renewed service files or a revocation.
    if (data and not discard) or repo:
        if recheck() != entries:
            raise Retain(words.CHANGED)
        if data or "branch" in row:
            row["receipt"] = receipt
    before = shutil.disk_usage(path.parent).free
    try:
        with cleanup_audit.removal(path, words.DIRECT if discard else row["kind"], row["bytes"],
                                   receipt=row.get("receipt") if data and not discard else None,
                                   branch=row.get("branch")):
            scope.remove(path, entries, live)
    except OSError:
        raise Retain(words.FAILED_DELETE) from None
    finally:
        row["freed_bytes"] = max(0, shutil.disk_usage(path.parent).free - before)
    row.update(removed=1, status=words.DISCARDED if discard else
               words.SAVED if data or repo else words.DELETED)


def receipt(command):
    report = dict(id=uuid.uuid4().hex, at=int(time.time()), needs_confirm=[], measured=[], auto_freed=[])
    return dict(epoch=command["epoch"], previous=command.get("current"), report=report, accepted=[], identities={})


def sweep(scope, command, previous, live):
    """Automatic below the configured line. Unknown files and failed uploads require a single-file decision."""
    if not machine_type.valid(command) or not live() or scope.policy.dry_run:
        return
    result = receipt(command)
    report = result["report"]
    review = command.get("review") or {}
    # Never grant a waiver from scheduler-supplied paths or an old approval for the same class.
    # Keep the failed file identity locally across scans, including pagination and temporary holds.
    failures = result["failures"] = {}
    if previous and previous["epoch"] == command["epoch"]:
        failures.update(previous.get("failures", {}))
    selected = {}
    if (review and previous and review.get("id") == previous["report"]["id"] == command.get("current")
            and previous["epoch"] == command["epoch"]):
        selected = {r["path"]: r for r in previous["report"]["needs_confirm"]
                    if r["mode"] == "once" and r["path"] in review["paths"]}
        result["reviewed"] = review["id"]
    store = dedicated_save.configured(scope.home)
    if store:
        scope.reserved.extend(store.reserved)
    guard = scope.guard()
    # Rotate bounded reports so an early page of undecided rows cannot hide later classes.
    paths = list(scope.candidates())
    cursor, offset = (previous or {}).get("cursor", (0, 0))
    if cursor >= len(paths):
        cursor = offset = 0
    if review:
        paths.sort(key=lambda root: not any(Path(p).is_relative_to(root) for p in selected))
        cursor = offset = 0

    def retain(row, exc):
        row["status"] = str(exc) if isinstance(exc, Retain) else words.UNSAFE
        if len(report["measured"]) < words.LIMIT:
            report["measured"].append(row)

    def failed_file(row, token, reason):
        name = row["path"]
        if name not in failures:
            failures[name] = (token, row["kind"], reason, uuid.uuid4().hex)
        _, kind, reason, group = failures[name]
        row.update(mode="once", action=words.DIRECT, status=reason, kind=kind, group=group)

    def pending(row, token):
        result["identities"][row["path"]] = token
        report["needs_confirm"].append(row)

    def apply(root, path, row, expected, data, changed_dirs):
        try:
            if row["mode"] == "auto" and shutil.disk_usage(path.parent).free >= command["line"]:
                return
            execute(scope, root, path, row, expected, data, store, live, changed_dirs)
            report["auto_freed"].append(row)
            failures.pop(row["path"], None)
        except Exception as exc:
            if (isinstance(exc, Retain) and str(exc) in words.UPLOAD_ERRORS
                    and row["kind"] in words.CLOUD and data == [path]):
                failed_file(row, expected, str(exc))
                pending(row, expected)
            else:
                retain(row, exc)

    # Never put a network request in front of process data, even in a different root.
    # Keep only fingerprints and file names here, not entire checkout manifests.
    deferred = []
    for i, root in enumerate(paths[cursor:] + paths[:cursor]):
        if not live():
            report["partial"] = True
            break
        if len(str(root)) > 4096 or any(ord(c) < 32 or 0xd800 <= ord(c) <= 0xdfff for c in str(root)):
            continue
        try:
            items = list(plans(scope, root, guard))
        except Exception as exc:
            retain(dict(path=str(root)), exc)
            continue
        if review:
            items.sort(key=lambda item: str(item[0]) not in selected)
        for j, (path, kind, entries, data, changed_dirs) in enumerate(items):
            if not i and j < offset:
                continue
            # Reserve a confirmation slot for each possible upload failure.
            if (not live() or len(report["needs_confirm"]) + len(deferred) >= words.LIMIT
                    or len(report["auto_freed"]) + len(deferred) >= words.LIMIT):
                result["cursor"] = ((i + cursor) % len(paths), j)
                report["partial"] = True
                break
            name = str(path)
            if len(name) > 4096 or any(ord(c) < 32 or 0xd800 <= ord(c) <= 0xdfff for c in name):
                continue
            row = dict(path=name)
            try:
                kind, data = classify_copy(scope, path, kind, entries, data, guard)
                row = describe(path, kind, entries, data, store)
                token = fingerprint(entries)
                failure = failures.get(name)
                if failure and (failure[0] != token or kind not in words.CLOUD | UNCERTAIN):
                    del failures[name]
                    failure = None
                if failure:
                    failed_file(row, token, failure[2])
                    data = [path]  # Also covers a previously ambiguous file marked as a deliverable.
                elif data and not store:
                    if kind not in words.CLOUD:
                        raise Retain(words.NO_STORAGE)
                    failed_file(row, token, words.NO_STORAGE)
                if prior := selected.get(name):
                    if (prior["group"] != row["group"] or previous["identities"].get(name) != token
                            or prior["mode"] != row["mode"]):
                        raise Retain(words.CHANGED)
                    if row["mode"] == "once" and review["paths"] != [name]:
                        raise Retain(words.CHANGED)
                    if row["action"] == words.DECIDE and not isinstance(review.get("as_output"), bool):
                        raise Retain(words.CHANGED)
                    if review.get("as_output"):
                        if row["action"] != words.DECIDE or not store or len(selected) != 1:
                            raise Retain(words.CHANGED)
                        data = [p for p, info in entries.items() if stat.S_ISREG(info[2])]
                        row.update(kind=words.DATA, action=words.MIGRATE)
                    elif row["kind"] in UNCERTAIN:
                        row.update(kind=words.INTERMEDIATE, action=words.REMOVE)
                elif review or row["mode"] != "auto" or shutil.disk_usage(path.parent).free >= command["line"]:
                    pending(row, token)
                    continue
                expected = fingerprint(entries, changed_dirs) if changed_dirs else token
                if kind == words.REPO or data and row["action"] != words.DIRECT:
                    deferred.append((root, path, row, expected, data, changed_dirs))
                else:
                    apply(root, path, row, expected, data, changed_dirs)
            except Exception as exc:
                retain(row, exc)
        if report.get("partial"):
            break
    for item in deferred:
        apply(*item)
    return result


def request(worker):
    return dict(protocol=words.PROTOCOL, device=getattr(worker, "cleanup_device", None), **payload(worker))


def payload(worker):
    state = getattr(worker, "dedicated", None)
    if state and state.result and state.result["report"]["id"] != state.command.get("current"):
        return {k: v for k, v in state.result.items() if k not in ("identities", "cursor", "failures")}
    return {}


class Session:
    def __init__(self):
        self.result = None
        self.command = {}
        self.next_scan = 0
        self.expires = 0


def note(worker, reply, started):
    """Only called for the latest regular heartbeat. Missing settings revoke authority immediately."""
    command = machine_type.permission(worker, reply)
    if not command:
        prior = getattr(worker, "dedicated", None)
        if prior:
            prior.expires = 0
        if reply is not None or not prior:
            worker.dedicated = None
        return
    state = getattr(worker, "dedicated", None)
    if not state or command["epoch"] != state.command["epoch"]:
        state = worker.dedicated = Session()
    elif state.expires <= time.monotonic():
        # Reconnection may retry a receipt, but can never revive an interrupted removal.
        previous = state
        state = worker.dedicated = Session()
        state.result = previous.result
    state.command = command
    state.expires = started + 60


def run(worker, state):
    command = state.command

    def live():
        return (worker.dedicated is state and machine_type.active(worker) and state.command == command
                and not worker.maintenance_busy())

    if not live():
        return
    try:
        scope = Scope(Path.home(), worker.work_root, worker.state_dir, worker.tmp_busy_paths)
        with cleanup_audit.sweep(worker, "dedicated"):
            result = sweep(scope, command, state.result, live)
            if result:
                for key in ("measured", "needs_confirm"):
                    for row in result["report"][key]:
                        cleanup_audit.note(row["path"], "kept", row["status"], row.get("bytes"))
            return result
    except Exception as exc:
        result = receipt(command)
        result["report"]["measured"].append(dict(path=str(Path.home()),
                                                  status=str(exc) if isinstance(exc, Retain) else words.UNSAFE))
        return result


async def loop(worker, log):
    """Off the heartbeat path, serialized with both the regular sweep and deep confirmation."""
    while True:
        await asyncio.sleep(3)
        state = getattr(worker, "dedicated", None)
        if not machine_type.active(worker) or worker.maintenance_busy():
            continue
        if state.result and state.result["report"]["id"] != state.command.get("current"):
            continue  # retry the receipt until the scheduler has it
        if not state.command.get("review") and time.monotonic() < state.next_scan:
            continue
        try:
            async with worker.cleanup_scope():
                result = await pace.run(run, worker, state)
            if result:
                if worker.dedicated is state:
                    state.result = result
                    state.next_scan = time.monotonic() + 600
                for row in result["report"]["auto_freed"]:
                    log(f"专用机器清理：{row['status']} {row['path']}，{row['kind']}，"
                        f"{row['bytes']} 字节，释放 {row['freed_bytes']} 字节"
                        + (f"，保存编号 {row['receipt']}" if row.get("receipt") else ""))
                for row in result["report"]["measured"]:
                    log(f"专用机器清理：{row['path']}，{row['status']}")
                for row in result["report"]["needs_confirm"]:
                    if row["action"] == words.DIRECT:
                        log(f"专用机器清理：{row['path']}，{row['bytes']} 字节，{row['status']}，等待管理员确认")
        except Exception:
            log("专用机器清理：无法完成安全检查，保留文件")
            state.next_scan = time.monotonic() + 60
