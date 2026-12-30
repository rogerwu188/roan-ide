"""usage_backfill_v1, worker side: report models and token counts of this machine's own
recently finished runs that the server still lists as unpriced (server/usage_backfill.py).

Only the reports built by common/session_usage.scan travel: task / part / executor lease ids the server sent,
a status, model names and integers. A server without the endpoints (404 / 405) switches the loop off.
"""
import asyncio
import hashlib
import os
import random
import time
from pathlib import Path

from common import exec_model_report, session_usage

INTERVAL_SECONDS = float(os.environ.get("AGENT_RUNTIME_USAGE_BACKFILL_SECONDS") or 1800)
FIRST_DELAY_SECONDS = 120
BATCH = 4


def _binding(root, task_id, lease, adapter):
    key = hashlib.sha256(f"{task_id}/{lease}/{adapter}".encode()).hexdigest()
    return Path(root) / ".ar-meta" / "usage" / key


def bind(root, task_id, lease, adapter, session) -> bool:
    """Local only. A requeue or machine change can precede /complete and task_resume."""
    if not isinstance(session, str) or not session_usage._SESSION.fullmatch(session):
        return False
    try:
        path = _binding(root, task_id, lease, adapter)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # A kill during a retry must not truncate the last good binding.
        # An abandoned temporary file is covered by the same age-based prune.
        tmp = path.with_name(os.urandom(32).hex())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(session)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def prune(root, max_age: float = 7 * 86400) -> int:
    """Remove bindings of runs that finished long ago: one small file per metered task would otherwise stay
    in <work root>/.ar-meta/usage for ever."""
    folder = Path(root) / ".ar-meta" / "usage"
    if folder.parent.is_symlink() or folder.is_symlink() or not folder.is_dir():
        return 0
    cutoff = time.time() - max_age
    removed = 0
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if len(entry.name) != 64 or any(c not in "0123456789abcdef" for c in entry.name):
                    continue
                try:
                    if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                        from worker import cleanup_audit
                        cleanup_audit.unlink(Path(entry.path), "expired")
                        removed += 1
                except OSError:
                    continue
    except OSError:
        pass
    return removed


def _local(candidate, root):
    if root and isinstance(candidate, dict):
        try:
            path = _binding(root, candidate["task_id"], candidate["executor_lease"], candidate["adapter"])
            if not path.is_symlink() and path.stat().st_size <= 64:
                session = path.read_text()
                if session_usage._SESSION.fullmatch(session):
                    return dict(candidate, session=session)
        except (OSError, UnicodeError, KeyError):
            pass
    return candidate


def local_session(root, task_id, lease, adapter):
    return _local(dict(task_id=task_id, executor_lease=lease, adapter=adapter), root).get("session")


def scan_all(candidates, *, codex_home: Path, claude_dir: Path, root=None, busy=None) -> list:
    reports = []
    for candidate in candidates if isinstance(candidates, list) else []:
        if busy and busy():
            break
        try:
            local = _local(candidate, root)
            report = session_usage.scan(local, codex_home=codex_home, claude_dir=claude_dir, busy=busy)
            peer = candidate.get("previous") if isinstance(candidate, dict) else None
            if report and local is not candidate and isinstance(peer, dict) and local["adapter"] == "codex":
                prior = _local(dict(peer, adapter="codex", session=None), root)
                if prior.get("session") == local["session"]:
                    report["previous_lease"] = peer["executor_lease"]
        except Exception:
            report = None   # one unreadable file never stops the others; nothing about it is sent
        if report:
            reports.append(report)
    return reports


async def once(worker, *, codex_home=None, claude_dir=None, allow_busy=False):
    """One pass. Returns ok | more | idle_skip | unsupported | error, or the seconds after which to ask again."""
    def defer():
        return bool(getattr(worker, "stopping", False) or (not allow_busy and getattr(worker, "running", None)))

    if defer():
        return "idle_skip"
    wid = getattr(worker, "worker_id", None)
    if not wid:
        return "error"
    options = dict(worker_id=wid, by_request=True, thread_windows=True)
    r = await worker.post("/w/usage-backfill/candidates", options)
    if r.status_code in (404, 405):
        return "unsupported"
    if r.status_code != 200:
        return "error"
    answer = r.json() or {}
    candidates = answer.get("candidates") or []
    if not candidates:
        later = answer.get("retry_after")   # too many ask at once
        if type(later) is int and later > 0:
            return min(later, INTERVAL_SECONDS)
        return "ok"
    # One lease per pass under load. Yield in the reader, never on the
    # event loop or by changing priority on a shared pool thread.
    limit = 1 if getattr(worker, "running", None) else BATCH
    checks = 0

    def stop_scan():
        nonlocal checks
        if allow_busy and getattr(worker, "running", None):
            checks += 1
            if checks % 128 == 0:
                time.sleep(.005)
        return defer()

    reports = await asyncio.to_thread(
        scan_all, candidates[:limit], busy=stop_scan, root=getattr(worker, "work_root", None),
        codex_home=codex_home or exec_model_report.codex_home(),
        claude_dir=claude_dir or session_usage.claude_home())
    if defer():
        return "idle_skip"
    if reports:
        r = await worker.post("/w/usage-backfill/report", dict(options, reports=reports))
        if r.status_code in (404, 405):
            return "unsupported"
        if r.status_code != 200:
            return "error"
        if len(reports) >= limit:
            return "more"
    return "ok"


async def loop(worker) -> None:
    # A release restarts all workers together. Their questions stay as far apart as these first ones.
    await asyncio.sleep(FIRST_DELAY_SECONDS + random.random() * min(600, INTERVAL_SECONDS))
    while not getattr(worker, "stopping", False):
        try:
            state = await once(worker, allow_busy=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            state = "error"
        if state == "unsupported":
            return
        # A permanently occupied worker still advances one lease per pass.
        if isinstance(state, str):
            state = min(30, INTERVAL_SECONDS) if state in ("more", "idle_skip") else INTERVAL_SECONDS
        await asyncio.sleep(state)
