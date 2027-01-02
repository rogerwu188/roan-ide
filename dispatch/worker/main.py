"""Agent Runtime worker: one per machine. Registers, long-polls for tasks, runs each in
~/agent-runtime-work/<task_id> (git worktree if the task gives repo/base_ref, else an empty dir),
streams adapter output as events, reports the result, then deletes the work dir.
Loose coupling: unknown fields ignored, errors become error_code. The one version check: a worker
installed from the server's package (AGENT_RUNTIME_AUTO_UPGRADE=1) follows that package (worker/upgrade.py)."""
import asyncio
import functools
import os
import re
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import httpx

from common import command_tools, config, deployment, trust, executor_limits, push_policy, priority, shield, dispatch_tools
from worker import event_buffer, threads, uplink, live as live_output, ide_live, ide_warm, web_terminal
from common import machine as machine_info, merge_tests

config.load_env()
if config.get("AGENT_RUNTIME_WORKER_PATH"):
    os.environ["PATH"] = config.get("AGENT_RUNTIME_WORKER_PATH")

import adapters  # noqa: E402
from adapters import ADAPTERS, available, resolve_programs  # noqa: E402
from adapters.codex import task_selection as codex_selection  # noqa: E402
from adapters import cli_policy, task_model, model_gateway  # noqa: E402
from adapters.evidence import public_event  # noqa: E402
from adapters.base import CREDENTIAL, CliAdapter, own_secrets, scrub  # noqa: E402
from common import claude_reporting, codex_reporting, content_block, disk_goal, exec_model_report  # noqa: E402
from common.executors import STARTUP_SILENCE_S  # noqa: E402
from common.sessions import SESSION_DIR_PREFIX, session_dir_name  # noqa: E402
from common.version import USER_AGENT, VERSION  # noqa: E402,F401  (VERSION: re-exported)
from worker import attachments as att  # noqa: E402
# merge_job and mirror_history import prep, whose depth setting is read once at import.
from worker import merge_batch, merge_job, mirror_history, network  # noqa: E402
from worker import account_checks, controller, gemini, in_place, probe as probes, read_probe, startup  # noqa: E402
from worker import cleanup, deep_cleanup, dedicated, machine_type, deps, homecache, mempressure, prep, resguard, storage, upgrade  # noqa: E402
from worker import output_handoff, storage_gate, wsl  # noqa: E402
from worker import outbox, folder_backfill, kept_outputs, exitnote, generations, isolation, provision, runtime, selfcheck, sshkey, handover  # noqa: E402
from worker import task_deletion, clean_policy, cleanup_audit, cleaner, evict, input_cache, kept, openai_entry, order_limits, pace, recovery_review  # noqa: E402
from worker.kept import Kept  # noqa: E402
from worker import cloud_desktop, rustdesk, mirror_fresh, spares, sparse_prep, progress_notes, executor_view, wb_history, snapshot_marks, work_snapshot  # noqa: E402
from worker import finishing, stall_signals, session_slim, supervisor, task_append, tmp_expire, unattended  # noqa: E402
from worker import workspace  # noqa: E402
from worker import local_snapshot, repo_index, rescue_bundle, salvage, selfstat, usage_backfill, repo_check, mail_look, main_look, cloud_space, cloud_cleanup, cloud_legacy, task_preserve  # noqa: E402
from common import recovery_review as review
from common import trial_isolation
from worker import trial_sandbox
from common import cloud_git, output_note, session_usage, tool_preview  # noqa: E402
from worker.beat_manager import Beat, REASON as SLOW_REASON  # noqa: E402
from worker.procstate import ProcState, reap_leftovers, state_file, work_paths  # noqa: E402

CLEANUP_SECONDS = 6 * 3600   # an earlier change#: the timer's sweep (home caches included) every 6 hours
GUARD_ARCHIVED_MAX = 4096    # remembered archived evidence directories; bounded across weeks of tasks
CLEANUP_GAP = 30 * 60
SPACE_GAP = 60   # tasks ending one after another do not start a sweep each
CLEANUP_RETRY_DEFAULT = 600   # a sweep with a step that raised runs again after this, not after CLEANUP_SECONDS
# A machine whose own files fill the disk never reaches the target: on 示例工位 a round looked through everything every 15
# minutes for days and found nothing (2026-12-25). Rounds like that come half as often each time.
IDLE_FREED = 256 << 20   # a round that gave back less had nothing to do
IDLE_ROOM = 6 << 30      # not while less than this is free
IDLE_DROP = 2 << 30      # nor once the disk has lost this much since
IDLE_WAIT = 2            # beside orders: at most so many doublings of pace.busy_gap()
RENEW_SECONDS = 30  # keep 30s; renewing often is harmless and stays safe if a deployment sets a short lease
PREP_PROGRESS_S = float(os.environ.get("AGENT_RUNTIME_PREP_PROGRESS_S") or 10)   # large input files: how far, this often
PREP_BEAT_S = float(os.environ.get("AGENT_RUNTIME_PREP_BEAT_S") or 30)   # 备料中 at least this often
HEARTBEAT_SECONDS = 15
PRIORITY_SECONDS = 5
PUSH_INTERVAL_SECONDS = 300
PUSH_TIMEOUT_SECONDS = 120   # a busy machine needs more than 30 s
PUSH_NOTE = "push_note"       # event: why the commits of a running order are not on the remote
# the repositories a server may name in work_repos (owner/name only), and the backoff of
# mirror_watch between whole checks while a readable repository's mirror is still missing
WORK_REPO_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}/(?!\.\.?$)[A-Za-z0-9_.-]{1,100}$")
MIRROR_RETRY_S = (60, 300, 900, 1800, 3600)
HEARTBEAT_TIMEOUT_S = 60   # one beat (readings + request) gives up after this; the next one is sent on time
LAST_REPORT_SECONDS = 10   # an upgrade waits this long for the server to take the last cleanup report
PROBE_SECONDS = float(os.environ.get("AGENT_RUNTIME_PROBE_SECONDS") or 90)  # EXEC-HEALTH; 0 = off
# Only explicit maintenance drains to a deadline. Upgrades never hand back work.
# Maintenance hands back remaining work (WORKER_UPGRADE). The setting keeps its old name.
try:  # same rule as the server's _limit: a bad value means the default, never a worker that cannot start
    UPGRADE_DRAIN_SECONDS = max(0, int(config.get("AGENT_RUNTIME_UPGRADE_DRAIN_SECONDS") or 1800))
except ValueError:
    UPGRADE_DRAIN_SECONDS = 1800
MAINTENANCE_DRAIN_SECONDS = UPGRADE_DRAIN_SECONDS
# 2026-12-22: an idle upgrade needs only (a) nothing running and (b) this much free space on the work disk.
# A resource warning (LOW_DISK / SHM_FULL / SWAP_FULL ...) no longer holds it: 示例工位 sat on 76420c4 for good while
# its disk stayed tight, and so never got the newer cleanup. A standard cleanup that is running right now is
# waited for, up to UPGRADE_CLEANUP_WAIT_SECONDS in total per target (repeated cleanups cannot hold it forever).
# 2026-12-23: how much is enough follows the size of the pending package (upgrade.need_bytes); the fixed floor is
# only for a target whose size is unknown (a git checkout, an older server). Too little: one cleanup right away.
UPGRADE_MIN_FREE_MB_DEFAULT = 1024
UNNUMBERED = "未知版本"              # said in the log when the server has not given its release a number (yet)
UPGRADE_DISK_SHORT = "UPGRADE_DISK_SHORT"   # heartbeat upgrade_error.code, with need_mb and free_mb
ROLLED_BACK = "UPGRADE_ROLLED_BACK"           # with the version that did not come up here
UPGRADE_CLEANUP_WAIT_DEFAULT = supervisor.CLEANUP_WAIT   # the switch to a new worker shares it
UPGRADE_ONBOARDING_WAIT_SECONDS = 60  # one grace period per target for an in-place restart
# why a pending upgrade has not gone ahead yet (heartbeat upgrade_wait; fixed codes only)
KEEP, KEEP_LANE, KEEP_ONBOARDING = "keep", "lane", "onboarding"   # task names, see Worker.end_loops
UPGRADE_WAIT_CODES = ("no_control", "onboarding", "cleaning", "low_disk", "local_changes", "fetch_failed",
                      "handover_pending", "handover_first", "handover", "handover_failed", "generations_full", "rolled_back")


def _setting(key: str, default: int) -> int:
    try:
        return max(0, int(config.get(key) or default))
    except (TypeError, ValueError):
        return default


def upgrade_size_mb(pkg: Optional[dict]) -> Optional[int]:
    """MiB estimated from the pending package's size; None: size unknown, or AGENT_RUNTIME_UPGRADE_MIN_FREE_MB is set."""
    try:
        int(config.get("AGENT_RUNTIME_UPGRADE_MIN_FREE_MB"))
        return None
    except (TypeError, ValueError):
        need = upgrade.need_bytes(pkg)
        return None if need is None else -(-need // (1 << 20))


def upgrade_min_free_mb(pkg: Optional[dict] = None) -> int:
    """Free MiB an upgrade needs: AGENT_RUNTIME_UPGRADE_MIN_FREE_MB when set, else by package size, else 1 GiB."""
    need = upgrade_size_mb(pkg)
    return _setting("AGENT_RUNTIME_UPGRADE_MIN_FREE_MB", UPGRADE_MIN_FREE_MB_DEFAULT) if need is None else need


def upgrade_cleanup_wait_seconds() -> int:
    """Longest an idle upgrade waits for running standard cleanups (AGENT_RUNTIME_UPGRADE_CLEANUP_WAIT_SECONDS)."""
    return supervisor.cleanup_wait_seconds()


def cleanup_retry_seconds() -> int:
    """Wait after a failed cleanup (AGENT_RUNTIME_CLEANUP_RETRY_SECONDS, default 10 minutes, at least 1 minute)."""
    return max(60, _setting("AGENT_RUNTIME_CLEANUP_RETRY_SECONDS", CLEANUP_RETRY_DEFAULT))


def disk_free_mb(root) -> Optional[int]:
    """Free MiB on the disk holding root; None when it cannot be read (then the disk does not hold an upgrade)."""
    try:
        return threads.disk_usage(root).free // (1 << 20)
    except (OSError, TypeError, ValueError):
        return None
FLUSH_SECONDS = 1.0
MEM_GUARD_SECONDS = float(config.get("AGENT_RUNTIME_MEM_GUARD_SECONDS") or 0)   # off unless set > 0
MEM_KILL = config.get("AGENT_RUNTIME_MEM_KILL") == "1"
MEM_GATE = config.get("AGENT_RUNTIME_MEM_GATE") == "1"   # legacy host-pressure switch (record only)
MEM_KILL_GAP_S = 20
MEM_EVICT_AFTER = 3
INPUTS_STAGE = "附件"   # the stage while large input files arrive: 「备料中：附件 320 / 1123 MB」
WORKER_FEATURES = (ide_live.FEATURE, account_checks.FEATURE, dispatch_tools.FEATURE, dispatch_tools.CONTROLLER, "inbox_jobs_v1", merge_job.FEATURE, merge_job.START, merge_batch.FEATURE, merge_batch.ELSEWHERE, "attachments", "previous_outputs", "output_recovery", "completion_replay", "prep", "subdir", "capabilities", "slots",
                   live_output.FEATURE, "idle_upgrade", "progress_notes", "executor_view", work_snapshot.FEATURE, "wb_output_isolation", "wb_history",
                   "lease_diag", "branch_repair", "start_check", "codex_defaults_v1", repo_check.FEATURE, main_look.FEATURE, mail_look.FEATURE, "checkout_paths", "checkout_only",
                   local_snapshot.FEATURE, workspace.FEATURE, task_model.FEATURE, cli_policy.FEATURE, model_gateway.FEATURE, model_gateway.RETURN,
                   task_append.FEATURE, task_append.FEATURE_V2, exec_model_report.FEATURE, session_usage.FEATURE,
                   "cloud_space_v1", cloud_space.UPLOAD_FEATURE, cloud_git.CONTINUATION)
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def worker_features(*, trial_ready=False):
    features = [*WORKER_FEATURES]
    if trial_ready:
        features.append(trial_isolation.FEATURE)
    if web_terminal.enabled():
        features.append(web_terminal.wire.FEATURE)
    if os.environ.get("AGENT_RUNTIME_CLOUD_ID"):
        return [*features, machine_info.CLOUD_SUBSCRIPTIONS]
    return [*features, *([gemini.FEATURE, gemini.SITE_FEATURE] if "gemini" in ADAPTERS else [])]


def lease_payload(worker_id: str, excluded=(), *, trial_ready=False) -> dict:
    body = {"worker_id": worker_id, "features": worker_features(trial_ready=trial_ready)}
    if excluded:
        body["exclude_adapters"] = sorted(excluded)
    return body


def log(msg: str) -> None:
    msg = dispatch_tools.TOKEN.sub(CREDENTIAL, msg)
    for secret in own_secrets():   # the worker's own credential never reaches its log, whatever raised the text
        msg = msg.replace(secret, CREDENTIAL)
    try:
        print(msg, flush=True)
    except (OSError, ValueError):
        # 2026-12-23 (示例工位): stdout is a file on the full disk. The line reporting one failed step raised ENOSPC itself,
        # inside the except block, and so ended that step, then L1, then the whole sweep: nothing was ever deleted.
        pass


def check_server_url(url: str) -> str:
    """Any https URL is fine; plain http only to loopback (the worker token must not travel in clear)."""
    u = httpx.URL(url)
    if u.scheme == "https" or (u.scheme == "http" and u.host in LOOPBACK):
        return str(url).rstrip("/")
    if u.scheme == "http" and config.get("AGENT_RUNTIME_ALLOW_INSECURE") == "1":
        return str(url).rstrip("/")
    raise SystemExit(f"AGENT_RUNTIME_SERVER_URL must be https:// (http only for 127.0.0.1/localhost): {url}")


class Backoff:
    """Exponential backoff with jitter for reconnecting: base, 2*base, ... capped; reset on success."""

    def __init__(self, base: float = 1.0, cap: float = 60.0):
        self.base, self.cap, self.failures = base, cap, 0

    def next_delay(self) -> float:
        d = min(self.cap, self.base * (2 ** self.failures))
        self.failures += 1
        return d * random.uniform(0.8, 1.0)

    def reset(self) -> None:
        self.failures = 0

    async def wait(self, what: str, err: object) -> None:
        d = self.next_delay()
        log(f"{what} failed ({err!r}); retry #{self.failures} in {d:.1f}s")
        await asyncio.sleep(d)


SUBDIR_RE = re.compile(r"^projects/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def isolate_workbench_outputs(root, workdir, task):
    """Rotate before each attempt. Only an exact server + local owner match permits a reference."""
    meta = root / ".wb-owners"
    if not cleanup.inside(root, workdir) or not cleanup.inside(root, meta):
        raise ValueError("工作台目录异常，已保留原文件")
    meta.mkdir(mode=0o700, exist_ok=True)
    stamp = meta / workdir.name
    previous = task.get("wb_previous")
    scope = task.get("wb_output_isolation")
    known = (scope and previous and cleanup.inside(meta, stamp) and stamp.is_file()
             and stamp.read_text() == f"{scope}/{previous}")
    outputs = workdir / att.OUT_DIR
    note = ""
    if outputs.is_symlink() or outputs.exists():
        # Never follow links, merge trees, or move old files into this order's upload list.
        visible = known and not outputs.is_symlink() and outputs.is_dir()
        prefix = f".prior-{previous}-" if visible and cleanup.TASK.fullmatch(previous) else ".prior-"
        archive = Path(tempfile.mkdtemp(prefix=prefix, dir=workdir if visible else meta))
        outputs.rename(archive / att.OUT_DIR)
        if visible:
            note = (f"\n上轮 {previous} 的本机留存目录为 {archive.name}/outputs/，仅供核对。"
                    "不代表上传成功、可下载或已发布。不要自动复制或重新上传。")
    with tempfile.NamedTemporaryFile(mode="w", dir=meta, delete=False) as tmp:
        tmp.write(f"{scope}/{task['id']}")
    os.replace(tmp.name, stamp)
    return note


def lost_workbench_session(task, result, diagnostic, retry_id=None):
    """Only an explicit resume failure before execution permits a fresh attempt (any continuation that
    resumes a native session, a workbench turn or not: the session may have gone with an expired directory; or an order
    that goes on with another account, which may not be able to read it)."""
    sid = retry_id or task.get("native_session_id")
    if not retry_id and not any(task.get(k) for k in (
            "workbench_continuation", "resume_brief", "gateway_resume", model_gateway.RETURN)):
        return False
    if (not sid or result.get("ok") or result.get("native_session_id")
            or result.get("final_text") or result.get("exit_code") not in (0, 1)):
        return False
    sid = re.escape(sid)
    refused = re.compile(
        rf"(?:error:\s*)?(?:thread/resume:\s*)?(?:thread/resume failed:\s*)?"
        rf"(?:no conversation found with session id:? {sid}|no rollout found for thread id:? {sid}|"
        rf"(?:thread|session) {sid} not found|"
        r"this chat uses model provider .{1,80}, which is no longer configured\b[^()]*?)"
        r"\.?\s*(?:\(code -?\d+\).*)?", re.I)
    error = result.get("error")
    said = [*str(diagnostic or "").splitlines(), str((error.get("message") if isinstance(error, dict) else error) or "")]
    return any(refused.fullmatch(line.strip()) for line in said)


def safe_subdir(value) -> str:
    """the directory the server names for a project's task, relative to the work root. Only
    projects/<project>/<name> with plain names is taken; anything else is ignored (the worker's own choice)."""
    v = value if isinstance(value, str) else ""
    return v if SUBDIR_RE.fullmatch(v) and ".." not in v else ""


def prepare_work_root(root: Path) -> None:
    """Only named worker tasks and legacy sessions. Never descend into a checkout."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    prep.restrict_directory(root)
    for path in [*cleanup.candidates(root), *root.glob("s_*")]:
        if not (cleanup.TASK.fullmatch(path.name) or re.fullmatch(r"s_[0-9a-f]{16}", path.name)):
            continue
        try:
            prep.restrict_directory(path)
        except OSError as exc:
            log(f"task directory permissions unchanged ({type(exc).__name__})")


SLOT_TOTAL_MAX = 500


def concurrency_from(reply, local: int, current: int) -> int:
    """an earlier change 补充1: how many tasks to run at once after a register / heartbeat reply. The server's slots for
    this machine (slot_total, the sum over its executors) win over AGENT_RUNTIME_MAX_CONCURRENCY; a reply
    without them (an older server) leaves what the worker has (its own setting, or the last number the server
    gave). Lowered: running tasks go on, no new one is taken until fewer run (the lease loop checks)."""
    n = reply.get("slot_total") if isinstance(reply, dict) else None
    if not isinstance(n, int) or isinstance(n, bool) or n < 0 or n > SLOT_TOTAL_MAX:
        return current if current else local
    return max(1, n)   # 0 slots: the server hands out nothing; the loop keeps one poll open to hear of a change


def push_authorization(loop, post, tid, owner, over=lambda: False):
    """Run in the publishing thread after the commit checks, immediately before each network write.
    True while this round still holds the order's lease; a lost lease pushes to its round branch.
    Only the server's own refusal says the lease is lost. While it cannot be reached (a release, a dropped line) it is
    asked again for up to AUTHORIZE_SECONDS, unless over() says that this round has already been told so."""
    def check():
        if not owner.get("leased_at") or owner.get("attempt") is None:
            return True     # a server that does not number its leases: nothing to compare with
        until, delay = time.monotonic() + AUTHORIZE_SECONDS, 1
        while True:
            future = None
            try:
                future = asyncio.run_coroutine_threadsafe(post(f"/w/tasks/{tid}/renew", owner), loop)
                response = future.result(timeout=20)
                if response.status_code == 200:
                    return response.json().get("ok") is True
                if response.status_code < 500 and response.status_code not in (408, 429):
                    return False
            except Exception:
                if future is not None:
                    future.cancel()
            if over() or time.monotonic() + delay >= until:
                return False
            time.sleep(delay)
            delay = min(delay * 2, 10)
    return check


AUTHORIZE_SECONDS = 120   # a release restarts the server in seconds


async def periodic_push(repo, url, branch, base, done, interrupted, *, tid="", emit=None, target=None,
                        own=True, authorize=None, round_no=None):
    """Best effort only. Never emit a push event or update the task's delivery proof.
    A failure goes to the log each time and to the order's events once per reason until a push works (PUSH_NOTE);
    the next round tries again. target["branch"]: where the last push went, for the final push.
    When this round no longer holds the lease, the commits go to its round branch."""
    last = base
    target = {} if target is None else target
    said, failing = set(), False

    async def note(text, **facts):
        if emit:
            await emit(PUSH_NOTE, {"text": text, **facts})

    async def failed(reason, detail, **facts):
        nonlocal failing
        log(f"task {tid} periodic push failed: {reason} ({detail})")
        if reason not in said:
            said.add(reason)
            failing = True
            await note(f"提交还没推到远端：{reason}。约 {max(1, round(PUSH_INTERVAL_SECONDS / 60))} 分钟后自动重试，不影响执行",
                       **facts)

    while not interrupted():
        try:
            await asyncio.wait_for(done.wait(), PUSH_INTERVAL_SECONDS)
            return
        except asyncio.TimeoutError:
            pass
        try:
            sha = await asyncio.to_thread(prep.head, repo)
            if done.is_set() or interrupted():
                return
            if sha and sha not in (last, base):
                previous = target.get("branch") or branch
                result = await asyncio.to_thread(prep.push_generated, repo, url, branch, base, target.get("branch"),
                                                 own=own, timeout=PUSH_TIMEOUT_SECONDS, authorize=authorize, round=round_no)
                if result.get("pushed"):
                    last, now_at = result["commit_sha"], result["branch"]
                    if result.get("lease_lost"):
                        log(f"task {tid} periodic push: lease lost, round {round_no} published to {now_at}")
                        continue
                    target["branch"] = now_at
                    if now_at != previous:
                        log(f"task {tid} periodic push: {previous} diverged, continued on {now_at}")
                        await note(f"远端分支 {previous} 与本地历史不一致（可能被 amend、rebase 或 reset 改写），"
                                   f"没有强推，已改推到 {now_at}", branch=now_at, commit_sha=last)
                    elif failing:
                        await note(f"推送已恢复，提交 {last[:10]} 已推到 {now_at}", branch=now_at, commit_sha=last)
                    failing = False
                    said.clear()   # a later failure is a new one
                elif result.get("lease_lost"):
                    log(f"task {tid} periodic push: lease lost, round {round_no} not published")
                    continue
                elif result.get("error"):
                    await failed(prep.push_reason(result), f"{result['error']}: {result.get('detail') or ''}",
                                 error=result["error"])
        except Exception as exc:
            await failed("推送检查出错", type(exc).__name__, error="PUSH_FAILED")


def save_limit_progress(task, result, repo, mirror, url, branch, start, options, interrupted, publish=None):
    """A failure here must not hide the executor's original stop or abandon the local copy."""
    head, base = result["commit_sha"], result["base_commit"]
    try:
        dirty = bool(salvage.changed(repo))
    except (OSError, salvage.GitError):
        dirty = True
    if not dirty and head == start:
        return {}
    snapshot = None
    try:
        if not url or not branch:
            raise prep.PrepError("NO_REMOTE" if not url else "PUSH_DISABLED", "无可用推送目标")
        if dirty:
            snapshot = prep.limit_snapshot(repo, head)
            if snapshot:
                options = dict(options, checkpoint_sha=snapshot)
        if interrupted():
            return {"dirty_checkout": dirty}
        proof = (publish or prep.push)(repo, url, branch, start, **options)
        moved = bool(publish) and push_policy.numbered(proof.get("branch"), branch)
        late = proof.get("lease_lost") is True and proof.get("pushed") is True
        if (proof.get("pushed") is not True or proof.get("error") or proof.get("skipped")
                or not (moved or late or proof.get("branch") == branch)
                or proof.get("commit_sha") != (snapshot or head)):
            error = proof.get("error") or "PUSH_FAILED"
            if error == "PUSH_FAILED" and salvage.brief(proof.get("detail")) == "remote unreachable":
                error = "NO_REMOTE"
            raise prep.PrepError(error, "未能发布检查点")
    except Exception as exc:
        error = exc.code if isinstance(exc, prep.PrepError) else "PUSH_FAILED"
        if head and head != base:
            try:
                prep.checkpoint(mirror, repo, task["id"], head)
            except Exception:
                log(f"task {task['id']} local checkpoint unavailable, retaining checkout")
        return {"checkpoint_error": error, "dirty_checkout": dirty}

    progress = {"commit_sha": proof["commit_sha"], "push": dict(proof, checkpoint=True)}
    if moved or late:
        progress["branch"] = proof["branch"]
    if snapshot:
        try:
            if task.get("require_changes"):
                progress["code_changed"] = prep.code_changed(repo, base, snapshot, task.get("inherited_commits", []))
            prep.acknowledge_snapshot(repo, head, snapshot)
        except Exception as exc:
            # The remote receipt stands. Ordinary cleanup will keep a mismatched local checkout.
            log(f"task {task['id']} local checkpoint sync failed: {type(exc).__name__}")
    return progress


async def upload_commit_bundle(repo, branch, start, sha, task, owner, post, emit, url=None, progress=None,
                               gate=None):
    """The order's commits as one downloadable file: a bundle, or patches when objects are nowhere to be found.
    Use the normal lease-scoped output protocol, isolated from agent-created outputs."""
    if "attachments" not in task:
        return {"status": "failed"}
    try:
        with tempfile.TemporaryDirectory(prefix="ar-bundle-") as tmp:
            work = Path(tmp) / "work"
            output = work / att.OUT_DIR
            output.mkdir(parents=True)
            path = output / rescue_bundle.name_for(task["id"])
            left_out = 0
            try:
                commits = await asyncio.to_thread(prep.commit_bundle, repo, sha, start, branch, path, url)
            except (prep.PrepError, salvage.GitError) as exc:
                if getattr(exc, "code", "") == "PUSH_CREDENTIAL":
                    raise
                log(f"task {task['id']} no bundle, writing patches: {exc}"[:400])
                path.unlink(missing_ok=True)
                path = output / rescue_bundle.name_for(task["id"], suffix=".patch")
                commits, left_out = await asyncio.to_thread(prep.commit_patch, repo, sha, start, path, url)
                if not commits:
                    return {"status": "failed"}
            files = await att.upload_outputs(work, post, task["id"], owner["worker_id"],
                                             task.get("output_max_bytes") or 2 << 30, emit, progress=progress,
                                             gate=gate)
            if files:
                return {"status": "uploaded", "id": files[0]["id"], "name": files[0]["name"],
                        "sha256": files[0]["sha256"], "commits": commits, **({"left_out": left_out} if left_out else {})}
    except prep.PrepError as exc:
        if exc.code == "PUSH_CREDENTIAL":
            return {"status": "blocked"}
    except Exception as exc:
        log(f"task {task['id']} bundle unavailable: {type(exc).__name__}")
    return {"status": "failed"}


class Worker:
    def __init__(self):
        self.url = check_server_url(config.get("AGENT_RUNTIME_SERVER_URL"))
        self.claude_fallback = None
        self.backoff = Backoff(float(config.get("AGENT_RUNTIME_BACKOFF_BASE") or 1),
                               float(config.get("AGENT_RUNTIME_BACKOFF_MAX") or 60))
        self.headers = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_WORKER_TOKEN"),
                        "User-Agent": USER_AGENT}
        self.name = config.get("AGENT_RUNTIME_WORKER_NAME")
        self.host = machine_info.worker_host(socket.gethostname())
        self.dedicated = None
        self.cleanup_device = machine_type.device_key(self.url)
        self.adapters = available([a.strip() for a in config.get("AGENT_RUNTIME_ADAPTERS").split(",")])
        # where each agent program was found (absolute; tasks and probes both start exactly this)
        for k, v in resolve_programs().items():
            log(f"program {k}: {v or 'not found on this machine'}")
        self.max_concurrency = config.worker_concurrency()
        self.local_concurrency = self.max_concurrency   # until the server says how many slots this machine has
        self.work_root, state_dir, self.work_root_warning = work_paths()
        if self.work_root_warning:
            log(self.work_root_warning)
        self.identity: Optional[dict] = None             # an earlier change 补充4: the computer's own name and model (read once)
        # agent process groups this worker started (cleaned up on the next start after a kill -9)
        self.state_dir = state_dir
        self.procs = ProcState(state_file(state_dir, self.name))
        # 2026-12-17 resource guard: per-task /dev/shm and leftover processes, the machine's red lines, render frames
        self.guard_ready = asyncio.Event()
        self.guard_machine = None
        self.machine_type = None
        self.station = None
        self.station_request = 0
        self.station_registering = False
        self.guard_limits = resguard.Limits.load(config.get, [self.name, self.host])
        for warning in self.guard_limits.warnings:
            log(f"guard: {warning}")
        agents_file = state_file(state_dir, self.name)
        self.tracker = resguard.Tracker(agents_file.with_name("guard-" + agents_file.name[len("agents-"):]), log=log)
        self.tracker.allow_external = lambda: sys.platform != "darwin" and machine_type.active(self)
        self.guard_codes: list = []
        self.guard_pending: list = []
        self.guard_since = None
        self.guard_readings: dict = {}
        self.guard_last = None
        self.guard_cleaned_at = float("-inf")
        self.guard_swept_at = float("-inf")
        self.guard_cleaning = False
        self._disk_sample = None  # (free, total) MiB from the last heartbeat
        self.guard_archived: set = set()
        self.worker_id: Optional[str] = None
        self.retrying: dict[str, dict] = {}
        self.task_stops: dict[str, tuple] = {}
        self.installers: dict[str, dict] = {}
        self.mem = {"level": mempressure.OK}
        self.cgroup_pause_mb = _setting("AGENT_RUNTIME_CGROUP_PAUSE_MB", 0)
        self.cgroup_resume_mb = max(self.cgroup_pause_mb, _setting("AGENT_RUNTIME_CGROUP_RESUME_MB", 0))
        self.admission_paused = False
        self.admission_changed = asyncio.Event()
        if self.cgroup_pause_mb:
            log(f"admission cgroup_pause_mb={self.cgroup_pause_mb} cgroup_resume_mb={self.cgroup_resume_mb} "
                f"guard_seconds={MEM_GUARD_SECONDS:g} local_concurrency={self.local_concurrency}")
        self.mem_acted_at = float("-inf")
        self.mem_critical_n = 0
        self.mem_recorded = False   # the record-only note for the current critical episode was made
        self.lease_poll = None
        self.lease_backoff = False   # LEASE-DIAG: the lease loop is waiting in backoff right now
        self.running: dict[str, asyncio.Task] = {}
        self.publisher = live_output.Publisher()
        self.uplink = uplink.Uplink(self)   # output of all orders in one request, renewals in the heartbeat
        self.live_adapters: dict[str, object] = {}  # task id -> adapter whose process is running
        self.stopping = False  # SIGTERM/SIGINT received: running tasks are left to the server
        self.background: list[asyncio.Task] = []  # heartbeat + cleanup loops
        self.busy_dirs: set[str] = set()  # task and session directories
        self.cleaning: dict[str, asyncio.Event] = {}
        self.cleanup_requested = asyncio.Event()
        self.last_cleanup_at = float("-inf")
        self.cleanup_ended_at = float("-inf")   # any round, quick or full (cleanup_wait)
        self.cleanup_report = None
        self.cleanup_failed = False   # a step of the last sweep raised: the next one comes sooner
        self.review_paused = False
        self.deep_delete = None
        self.cleanup_policy = None
        self.cleanup_id = None
        self.cleanup_running = None   # the request id of the cleanup now running (None: the timer's own)
        self.storage_report = None
        self.http = network.Channels(self.headers)
        self.append_watch = task_append.Watch(lambda *a: self.post(*a))    # one request that tells which order was added to
        # self-upgrade from the server's package (installed via /install/worker.sh; never a git checkout)
        self.auto_upgrade = config.get("AGENT_RUNTIME_AUTO_UPGRADE") == "1"
        self.upgrade_to: Optional[dict] = None
        self.control = None   # only the ar.py supervisor supplies the private handover socket
        self.upgrade_retry_at = 0.0
        self.upgraded = False
        # explicit 停机维护 from the server (admin): the only thing that stops this worker taking orders
        self.maintenance = False
        self.maintenance_changed = asyncio.Event()
        self.drain_deadline = None
        self.git_checked: Optional[str] = None      # commit already checked for an in-place (no restart) update
        self.git_check: Optional[asyncio.Task] = None
        self.tried = (None, None)                   # target and package bytes that have been loaded here (try_upgrade)
        # a git checkout follows the commit the server runs (off only with AGENT_RUNTIME_AUTO_UPGRADE=0)
        self.git_upgrade = config.get("AGENT_RUNTIME_AUTO_UPGRADE") != "0"
        self.code = upgrade.git_state()             # {'sha', 'dirty'} or None (not a git checkout)
        self.git_to: Optional[str] = None
        self.upgrade_blocked: Optional[str] = None
        self.upgrade_failed = False                 # the last fetch / apply failed (retried at upgrade_retry_at)
        self.upgrade_cleanup_since: Optional[float] = None   # first time the pending target waited for a cleanup
        self.upgrade_cleanup_timer: Optional[asyncio.TimerHandle] = None
        self.upgrade_onboarding_until: Optional[float] = None
        self.upgrade_onboarding_timer: Optional[asyncio.TimerHandle] = None
        self.upgrade_wait_said: Optional[str] = None
        self.upgrade_cleanup_for: Optional[tuple] = None     # (target, idle then): the cleanup already asked for it
        self.upgrade_cleanup_due = False                     # cleanup_loop: the next sweep makes room for an upgrade
        self.upgrade_sweep = False                           # that sweep is running
        self.stop_event: Optional[asyncio.Event] = None
        # this machine's SSH key (public half only) and its capability self-check
        self.ssh_key: Optional[dict] = None
        self.capabilities: Optional[dict] = None
        self.last_probe: dict = gemini.initial_probe(self.adapters)
        self.startup_blocked: set[str] = set()
        self.startup_timeouts: dict[str, int] = {}
        self.read_volume: Optional[str] = None
        self.selfcheck_wake = asyncio.Event()
        self.onboarding_busy = False
        self.applying_upgrade = False
        self.installed_code: Optional[str] = (self.code or {}).get("sha") or (upgrade.installed() or {}).get("sha256")
        self.release_version: Optional[str] = upgrade.read_version(self.installed_code)   # 0.5.N of this code
        self.online_version: Optional[str] = None            # 0.5.N the server says it runs
        self.version_said: Optional[tuple] = None            # (target, version) last announced in the log
        self.check_code = (self.code or {}).get("sha") or (upgrade.installed() or {}).get("sha256") or VERSION
        self.selfcheck_only: Optional[set] = None
        self.selfcheck_reason: Optional[str] = None     # why the next wake runs (default: key)
        self.mirror_tries, self.mirror_retry_at = 0, None   # mirror_watch backoff
        self.deploy_key_seen: Optional[str] = None
        # what the self-check finds missing is installed in the background (whitelist, pinned versions)
        self.provisioner = provision.Provisioner(state_dir, self.provision_install, self.provision_result,
                                                 code=self.check_code, enabled=runtime.provision_on(), log=log,
                                                 repair=self.provision_repair)
        self.provision_seen: Optional[dict] = None

    def running_code(self):
        return self.code["sha"] if self.code else getattr(self, "installed_code", None)

    def pending_target(self):
        return self.upgrade_to["sha256"] if self.upgrade_to else self.git_to

    def note_package(self, reply: dict) -> None:
        """Server reply to register / heartbeat: remember its package / commit as 待升级 and
        whether an admin asked for 停机维护. A pending upgrade never stops this worker taking orders."""
        reply = reply if isinstance(reply, dict) else {}
        previous = Worker.pending_target(self)
        pkg = upgrade.wanted(reply.get("package"), self.auto_upgrade)
        self.upgrade_to = pkg
        sha = upgrade.git_wanted(reply.get("code"), self.git_upgrade, self.code)
        Worker.note_version(self, reply, pkg["sha256"] if pkg else sha)
        if not sha:
            self.upgrade_blocked = None
        self.git_to = sha
        Worker.note_maintenance(self, reply.get("maintenance") is True)
        control = getattr(self, "control", None)
        if control and control.failed_target and control.failed_target != self.pending_target():
            control.failed_target = control.error = None
            control.failures = 0
            self.upgrade_retry_at = 0
        if Worker.pending_target(self) != previous:
            if control:
                self.upgrade_retry_at = 0
            if getattr(self, "upgrade_cleanup_timer", None):
                self.upgrade_cleanup_timer.cancel()
                self.upgrade_cleanup_timer = None
            if getattr(self, "upgrade_onboarding_timer", None):
                self.upgrade_onboarding_timer.cancel()
                self.upgrade_onboarding_timer = None
            self.upgrade_onboarding_until = None
            self.upgrade_cleanup_since, self.upgrade_failed = None, False   # a new target: its own wait and tries
            self.upgrade_first_since = None
            if hasattr(control, "resume"):
                control.resume()
            if getattr(control, "multi", False) and control.active:
                control.update()
            self.wake_if_idle()
        Worker.request_upgrade_cleanup(self)

    def note_maintenance(self, maintenance):
        if maintenance != self.maintenance:
            log("停机维护 on: no new orders; draining" if maintenance else "停机维护 off: taking orders again")
            self.maintenance = maintenance
            self.drain_deadline = None
            self.maintenance_changed.set()
            if maintenance:
                self.stop_polling()
            control = getattr(self, "control", None)
            if control and control.active:
                control.update()

    def note_version(self, reply: dict, target: Optional[str]) -> None:
        """The server's release number (0.5.N; absent from an older server): announce it with a new target, or
        note it as this worker's own when the server serves exactly the code that is installed here."""
        version = reply.get("release_version")
        version = version if isinstance(version, str) and upgrade.VERSION_RE.fullmatch(version) else None
        self.online_version = version
        if target:
            if (target, version) != getattr(self, "version_said", None):
                self.version_said = target, version
                mine = getattr(self, "release_version", None)
                log(f"发现新版本 {version or UNNUMBERED}" + (f"，运行版本落后线上：{mine} → {version}" if mine and version else "")
                    + ("；忙时并行交接，空闲时直接升级" if getattr(self, "control", None)
                       else "；无并行交接通道，运行时更新需等空闲（no_control）"))
            return
        self.version_said = None
        package = reply.get("package")
        served = reply.get("code") if self.code else package.get("sha256") if isinstance(package, dict) else None
        mine = Worker.running_code(self)
        if version and served and served == mine and version != getattr(self, "release_version", None):
            Worker.set_version(self, served, version)
            log(f"当前版本 {version}")

    def set_version(self, code: str, version: Optional[str]) -> None:
        self.release_version = version
        if version:
            upgrade.write_version(code, version)

    def upgrade_pending(self) -> bool:
        return bool(self.upgrade_to or self.git_to)

    def stop_polling(self) -> None:
        if self.lease_poll and not self.lease_poll.done():
            self.lease_poll.cancel()  # /w/lease returns disconnected polls to the queue

    def cleanup_hold(self) -> bool:
        """One wait budget per target, shared by guard rechecks, all three stages and confirmations."""
        if not (getattr(self, "guard_pending", None) or Worker.cleanup_locked(self)):
            return False
        now = time.monotonic()
        since = getattr(self, "upgrade_cleanup_since", None)
        if since is None:
            self.upgrade_cleanup_since = since = now
        remaining = upgrade_cleanup_wait_seconds() - (now - since)
        if remaining > 0 and getattr(self, "background", None) and not getattr(self, "upgrade_cleanup_timer", None):
            # The target can arrive via heartbeat halfway through an empty lease poll. At expiry recheck
            # every other hold before waking serve(), even if the cleanup never returns.
            self.upgrade_cleanup_timer = asyncio.get_running_loop().call_later(remaining, self.wake_if_idle)
        if Worker.upgrade_first(self):
            Worker.cut_cleanup(self, force=remaining <= 0)
        return remaining > 0

    def upgrade_first(self) -> bool:
        """A pending upgrade has nothing but cleanups in its way: the next round waits until it is through. 2026-12-29,
        示例工位: rounds followed one another without a pause, and the upgrade never found a moment between two. Not while
        the upgrade itself waits (for room on the disk, for its next try, for an earlier generation to leave), and at
        most for one wait budget at a time: then the cleanups have as long."""
        control = getattr(self, "control", None)
        if getattr(control, "staging", False):      # it has its own time limits
            return True
        if (not (getattr(self, "upgrade_to", None) or getattr(self, "git_to", None))
                or getattr(self, "upgrade_blocked", None) or Worker.upgrade_refused(self)
                or time.monotonic() < (getattr(self, "upgrade_retry_at", 0) or 0)
                or getattr(control, "full", False)
                or (not control or getattr(self, "maintenance", False)) and (Worker.has_jobs(self) or Worker.earlier(self))
                or getattr(self, "upgrade_cleanup_due", False) or getattr(self, "upgrade_sweep", False)
                or Worker.upgrade_disk_short(self)):
            return False
        now, turn = time.monotonic(), max(upgrade_cleanup_wait_seconds(), supervisor.START_TIMEOUT)
        since = getattr(self, "upgrade_first_since", None)
        if since is None or now - since >= 2 * turn:
            self.upgrade_first_since = since = now
        return now - since < turn

    def cut_cleanup(self, force: bool = False) -> None:
        """The running round ends at its next safe point: between two directories, never inside a removal. What is left
        comes right after the upgrade. A round somebody asked for goes on until the wait budget is over (force)."""
        if getattr(self, "upgrade_sweep", False) or getattr(self, "cleanup_running", None) and not force:
            return
        if not Worker.cleanup_locked(self) or getattr(self, "cleanup_cut", False) or getattr(self, "cleanup_whole", False):
            return
        self.cleanup_cut = True         # cleaner.py passes it on to its process
        self.cleanup_requested.set()    # keep the unfinished work even if the next round has not queued yet
        policy = getattr(self, "cleanup_policy", None)
        if getattr(policy, "pace", None):
            policy.pace.stopped = True
        log("cleanup: 有新版本等待升级，本轮在安全点停下，升级后继续")

    def upgrade_disk_short(self) -> Optional[dict]:
        """{'need_mb', 'free_mb'} when the disk has too little room for the pending upgrade, else None. A package is
        unpacked beside the install dir, so with a known size that disk counts too, not only the work disk."""
        root, pkg = getattr(self, "work_root", None), getattr(self, "upgrade_to", None)
        roots = [root] if root is not None else []
        if upgrade_size_mb(pkg) is not None or getattr(self, "control", None):
            roots.append(upgrade.INSTALL_DIR)
        free = min((mb for mb in map(disk_free_mb, roots) if mb is not None), default=None)
        need = upgrade_min_free_mb(pkg)
        return {"need_mb": need, "free_mb": free} if free is not None and free < need else None

    def request_upgrade_cleanup(self) -> None:
        """A pending upgrade without room: ask cleanup_loop for a full sweep now, not at its own time. Once per
        target, and once more when the worker is idle if the first one ran beside orders. A cleanup in progress is
        waited for first: its end (wake_if_idle) and every server reply (note_package) look here again."""
        lock, asked = getattr(self, "_cleanup_lock", None), getattr(self, "upgrade_cleanup_for", None)
        if (not Worker.upgrade_pending(self) or getattr(self, "upgrade_blocked", None)
                or getattr(self, "guard_pending", None) or (lock and lock.locked())):
            return
        target = self.upgrade_to["sha256"] if self.upgrade_to else self.git_to
        idle = not Worker.has_jobs(self) and not Worker.earlier(self)
        if asked in ((target, True), (target, idle)):
            return
        short = Worker.upgrade_disk_short(self)
        if short:
            log(f"upgrade needs {short['need_mb']} MiB free, there are {short['free_mb']}: cleaning up now")
            self.upgrade_cleanup_for, self.upgrade_cleanup_due = (target, idle), True
            self.cleanup_requested.set()

    def has_jobs(self):
        return bool(getattr(self, "running", None) or getattr(self, "account_tests", None)
                    or getattr(getattr(self, "openai_lane", None), "jobs", None))

    def earlier(self) -> bool:
        """Earlier generations are still finishing their orders beside this process."""
        return bool(getattr(getattr(self, "control", None), "drainers", 0) or Worker.peer_tasks(self))

    def onboarding_active(self) -> bool:
        prov = getattr(self, "provisioner", None)
        return bool(getattr(self, "onboarding_busy", False) or (prov and prov.busy()))

    def parallel_work(self) -> bool:
        """Prefer an isolated runtime even if the only thing still running is a check or install. Beside an earlier
        generation there is nothing else: a restart in place would end its orders."""
        return Worker.has_jobs(self) or Worker.earlier(self) or (not getattr(self, "maintenance", False) and Worker.onboarding_active(self))

    def upgrade_waits_for_onboarding(self) -> bool:
        """Only in-place updates wait. Rechecks and installation retries share the original deadline."""
        if not Worker.onboarding_active(self):
            return False
        now = time.monotonic()
        if getattr(self, "upgrade_onboarding_until", None) is None:
            self.upgrade_onboarding_until = now + UPGRADE_ONBOARDING_WAIT_SECONDS
        remaining = self.upgrade_onboarding_until - now
        if remaining > 0 and getattr(self, "background", None) and not self.upgrade_onboarding_timer:
            self.upgrade_onboarding_timer = asyncio.get_running_loop().call_later(remaining, self.wake_if_idle)
        return remaining > 0

    def upgrade_hold(self, busy_ok: bool = False) -> Optional[str]:
        """An in-place restart always waits for orders (including preparation). Staging an isolated
        candidate or noting a server-only change needs neither orders nor onboarding to finish."""
        if not busy_ok and (Worker.has_jobs(self) or Worker.earlier(self)):
            return "busy"
        if not busy_ok and Worker.upgrade_waits_for_onboarding(self):
            return "onboarding"
        if Worker.cleanup_hold(self):
            return "cleaning"
        return "low_disk" if Worker.upgrade_disk_short(self) else None

    def upgrade_idle(self) -> bool:
        return Worker.upgrade_hold(self) is None

    def upgrade_wait(self) -> Optional[str]:
        """Heartbeat upgrade_wait: a fixed code (UPGRADE_WAIT_CODES) while an upgrade is pending and not applied."""
        if not Worker.upgrade_pending(self):
            return None
        if getattr(self, "upgrade_blocked", None):
            return "local_changes"
        if Worker.upgrade_refused(self):
            return "rolled_back"
        control = getattr(self, "control", None)
        if getattr(control, "full", False):
            return "generations_full"
        if control and control.error and time.monotonic() < self.upgrade_retry_at:
            return "fetch_failed" if control.error == supervisor.PREFLIGHT_FAILED else "handover_failed"
        if getattr(self, "upgrade_failed", False) and time.monotonic() < getattr(self, "upgrade_retry_at", 0):
            return "fetch_failed"
        if not control and Worker.has_jobs(self):
            return "no_control"
        trying = control and hasattr(control, "trying") and control.trying()
        if control and (trying or control.error or control.paired or Worker.parallel_work(self) or Worker.cleanup_locked(self)):
            if hold := Worker.upgrade_hold(self, busy_ok=True):
                return hold
            if not control.paired and Worker.cleanup_locked(self):
                return "cleaning"
            if trying:
                return "handover" if control.error else "handover_first"
            return "handover_pending"
        return Worker.upgrade_hold(self)

    def wake_if_idle(self) -> None:
        """The moment nothing runs (no agent, nothing 备料中: both live inside self.running) and the work disk has
        room, a pending upgrade goes ahead: end the long poll so serve() gets to it now rather than after the poll."""
        control = getattr(self, "control", None)
        if control and (control.paired or time.monotonic() < self.upgrade_retry_at or getattr(control, "full", False)
                        or Worker.upgrade_refused(self)):
            return
        parallel = control and not getattr(self, "maintenance", False)
        if self.upgrade_pending() and not Worker.has_jobs(self) and not Worker.upgrade_hold(self, busy_ok=bool(parallel)):
            self.stop_polling()
        else:
            Worker.request_upgrade_cleanup(self)

    def task_done(self, tid: str) -> None:
        self.running.pop(tid, None)
        if control := getattr(self, "control", None):
            control.release(tid)
        self.wake_if_idle()
        Worker.space_check(self, ended=True)

    def space_check(self, ended: bool = False) -> None:
        """below the cleanup target a sweep does not wait for the timer. Looked at when a task ends (its
        directory may go now) and before each request for work. Only asks cleanup_loop: work is never held up. A
        round that found nothing more to delete is not repeated until a task has ended since."""
        try:
            if ended:
                self.space_dirty = True
            # Use the heartbeat sample while polling. Before the first heartbeat a synchronous
            # caller can still ask for a bounded reading, as before.
            if hasattr(self, "_disk_sample"):
                if not self._disk_sample:
                    return
                free, total = (mb << 20 for mb in self._disk_sample)
            else:
                usage = threads.disk_usage(self.work_root)
                free, total = usage.free, usage.total
            lock = getattr(self, "_cleanup_lock", None)
            if free >= disk_goal.target(total) or (lock and lock.locked()):
                return
            dirty = getattr(self, "space_dirty", False)
            since = time.monotonic() - max(self.last_cleanup_at, getattr(self, "last_quick_at", float("-inf")))
            if pace.critical_room(free, total):
                if min(since, time.monotonic() - getattr(self, "cleanup_ended_at", float("-inf"))) >= pace.CRITICAL_GAP:
                    self.space_dirty, self.space_due = False, True
                    self.cleanup_requested.set()
                return
            if since < (SPACE_GAP if dirty else min(CLEANUP_SECONDS, CLEANUP_GAP * 2 ** Worker.cleanup_rests(self))):
                return
            if not dirty and ((getattr(self, "cleanup_report", None) or {}).get("accounting") or {}).get("exhausted"):
                return
            self.space_dirty, self.space_due = False, True
            self.cleanup_requested.set()
        except Exception as e:   # never in the way of taking orders
            log(f"space check: {type(e).__name__}")

    def code_report(self) -> dict:
        """What register / heartbeat say about this worker's code. upgrade_wait (optional; an older server ignores
        it): why a pending upgrade has not happened yet, one of UPGRADE_WAIT_CODES, else None. upgrade_error (only
        while it applies, busy or idle): fixed failure code and optional disk figures, never a path. attempt: the number
        of the try that failed; trying: the next one is on its way."""
        wait = Worker.upgrade_wait(self)
        if wait != getattr(self, "upgrade_wait_said", None):
            if wait:
                log(f"upgrade pending, not applied yet: {wait}")
            self.upgrade_wait_said = wait
        short = (Worker.upgrade_disk_short(self)
                 if Worker.upgrade_pending(self) and not getattr(self, "upgrade_blocked", None) else None)
        error = getattr(getattr(self, "control", None), "error", None) if Worker.upgrade_pending(self) else None
        refused = Worker.upgrade_refused(self)
        handover = {}
        if control := getattr(self, "control", None):
            # A snapshot can arrive after a later beat, or after the other process registers.
            if not getattr(self, "code_generation", None):
                self.code_generation = os.urandom(16).hex()
            handover = {"code_generation": self.code_generation, "code_sequence": time.monotonic_ns(),
                        "old_running": len(Worker.peer_tasks(self)) if control.active else 0,
                        **(control.launcher_report() if hasattr(control, "launcher_report") else {})}
        return {**handover, "code_sha": self.code["sha"] if self.code else None, "upgrade_blocked": self.upgrade_blocked,
                "upgrade_pending": self.upgrade_pending(), "upgrade_wait": wait,
                "release_version": getattr(self, "release_version", None) or "",
                **({"upgrade_error": {"code": UPGRADE_DISK_SHORT, **short}} if short and not refused else
                   {"upgrade_error": {"code": ROLLED_BACK, "version": refused.get("version")}} if refused else
                   {"upgrade_error": {"code": error, **(control.attempt_report() if hasattr(control, "attempt_report")
                                                        else {})}} if error else {})}

    def peer_tasks(self):
        return getattr(getattr(self, "control", None), "peer_ids", ())

    def maintenance_busy(self):
        """Also yield to direct model requests, onboarding and other worker generations."""
        return (self.stopping or Worker.parallel_work(self) or Worker.cleanup_held(self)
                or getattr(self, "maintenance", False))

    def background_held(self):
        c = getattr(self, "control", None)
        return c and (not c.active or c.yielding)

    def handover_held(self):
        """Also from just before a candidate is requested until its handover has ended: a sweep can take minutes."""
        return Worker.background_held(self) or getattr(getattr(self, "control", None), "preparing", False)

    def cleanup_locked(self) -> bool:
        lock = getattr(self, "_cleanup_lock", None)
        return bool(lock and lock.locked())

    def cleanup_held(self):
        """And before that, while an upgrade only waits for the cleanups. Not the guard: it also watches the memory."""
        return bool(Worker.handover_held(self) or Worker.upgrade_first(self))

    async def cleanup_turn(self):
        """Wait while cleanups are held. The control remembers it, so the next poller can do it if we are not."""
        control = getattr(self, "control", None)
        while Worker.cleanup_held(self):
            if control:
                control.cleanup_deferred = True
            await asyncio.sleep(0.5)
        if control:
            control.cleanup_deferred = False

    def onboarding_held(self):
        # All generations share selfcheck.json, provision.json and the tool cache.
        # Let the previous writer finish without holding up the poller or the upgrade.
        return (Worker.background_held(self) or getattr(getattr(self, "control", None), "peer_onboarding", False)
                or getattr(self, "applying_upgrade", False) or getattr(self, "upgraded", False))

    def onboarding_finished(self, _task=None):
        if not getattr(self, "stopping", False):
            if control := getattr(self, "control", None):
                control.update()
            self.wake_if_idle()

    def lease_state_report(self) -> dict:
        """LEASE-DIAG: what this process is doing about taking work right now. Fixed fields only:
        limit (effective concurrency limit), running (tasks on this worker now), waiting (a lease
        long-poll is open), phase: idle | running | waiting | at_limit | backoff. Re-read at every
        heartbeat; never includes task ids, paths, accounts or content."""
        try:
            running = len(getattr(self, "running", None) or {}) + len(Worker.peer_tasks(self))
        except TypeError:
            running = 0
        try:
            limit = max(0, int(getattr(self, "max_concurrency", 0) or 0))
        except (TypeError, ValueError):
            limit = 0
        poll = getattr(self, "lease_poll", None)
        done = getattr(poll, "done", None)
        waiting = bool(poll is not None and callable(done) and not done())
        if getattr(self, "lease_backoff", False):
            phase = "backoff"
        elif limit and running >= limit:
            phase = "at_limit"
        elif waiting:
            phase = "waiting"
        elif running:
            phase = "running"
        else:
            phase = "idle"
        return {"limit": limit, "running": running, "waiting": waiting, "phase": phase}

    def runtime_report(self) -> dict:
        # Read the guard even at the concurrency limit, where the lease loop
        # does not poll. Keep the existing four-field lease_state wire format.
        return {"trust_mode": trust.machine_mode(), "work_root_warning": self.work_root_warning,
                # Explicit null also clears any earlier hard cap on mixed-version servers.
                "slot_cap": None, "slot_cap_hint": config.worker_slot_cap(),
                "admission_paused": self.lease_held(),
                **({"admission_reason": SLOW_REASON} if getattr(getattr(self, "beat", None), "paused", False) else {})}

    def onboard_report(self) -> dict:
        """the public key and fingerprint (never the private key) and the last self-check."""
        out = {}
        key = getattr(self, "ssh_key", None)
        if key and key.get("public_key"):
            out["ssh_key"] = {"public_key": key["public_key"], "fingerprint": key["fingerprint"]}
        elif key and key.get("error_code"):
            out["ssh_key"] = {"error_code": key["error_code"]}
        if getattr(self, "capabilities", None):
            out["capabilities"] = self.capabilities
            prov = getattr(self, "provisioner", None)
            if prov is not None:   # each item's install state (安装中 / 已装好 / 安装失败 / 需登录)
                out["capabilities"] = self.capabilities | {"items": prov.annotate(self.capabilities.get("items") or {})}
        return out

    RUSTDESK_EVERY = 600   # look again every 10 minutes (installing it does not need a worker restart)

    async def rustdesk_report(self) -> dict:
        """{"rustdesk": {installed, id | error_code}} for the heartbeat (read only, never a password).
        A failure is an error code: it never stops a heartbeat or the taking of orders."""
        at = getattr(self, "rustdesk_at", None)
        if at is None or time.monotonic() - at >= Worker.RUSTDESK_EVERY:
            try:
                self.rustdesk_state = await Worker.reading(self, "rustdesk", rustdesk.detect)
            except asyncio.TimeoutError:     # still looking: the next beat has it
                return {"rustdesk": self.rustdesk_state} if getattr(self, "rustdesk_state", None) else {}
            except Exception:
                self.rustdesk_state = {"installed": False, "error_code": "RUSTDESK_DETECT_FAILED"}
            self.rustdesk_at = time.monotonic()
        state = getattr(self, "rustdesk_state", None)
        return {"rustdesk": state} if state else {}

    def note_onboard(self, reply) -> None:
        """The server registered this machine's deploy key since the last check: check repo_access again now.
        also the repositories the site works on (work_repos)."""
        Worker.note_work_repos(self, reply)
        at = reply.get("deploy_key_registered_at") if isinstance(reply, dict) else None
        if isinstance(at, str) and at != getattr(self, "deploy_key_seen", None):
            prev, self.deploy_key_seen = getattr(self, "deploy_key_seen", None), at
            access = ((getattr(self, "capabilities", None) or {}).get("items") or {}).get("repo_access")
            # a newer registration, or the first one heard of while the last check found no access
            if prev is not None or getattr(self, "onboarding_busy", False) or (access is not None and (not access.get("ok") or any(
                    r.get("via") != "deploy_key" for r in (access.get("repos") or {}).values()))):
                self.selfcheck_only = {"repo_access"}
                self.selfcheck_wake.set()
        Worker.note_provision_retry(self, reply)

    def note_gemini(self, reply) -> None:
        """The owner's Gemini switch and the site's model for it (`gemini` in the reply). Beside the heartbeat: the
        check runs agy, which may take up to 40 seconds."""
        if machine_info.is_cloud_host(getattr(self, "host", None)):
            return
        said = gemini.site_setting(reply)
        task = getattr(self, "gemini_task", None)
        if said is False or said == adapters.gemini_site or (task and not task.done()):
            return

        async def follow():
            try:
                changed = await gemini.apply_site(self, reply)
                if changed:
                    log("gemini: " + ("on" if "gemini" in self.adapters else "off or waiting for a model")
                        + ", as set in the page")
                    await self.register()
            except Exception as e:
                log(f"gemini setting not applied: {type(e).__name__}")
        self.gemini_task = asyncio.create_task(follow())

    def note_work_repos(self, reply) -> None:
        """`work_repos` in the register / heartbeat reply = the repositories this site works on (the
        server's deploy-key list; [] on a site that selected none). It counts only while this machine's own
        AGENT_RUNTIME_REPOS is unset; a server that does not send it (older code) leaves the legacy default.
        A change after the first check runs the whole check again (mirrors, access, what they need)."""
        repos = reply.get("work_repos") if isinstance(reply, dict) else None
        if not isinstance(repos, list):
            return
        clean = []
        for r in repos[:20]:
            if isinstance(r, str) and WORK_REPO_RE.match(r.strip()) and r.strip() not in clean:
                clean.append(r.strip())
        before = config.work_repos()
        config.set_site_repos(clean)
        if config.explicit("AGENT_RUNTIME_REPOS") or clean == before:
            return
        log(f"repositories from the server: {','.join(clean) or 'none'} (was {','.join(before) or 'none'})")
        if getattr(self, "capabilities", None) is not None and hasattr(self, "selfcheck_wake"):
            self.selfcheck_reason, self.selfcheck_only = "repos", None
            self.selfcheck_wake.set()

    def note_provision_retry(self, reply) -> None:
        """「重试安装」 on /admin reaches the worker as {item: requested_at} in the heartbeat reply.
        A request seen for the first time after a start counts only when it is recent (a restart is not a click)."""
        prov = getattr(self, "provisioner", None)
        asks = reply.get("provision_retry") if isinstance(reply, dict) else None
        if prov is None or not isinstance(asks, dict) or Worker.onboarding_held(self):
            return
        prev = getattr(self, "provision_seen", None)
        first, seen = prev is None, dict(prev or {})
        retried = []
        for item, at in asks.items():
            if not isinstance(at, (int, float)) or seen.get(item) == at:
                continue
            seen[item] = at
            if (not first or time.time() - at < 600) and prov.retry(item):
                retried.append(item)
        self.provision_seen = seen
        if retried:
            log("provision: retry asked for " + ",".join(retried))
            Worker.provision_kick(self)

    def provision_kick(self) -> list:
        """Start the background installs the last check calls for (never blocks; nothing while stopping)."""
        prov = getattr(self, "provisioner", None)
        if (prov is None or getattr(self, "stopping", False) or not getattr(self, "capabilities", None)
                or Worker.onboarding_held(self)):
            return []
        try:
            started = prov.kick(self.capabilities.get("items") or {})
            for item in started:
                prov.tasks[item].add_done_callback(self.onboarding_finished)
            return started
        except RuntimeError:     # no running loop (a test stand-in)
            return []

    async def provision_install(self, item: str) -> Optional[dict]:
        token = runtime.guard_checkpoint.set(self.provision_checkpoint)
        try:
            return await asyncio.to_thread(selfcheck.run_item, [sshkey.slug(r) for r in self.repos()], self.mirror_of,
                                           item, lambda s: log(f"provision: {s}"))
        finally:
            runtime.guard_checkpoint.reset(token)

    async def provision_repair(self, item: str, code: str, state: dict) -> dict:
        """before a new try of `item`, the repair common/autofix registers for `code` (delete a cut or
        altered download, rebuild a directory, move to this user's own tools directory ...). ENV_BUILD_FAILED also
        fetches the repositories' code again. Raises RuntimeFail when the repair itself cannot be done."""
        from common import autofix
        action = autofix.entry(code).get("repair")
        token = runtime.guard_checkpoint.set(self.provision_checkpoint)
        try:
            done = await asyncio.to_thread(runtime.repair, action, None, path=state.get("path"),
                                           volume=state.get("volume"))
            if action == "rebuild_env" and self.repos():
                fetched = await asyncio.to_thread(prep.prewarm, self.work_root, ",".join(self.repos()),
                                                  config.get("AGENT_RUNTIME_GIT_BASE") or "", runtime_only=True)
                done += [f"mirror {r}: {what}" for r, what in fetched]
        finally:
            runtime.guard_checkpoint.reset(token)
        log(f"provision {item}: repaired for {code} ({action}): " + ("; ".join(done)[:300] or "nothing to remove"))
        return {"action": action, "done": done}

    def provision_result(self, item: str, result: Optional[dict]) -> None:
        """An install ended: its result replaces the item in the report the next heartbeat (15 s) carries, so the
        server hands this machine the tasks that need it from then on."""
        caps = self.capabilities or {"schema": selfcheck.SCHEMA, "items": {}}
        items = dict(caps.get("items") or {})
        if result is None:
            items.pop(item, None)
        else:
            items[item] = result
        self.capabilities = caps | {"items": items}
        try:
            selfcheck.save(self.state_dir, self.capabilities)
        except OSError as e:
            log(f"self-check not saved: {type(e).__name__}")

    async def provision_loop(self) -> None:
        """Retries after their backoff (the next check would also do it, but that may be 6 hours away)."""
        while True:
            await asyncio.sleep(60)
            if not Worker.onboarding_held(self) and not getattr(self, "onboarding_busy", False):
                self.provision_kick()
                Worker.mirror_watch(self)
                # A newly provisioned sandbox can become usable after registration.
                # Only a fresh registration may add the capability again.
                if (getattr(self, "trial_ready", None) is False and not self.stopping
                        and await asyncio.to_thread(trial_sandbox.ready)):
                    await self.register()

    @staticmethod
    def waits_for_mirror(caps: Optional[dict]) -> bool:
        """Any repository's python / engine result is MIRROR_MISSING (whatever the merged code says)."""
        items = (caps or {}).get("items") or {}
        for name in ("python", "engine"):
            r = items.get(name) or {}
            if r.get("code") == "MIRROR_MISSING" or any(isinstance(v, dict) and v.get("code") == "MIRROR_MISSING"
                                                       for v in (r.get("repos") or {}).values()):
                return True
        return False

    def mirror_waiting(self) -> list[str]:
        """repositories the last check could not judge because their mirror was not there
        (MIRROR_MISSING) and that this machine may read (repo_access ok for them): a fetch is due, not an install."""
        items = ((getattr(self, "capabilities", None) or {}).get("items") or {})
        access = ((items.get("repo_access") or {}).get("repos") or {})
        waiting = []
        for name in ("python", "engine"):
            r = items.get(name) or {}
            for repo, rr in (r.get("repos") or {}).items():
                if (isinstance(rr, dict) and rr.get("code") == "MIRROR_MISSING" and (access.get(repo) or {}).get("ok")
                        and repo not in waiting):
                    waiting.append(repo)
        return waiting

    def mirror_watch(self, now: Optional[float] = None) -> bool:
        """Called every minute beside the installer: when a readable repository's mirror is still missing, run the
        whole check again (it fetches the mirror first, then installs what the repository needs) after a backoff of
        MIRROR_RETRY_S (1, 5, 15, 30, then every 60 min), so a first check that ran before the mirror was fetched
        does not stay wrong for hours. A repository this machine may not read waits for its access (the deploy key
        flow), it is never fetched or installed for. -> whether a check was asked for."""
        now = time.monotonic() if now is None else now
        caps = getattr(self, "capabilities", None)
        if not caps or caps.get("running") or getattr(self, "onboarding_busy", False) or getattr(self, "stopping", False):
            return False
        if not Worker.mirror_waiting(self):
            self.mirror_tries = 0
            self.mirror_retry_at = None
            return False
        tries = getattr(self, "mirror_tries", 0) or 0
        due = getattr(self, "mirror_retry_at", None)
        if due is None:      # first sight of the wait: the first retry after MIRROR_RETRY_S[0]
            self.mirror_retry_at = now + MIRROR_RETRY_S[0]
            return False
        if now < due or self.selfcheck_wake.is_set():
            return False
        self.mirror_tries = tries + 1
        self.mirror_retry_at = now + MIRROR_RETRY_S[min(self.mirror_tries, len(MIRROR_RETRY_S) - 1)]
        log(f"mirror still missing for {','.join(Worker.mirror_waiting(self))}: checking again (try {self.mirror_tries})")
        self.selfcheck_reason, self.selfcheck_only = "mirror", None
        self.selfcheck_wake.set()
        return True

    def repos(self) -> list[str]:
        """AGENT_RUNTIME_REPOS when set, else the server's work_repos, else the legacy default."""
        return config.work_repos()

    def mirror_of(self, repo: str) -> Optional[Path]:
        return runtime.find_mirror(self.work_root, repo)

    async def selfcheck_once(self, why: str, only: Optional[set] = None) -> dict:
        code = self.check_code
        previous = self.capabilities or selfcheck.load(self.state_dir)
        self.capabilities = (previous or {"items": {}}) | {"running": True, "trigger": why}
        log(f"self-check ({why}{', ' + ','.join(sorted(only)) if only else ''}) started")
        token = runtime.guard_checkpoint.set(self.provision_checkpoint)
        try:
            # the check only looks; provision_kick installs what it found missing, in the background
            items = await asyncio.to_thread(selfcheck.run, [sshkey.slug(r) for r in self.repos()], self.mirror_of,
                                            None, config.get("AGENT_RUNTIME_GIT_BASE") or "", self.last_probe,
                                            only, lambda s: log(f"self-check: {s}"),
                                            functools.partial(runtime.check_repo, install=False))
        finally:
            runtime.guard_checkpoint.reset(token)
        self.capabilities = selfcheck.report(items, why, code, False, previous, full=not only,
                                             repos=[sshkey.slug(r) for r in self.repos()])
        self.capabilities["full_at"] = (previous.get("full_at", previous.get("at")) if only and previous
                                        else self.capabilities["at"])
        try:
            await asyncio.to_thread(selfcheck.save, self.state_dir, self.capabilities)
        except OSError as e:
            log(f"self-check not saved: {type(e).__name__}")
        bad = {k: v.get("code") for k, v in self.capabilities["items"].items() if not v.get("ok")}
        log("self-check done: " + (", ".join(f"{k}={c}" for k, c in sorted(bad.items())) if bad else "all ok"))
        return self.capabilities   # the next heartbeat (at most HEARTBEAT_SECONDS) carries it

    def provision_checkpoint(self) -> None:
        """Called in the background thread between install steps and before writing download chunks. A red line
        (or its cleanup) pauses provisioning downloads only; it holds neither orders nor an idle upgrade."""
        while self.guard_held() and not self.stopping:
            time.sleep(0.5)
        if self.stopping:
            raise asyncio.CancelledError

    async def selfcheck_loop(self, prewarm_only: bool = False) -> None:
        previous = selfcheck.load(self.state_dir)
        why = selfcheck.trigger(previous, self.check_code)
        interval = selfcheck.hours() * 3600
        last_full = previous.get("full_at", previous.get("at", 0)) or 0
        if previous and why == "startup" and (not interval or time.time() < last_full + interval):
            self.capabilities = previous
            why = None
            if selfcheck.repos_of(previous) != sorted(sshkey.slug(r) for r in self.repos()):
                why = "repos"     # the saved report is about other repositories
        while True:
            while (self.guard_held() or Worker.onboarding_held(self)
                   or (self.git_check and not self.git_check.done())):
                await asyncio.sleep(1)
            # No await between checking the upgrade state and marking ourselves busy. The lease loop
            # remains independent. Include prewarming, downloads and the final atomic report write.
            self.onboarding_busy = True
            only, self.selfcheck_only = self.selfcheck_only, None
            if why == "key" and Worker.waits_for_mirror(self.capabilities):
                only = None  # access to a new machine's first mirror also unlocks runtime provisioning
            try:
                if self.repos() and not only:
                    await (self.prewarm(why) if why == "mirror" else self.prewarm())
                if prewarm_only:
                    return
                if why and self.guard_held():
                    # Waiting out a red line is not 备料: it must not hold an idle upgrade (onboarding_busy), or a
                    # machine whose disk stays tight never upgrades. Re-enter busy only with no upgrade under way.
                    self.onboarding_busy = False
                    Worker.onboarding_finished(self)
                    while (self.guard_held() or Worker.onboarding_held(self)
                           or (self.git_check and not self.git_check.done())):
                        await asyncio.sleep(1)
                    self.onboarding_busy = True
                if why:
                    if not only:
                        last_full = time.time()
                    report = await self.selfcheck_once(why, only)
                    last_full = report.get("full_at", last_full)
                    self.provision_kick()
                elif self.capabilities:
                    self.provision_kick()   # a start within the interval: what the last check found missing
            except Exception as e:
                log(f"self-check failed: {type(e).__name__}")
                if self.capabilities:
                    self.capabilities["running"] = False
                failed = True
            else:
                failed = False
            finally:
                self.onboarding_busy = False
                Worker.onboarding_finished(self)
            timeout = max(0, last_full + interval - time.time()) if interval else None
            if failed and timeout is not None:
                timeout = max(timeout, 60)   # a failure before the check started is no busy loop
            try:
                await asyncio.wait_for(self.selfcheck_wake.wait(), timeout=timeout)
                why = getattr(self, "selfcheck_reason", None) or "key"
                self.selfcheck_reason = None
            except asyncio.TimeoutError:
                why = "periodic"
                self.selfcheck_only = None
            self.selfcheck_wake.clear()

    async def launch(self, adapter, prompt, workdir, session, *stops) -> None:
        """adapter.submit, which ends only when the CLI has read the whole prompt. A CLI that never does is ended by
        whatever ends the order: one of stops (events), or the worker stopping."""
        starting = asyncio.create_task(adapter.submit(prompt, workdir, resume=session))
        halts = [asyncio.create_task(e.wait()) for e in stops]
        try:
            while not starting.done():
                await asyncio.wait([starting, *halts], timeout=0.5, return_when=asyncio.FIRST_COMPLETED)
                if (self.stopping or any(e.is_set() for e in stops)) and getattr(adapter, "proc", None) is not None:
                    await asyncio.wait([starting], timeout=0.5)
                    if not starting.done():
                        await adapter.cancel()
                        await asyncio.wait([starting], timeout=5)
                        starting.cancel()
                        await asyncio.gather(starting, return_exceptions=True)
                        return              # result() has the rest
                elif not starting.done() and any(h.done() for h in halts):
                    await asyncio.wait([starting], timeout=0.5)     # not even launched yet
            await starting
        finally:
            for task in (starting, *halts):
                task.cancel()

    async def reading(self, name, fn, *args):
        """One reading of this machine for a heartbeat or a renewal, in threads of their own (worker/threads.py)."""
        kept = self.__dict__.setdefault("_readings", {})
        return await kept.setdefault(name, threads.Reading()).get(fn, *args)

    async def machine_report(self) -> dict:
        """the computer's own name and model (read once) and its free memory / disk (read each time).
        Never fails and never waits behind a stalled volume: the readings run in the control pool with a
        timeout, and a timeout sends the last good values instead of holding the heartbeat back."""
        try:
            if self.identity is None:
                self.identity = await Worker.reading(self, "identity", wsl.startup_identity)
            mem = getattr(self, "mem_sample", None)   # mem_sample_loop; never wait for ps
            if not mem:
                mem = {"high": False, "tasks": dict.fromkeys(Worker.peer_tasks(self))}
            if shared := getattr(self, "shared_memory", None):
                mem = mem | shared
            elif (group := getattr(getattr(self, "tracker", None), "cgroup_memory", None)):
                # Registration precedes the first memory edge sample.
                try:
                    mem = mem | await Worker.reading(self, "group", group.orders)
                except asyncio.TimeoutError:
                    pass
            if check := getattr(self, "memory_protection", None):
                mem = dict(mem, protection=check)
            ticks = await Worker.reading(self, "cpu", machine_info.cpu_ticks)
            try:
                resources = dict(await Worker.reading(self, "resources", machine_info.read_resources, self.work_root))
            except asyncio.TimeoutError:   # the work disk does not answer: the rest is still worth sending
                log("machine info: the work disk does not answer")
                resources = {}
            free, total = resources.get("disk_free_mb"), resources.get("disk_total_mb")
            self._disk_sample = (free, total) if free is not None and total else None
            at = time.monotonic()
            before, prior = getattr(self, "_cpu_sample", (at, None))
            if at - before >= 1 or prior is None:
                if ticks is not None or prior is None:
                    self._cpu_sample = at, ticks
                busy = machine_info.cpu_busy_pct(prior, ticks)
                if busy is not None and at - before <= 60:
                    resources["cpu_busy_pct"] = busy
            return {"machine": (self.identity or {}) | resources | ({"mem": mem} if mem else {})}
        except Exception as e:
            log(f"machine info not read: {type(e).__name__}")
            return {}

    async def mem_sample_once(self) -> None:
        """What the server needs to admit orders on real memory: sustained pressure, and each order's process tree."""
        gate = self.__dict__.setdefault("mem_gate", mempressure.PressureGate())
        info = await asyncio.to_thread(mempressure.read_level)
        was, high = gate.high, gate.update(info)
        if lane := getattr(self, "openai_lane", None):
            lane.warm.memory = info
            if high or info.get("level") in (mempressure.TIGHT, mempressure.CRITICAL):
                await lane.warm.trim(clear=True)
        await ide_warm.relieve(self, info, high or info.get("level") != mempressure.OK)
        if high != was:
            log(f"memory pressure {'high: no new orders for now' if high else 'back to normal: taking orders again'}"
                f" (psi some {info.get('psi_some')} full {info.get('psi_full')}, mac level {info.get('mac_level')},"
                f" swap {info.get('swap_pct')}%, {info.get('avail_mb')} MB available; running orders go on)")
        procs = [(tid, getattr(a, "proc", None)) for tid, a in list(self.live_adapters.items())]
        procs += [(tid, owner.get("proc")) for tid, owner in list(getattr(self, "installers", {}).items())]
        roots = [(tid, p.pid) for tid, p in procs if p is not None and p.returncode is None]
        tasks = await asyncio.to_thread(mempressure.task_sizes, roots, set(Worker.peer_tasks(self)),
                                        getattr(self, "control", None))
        self.mem_sample = {"high": high, "tasks": tasks,
                           **{k: info.get(k) for k in ("psi_some", "psi_full", "mac_level", "swap_pct")}}

        if high != was and (event := getattr(self, "admission_changed", None)):
            event.set()

    async def protection_loop(self) -> None:
        # No permission probe, systemd call or cgroup repair on the heartbeat path.
        while True:
            try:
                kind = getattr(self, "machine_type", None)
                if kind != machine_type.labels.SHARED and not machine_type.tasks_only(self):
                    publisher = await asyncio.to_thread(machine_type.release_timer_installed)
                    check = await asyncio.to_thread(shield.check, publisher, worker_name=self.name)
                    if (check and check["state"] == "split" and
                            (kind == machine_type.labels.DEDICATED or publisher)):
                        await asyncio.to_thread(shield.enable_split, check["service"])
                    if check != getattr(self, "memory_protection", None):
                        self.memory_protection = check
                        self.admission_changed.set()
            except Exception as e:
                log(f"memory protection: {type(e).__name__}")
            await asyncio.sleep(300)

    async def memory_edge_loop(self) -> None:
        """Detect crossing the lease floor without running the process-tree sampler faster. Reads memory only:
        the work disk may be an external volume that stalls, and this loop runs every 0.4 s."""
        low = None
        while True:
            try:
                group = getattr(getattr(self, "tracker", None), "cgroup_memory", None)
                read = group.lease_memory if group else machine_info.read_memory
                sample = await Worker.reading(self, "memory", read) or {}
                avail = sample.get("mem_avail_mb")
                if group:
                    self.shared_memory = {k: v for k, v in sample.items() if not k.startswith("mem_")}
                    if "orders_high_mb" in sample:
                        left = sample["orders_high_mb"] - sample["orders_used_mb"]
                        avail = min(avail, left) if avail is not None else left
                if avail is not None:
                    current = avail < mempressure.HOLD_MB
                    if current != low and (low is not None or current):
                        self.admission_changed.set()
                    low = current
            except Exception:
                pass
            await asyncio.sleep(0.4)

    async def self_stats_loop(self) -> None:
        """What this process takes (worker/selfstat.py), for the heartbeat and the launcher."""
        reading = threads.Reading()
        while True:
            try:
                self.self_stats = await reading.get(selfstat.read, len(asyncio.all_tasks()), wait=selfstat.SECONDS)
            except Exception as e:
                self.self_stats = None
                log(f"own figures: {type(e).__name__}")
            await asyncio.sleep(selfstat.SECONDS)

    async def mem_sample_loop(self) -> None:
        while True:
            try:
                await self.mem_sample_once()
            except Exception as e:
                log(f"memory sample: {type(e).__name__}")
            await asyncio.sleep(max(1, HEARTBEAT_SECONDS))

    async def priority_loop(self) -> None:
        """A command of a running order in a session of its own starts at the normal share again: lower it too."""
        if not await asyncio.to_thread(priority.autogroup):
            return
        while True:
            try:
                procs = [getattr(a, "proc", None) for a in list(self.live_adapters.values())
                         if getattr(a, "low_priority", False)]
                roots = [p.pid for p in procs if p is not None and p.returncode is None]
                if roots:
                    await asyncio.to_thread(priority.sessions, roots)
            except Exception as e:
                log(f"priority: {type(e).__name__}")
            await asyncio.sleep(PRIORITY_SECONDS)

    def note_station(self, reply, started) -> None:
        self.station = None
        if not isinstance(reply, dict) or reply.get("sampleproject_station_site") is not True:
            return
        num = reply.get("machine_num")
        if self.worker_id and type(num) is int and num in deployment.STATION_NUMBERS:
            self.station = (self.worker_id, num, started + 3 * HEARTBEAT_SECONDS)

    def executor_env(self, task, extra):
        env = dict(extra)
        env.pop("sampleproject_STATION", None)
        if task.get("sampleproject_station_task") is not True or task.get("project") != "default":
            return env
        station = getattr(self, "station", None)
        num = task.get("sampleproject_machine_num")
        if (station and type(num) is int and station[0] == self.worker_id
                and station[1] == num and time.monotonic() < station[2]):
            env["sampleproject_STATION"] = str(num)
        else:
            # Missing env alone would allow the engine to fall back to a local station file.
            env["sampleproject_DISTILL_FORBIDDEN"] = "1"
        return env

    def note_slots(self, reply) -> None:
        """Apply server slots directly, including on re-registration."""
        kind = reply.get("machine_type") if isinstance(reply, dict) else None
        if kind in (machine_type.labels.DEDICATED, machine_type.labels.SHARED):
            self.machine_type = kind
        num = reply.get("machine_num") if isinstance(reply, dict) else None
        if type(num) is not int or num < 0:
            num = None
        if num != getattr(self, "guard_machine", None):
            self.guard_machine = num
            names = ([f"{num}#"] if num is not None else []) + [self.name, self.host]
            self.guard_limits = resguard.Limits.load(config.get, names)
        n = config.worker_concurrency(concurrency_from(reply, self.local_concurrency, self.max_concurrency))
        if n != self.max_concurrency:
            log(f"slots: effective limit {n} at once on this machine (was {self.max_concurrency})")
        self.max_concurrency = n

    async def drain_maintenance(self) -> None:
        """停机维护 only (never for an upgrade): take nothing new; wait for the running orders up to
        MAINTENANCE_DRAIN_SECONDS, then hand back what is left (WORKER_UPGRADE, a free requeue). Keeps heartbeat
        and renewal alive; returns once nothing runs or maintenance was called off."""
        if not self.running:
            return
        if self.drain_deadline is None:
            self.drain_deadline = time.monotonic() + MAINTENANCE_DRAIN_SECONDS
            log(f"停机维护: no new orders; draining {len(self.running)} tasks for up to {MAINTENANCE_DRAIN_SECONDS}s")
        self.maintenance_changed.clear()
        changed = asyncio.create_task(self.maintenance_changed.wait())
        try:
            while self.running and self.maintenance:
                left = self.drain_deadline - time.monotonic()
                if left <= 0:
                    log(f"停机维护 deadline: handing back {len(self.running)} tasks")
                    # Same watchdog path as memory eviction. The adapter exits before /complete;
                    # its renewer stays live until the server acknowledges or fences this lease.
                    # A task still preparing registers its stop later: keep marking until all are gone.
                    while pending := [t for t in self.running.values() if not t.done()]:
                        for tid in list(self.running):
                            if tid in self.task_stops:
                                stop, stopped, *_ = self.task_stops[tid]
                                if not stop:
                                    stop.append(("WORKER_UPGRADE", "worker maintenance drain deadline"))
                                    stopped.set()
                        await asyncio.wait(pending, timeout=1)
                    break
                await asyncio.wait([changed, *self.running.values()], timeout=left,
                                   return_when=asyncio.FIRST_COMPLETED)
                if changed.done():
                    self.maintenance_changed.clear()
                    changed = asyncio.create_task(self.maintenance_changed.wait())
        finally:
            changed.cancel()

    async def git_in_place(self) -> None:
        """Busy with a pending commit: when the worker's own runtime is the same (e.g. only server/ changed),
        note it now; it needs no restart. Runs beside the lease loop: never stops or holds back an order."""
        sha = self.git_to
        control = getattr(self, "control", None)
        if control:
            control.checking = sha
        try:
            restart = await asyncio.to_thread(upgrade.git_needs_restart, sha)
        except Exception as exc:
            if sha != self.git_to:
                return
            self.upgrade_blocked = str(exc)[:200] if isinstance(exc, upgrade.Blocked) else None
            self.upgrade_failed = not isinstance(exc, upgrade.Blocked)
            log(f"upgrade preflight failed: {type(exc).__name__}")
            if control and self.upgrade_failed:
                control.fail(sha, supervisor.PREFLIGHT_FAILED)
            else:
                self.upgrade_retry_at = time.monotonic() + 600
            return
        finally:
            if control:
                control.checking = None
        # resource warnings do not hold it; do_git_upgrade itself checks cleanup in progress and free disk
        if sha == self.git_to and Worker.parallel_work(self) and not self.maintenance:
            if not restart:
                await self.do_git_upgrade(allow_restart=False)
            elif getattr(self, "control", None) and not self.upgrade_hold(busy_ok=True):
                await self.control.stage()

    async def try_upgrade(self) -> None:
        """Beside the lease loop, before an idle machine switches in place: the new version is built apart and loaded
        with this machine's interpreter (upgrade.try_out). Orders go on being taken; nothing is changed yet."""
        control, pkg, target, data = self.control, self.upgrade_to, Worker.pending_target(self), None
        said = getattr(self, "online_version", None) or UNNUMBERED
        control.checking = target
        try:
            if pkg:
                r = await self.http.get(self.url + "/install/worker.tar.gz", timeout=120)
                r.raise_for_status()
                data = r.content
            if pkg or await asyncio.to_thread(upgrade.git_needs_restart, target):
                await asyncio.to_thread(upgrade.try_out, control.base, target, pkg, data, python=control.python)
            self.tried = target, data
        except upgrade.Blocked as e:
            if target != Worker.pending_target(self):
                return
            self.upgrade_blocked, self.upgrade_failed = str(e)[:200], False
            self.upgrade_retry_at = time.monotonic() + 600
            log(f"暂不升级到 {said}：{e}；继续运行当前版本，10 分钟后再看")
        except upgrade.NotStartable as e:
            log(f"upgrade trial failed: {type(e).__name__}")
            control.fail(target, handover.FAILED)
        except Exception as e:
            log(f"upgrade preflight failed: {type(e).__name__}")
            control.fail(target, supervisor.PREFLIGHT_FAILED)
        finally:
            control.checking = None
        self.wake_if_idle()

    def launcher_due(self) -> bool:
        """The entry program is not the version that runs here. One that was tried there and did not come up is not
        tried again: a newer one has to come."""
        control = self.control
        return bool(getattr(control, "launcher", None) and not control.paired
                    and control.refused.get("target") != Worker.running_code(self)
                    and time.monotonic() >= control.launcher_retry_at)

    async def try_launcher(self) -> None:
        """Beside the lease loop, before renew_launcher(): see upgrade.try_launcher()."""
        control = self.control
        try:
            await asyncio.to_thread(upgrade.try_launcher, control.base, control.python)
            control.launcher_tried = True
        except Exception as e:
            control.launcher_retry_at = time.monotonic() + 3600
            log(f"入口程序暂不换新（{e if isinstance(e, upgrade.NotStartable) else type(e).__name__}），1 小时后再看")
        else:
            self.stop_polling()

    async def renew_launcher(self) -> bool:
        """Idle and the only generation: the entry installation becomes the code that runs here, on trial like any
        upgrade in place, and the service starts again from it. This is done here because an older launcher
        cannot do it itself: whichever it is, it ends with its only worker and the service manager
        (systemd Restart=always, launchd KeepAlive) starts the new one."""
        control = self.control
        try:
            await asyncio.to_thread(upgrade.replace, control.base, Worker.running_code(self), python=control.python,
                                    version=self.release_version, source=upgrade.INSTALL_DIR)
        except Exception as e:
            control.launcher_retry_at = time.monotonic() + 3600
            log(f"入口程序暂不换新（{type(e).__name__}），1 小时后再看")
            return False
        self.upgraded = True
        log(f"入口程序换成 {self.release_version or UNNUMBERED}；正在重启")
        return True

    def upgrade_refused(self) -> Optional[dict]:
        """The pending version was switched to once, did not come up and was turned back: only a newer one is tried."""
        refused = getattr(getattr(self, "control", None), "refused", None)
        target = Worker.pending_target(self)
        return refused if refused and target and refused.get("target") == target else None

    async def do_git_upgrade(self, *, allow_restart: bool = True) -> bool:
        """Move the checkout to the server's commit; True when files changed (the caller stops the worker).
        A background preflight can only apply a commit that needs no restart (allow_restart=False).
        Only the idle serve loop may authorize a runtime change."""
        if Worker.upgrade_hold(self, busy_ok=True):
            return False
        sha = self.git_to
        version = getattr(self, "online_version", None)
        said = version or UNNUMBERED
        control = getattr(self, "control", None)
        try:
            if control and allow_restart and not Worker.has_jobs(self):
                if await asyncio.to_thread(upgrade.git_needs_restart, sha):     # tried: see try_upgrade()
                    try:
                        await asyncio.to_thread(upgrade.replace, control.base, sha, python=control.python,
                                                version=version)
                    except upgrade.Blocked:
                        if control.base == upgrade.INSTALL_DIR:
                            raise
                        # Someone changed the entry installation by hand. This runtime is clean: go on beside it.
                        log(f"安装目录有本机改动，{said} 改用并行交接")
                        control.alongside = sha
                        await control.stage()
                        return False
                    self.git_to, self.upgrade_blocked, self.upgrade_failed = None, None, False
                    self.release_version, self.upgraded = version, True
                    log(f"已升级到 {said}；正在重启")
                    return True
            changed = await asyncio.to_thread(upgrade.git_apply, sha,
                                              allow_restart=allow_restart and not Worker.has_jobs(self))
            self.code, self.git_to, self.upgrade_blocked = upgrade.git_state(), None, None
            self.upgrade_failed = False
            Worker.set_version(self, sha, version)
            if changed:
                log(f"已升级到 {said}；正在重启")
                self.upgraded = True
            else:
                log(f"已升级到 {said}；工位代码没有变化，无需重启")
            return changed
        except upgrade.Blocked as e:
            self.upgrade_blocked = str(e)[:200]
            self.upgrade_failed = False
            self.upgrade_retry_at = time.monotonic() + 600
            log(f"暂不升级到 {said}：{e}；继续运行当前版本，10 分钟后再看")
        except Exception as e:
            self.upgrade_blocked = None
            self.upgrade_failed = True
            self.upgrade_retry_at = time.monotonic() + 600
            log(f"升级到 {said} 失败（{e!r}）；继续运行当前版本，10 分钟后重试")
        self.code = await asyncio.to_thread(upgrade.git_state) or self.code
        return False

    async def last_report(self) -> None:
        """Before an upgrade restarts the worker: the cleanup report the server has not seen yet, or what a round
        cut short by the upgrade has done so far. Best effort, within LAST_REPORT_SECONDS; never holds the upgrade."""
        try:
            policy = getattr(self, "cleanup_policy", None)
            if policy is not None and not policy.dry_run:
                await Worker.report_cut_short(self, policy)
            report = getattr(self, "cleanup_report", None)
            if not report or report is getattr(self, "cleanup_sent", None):
                return
            r = await asyncio.wait_for(self.send_heartbeat(self.code_report()), timeout=LAST_REPORT_SECONDS)
            log(f"cleanup: 重启前送出最后一份清理报告：HTTP {r.status_code}")
        except Exception as e:   # asyncio.TimeoutError too
            log(f"cleanup: 重启前没能送出最后一份清理报告（{type(e).__name__}），照常升级")

    async def report_cut_short(self, policy) -> None:
        previous = getattr(self, "cleanup_report", None) or {}
        disk = await asyncio.to_thread(threads.disk_usage, deep_cleanup.VOLUME)
        finished = {k: v for k, v in cleanup.finished_summary(policy).items() if not k.startswith("_")}
        for key in ("all_dirs", "task_tmp"):     # this round did not get to count them
            if key not in finished and (previous.get("finished_dirs") or {}).get(key):
                finished[key] = previous["finished_dirs"][key]
        report = {"at": max(int(time.time()), previous.get("at", 0) + 1), "removed": policy.removed,
                  "freed_bytes": finished.get("freed_bytes", 0),
                  "stages": [{"level": 1, "freed_bytes": finished.get("freed_bytes", 0), "free_bytes": disk.free}],
                  "reasons": dict(policy.reasons), "finished_dirs": finished,
                  "notes": [{"code": "cut_short", "detail": "升级重启打断了这一轮清理，重启后继续"}, *policy.notes][:20],
                  **{k: previous[k] for k in ("deep", "confirmed", "breakdown") if previous.get(k)}}
        report.update(pace.report(policy))
        Worker.report_failures(report, policy)
        disk_goal.update(report, disk.total, disk.free)
        self.cleanup_report = report

    async def do_upgrade(self) -> bool:
        """Fetch, check, swap; True when the new code is in place (the caller then stops the worker)."""
        pkg = self.upgrade_to
        version, control = getattr(self, "online_version", None), getattr(self, "control", None)
        try:
            if control:     # downloaded and tried: see try_upgrade()
                await asyncio.to_thread(upgrade.replace, control.base, pkg["sha256"], pkg, self.tried[1],
                                        control.python, version)
                self.release_version = version
            else:
                r = await self.http.get(self.url + "/install/worker.tar.gz", timeout=120)
                r.raise_for_status()
                if not Worker.upgrade_idle(self) or pkg != self.upgrade_to:
                    return False
                await asyncio.to_thread(upgrade.apply, r.content, pkg)
                Worker.set_version(self, pkg["sha256"], version)
            log(f"已升级到 {version or UNNUMBERED}；正在重启")
            self.upgraded, self.upgrade_failed = True, False
            return True
        except Exception as e:
            self.upgrade_failed = True
            self.upgrade_retry_at = time.monotonic() + 600
            log(f"升级到 {getattr(self, 'online_version', None) or UNNUMBERED} 失败（{e!r}）；继续运行当前版本，10 分钟后重试")
            return False

    async def post(self, path: str, json: dict, **kw) -> httpx.Response:
        # the one way out: whatever is sent (registration, heartbeats, events, results, errors; with an adapter,
        # without one, after a failed start) has the worker's own credentials masked. The Authorization header
        # is how the credential is meant to travel, and the only place it does.
        response = await self.http.post(self.url + path, json=scrub(json, own_secrets()), **kw)
        if path in ("/w/register", "/w/heartbeat") and response.status_code == 409:
            from common.reconnect import reconnect
            dest = await asyncio.to_thread(reconnect, self.url, response, config.ENV_FILE, self.name)
            if dest:
                self.url = os.environ["AGENT_RUNTIME_SERVER_URL"] = dest
                self.cleanup_device = machine_type.device_key(dest)
                response = await self.http.post(dest + path, json=scrub(json, own_secrets()), **kw)
        if path == "/w/heartbeat" and response.status_code == 200 and (beat := getattr(self, "beat", None)):
            beat.success(response)
        return response

    async def terminal_installed(self, names) -> None:
        """A configured CLI installed from the pool can join without restarting the worker."""
        configured = {n.strip() for n in config.get("AGENT_RUNTIME_ADAPTERS").split(",")}
        missing = (configured & names) - set(self.adapters)
        if not missing or self.stopping:
            return
        await asyncio.to_thread(resolve_programs, force=True)
        added = [n for n in available(sorted(missing)) if n not in self.adapters]
        if added and not self.stopping:
            self.adapters.extend(added)
            await self.register()

    async def register(self) -> None:
        """Retries forever with backoff: an unreachable server, bad TLS, 401 or 5xx never stop the worker."""
        self.station = None
        self.station_request = getattr(self, "station_request", 0) + 1
        self.station_registering = True
        self.dedicated = None
        while True:
            try:
                started = time.monotonic()
                self.trial_ready = await asyncio.to_thread(trial_sandbox.ready)
                features = worker_features(trial_ready=self.trial_ready)
                r = await self.post("/w/register", {"name": self.name, "host": self.host,
                                                    "device": getattr(self, "cleanup_device", None),
                                                    "adapters": self.adapters,
                                                    **gemini.registration(self),
                                                    "max_concurrency": self.local_concurrency,
                                                    "version": VERSION,
                                                    "features": features,
                                                    **self.code_report(), **self.runtime_report(),
                                                    **self.onboard_report(), **await self.machine_report(),
                                                    **({"restart": note} if (note := getattr(self, "restart_note", None)) else {}),
                                                    **({"self_recovered": seen} if (seen := getattr(
                                                        self, "self_recovered", None)) else {})})
                if r.status_code == 401:
                    raise RuntimeError("401 unauthorized: check AGENT_RUNTIME_WORKER_TOKEN")
                r.raise_for_status()
                self.worker_id = r.json()["worker_id"]
                if beat := getattr(self, "beat", None):
                    beat.success(r)
                control = getattr(self, "control", None)
                if control and getattr(control, "multi", False) and control.active:
                    control.alive()
                cloud_space.note(self, r.json())
                self.station_request += 1
                self.restart_note = None   # told once per process (a later re-register is not a restart)
                self.note_package(r.json())
                self.note_slots(r.json())
                self.note_onboard(r.json())
                Worker.note_gemini(self, r.json())
                self.backoff.reset()
                self.station_registering = False
                if link := getattr(self, "uplink", None):
                    link.note(r.json())
                Worker.note_station(self, r.json(), started)
                if publisher := getattr(self, "publisher", None):
                    publisher.note(r.json(), started)
                log(f"registered as {self.worker_id} at {self.url} adapters={self.adapters} "
                    f"max={self.max_concurrency}")
                return
            except Exception as e:
                await self.backoff.wait("register", e)

    async def send_heartbeat(self, fields: dict) -> httpx.Response:
        if (c := getattr(self, "control", None)) and not c.active:
            self.dedicated = None
            return await uplink.beat(self, {
                "worker_id": self.worker_id, "draining": True, "retrying": self.retrying.copy()})
        # Usage reports and regular beats can overlap. Ignore superseded replies, even after re-registration.
        self.station_request = getattr(self, "station_request", 0) + 1
        request = self.station_request
        started = time.monotonic()
        reply = None
        try:
            response = await Worker._heartbeat(self, fields)
            if response.status_code == 200 and response.content:
                reply = response.json()
            return response
        finally:
            if request == self.station_request and not getattr(self, "station_registering", False):
                dedicated.note(self, reply, started)
                cloud_space.heartbeat_reply(self, reply)
                Worker.note_station(self, reply, started)
                if publisher := getattr(self, "publisher", None):
                    publisher.note(reply, started)

    async def _heartbeat(self, fields: dict) -> httpx.Response:
        report = await self.machine_report()
        report["dedicated"] = dedicated.request(self)
        if isinstance(getattr(self, "http", None), network.Channels):
            report["network_rebuilds"] = self.http.rebuilds
        if getattr(self, "read_volume", None) is not None and "machine" in report:
            report["machine"]["read_volume"] = self.read_volume
        self.check_disk(report.get("machine", {}).get("disk_free_mb"), report.get("machine", {}).get("disk_total_mb"))
        previous = self.cleanup_report
        batch = await asyncio.to_thread(cleanup_audit.pending, self)
        if batch:
            report["cleanup_items"] = batch
        receipt = await asyncio.to_thread(recovery_review.report, self, previous)
        if receipt:
            report["cleanup"] = receipt
        sample = getattr(self, "storage_report", None)
        if sample:
            report["storage"] = sample
        space = getattr(self, "space_report", None)
        if space:   # sent once per hourly measurement
            report["space"] = space
        if getattr(self, "retrying", None):
            report["retrying"] = self.retrying.copy()
        report.update(Worker.guard_report(self))
        # The worst event-loop stall of the last hour (0.0: none): a heartbeat that arrived after a freeze says so.
        watchdog = getattr(self, "beat", None)
        report["loop_stall_max_s"] = round(watchdog.max_stall(), 2) if watchdog is not None else 0.0
        try:   # LEASE-DIAG: fixed-shape optional report; a failure never stops a heartbeat
            report["lease_state"] = Worker.lease_state_report(self)
        except Exception:
            pass
        if isinstance(self, Worker):   # an earlier change (stand-ins used by tests of the heartbeat skip it, as for an earlier change)
            try:
                report.update(cloud_desktop.report(self))
                report.update(await Worker.rustdesk_report(self))
            except Exception:
                pass
        if stats := getattr(self, "self_stats", None):
            report["self"] = stats
        if "usage" not in fields and machine_info.is_cloud_host(getattr(self, "host", None)):
            await Worker.check_cloud_logins(self)
        if (c := getattr(self, "control", None)) and not c.active:
            # Ownership may have changed during the machine readings above.
            return await uplink.beat(self, {
                "worker_id": self.worker_id, "draining": True, "retrying": self.retrying.copy()})
        response = await uplink.beat(self, {
            "worker_id": self.worker_id,
            "features": worker_features(trial_ready=getattr(self, "trial_ready", False)),
            **fields,
            **self.runtime_report(), **Worker.onboard_report(self), **report})
        if response.status_code == 200 and response.content:
            command = response.json()
            if isinstance(self, Worker):
                cloud_desktop.receive(self, command.get("desktop"))
            if command.get("account_tests"):
                account_checks.receive(self, command["account_tests"])
            if batch and command.get("cleanup_ack"):
                await asyncio.to_thread(cleanup_audit.acknowledge, self, batch, command["cleanup_ack"])
            task_deletion.receive(self, command.get("task_cleanup"))
            if command.get("cleanup_now"):
                if command.get("cleanup_id") != self.cleanup_id or not self.cleanup_requested.is_set():
                    log(f"cleanup: 收到立即清理（{command.get('cleanup_id') or '无编号'}）"
                        + ("，本轮清理结束后开始" if getattr(self, "_cleanup_lock", None) and self._cleanup_lock.locked()
                           else ""))
                self.cleanup_id = command.get("cleanup_id")
                if command.get("deep_alert"):
                    self.review_paused = False
                self.cleanup_requested.set()
            if command.get("deep_delete"):
                self.deep_delete = command["deep_delete"]
                self.cleanup_requested.set()
        if response.status_code == 200 and report.get("cleanup"):
            self.cleanup_sent = previous
            recovery_review.acknowledged(self, report["cleanup"])
        if sample and response.status_code == 200 and self.storage_report is sample:
            self.storage_report = None
        if space and response.status_code == 200 and getattr(self, "space_report", None) is space:
            self.space_seen = space
            self.space_report = None
        return response

    async def renew_once(self, tid: Optional[str] = None, owner=None) -> int:
        path = f"/w/tasks/{tid}/renew" if tid else "/w/renew-probe"
        start = time.monotonic()
        status = 0
        try:
            status = (await cloud_space.control_post(self, path, owner or {"worker_id": self.worker_id})).status_code
            result = "ok" if status == 200 else f"failed reason=HTTP_{status}"
        except Exception as exc:
            # Never include request headers, response bodies or exception text in evidence.
            result = f"failed reason={type(exc).__name__}"
        elapsed = round((time.monotonic() - start) * 1000)
        msg = (f"{datetime.now(timezone.utc).isoformat()} worker={self.worker_id} "
               f"task={tid or 'idle-probe'} renew {result} elapsed_ms={elapsed}")
        if status != 200:
            proc = getattr(self.live_adapters.get(tid), "proc", None)
            alive = proc is not None and proc.returncode is None
            try:
                resources = await Worker.reading(self, "resources", machine_info.read_resources, self.work_root)
            except Exception:
                resources = {}
            msg += (f" mem_avail_mb={resources.get('mem_avail_mb')} disk_free_mb={resources.get('disk_free_mb')}"
                    f" agent_alive={alive}")
        log(msg)
        return status

    async def heartbeat_loop(self) -> None:
        """Every HEARTBEAT_SECONDS for as long as the worker runs, busy or idle. 2026-12-18: one slow beat (a
        stuck reading) can no longer hold up the next ones, and a refused beat (not 200) is logged, once per
        change, instead of being dropped silently: the admin card's 「上次通信」 depends on it."""
        last = 200
        while True:
            if changed := getattr(self, "admission_changed", None):
                try:
                    await asyncio.wait_for(changed.wait(), timeout=HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    pass
                changed.clear()
            else:
                await asyncio.sleep(HEARTBEAT_SECONDS)
            control = getattr(self, "control", None)
            if control and not control.active:
                # Renew fallback while draining, without overwriting the running version or lease state.
                if self.retrying or (link := getattr(self, "uplink", None)) and link.orders and link.on(uplink.RENEW):
                    try:
                        await self.send_heartbeat({})
                    except Exception:
                        pass
                continue
            try:
                r = await asyncio.wait_for(self.send_heartbeat(self.code_report()), timeout=HEARTBEAT_TIMEOUT_S)
                handing_over = control and control.active and control.paired and control.candidate
                if handing_over:
                    # A server that is being released answers 502 for some seconds: not this version's fault. No
                    # beat is reported, and the supervisor's BEAT_TIMEOUT decides when it does not come back.
                    if r.status_code >= 500 or r.status_code in (408, 429):
                        continue
                    if r.status_code != 200 or r.json().get("ok") is not True:
                        control.send("bad")
                        continue
                if (handing_over or getattr(control, "multi", False) and control.active and r.status_code == 200
                        and r.json().get("ok") is True):
                    control.send("beat")
                if control and not control.active:
                    continue
                if r.status_code != last:
                    log(f"heartbeat -> HTTP {r.status_code}" + (" (back to normal)" if r.status_code == 200 else ""))
                    last = r.status_code
                if r.status_code == 404:
                    await self.register()
                elif r.status_code == 200:
                    self.note_package(r.json())
                    self.note_slots(r.json())
                    self.note_onboard(r.json())
                    Worker.note_gemini(self, r.json())
                    Worker.note_recheck(self, r.json())
                    if r.json().get("lease_probe") and not self.live_adapters:
                        await self.renew_once()
            except Exception as e:
                if (control and control.active and control.paired and control.candidate
                        and not isinstance(e, (httpx.HTTPError, asyncio.TimeoutError))):
                    control.send("bad")        # an unreachable server is waited for, see above
                last = None
                log(f"heartbeat failed: {e!r}")

    async def prewarm(self, why: Optional[str] = None) -> None:
        """The mirrors of this machine's repositories; for the mirror retry (why="mirror") only the
        ones it waits for that this machine may read, so a repository without access is not fetched again and again."""
        repos = Worker.mirror_waiting(self) if why == "mirror" else self.repos()
        if not repos:
            return
        try:
            done = await asyncio.to_thread(prep.prewarm, self.work_root, ",".join(repos),
                                           config.get("AGENT_RUNTIME_GIT_BASE") or "", runtime_only=True)
            for repo, what in done:
                log(f"mirror {repo}: {what}")
        except Exception as e:   # never stops the worker
            log(f"mirror prewarm failed: {e!r}")

    async def check_cloud_logins(self):
        """Wake only the changed account's probe, without running a model turn on every heartbeat."""
        wakes = getattr(self, "probe_wakes", {})
        names = [a for a in machine_info.CLOUD_ADAPTERS if a in wakes]
        if not names:
            return
        try:
            current = await Worker.reading(self, "cloud_logins", lambda: {a: probes.cloud_login(a) for a in names})
        except asyncio.TimeoutError:
            return
        for name, logged in current.items():
            if logged != getattr(self, "cloud_logins", {}).get(name) and name in wakes:
                wakes[name].set()

    async def probe_once(self, names=None) -> dict:
        """Report each adapter independently, even while a launch is stuck."""
        cloud = machine_info.is_cloud_host(getattr(self, "host", None))
        if names is None:
            names = list(self.adapters)
            if gemini.gemini_requested() and "gemini" not in names:
                names.append("gemini")
        report = {}

        async def check(name):
            if cloud and name not in machine_info.CLOUD_ADAPTERS:
                return
            if name == "gemini" and any(getattr(a, "name", None) == name for a in self.live_adapters.values()):
                return  # personal status checks have their own preflight
            for attempt in range(2):
                idle = not Worker.parallel_work(self)
                probed_at = datetime.now(timezone.utc).isoformat()
                try:
                    if cloud:
                        logged = await asyncio.to_thread(probes.cloud_login, name)
                        self.__dict__.setdefault("cloud_logins", {})[name] = logged
                    if cloud and not logged:
                        r = dict(health="auth", health_reason=probes.PROBE_AUTH, account_type=None)
                    else:
                        r = await probes.probe(name)
                        if cloud and r and r.get("health") in ("ok", "quota", "model"):
                            # Some CLI releases omit the key source in an otherwise successful response.
                            r.setdefault("account_type", "subscription")
                except Exception as e:
                    r = {"health": "error", "health_reason": f"probe failed: {type(e).__name__}"}
                if not r or Worker.background_held(self):
                    break
                waiting = r.get("health_reason") == probes.WAIT_TIMEOUT
                timeout = r["health"] == "timeout" or waiting
                busy = timeout and await asyncio.to_thread(startup.pressure, self)
                if Worker.background_held(self):
                    return
                if name != "gemini":
                    held = name in getattr(self, "startup_blocked", ())
                    r = startup.observe(self, name, r, busy)
                    if held != (name in self.startup_blocked):
                        # Refresh only an outstanding long poll. A delivered lease,
                        # including one still in preparation, keeps its owner.
                        poll = getattr(self, "lease_poll", None)
                        if poll and not poll.done():
                            poll.cancel()
                r = dict(r, probed_at=probed_at)
                if timeout:
                    # A wait after output must never count as a silent launch in startup.observe.
                    r["probe_idle"] = idle and not busy and not Worker.parallel_work(self)
                report[name] = r
                # Report a busy wait immediately. Defer its retry until the machine is free.
                if (r["health"] not in ("timeout", "error") or attempt or (waiting and not r["probe_idle"])
                        or name in getattr(self, "startup_blocked", ())):
                    break
                log(f"health: {name}={r['health']}, probing again")
                await asyncio.sleep(10)
                if Worker.background_held(self):
                    return
            if name not in report or Worker.background_held(self):
                return
            r = report[name]
            self.__dict__.setdefault("last_probe", {})[name] = r
            if name == "claude_code":
                self.claude_fallback = r.get("active_model")
            if getattr(self, "capabilities", None):
                self.capabilities = self.capabilities | {
                    "items": {**self.capabilities.get("items", {}), **selfcheck.login_items({name: r})}}
            if self.worker_id:
                try:
                    await asyncio.wait_for(self.send_heartbeat({"usage": {name: r}}), HEARTBEAT_TIMEOUT_S)
                except Exception as e:
                    log(f"health report failed: {e!r}")
            log(f"health: {name}={r['health']}")

        await asyncio.gather(*(check(name) for name in names))
        return report

    def note_recheck(self, reply):
        # Only wake a sleeping probe. An in-flight check already supplies the next result.
        for name in reply.get("upgrade_recheck", ()):
            if wake := getattr(self, "probe_wakes", {}).get(name):
                wake.set()

    async def probe_loop(self) -> None:
        self.probe_wakes = {}

        async def periodic(name):
            while True:
                start = time.monotonic()
                if Worker.background_held(self):
                    await asyncio.sleep(2)
                    continue
                try:
                    if name is None:
                        volume = await read_probe.check(self.work_root)
                        if volume is not None and not Worker.background_held(self):
                            self.read_volume = volume
                    elif (gemini.gemini_requested() if name == "gemini" else name in self.adapters):
                        await self.probe_once([name])
                except Exception as exc:
                    log(f"health check failed: {type(exc).__name__}")
                due = max(time.monotonic() + 1, start + min(PROBE_SECONDS, 120))
                if name is None:
                    await asyncio.sleep(due - time.monotonic())
                    continue
                wake = self.probe_wakes[name] = asyncio.Event()
                try:
                    while time.monotonic() < due:
                        await asyncio.wait_for(wake.wait(), due - time.monotonic())
                        wake.clear()
                        if machine_info.is_cloud_host(getattr(self, "host", None)):
                            break
                        if Worker.parallel_work(self) or await asyncio.to_thread(startup.pressure, self):
                            continue
                        if not Worker.parallel_work(self):
                            break
                except asyncio.TimeoutError:
                    pass
                finally:
                    self.probe_wakes.pop(name, None)

        # Only the active generation probes. Its peer may still own the frozen orders.
        names = set(self.adapters)
        if web_terminal.enabled():
            names.update(web_terminal.wire.MODES[1:])  # an administrator can install these while we run
        if machine_info.is_cloud_host(getattr(self, "host", None)):
            names.intersection_update(machine_info.CLOUD_ADAPTERS)
        elif "gemini" in ADAPTERS:
            names.add("gemini")     # it can be switched on in the page at any time
        await asyncio.gather(periodic(None), *(periodic(name) for name in names))

    async def cleanup_sessions(self) -> list[str]:
        """Delete session dirs with no new step for SESSION_TTL_DAYS. The server deletes the
        matching sessions rows and says which dirs are expired / still active; dirs it does not
        know at all (orphans) go once their mtime is past the cutoff."""
        ttl_days = float(config.get("AGENT_RUNTIME_SESSION_TTL_DAYS"))
        r = await self.post("/w/sessions/expire", {"worker_id": self.worker_id, "max_age_days": ttl_days})
        r.raise_for_status()
        data = r.json()
        expired, active = set(data.get("expired", [])), set(data.get("active", []))
        cutoff = time.time() - ttl_days * 86400
        removed = []
        for d, at in await pace.run(lambda: [
                (d, d.stat().st_mtime) for d in sorted(self.work_root.glob(SESSION_DIR_PREFIX + "*")) if d.is_dir()]):
            if self.cleanup_policy and self.cleanup_policy.overdue():
                break
            try:
                await pace.run(pace.checkpoint, d.name)
            except pace.TimeUp:
                if self.cleanup_policy:
                    self.cleanup_policy.timed_out = True
                break
            if d.name in expired or (d.name not in active and at < cutoff):
                if await self.remove_idle(d):
                    removed.append(d.name)
        log(f"session cleanup: removed {len(removed)} dir(s), {len(expired)} session row(s) expired")
        return removed

    async def remove_idle(self, path: Path, confirmed=None, repo=None, salvage=False, *,
                          local_pushed=None, managed_proof=None, no_proof=None, aged=False) -> bool:
        if path.name in self.busy_dirs or path.name in self.cleaning:
            if self.cleanup_policy:
                self.cleanup_policy.reasons["running"] += 1
            return False
        if cloud_space.enabled(self) and not (self.cleanup_policy and self.cleanup_policy.dry_run):
            policy = self.cleanup_policy or cleanup.Policy(self.work_root, self.busy_dirs)
            if not cleanup.TASK.fullmatch(path.name):
                ready, _ = await cloud_space.ensure_ready(self, path)
                return ready and await cloud_space.release_verified(self, path, policy, respect_keep=True)
            facts = (getattr(policy, "status", None) or {}).get(cleanup.task_id_of(path.name))
            code = await cloud_cleanup.reclaim(self, policy, path, facts, low=policy.postpone)
            if code:
                policy.reasons[code] += 1
                policy.why = cleanup.FINISHED_LABELS.get(code, code)
                return False
            return True
        self.cleaning[path.name] = asyncio.Event()
        try:
            if getattr(self, "guard_cleaning", False) and not (self.cleanup_policy and self.cleanup_policy.dry_run):
                try:
                    await self.guard_archive(path)
                except Exception as e:   # the archive is a courtesy: deleting is what makes room
                    log(f"guard: evidence of {path.name} not archived: {clean_policy.located(e)}")
            checkout = path / prep.REPO_DIR
            if evict.resume_only(path):     # no checkout left to compare with the server's record
                managed_proof = None
            if managed_proof is not None or await pace.run(cleanup.sparse_candidate, checkout):
                policy = self.cleanup_policy or cleanup.Policy(self.work_root, self.busy_dirs)
                low = salvage and not policy.dry_run and (policy.postpone or policy.second)
                if isinstance(managed_proof, dict) and managed_proof.get("worker_id") == self.worker_id:
                    before = dict(policy.reasons)
                    if await pace.run(policy.attempt, session_slim.remove_finished, policy, path,
                                               managed_proof, confirmed, repo):
                        return True
                    code = self.refused(policy, before)
                    if not low or code not in ("unsafe_path", "unsafe_repo", "dirty", "unpushed_kept", "no_remote"):
                        return False
                    # not exactly what was published (a linked node_modules, an ignored file, ...): judged below
                    policy.reasons[code] -= 1
                    if not policy.reasons[code]:
                        del policy.reasons[code]
                # The server's record only saves the rescue. Without one, below the target, the checkout is judged
                # like any other: nothing unsaved in it, or saved first (示例工位, 2026-12-23: 37 of them stayed)
                elif not low:
                    policy.reasons["unsafe_repo"] += 1
                    policy.why = "稀疏检出，服务端没有给出核对凭据" + (f"（{no_proof}）" if no_proof else "")
                    return False
                if path not in policy.remotes:
                    policy.remotes[path] = await pace.run(self.repo_remote, repo, checkout)
                remote = policy.remotes[path]
                own = confirmed and remote and path.name == cleanup.task_id_of(path.name)
                return await pace.run(
                    cleanup.remove_dir, self.work_root, path, policy, confirmed, remote, True, sparse=True,
                    push_own=self.own_branch_push(path, remote, confirmed) if own else None, aged=aged)
            known = self.cleanup_policy.remotes if self.cleanup_policy else {}
            if salvage and path not in known:
                known[path] = await pace.run(self.repo_remote, repo, checkout)
            remote = known[path] if salvage else None
            if (salvage and isinstance(repo, str) and repo and not prep.is_local_path(repo)
                    and not remote and await asyncio.to_thread((checkout / ".git").exists)):
                # No verified remote. Never enter salvage (including its non-strict fast path) while there is room;
                # below the target the work goes to the ordering side as a bundle, a clean checkout just goes.
                policy = self.cleanup_policy or cleanup.Policy(self.work_root, self.busy_dirs)
                if not local_pushed or local_pushed != confirmed:
                    if policy.dry_run or not (policy.postpone or policy.second):
                        return False
                    return await pace.run(cleanup.remove_dir, self.work_root, path, policy, confirmed, None,
                                                   True, sparse=True, aged=aged)
                return await pace.run(cleanup.remove_local_pushed, self.work_root, path, policy, confirmed)
            own = salvage and confirmed and remote and path.name == cleanup.task_id_of(path.name)
            return await pace.run(
                cleanup.remove_dir, self.work_root, path, self.cleanup_policy, confirmed, remote, salvage,
                push_own=self.own_branch_push(path, remote, confirmed) if own else None, aged=aged)
        finally:
            self.cleaning.pop(path.name).set()

    def repo_remote(self, repo, checkout: Optional[Path] = None) -> Optional[str]:
        """STD-57b: where a task's repo/ checkout came from, from the server's record of the task and this
        machine's mirror (never from the checkout's own, agent-writable config)."""
        if not isinstance(repo, str) or not repo.strip() or prep.is_local_path(repo):
            return None
        try:
            if checkout is not None and not cleanup.inside(self.work_root, checkout / ".git"):
                return None
            return prep.recovery_cache(self.work_root, repo, config.get("AGENT_RUNTIME_GIT_BASE") or "", checkout)
        except (OSError, prep.PrepError):
            return None

    async def cleanup_tasks(self) -> list[str]:
        # Mtime alone says nothing about lease state. Older servers cannot confirm eligibility.
        paths = await pace.run(cleanup.candidates, self.work_root)
        removed = []
        policy = self.cleanup_policy or cleanup.Policy(self.work_root, self.busy_dirs)
        summary = cleanup.finished_summary(policy)   # 「已结束任务目录：删除 N 个，释放 X GB；保留 M 个」

        def key_of(path):
            return path.relative_to(self.work_root).as_posix()

        with pace.step("status"):
            await snapshot_marks.settle(self, policy)
        busy = {p for p in paths if p.name in self.cleaning or (
            task_preserve.reserved(self, p.name) if policy.task_round else p.name in self.busy_dirs)}
        policy.in_use.update(busy)
        for path in busy:
            await pace.run(cleanup.finished_keep, policy, "running", count=False, path=path)
        paths = [p for p in paths if p not in busy]
        retained = await pace.run(lambda: {p for p in paths if session_slim.retained(p)})
        for path in retained:
            await pace.run(cleanup.finished_keep, policy, "session_slim_kept", path=path)
        paths = [p for p in paths if p not in retained]
        order = {n: i for i, n in enumerate(policy.cursor.order([key_of(p) for p in paths]))}
        paths.sort(key=lambda p: order[key_of(p)])
        # Before the older eligibility route can release anything, check queued continuations as well.
        if getattr(policy, "task_round", False):
            # Register the entire tail before the first interruptible status
            # batch. A timeout can prevent even the final accounting pass.
            if not policy.dry_run:
                for path in paths:
                    if path not in policy.considered and not cleanup.known_outcome(policy, path):
                        policy.missed.setdefault(key_of(path), "delete")
            policy.status = {}
            checked = set()
            if not policy.dry_run:
                paths = await pace.run(cloud_cleanup.release_order, self, policy, paths)
                # Persist the same priority order for a short round or a different sweep mode.
                for p in paths:
                    key = key_of(p)
                    if key in policy.missed:
                        policy.missed[key] = policy.missed.pop(key)
            for start in range(0, len(paths), 250):
                if policy.overdue():
                    break
                batch = paths[start:start + 250]
                with pace.step("status"):
                    try:
                        data = await self.task_status(policy, batch)
                    except httpx.TransportError:      # one lost connection is no reason to give the round up
                        await asyncio.sleep(2)
                        data = await self.task_status(policy, batch)
                if data is None:
                    if start:
                        policy.in_use.update(paths[start:])
                        break
                    policy.status = None
                    for p in paths:
                        policy.missed.pop(key_of(p), None)
                    break
                answers = dict(data.get("tasks") or {})
                for tid in data.get("unknown") or ():
                    answers.setdefault(tid, task_preserve.orphan())
                policy.status.update(answers)
                eligible = []
                for p in batch:
                    facts = answers.get(cleanup.task_id_of(p.name))
                    if reason := cloud_cleanup.hold_reason(facts):
                        if getattr(policy, "tasks_only", False):
                            await pace.run(cleanup.finished_keep, policy, reason, path=p)
                        policy.in_use.add(p)
                        policy.missed.pop(key_of(p), None)
                    else:
                        eligible.append(p)
                if not policy.dry_run:
                    # Finish (including the final lease check) before requesting the next batch.
                    await Worker.release_queue(self, policy, summary, eligible, key_of, removed, checked)
            if getattr(policy, "tasks_only", False) or policy.overdue():
                # The unfinished tail belongs to the next verified pass, never
                # to a legacy expiry pass once the work budget has run out.
                if "delete" in policy.phases:
                    policy.phases["delete"]["processed"] = len(policy.considered)
                return removed
            paths = [p for p in paths if p not in checked]
            if policy.status:
                policy.in_use.update(p for p in paths if cleanup.task_id_of(p.name) not in policy.status)
                expired = [p for p in paths if cleanup.expire_due(policy.status.get(cleanup.task_id_of(p.name)))]
                if expired:
                    await self.cleanup_finished(expired, None)
                    processed = set(expired)
                    paths = [p for p in paths if p not in processed]
                    if "delete" in policy.phases:
                        policy.considered.update(p for p in expired if key_of(p) not in policy.missed)
                        policy.phases["delete"]["processed"] = len(policy.considered)
        known = getattr(policy, "status", None) or {}

        def protected(path):
            facts = known.get(cleanup.task_id_of(path.name))
            return path in policy.in_use or cleanup.expire_due(facts)

        async def gone(path, removing, told=None) -> bool:
            """removing() -> bool, never for a path any process has open, maps or runs in (cwd); the directory's
            size counted into the summary when it went, the reason it stayed otherwise. told: what the server said
            about it, for a verdict that stands for some hours (worker/kept.py)."""
            relative = path.relative_to(self.work_root).as_posix()
            cleanup.uncount_kept(policy, path)    # a second try (policy.later): counted anew
            original = told
            told = [told, bool(policy.postpone or policy.second)]
            row = await pace.run(policy.memory.known, "remove", path, told)
            if row:
                policy.remembered.add(path)
                if row.get("unsaved"):
                    policy.unsaved[path] = (row["reason"], row["detail"])
                await pace.run(cleanup.finished_keep, policy, row["reason"], row["detail"] or None, path=path)
                return False
            if policy.overdue():
                await pace.run(cleanup.finished_keep, policy, "not_reached", path=path)
                return False
            policy.cursor.at(relative)
            seen = await pace.run(policy.memory.look, path, told)
            try:
                await pace.run(pace.checkpoint, relative)
                await pace.run(policy.idle, path)
            except pace.TimeUp:
                policy.timed_out = True
                await pace.run(cleanup.finished_keep, policy, "not_reached", path=path)
                return False
            except cleanup.Keep as exc:
                await pace.run(cleanup.finished_keep, policy, exc.code, f"{relative}: {exc.detail}", path=path)
                return False
            except Exception as e:
                if not isinstance(e, cleanup.ERRORS):
                    policy.fail("task_directory", e)
                await pace.run(cleanup.finished_keep, policy, "unknown", f"{relative}: {type(e).__name__}", path=path)
                return False
            started = time.monotonic()
            before, policy.why = dict(policy.reasons), None
            step = "cleanup（第二遍，抢救）" if policy.second else "cleanup"
            try:
                with cleanup.count_removed() as freed:
                    went = await removing()
                    size = freed()
            except pace.TimeUp:
                policy.timed_out, went = True, False
                policy.reasons["not_reached"] += 1
                policy.why = "本轮时间到，下轮接着查"
            if went:
                removed.append(relative)
                await pace.run(cleanup.withheld_only, policy, path)
                summary["removed"] += 1
                summary["freed_bytes"] += size
                log(f"{step}: {relative}: removed, {size / 2**20:.0f} MiB, {time.monotonic() - started:.1f}s")
                return True
            code = self.refused(policy, before)
            why = f"{code}: {policy.why}" if policy.why else code
            if self.put_off(policy, path, lambda: gone(path, removing, original)):
                why = "让路：先删不用抢救的，本轮后面第二遍再抢救"
                policy.reasons[code] -= 1         # not an outcome yet
                if not policy.reasons[code]:
                    del policy.reasons[code]
            elif code == "not_reached":
                policy.cursor.cut(relative)
            else:
                await pace.run(policy.memory.add, "remove", path, told, seen, code, policy.why,
                               unsaved=path in policy.unsaved)
            await pace.run(cleanup.finished_keep, policy, code, count=False, path=path)
            log(f"{step}: {relative}: kept ({why}), {time.monotonic() - started:.1f}s")
            return False
        # an earlier change#: a retry directory whose worktree's repository is gone cannot be used or resumed: it goes first,
        # whatever the server knows (still refused when in use by a running task, a symlink or outside the root).
        orphans = set()
        for path in [] if cloud_space.enabled(self) else await asyncio.to_thread(
                lambda: [p for p in paths if cleanup.orphan_retry(p)]):
            if protected(path) or path.name in self.busy_dirs or path.name in self.cleaning:
                continue
            if await gone(path, lambda path=path: pace.run(
                    cleanup.remove_unowned, self.work_root, path, self.cleanup_policy, "orphan_retry")):
                paths.remove(path)
            else:
                orphans.add(path)
        tried = orphans   # the server let them go but the removal refused: the an earlier change pass would only refuse again
        for start in range(0, len(paths), 250):
            if policy.overdue():
                break
            batch = paths[start:start + 250]
            payload = {"worker_id": self.worker_id, "ids": [p.name for p in batch], "managed_checkout_v1": True}
            if getattr(self, "cleanup_running", None):   # 立即清理 / low disk: the server's short keep applies
                payload["cleanup_id"] = self.cleanup_running
            r = await self.post("/w/tasks/cleanup", payload)
            if r.status_code == 404:
                break
            r.raise_for_status()
            data = r.json()
            eligible, confirmed = set(data["eligible"]), data.get("confirmed", {})
            repos = data.get("repos") or {}   # STD-57b: newer servers; an older one: no rescue push for repo/
            held = data.get("held") or {}
            keep_s = data.get("keep_s")
            if data.get("tight"):
                self.cleanup_tight = True
            for path in batch:
                # an earlier change#: no task on the server at all (unknown_task): this worker's own to delete once it is
                # older than the keep time the server gave (a newer server; an older one sends no keep_s)
                if (not cloud_space.enabled(self) and held.get(path.name) == "unknown_task"
                        and path not in orphans and not protected(path) and type(keep_s) is int and keep_s > 0
                        and path.name not in self.busy_dirs and path.name not in self.cleaning
                        and await pace.run(cleanup.age, path) < time.time() - keep_s
                        and await gone(path, lambda path=path: pace.run(
                            cleanup.remove_unowned, self.work_root, path, self.cleanup_policy, "unknown_aged"))):
                    held.pop(path.name)
            if self.cleanup_policy:
                for code in held.values():   # not_finished / retention / session_latest / unknown_task
                    if isinstance(code, str) and len(code) < 32:
                        self.cleanup_policy.reasons[code] += 1
            for path in batch:
                if policy.overdue():
                    break
                relative = path.relative_to(self.work_root).as_posix()
                if relative not in eligible or path in orphans or protected(path):
                    continue
                # Only the status route can verify per-file receipts and detach old outputs.
                if known.get(cleanup.task_id_of(path.name)) and await pace.run(os.path.lexists, path / "outputs"):
                    continue
                proof = (data.get("managed_checkout_v1") or {}).get(relative)
                missing = (data.get("managed_checkout_missing") or {}).get(relative)
                pushed = (data.get("local_pushed") or {}).get(relative)
                if not await gone(path, lambda path=path, relative=relative, proof=proof, missing=missing,
                                  pushed=pushed, confirmed=confirmed, repos=repos: self.remove_idle(
                        path, confirmed.get(relative), repos.get(relative), salvage=True, local_pushed=pushed,
                        managed_proof=proof, no_proof=missing),
                        [confirmed.get(relative), repos.get(relative), pushed, missing, proof]):
                    tried.add(path)
        # what is left (the server's eligibility above names a directory by the task's own project, so one
        # found elsewhere, or a task the server lets go only by another rule, stayed): fixed rules on the server's
        # facts per task (POST /w/tasks/status). An older server without that route: nothing more.
        left = await pace.run(lambda: [p for p in paths if p not in tried and p.is_dir() and not p.is_symlink()
                                       and str(p) not in getattr(policy, "withheld", {})])
        # a directory the removal above refused (outputs here, ...) still goes once the retention period is over
        await self.cleanup_finished(left, gone, await asyncio.to_thread(
            lambda: [p for p in tried if p.is_dir() and not p.is_symlink()]))
        for p, reason in summary.get("_kept", {}).items():
            if reason == "not_reached":
                policy.missed[key_of(Path(p))] = "delete"
        if "delete" in policy.phases:
            policy.considered.update(p for p in paths if key_of(p) not in policy.missed)
            policy.phases["delete"]["processed"] = len(policy.considered)
        if (getattr(policy, "task_round", False) and "delete" not in policy.phases
                and not getattr(policy, "background_recovery", False)):
            await task_preserve.retry(self, policy)
        try:   # the kept directories by reason and size, the 5 largest named
            await pace.run(cleanup.kept_breakdown, policy)
        except Exception as e:
            log(f"kept breakdown failed: {e!r}")
        return removed

    async def release_queue(self, policy, summary, paths, key_of, removed, checked) -> None:
        """Each directory within a time of its own. One that does not fit keeps its progress on disk, the others go
        on, and it is tried again with twice the time while the pass lasts."""
        queue, surveyed, first = deque((p, 0) for p in paths), False, True
        most = max(pace.directory_seconds(0), pace.share(policy, .6))   # never the whole pass while others wait
        while queue and not policy.overdue():
            path, again = queue.popleft()
            facts, relative = policy.status.get(cleanup.task_id_of(path.name)), key_of(path)
            if (not surveyed and cleanup.expire_due(facts)
                    and await pace.run(os.path.lexists, path / "repo/.git")):
                # Who borrows from whom is one walk for all of them: not on the time of the first.
                surveyed = True
                try:
                    with pace.directory(policy, pace.share(policy, .5)):
                        await pace.run(repo_index.survey, policy)
                except pace.TimeUp:
                    if policy.overdue():
                        return
            low = await pace.run(cloud_cleanup.pressure, self.work_root)
            policy.cursor.at(relative)
            seconds, began = pace.directory_seconds(policy.cursor.tries(relative)), time.monotonic()
            if any(not policy.cursor.tries(key_of(p)) and not policy.cursor.refused(key_of(p)) for p, _ in queue):
                # Those not looked at yet get their turn as well.
                seconds = min(seconds, max(pace.directory_seconds(0), pace.share(policy, .5)))
            elif queue:
                # All were cut before: more than half, or one that needs a little longer would never be finished.
                # What needs more still is finished in the long passes: no orders running, or under 5 GB left.
                seconds = min(seconds, most)
            short, first = not first and seconds > pace.share(policy, 1), False
            try:
                with pace.directory(policy, seconds), cleanup.count_removed() as freed:
                    code = await cloud_cleanup.reclaim(self, policy, path, facts, low=low)
                    size = freed()
            except pace.TimeUp:
                spent = time.monotonic() - began
                if not (short and policy.overdue()):
                    policy.cursor.cut(relative)      # else it only had the rest of the round: not a try of its own
                parts = await pace.run(repo_index.saved_parts, self, path)
                cleanup.hold(policy, path, "not_reached", f"本轮核对了 {spent:.0f} 秒，没做完"
                             + (f"，已保存 {parts} 个分卷" if parts else ""), spent)
                log(f"cleanup: {relative}: 用时 {spent:.1f}s，超过单个目录时限，先处理其他目录")
                if again < 5:
                    queue.append((path, again + 1))
                continue
            spent = time.monotonic() - began
            if code:
                policy.in_use.add(path)
                await pace.run(cleanup.finished_keep, policy, code, path=path)
                known = policy.__dict__.get("holds", {}).get(str(path)) or {}
                cleanup.hold(policy, path, code, known.get("why") if known.get("code") == code else None, spent)
                summary["freed_bytes"] += size
                if code not in ("running", "directory_open", "session_busy", "not_finished", "not_reached", "snapshot_pending"):
                    policy.cursor.refuse(relative)
            else:
                if cleanup.expire_due(facts):
                    await pace.run(cleanup.expired, policy, path, "cloud", size)
                else:
                    await pace.run(cleanup.evicted, policy, path, size)
                removed.append(relative)
            checked.add(path)
            if code != "not_reached":
                policy.considered.add(path)

    @staticmethod
    def put_off(policy, path, again) -> bool:
        """Its work has to be saved first and the disk is below the target: again() runs once everything that needs
        no saving is gone (evict.run)."""
        if path not in policy.postponed:
            return False
        policy.postponed.discard(path)
        policy.later[path] = again
        return True

    @staticmethod
    def refused(policy, before: dict) -> str:
        """The code policy.attempt counted for a removal that did not happen (else "unknown")."""
        grew = [k for k, n in policy.reasons.items() if n > before.get(k, 0)]
        return grew[0] if grew else "unknown"

    async def task_status(self, policy, batch):
        ids = sorted({cleanup.task_id_of(p.name) for p in batch})
        r = await self.post("/w/tasks/status", {"worker_id": self.worker_id, "ids": ids,
                                                "session_slim_v1": not policy.dry_run, "managed_checkout_v1": True,
                                                "snapshot_state_v1": True,
                                                "include_hashes": True})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    async def cleanup_finished(self, paths, gone, tried=()) -> bool:
        """t_<id>[-retry-N] directories under the work root (and projects/*) by cleanup.finished_verdict on
        what POST /w/tasks/status says about their tasks. False: the server does not have that route (404).
        Kept: running / queued / leased, finished under 2 hours, continuable (finished under 24 hours and not
        continued yet), the newest step of an open session, outputs not uploaded, a task the server does not know
        changed within 7 days, a directory a task of this worker uses or that any process has open or as its cwd."""
        policy = self.cleanup_policy or cleanup.Policy(self.work_root, self.busy_dirs)
        strippable = []   # kept for continuation only; their checkouts may go below the cleanup target
        # kept directories go into the summary only: the eligibility sweep before counted them under reasons
        tried = set(tried)   # already counted as kept by the eligibility sweep: only an earlier change applies to them
        paths = list(paths) + [p for p in tried if p not in paths]
        for start in range(0, len(paths), 250):
            batch = paths[start:start + 250]
            if hasattr(policy, "status"):
                if policy.status is None:
                    return False
                known = policy.status
                unknown = {tid for tid, facts in known.items() if facts is None}
            else:
                data = await self.task_status(policy, batch)
                if data is None:
                    return False
                known, unknown = data.get("tasks") or {}, set(data.get("unknown") or ())
            for path in batch:
                tid = cleanup.task_id_of(path.name)
                relative = path.relative_to(self.work_root).as_posix()
                counted = path in tried
                if policy.overdue():
                    if counted or path in policy.considered or path in policy.remembered:
                        continue
                    if cleanup.known_outcome(policy, path):
                        continue
                    # The status batch already resolved these holds. A time limit
                    # cannot turn a running or queued task into an unchecked one.
                    if known.get(tid) and (code := cloud_cleanup.hold_reason(known[tid])):
                        await pace.run(cleanup.finished_keep, policy, code, count=False, path=path)
                        continue
                    policy.missed[relative] = "delete"
                    await pace.run(cleanup.finished_keep, policy, "not_reached", count=False, path=path)
                    continue
                if tid not in known and tid not in unknown:
                    if not counted:
                        await pace.run(cleanup.finished_keep, policy, "unknown",
                                       f"{relative}: not in the server's answer", count=False, path=path)
                    continue
                if path.name in self.busy_dirs or path.name in self.cleaning:
                    if not counted:
                        await pace.run(cleanup.finished_keep, policy, "running", count=False, path=path)
                    continue
                facts = known.get(tid)
                if facts and (facts.get("session_busy") or (getattr(policy, "task_round", False)
                              and "session_busy" not in facts and facts.get("session_latest"))):
                    if not counted:
                        await pace.run(cleanup.finished_keep, policy, "session_busy", count=False, path=path)
                    continue
                # The eligibility pass may just have seen a writer or refused an
                # unverified checkout. Do not detach its outputs on this second pass.
                if counted and not cleanup.expire_due(facts):
                    continue
                if (facts and not policy.dry_run and not cloud_space.enabled(self)
                        and kept_outputs.due(facts) and await pace.run(os.path.lexists, path / "outputs")):
                    if path.name in self.busy_dirs or path.name in self.cleaning:
                        continue
                    try:
                        self.cleaning[path.name] = asyncio.Event()
                        detached = await pace.run(kept_outputs.stage, policy, path, facts)
                    except pace.TimeUp:
                        policy.timed_out = True
                        policy.cursor.cut(relative)
                        policy.missed[relative] = "delete"
                        await pace.run(cleanup.finished_keep, policy, "not_reached", count=False, path=path)
                        continue
                    except (OSError, cleanup.Keep) as exc:
                        if getattr(exc, "code", None) == "outputs_repository" and cleanup.expire_due(facts):
                            # The ordinary rescue must still see the nested checkout before the move.
                            facts, detached = {**facts, "save_outputs_first": True}, False
                        else:
                            if not counted:
                                await pace.run(cleanup.finished_keep, policy, "outputs_not_uploaded",
                                               f"{relative}: {type(exc).__name__}", path=path)
                            continue
                    finally:
                        self.cleaning.pop(path.name).set()
                    if detached:
                        facts = {**facts, "outputs": "none"}
                        policy.detached.add(path)
                        counted = False
                        cleanup.uncount_kept(policy, path)
                if cleanup.expire_due(facts):   # retention period over: the whole directory goes
                    policy.expire_tried.add(path)
                    await self.expire(policy, path, facts, tid, counted)
                    continue
                if counted:
                    continue
                age = time.time() - await pace.run(cleanup.age, path) if facts is None else facts.get("finished_age_s") or 0
                here = (bool(facts) and facts.get("outputs") == "none" and facts.get("status") in cleanup.TERMINAL
                        and not facts.get("session_latest") and await pace.run(cleanup.local_outputs, path))
                delete, code = cleanup.finished_verdict(facts, age, here)
                if not delete:
                    if cloud_space.enabled(self) and not policy.dry_run:
                        cleanup.finished_keep(policy, code, count=False, path=path)
                        continue
                    if code in (*cleanup.STRIP_CODES, "retention"):
                        if getattr(policy, "task_round", False):
                            policy.deferred_checks.append((path, facts, age, code))
                        else:
                            await self.check_kept(policy, path, facts, age, code, strippable)
                    await pace.run(cleanup.finished_keep, policy, code, count=False, path=path)
                    continue
                # only the directory named exactly like the task holds the worker's receipt (a retry is another try)
                confirmed = facts.get("receipt") if facts and path.name == tid else None
                repo = facts.get("repo") if facts else None
                if await gone(path, lambda path=path, confirmed=confirmed, repo=repo, facts=facts: self.remove_idle(
                        path, confirmed, repo, salvage=True,
                        managed_proof=facts.get("managed_checkout_v1") if facts else None,
                        no_proof=facts.get("managed_checkout_missing") if facts else None, aged=facts is None),
                        [confirmed, repo, facts is None, *((facts or {}).get(k) for k in (
                            "outputs", "managed_checkout_v1", "managed_checkout_missing"))]):
                    policy.reasons[code] += 1
        if strippable and not policy.dry_run:
            await self.strip_kept(policy, strippable)
        return True

    async def check_kept(self, policy, path, facts, age, code, strippable=None):
        if path.name in self.busy_dirs or path.name in self.cleaning:
            return
        single = strippable is None
        if single:
            strippable = []
        proof = facts.get("session_slim_v1") if facts else None
        if (code == "session_latest" and isinstance(proof, dict) and path.name == cleanup.task_id_of(path.name)
                and facts.get("status") == "succeeded" and facts.get("session_latest") is True
                and facts.get("outputs") == ("uploaded" if proof.get("outputs") else "none")
                and facts.get("continued") is False and facts.get("receipt") == proof.get("sha")
                and facts.get("repo") == proof.get("repo")):
            if await pace.run(policy.memory.known, "slim", path, proof):
                outcome = "session_slim_kept"
            else:
                seen, policy.why = await pace.run(policy.memory.look, path, proof), None
                outcome = await session_slim.slim(self, policy, path, proof)
                if outcome == "session_slim_kept" and policy.why not in (None, "no_remote", "unknown"):
                    await pace.run(policy.memory.add, "slim", path, proof, seen, policy.why)
            policy.reasons[outcome] += 1
        if path.name not in self.busy_dirs and path.name not in self.cleaning:   # an earlier change
            self.cleaning[path.name] = asyncio.Event()   # a resume waits for the repack
            try:
                await pace.run(cleanup.reclaim_kept, policy, path, code)
            finally:
                self.cleaning.pop(path.name).set()
        # an earlier change only where session slim does not govern: a directory the server offers a session
        # slim proof for is exchanged (or kept, for the reason it found) by session slim alone; its
        # restore point is that protocol's, never written by the checkout release (integration
        # the release after a kept exchange broke its barriers)
        if (code in (*cleanup.STRIP_CODES, "retention") and facts and path.name == cleanup.task_id_of(path.name)
                and not isinstance(proof, dict)
                and not await asyncio.to_thread(session_slim.retained, path)):
            strippable.append((path, facts, age, code))
        if single and strippable and not policy.dry_run:
            await self.strip_kept(policy, strippable)

    def own_branch_push(self, path, remote, receipt):
        """push(checkout): the commits past the worker's push receipt go to the task's own branch (best effort)."""
        relative, tid = path.relative_to(self.work_root).as_posix(), cleanup.task_id_of(path.name)

        def push_own(checkout):
            try:
                branch = salvage.run(checkout, "symbolic-ref", "--short", "-q", "HEAD", timeout=30)
                if remote and branch.startswith("ar/") and tid in branch:
                    limits = salvage.ACTIVE.get()   # half of the rescue's time: the rescue branch needs the rest
                    result = prep.push(checkout, remote, branch, receipt,
                                       **({"timeout": max(1, limits.left() / 2)} if limits else {}))
                    if result.get("error"):
                        log(f"retention: {relative}: own branch push: {result.get('error')}")
            except Exception as e:   # salvage pushes what this could not
                log(f"retention: {relative}: own branch push failed: {e!r}")
        return push_own

    async def expire(self, policy, path, facts, tid, counted=False) -> bool:
        """a task directory whose task ended retention.DAYS ago goes, after its work is saved (expire_task).
        Its own branch gets the commits past the worker's push receipt; salvage rescues the rest."""
        relative = path.relative_to(self.work_root).as_posix()
        receipt = facts.get("receipt") if path.name == tid else None   # a retry directory is another try
        told = [receipt, facts.get("outputs"), facts.get("repo"), bool(policy.postpone or policy.second)]
        row = await pace.run(policy.memory.known, "expire", path, told)
        if row:
            policy.remembered.add(path)
            if row.get("unsaved"):
                policy.unsaved[path] = (row["reason"], row["detail"])
            if not counted:
                cleanup.uncount_kept(policy, path)
                await pace.run(cleanup.finished_keep, policy, row["reason"], f"{relative}: {row['detail']}", path=path)
            return False
        if await pace.run(cleanup.withheld_only, policy, path):
            return False
        if path not in policy.remotes:
            policy.remotes[path] = await pace.run(self.repo_remote, facts.get("repo"), path / "repo")
        remote = policy.remotes[path]
        if not counted:
            cleanup.uncount_kept(policy, path)    # a second try (policy.later): counted anew

        push_own = self.own_branch_push(path, remote, receipt)

        if path.name in self.busy_dirs or path.name in self.cleaning:
            return False
        started = time.monotonic()
        policy.cursor.at(relative)
        seen = await pace.run(policy.memory.look, path, told)
        if cloud_space.enabled(self) and not policy.dry_run:
            with cleanup.count_removed() as freed:
                code = await cloud_cleanup.reclaim(self, policy, path, facts, low=policy.postpone)
                size = freed()
            if not code:
                await pace.run(cleanup.expired, policy, path, "cloud", size)
                log(f"retention: {relative} removed (cloud), {size / 2**20:.0f} MiB, "
                    f"{time.monotonic() - started:.1f}s")
                return True
            if not counted:
                await pace.run(cleanup.finished_keep, policy, code, path=path)
            return False
        self.cleaning[path.name] = asyncio.Event()   # a continuation waits, then checks the branch out again
        try:
            await pace.run(pace.checkpoint, relative)
            with cleanup.count_removed() as freed:
                outcome = await pace.run(cleanup.expire_task, policy, self.work_root, path,
                                         {**facts, "receipt": receipt}, remote, push_own if receipt else None)
                size = freed()
        except pace.TimeUp:
            policy.timed_out = True
            policy.cursor.cut(relative)
            policy.missed[relative] = "rescue" if policy.second else "delete"
            if not counted:
                await pace.run(cleanup.finished_keep, policy, "not_reached", path=path)
            return False
        except cleanup.Keep as exc:
            later = self.put_off(policy, path, lambda: self.expire(policy, path, facts, tid))
            if not later:
                await pace.run(policy.memory.add, "expire", path, told, seen, exc.code, exc.detail,
                               unsaved=path in policy.unsaved)
            if not counted:
                await pace.run(cleanup.finished_keep, policy, exc.code, None if later else f"{relative}: {exc.detail}",
                               path=path, count=not later)
            why = "让路：本轮后面第二遍再抢救" if later else f"{exc.code}: {exc.detail}"
            log(f"retention{'（第二遍，抢救）' if policy.second else ''}: {relative} kept ({why}), {time.monotonic() - started:.1f}s")
            return False
        except Exception as e:
            if not isinstance(e, cleanup.ERRORS):
                policy.fail("expire_task", e)
            elif isinstance(e, OSError) and e.errno and not getattr(e, "reported", False):
                policy.keep_failed(e.filename or path, e.errno, "expire_task")
            if not counted:
                await pace.run(cleanup.finished_keep, policy, "unknown", f"{relative}: {type(e).__name__}", path=path)
            return False
        finally:
            self.cleaning.pop(path.name).set()
        await pace.run(cleanup.expired, policy, path, outcome, size)
        log(f"retention: {relative} removed ({outcome}), {size / 2**20:.0f} MiB, {time.monotonic() - started:.1f}s")
        return True

    async def strip_kept(self, policy, entries):
        """one directory at a time, each marked as being cleaned so a continuation waits for it."""
        def room():
            return cleanup.disk_room(self.work_root)

        for entry in sorted(entries, key=lambda e: (
                pace.limited() and policy.cursor.slow(e[0].relative_to(self.work_root).as_posix()), -e[2])):
            if policy.overdue():
                break
            name = entry[0].name
            if name in self.busy_dirs or name in self.cleaning:
                continue
            free, total = await pace.run(room)
            if not cleanup.strip_due(entry[3], entry[1], free, total):   # below the target / the alert line
                continue
            self.cleaning[name] = asyncio.Event()
            try:
                await pace.run(cleanup.strip_kept, policy, [entry], room)
            except pace.TimeUp:
                policy.timed_out = True
                policy.cursor.cut(entry[0].relative_to(self.work_root).as_posix())
            finally:
                self.cleaning.pop(name).set()

    def cleanup_critical(self):
        sample = getattr(self, "_disk_sample", None)
        if sample:
            return pace.critical_room(sample[0] << 20, sample[1] << 20)
        report = getattr(self, "cleanup_report", None) or {}
        return (type(report.get("free_bytes")) is int and type(report.get("total_bytes")) is int
                and pace.critical_room(report["free_bytes"], report["total_bytes"]))

    def cleanup_interval(self) -> int:
        """Seconds from the last sweep to the next one: 6 hours, or the short retry when a step of it raised or its
        time was over before it was done. Each round in a row that had nothing to do doubles the latter."""
        if Worker.cleanup_critical(self):
            return pace.CRITICAL_GAP
        if getattr(self, "cleanup_failed", False) or (
                (getattr(self, "cleanup_report", None) or {}).get("finished_dirs") or {}).get("rescue_retry_at"):
            return cleanup_retry_seconds()
        if getattr(self, "cleanup_partial", False):
            return min(CLEANUP_SECONDS, cleanup_retry_seconds() * 2 ** Worker.cleanup_rests(self))
        return CLEANUP_SECONDS

    def note_round(self, quick=False) -> None:
        """How many whole rounds in a row had nothing to do, and what they left free."""
        report = getattr(self, "cleanup_report", None) or {}
        freed = [report.get("freed_bytes"), (report.get("finished_dirs") or {}).get("freed_bytes"),
                 sum(s.get("freed_bytes") or 0 for s in report.get("stages") or ())]
        nothing = (type(report.get("free_bytes")) is int and not getattr(self, "cleanup_failed", False)
                   and max(v or 0 for v in freed) < IDLE_FREED)
        if not (nothing and quick):   # a quick one looks at the task directories only
            self.cleanup_idle = getattr(self, "cleanup_idle", 0) + 1 if nothing else 0
            self.cleanup_left = report.get("free_bytes")

    def cleanup_rests(self) -> int:
        """How often the pause before the next round is doubled: once for each round that had nothing to do."""
        idle, sample = getattr(self, "cleanup_idle", 0), getattr(self, "_disk_sample", None)
        if not idle or not sample:
            return 0
        free = sample[0] << 20
        return 0 if free < IDLE_ROOM or free < self.cleanup_left - IDLE_DROP else min(idle, 6)

    def orders_running(self) -> bool:
        """Orders of this worker, or of the one it is taking over from."""
        return bool(getattr(self, "running", None) or Worker.peer_tasks(self))

    def cleanup_wait(self) -> float:
        """Manual and upgrade requests bypass the automatic spacing between rounds."""
        if getattr(self, "cleanup_id", None) or getattr(self, "deep_delete", None) or getattr(self, "upgrade_cleanup_due", False):
            return 0.
        if getattr(self, "cleanup_go_on", False) and getattr(self, "space_due", False):
            return 0.
        critical = Worker.cleanup_critical(self)
        if not hasattr(self, "_disk_sample"):
            try:
                critical = pace.critical_room(*cleanup.disk_room(self.work_root))
            except (OSError, AttributeError):
                pass
        if critical:
            gap = pace.CRITICAL_GAP
        elif Worker.orders_running(self):
            gap = pace.busy_gap() * 2 ** min(IDLE_WAIT, Worker.cleanup_rests(self))
        else:
            return 0.
        return max(0., getattr(self, "cleanup_ended_at", float("-inf")) + gap - time.monotonic())

    def cleanup_paused(self) -> bool:
        """Everything was reviewed by an admin and the disk is still low: wait. Not after a failed sweep."""
        return (getattr(self, "review_paused", False) and not getattr(self, "cleanup_failed", False)
                and not Worker.cleanup_critical(self))

    def disk_retry_blocked(self):
        report = getattr(self, "cleanup_report", None) or {}
        if Worker.cleanup_critical(self):
            last = max(getattr(self, k, float("-inf")) for k in ("last_cleanup_at", "last_quick_at", "cleanup_ended_at"))
            return time.monotonic() - last < pace.CRITICAL_GAP
        # A previous partial sweep above the red line must not delay a new low-disk episode.
        return (report.get("below_red_line") is True and
                (Worker.cleanup_paused(self)
                 or time.monotonic() - self.last_cleanup_at < Worker.cleanup_interval(self)))

    def check_disk(self, free_mb, total_mb=None) -> None:
        if free_mb is not None:
            # Use this heartbeat, even when the previous report said there was nothing left to do.
            self._disk_sample = (free_mb, total_mb or 0)
            if Worker.cleanup_critical(self):
                if not Worker.disk_retry_blocked(self):
                    self.cleanup_requested.set()
                return
        if (getattr(self, "cleanup_failed", False)   # whoever ran it (the loop, the guard): not after its 6 hours
                and time.monotonic() - self.last_cleanup_at >= Worker.cleanup_interval(self)):
            self.cleanup_requested.set()
        if free_mb is None:
            return
        if not homecache.low_disk(free_mb * 2**20, (total_mb or 0) * 2**20):
            self.review_paused = False
            return
        if time.monotonic() - self.last_cleanup_at >= CLEANUP_GAP and not Worker.disk_retry_blocked(self):
            self.cleanup_requested.set()

    @asynccontextmanager
    async def cleanup_scope(self, whole=False):
        """Serialize deletion and wake an idle upgrade as soon as the cleanup lock is released. whole: a preview or a
        confirmed deletion, which nothing would go on with afterwards: cut_cleanup leaves it alone."""
        lock = self.__dict__.setdefault("_cleanup_lock", asyncio.Lock())
        try:
            while True:
                async with lock:
                    # We may have queued behind another cleanup while a handover began. The guard's own
                    # nested sweep goes on: guard_active already holds the poll right back until it is done.
                    if not Worker.cleanup_held(self) or getattr(self, "guard_active", None) is asyncio.current_task():
                        self.cleanup_cut, self.cleanup_whole = False, whole
                        yield
                        break
                await Worker.cleanup_turn(self)
        finally:
            if getattr(self, "upgrade_to", None) or getattr(self, "git_to", None):
                Worker.wake_if_idle(self)

    async def cleanup_once(self, *, dry_run=False, for_upgrade=False, quick=False) -> Optional[cleanup.Policy]:
        """Preview with the same eligibility and local checks, without reporting a real cleanup. for_upgrade: an
        upgrade waits for room, so the low-disk retry gap does not apply and the sweep goes on through the deep
        levels until it fits. What may be deleted stays the same. quick (space_check): the task
        directories and the eviction only, without the package managers and the deep levels."""
        async with self.cleanup_scope(whole=dry_run):
            self.upgrade_sweep = bool(for_upgrade and not dry_run
                                     and await asyncio.to_thread(Worker.upgrade_disk_short, self))
            try:
                if (not dry_run and not quick and not self.upgrade_sweep and not getattr(self, "cleanup_running", None)
                        and self.disk_retry_blocked()):
                    return
                return await (self._cleanup_once(quick=True) if quick else self._cleanup_once(dry_run=dry_run))
            finally:
                self.upgrade_sweep = False

    async def run_cleanup(self, *, for_upgrade=False, quick=False):
        """One round as the loop and the guard run it: in a cleaner subprocess. A test that replaced cleanup_once
        keeps its own in-process round. With cloud space on, the sweep is the release's own upload-then-release
        path (cloud_space keeps its work off the heartbeat path), so it stays in this process."""
        if ("cleanup_once" in self.__dict__ or type(self).cleanup_once is not Worker.cleanup_once
                or "_cleanup_once" in self.__dict__ or type(self)._cleanup_once is not Worker._cleanup_once
                or "sweep" in self.__dict__ or type(self).sweep is not Worker.sweep
                or getattr(self, "http", None) is None or cloud_space.enabled(self)):
            if for_upgrade:
                return await self.cleanup_once(for_upgrade=True)
            if quick:
                return await self.cleanup_once(quick=True)
            return await self.cleanup_once()
        if for_upgrade:
            return await self.cleanup_once_isolated(for_upgrade=True)
        if quick:
            return await self.cleanup_once_isolated(quick=True)
        return await self.cleanup_once_isolated()

    async def cleanup_once_isolated(self, *, for_upgrade=False, quick=False):
        """cleanup_once in worker/cleaner.py: all scanning, checking, deleting and keeping in a child process."""
        async with self.cleanup_scope():
            self.upgrade_sweep = bool(for_upgrade and await asyncio.to_thread(Worker.upgrade_disk_short, self))
            try:
                if (not quick and not self.upgrade_sweep and not getattr(self, "cleanup_running", None)
                        and self.disk_retry_blocked()):
                    return
                return await self._cleanup_isolated(quick=quick)
            finally:
                self.upgrade_sweep = False

    async def _cleanup_isolated(self, *, quick=False):
        root = self.work_root
        if quick:
            self.last_quick_at = time.monotonic()
        else:
            self.last_cleanup_at = time.monotonic()
        started = time.monotonic()
        kind = "只清任务目录" if quick else "整轮"
        log(f"cleanup: 开始（{kind}，请求 {getattr(self, 'cleanup_running', None) or '无'}）：{(await self.round_room())[1]}")
        try:
            result = await cleaner.run_round(self, quick=quick)
        except asyncio.CancelledError:
            self.cleanup_ended_at = time.monotonic()
            raise
        except cleaner.CleanerError as e:
            self.cleanup_ended_at = time.monotonic()
            self.cleanup_failed = self.cleanup_partial = True
            self.last_cleanup_at = time.monotonic()
            log(f"cleanup: cleaner 子进程失败（{e}），下一轮再来")
            try:
                policy = cleanup.Policy(root, self.busy_dirs)
                policy.fail("cleaner", RuntimeError(str(e)[:120]))
                await self.report_failed_sweep(policy)
            except Exception:
                pass
            return None
        self.cleanup_ended_at = time.monotonic()
        if result.get("stopped"):
            return None
        if not quick:
            self.last_cleanup_at = time.monotonic()
        if result.get("report") is not None:
            self.cleanup_report = result["report"]
        self.cleanup_failed = bool(result.get("cleanup_failed", False))
        self.cleanup_partial = bool(result.get("cleanup_partial", False))
        self.cleanup_go_on = bool(result.get("cleanup_go_on", False))
        self.cleanup_tight = bool(result.get("cleanup_tight", False))
        self.review_paused = bool(result.get("review_paused", getattr(self, "review_paused", False)))
        self.swept_deep = bool(result.get("swept_deep", getattr(self, "swept_deep", False)))
        Worker.note_round(self, quick)
        return None

    async def _cleanup_once(self, *, dry_run=False, quick=False) -> Optional[cleanup.Policy]:
        if quick:   # the timer's full sweep keeps its own time
            self.last_quick_at = time.monotonic()
        elif not dry_run:
            self.last_cleanup_at = time.monotonic()
        root = self.work_root
        policy = cleanup.Policy(root, self.busy_dirs, dry_run=dry_run)
        if not cleanup.valid_root(root):
            log("WARNING: rejected unsafe cleanup work root")
            return
        # Isolated cleaners cannot renew a live machine lease. The dedicated loop owns all
        # external targets. Never let a configured project root expand this task-only policy.
        policy.roots.clear()
        policy.quick, policy.log = quick, log
        policy.background_recovery = not dry_run
        if getattr(self, "state_dir", None):
            policy.sizes.storage = Path(self.state_dir) / "storage.json"
        policy.wanted = self.maintenance_busy
        policy.send_bundle = rescue_bundle.sender(self, asyncio.get_running_loop())
        policy.memory = await pace.run(Kept, root, (getattr(self, "code", None) or {}).get("sha"))
        if cloud_space.active(self):
            prior = getattr(self, "_cloud_memory", None)
            if prior:
                policy.memory.rows.update({k: row for k, row in prior.rows.items() if k.startswith("cloud:")})
            self._cloud_memory = policy.memory
        policy.memory.asked = bool(dry_run or getattr(self, "cleanup_running", None))
        self.cleanup_policy = policy
        watch = pace.LoopWatch().start()
        policy.pace = pace.Pace(busy=self.orders_running, free=lambda: cleanup.disk_room(root), lag=watch.lag)
        if getattr(self, "cleanup_cut", False):     # asked for before the round got here
            policy.pace.stopped = True
        if not dry_run:
            policy.cursor = pace.Cursor(root, "quick" if quick else "full")
        kind = "预览" if dry_run else "只清任务目录" if quick else "整轮"
        if not dry_run:
            self.cleanup_go_on = False
        started, first = time.monotonic(), await self.round_room()
        log(f"cleanup: 开始（{kind}，请求 {getattr(self, 'cleanup_running', None) or '无'}）：{first[1]}")
        self.cleanup_tight = False   # the server says so in its reply to /w/tasks/cleanup (an earlier change#)
        token = clean_policy.CURRENT.set(policy)   # deletions report here what would not go
        token_pace = pace.CURRENT.set(policy.pace)
        try:
            with cleanup_audit.sweep(self, "quick" if quick else "full", policy) as journal:
                await self.sweep(policy)
                if journal and getattr(self, "cleanup_report", None):
                    self.cleanup_report["audit_run"] = journal.run
            if dry_run:
                return policy
        except Exception as e:
            if not dry_run:
                policy.fail("sweep", e)
                await self.report_failed_sweep(policy)
            raise
        finally:
            policy.pace.stopped = True      # cancelled: its thread ends at the next file it looks at
            watch.stop()
            self.cleanup_policy = None
            pace.CURRENT.reset(token_pace)
            clean_policy.CURRENT.reset(token)
            if not dry_run:
                self.cleanup_ended_at = time.monotonic()
                Worker.note_round(self, quick)
                policy.memory.save()
                policy.sizes.save()
                policy.cursor.row["pending"] = list(policy.missed)
                policy.cursor.save(finished=not (policy.missed or policy.timed_out or getattr(policy, "partial", False)))
            last, done = await self.round_room(), cleanup.finished_summary(policy)
            later = sum(code == "salvage_deferred" for code, _ in policy.unsaved.values())
            log(f"cleanup: 结束（{kind}）：用时 {time.monotonic() - started:.0f}s，任务目录删除 {done['removed']} 个共 "
                f"{done['freed_bytes'] / 2**30:.2f} GiB，保留 {done['kept']} 个，抢救延后 {later} 个，"
                f"余量变化 {(last[0] - first[0]) / 2**30:+.2f} GiB，{last[1]}"
                + (f"，{policy.memory.skipped} 个近 {kept.HOURS} 小时查过没变化" if policy.memory.skipped else "")
                + (f"，为别的程序让路 {policy.pace.paused:.0f}s" if policy.pace.paused >= 1 else ""))

    async def round_room(self) -> tuple:
        """(free bytes, the same and the target in words) for the log lines of a round. The disk may be an
        external volume that stalls: never read it on the event loop."""
        try:
            free, total = await pace.run(cleanup.disk_room, self.work_root)
        except OSError:
            return 0, "余量读不到"
        return free, f"余量 {free / 2**30:.2f} GiB，目标 {disk_goal.target(total) / 2**30:.2f} GiB"

    async def report_failed_sweep(self, policy) -> None:
        """The sweep itself raised before its report was made: a minimal one, so the heartbeat still says so."""
        self.cleanup_failed = True
        self.last_cleanup_at = time.monotonic()
        previous = getattr(self, "cleanup_report", None) or {}
        try:
            disk = await asyncio.to_thread(threads.disk_usage, deep_cleanup.VOLUME)
        except OSError:
            return   # no honest free space to report (the server needs one); the log has the failure
        report = {"at": max(int(time.time()), previous.get("at", 0) + 1), "removed": policy.removed, "freed_bytes": 0,
                  "stages": [{"level": 1, "freed_bytes": 0, "free_bytes": disk.free}],
                  "reasons": dict(policy.reasons), "notes": policy.notes,
                  **{k: previous[k] for k in ("deep", "confirmed") if previous.get(k)}}
        report.update(pace.report(policy))
        Worker.report_failures(report, policy)
        disk_goal.update(report, disk.total, disk.free)
        self.cleanup_report = report

    @staticmethod
    def report_failures(report, policy) -> None:
        """failures: [{step, path, errno, code, reason}], at most 50, and how many there were in all."""
        rows, total = policy.failure_rows()
        if total:
            report["failures"], report["failures_total"] = rows, total

    @staticmethod
    def note_stuck(policy, report) -> None:
        """Directories were waiting and the round did not get through a single one: reported like a step that failed,
        but the next round still follows at once."""
        row = next((r for r in report.get("cleanup_steps") or () if r["step"] == "delete"), None)
        if policy.dry_run or not row or row["processed"] or not row["not_reached"]:
            return
        top = "、".join(f"{k} {v:g} 秒" for k, v in list((row.get("parts") or {}).items())[:4])
        reason = f"本轮没有处理完任何目录，{len(row['not_reached'])} 个等待下一轮"
        policy.anomalies = [dict(path="", errno=0, code="NO_PROGRESS", reason=reason, step="delete", where=top)]
        policy.notes.insert(0, dict(code=clean_policy.FAILED, detail=reason + (f"（{top}）" if top else "")))
        del policy.notes[20:]

    def next_round(self) -> float:
        """Seconds until an unfinished round goes on: at once while it frees something, else later each time."""
        report = getattr(self, "cleanup_report", None) or {}
        rows = report.get("cleanup_steps") or ()
        if any(r.get("removed") or r.get("freed_bytes") for r in rows) or report.get("freed_bytes", 0) >= IDLE_FREED:
            self.barren_rounds = 0
            return 0
        self.barren_rounds = n = getattr(self, "barren_rounds", 0) + 1
        if n <= 3 and any(r.get("processed") for r in rows if r.get("step") == "delete"):
            return 0
        return min(pace.CRITICAL_GAP, 30 * 2 ** (n - 1))

    async def evict(self, policy, home) -> int:
        """still below the target after the ordinary steps: finished task directories, caches and
        re-clonable repositories go until it is met (worker/evict.py)."""
        try:
            return await evict.run(self, policy, None)
        except pace.TimeUp:
            policy.timed_out = True
            return 0
        except Exception as e:
            policy.reasons["unknown"] += 1
            policy.fail("evict", e)
            log(f"eviction failed: {clean_policy.located(e)}")
            return 0
        finally:
            await pace.run(evict.list_unsaved, policy)

    async def regular_sweep(self, policy, home):
        root = self.work_root
        policy.tasks_only = machine_type.tasks_only(self)
        removed = 0
        due, done = policy.cursor.due, policy.cursor.done   # a round cut short beside orders goes on where it stopped

        async def step(name, fn, *args, text=None, count=True, **kwargs):
            """One step of the round in the cleanup's thread -> what it returned; None: it raised, or not its turn."""
            if not due(name) or policy.overdue():
                return None
            try:
                with pace.phase(policy, name) as stats, cleanup.count_removed() as freed:
                    await pace.run(pace.checkpoint, name)
                    out = await pace.run(fn, *args, **kwargs)
                    rows = [out] if isinstance(out, dict) else out if isinstance(out, list) else []
                    stats["processed"] += len(rows) if isinstance(out, (dict, list)) else int(out or 0)
                    stats["removed"] += (sum(r.get("removed", 0) for r in rows) if rows else int(out or 0))
                    stats["freed_bytes"] += max(freed(), sum(r.get("freed_bytes", 0) for r in rows))
            except pace.TimeUp:
                policy.timed_out = True
                return None
            except Exception as e:
                if count:
                    policy.reasons["unknown"] += 1
                policy.fail(name, e)
                if text:
                    log(f"{text} failed: {clean_policy.located(e)}")
                return None
            done(name)
            return out

        if not policy.dry_run:
            try:
                free, total = await asyncio.to_thread(cleanup.disk_room, root)
                policy.started_full = free < evict.SALVAGE_ROOM
                policy.postpone = free < disk_goal.target(total)
                if policy.postpone:
                    policy.space_floor = (root.stat().st_dev, free)
            except Exception as e:
                policy.fail("leftovers", e)
            if getattr(self, "refusals", None) is None:
                self.refusals = await pace.run(evict.Refusals, self)
            # Complete already-authorized unlinks before creating any new rescue or upload copies.
            removed += await step("leftovers", evict.leftovers, policy, count=False) or 0
        policy.task_round = not policy.dry_run
        policy.verify_rescue = not policy.dry_run
        policy.defer_rescue = not policy.dry_run
        # A task can become eligible while another pass is still pending. Always revisit the task queue.
        # Below the target it is what frees the space: it gets the larger part of the round.
        clock = pace.CURRENT.get()
        spent = dict(clock.steps) if clock else {}
        with (pace.window(policy, .8 if policy.postpone else .5, first=True), pace.phase(policy, "delete") as stats,
              pace.step("other")):
            try:
                before = cleanup.finished_summary(policy)["removed"]
                went = await self.cleanup_tasks()
                removed += max(len(went), policy.finished["removed"] - before)
            except pace.TimeUp:
                policy.timed_out = True
            except Exception as e:
                policy.fail("cleanup_tasks", e)
                log(f"cleanup_tasks failed: {clean_policy.located(e)}")
        if clock:
            parts = {k: round(v - spent.get(k, 0), 1) for k, v in clock.steps.items()}
            stats["parts"] = {k: v for k, v in sorted(parts.items(), key=lambda kv: -kv[1]) if v > 0}
        # This step only targets the worker's task installer cache, including on shared hosts.
        removed += await step("caches", cleanup.caches, root, None, policy) or 0
        if getattr(policy, "tasks_only", False):
            await pace.run(cleanup.recount_kept, policy)
            return removed, []
        if not policy.dry_run:
            removed += await self.evict(policy, home)
            policy.task_bytes = (getattr(self, "space_seen", None) or {}).get("tasks")
            with pace.phase(policy, "checks") as stats:
                for path, facts, age, code in policy.deferred_checks:
                    if path in policy.remembered or path in policy.in_use:
                        continue
                    if policy.overdue():
                        policy.missed.setdefault(path.relative_to(root).as_posix(), "checks")
                    elif await pace.run(path.is_dir) and not await pace.run(evict.resume_only, path):
                        try:
                            await self.check_kept(policy, path, facts, age, code)
                        except pace.TimeUp:
                            policy.timed_out = True
                        if policy.timed_out:
                            policy.missed.setdefault(path.relative_to(root).as_posix(), "checks")
                        else:
                            stats["processed"] += 1
            await pace.run(cleanup.recount_kept, policy)
            for name, fn, args in (("spares", spares.sweep, (root, policy)),
                                   ("input_cache", input_cache.prune, (root,)), ("usage_bindings", usage_backfill.prune, (root,))):
                removed += await step(name, fn, *args, count=False) or 0
            if due("cleanup_sessions") and not policy.overdue():
                try:
                    with pace.phase(policy, "sessions") as stats, cleanup.count_removed() as freed:
                        count = len(await self.cleanup_sessions())
                        stats.update(processed=count, removed=count, freed_bytes=freed())
                        removed += count
                    if not policy.overdue():
                        done("cleanup_sessions")
                except pace.TimeUp:
                    policy.timed_out = True
                except Exception as e:
                    policy.fail("cleanup_sessions", e)
        if getattr(policy, "quick", False):
            removed += await step("local_files", cleanup.local_files, root, self.busy_dirs, policy, count=False) or 0
            return removed, []
        removed += await step("local_files", cleanup.local_files, root, self.busy_dirs, policy) or 0
        prior = policy.removed
        policy.roots.clear()
        await step("projects", policy.attempt, cleanup.project_cleanup.projects, policy)
        removed += policy.removed - prior
        for fn in (cleanup.mirrors, cleanup.evidence_archives):
            removed += await step(fn.__name__, fn, root, policy, text=fn.__name__) or 0
        steps = []
        if not policy.dry_run:
            row = await step("dedupe_mirrors", cleanup.dedupe_mirrors, root, policy, text="dedupe_mirrors")
            if row and row.get("removed"):
                steps.append({k: row[k] for k in ("name", "removed", "freed_bytes")})
                removed += row["removed"]
        return removed, steps

    async def sweep(self, policy):
        policy.tasks_only = machine_type.tasks_only(self)
        home = Path.home()
        if policy.dry_run:
            await self.regular_sweep(policy, home)
            return
        previous = getattr(self, "cleanup_report", None) or {}
        disk = await asyncio.to_thread(shutil.disk_usage, deep_cleanup.VOLUME)
        before = disk.free
        quick = getattr(policy, "quick", False)
        gate = pace.CURRENT.get()
        seconds = evict.round_seconds()
        policy.deadline = gate.begin_round(seconds) if gate else pace.work_now() + seconds
        report = {"stages": [], "removed": 0}
        if quick:
            report.update({k: previous[k] for k in ("breakdown", "deep") if previous.get(k)})
        steps = []
        for level in (1,) if quick or policy.tasks_only else (1, 2, 3):
            if level > 1 and policy.overdue():
                break
            name = f"L{level}"
            if level > 1 and (not policy.cursor.due(name) or (pace.limited() and policy.cursor.slow(name))):
                continue        # done already, or a whole short round is not enough for it: when nothing runs
            start = disk.free
            try:
                if level == 1:
                    count, steps = await self.regular_sweep(policy, home)
                else:
                    with pace.phase(policy, "extended" if level == 2 else "deep") as stats:
                        if level == 2:
                            rows = await self.extended_sweep(policy, home)
                            steps.extend(rows)
                        else:
                            report["deep"] = await self.deep_sweep(policy, home, disk)
                            rows = report["deep"]["auto_freed"]
                        count = sum(r["removed"] for r in rows)
                        stats.update(processed=len(rows), removed=count,
                                     freed_bytes=sum(r.get("freed_bytes") or 0 for r in rows))
                report["removed"] += count
                if level > 1:
                    policy.cursor.done(name)
            except pace.TimeUp:
                policy.timed_out = True
                policy.cursor.cut(name, at=False)
            except Exception as e:
                policy.reasons["unknown"] += 1
                policy.fail(f"L{level}", e)
                log(f"L{level} cleanup failed: {clean_policy.located(e)}")
            disk = await asyncio.to_thread(shutil.disk_usage, deep_cleanup.VOLUME)
            if level == 3 and report.get("deep"):
                report["deep"]["used_bytes"] = disk.used
            report["stages"].append({"level": level, "freed_bytes": max(0, disk.free - start),
                                     "free_bytes": disk.free})
            # the goal is about the system volume; the disk an upgrade waits for may be another one
            short = self.__dict__["_upgrade_short"] if "_upgrade_short" in self.__dict__ \
                else await asyncio.to_thread(Worker.upgrade_disk_short, self)
            if disk.free >= disk_goal.target(disk.total) and not (
                    getattr(self, "upgrade_sweep", False) and short):
                break
        waiting = policy.postpone and "delete" in policy.missed.values() and previous.get("breakdown")
        if not quick and not policy.tasks_only and not waiting and not policy.overdue():
            with pace.phase(policy, "measure") as stats:
                try:
                    breakdown = await pace.run(homecache.measure, self.work_root, home)
                    if breakdown:
                        report["breakdown"] = breakdown
                        stats["processed"] = len(breakdown)
                except pace.TimeUp:
                    policy.timed_out = True
                except Exception as e:
                    log(f"disk breakdown failed: {clean_policy.located(e)}")
        if "breakdown" not in report and previous.get("breakdown"):
            report["breakdown"] = previous["breakdown"]
        report.update(pace.report(policy))
        Worker.note_stuck(policy, report)
        report.update(at=max(int(time.time()), previous.get("at", 0) + 1),
                      freed_bytes=max(0, disk.free - before))
        disk_goal.update(report, disk.total, disk.free)
        if previous.get("confirmed"):
            report["confirmed"] = previous["confirmed"]
        self.cleanup_partial = bool(policy.missed or policy.timed_out or getattr(policy, "partial", False))
        self.cleanup_go_on = bool(policy.timed_out or getattr(policy, "go_on", False) or "delete" in policy.missed.values())
        if not quick:   # 「已清到底」 only once a whole round (the deep levels too) has been through
            self.swept_deep = len(report["stages"]) == 3
        eviction = getattr(policy, "eviction", None)
        if eviction:
            report["eviction"] = eviction
            try:
                policy.timed_out = self.cleanup_partial
                report["accounting"] = await evict.accounting(
                    self, policy, home, not report["goal_met"] and getattr(self, "swept_deep", False))
            except pace.TimeUp:
                pass
            except Exception as e:
                log(f"space accounting failed: {clean_policy.located(e)}")
        Worker.report_failures(report, policy)
        if not (report.get("accounting") or {}).get("exhausted"):
            policy.note_undeleted()   # exhausted: said as such, the items are in the details only
        self.cleanup_report = report
        if quick:
            self.last_quick_at = time.monotonic()
        else:
            self.last_cleanup_at = time.monotonic()
            self.review_paused = False
        self.cleanup_failed = bool(policy.failures)
        self.cleanup_report["reasons"] = dict(policy.reasons)
        if policy.notes:
            self.cleanup_report["notes"] = policy.notes
        if steps:
            self.cleanup_report["cache_steps"] = steps
        try:   # every project and every task directory, also when the round ended early or only looked at some
            busy = {cleanup.task_id_of(name) for name in self.busy_dirs}
            await pace.run(cleanup.whole_space, policy, busy | {*getattr(self, "running", ()), *Worker.peer_tasks(self)})
        except Exception as e:
            log(f"cleanup: task directories not totalled ({type(e).__name__})")
        finished = getattr(policy, "finished", None)
        if finished:
            self.cleanup_report["finished_dirs"] = finished
            if any(finished["kept_reasons"].get(k) for k in cloud_cleanup.RESCUE_FAILURES):
                delay = pace.CRITICAL_GAP if Worker.cleanup_critical(self) else cleanup_retry_seconds()
                finished["rescue_retry_at"] = int(time.time() + delay)
            log(cleanup.finished_text(finished))
        # Deep paths include personal file names. Do not duplicate them in worker logs.
        log("cleanup: " + str({k: v for k, v in self.cleanup_report.items()
                               if k not in ("deep", "confirmed", "cache_steps", "breakdown")}))

    async def extended_sweep(self, policy, home):
        root = self.work_root
        if cloud_space.enabled(self):
            # The legacy deep sweep can discard native sessions and individual outputs.
            return []
        active = None
        try:
            r = await self.post("/w/sessions/expire", {"worker_id": self.worker_id, "max_age_days": 2})
            r.raise_for_status()
            active = set(r.json()["active"])
        except Exception as e:
            log(f"deep session check failed: {clean_policy.located(e)}")
        try:
            rows = await pace.run(deep_cleanup.sweep_dirs, policy, self.busy_paths,
                                  [(p, None) for p in root.glob("s_*") if active is not None and p.name not in active])
        except OSError as e:
            policy.fail("sweep_local", e)
            log(f"deep local sweep failed: {clean_policy.located(e)}")
            rows = []
        paths = await pace.run(lambda: [p for p in cleanup.candidates(self.work_root) if p not in policy.remembered
                                        and p not in policy.in_use and p.name not in self.busy_dirs
                                        and (p / "outputs").is_dir() and not session_slim.retained(p)])
        for start in range(0, len(paths), 250):
            batch = paths[start:start + 250]
            try:
                r = await self.post("/w/tasks/status", {"worker_id": self.worker_id, "ids": [p.name for p in batch],
                                                        "include_hashes": True})
                r.raise_for_status()
                facts = r.json()["tasks"]
            except Exception as e:
                log(f"deep outputs check failed: {clean_policy.located(e)}")
                continue
            for task in batch:
                if task.name in self.busy_dirs or task.name in self.cleaning or task.name not in facts:
                    continue
                self.cleaning[task.name] = asyncio.Event()
                try:
                    row = await pace.run(policy.attempt, deep_cleanup.uploaded_outputs, policy,
                                                  task, facts[task.name], self.busy_paths)
                    if row:
                        rows.append(row)
                finally:
                    self.cleaning.pop(task.name).set()
        return [dict(r, name="扩展清理") for r in rows]

    def tmp_busy_paths(self):
        tracker = getattr(self, "tracker", None)
        claimed = tracker.active_shm() if tracker else []
        running = set(getattr(self, "running", ())) | set(Worker.peer_tasks(self))
        fallback = [p for tid, paths in tmp_expire.registered(self.work_root / ".state").items()
                    if tid in running for p in paths]
        return [self.work_root, *self.busy_paths(), *claimed, *fallback,
                *(self.work_root / tid for tid in running)]

    async def deep_sweep(self, policy, home, disk):
        root = self.work_root
        rows = await self.pycache_sweep(policy)
        # The old deep-delete protocol has no machine lease or rescue checks. Never nominate
        # out-of-workspace paths on this channel, including in the cleaner subprocess.
        return dict(id=os.urandom(16).hex(), at=int(time.time()), volume=str(deep_cleanup.VOLUME),
                    total_bytes=disk.total, used_bytes=disk.used, free_bytes=disk.free,
                    auto_freed=rows, measured=[], needs_confirm=[])

    async def pycache_sweep(self, policy) -> list:
        """__pycache__ directories in the task directories under the work root whose task the server says ended."""
        paths = await pace.run(lambda: [p for p in cleanup.candidates(self.work_root)
                                        if p not in policy.remembered and p not in policy.in_use
                                        and p.name not in self.busy_dirs and not session_slim.retained(p)])
        rows = []
        for start in range(0, len(paths), 250):
            batch = paths[start:start + 250]
            try:
                r = await self.post("/w/tasks/status", {"worker_id": self.worker_id,
                                                        "ids": sorted({cleanup.task_id_of(p.name) for p in batch})})
                r.raise_for_status()
                facts = r.json()["tasks"]
            except Exception as e:
                log(f"deep pycache check failed: {type(e).__name__}")
                continue
            for task in batch:
                if task.name in self.busy_dirs or task.name in self.cleaning:
                    continue
                self.cleaning[task.name] = asyncio.Event()   # a continuation waits
                try:
                    row = await pace.run(policy.attempt, deep_cleanup.sweep_pycache, policy, task,
                                                  facts.get(cleanup.task_id_of(task.name)))
                    if row:
                        rows.append(row)
                finally:
                    self.cleaning.pop(task.name).set()
        return rows

    async def confirmed_cleanup(self, command):
        if not command.get("reviewed") and not review.ENTRY.fullmatch(command.get("path") or ""):
            return
        async with self.cleanup_scope(whole=True):
            if await recovery_review.confirm(self, command):
                return
            report = self.cleanup_report
            if not report or report.get("confirmed", {}).get("request_id") == command["request_id"]:
                return
            with cleanup_audit.sweep(self, "confirmed"):
                result = await pace.run(deep_cleanup.confirm_delete, report.get("deep"), command,
                                        Path.home(), self.work_root, self.busy_paths)
            report["confirmed"] = result
            disk = await asyncio.to_thread(shutil.disk_usage, deep_cleanup.VOLUME)
            disk_goal.update(report, disk.total, disk.free)
            if report.get("deep"):
                report["deep"]["used_bytes"] = disk.used
            if result["status"] in ("已删除", "已核对") and not report["deep"]["needs_confirm"]:
                report["review_done"] = True
                self.review_paused = report["below_red_line"]

    async def confirmed_cleanup_isolated(self, command):
        """The admin-confirmed deep deletion in worker/cleaner.py; the report fields stay as they are."""
        if not command.get("reviewed") and not review.ENTRY.fullmatch(command.get("path") or ""):
            return
        async with self.cleanup_scope(whole=True):
            if await recovery_review.confirm(self, command):
                return
            report = self.cleanup_report
            if not report or report.get("confirmed", {}).get("request_id") == command["request_id"]:
                return
            result = await cleaner.run_confirmed(self, command)
            confirmed = result.get("confirmed") or {}
            report["confirmed"] = confirmed
            disk = shutil.disk_usage(deep_cleanup.VOLUME)
            disk_goal.update(report, disk.total, disk.free)
            if report.get("deep"):
                report["deep"]["used_bytes"] = disk.used
            if confirmed.get("status") in ("已删除", "已核对") and not report["deep"]["needs_confirm"]:
                report["review_done"] = True
                self.review_paused = report["below_red_line"]

    def busy_paths(self) -> list:
        """The running tasks' and sessions' directories (by name, as busy_dirs holds them) under the work root."""
        root, names = self.work_root, set(self.busy_dirs)
        out = [root / n for n in names]
        projects = root / "projects"
        try:
            if projects.is_dir():
                out += [p / n for p in projects.iterdir() if p.is_dir() for n in names]
        except OSError:
            pass
        return out

    async def cleanup_loop(self) -> None:
        delay = 600
        while True:
            try:
                await asyncio.wait_for(self.cleanup_requested.wait(), delay)
            except asyncio.TimeoutError:
                pass
            # On Python 3.11 wait_for can consume cancellation when the disk
            # pressure event fires in the same tick. Do not sleep another 12h.
            task = asyncio.current_task()
            if hasattr(task, "cancelling") and task.cancelling():
                raise asyncio.CancelledError
            while wait := Worker.cleanup_wait(self):   # the request stays set: a handover passes it on
                await asyncio.sleep(min(wait, 5))
            await Worker.cleanup_turn(self)
            self.cleanup_requested.clear()
            if getattr(self, "deep_delete", None):
                command, self.deep_delete = self.deep_delete, None
                try:
                    if "confirmed_cleanup" in self.__dict__ or type(self).confirmed_cleanup is not Worker.confirmed_cleanup:
                        await self.confirmed_cleanup(command)
                    else:
                        await self.confirmed_cleanup_isolated(command)
                except Exception as e:
                    log(f"confirmed cleanup failed: {clean_policy.located(e)}")
                if not self.cleanup_id and not getattr(self, "upgrade_cleanup_due", False):
                    delay = max(0, self.last_cleanup_at + Worker.cleanup_interval(self) - time.monotonic())
                    continue
            for_upgrade, self.upgrade_cleanup_due = getattr(self, "upgrade_cleanup_due", False), False
            due, self.space_due = getattr(self, "space_due", False), False
            paused = Worker.cleanup_paused(self)
            quick = (due and not self.cleanup_id and not for_upgrade
                     and (paused or time.monotonic() - self.last_cleanup_at < Worker.cleanup_interval(self)))
            if not self.cleanup_id and not for_upgrade and not quick and paused:
                delay = CLEANUP_SECONDS
                continue
            request_id, self.cleanup_id = self.cleanup_id, None
            self.cleanup_running = request_id
            before = getattr(self, "cleanup_report", None)
            try:
                await (self.run_cleanup(for_upgrade=True) if for_upgrade
                       else self.run_cleanup(quick=True) if quick else self.run_cleanup())
                if request_id and self.cleanup_report:
                    report = self.cleanup_report
                    if request_id.startswith("cloud_"):
                        # Publish the receipt with this sweep's id only after the disk
                        # check. A skipped sweep cannot reuse a previous success.
                        report.pop("cloud_saved", None)
                        if report is not before and not self.cleanup_failed and not self.cleanup_partial:
                            report["cloud_saved"] = await asyncio.to_thread(task_preserve.cloud_retirement_ready, self)
                    report["request_id"] = request_id
            except Exception as e:
                log(f"cleanup failed: {clean_policy.located(e)}")
                report = getattr(self, "cleanup_report", None)
                if request_id and report and report is not before:   # the failure answers the request
                    report["request_id"] = request_id
            finally:
                self.cleanup_running = None
            delay = max(0, self.last_cleanup_at + Worker.cleanup_interval(self) - time.monotonic())
            if getattr(self, "cleanup_go_on", False) and (
                    not getattr(self, "cleanup_failed", False) or Worker.cleanup_critical(self)):
                # The persisted cursor is shared by quick and full sweeps. No new timer period.
                self.space_due, delay = True, Worker.next_round(self)
                if not delay:
                    self.cleanup_requested.set()

    async def run(self) -> None:
        """Run until SIGTERM/SIGINT (systemd stop, launchd unload, Ctrl-C), then stop gracefully."""
        # 2026-12-18: why the previous process ended (upgrade / stop / crash), told to the server once on register
        # Create new state directories privately even on hosts with a group-writable umask.
        try:
            self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            pass  # keep the original startup path if persistent state is unavailable
        if "_AR_CONTROL_FD" in os.environ:
            try:
                self.control = await handover.Control.connect(self)
            except Exception:
                # A failed handshake must not fall through to standalone startup cleanup.
                log("handover: no_control (supervisor connection failed)")
                raise
        if not self.control or not self.control.candidate:
            self.restart_note = await asyncio.to_thread(exitnote.started, self.state_dir, self.name)
            note = self.restart_note
            log(f"start: previous run ended: {note['reason']}" + (f" ({note['error']})" if note.get("error") else ""))
        try:
            stop = self.stop_event = asyncio.Event()
            loop = asyncio.get_running_loop()
            threads.install(loop)
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, stop.set)
            async with Beat(self, log) as self.beat:
                main = asyncio.create_task(self.serve())
                stopper = asyncio.create_task(stop.wait())
                await asyncio.wait([main, stopper], return_when=asyncio.FIRST_COMPLETED)
                if main.done():
                    main.result()  # serve() never returns on its own: re-raise its error
            await self.shutdown(main)
        except Exception as e:
            if not self.control or not self.control.paired:
                exitnote.ended(self.state_dir, self.name, exitnote.CRASH, e)
            raise
        if not self.control or self.control.active:
            exitnote.ended(self.state_dir, self.name, exitnote.UPGRADE if self.upgraded else exitnote.STOP)
        if self.control:
            self.control.listener.cancel()
            await asyncio.gather(self.control.listener, return_exceptions=True)
            self.control.writer.close()

    async def shutdown(self, main: asyncio.Task) -> None:
        """Stop taking tasks -> terminate the agent processes -> POST /w/offline (5s, errors ignored) -> exit.
        Running tasks are not reported done or failed here: /w/offline puts them back in the queue."""
        retiring = getattr(self, "control", None) and not self.control.active
        log("handover: leaving without offline" if retiring else "stopping: no new tasks; ending running agents; going offline")
        self.stopping = True
        for t in [main, *self.background]:
            t.cancel()
        await asyncio.gather(main, *self.background, return_exceptions=True)
        if not retiring or self.running:  # only the external service stop may interrupt an agent
            await asyncio.gather(*(a.cancel() for a in list(self.live_adapters.values())), return_exceptions=True)
        if self.running:
            await asyncio.wait(list(self.running.values()), timeout=15)
        await ide_live.shutdown(self)
        if self.worker_id and not retiring:
            try:
                r = await asyncio.wait_for(self.http.post(
                    self.url + "/w/offline", json={"worker_id": self.worker_id}, timeout=5), 5)
                log(f"offline -> {r.status_code} {r.json() if r.status_code == 200 else ''}")
            except Exception as e:
                log(f"offline failed ({e!r}); the server marks this worker offline after 90s")
        try:
            await asyncio.wait_for(self.http.aclose(), 3)
        except asyncio.TimeoutError:
            log("shutdown: HTTP pool cleanup timed out")
        log("stopped")

    async def poll_lease(self):
        control = getattr(self, "control", None)
        if getattr(control, "multi", False):
            await control.caught_up()
            if not control.active:
                return 200, None
        # Preserve the request identity until an unambiguous reply arrives.
        # The outer loop still checks admission and backs off between attempts.
        request_id = getattr(self, "lease_request_id", None) or os.urandom(16).hex()
        self.lease_request_id = request_id
        body = lease_payload(self.worker_id, getattr(self, "startup_blocked", ()),
                             trial_ready=getattr(self, "trial_ready", False))
        try:
            # Capture a burst between two heartbeats without waiting for ps or a disk.
            if group := getattr(getattr(self, "tracker", None), "cgroup_memory", None):
                try:
                    body["memory"] = await Worker.reading(self, "lease_memory", group.lease_memory)
                except asyncio.TimeoutError:
                    pass
            r = await self.post("/w/lease", dict(body, request_id=request_id))
            task = None
            if r.status_code != 404:
                r.raise_for_status()
                task = r.json()["task"]
        except asyncio.CancelledError:
            self.lease_request_id = None
            raise
        self.lease_request_id = None
        return r.status_code, task

    async def end_leftovers(self, slots) -> None:
        """What workers that are gone left behind in these slots (worker/generations.py): agents, then shared
        memory. Never called with the slot of another live generation."""
        for slot in slots:
            home = generations.directory(self.state_dir, slot)
            try:
                await reap_leftovers(ProcState(home / self.procs.path.name), self.work_root, log)
            except Exception as e:
                log(f"startup cleanup failed ({e!r}); starting anyway")
            guard = home / self.tracker.path.name
            if guard != self.tracker.path and guard.exists():   # the own one is swept by guard_loop
                tracker = resguard.Tracker(guard, log=log)
                tracker.allow_external = lambda: sys.platform != "darwin" and machine_type.active(self)
                await asyncio.to_thread(tracker.sweep, set())

    async def serve(self) -> None:
        await asyncio.to_thread(prepare_work_root, self.work_root)
        # Adapters and probes also read this path. Keep the override local to this worker process.
        os.environ["AGENT_RUNTIME_WORK_ROOT"] = str(self.work_root)
        control = getattr(self, "control", None)
        if not control and self.procs is not None:
            self.procs.claim()
        if not control or not control.candidate:
            # Cold boot alone owns every journal. Never run a reap in the warm candidate.
            if control:
                await self.end_leftovers(generations.existing(self.state_dir))
            else:
                try:
                    await reap_leftovers(self.procs, self.work_root, log)
                except Exception as e:
                    log(f"startup cleanup failed ({e!r}); starting anyway")
        # (stand-ins and half-built Workers used by tests of the lease loop skip an earlier change)
        onboarding = isinstance(self, Worker) and hasattr(self, "selfcheck_wake")
        if onboarding:   # the machine's own SSH key, made on the first start (only the fingerprint is logged)
            self.ssh_key = await asyncio.to_thread(sshkey.ensure_key, None, f"agent-runtime {self.host}:{self.name}")
            log(f"ssh key: {self.ssh_key.get('fingerprint') or self.ssh_key.get('error_code')}"
                + (" (new)" if self.ssh_key.get("created") else ""))
        if hasattr(control, "look_at_launcher"):
            try:
                await asyncio.to_thread(control.look_at_launcher)
            except Exception as e:
                log(f"entry program not looked at ({type(e).__name__})")
        if control and control.candidate:
            if not await control.prepare():
                return
            log("handover: new worker taking orders")
        else:
            await self.register()
        self.background = [asyncio.create_task(self.heartbeat_loop(), name=KEEP), asyncio.create_task(self.cleanup_loop()),
                           asyncio.create_task(storage.loop(self)), asyncio.create_task(storage.space_loop(self)),
                           asyncio.create_task(cloud_space.loop(self))]
        if isinstance(self, Worker):   # checkouts written before an order needs them
            if web_terminal.enabled():
                self.background.append(asyncio.create_task(web_terminal.Station().run(self)))
            self.background.append(asyncio.create_task(dedicated.loop(self, log)))
            self.background.append(asyncio.create_task(spares.loop(
                self, log, lambda: bool(Worker.background_held(self) or self.stopping),
                lambda: not self.running and not Worker.peer_tasks(self))))
            self.background.append(asyncio.create_task(mirror_fresh.loop(self, log, lambda: not (
                Worker.cleanup_held(self) or self.stopping or getattr(self, "cleanup_policy", None)
                or getattr(self, "maintenance", False)))))
        if publisher := getattr(self, "publisher", None):
            self.background.append(asyncio.create_task(publisher.run(self)))
        if isinstance(getattr(self, "http", None), network.Channels):
            self.background.append(asyncio.create_task(self.http.watch(self, log), name=KEEP))
        if hasattr(self, "state_dir"):
            await outbox.start(self)
            ide_warm.resume(self)
            self.background.append(asyncio.create_task(folder_backfill.loop(self)))
            self.background.append(asyncio.create_task(kept_outputs.loop(self, log)))
        if isinstance(self, Worker) and prep.GIT_DEPTH <= 0:
            self.background.append(asyncio.create_task(mirror_history.loop(self, log)))
        if isinstance(self, Worker) and config.get("AGENT_RUNTIME_USAGE_BACKFILL") != "0":
            # usage_backfill_v1: only while nothing runs; an older server (404) switches it off.
            self.background.append(asyncio.create_task(usage_backfill.loop(self)))
        if onboarding:
            # The separate chat lane runs on local accounts without a gateway grant.
            self.openai_lane = openai_entry.Lane(self, log)
            self.background.append(asyncio.create_task(self.openai_lane.loop(), name=KEEP_LANE))
            # read-only repository checks the server asks for; beside the orders, never in their way
            self.background.append(asyncio.create_task(repo_check.loop(
                self, lambda: config.get("AGENT_RUNTIME_GIT_BASE") or "")))
        if sys.platform.startswith("linux") and isinstance(self, Worker):
            self.background.append(asyncio.create_task(Worker.protection_loop(self)))
        self.background.append(asyncio.create_task(Worker.mem_sample_loop(self)))
        self.background.append(asyncio.create_task(Worker.self_stats_loop(self)))
        self.background.append(asyncio.create_task(Worker.priority_loop(self), name=KEEP))
        if getattr(self, "admission_changed", None):
            self.background.append(asyncio.create_task(Worker.memory_edge_loop(self)))
        self.mem = {"level": mempressure.OK}
        if MEM_GUARD_SECONDS > 0:
            # Sample before the first long poll, including when this worker is idle.
            try:
                self.mem = await asyncio.to_thread(mempressure.read_level)
            except Exception as e:
                log(f"memory read: {type(e).__name__}")
            self.background.append(asyncio.create_task(Worker.mem_guard_loop(self)))
        if not hasattr(self, "guard_ready"):
            self.guard_ready = asyncio.Event()
        self.background.append(asyncio.create_task(Worker.guard_loop(self), name=KEEP))
        if getattr(self, "guard_limits", None) and self.guard_limits.enabled:
            # Give the first reading a chance to announce a cleanup. A stuck probe must not block leasing.
            try:
                await asyncio.wait_for(self.guard_ready.wait(), timeout=1)
            except asyncio.TimeoutError:
                pass
        if PROBE_SECONDS > 0:
            self.background.append(asyncio.create_task(self.probe_loop()))
        if onboarding and config.get("AGENT_RUNTIME_SELFCHECK") != "0":   # an earlier change (it also brings the mirrors up to date)
            self.background.append(asyncio.create_task(self.selfcheck_loop(), name=KEEP_ONBOARDING))
            self.background.append(asyncio.create_task(self.provision_loop(), name=KEEP_ONBOARDING))
        elif Worker.repos(self):   # mirrors of the repositories this machine works on
            self.background.append(asyncio.create_task(self.selfcheck_loop(prewarm_only=True) if onboarding else self.prewarm(),
                                                       name=KEEP_ONBOARDING))
        while True:
            if control:
                action = await control.step()
                if action == "exit":
                    return
                if action == "wait":
                    if control.retire:
                        Worker.end_loops(self)
                    continue
            pending = (bool(self.upgrade_to or self.git_to) and not Worker.upgrade_refused(self)
                       and not (control and (control.paired or getattr(control, "full", False))))
            if getattr(self, "maintenance", False):   # explicit 停机维护 only: drain, then idle (a pending upgrade may go ahead)
                await self.drain_maintenance()
                if self.maintenance and not (pending and not (control and control.error) and Worker.upgrade_idle(self)
                                             and time.monotonic() >= self.upgrade_retry_at):
                    self.maintenance_changed.clear()
                    try:
                        await asyncio.wait_for(self.maintenance_changed.wait(), timeout=max(1, HEARTBEAT_SECONDS))
                    except asyncio.TimeoutError:
                        pass
                    continue
            # Only one proposal at a time. A newer reply replaces the pending target.
            if pending and time.monotonic() >= self.upgrade_retry_at:
                # A failed candidate must prove it can start even if the machine
                # has since gone idle. Never swap known-bad code in place.
                retry_candidate = control and control.error and control.error != supervisor.PREFLIGHT_FAILED
                # Even when idle, never restart in the middle of a deletion. After the cleanup budget
                # expires the staged path waits for a safe point and reports a timeout if it never comes.
                parallel = Worker.parallel_work(self)
                if control and (retry_candidate or parallel or Worker.cleanup_locked(self)):
                    if not (self.git_check and not self.git_check.done()) and not self.upgrade_hold(busy_ok=True):
                        check_git = self.git_to and parallel and not retry_candidate
                        self.git_check = asyncio.create_task(self.git_in_place() if check_git else control.stage())
                elif control and self.tried[0] != Worker.pending_target(self):      # orders go on meanwhile
                    if not (self.git_check and not self.git_check.done()) and Worker.upgrade_idle(self):
                        self.git_check = asyncio.create_task(self.try_upgrade())
                elif Worker.upgrade_idle(self):   # completely idle: direct upgrade and restart
                    if self.git_check and not self.git_check.done():
                        await asyncio.gather(self.git_check, return_exceptions=True)
                        continue
                    self.applying_upgrade = True
                    try:
                        # A chat lease may still arrive after the last idle check. Block new
                        # polls, finish the outstanding one and re-evaluate jobs and target.
                        lane = getattr(self, "openai_lane", None)
                        if lane and lane.polling:
                            await lane.poll_done.wait()
                            continue
                        restart = await (self.do_upgrade() if self.upgrade_to else self.do_git_upgrade())
                    finally:
                        self.applying_upgrade = False
                    if restart:
                        await Worker.last_report(self)
                        if self.stop_event is None:  # serve() used on its own (tests): just end
                            return
                        self.stop_event.set()  # graceful stop; the service manager starts the new code
                        await asyncio.Event().wait()
                    continue
                elif (not control and self.git_to and self.git_to != self.git_checked and Worker.has_jobs(self)
                      and not (self.git_check and not self.git_check.done())):
                    self.git_checked = self.git_to
                    self.git_check = asyncio.create_task(self.git_in_place())
            if (control and not (pending and time.monotonic() >= self.upgrade_retry_at) and Worker.launcher_due(self)
                    and not (self.git_check and not self.git_check.done()) and Worker.upgrade_idle(self)):
                lane = getattr(self, "openai_lane", None)
                if not control.launcher_tried:      # orders go on meanwhile
                    self.git_check = asyncio.create_task(self.try_launcher())
                else:
                    self.applying_upgrade = True
                    try:
                        if lane and lane.polling:
                            await lane.poll_done.wait()
                            continue
                        restart = await self.renew_launcher()
                    finally:
                        self.applying_upgrade = False
                    if restart:
                        await Worker.last_report(self)
                        self.stop_event.set()
                        await asyncio.Event().wait()
                    continue
            if len(self.running) + len(Worker.peer_tasks(self)) >= self.max_concurrency:
                if self.running:
                    await asyncio.wait(list(self.running.values()), timeout=1, return_when=asyncio.FIRST_COMPLETED)
                else:
                    await asyncio.sleep(0.25)
                continue
            if self.lease_held():
                await asyncio.sleep(0.25)
                continue
            if getattr(self, "startup_blocked", None) and self.startup_blocked.issuperset(self.adapters):
                await asyncio.sleep(0.25)
                continue
            Worker.space_check(self)
            try:
                self.lease_poll = asyncio.create_task(Worker.poll_lease(self))
                try:
                    await asyncio.wait([self.lease_poll])
                    if self.lease_poll.cancelled():  # maintenance or an idle upgrade woke the loop
                        continue
                    status, task = self.lease_poll.result()
                finally:
                    self.lease_poll.cancel()
                    self.lease_poll = None
                if status == 404:  # server lost us (e.g. fresh DB): register again
                    await self.register()
                    continue
                self.backoff.reset()
            except Exception as e:
                self.lease_backoff = True
                try:
                    await self.backoff.wait("lease", e)
                finally:
                    self.lease_backoff = False
                continue
            if task:
                task["_received_at"] = time.monotonic()
                tid = task["id"]
                if tid in self.running:
                    # A new lease after a long outage. Let the fenced agent exit
                    # before reusing its process record or inspecting its checkout.
                    await asyncio.gather(self.running[tid], return_exceptions=True)
                if control:
                    control.reserve(task, safe_subdir(task.get("work_subdir")))
                self.running[tid] = asyncio.create_task(self.run_task(task))
                if control:
                    control.update()
                self.running[tid].add_done_callback(lambda _t, tid=tid: self.task_done(tid))

    def end_loops(self) -> None:
        """Retired: only this process's own orders are left, and what keeps them going (renewals, reports, appends,
        the priority and shared memory of their processes). Everything else is the new owner's. The orders have
        tasks of their own and are not touched. Called again until even a check, an installation or a chat answer
        that was already running has ended."""
        left = []
        for task in self.background:
            kind = task.get_name().partition(":")[0]
            if task.done():
                continue
            if (kind == KEEP or kind == KEEP_LANE and self.openai_lane.jobs
                    or kind == KEEP_ONBOARDING and Worker.onboarding_active(self)):
                left.append(task)
                continue
            task.cancel()
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        if len(left) != len(self.background):
            self.background[:] = left
            self.cleanup_report = self.storage_report = self.space_report = None
            log(f"handover: retired, {len(left)} background loop(s) left")

    def lease_held(self) -> bool:
        """Event-loop stalls and explicit cgroup budgets hold new leases only."""
        if (beat := getattr(self, "beat", None)) and beat.held():
            return True
        if not getattr(self, "cgroup_pause_mb", 0) or self.tracker.cgroup_memory is None:
            return False
        free = self.tracker.cgroup_memory.available_mb()
        threshold = self.cgroup_resume_mb if self.admission_paused else self.cgroup_pause_mb
        hold = free is not None and free < threshold
        if hold != self.admission_paused:
            self.admission_paused = hold
            if changed := getattr(self, "admission_changed", None):
                changed.set()  # Report both transitions without waiting for the next 15 s beat.
            log(f"admission paused={hold} group_available_mb={free}")
        return hold

    async def mem_guard_loop(self) -> None:
        if MEM_GUARD_SECONDS <= 0:
            return
        while True:
            await asyncio.sleep(MEM_GUARD_SECONDS)
            try:
                await self.mem_guard_once()
            except Exception as e:
                log(f"memory guard: {type(e).__name__}")

    async def mem_guard_once(self) -> Optional[str]:
        if MEM_GUARD_SECONDS <= 0:   # memory guard off: no sampling, no event, no kill
            return None
        prev = self.mem.get("level")
        info = await asyncio.to_thread(mempressure.read_level, prev=prev)
        level = info["level"]
        if level != prev:   # one line per change of level (hysteresis in mempressure.classify keeps it from flapping)
            psi = f", psi full {info['psi_full']}" if info.get("psi_full") is not None else ""
            log(f"memory {prev} -> {level}: {info.get('avail_mb')} of {info.get('total_mb')} MB available{psi}"
                " (warning only: orders keep running)")
        self.mem = info
        if level != mempressure.OK and (lane := getattr(self, "openai_lane", None)):
            await lane.warm.trim(clear=True)
        await ide_warm.relieve(self, info, level != mempressure.OK)
        if self.lease_held() and self.lease_poll:
            self.lease_poll.cancel()  # server returns a disconnected long poll's lease
        if level != mempressure.CRITICAL:
            self.mem_critical_n = 0
            self.mem_recorded = False
            return None
        if not self.task_stops or getattr(self, "mem_recorded", False):
            return None   # 2026-12-18: record-only, so one record per critical episode is enough
        self.mem_critical_n += 1
        if time.monotonic() - self.mem_acted_at < MEM_KILL_GAP_S:
            return None

        table = await asyncio.to_thread(mempressure.proc_table)
        roots = {tid: a.proc.pid for tid, a in self.live_adapters.items()
                 if tid in self.task_stops and not self.task_stops[tid][0]
                 and getattr(a, "proc", None) and a.proc.returncode is None and a.proc.pid in table}
        sizes = {tid: mempressure.tree_mb(table, pid) for tid, pid in roots.items()}
        dry = True   # 2026-12-17 Maintainer: never stop or kill an order for memory; record only (MEM_KILL ignored)
        if roots and self.mem_critical_n >= MEM_EVICT_AFTER:
            tid = max(roots, key=lambda t: self.task_stops[t][3])
            stop, stopped, emit, _start = self.task_stops[tid]
            if not dry:
                stop.append(("MEM_PRESSURE", f"memory critical: {info.get('avail_mb')} MB available"))
                stopped.set()
            self.mem_critical_n = 0
            action = {"action": "evict", "text": "本应停下本单" if dry else "已请求停下本单"}
        else:
            installers = {tid: proc.pid for tid, owner in self.installers.items()
                          if tid in self.task_stops and not self.task_stops[tid][0]
                          and (proc := owner.get("proc")) and proc.returncode is None}
            target = mempressure.choose_child(table, roots, sizes, installers)
            if not target:
                return None
            tid, pid, mb, name = target
            if not dry:
                # Recheck ancestry and command after sampling, before signalling a single PID.
                check = await asyncio.to_thread(mempressure.proc_table)
                if tid not in self.task_stops or self.task_stops[tid][0]:
                    return None
                if tid in roots:
                    proc = getattr(self.live_adapters.get(tid), "proc", None)
                    if not proc or proc.returncode is not None or proc.pid != roots[tid]:
                        return None
                else:
                    proc = self.installers.get(tid, {}).get("proc")
                    if not proc or proc.pid != pid or proc.returncode is not None:
                        return None
                current = mempressure.choose_child(check, roots, sizes, installers)
                if not current or current[:2] != (tid, pid) or current[3] != name:
                    return None
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    return None
            emit = self.task_stops[tid][2]
            action = {"action": "kill_child", "pid": pid, "name": name, "child_mb": mb,
                      "text": ("本应结束" if dry else "已请求结束") + f" {name} #{pid} ({mb} MB)"}
        self.mem_acted_at = time.monotonic()
        self.mem_recorded = dry
        action["text"] = ("内存告急（仅记录）：" if dry else "内存告急：") + action["text"]
        await emit("mem", {**info, **action, "task_id": tid, "task_mb": sizes.get(tid), "dry_run": dry})
        log(f"task {tid}: {action['text']}")
        return action["action"]

    # ------------------------------------------------------------ resource guard (worker/resguard.py)

    def guard_held(self) -> bool:
        """A red line is crossed (or the standard cleanup for one is running). Holds only background provisioning
        and the self-check (provision_checkpoint, selfcheck_loop). It never stops order-taking, and since
        2026-12-22 it does not hold an upgrade either (see upgrade_hold)."""
        limits = getattr(self, "guard_limits", None)
        return bool(limits and limits.enabled and (getattr(self, "guard_codes", None)
                                                   or getattr(self, "guard_pending", None)))

    def guard_report(self) -> dict:
        """Heartbeat fields. Only codes: a server that does not know them ignores them (no version check)."""
        limits = getattr(self, "guard_limits", None)
        if limits is None:
            return {}
        codes = list(getattr(self, "guard_codes", []) or [])
        return {"error_code": codes[0] if codes else None, "error_codes": codes,
                "guard": {"enabled": limits.enabled, "codes": codes, "since": getattr(self, "guard_since", None),
                          "readings": getattr(self, "guard_readings", {}) or {}, "limits": limits.report(),
                          "last_cleanup": getattr(self, "guard_last", None)}}

    async def guard_loop(self) -> None:
        if getattr(self, "guard_limits", None) is None:   # a Worker built without __init__ (tests)
            return
        while True:
            until = time.monotonic() + self.guard_limits.seconds
            waiting = getattr(getattr(self, "control", None), "preparing", False)
            try:
                if not Worker.handover_held(self):
                    self.guard_active = asyncio.current_task()
                    await self.guard_once()
                elif self.tracker is not None:
                    # Keep recording this process's own shared memory while
                    # draining. Only the active worker may start a sweep.
                    for tid in list(self.running):
                        await asyncio.to_thread(self.tracker.sample, tid)
            except Exception as e:   # never stops the worker
                log(f"guard: {type(e).__name__}")
            finally:
                self.guard_active = False
                self.guard_ready.set()
            while waiting and self.control.preparing and time.monotonic() < until:
                await asyncio.sleep(0.5)
            if not waiting:   # else the look skipped during a handover is due as soon as that has ended
                await asyncio.sleep(self.guard_limits.seconds)

    async def guard_once(self) -> list:
        limits, tracker = self.guard_limits, getattr(self, "tracker", None)
        now = time.monotonic()
        running = set(getattr(self, "running", {}))
        if now - self.guard_swept_at >= limits.sweep_seconds and not Worker.upgrade_first(self):
            self.guard_swept_at = now
            await self.guard_residue(running)
        else:
            for tid in running if tracker is not None else ():
                await asyncio.to_thread(tracker.sample, tid)
            if getattr(self, "tmp_due", False):      # a task has just ended
                await Worker.task_tmp_sweep(self, running)
        if not limits.enabled:
            self.set_guard([])
            return []
        readings = await asyncio.to_thread(resguard.read, self.work_root)
        codes = resguard.evaluate(readings, limits, self.guard_codes)
        if (codes and now - self.guard_cleaned_at >= limits.clean_gap_seconds
                and not (getattr(self, "control", None) and Worker.upgrade_first(self))
                and not (codes == [resguard.LOW_DISK] and Worker.disk_retry_blocked(self))):
            self.guard_pending = codes
            self.guard_ready.set()  # serve() can lease during cleanup and enforce the per-target wait budget
            await self.guard_cleanup(codes)
            # Hold through the second read, including a failed read until the next successful sample.
            readings = await asyncio.to_thread(resguard.read, self.work_root)
            codes = resguard.evaluate(readings, limits, self.guard_codes)
        self.guard_readings = readings
        self.set_guard(codes)
        self.guard_pending = []
        if getattr(self, "upgrade_to", None) or getattr(self, "git_to", None):
            Worker.wake_if_idle(self)   # a pending upgrade that waited for this cleanup goes ahead now
        return codes

    def set_guard(self, codes: list) -> None:
        prev = list(getattr(self, "guard_codes", []) or [])
        if codes != prev:
            if codes:
                if not prev:
                    self.guard_since = int(time.time())
                log(f"guard: {','.join(codes)} after the standard cleanup: warning only, still taking orders "
                    f"({self.guard_readings})")
            else:
                self.guard_since = None
                log(f"guard: {','.join(prev)} cleared")
        self.guard_codes = list(codes)

    async def guard_residue(self, running: set) -> dict:
        """Finished tasks' leftover processes and /dev/shm entries, render dirs of task dirs not in use."""
        out = {}
        tracker = getattr(self, "tracker", None)
        try:
            if tracker is not None:
                out = await asyncio.to_thread(tracker.sweep, running)
            busy = set(self.busy_dirs) | set(getattr(self, "cleaning", {}))
            n, freed = await asyncio.to_thread(resguard.stale_renders, self.work_root, busy,
                                               getattr(self, "guard_cleaning", False), log)
            out |= {"render_dirs": n, "render_bytes": freed}
        except Exception as e:
            log(f"guard: residue sweep failed ({type(e).__name__})")
        return out | await Worker.task_tmp_sweep(self, running)

    async def task_tmp_sweep(self, running) -> dict:
        """The /tmp/ar-<task>-* directories this worker made for tasks that ended with their results saved: on every
        machine, only those this release made. An earlier release's need the machine's cleanup permission as before
        and the server's word that the task is over; on 示例工位 and 示例工位 they stay until somebody has confirmed them."""
        state, n, freed = self.work_root / ".state", 0, 0
        self.tmp_due = False
        try:
            held = {cleanup.task_id_of(name) for name in {*self.busy_dirs, *getattr(self, "cleaning", {})}}
            running = {*running, *getattr(self, "running", ()), *Worker.peer_tasks(self), *held}
            rows = tmp_expire.own(state)["rows"]
            todo = {p: rows[p]["tid"] for p in await asyncio.to_thread(tmp_expire.due, state, running) if p in rows}
            if sys.platform != "darwin" and machine_type.active(self) and not machine_type.tasks_only(self):
                old = await asyncio.to_thread(tmp_expire.older, state, running)
                if old:
                    r = await self.post("/w/tasks/status", {"worker_id": self.worker_id,
                                                            "ids": sorted(set(old.values()))[:250]})
                    r.raise_for_status()
                    facts = r.json().get("tasks") or {}
                    todo.update({p: tid for p, tid in old.items() if not cloud_cleanup.hold_reason(facts.get(tid))})
            if todo:
                used = await asyncio.to_thread(homecache.in_use_snapshot)
                for path, tid in todo.items():
                    if tid in getattr(self, "running", ()) or tid in Worker.peer_tasks(self):
                        continue
                    size = await asyncio.to_thread(tmp_expire.remove, state, tid, path, used)
                    if size is not None:
                        n, freed = n + 1, freed + size
        except Exception as e:
            log(f"guard: task temp directories not swept ({type(e).__name__})")
        if n:
            log(f"guard: {n} task temp director{'y' if n == 1 else 'ies'} removed ({freed // (1 << 20)} MB)")
        return {"tmp_dirs": n, "tmp_bytes": freed} if n else {}

    async def guard_archive(self, path: Path) -> None:
        """Evidence first (once per directory state), then the directory may go."""
        try:
            key = (str(path), (await asyncio.to_thread(path.stat)).st_mtime_ns)
        except OSError:
            return
        if key in self.guard_archived:
            return
        while len(self.guard_archived) >= GUARD_ARCHIVED_MAX:
            self.guard_archived.pop()
        self.guard_archived.add(key)
        await asyncio.to_thread(resguard.archive_evidence, path, self.work_root, path.name, None, log)

    async def guard_cleanup(self, codes: list) -> dict:
        """Cleanup under resource pressure, without changing order-taking: finished tasks' residue (processes,
        /dev/shm), render frames, tmp packages, then the regular sweep (finished task directories with the
        server's confirmation, partial downloads, caches, environments). Evidence is archived before it goes."""
        self.guard_cleaned_at = time.monotonic()
        try:
            before = (await asyncio.to_thread(shutil.disk_usage, self.work_root)).free
        except OSError:
            before = None
        log(f"guard: {','.join(codes)}: running the standard cleanup")
        self.guard_cleaning = True
        summary: dict = {"at": int(time.time()), "codes": list(codes)}
        try:
            summary |= await self.guard_residue(set(getattr(self, "running", {})))
            # Scratch cleanup belongs to the staged sweep, with the running task paths and per-path receipts.
            try:
                if not Worker.cleanup_wait(self):
                    await self.run_cleanup()
            except Exception as e:
                log(f"guard: regular cleanup failed: {clean_policy.located(e)}")
        finally:
            self.guard_cleaning = False
        try:
            if before is not None:
                summary["freed_bytes"] = max(
                    0, (await asyncio.to_thread(shutil.disk_usage, self.work_root)).free - before)
        except OSError:
            pass
        self.guard_last = summary
        log(f"guard: cleanup {summary}")
        return summary

    def task_residue(self, tid: str, workdir: Optional[Path], saved: bool = False) -> None:
        """When a task ends (in a thread): end its leftover processes, clear its /dev/shm, drop its render dir.
        saved: the server has its result and nothing is left to push or upload."""
        tracker = getattr(self, "tracker", None)
        if tracker is not None:
            try:
                tracker.finish(tid)
            except Exception as e:
                log(f"task {tid} guard cleanup failed: {type(e).__name__}")
        try:   # its temp directory outside the task directory goes with the guard's next look (task_tmp_sweep)
            if tmp_expire.ended(self.work_root / ".state", tid, workdir, saved):
                self.tmp_due = True
        except Exception as e:
            log(f"task {tid}: end not noted for its temp directory ({type(e).__name__})")
        if workdir is None:
            return
        freed = resguard.remove_render(self.work_root, workdir, log=log)
        if freed:
            log(f"task {tid}: render frames removed ({freed // (1 << 20)} MB)")

    # ------------------------------------------------------------ one task

    async def run_task(self, task: dict) -> None:
        tid = task["id"]
        owner = {"worker_id": self.worker_id, **{k: task[k] for k in ("attempt", "leased_at") if k in task}}
        beat = getattr(self, "beat", None)
        if beat:
            beat.lease(tid, owner)
        try:
            try:
                await self._run_leased_task(task, owner)
            except cloud_space.CleanRestart:
                # The first attempt never emitted started or ran an executor. Its partial checkout
                # cannot be used, even for rescue. Keep it intact and use the normal fresh-name loop.
                getattr(self, "_cloud_readers", {}).pop(tid, None)
                if not self.stopping:
                    await self._run_leased_task(dict(task, _clean_start=True), owner)
        finally:
            getattr(self, "_cloud_readers", {}).pop(tid, None)
            if not getattr(self, "control", None):
                getattr(self, "_cloud_preparing", {}).pop(tid, None)
            if beat and beat.leases.get(tid) is owner:
                beat.lease(tid)

    async def _run_leased_task(self, task, owner):
        received = task.get("_received_at", time.monotonic())
        tid = task["id"]
        trial = task.get(trial_isolation.FEATURE) is True
        if trial:
            task = dict(task, trusted=False)
            self.trial_ready = await asyncio.to_thread(trial_sandbox.ready)
            if not self.trial_ready:
                return await gemini.reject_lease(self, tid, {**owner, **({"completion_key": task["completion_key"]}
                                                  if task.get("completion_key") else {})}, trial_isolation.MESSAGE,
                                                  code=trial_isolation.UNAVAILABLE)
        if machine_info.is_cloud_host(getattr(self, "host", None)):
            name = task.get("adapter")
            reason = None
            if name not in machine_info.CLOUD_ADAPTERS:
                reason = "Unsupported cloud executor"
            elif model_gateway.FEATURE in task:
                # A malformed grant must never turn into a request on the owner's account.
                grant = task[model_gateway.FEATURE]
                if (not isinstance(grant, dict) or not isinstance(grant.get("token"), str)
                        or not grant["token"].strip() or not str(grant.get("base_url")).startswith("/w/model/")):
                    reason = "Invalid site API grant"
            elif task.get("codex_local_api") or not await probes.cloud_ready(self, name):
                reason = str(probes.CloudLoginRequired(name))
            if reason:
                await gemini.reject_lease(self, tid, {**owner, "completion_key": task["completion_key"]}
                                          if task.get("completion_key") else owner, reason)
                return
        if task.get(ide_live.FEATURE):
            return await ide_live.run(self, task, owner)
        saved = []
        missing = 0
        handed = False      # outputs left to the background upload
        control = getattr(self, "control", None)
        if control and not await control.wait_for_directory(task, owner):
            return
        if task.get("adapter") == "gemini" and not gemini.allowed(task, self.adapters):
            await gemini.reject_lease(self, tid, {**owner, "completion_key": task["completion_key"]}
                                      if task.get("completion_key") else owner)
            return
        snapshot_task = bool(task.get("local_snapshot"))
        mode, why = (trust.SANDBOX, "project") if snapshot_task else trust.task_mode(task)
        log(f"task {tid} leased (attempt {task.get('attempt')}, adapter {task.get('adapter')})")
        buf, alive = event_buffer.Events(), event_buffer.SignsOfLife()
        cancel = asyncio.Event()
        session_key = task.get("session_key")
        # claude/codex sessions are tied to their working dir, so all steps of one session
        # share ~/agent-runtime-work/s_<hash>; it is kept between steps. Plain tasks use <task_id>.
        restore_mode = task.get(cloud_git.CONTINUATION)
        optional = restore_mode in ("restore", "clean")
        clean_start = restore_mode == "clean" or optional and task.get("_clean_start") is True
        allow_local_resume = restore_mode != "clean" and not task.get("_clean_start")
        persistent = bool(session_key) and not optional
        # a project's task says where under the work root it lives (projects/<project>/<session or task>)
        sub = safe_subdir(task.get("work_subdir"))
        workdir = self.work_root / (sub or (session_dir_name(session_key) if persistent else tid))
        tag = "-".join(sub.split("/")[1:]) if sub else workdir.name   # names the task's git branch: ar/<tag>
        cloud_space.note(self, task)
        if not control:
            cloud_space.defer_claim(self, task, {workdir.name})
        # Below are dozens of quick looks at the work disk. When it does not answer, this order waits for it here, in
        # a thread, and not the event loop with every other order and the heartbeats.
        await asyncio.to_thread(os.path.exists, self.work_root)
        # Only independent tasks can use the standard root/<task> layout instead of a
        # blocked project parent. Never relocate a session or follow a project link.
        fallback = False
        if (sub and not persistent and cleanup.TASK.fullmatch(tid)
                and (not await asyncio.to_thread(cleanup.inside, self.work_root, workdir.parent)
                     or await asyncio.to_thread(lambda: any(
                         p.exists() and not p.is_dir() for p in (workdir.parent.parent, workdir.parent))))):
            workdir = self.work_root / tid
            fallback = True
        if pending := getattr(self, "cleaning", {}).get(workdir.name):
            await pending.wait()
        pin = task.get("session_restore")
        if isinstance(pin, dict) and isinstance(pin.get("parent"), str):
            if pending := getattr(self, "cleaning", {}).get(pin["parent"]):
                await pending.wait()
        resume = task.get("resume_commit")
        previous = None
        previous_branch = None
        reused = False
        if task.get("resume_local") and await asyncio.to_thread(
                lambda: cleanup.inside(self.work_root, workdir) and workdir.is_dir() and not workdir.is_symlink()):
            # Retain this task's edits. Existing checkout and branch checks still apply below.
            reused = True
            if task.get("previous_lease"):
                saved = await asyncio.to_thread(usage_backfill.local_session, self.work_root, tid,
                                                task["previous_lease"], task["adapter"])
                if saved:
                    task["native_session_id"] = saved
        if not persistent and not reused and (workdir.parent == self.work_root
                               or await asyncio.to_thread(cleanup.inside, self.work_root, workdir.parent)):
            base = workdir
            index = 0
            while await asyncio.to_thread(lambda: workdir.exists() or workdir.is_symlink()):
                # A limit retry may have only this checkout if the mirror write failed.
                prior_repo = workdir / prep.REPO_DIR
                if (resume and task.get("repo") and not prep.is_local_path(task["repo"])
                        and await asyncio.to_thread(cleanup.inside, self.work_root, prior_repo / ".git")
                        and await asyncio.to_thread((prior_repo / ".git").is_dir)):
                    try:
                        reused = await asyncio.to_thread(prep.head, prior_repo) == resume
                    except NotADirectoryError:
                        # The checkout disappeared during the probe. Require a verified
                        # checkpoint from another retry or the mirror below.
                        reused = False
                    if reused:
                        break
                if not optional:
                    previous = workdir
                index += 1
                workdir = base.with_name(f"{base.name}-retry-{index}")
            if previous and task.get("repo") and prep.is_local_path(task["repo"]):
                previous_branch = f"ar/{tag}" + (f"-retry-{index - 1}" if index > 1 else "")
                tag += f"-retry-{index}"  # Git won't attach the old branch to two worktrees.
        # A cleaner can acquire a hold while the off-loop probes choose a retry directory.
        # Claim the actual name without yielding between the final check and registration.
        while pending := getattr(self, "cleaning", {}).get(workdir.name):
            await pending.wait()
        native_busy = self.__dict__.setdefault("_cloud_busy_sessions", set())
        preparing = getattr(self, "_cloud_preparing", {})
        if tid in preparing:
            preparing[tid][0].add(workdir.name)
        if control:
            control.reservations[tid].add(workdir.name)
            control.update()

        def claim_directory():
            names, _ = preparing.pop(tid, ({workdir.name}, None))
            self.busy_dirs.update(names if control else {workdir.name})
            if task.get("native_session_id"):
                native_busy.add(task["native_session_id"])

        if tid not in preparing:
            claim_directory()
        restore_plan = None
        scope = os.urandom(16).hex()
        tracker = getattr(self, "tracker", None)
        if tracker is not None:
            await asyncio.to_thread(tracker.start, tid, scope)
        worktree_repo: Optional[str] = None
        branch: Optional[str] = None
        # a repository named by owner/name or URL is prepared by the worker in <workdir>/repo
        managed = bool(task.get("repo")) and not prep.is_local_path(task["repo"])
        repo_dir = workdir / prep.REPO_DIR
        confirmed = None
        cloud_upstream = None
        transfer = None
        preserve = bool(managed and resume)
        project = None      # workspace.Job
        directory_ready = False
        created_fd = None
        deps_early = None
        early = None      # input files being fetched beside the checkout (att.Early)
        inputs_fetch = None   # how far they are (att.Fetch)
        repo_info: Optional[dict] = None
        deps_info: Optional[dict] = None
        deps_request = None
        repo_url: Optional[str] = None
        name = task.get("adapter")
        adapter = None

        # Runtime and idle thresholds never interrupt an executor, even on an old lease.
        t0 = time.monotonic()
        progress = [t0]
        outcome = {"accepted": False, "native": None}   # result accepted by the server?
        stop: list[tuple[str, str]] = []
        stopped = asyncio.Event()
        retries = in_place.Retries(self, task)

        # counts for the server's 疑似卡住 rule, only when this server asked for them (an older server would
        # take the events for output). Warning only: nothing here ends or pauses anything.
        signals = (stall_signals.Signals(tid, workdir / att.OUT_DIR) if task.get("stall_watch") else None)

        async def emit(kind: str, payload, *, addition=None) -> None:
            if kind not in ("mem", stall_signals.EVENT, PUSH_NOTE):
                progress[0] = time.monotonic()
            if signals is not None:
                try:
                    signals.observe(kind, payload)
                except Exception:
                    pass
            if kind == "stdout":
                # The CLI announces its native ID before the first metered call.
                # A SIGKILL can discard the whole buffer before the next flush.
                await bind_usage()
                if alive.skip(payload):
                    return
                if addition:
                    payload = task_append.public_output(payload, addition)
                else:
                    payload = public_event(payload, root=repo_dir if managed else workdir, private=private_values())
                    if transfer:
                        transfer.observe(payload)
                # Older servers replay all main events to project peers.
                if task.get(tool_preview.FEATURE) is not True or snapshot_task:
                    payload = tool_preview.without_previews(payload)
                if retries.pending:
                    await retries.observe(emit, adapter, payload)
            buf.append({"kind": kind, "payload": payload})
            if link:
                link.note(kind, payload)

        def agent_pid() -> Optional[int]:
            proc = getattr(adapter, "proc", None)
            return proc.pid if proc is not None and proc.returncode is None else None

        async def stall_sampler() -> None:
            while True:
                await asyncio.sleep(stall_signals.SAMPLE_S)
                if not signals.ready:   # the baseline (outputs/, HEAD) is taken just before the executor starts
                    continue
                try:
                    pid = agent_pid()
                    await asyncio.to_thread(signals.sample, pid)
                    if repo_info:
                        sha = await asyncio.to_thread(prep.head, repo_dir)
                        if signals.head and sha and sha != signals.head:
                            await emit("commit", {"commit_sha": sha})
                        signals.head = sha or signals.head
                    if pid and (rep := signals.report()) is not None:
                        await emit(stall_signals.EVENT, rep)
                except Exception as e:
                    log(f"task {tid} stall signals skipped ({type(e).__name__})")

        dispatch_token = controller_packet = None

        async def close_dispatch():
            nonlocal dispatch_token
            if dispatch_token:
                try:
                    await self.post(f"/w/tasks/{tid}/dispatch-token",
                                    {**owner, "lease": task[dispatch_tools.FEATURE], "close": True})
                except httpx.HTTPError:
                    pass  # The server independently expires the grant with the lease.
                dispatch_token = None
                if adapter:
                    adapter.dispatch_token = adapter.dispatch_url = None

        def private_values():
            values = (adapter.native_ids if adapter else set()) | own_secrets()
            if dispatch_token:
                values.add(dispatch_token)
            if grant := task.get(model_gateway.FEATURE):
                values.add(grant["token"])
            if channel:
                values.update(channel.env.values())
            return values

        generation = {"executor_lease": task["executor_lease"]} if task.get("executor_lease") else {}
        publisher = getattr(self, "publisher", None)
        draft = None
        sending = asyncio.Lock()
        link = None        # uplink.Order, from the moment the helpers run
        delivery = codex_reporting.Delivery() if generation and name == "codex" else None
        # Internal lease opt-in only. Diagnostics never enter stdout, billing or the task result.
        codex_diagnostics = (codex_reporting.CompletionDiagnostics()
                             if delivery and task.get("codex_diagnostics_v1") is True else None)
        codex_request = None
        request_pending = False  # unacknowledged Codex launch or Claude default refusal
        bound_session = None
        binding = asyncio.Lock()

        async def bind_usage():
            nonlocal bound_session
            session = getattr(adapter, "session_id", None)
            if (not generation or not session or session == bound_session or name not in ("codex", "claude_code")
                    or task.get(model_gateway.FEATURE)):
                return
            async with binding:
                if session != bound_session and await asyncio.to_thread(
                        usage_backfill.bind, self.work_root, tid, generation["executor_lease"], name, session):
                    bound_session = session

        exec_sent = None   # exec_model_v1: the last report the server acknowledged
        default_refusal = None

        async def exec_report():
            """This run's requested/actual model report, once the CLI has been launched."""
            a = adapter
            fn = getattr(a, "exec_model_report", None) if name in exec_model_report.ADAPTERS else None
            if fn is None or getattr(a, "proc", None) is None:
                return None
            try:
                # Codex reads its rollout file: keep that off the event loop.
                return await asyncio.to_thread(fn) if getattr(a, "rollout_dirty", False) else fn()
            except Exception as e:
                log(f"task {tid} exec model report skipped ({type(e).__name__})")
                return None

        finished_checkout = None
        completion_acked = False

        def completion_status(reply, packet):
            nonlocal completion_acked, finished_checkout
            if reply.status_code == 200 and "status" in packet:
                try:
                    answer = reply.json()
                    completion_acked = answer.get("ok") is True
                    if completion_acked and (beat := getattr(self, "beat", None)):
                        beat.lease(tid)
                    outcome["handoff"] = completion_acked and answer.get("status") == "queued"
                    # A queued handoff and a late receipt are acknowledgements, but
                    # neither makes this directory the terminal cloud restore point.
                    outcome["accepted"] = (completion_acked and answer.get("status") != "queued"
                                           and not answer.get("duplicate") and answer.get("adopted", True))
                except (AttributeError, ValueError):
                    pass
            if reply.status_code == 200 and packet.get("managed_checkout_v1"):
                try:
                    answer = reply.json()
                    proof = answer["managed_checkout_v1"]
                    if (answer["ok"] is True and proof["worker_id"] == self.worker_id
                            and proof["status"] == packet["status"] and proof["status"] in cleanup.TERMINAL
                            and type(proof["attempt"]) is int and proof["attempt"] == owner["attempt"]
                            and proof["leased_at"] and proof["leased_at"] == owner["leased_at"]):
                        finished_checkout = proof
                except (ValueError, KeyError, TypeError, AttributeError):
                    pass  # An older server or an ambiguous acknowledgment cannot authorize removal.
            return reply.status_code

        async def post_task(route, packet):
            path = f"/w/tasks/{tid}/{route}"
            post = link.post if link and route == "events" else self.post
            reply = await post(path, packet)
            if (reply.status_code != 503 or not delivery
                    or not ("usage_batch" in packet or "usage_last_batch" in packet)):
                return completion_status(reply, packet)
            try:
                challenge = reply.json()
            except (ValueError, AttributeError):
                return reply.status_code
            if not isinstance(challenge, dict) or challenge.get("error_code") != "LEASE_RENEW_REQUIRED":
                return reply.status_code
            # Only this explicit rejection proves the entire packet was rolled
            # back. Keep the flush lock and the original ordinal across renewal.
            # Don't block later batches indefinitely if /renew alone is down.
            # After a transient retry, fall back to the usual sanitized gap
            # recovery or the completion loop. Only a 409 signals owner loss.
            for attempt in range(2):
                if self.stopping or cancel.is_set():
                    break
                status = await self.renew_once(tid, {**owner, **generation, "usage_reconnect": True})
                if status == 200:
                    if self.stopping or cancel.is_set():
                        break
                    return completion_status(await post(path, packet), packet)
                if status == 409:
                    return status
                if status and status < 500 and status not in (408, 429):
                    break
                if not attempt:
                    await asyncio.sleep(1)
            return reply.status_code

        async def flush(*, final=False) -> None:
            # The periodic flusher may already have removed the final batch
            # from buf. Completion must not overtake that in-flight POST.
            async with sending:
                # A final progress/commit batch requeued after a network
                # exception has no next periodic tick. Give it one more try.
                again = final and name == "codex"
                left = buf.size      # what waits now goes in several requests; what comes meanwhile, next time
                while True:
                    before = buf.size
                    if await send_batch():
                        if not again or cancel.is_set() or self.stopping:
                            break
                        again = False
                        continue
                    left -= max(1, before - buf.size)
                    if not buf or cancel.is_set() or (left <= 0 and not final):
                        break

        async def send_batch() -> bool:
            """Return whether ordinary events were put back at the head of the queue."""
            nonlocal request_pending, exec_sent
            await bind_usage()
            report = await exec_report()
            report_new = report is not None and report != exec_sent
            # Retry unacknowledged launch metadata on the ordinary flush timer,
            # even without stdout. Never replay a metered packet for this.
            held = link.held if link else None
            if (not held and not buf and not request_pending and not report_new) or (delivery and cancel.is_set()):
                return False
            batch = [] if held else link.take() if link else buf.take()
            # native session ids never leave the worker inside events; its own credentials never at all,
            # also when there is no adapter (not offered here, or it failed to start)
            ids = private_values()
            # A large batch is serialised and searched for secrets: off the event loop.
            batch = await asyncio.to_thread(scrub, batch, ids)
            items = [e["payload"] for e in batch if codex_reporting.is_meter_event(e)] if name == "codex" else []
            packet = {**owner, **generation, "events": batch}
            if request_pending and default_refusal:
                packet["claude_default_refusal"] = default_refusal
            launch = codex_request if request_pending else None
            if launch:
                packet["codex_request"] = scrub(launch, ids)
            if report_new:
                packet["exec_model_report"] = scrub(report, ids)
            if items and delivery:
                packet["usage_batch"] = delivery.next_batch()
                if codex_diagnostics:
                    packet["codex_diagnostics_v1"] = codex_diagnostics.snapshot(delivery)
            if held:     # not answered yet: exactly the same again, before anything newer
                packet, items, launch, report, report_new = held
            elif link:
                link.hold(packet, items, launch, report, report_new)
            try:
                status = await post_task("events", packet)
                if status == 409:
                    cancel.set()
                    return False
                if link and link.keep(status):
                    return True
                lost = not 200 <= status < 300
                # A resume retry may have launched again while this POST was in flight.
                if not lost and ("claude_default_refusal" in packet or (launch is not None and launch is codex_request)):
                    request_pending = False
                if not lost and report_new:
                    exec_sent = report
            except Exception as e:
                # Preserve FIFO retries for ordinary progress and commits. An
                # ambiguous metered POST can only recover its bounded counters.
                log(f"task {tid} event flush failed: {e!r}")
                if link and link.keep():
                    return True
                if not items:
                    buf.put_back(batch)
                    return bool(batch)
                lost = True
            if link and link.held:
                if lost:
                    log(f"task {tid} event packet refused (HTTP {status})")
                link.settle()
            if lost and items and delivery:
                delivery.remember(packet["usage_batch"], items)
            return False

        async def flusher() -> None:
            while True:
                await (link.tick(FLUSH_SECONDS) if link else asyncio.sleep(FLUSH_SECONDS))
                await flush()

        # Keep process inspection off the renewal path, even if the thread pool is saturated.
        latest_sample = (None, None)

        async def sampler() -> None:
            nonlocal latest_sample
            tracker = executor_view.Tracker()
            previous = None
            while True:
                await asyncio.sleep(min(5, RENEW_SECONDS / 2))
                proc = getattr(adapter, "proc", None)
                try:
                    if proc is not None and proc is not previous:
                        tracker.reset_root()
                        proc.executor_tracker = tracker
                        previous = proc
                    latest_sample = (proc, await asyncio.to_thread(executor_view.sample, proc))
                except Exception:
                    latest_sample = (None, None)

        seen_reported = False

        def renewal():
            report = owner
            if generation:
                proc, sample = latest_sample
                if proc is None or proc is not getattr(adapter, "proc", None) or proc.returncode is not None:
                    sample = None
                report = {**owner, **generation, "executor_sample": sample}
            if not seen_reported:
                if getattr(adapter, "output_seen", False):
                    report = {**report, "startup_output": True}  # includes a partial line
                elif (silent := startup.silent_seconds(adapter)) >= STARTUP_SILENCE_S:
                    # submit may still be draining a long prompt into the CLI's stdin.
                    report = {**report, "startup_silent_s": silent}
            return report

        def renewed(report):
            nonlocal seen_reported
            seen_reported = seen_reported or bool(report.get("startup_output"))
            self.retrying.pop(tid, None)

        async def renewer() -> None:
            # Like heartbeat_loop, keep trying throughout an outage. Only an
            # explicit ownership conflict cancels a still-running adapter.
            delay = RENEW_SECONDS
            while True:
                # None: no heartbeat has renewed this order in the meantime.
                status = await (link.renewal_due(delay, RENEW_SECONDS) if link else asyncio.sleep(delay))
                if status is None:
                    report = renewal()
                    status = await self.renew_once(tid, report)
                    if status == 200:
                        renewed(report)
                if status in (200, 409):
                    self.retrying.pop(tid, None)
                else:
                    self.retrying[tid] = owner
                if status == 409:
                    if beat := getattr(self, "beat", None):
                        beat.lease(tid)
                    cancel.set()
                    return
                delay = RENEW_SECONDS if status == 200 else 5

        timing_sent = False

        manifest = {}
        pending_result = None
        upload_fenced = False

        session_segment = None

        async def collect_usage(native):
            nonlocal session_segment
            if (session_segment is not None or not generation or name not in ("codex", "claude_code")
                    or adapter is None or trial or task.get(model_gateway.FEATURE)):
                return
            try:
                # Freeze the window after appended turns, before uploads
                # or delivery can delay the first durable completion.
                session_segment = await asyncio.to_thread(
                    session_usage.completion, adapter, owner.get("leased_at") or retries.since,
                    native or bound_session or task.get("native_session_id"), previous=retries.sessions)
            except Exception:
                pass  # optional metering must never strand a completion

        async def return_project():
            """The user's changes go back before the task ends, however it ends."""
            nonlocal preserve
            if project and project.ready and not project.done:
                if (await workspace.give_back(self, task, project, log)).get("kept"):
                    preserve = True

        async def checkpoint(packet):
            nonlocal preserve
            if packet["status"] == "succeeded" and hasattr(self, "state_dir"):
                try:
                    return await asyncio.to_thread(outbox.journal, self, tid, packet)
                except Exception as exc:
                    preserve = True
                    log(f"task {tid} completion journal failed: {type(exc).__name__}")

        def completion_packet(status, result, native, error_code=None, error_msg=None):
            if retries.history:
                result = dict(result or {}, in_place_retries=retries.history)
            ids = private_values()
            packet = {**owner, "status": status, "result": scrub(result, ids),
                      "error_code": scrub(error_code, ids), "error_msg": scrub(error_msg, ids),
                      "native_session_id": native}
            if reporting and closing.done_at is not None:
                packet["agent_done_ago_s"] = int(time.monotonic() - closing.done_at)
            if session_segment:
                packet.update(**generation, session_usage=session_segment)
            if task.get("completion_key"):
                packet.update(**generation, completion_key=task["completion_key"])
            if manifest:
                packet["output_manifest"] = scrub(list(manifest.values()), ids)
            if saved and status == "succeeded":
                packet.update(recovery=saved, missing=missing)
            return packet

        async def post_output(path, body):
            nonlocal upload_fenced
            # Record only checked snapshots, including uploads whose reply never
            # arrived. No local paths, presigned URLs or file bytes in the journal.
            if path.endswith("/attachments"):
                # One flag per file. A concurrent part must not clear another part's lost-lease signal.
                upload_fenced = False
                name = body["name"]
                entry = {k: body[k] for k in ("name", "size", "sha256")}
                if manifest.get(name) != entry:
                    manifest[name] = entry
                    # UploadRetry can spend minutes on this one snapshot.
                    # Persist the completed answer before its first network I/O.
                    if pending_result is not None:
                        short = max(1, tally.get("total", 0) - tally.get("uploaded", 0))
                        draft = dict(pending_result, outputs_note=output_note.build(not_uploaded=short))
                        await checkpoint(completion_packet("succeeded", draft, native))
            reply = await self.post(path, {**body, **owner})
            if reply.status_code == 409 and task.get("completion_key"):
                try:
                    error = reply.json()
                    if error.get("detail", error).get("error_code") == "NOT_YOUR_TASK":
                        upload_fenced = True
                except (ValueError, AttributeError):
                    pass
            if path.endswith("/attachments") and reply.status_code == 201:
                manifest[name]["id"] = reply.json()["id"]
            return reply

        async def report_timing(launched):
            nonlocal timing_sent
            if timing_sent:  # append and retry turns are not new leases
                return
            timing_sent = True
            data = ctx.timing.snapshot(launched)
            label = "领单到启动" if launched else "启动前结束"
            parts = "，".join(f"{k} {v}ms" for k, v in data["steps_ms"].items())
            if beside := data.get("parallel_ms"):
                parts += "；同时进行：" + "，".join(f"{k} {v}ms" for k, v in beside.items())
            if how := data.get("checkout"):
                parts += f"；代码副本：{how['text']}"
            await emit("prep_timing", dict(data, text=f"{label} {data['total_ms']}ms，{parts}"))

        def metered(body, delivery):
            """Codex: which numbered batches there were, and the counters of those the server may not have."""
            for key in ("usage_last_batch", "usage_report", "usage_more", "codex_reported"):
                body.pop(key, None)
            if delivery and delivery.last:
                ids = private_values()
                body.update(**generation, usage_last_batch=delivery.last)
                if report := delivery.report():
                    body["usage_report"] = scrub(report, ids)
                    if delivery.more:
                        body["usage_more"] = scrub(delivery.more, ids)
                if reported := delivery.reported():
                    body["codex_reported"] = scrub(reported, ids)

        async def forecast(body):
            """metered() for a journal: also what is still waiting, under the numbers it will get."""
            # A batch the flusher has just taken is in neither place while it is searched for secrets.
            while link and sending.locked() and not link.held:
                await asyncio.sleep(.005)
            metered(body, link.unsent(delivery) if link and delivery else delivery)

        async def finish(status: str, result: Optional[dict] = None, error_code: Optional[str] = None,
                         error_msg: Optional[str] = None, native: Optional[str] = None) -> None:
            if self.stopping and status != "succeeded":  # /w/offline requeues interrupted work
                log(f"task {tid} not reported ({status}): worker stopping, left to the server")
                return
            await report_timing(False)
            ids = private_values()
            await collect_usage(native)
            body = completion_packet(status, result, native, error_code, error_msg)
            # A managed task delivers code and outputs separately. Do not ask
            # the server to wait for a workspace snapshot that will never exist.
            if (directory_ready and not snapshot_task and cloud_space.enabled(self)
                    and not cloud_space.managed_task(self, workdir.name)):
                try:
                    checkout = ctx.checkout_receipt if managed and not (
                        getattr(adapter, "native_ids", None) or missing or handed or saved or manifest) else None
                    await cloud_space.stage(self, workdir, task, native or getattr(adapter, "session_id", None),
                                            completion=body, checkout=checkout, upstream=cloud_upstream)
                    body["cloud_snapshot"] = True
                except OSError as e:
                    log(f"task {tid} cloud journal failed: {type(e).__name__}")
            if transfer and transfer.outcome:
                body.update(**generation, snapshot_outcome=transfer.outcome)
            if generation and name == "claude_code":
                report = (inbox.claude_report if inbox and inbox.claude_report else
                          claude_reporting.report(getattr(adapter, "final", None)))
                claude_total = await retries.claude_total(report, session_segment, emit)
            # A final events POST can itself hang or fence this lease. Protect
            # the answer before it, then persist the exact enriched wire packet.
            if name == "codex":
                await forecast(body)
            ticket = await checkpoint(body)
            await flush(final=True)
            if default_refusal:
                body.update(**generation, claude_default_refusal=default_refusal)
            if (managed and not persistent and not preserve and not saved and not missing
                    and ctx.checkout_receipt and workdir.name == tid):
                body["managed_checkout_v1"] = True
            if generation and name == "claude_code":
                if claude_total:
                    body.update(**generation, usage_report=scrub(claude_total, ids))
            else:
                await forecast(body)
            if codex_request:
                # A missing or unacknowledged events packet must not lose the
                # request. It is never part of the usage replay or public result.
                body.update(**generation, codex_request=scrub(codex_request, ids))
            if codex_diagnostics and adapter is not None:
                body.update(**generation, codex_diagnostics_v1=codex_diagnostics.snapshot(delivery))
            if report := await exec_report():
                body.update(**generation, exec_model_report=scrub(report, ids))
            ticket = await checkpoint(body) or ticket
            # Keep the renewer alive if the adapter finishes during a restart.
            deadline = att.retry_clock() + att.retry_seconds()
            delay = 1
            while not self.stopping and (not cancel.is_set() or ticket or task.get("completion_key")):
                if link and (link.waiting or sending.locked()) and not cancel.is_set():
                    # The result never overtakes output: what an outage has held up goes first, also a batch the
                    # flusher has just taken and not sent yet (it is searched for secrets in a thread).
                    await flush(final=True)
                    if link.held and not cancel.is_set():
                        await link.pause()
                        continue
                if link and name == "codex" and not link.waiting and not sending.locked():
                    # The flusher may have sent the rest while the journal was written or during the pause above: the
                    # numbers in body were a forecast. Nothing may be awaited between here and the request.
                    metered(body, delivery)
                try:
                    code = await post_task("complete", body)
                    log(f"task {tid} complete -> {status} ({code})")
                    if ticket and completion_acked:
                        await asyncio.to_thread(outbox.acknowledge, self, ticket)
                    if code < 500 and code not in (408, 429):
                        outcome["native"] = (native or getattr(adapter, "session_id", None)
                                             or task.get("native_session_id"))
                        return
                except Exception as e:
                    log(f"task {tid} complete failed: {e!r}")
                if cancel.is_set():
                    return  # persisted, no longer hold this executor slot
                # Dropping a finished result while heartbeats keep the lease alive
                # would strand the task. Renew until acceptance or an ownership conflict.
                await att.retry_sleep(delay if att.retry_clock() < deadline else RENEW_SECONDS)
                delay = min(delay * 2, 15)

        # putting the code and files in place says where it has got to (an event at every new stage,
        # and at least every PREP_BEAT_S while a stage lasts) and has a limit of its own (PREP_TIMEOUT)
        ctx = prep.Ctx(received=received)
        ctx.trial = trial
        timing = ctx.timing
        prepping = [False]
        install_ctx = None

        def interrupted():
            return cancel.is_set() or bool(stop) or self.stopping

        async def prepare_cloud():
            nonlocal clean_start
            if clean_start or (task.get("resume_local") and reused):
                return [], {}
            ctx.say("云空间取回")
            previous_phase = timing.phase
            timing.step(ctx.stage)
            prepping[0] = True
            try:
                plan = await cloud_space.prepare_restore(self, task, workdir, ctx=ctx, interrupted=interrupted, emit=emit)
                if interrupted():
                    raise cloud_space.RestoreInterrupted()
                if optional and not plan[0]:
                    clean_start = True
                return plan
            except cloud_space.RestoreDenied:
                raise
            except cloud_space.CloudRestoreError as exc:
                if not optional or interrupted():
                    raise
                log(f"task {tid} continuing without archive: {exc.reason}")
                clean_start = True
                return [], {}
            finally:
                prepping[0] = False
                timing.step(previous_phase)

        async def report_prepare_stop():
            reason, detail = stop[0]
            await emit("stopped", {"reason": reason, "detail": detail, "stage": "prepare"})
            await finish("failed", error_code=reason, error_msg=detail)

        async def prep_beat() -> None:
            said, at = None, 0.0
            while True:
                await asyncio.sleep(1)
                active = ctx if prepping[0] else install_ctx
                if active is None:
                    continue
                t = time.monotonic()
                fetch = inputs_fetch if active is ctx and inputs_fetch and inputs_fetch.large else None
                if fetch and active.stage == INPUTS_STAGE:
                    active.detail = fetch.progress()
                if active.stage != said or t - at >= (min(PREP_PROGRESS_S, PREP_BEAT_S) if fetch else PREP_BEAT_S):
                    said, at = active.stage, t
                    prefix = "备料中：" if active is ctx else "测试环境："
                    text = prefix + active.text()
                    if fetch and early and not early.task.done():      # beside the checkout
                        if active.stage != INPUTS_STAGE:
                            text += f"；{INPUTS_STAGE} {fetch.progress()}"
                    await emit("prep", {"text": text, "stage": active.stage, "detail": active.detail,
                                        "elapsed_s": int(t - active.t0), "limit_s": int(active.limit_s),
                                        **({"inputs": {"done_bytes": fetch.done, "total_bytes": fetch.total}} if fetch else {})})
                    await flush()

        async def report_deps(info):
            if info.get("pending"):
                text = "测试环境将在首次使用时准备"
            elif info.get("ok"):
                text = "测试环境已就绪" + ("（新建）" if info.get("built") else "（沿用）")
            else:
                text = "测试环境没有装成"
            if info.get("detail"):
                text += "，" + info["detail"][:300]
            keys = ("ok", "pending", "built", "files", "failed", "seconds", "python")
            await emit("prep", {"text": text, "stage": "测试环境",
                                "deps": {k: info[k] for k in keys if k in info}})

        async def on_demand():
            nonlocal deps_info, install_ctx
            while not deps_request.requested():
                await asyncio.sleep(0.2)
            await emit("prep", {"stage": "测试环境", "text": "首次使用，正在准备测试环境"})
            installer = self.__dict__.setdefault("installers", {})[tid] = {}
            token = deps.install_owner.set(installer)
            install_ctx = prep.Ctx()
            try:
                # The executor may already have edited the repo. Use only the
                # pre-launch snapshot, with a fresh deadline from first use.
                deps_info = await asyncio.to_thread(deps.ensure, self.work_root, task["repo"], repo_dir,
                                                    install_ctx, what=deps_request.what)
            except asyncio.CancelledError:
                # to_thread may still be waiting for the shared lock. Expire
                # its deadline so it won't start an install after this task.
                install_ctx.limit_s = -1
                raise
            except Exception as exc:
                deps_info = {"ok": False, "detail": deps.error_detail(exc), "files": deps_info["files"], "failed": [],
                             "python": deps_info["python"],
                             "seconds": round(time.monotonic() - install_ctx.t0, 1)}
            finally:
                install_ctx = None
                deps.install_owner.reset(token)
                self.installers.pop(tid, None)
            if deps_info.get("detail"):
                deps_info["detail"] = scrub(deps_info["detail"], private_values())
            message = "" if deps_info["ok"] else deps.failure_note(deps_info, project_deps_lang)
            deps_request.complete(deps_info["ok"], message)
            await report_deps(deps_info)

        async def report_finishing(payload):
            packet = {**owner, **generation, "events": [{"kind": finishing.EVENT, "payload": scrub(payload, private_values())}]}
            return (await self.post(f"/w/tasks/{tid}/events", packet)).status_code

        closing = finishing.Finishing(report_finishing, lambda text: log(f"task {tid} {text}"))
        reporting = bool(task.get("finishing"))      # this server takes `finishing` reports
        progress_of = closing.upload if reporting else None
        if hub := getattr(self, "uplink", None):
            link = uplink.Order(hub, tid, buf, renewal, renewed)
        channel = None
        inbox = None
        backup = None
        backup_done = asyncio.Event()
        helpers = [asyncio.create_task(flusher()), asyncio.create_task(renewer()), asyncio.create_task(prep_beat())]
        if generation:
            helpers.append(asyncio.create_task(sampler()))
        if reporting:
            helpers.append(asyncio.create_task(closing.run()))
        self.__dict__.setdefault("task_stops", {})[tid] = (stop, stopped, emit, t0)
        if signals is not None:
            helpers.append(asyncio.create_task(stall_sampler()))
        try:
            # A legacy lease has no grant. Reject before starting any work on a forbidden target.
            push_options = {}
            want = task.get("push")
            if want and want not in (True, "true", "1", 1):
                protected = task.get("protected_branches")
                if protected is None:
                    protected = push_policy.protected_branches(task.get("repo") or "")
                allowed = task.get("allow_protected_push") is True
                if not allowed and str(want).strip() in protected:
                    await finish("failed", error_code="PUSH_PROTECTED", error_msg=push_policy.MESSAGE)
                    return
                push_options = dict(allow_protected_push=allowed, protected_branches=protected)
            if name not in ADAPTERS or name not in self.adapters:
                await finish("failed", error_code="ADAPTER_UNAVAILABLE", error_msg=f"adapter {name!r}")
                return
            adapter = ADAPTERS[name](emit)
            # Only lease selections suppress fallback. Legacy adapters may have their own defaults.
            codex_selected = False
            if name == "codex":
                model, effort = codex_selection(task)
                codex_selected = bool(model or effort)
                if model:
                    adapter.requested_model = model
                if effort:
                    adapter.requested_effort = effort
            # the task's own model wins over this machine's default; never swapped for another
            claude_default = (name == "claude_code" and task.get("requested_model_is_default") is True
                              and not task.get(model_gateway.FEATURE))
            task_selected = bool(task.get("requested_model")) and not claude_default
            refused_text = None   # the default was refused and the administrator set no backup
            if refusal := task_model.apply(name, adapter, task):
                await finish("failed", error_code=task_model.UNAVAILABLE, error_msg=refusal)
                return
            if task.get("inbox_read_only"):
                if name != "codex" or want or task.get("repo") or task.get("session_key"):
                    await finish("failed", error_code="INBOX_SCOPE", error_msg="无法确保本次答复只读")
                    return
                adapter.inbox_read_only = True
            # A merge order has the permissions of any other coding order. It never gets a push grant (merge_job.py).
            adapter.trusted = mode == "internal" and not task.get("inbox_read_only")
            merging = bool(task.get("merge_job") or task.get("merge_fix") or task.get("merge_test"))
            adapter.merge_order = merging
            # a task that works on a repository is a 开发/测试单: own ports + GitHub/pypi/npm only (Maintainer, 2026-12-14)
            adapter.dev_domains = ([d.strip() for d in (config.get("AGENT_RUNTIME_DEV_DOMAINS") or "").split(",") if d.strip()]
                                   if task.get("repo") and config.get("AGENT_RUNTIME_DEV_SANDBOX") != "0" else None)
            self.live_adapters[tid] = adapter
            if self.stopping:  # leased just as the stop came in: do not start the agent
                return

            if tid in preparing:
                # Keep renewal and cleanup protection live while the predecessor finishes.
                # Even chmod, Git probes and att.Early can invalidate its inventory.
                restore_plan = await prepare_cloud()
                while pending := getattr(self, "cleaning", {}).get(workdir.name):
                    await pending.wait()
                if interrupted():
                    raise cloud_space.RestoreInterrupted()
                claim_directory()

            async def linked_checkout(path, expected):
                return (await asyncio.to_thread(cleanup.inside, self.work_root, path / ".git")
                        and await asyncio.to_thread(prep.linked_checkout, Path(task["repo"]).expanduser(), path, expected))

            async def rescue(url):
                if not previous or not await asyncio.to_thread(cleanup.inside, self.work_root, previous):
                    return
                checkout = previous / prep.REPO_DIR if managed else previous
                if not await asyncio.to_thread(cleanup.inside, self.work_root, checkout / ".git"):
                    return
                if managed:
                    verified = await asyncio.to_thread(prep.managed_checkout, checkout, mirror, url)
                else:
                    verified = await linked_checkout(checkout, previous_branch)
                if verified:
                    try:
                        result = await asyncio.to_thread(prep.rescue, checkout, url, tid, worktree_repo)
                    except Exception as exc:
                        result = {"pushed": False, "error": type(exc).__name__}
                    await emit("rescue", result)
                    if result.get("error"):
                        log(f"task {tid} rescue failed: {result['error']}, kept {previous.name}")

            history_missing = []
            inputs_spent = {}

            loop = asyncio.get_running_loop()

            def fresh_url(aid):
                """In a download thread: the file's URL signed anew (30 minutes do not cover a slow large file)."""
                try:
                    r = asyncio.run_coroutine_threadsafe(
                        self.post(f"/w/tasks/{tid}/input-urls", {**owner, "ids": [aid]}), loop).result(60)
                    return r.json()["urls"].get(aid) if r.status_code == 200 else None
                except Exception as e:
                    log(f"task {tid} input URL not renewed ({type(e).__name__})")
                    return None

            if task.get("attachments"):
                inputs_fetch = att.Fetch(task["attachments"], self.work_root, fresh_url)
                att.track(inputs_fetch)

            async def inputs_arrived(download):
                """Waits as long as the files keep coming: the preparation's limit does not count this time, dead
                connections and retries have limits of their own. Ends early when the order is no longer ours."""
                download = asyncio.ensure_future(download)
                since = time.monotonic()
                try:
                    while not (await asyncio.wait({download}, timeout=1))[0]:
                        if cancel.is_set() or stop or self.stopping:
                            inputs_fetch.halt.set()
                    return download.result()
                finally:
                    inputs_fetch.halt.set()     # also when this task is cancelled: the thread must not go on alone
                    att.track(None)             # files appended later are fetched on their own
                    if ctx.limit_s:
                        ctx.limit_s += time.monotonic() - since

            def fetch_inputs(directory):
                if task.get("workbench_continuation"):
                    return att.download_workbench_inputs(task, directory, history_missing)
                return att.download_inputs(task["attachments"], directory)

            prompt = task["prompt"]
            batch, batched = None, False      # merge_batch.Batch, and whether it goes out as one candidate
            lone = None         # merge_job.Lookout of an order that goes out by itself
            project = workspace.Job(task, self.work_root, workdir) if task.get("workspace") else None
            coding = bool(task.get("repo") or project)   # chats, light and drawing orders keep the normal priority
            start_check = None
            ctx.say("任务目录")
            snapshot_base = None
            if snapshot_task:
                try:
                    local_snapshot.check_task(task)
                except att.AttachmentError as e:
                    await finish("failed", error_code=e.code, error_msg=str(e))
                    return
            if fallback or previous:
                await emit("prep", {"stage": ctx.stage, "text": "任务目录已占用，使用独立重试目录"})
            if not await asyncio.to_thread(cleanup.inside, self.work_root, workdir):
                if task.get("wb_output_isolation"):
                    await finish("failed", error_code="BAD_CHECKPOINT", error_msg="工作台目录不安全")
                    return
                raise prep.PrepError("PREP_PATH_CONFLICT", "任务目录越界或包含链接")
            if not managed and (task.get("checkout_only") is not None or task.get("checkout_paths") is not None):
                raise prep.PrepError("BAD_CHECKOUT_PATHS", "指定检出路径仅适用于受管仓库")
            if "session_restore" in task and not managed:
                raise prep.PrepError("BAD_CHECKPOINT", "会话恢复缺少受管仓库")
            if managed:
                try:
                    await asyncio.to_thread(workdir.mkdir, mode=0o700, parents=True)
                except FileExistsError:
                    if not ((persistent or reused)
                            and await asyncio.to_thread(lambda: workdir.is_dir() and not workdir.is_symlink())):
                        raise
                    await asyncio.to_thread(prep.restrict_directory, workdir)
                else:
                    created_fd = await asyncio.to_thread(prep.directory_fd, workdir)
                # the previous turn's checkout is gone (released by a cleanup, or the directory with it):
                # check it out again below instead of failing the turn.
                rebuild = bool(task.get("wb_previous") and resume and not (
                    await asyncio.to_thread(cleanup.inside, self.work_root, repo_dir / ".git")
                    and await asyncio.to_thread((repo_dir / ".git").is_dir)))
                branch = f"ar/{tag}"
                prepping[0] = True
                merge_ready = False      # the mirror and the checkout are there: a refusal can be checked against main
                try:
                    ctx.say("工作副本")
                    dot = repo_dir / ".git"
                    existing = await asyncio.to_thread(lambda: repo_dir.exists() or repo_dir.is_symlink())
                    if existing and await asyncio.to_thread(
                            lambda: not os.path.lexists(dot) and cleanup.inside(self.work_root, repo_dir)):
                        existing = not await asyncio.to_thread(evict.put_aside, workdir, repo_dir)
                    if task.get("dirty_checkout") and not existing:
                        raise prep.PrepError("BAD_CHECKPOINT", "包含未提交改动的工作副本不可用")
                    if existing and task.get("branch_repair"):
                        raise prep.PrepError("PREP_PATH_CONFLICT", "补救单必须使用全新工作副本")
                    if existing and not await asyncio.to_thread(
                            lambda: cleanup.inside(self.work_root, dot) and dot.is_dir()):
                        raise prep.PrepError("PREP_PATH_CONFLICT", "工作副本已占用或 Git 目录无效")
                    paths = prep.requested_paths(task, sparse_prep.split_prefix(task)[1])
                    only = prep.validate_paths(task.get("checkout_only"), only=True)
                    if "session_restore" in task and not await session_slim.authorized(self, task, owner, "prepare"):
                        raise prep.PrepError("BAD_CHECKPOINT", "会话恢复范围或当前租约未确认")
                    ctx.cache_scope = prep.cache_scope(task, mode, sub)
                    if task.get("attachments") and "session_restore" not in task:
                        try:
                            early = att.Early(workdir, fetch_inputs, inputs_spent)
                        except OSError:
                            pass   # fetched after the checkout instead, where a full disk is reported
                    ctx.say("镜像缓存")
                    timing.step("镜像缓存")
                    mirror, repo_url = await asyncio.to_thread(
                        prep.ensure_mirror, self.work_root, task["repo"], config.get("AGENT_RUNTIME_GIT_BASE") or "", ctx)
                    timing.step("工作副本与校验")
                    if mirror.name.endswith(".isolated.git"):
                        await emit("prep", {"stage": "镜像缓存", "text": "原路径冲突，使用隔离镜像"})
                    if not task.get("resume_commit") and not task.get("published_checkpoint"):
                        await rescue(repo_url)
                    ctx.say("工作副本")
                    if created_fd is not None and not await asyncio.to_thread(
                            lambda: os.path.samestat(os.fstat(created_fd), workdir.lstat())):
                        raise prep.PrepError("PREP_PATH_CONFLICT", "任务目录已被替换")
                    if "session_restore" in task and not (existing and task.get("resume_local")):
                        repo_info = await asyncio.to_thread(session_slim.restore, task, mirror, repo_url,
                                                            repo_dir, branch, ctx, paths)
                    elif existing:
                        if not await asyncio.to_thread(prep.managed_checkout, repo_dir, mirror, repo_url):
                            # a checkout made before the cache got its normalized name borrows the old one
                            borrowed = await asyncio.to_thread(prep.borrowed_cache, self.work_root, repo_dir, repo_url)
                            if not borrowed or not await asyncio.to_thread(prep.managed_checkout, repo_dir, borrowed,
                                                                           repo_url):
                                raise prep.PrepError("PREP_PATH_CONFLICT", "无法核实工作副本来源，已保留")
                            mirror = borrowed
                        head = await asyncio.to_thread(prep.head, repo_dir)
                        if not head:
                            raise prep.PrepError("PREP_PATH_CONFLICT", "工作副本缺少有效提交")
                        if task.get("published_checkpoint") and head != task["base_ref"]:
                            if workdir.name != tid or not await asyncio.to_thread(cleanup.inside, self.work_root, repo_dir / ".git"):
                                raise prep.PrepError("BAD_CHECKPOINT", "检查点不在本单独立目录")
                            repo_info = await asyncio.to_thread(prep.restore_published, mirror, repo_url, repo_dir,
                                                                task["base_ref"], branch, ctx, paths, only or None)
                        elif resume and head != resume:
                            raise prep.PrepError("BAD_CHECKPOINT", "工作副本与本单未推检查点不一致")
                        else:
                            try:
                                await asyncio.to_thread(prep.verify_paths, repo_dir, head, paths, ctx, only)
                            except prep.PrepError as e:
                                # The executor's own copy: a merge half done, a file it moved. That is its work, never
                                # a reason to give the order up (a copy of everything is not even looked at).
                                if e.code not in ("SPARSE_UNSUPPORTED", "CHECKOUT_PATH_MISSING", "BAD_CHECKOUT_PATHS"):
                                    raise
                                await emit("prep", {"stage": "工作副本", "text": "工作副本有未完成的改动，按现状继续"})
                                prompt += ("\n工作副本与开工时不同（例如合并做到一半、文件被移走），已按现状保留。"
                                           "请先用 git status 核对，再继续。缺少的文件用 git sparse-checkout add 取出。")
                            repo_info = {"commit": head, "branch": branch, "base_ref": task.get("base_ref")}
                    else:
                        start = task.get("base_ref")
                        # what the directory's checkout was at when a cleanup released it
                        marker = (None if task.get("branch_repair") or task.get("published_checkpoint")
                                  else cleanup.resume_marker(workdir, branch))
                        if not marker and allow_local_resume:
                            marker = await asyncio.to_thread(task_preserve.continuation, self, task, workdir)

                        async def available(sha):
                            try:
                                if await asyncio.to_thread(prep.has_checkpoint, mirror, sha, ctx):
                                    return True
                                # published: bring it into the machine cache from the remote
                                await asyncio.to_thread(prep.fetch_ref, mirror, sha, ctx)
                                return await asyncio.to_thread(prep.has_checkpoint, mirror, sha, ctx)
                            except prep.PrepError:
                                return False

                        if resume and re.fullmatch("[0-9a-f]{40}", resume):
                            if not ((rebuild or marker) and await available(resume)) and not (
                                    not (rebuild or marker) and await asyncio.to_thread(
                                        prep.has_checkpoint, mirror, resume, ctx)):
                                if not (rebuild or marker):
                                    raise prep.PrepError("BAD_CHECKPOINT", "本单未推检查点在持有机上不可用")
                                fallback = marker if marker and await available(marker) else start
                                await emit("prep", {"stage": "工作副本",
                                                    "text": f"上轮提交 {resume[:12]} 在本机和远端都不可用，"
                                                            f"从 {(fallback or '默认分支')[:40]} 重新检出"})
                                prompt += (f"\n上轮提交 {resume} 在本机和远端都不可用，代码已从 "
                                           f"{fallback or '默认分支'} 重新检出，请先核对已有进度。")
                                resume, start = None, fallback
                            else:
                                start = resume
                                prompt += (f"\n本目录的代码副本已释放，已按上轮提交 {resume} 重新检出。" if rebuild or marker
                                           else f"\n上次执行被中断，已从提交 {resume} 续接，请检查已有进度。")
                        elif marker and await available(marker):
                            start = marker
                            prompt += f"\n本目录的代码副本曾在磁盘清理时释放，已按上次提交 {marker} 重新检出（分支 {branch}）。"
                        elif marker:   # it had no remote: its work is a bundle among the task's outputs
                            prompt += (f"\n本目录的代码副本曾在磁盘清理时释放，上次提交 {marker} 在本机和远端都取不到，代码已重新检出；"
                                       "若原任务产物里有「未推送改动-….bundle」，请先从中取回改动。")
                        # Only the explicit pin of a new order. A recovery SHA may be a private local checkpoint.
                        if (not (previous or marker or task.get("resume_commit") or task.get("published_checkpoint"))
                                and (task.get("attempt") or 1) == 1 and re.fullmatch("[0-9a-f]{40}", start or "")):
                            ctx.order_pin = start
                        if not (marker or resume):
                            ctx.pending_dest = repo_dir
                        repo_info = await asyncio.to_thread(prep.checkout, mirror, repo_url, repo_dir,
                                                            start, branch, ctx,
                                                            **({"checkout_paths": paths} if paths else {}),
                                                            **({"checkout_only": only} if only else {}),
                                                            **({"branch_only": True} if task.get("branch_repair") else {}))
                        if how := timing.checkout:   # from a spare or made anew, and what each step took
                            await emit("prep", {"stage": "工作副本", "text": "代码副本：" + how["text"], "checkout": how})
                        if marker:   # the checkout is back: an ordinary directory again
                            await asyncio.to_thread((workdir / cleanup.RESUME_FILE).unlink, missing_ok=True)
                    merge_ready = bool(task.get("merge_job"))
                    if task.get("merge_job") and task["merge_job"].get("batch"):
                        ctx.say("合并起点")
                        batch = merge_batch.Batch(task["merge_job"], mirror, repo_dir, branch,
                                                  lambda body: self.post(f"/w/tasks/{tid}/merge-checks", {**owner, **body}))
                        batched = await batch.prepare(repo_info["commit"], ctx)
                        if batched:
                            merge_main, repo_info["commit"] = batch.main, batch.base
                            prompt = batch.text + prompt.removeprefix(task["prompt"])
                        else:
                            repo_info["commit"] = batch.base
                    if task.get("merge_test"):
                        ctx.say("合并候选")
                        _, repo_info["commit"] = await asyncio.to_thread(
                            merge_batch.rebuild, mirror, repo_dir, task["merge_test"], repo_info["commit"], branch, ctx)
                    if task.get("merge_job") and not batched:
                        ctx.say("合并起点")
                        merge_main, repo_info["commit"] = await asyncio.to_thread(
                            merge_job.prepare, mirror, repo_dir, task["merge_job"], repo_info["commit"], ctx,
                            branch, not batch)
                        lone = merge_job.Lookout(mirror, merge_main, repo_info["commit"], [task["merge_job"]["commit_sha"]])
                    if task.get("merge_fix"):
                        ctx.say("最新主分支")
                        repo_info["latest_main"] = await asyncio.to_thread(
                            merge_job.offer_main, mirror, repo_dir, task["merge_fix"], repo_info["commit"], ctx)
                    if task.get("start_from"):
                        ctx.say("核对起点")
                        start_check = await asyncio.to_thread(prep.verify_start, repo_dir, task["start_from"],
                                                              repo_url, ctx)
                        repo_info["start_from"] = task["start_from"]
                except (prep.PrepError, merge_job.AlreadyIn, OSError) as e:
                    if isinstance(e, OSError):
                        error = prep.path_error(ctx.stage, e)
                        if error.code != "PREP_DISK_FULL":
                            raise
                        e = error
                    found = getattr(e, "facts", None)
                    if not found and merge_ready:
                        found = await asyncio.to_thread(merge_job.look, mirror, repo_dir, task["merge_job"])
                    if found:
                        prepping[0] = False
                        await asyncio.to_thread(evict.put_back, workdir, repo_dir)
                        log(f"task {tid}: already in {found['main']}, nothing to do")
                        await finish("succeeded", {"merge_found": found, "final_text": merge_job.ALREADY,
                                                   **({"merge_batch": batch.results} if batch else {})})
                        return
                    prepping[0] = False
                    if e.code == "PREP_DISK_FULL" and ctx.pending_fd is not None:
                        owned, ctx.pending_fd = ctx.pending_fd, None
                        await asyncio.to_thread(prep.discard_created, repo_dir, owned, recursive=True)
                    await asyncio.to_thread(evict.put_back, workdir, repo_dir)
                    log(f"task {tid} prep failed: {e.code} ({ctx.text()})")
                    await emit("prep", {"text": f"备料失败：{e}"[:500], "error": e.code, "stage": ctx.stage,
                                        "elapsed_s": int(time.monotonic() - ctx.t0)})
                    told = {"merge_batch": batch.results} if batch and batch.results else {}
                    if getattr(e, "cause", None) == "tests":
                        told["final_text"] = str(e)[:3000]
                    await finish("failed", {"merge_cause": e.cause, "merge_reason": str(e)[:600], **told}
                                 if hasattr(e, "cause") else told or None, error_code=e.code, error_msg=str(e)[:2000])
                    return
                finally:
                    ctx.pending_dest = None
                    if ctx.pending_fd is not None:
                        os.close(ctx.pending_fd)
                        ctx.pending_fd = None
                # From here on this tree may contain files retained from another turn.
                await asyncio.to_thread(evict.put_back, workdir, repo_dir)
                confirmed = repo_info["commit"]
                prep.lend_cache(repo_dir, mirror)
                prepping[0] = False
            elif not task.get("repo"):
                await asyncio.to_thread(workdir.mkdir, mode=0o700, parents=True, exist_ok=persistent or reused)
            elif await asyncio.to_thread(workdir.exists):
                if not persistent and not reused:
                    raise prep.PrepError("PREP_PATH_CONFLICT", "任务目录已被占用")
                ctx.say("本地工作树")
                timing.step("本地工作树")
                if not await linked_checkout(workdir, f"ar/{tag}"):
                    raise prep.PrepError("PREP_PATH_CONFLICT", "会话目录不是本仓库的工作树")
                worktree_repo = task["repo"]  # session worktree already exists: reuse it
                branch = f"ar/{tag}"
            elif task.get("base_ref"):
                worktree_repo = task["repo"]
                branch = f"ar/{tag}"
                resume = task.get("resume_commit")
                if not resume:
                    await rescue(None)
                else:
                    prompt += f"\n上次执行被中断，已从提交 {resume} 续接，请检查已有进度。"
                ctx.say("本地工作树")
                timing.step("本地工作树")
                # A clean removal leaves its branch behind. Never reset it on retry.
                if not persistent and (previous or resume or (task.get("attempt") or 0) > 1):
                    rc, _ = await self.git(worktree_repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
                    if rc == 0:
                        branch += f"-retry-{os.urandom(6).hex()}"
                rc, _ = await self.git(worktree_repo, "worktree", "add", "-b", branch, str(workdir),
                                       resume or task["base_ref"])
                if rc != 0:
                    worktree_repo = None
                    await emit("prep", {"stage": ctx.stage, "text": "工作树创建失败，保留已有分支和目录",
                                        "error": "WORKTREE_FAILED"})
                    await finish("failed", error_code="WORKTREE_FAILED", error_msg="本地工作树创建失败")
                    return
            else:
                await asyncio.to_thread(workdir.mkdir, mode=0o700, parents=True)
            if not managed:
                # Includes git worktree add. workdir is ours, task["repo"] is the user's source.
                await asyncio.to_thread(prep.restrict_directory, workdir)
            restored = {}
            if restore_plan and restore_plan[0] and not cloud_space.readable(self):
                raise cloud_space.CloudRestoreError("云空间已关闭")
            if not snapshot_task and cloud_space.enabled(self):
                if restore_plan is None:
                    restore_plan = await prepare_cloud()
                # Resume the same exclusive step after checkout. The gap belongs to the checkout.
                with prep._timed(ctx if restore_plan[0] else None, "云空间取回"):
                    restored = await cloud_space.restore_prepared(self, workdir, restore_plan, task=task, ctx=ctx)
                getattr(self, "_cloud_readers", {}).pop(tid, None)
                if restored.get("salvage"):
                    prompt += "\n上轮未推送的提交与改动保存在 salvage/rescue.bundle。"
                    if managed and not existing and not (task.get("checkout_only") or task.get("branch_repair")
                                                        or task.get("session_restore") or task.get("merge_job")):
                        applied = await asyncio.to_thread(cloud_space.recover_git, workdir,
                                                          apply_worktree=not task.get("start_from"))
                        prompt += "已还原未提交的改动。" if applied else "请核对 refs/cloud-space/ 下的保全提交。"
                if restored.get("restored"):
                    log(f"task {tid} cloud restore: {restored['restored']} file(s) restored, "
                        f"{restored.get('skipped', 0)} already local")
            if task.get("continued_from") and allow_local_resume:
                await asyncio.to_thread(task_preserve.continuation, self, task, workdir, restore=True)
            if restore_mode == "restore" and (clean_start or not cloud_space.enabled(self)):
                getattr(self, "_cloud_readers", {}).pop(tid, None)
                await emit("prep", {"stage": "云空间取回", "continuation_fallback": True,
                                    "text": cloud_git.continuation_notice(task)})
                prompt += cloud_git.continuation_warning(task)
            if worktree_repo and task.get("start_from"):
                start_check = await asyncio.to_thread(prep.verify_start, workdir, task["start_from"], None, ctx)
            if created_fd is not None:
                os.close(created_fd)
                created_fd = None
            directory_ready = True
            preparation = task.get("preparation") or {}
            if not trial and repo_info and preparation.get("test_env", True):   # read the dependency files while the rest of the input files arrives
                deps_early = asyncio.create_task(asyncio.to_thread(deps.look, self.work_root, task["repo"], repo_dir))
            checkout = getattr(ctx, "checkout_receipt", None)
            if checkout:
                checkout = dict(checkout, mode=mode, trusted=task.get("trusted") is True)
                if ctx.checkout_base and ctx.checkout_base == repo_info["commit"]:
                    cloud_upstream = dict(repo=task["repo"], checkout=checkout, sha=ctx.checkout_base)
            timing.step("上报工作目录")
            await emit("started", {"worker_id": self.worker_id, "adapter": name, "workdir": str(workdir), "folder_outputs": True,
                                   "run_mode": mode, "run_mode_why": why,
                                   "isolation": {"state": "on"} if trial else isolation.for_task(name, adapter.trusted, getattr(self, "capabilities", None)),
                                   "branch": branch, "resumed": bool(task.get("native_session_id")),
                                   **({"start_check": start_check} if start_check else {}),
                                   **({"repo": {"dir": prep.REPO_DIR, "commit": repo_info["commit"],
                                                "base_ref": repo_info["base_ref"],
                                                **({"checkout": checkout} if checkout else {})}} if repo_info else {})})
            await flush()

            if self.stopping:
                return
            timing.step("附件与历史")
            # input files into attachments/ (sha256 checked) before the agent starts; a fresh
            # outputs/ for files the agent wants to hand back
            isolate = task.get("wb_output_isolation") or task.get("workbench_continuation")
            if restored.get("objects") and not worktree_repo:
                # Keep prior deliverables visible without reporting them as this turn's outputs.
                def move_prior_outputs():
                    output = workdir / att.OUT_DIR
                    if output.is_dir() and not output.is_symlink():
                        archive = Path(tempfile.mkdtemp(prefix=".prior-", dir=workdir))
                        output.rename(archive / att.OUT_DIR)
                        return archive

                if archive := await asyncio.to_thread(move_prior_outputs):
                    prompt += f"\n云空间取回的上轮交付文件在 {archive.name}/outputs/，仅供参考。"
            if isolate and not worktree_repo:
                prompt += await asyncio.to_thread(isolate_workbench_outputs, self.work_root, workdir, task)
            output_baseline = None
            if "attachments" in task and (worktree_repo or not isolate):
                # A local repository's worktree keeps its outputs/ (tracked files, earlier turns): nothing is moved,
                # and only what this order adds or changes there is reported as its product.
                try:
                    output_baseline = await asyncio.to_thread(att.output_baseline, workdir)
                except att.AttachmentError as e:
                    await finish("failed", error_code=e.code, error_msg=str(e))
                    return
            history_spec = wb_history.spec_of(task)
            previous_folder = None
            current_inputs = []
            if "attachments" in task:
                if task["attachments"]:
                    prepping[0] = True
                    timing.step("下载附件")
                    if inputs_fetch.large:
                        ctx.say(INPUTS_STAGE, inputs_fetch.progress())
                    else:
                        ctx.say("下载附件", f"{len(task['attachments'])} 个")
                    try:   # with a checkout they have been on their way since it began: only the rest is waited for
                        got = await inputs_arrived(early.task if early else
                                                   att.in_download_thread(fetch_inputs, workdir, spent=inputs_spent))
                        if early:
                            timing.parallel["下载附件"] = early.seconds
                            got = await asyncio.to_thread(early.place, workdir, got)
                            await early.close()
                        timing.step("还原本地项目" if snapshot_task else "解包附件")
                        if snapshot_task:
                            ctx.say("还原本地项目")
                            snapshot_base = await asyncio.wait_for(
                                asyncio.to_thread(local_snapshot.restore, workdir), ctx.left())
                            unpacked = []
                        else:
                            ctx.say("解包附件")
                            # Only this turn's own inputs are unpacked (a failure there still fails the task).
                            unpacked = await asyncio.wait_for(
                                asyncio.to_thread(prep.unpack_archives, [g for g in got if not g.get("history")],
                                                  workdir), ctx.left())   # an earlier change
                    except asyncio.TimeoutError:
                        prepping[0] = False
                        e = ctx.timeout()
                        await emit("prep", {"text": f"备料失败：{e}", "error": e.code, "stage": ctx.stage})
                        await finish("failed", error_code=e.code, error_msg=str(e))
                        return
                    except (att.AttachmentError, prep.PrepError) as e:
                        prepping[0] = False
                        code, msg = stop[0] if stop else (e.code, str(e))   # stopped from here, not by the download
                        await finish("failed", error_code=code, error_msg=msg)
                        return
                    prepping[0] = False
                    timing.step("附件与历史")
                    await emit("attachment", {"downloaded": [g["path"] for g in got],
                                              "download_ms": {k: round(1000 * v) for k, v in inputs_spent.items()},
                                              **({"reused_bytes": inputs_fetch.reused} if inputs_fetch.reused else {}),
                                              "unpacked": [g["unpacked"] for g in unpacked]})
                    if history_missing:
                        prompt += "\n部分历史文件下载或校验失败，请提示用户重新上传。只使用下方校验清单中的文件。"
                    if got and not snapshot_task:
                        prompt += att.prompt_note(got) + prep.unpack_note(unpacked)
                    # Only kept for a workbench session's later turns; a lease without ids is left as it was.
                    current_inputs = list(zip([f for f in task["attachments"]
                                               if f.get("id") not in set(task.get("history_attachment_ids") or ())],
                                              [g for g in got if not g.get("history")]))
                if wanted := task.get("previous_outputs"):
                    try:
                        reply = await self.post(f"/w/tasks/{tid}/previous-outputs", owner)
                        reply.raise_for_status()
                        files = [a for a in reply.json()["files"] if a["id"] in wanted]
                        if len(files) != len(wanted):
                            raise ValueError
                        inputs_fetch = att.Fetch(files, self.work_root)
                        att.track(inputs_fetch)
                        folder, warnings = await inputs_arrived(att.in_download_thread(att.restore_previous, files, workdir))
                        previous_folder = folder
                        prompt += f"\n上一轮产物已校验，放在 {folder}/，其中的文件夹已还原。"
                        if warnings:
                            prompt += "以下压缩包未能解开，请核对原文件：" + "、".join(warnings)
                        await emit("attachment", {"role": "input", "previous": folder, "unpack_warnings": warnings})
                    except Exception as exc:
                        history_missing.extend(wanted)
                        prompt += "\n上一轮产物未能完整带入，请告知派单人。"
                        await emit("attachment", {"role": "input", "error": "PREVIOUS_OUTPUTS",
                                                  "detail": type(exc).__name__})
                if history_spec:
                    prompt += await self.workbench_history(task, owner, workdir, history_spec, ctx, emit,
                                                           history_missing, bool(worktree_repo))
                    kept_short = []
                    for f, g in current_inputs:   # verified this turn: kept for the session's later turns
                        if not (f.get("sha256") and isinstance(f.get("size"), int)):
                            continue
                        await asyncio.to_thread(wb_history.remember, self.work_root, history_spec["scope"],
                                                workdir / g["path"], f["size"], f["sha256"], kept_short)
                    if kept_short:
                        log(f"task {tid}: history cache copy skipped for {len(kept_short)} file(s), low disk space")
                prompt += local_snapshot.NOTE if snapshot_task else att.OUTPUT_NOTE
                if output_baseline:
                    prompt += "\noutputs/ 里原有的文件不会随本单上报，只有本单新增或改动的文件会上传。"
            if project:     # the user's own project in repo/ (docs/ide-workspace.md)
                prepping[0] = True
                timing.step("还原本地项目")
                ctx.say("下载本地项目")
                try:
                    inputs_fetch = att.Fetch(project.files, self.work_root, fresh_url)
                    att.track(inputs_fetch)
                    await inputs_arrived(att.in_download_thread(project.download))
                    await asyncio.to_thread(project.prepare, ctx)
                except (att.AttachmentError, prep.PrepError, OSError) as e:
                    e = prep.path_error(ctx.stage, e) if isinstance(e, OSError) else e
                    prepping[0] = False
                    code, msg = stop[0] if stop else (e.code, str(e))
                    if not stop:
                        await emit("prep", {"text": f"备料失败：{msg}", "error": code, "stage": ctx.stage})
                    await finish("failed", error_code=code, error_msg=msg)
                    return
                prepping[0] = False
                prompt += project.note()
            # leave the lease, adapter permissions and managed push path alone.
            # Only examine the original order, never instructions appended for attachments.
            if (not snapshot_task and not project and preparation.get("checkout", True) and mode == trust.INTERNAL
                    and not (task.get("repo") or stop or cancel.is_set() or self.stopping)):
                try:
                    line = sparse_prep.match(task, sub, self.repos(), getattr(self, "capabilities", None))
                    if line:
                        prepping[0] = True
                        timing.step("稀疏备料")
                        prepared = await asyncio.to_thread(sparse_prep.prepare, self.work_root, workdir, line, ctx)
                        prompt = sparse_prep.split_prefix(task)[0] + prepared + prompt[len(task["prompt"]):]
                        coding = True   # it works on this checkout
                except Exception as exc:
                    log(f"task {tid} sparse preparation skipped ({type(exc).__name__})")
                finally:
                    prepping[0] = False
            if not snapshot_task and not task.get("repo") and work_snapshot.FEATURE in task:
                transfer = work_snapshot.Transfer(self, task, owner, workdir, private_values, log,
                                                  restored=bool(restored.get("objects")))
                if task.get("resume_local") and reused:
                    transfer.previous = None
                elif task[work_snapshot.FEATURE]:
                    timing.step("还原进度包")
                prompt = await transfer.resume(previous_folder) + prompt
            push_branch = None
            project_deps_lang = task.get("project_deps_lang") if coding else None
            if repo_info:
                push_branch = branch if want in (True, "true", "1", 1) else (str(want).strip() if want else None)
                if only:
                    repo_info["checkout_only"] = only
                prompt += prep.repo_note(repo_info, push_branch, project_deps=bool(project_deps_lang))
            if coding:
                prompt += order_limits.NOTE
            if stop:
                await report_prepare_stop()
                return
            if cancel.is_set() or self.stopping:
                return
            # 2026-12-17: every process the agent starts carries the task id (resource guard), and render frames
            # have one place, inside the task directory (a sandboxed agent may write there), removed at the end
            timing.step("运行环境探测")
            guard_env = {resguard.TASK_ENV: tid, resguard.SCOPE_ENV: scope}
            if managed or getattr(self, "capabilities", None):
                guard_env.update(await asyncio.to_thread(runtime.task_env))
            timing.step("临时目录")
            try:
                rdir = await asyncio.to_thread(resguard.make_render_dir, workdir)
                if worktree_repo:
                    await asyncio.to_thread(resguard.exclude_from_git, workdir)
                guard_env[resguard.RENDER_ENV] = str(rdir)
                guard_env.update(await asyncio.to_thread(resguard.task_tmp_env, rdir, tid,
                                                         self.work_root / ".state"))
                prompt += resguard.render_note(rdir)
                if task.get("progress_proof") and hasattr(os, "mkfifo"):
                    try:
                        channel = progress_notes.Channel(rdir, self.post, tid, owner, task["progress_proof"])
                    except OSError:
                        pass
                    else:
                        guard_env.update(channel.env)
                        helpers.append(asyncio.create_task(channel.poll()))
            except OSError as e:
                log(f"task {tid}: render dir not made ({type(e).__name__})")
                if "TMPDIR" not in guard_env:   # never the system /tmp itself; removed at the end
                    try:
                        guard_env.update(resguard.tmp_env(await asyncio.to_thread(
                            tmp_expire.fallback, tid, self.work_root / ".state", workdir)))
                    except OSError:
                        pass
            # Keep launchers with the task so they disappear at teardown. A short TMPDIR
            # for Unix sockets can live outside the task until a later guard sweep.
            launcher_dir = guard_env.get(resguard.RENDER_ENV) or guard_env.get("TMPDIR")
            if deps_early is not None:
                timing.step("测试环境")
                try:
                    deps_info, deps_request = await asyncio.to_thread(
                        deps.prepare, self.work_root, task["repo"], repo_dir, launcher_dir, ctx.limit_s,
                        seen=await deps_early)
                except Exception as exc:  # optional, even when there is no usable scratch space
                    deps_info = {"ok": False, "detail": scrub(deps.error_detail(exc), private_values()),
                                 "files": [], "failed": []}
                if deps_info:
                    adapter.extra_env = deps.task_env(deps_info)
                    adapter.test_bin = deps_info.get("bin", "")
                    await report_deps(deps_info)
                if deps_request:
                    helpers.append(asyncio.create_task(on_demand()))
            # A Node-only checkout has no shared Python environment.
            prompt += deps.note(deps_info, project_lang=project_deps_lang)
            if merging:
                prompt += merge_job.INSTALL_NOTE + merge_job.main_note(repo_info.get("latest_main"))
            launch_env = runtime.apply_path_prepend({**(order_limits.env() if coding else {}),
                                                     **(getattr(adapter, "extra_env", None) or {}), **guard_env})
            launch_env.update(await asyncio.to_thread(      # no command of the task waits for a person's answer
                unattended.env, launcher_dir, launch_env.get("PATH")))
            if name == "gemini":
                timing.step("执行器探测")
                failure = await gemini.preflight(self, task, probes.probe)
                if cancel.is_set() or self.stopping:
                    return
                if stop:
                    await finish("failed", error_code=stop[0][0], error_msg=stop[0][1])
                    return
                if failure:
                    await finish("failed", **failure)
                    return
            timing.step("启动前校验")
            first_limit = None
            resume_id = task.get("native_session_id")
            if signals is not None and not signals.ready:   # baseline before the executor starts
                try:
                    start_head = await asyncio.to_thread(prep.head, repo_dir) if repo_info else None
                    await asyncio.to_thread(signals.prime, start_head)
                except Exception as e:
                    log(f"task {tid} stall baseline skipped ({type(e).__name__})")

            authorize = push_authorization(loop, self.post, tid, owner,
                                           lambda: cancel.is_set() or self.stopping)
            push_options["authorize"] = authorize
            push_options["round"] = owner.get("attempt")
            append_v2 = task.get(task_append.FEATURE_V2) is True
            if ((append_v2 or task.get(task_append.FEATURE) is True) and name in ("codex", "claude_code", "gemini")
                    and all(owner.get(k) is not None for k in ("worker_id", "attempt", "leased_at"))):
                inbox = task_append.Inbox(self.post, tid, owner, interrupted, workdir if append_v2 else None,
                                          getattr(self, "append_watch", None))

            merge_round = 1

            def already_in():
                """Set once everything this merge order brings is in main by another way: its turn need not go on."""
                watched = batch.lookout if batched else lone
                return watched.all_in if watched and watched.on else None

            async def merge_stage(stage, number=None):
                """What the person who asked sees meanwhile. Never a reason to stop: an older server refuses it."""
                nonlocal merge_round
                merge_round = number or merge_round
                try:
                    await self.post(f"/w/tasks/{tid}/merge-grant",
                                    {**owner, "action": "stage", "sha": "", "stage": stage, "round": merge_round})
                except Exception as exc:
                    log(f"task {tid} merge stage not reported ({type(exc).__name__})")

            async def merge_watch():
                told = 0
                while True:
                    await asyncio.sleep(merge_job.WATCH_S)
                    if batched:
                        await batch.monitor()
                    elif lone:
                        await lone.watch()
                    if not batched and told != merge_round and await asyncio.to_thread(merge_job.conflicted, repo_dir):
                        told = merge_round
                        await merge_stage("conflict")

            if task.get("merge_job"):
                helpers.append(asyncio.create_task(merge_watch()))

            async def run_turn(text, session, *, addition=False, output_tag=None, until=None):
                nonlocal codex_request, request_pending, draft, dispatch_token, controller_packet
                if generation and publisher and publisher.enabled and isinstance(adapter, CliAdapter):
                    draft = draft or publisher.start(tid, generation["executor_lease"], private_values)
                    draft.reset()
                    draft.addition = output_tag
                    # A legacy server broadcasts live frames to every project viewer.
                    if not addition or (not snapshot_task and (output_tag or not inbox)):
                        adapter.draft = draft
                adapter.extra_env = Worker.executor_env(self, task, launch_env)
                if getattr(adapter, "merge_order", False):
                    adapter.extra_env.update(merge_job.executor_env(launch_env.get(resguard.RENDER_ENV)))
                if trial:
                    # Set on every launch, including appended turns and replacement adapters.
                    adapter.trial_scope = (task, self.url)
                    adapter.trusted = False
                elif task.get(model_gateway.FEATURE):
                    # After an API failure the session already belongs to this CLI home.
                    imported = await asyncio.to_thread(model_gateway.configure, adapter, task, self.url,
                                                       self.work_root, None if retries.history else session)
                    if not retries.history:
                        session = imported
                elif (not retries.history and task.get(model_gateway.RETURN)
                      and session and session == task.get("native_session_id")):
                    try:
                        session = await asyncio.to_thread(model_gateway.take_back, adapter, task, self.work_root, session)
                    except OSError as e:
                        log(f"task {tid} conversation not brought back ({type(e).__name__})")
                        session = None
                if addition and channel:
                    for key in channel.env:
                        adapter.extra_env.pop(key, None)
                if codex_diagnostics:
                    adapter.completion_diagnostics = codex_diagnostics
                if tracker is not None and isinstance(adapter, CliAdapter):
                    adapter.before_group_exit = lambda: asyncio.to_thread(tracker.sample, tid)
                    adapter.on_group_exit = lambda pgid: asyncio.to_thread(tracker.end_turn, tid, pgid)
                timing.step("启动执行器")
                adapter.low_priority = coding
                if name == "codex":
                    adapter.codex_local_api = (task.get("codex_local_api") is True
                                               or bool(trial and task.get(model_gateway.FEATURE)))
                    adapter.requires_commands = task.get("requires_commands") is True and not addition
                await asyncio.to_thread(cli_policy.prepare, adapter, str(workdir))
                if task.get(dispatch_tools.FEATURE):
                    if not dispatch_token:
                        response = await self.post(f"/w/tasks/{tid}/dispatch-token",
                                                   {**owner, "lease": task[dispatch_tools.FEATURE]})
                        response.raise_for_status()
                        dispatch_token = response.json()["token"]
                        if not dispatch_tools.TOKEN.fullmatch(dispatch_token):
                            raise ValueError("Invalid dispatch grant")
                        if task.get(dispatch_tools.CONTROLLER):
                            controller_packet = response.json()["controller"]
                    if controller_packet:
                        adapter.controller_only = True
                        adapter.trusted = False
                        text = controller.prompt(text, controller_packet, name == "gemini")
                    if name != "gemini":
                        adapter.dispatch_url = (trial_sandbox.DISPATCH if trial else self.url.rstrip("/") + "/mcp")
                        adapter.dispatch_token = dispatch_token
                if not timing_sent and (lease := (task.get("merge_job") or {}).get(merge_job.START)):
                    await merge_job.confirm_start(self.post, tid, owner, lease)
                    if interrupted():
                        raise merge_job.LeaseLost
                # Preparation and later turns may be far apart. Recheck after any logout during that gap.
                if (not task.get(model_gateway.FEATURE) and machine_info.is_cloud_host(getattr(self, "host", None))
                        and not await asyncio.to_thread(probes.cloud_login, name)):
                    raise probes.CloudLoginRequired(name)
                await self.launch(adapter, text, str(workdir), session, cancel, stopped)
                await report_timing(True)
                if inbox and not addition and not inbox.receiver:
                    inbox.receiver = asyncio.create_task(inbox.receive())
                if delivery and not addition:
                    codex_request = codex_reporting.launch_fields(getattr(adapter, "command_selection", None))
                    request_pending = bool(codex_request)
                await asyncio.to_thread(self.record, tid, adapter, workdir, worktree_repo, persistent)
                if self.stopping:  # stop came in while starting: shutdown() may have missed this process
                    await adapter.cancel()
                waiter = asyncio.create_task(adapter.result())
                canceller = asyncio.create_task(cancel.wait())
                stopper = asyncio.create_task(stopped.wait())
                watching = [waiter, canceller, stopper]
                if until:  # only a speculative local repeat of a slow merge check
                    watching.append(until)
                merged = None
                if event := already_in():
                    merged = asyncio.create_task(event.wait())
                    watching.append(merged)
                await asyncio.wait(watching, return_when=asyncio.FIRST_COMPLETED)
                hung = bool(stop) and not waiter.done()   # a result that came just in time is still a result
                if cancel.is_set() or hung or not waiter.done() and any(x and x.done() for x in (until, merged)):
                    await adapter.cancel()
                if merged:
                    merged.cancel()
                canceller.cancel()
                stopper.cancel()
                return await waiter, hung

            if "session_restore" in task:
                if not await session_slim.confirm_restore(self, task, owner, repo_dir, branch, mirror, repo_url,
                                                          ctx.checkout_receipt):
                    await finish("failed", error_code="BAD_CHECKPOINT", error_msg="会话恢复或当前租约未确认")
                    return
                if cancel.is_set() or self.stopping:
                    return
            push_start = repo_info["commit"] if repo_info else None
            own_target = want in (True, "true", "1", 1)   # the generated branch, not a named delivery target
            pushed_to = {}   # where the periodic push went: another name once the history was rewritten

            def publish_own(repo, url, name, start, **options):
                return prep.push_generated(repo, url, name, start, pushed_to.get("branch"), own=tid in name, **options)

            if push_branch:
                retry_head = (not task.get("wb_previous") and not task.get("dirty_only")
                              and task.get("resume_commit") == repo_info["commit"])
                if retry_head:
                    push_start = None
                # Even for an explicit delivery target, partial work goes only to our generated ar/ ref.
                if branch not in (task.get("protected_branches") or []):
                    backup = asyncio.create_task(periodic_push(repo_dir, repo_url, branch, push_start,
                                                               backup_done, interrupted, tid=tid, emit=emit,
                                                               target=pushed_to, own=tid in branch, authorize=authorize,
                                                               round_no=owner.get("attempt")))
            if transfer:
                await asyncio.to_thread(transfer.protect)
                transfer.start()
            while True:
                res, hung = await run_turn(prompt, resume_id)
                if (event := already_in()) and event.is_set() and not hung and not interrupted():
                    # The worker ended this turn. That is no failure of the executor, and its tests count for nothing.
                    res = {k: v for k, v in res.items() if k in ("native_session_id", "num_turns", "duration_ms")}
                    res |= {"ok": True, "final_text": merge_job.ALREADY}
                    break
                diagnostic = getattr(adapter, "diagnostic", "")
                lost = resume_id and lost_workbench_session(task, res, diagnostic, resume_id if retries.history else None)
                again = None if hung else await retries.next_turn(adapter, res, prompt, resume_id, lost, emit, interrupted)
                if retries.interrupted:
                    hung = bool(stop)
                    break
                if first_limit and not again:
                    if res.get("model_limited"):
                        res["fallback_limited"] = res["model_limited"]
                    res["model_limited"] = first_limit
                    break
                if cancel.is_set() or stop or self.stopping:
                    break
                refused_default = (claude_default and not default_refusal and not lost
                                   and task_model.claude_default_refusal(res, diagnostic))
                if not res.get("ok") and content_block.detect(res, name, error_msg=diagnostic):
                    break   # a content-policy block is never retried or swapped for another model
                spare = None if task.get(model_gateway.FEATURE) else cli_policy.backup(
                    task, getattr(adapter, "requested_model", None))
                policy = getattr(adapter, "model_policy", None)
                if (policy and claude_default and default_refusal and not lost
                        and task_model.claude_default_refusal(res, diagnostic)):
                    refused_text = task_model.refused(res, diagnostic) or "备用型号不可用"
                    break
                if again:
                    prompt, resume_id = again
                elif lost:
                    resume_id = None
                    brief = task.get("resume_brief")
                    if isinstance(brief, str) and brief.strip() and not task.get("workbench_continuation"):
                        prompt = brief + "\n\n【本次要求】\n" + prompt   # a new session, told what went before
                elif refused_default:
                    default_refusal = refused_default
                    request_pending = True
                    await flush()  # share the cooldown before a potentially long run on another model
                    if interrupted():
                        break
                    if policy and not spare:
                        refused_text = task_model.refused(res, diagnostic) or "默认型号不可用"
                        break
                elif spare and name != "claude_code" and not res.get("ok") and task_model.refused(res, diagnostic):
                    refused_default = "unavailable"   # Codex / Gemini: the same single step to the backup
                elif name == "gemini" or codex_selected or task_selected or task.get(model_gateway.FEATURE):
                    break   # never substitute another model for a Codex selection or a task's own model
                else:
                    first_limit = res.get("model_limited")
                    if not first_limit:
                        break
                    choices = (probes.candidates(first_limit, [spare] if spare else []) if policy
                               else probes.candidates(first_limit))
                    if not choices:
                        break
                # Same lease and sandbox. Only a missing session drops the resume ID.
                retry = ADAPTERS[name](emit)
                # This lease already got a response, even if the next CLI is slow.
                retry.output_seen = getattr(adapter, "output_seen", False)
                retry.native_ids.update(adapter.native_ids)
                retry.test_bin = getattr(adapter, "test_bin", "")
                retry.trusted = adapter.trusted
                retry.merge_order = merging
                retry.inbox_read_only = bool(task.get("inbox_read_only"))
                retry.dev_domains = getattr(adapter, "dev_domains", None)
                retry.model_policy = policy
                if name == "codex" and hasattr(adapter, "requested_effort"):
                    retry.requested_effort = adapter.requested_effort
                if lost or again:
                    retry.requested_model = getattr(adapter, "requested_model", None)
                elif refused_default:   # an older server's lease names no backup: once without --model
                    retry.requested_model = spare
                else:
                    retry.requested_model = self.claude_fallback if self.claude_fallback in choices else choices[0]
                self.live_adapters[tid] = adapter = retry
            retries.finish(res)
            if controller_packet and name == "gemini" and res.get("ok") and not hung and not interrupted():
                res["final_text"] = await controller.apply_gemini(
                    self.post, dispatch_token, controller_packet, res.get("final_text") or "", interrupted)
            evidence = getattr(adapter, "evidence", None)
            missing_commands = res.get("ok") and command_tools.reported(
                task, res, command_seen=bool(evidence.calls) if hasattr(evidence, "calls") else None)
            if missing_commands:
                res["ok"] = False
            if inbox:
                primary = adapter
                if name == "claude_code":
                    inbox.claude_report = claude_reporting.report(getattr(primary, "final", None))
                session = res.get("native_session_id")
                usable = (res.get("ok") is True and not hung and res.get("exit_code", 0) == 0
                          and isinstance(session, str) and (not resume_id or resume_id == session)
                          and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,255}", session))

                async def resume_addition(text, key, number):
                    nonlocal adapter, hung, usable

                    tag = inbox.output_tag

                    async def private_emit(kind, payload):
                        progress[0] = time.monotonic()
                        if kind == "stdout" and (event := task_append.output(
                                name, payload, number, tag, local=snapshot_task,
                                root=repo_dir if managed else workdir, private=private_values())):
                            await emit(kind, event, addition=tag)

                    if not usable or interrupted():
                        return None if append_v2 else task_append.failed(task_append.UNAVAILABLE)
                    follow = ADAPTERS[name](private_emit)
                    follow.output_seen = True  # an addition requires a successful original turn
                    follow.native_ids.update(adapter.native_ids)
                    for field in ("trusted", "merge_order", "inbox_read_only", "dev_domains", "test_bin", "requested_model", "requested_effort",
                                  "model_policy"):
                        if hasattr(primary, field):
                            setattr(follow, field, getattr(primary, field))
                    self.live_adapters[tid] = adapter = follow
                    turn, hung = await run_turn(text, session, addition=True, output_tag=tag)
                    if name == "claude_code":
                        inbox.claude_report = task_append.add_report(
                            inbox.claude_report, claude_reporting.report(getattr(follow, "final", None)))
                    if append_v2 and (interrupted() or hung or turn.get("exit_code") in (-15, -9, 137, 143)):
                        return None
                    if turn.get("native_session_id") != session:
                        usable = False
                        return task_append.failed("无法确认原会话，已停止续轮")
                    task_append.accumulate(res, turn)
                    if (turn.get("ok") is not True or turn.get("exit_code", 0) != 0
                            or turn.get("error") or turn.get("selection_error") or hung):
                        return task_append.failed("追加执行失败，未确认完成")
                    result = task_append.answer(key, turn.get("final_text"))
                    result = scrub(result, private_values())
                    if tag:
                        result["reply"] = task_append.redact_text(result["reply"])
                        result["reason"] = task_append.redact_text(result["reason"])
                        if result["reply"] and not snapshot_task:
                            item = dict(type="agent_message", text=result["reply"])
                            await emit("stdout", dict(type="item.completed", item=item), addition=tag)
                    return result

                await inbox.drain(resume_addition if usable else None)
                if adapter is not primary and agent_pid() is not None:
                    # A launch/transport exception may precede process exit.
                    # Leave the tracked workspace intact and never race delivery.
                    preserve = True
                    original = {k: v for k, v in res.items() if k not in ("native_session_id", "ok")}
                    await finish("failed", original, error_code="WORKER_ERROR",
                                 error_msg="未确认追加进程退出，已保留工作区", native=session)
                    return
            await close_dispatch()
            if not hung and not cancel.is_set() and not task.get("merge_job"):   # a merge order may start another turn
                closing.begin(res.get("final_text"))
                if push_branch and res.get("ok"):
                    closing.push()
            if channel and not (cancel.is_set() or hung or self.stopping):
                await channel.drain()
            if backup:
                backup_done.set()
                await backup  # join a running Git command before the final push
            if history_missing:
                res["history_unavailable"] = True
            native = res.pop("native_session_id", None)
            if not task.get("merge_job"):   # a merge order: once its last merge is done
                await collect_usage(native)
            ok = res.pop("ok")
            if transfer:
                await transfer.close()
                if not ok and not interrupted() and (
                        executor_limits.limit_info(res, getattr(adapter, "diagnostic", ""))
                        or executor_limits.model_only(res) or executor_limits.provider_fault(res)
                        or (content_block.detect(res, name, error_msg=getattr(adapter, "diagnostic", ""))
                            and content_block.activity(res, getattr(adapter, "had_activity", False)))
                        or task.get(model_gateway.FEATURE)):
                    await transfer.save()
            if repo_info:
                res |= {"branch": branch, "commit_sha": await asyncio.to_thread(prep.head, repo_dir),
                        "base_commit": repo_info["commit"]}
                if task.get("require_changes"):
                    res["code_changed"] = await asyncio.to_thread(
                        prep.code_changed, repo_dir, repo_info["commit"], res["commit_sha"],
                        task.get("inherited_commits", []))
                if push_branch and res["commit_sha"] != repo_info["commit"]:
                    res["paper_only"] = await asyncio.to_thread(
                        prep.paper_only, repo_dir, repo_info["commit"], res["commit_sha"])
                if deps_info:
                    fields = ("ok", "built", "files", "failed", "detail", "python", "seconds", "pending")
                    res["test_env"] = {k: deps_info[k] for k in fields if k in deps_info}
                if batch:
                    res["merge_batch"] = batch.results
                if task.get("merge_test") and ok and not interrupted():
                    res["merge_part"] = await asyncio.to_thread(
                        merge_batch.share, workdir, repo_dir, task["merge_test"], adapter.evidence)
                if task.get("merge_job") and ok and not interrupted():
                    granted, existing = None, []

                    async def grant(action, sha, **more):
                        response = await self.post(f"/w/tasks/{tid}/merge-grant",
                                                   {**owner, "action": action, "sha": sha, **more})
                        if response.status_code == 409:
                            merge_job.refused("发布授权已失效" if action == "release" else "合并授权已失效", "grant")
                        response.raise_for_status()
                        return response.json()

                    async def merge_and_push():
                        """This round's merge onto main. MainMoved: main went on, nothing was pushed."""
                        nonlocal granted, existing
                        sha = res["commit_sha"]
                        if facts := (await lone.look()).get(task["merge_job"]["commit_sha"]):
                            raise merge_job.AlreadyIn(facts)
                        if lone.all_in.is_set():
                            raise merge_job.MainMoved       # it was in main, then main was rewritten without it
                        if fresh := merge_job.new_failures(res.get("final_text")):
                            merge_job.refused(f"合并后新增失败 {len(fresh)} 条：{merge_job.named(fresh)}", "tests")
                        if (res.get("final_text") or "").rstrip().split("\n")[-1] != "MERGE_READY":
                            merge_job.refused("未确认可以合并", None)
                        evidence = getattr(adapter, "evidence", None)
                        existing = merge_job.tested(res, evidence and evidence.failures(), push_start,
                                                    evidence.passing() if evidence else 0,
                                                    evidence.cut() if evidence else ())
                        if existing:
                            await asyncio.to_thread(merge_job.verify_baseline, workdir, push_start)
                        sha = res["commit_sha"] = await asyncio.to_thread(
                            merge_job.worded, repo_dir, task["merge_job"], push_start, sha)
                        await asyncio.to_thread(merge_job.verify, mirror, repo_dir, task["merge_job"],
                                                push_start, merge_main, sha)
                        # A later round replaces the grant of the one whose push main's move prevented.
                        if not (await grant("push", sha, **({"replaces": granted} if granted else {}))).get("ok") or interrupted():
                            merge_job.refused("合并授权已失效", "grant")
                        granted = sha
                        lone.stop()
                        proof = await asyncio.to_thread(
                            prep.push, repo_dir, repo_url, merge_main, push_start,
                            allow_protected_push=True, checkpoint_sha=sha, authorize=authorize)
                        if not proof.get("pushed") and await asyncio.to_thread(
                                merge_job.after_failed_push, mirror, merge_main, push_start, sha):
                            proof = {"pushed": True, "branch": merge_main, "commit_sha": sha}
                        return proof

                    async def merge_again(number):
                        """The newest main, a new merge and new tests. The last round's evidence counts for nothing."""
                        nonlocal merge_main, push_start, lone
                        previous = res["commit_sha"]
                        await merge_stage("merging", number)
                        merge_main, push_start = await asyncio.to_thread(
                            merge_job.prepare, mirror, repo_dir, task["merge_job"], push_start, None, branch)
                        repo_info["commit"] = push_start
                        lone = merge_job.Lookout(mirror, merge_main, push_start, [task["merge_job"]["commit_sha"]])
                        return await follow_turn(task["prompt"] + merge_job.INSTALL_NOTE + merge_job.again_note(
                            number, merge_main, push_start, task["merge_job"]["commit_sha"], previous))

                    async def follow_turn(text, until=None):
                        """Another turn of this order in the same session. False: it failed or was interrupted."""
                        nonlocal adapter, hung, ok
                        follow = ADAPTERS[name](emit)
                        follow.output_seen = True
                        follow.native_ids.update(adapter.native_ids)
                        for field in ("trusted", "merge_order", "dev_domains", "test_bin", "requested_model",
                                      "requested_effort", "model_policy"):
                            if hasattr(adapter, field):
                                setattr(follow, field, getattr(adapter, field))
                        self.live_adapters[tid] = adapter = follow
                        turn, hung = await run_turn(text, native, addition=True, until=until)
                        if until and until.done():
                            return False  # keep the leader's receipt, here() takes the original check's verdict
                        if (event := already_in()) and event.is_set() and not hung and not interrupted():
                            return not batched      # ended here: merge_and_push() or here() looks at main again
                        if inbox and name == "claude_code":
                            inbox.claude_report = task_append.add_report(
                                inbox.claude_report, claude_reporting.report(getattr(follow, "final", None)))
                        turn.pop("native_session_id", None)
                        ok = bool(turn.pop("ok", False))
                        for key in ("num_turns", "duration_ms"):
                            if type(turn.get(key)) is int and type(res.get(key)) is int:
                                turn[key] += res[key]
                        for key in ("final_text", "test_evidence"):
                            res.pop(key, None)
                        res.update(turn, base_commit=push_start,
                                   commit_sha=await asyncio.to_thread(prep.head, repo_dir))
                        return ok and not hung and not interrupted()

                    async def batch_turn(text, until=None):
                        note = merge_job.INSTALL_NOTE + (deps.note(deps_info) if deps_info else "")
                        return adapter.evidence if await follow_turn(text + note, until) else None

                    async def batch_push(target, base, sha):
                        return await asyncio.to_thread(prep.push, repo_dir, repo_url, target, base,
                                                       allow_protected_push=True, checkpoint_sha=sha, authorize=authorize)

                    def batch_tick():       # it waits for tests on other slots, that is no standstill
                        progress[0] = time.monotonic()

                    try:
                        number, proof = 1, None
                        if batched:
                            proof = await batch.land(adapter.evidence, SimpleNamespace(
                                turn=batch_turn, push=batch_push, tick=batch_tick, grant=grant, stage=merge_stage,
                                interrupted=interrupted, said=lambda: (res.get("final_text") or "")[:3000]))
                            number, merge_main, push_start = batch.rounds, batch.main, batch.base
                            repo_info["commit"] = push_start
                            res.update(base_commit=push_start)
                            if proof:
                                res.update(commit_sha=batch.tip, test_evidence=batch.facts["evidence"])
                                existing = batch.facts["existing"]
                                if batch.env:
                                    res["merge_env"] = batch.env
                        while proof is None and not batched:
                            try:
                                proof = await merge_and_push()
                            except merge_job.MainMoved:
                                if number > merge_job.MAX_REDO:
                                    merge_job.refused(f"主分支更新太频繁，连续 {number} 次都在推送前又变了", "busy")
                                number += 1
                                if not await merge_again(number):
                                    break    # the executor's own failure or an interruption: reported as such below
                        await collect_usage(native)
                        if proof:
                            sha = res["commit_sha"]
                            res["merge_push"] = proof
                            if number > 1:
                                res["merge_rounds"] = number
                            confirmed = sha
                            if existing:
                                res["merge_baseline"] = {"version": 1, "base": push_start, "existing": existing, "new": 0}
                            if task["merge_job"]["release"] and not interrupted():
                                release = await grant("release", sha, **({"jobs": batch.commits} if batched else {}))
                                primary = adapter
                                self.live_adapters[tid] = adapter = ADAPTERS[name](emit)
                                adapter.trusted = mode == "internal"
                                adapter.dev_domains = primary.dev_domains
                                check, _ = await run_turn(merge_job.release_prompt(release["steps"], sha), None, addition=True)
                                if merge_job.verified(check, sha):
                                    res["verified_release"] = sha
                                else:
                                    res["release_error"] = (check.get("final_text") or "未核实线上版本")[:600]
                        own = batched and batch.result(tid)
                        if own and own["state"] == "found" and not proof:
                            res.update(merge_found=own["found"], final_text=merge_job.ALREADY)
                        elif own and own["state"] == "returned":     # the others went out, this one did not
                            res.update(merge_error=own["reason"], merge_reason=own["reason"], merge_cause=own["cause"],
                                       merge_errors=own.get("errors") or [])
                            if own["reason"].startswith(merge_tests.undefined("")):
                                res["final_text"] = own["text"]
                    except merge_batch.Interrupted:
                        pass
                    except merge_job.AlreadyIn as found:      # merged by hand while this order was working
                        res.update(merge_found=found.facts, final_text=merge_job.ALREADY)
                    except Exception as exc:
                        reason = str(exc) if isinstance(exc, prep.PrepError) else "合并或发布授权、执行失败"
                        res["merge_error"] = reason + " · " + (res.get("final_text") or "")[:500]
                        res["merge_reason"] = reason[:600]
                        res["merge_cause"] = getattr(exc, "cause", "other")
                        if res["merge_cause"] == "tests":
                            res["merge_errors"] = merge_job.errors(getattr(adapter, "evidence", None))
                if (merging and not batched and not task.get("merge_test") and not interrupted() and not res.get("merge_push") and not res.get("merge_found")
                        and (res.get("merge_error") or not ok)):
                    found = await asyncio.to_thread(merge_job.look, mirror, repo_dir,
                                                    task.get("merge_job") or task["merge_fix"])
                    if found:
                        res["merge_found"] = found
                        for key in ("merge_error", "merge_reason", "merge_cause", "merge_errors"):
                            res.pop(key, None)
                async def publish_final():
                    """Push this round's commits. Success or failure: local commits always go up; a round that
                    lost its lease publishes to its own round branch."""
                    nonlocal confirmed, preserve
                    if not push_branch:
                        return None
                    closing.push()
                    try:
                        res["push"] = await asyncio.to_thread(publish_own if own_target else prep.push, repo_dir,
                                                              repo_url, push_branch, push_start, **push_options)
                    except Exception as exc:
                        log(f"task {tid} push failed: {type(exc).__name__}")
                        res["push"] = {"pushed": False, "branch": push_branch, "error": "PUSH_FAILED"}
                    proof = res["push"]
                    if proof.get("lease_lost"):
                        preserve = True
                        return proof
                    if proof.get("error") == "PUSH_PROTECTED":
                        preserve = True
                        return proof
                    if proof.get("pushed"):
                        confirmed = proof["commit_sha"]
                        # Only the worker's final push can extend the checkout receipt.
                        # 'confirmed' alone can also name a private retry checkpoint.
                        if (cloud_upstream and proof["pushed"] is True and confirmed == res["commit_sha"]
                                and proof.get("branch") and not any(proof.get(k) for k in (
                                    "skipped", "error", "checkpoint", "round"))):
                            cloud_upstream["pushed"] = confirmed
                        if own_target:   # the result names the branch the commits are really on
                            res["branch"] = proof["branch"]
                        preserve = False
                    await emit("push", proof)
                    if not proof.get("pushed") and res.get("commit_sha") and res["commit_sha"] != push_start:
                        preserve = True
                        error = proof.get("error")
                        if error == "PUSH_CREDENTIAL":
                            res["push_backup"] = {"status": "blocked"}
                        elif error:
                            res["push_backup"] = await upload_commit_bundle(
                                repo_dir, branch, push_start, res["commit_sha"], task, owner, post_output, emit,
                                repo_url, progress_of, storage_gate.of(self))
                            if res["push_backup"]["status"] == "uploaded":
                                res["outputs"] = [res["push_backup"]["name"]]
                    return proof

                if push_branch and ok and (not cancel.is_set() or (not hung and task.get("completion_key"))):
                    # The worker pushes, never the agent. A round whose lease was lost still publishes its
                    # commits to its round branch when completion replay will report the result.
                    proof = await publish_final()
                    if proof and proof.get("error") == "PUSH_PROTECTED":
                        await finish("failed", res, error_code="PUSH_PROTECTED", error_msg=push_policy.MESSAGE, native=native)
                        return
            elif worktree_repo:
                _, sha = await self.git(str(workdir), "rev-parse", "HEAD")
                res |= {"branch": branch, "commit_sha": sha.strip()}
            else:
                res |= {"branch": None, "commit_sha": None}
            await return_project()
            if cancel.is_set() and not (ok and not hung and task.get("completion_key")):
                log(f"task {tid} cancelled")
                # The lease was lost mid-run: keep the commits on the round branch.
                if repo_info:
                    try:
                        await publish_final()
                    except Exception as exc:
                        log(f"task {tid} late push failed: {type(exc).__name__}")
                return
            if hung:   # explicit interruption
                log(f"task {tid} stopped: {stop[0][0]} ({stop[0][1]})")
                stopped_ev = {"reason": stop[0][0], "detail": stop[0][1], "ran_s": int(time.monotonic() - t0),
                              "idle_s": int(time.monotonic() - progress[0])}
                await emit("stopped", stopped_ev)
                if repo_info and not res.get("push"):
                    await publish_final()
                await finish("failed", res, error_code=stop[0][0], error_msg=stop[0][1], native=native)
                return
            if not ok and res.get("exit_code") in (143, 137, -15, -9):
                sha = res.get("commit_sha")
                if managed and not persistent and sha and sha != confirmed:
                    preserve = True
                    try:
                        if await asyncio.to_thread(prep.checkpoint, mirror, repo_dir, tid, sha):
                            confirmed, preserve = sha, False
                    except Exception as exc:
                        log(f"task {tid} checkpoint failed: {type(exc).__name__}")
                if repo_info and not res.get("push"):
                    await publish_final()
                await finish("failed", res, error_code="AGENT_FAILED", error_msg=f"exit {res['exit_code']}", native=native)
                return
            closing.begin(res.get("final_text"))
            # A failed local run must never publish a partial or agent-written change set.
            if "attachments" in task and (not snapshot_task or ok):
                upload_options = {}
                if not snapshot_task:       # a local project needs its change set in hand, everything else may follow later
                    upload_options.update(gate=storage_gate.of(self), budget=output_handoff.foreground_seconds())
                if snapshot_task:
                    skipped: list[str] = []
                    error = None
                    try:
                        data = await asyncio.to_thread(local_snapshot.changes, workdir, snapshot_base, skipped=skipped)
                        upload_options["generated"] = (local_snapshot.OUTPUT, data)
                    except att.AttachmentError as exc:
                        error = exc
                    if skipped:
                        skipped.sort()
                        detail = "以下文件被过滤，未包含在变更包中：" + "、".join(skipped)
                        res["local_snapshot_skipped"] = skipped
                        await emit("attachment", {"local_snapshot_skipped": skipped, "detail": detail})
                        notice = f"{error}\n{detail}" if error else detail
                        res["final_text"] = (notice + "\n\n" + (res.get("final_text") or "")).strip()
                    if error:
                        await finish("failed", res, error_code=error.code, error_msg=str(error), native=native)
                        return
                tally: dict = {}
                if ok and not res.get("merge_error"):
                    pending_result = res
                reasons = []
                outs = []

                async def report_output(kind, payload):
                    nonlocal missing
                    if payload.get("skipped"):
                        missing += 1
                        reasons.append(output_note.describe(payload))
                    await emit(kind, payload)

                async def failed_output(name, snap, transient, detail):
                    nonlocal missing
                    missing += 1
                    reasons.append(output_note.describe({"name": name, "size": snap.size}))
                    if ok and (transient or upload_fenced) and task.get("recovery_run"):
                        try:
                            item = await asyncio.to_thread(outbox.save, self, task["recovery_run"], name, snap,
                                                           tuple(adapter.native_ids) if adapter else ())
                            if item:
                                saved.append(item)
                        except Exception:
                            pass  # no spill to another directory
                    await emit("attachment", {"error": "OUTPUT_UPLOAD", "detail": detail})

                try:
                    overflow: list[str] = []
                    try:
                        outs = await att.upload_outputs(workdir, post_output, tid, self.worker_id,
                                                        task.get("output_max_bytes") or 2 << 30, report_output,
                                                        failed_output, baseline=output_baseline, overflow=overflow,
                                                        tally=tally, progress=progress_of, **upload_options)
                    finally:
                        if overflow:   # past the cap and not in an uploaded zip either
                            res["outputs_incomplete"] = {"limit": att.MAX_OUTPUTS, "not_uploaded": len(overflow)}
                            await emit("attachment", {
                                "error": "OUTPUT_LIMIT", "incomplete": True,
                                "detail": f"超过 {att.MAX_OUTPUTS} 个的部分，有 {len(overflow)} 个文件没传上去，"
                                          "已保留在本机 outputs/"})
                    if tally.get("folder_hashes"):
                        res["folder_hashes"] = tally["folder_hashes"]
                    if outs:
                        res.setdefault("outputs", []).extend(o["name"] for o in outs)
                    if history_spec:  # what this machine uploaded, kept for the session's later turns
                        kept_short = []
                        for o in outs:
                            if not o["file"]:
                                continue   # the zip exists only on the server
                            await asyncio.to_thread(wb_history.remember, self.work_root, history_spec["scope"],
                                                    workdir / att.OUT_DIR / o["file"], o["size"], o["sha256"],
                                                    kept_short)
                        if kept_short:
                            log(f"task {tid}: history cache copy skipped for {len(kept_short)} output(s), "
                                "low disk space")
                except att.AttachmentError as e:
                    missing += 1
                    reasons.append("磁盘空间不足" if e.code == "OUTPUT_DISK_FULL" else "产物目录无法读取或打包")
                    await emit("attachment", {"error": e.code, "detail": str(e)})
                except Exception as e:  # the agent's own result still gets reported
                    missing += 1
                    log(f"task {tid} output upload failed: {type(e).__name__}")
                    await emit("attachment", {"error": "OUTPUT_UPLOAD", "detail": type(e).__name__})
                waiting = 0
                if left := list(tally.get("left") or ()):
                    handed = preserve = True
                    if ok and pending_result is not None:
                        # The answer first: a crash while the files are being put aside must not lose it.
                        await checkpoint(completion_packet("succeeded", dict(
                            res, outputs_delivery="pending", outputs_note=output_note.build(uploading=len(left))), native))
                    lease = {k: task[k] for k in ("leased_at", "attempt") if k in task}
                    try:
                        kept, refused = await asyncio.to_thread(
                            output_handoff.take, self, tid, workdir, left, lease, movable=managed and not persistent)
                    except Exception as e:
                        log(f"task {tid} outputs not handed over: {type(e).__name__}")
                        kept, refused = [], dict.fromkeys(left, "上传未完成，也没能转入后台续传")
                    waiting = len(kept)
                    for name, why in refused.items():
                        await report_output("attachment", {
                            "name": "已隐藏文件名" if why == output_handoff.SUSPECT else name, "skipped": why})
                    if kept:
                        res["outputs_delivery"] = "pending"
                        await emit("attachment", {"uploading": len(kept),
                                                  "detail": f"{len(kept)} 个输出文件转入后台上传，传完自动补到此任务"})
                # The order's status is the executor's: files that did not go up are said beside it, never as a failure.
                short = (tally.get("total", 0) - tally.get("uploaded", 0)
                         - (tally.get("packed", 0) if tally.get("archive_uploaded") else 0) - len(left))
                if not outs and not missing and not waiting and output_note.mentioned(res.get("final_text")):
                    missing = 1
                    reasons.append("回复提到了 outputs/ 下的路径，但本次没有上传任何文件")
                    await emit("attachment", {"error": "OUTPUT_MISSING", "detail": reasons[-1]})
                if missing or short:
                    res.setdefault("outputs_delivery", "missing")
                    preserve = True   # the local originals stay where they are
                    short = max(missing, short)
                if note := output_note.build(tally.get("packed", 0), tally.get("archive"),
                                             tally.get("archive_uploaded", False), short, waiting):
                    res["outputs_note"] = output_note.explain(note, reasons or ["无法完成上传"],
                                                              task.get("output_station") or self.worker_id)
                if snapshot_task and not saved and (missing or res.get("outputs") != [local_snapshot.OUTPUT]):
                    await finish("failed", res, error_code="LOCAL_CHANGES_UPLOAD",
                                 error_msg="本地项目的变更包未上传成功，请重试", native=native)
                    return
            if res.get("merge_error"):
                if repo_info and not res.get("push") and not cancel.is_set():
                    await publish_final()
                await finish("failed", res, error_code="MERGE_REJECTED", error_msg=res["merge_error"])
            elif missing_commands:
                await finish("failed", res, error_code=command_tools.CODE, error_msg=command_tools.MESSAGE, native=native)
            elif ok:
                await finish("succeeded", res, native=native)
            else:
                block = None if ok else content_block.detect(res, name, error_msg=getattr(adapter, "diagnostic", ""))
                if block:
                    block["activity"] = content_block.activity(res, getattr(adapter, "had_activity", False))
                    res["content_blocked"] = block
                    res["activity"] = block["activity"]
                fault = None if block else (
                    executor_limits.provider_fault(res) if name in ("claude_code", "codex") else None)
                info = None if fault or block else executor_limits.limit_info(
                    res, getattr(adapter, "diagnostic", ""))
                interrupted_run = bool(block and block["activity"]) or fault or info or executor_limits.model_only(res)
                if managed and interrupted_run and not interrupted():
                    ck_branch = (push_branch or branch) if block else push_branch
                    progress = await asyncio.to_thread(save_limit_progress, task, res, repo_dir, mirror, repo_url,
                                                       ck_branch, push_start, push_options, interrupted,
                                                       publish_own if own_target else None)
                    if progress:
                        preserve = True
                        res.update(progress)
                        if "push" in progress:
                            confirmed = progress["commit_sha"]
                            await emit("push", progress["push"])
                if (repo_info and not res.get("push") and not res.get("checkpoint_error")
                        and (not cancel.is_set() or (not hung and task.get("completion_key")))):
                    # A failed round still publishes the commits it made (the next round starts there).
                    # A checkpoint push that already failed was attempted above; do not push twice.
                    await publish_final()
                if info:
                    res["quota_limited"] = True
                    current = datetime.now(timezone.utc)
                    reported = executor_limits.reported_reset(info["reset"], current, None)
                    res["quota_reset_reported"] = reported is not None
                    res["quota_until"] = (reported or executor_limits.reset_time(None, current, None)).isoformat()
                if block:
                    await finish("failed", res, error_code=content_block.CODE,
                                 error_msg=content_block.message(block), native=native)
                    return
                if said := refused_text or task_selected and task_model.refused(res, getattr(adapter, "diagnostic", "")):
                    await finish("failed", res, error_code=task_model.UNAVAILABLE, error_msg=said, native=native)
                    return
                await finish("failed", res, error_code="AGENT_FAILED",
                             error_msg=(res.get("selection_error") or
                                        f"exit {res.get('exit_code')} subtype {res.get('subtype')}"), native=native)
        except merge_job.LeaseLost:
            return  # only the new owner can start or complete this merge
        except probes.CloudLoginRequired as exc:
            await finish("failed", error_code="ADAPTER_UNAVAILABLE", error_msg=str(exc))
        except cli_policy.ShellDisabled:
            await finish("failed", error_code=command_tools.CODE, error_msg=command_tools.MESSAGE)
        except cloud_space.RestoreInterrupted:
            if stop and not cancel.is_set() and not self.stopping:
                await report_prepare_stop()
            return
        except cloud_space.CloudRestoreError as e:
            log(f"task {tid} cloud restore failed: {e.reason}")
            if interrupted():
                if stop and not cancel.is_set() and not self.stopping:
                    await report_prepare_stop()
                return
            if (optional and not clean_start and not directory_ready
                    and not isinstance(e, cloud_space.RestoreDenied)):
                raise cloud_space.CleanRestart from None
            message = cloud_legacy.message(e.reason)
            await emit("prep", {"stage": "云空间取回", "text": message, "error": e.code})
            await finish("failed", error_code=e.code, error_msg=message[:2000])
            return
        except Exception as e:
            if inbox:
                await inbox.drain()
            if not directory_ready and (prepping[0] or isinstance(e, (prep.PrepError, OSError))):
                if isinstance(e, prep.PrepError):
                    error = e
                elif isinstance(e, OSError):
                    error = prep.path_error(ctx.stage, e)
                else:
                    error = prep.PrepError("WORKER_ERROR", f"{ctx.stage}异常（{type(e).__name__}）")
                log(f"task {tid} prep failed: {error.code} ({ctx.stage})")
                await emit("prep", {"stage": ctx.stage, "text": str(error), "error": error.code})
                await finish("failed", error_code=error.code, error_msg=str(error))
                return
            log(f"task {tid} error: {e!r}")
            await return_project()
            await finish("failed", error_code="WORKER_ERROR", error_msg=repr(e)[:2000])
        finally:
            await close_dispatch()
            if transfer:
                await transfer.close()
                if outcome["accepted"] or (outcome.get("handoff") and transfer.handoff_saved):
                    await transfer.release()
                else:
                    preserve = True
                    if not self.stopping:
                        await transfer.check()
            if backup and not backup_done.is_set():
                backup_done.set()
                await backup
            if inbox and inbox.receiver:
                await inbox.drain()
            for h in helpers:
                h.cancel()
            if link:
                link.close()
            if channel:
                channel.close()
            if deps_request:
                deps_request.close()
            prep.lend_cache(repo_dir, None)
            if project and not project.done:        # it never came to run
                await asyncio.to_thread(project.clear)
            self.retrying.pop(tid, None)
            self.task_stops.pop(tid, None)
            self.live_adapters.pop(tid, None)
            if draft and publisher.tasks.get(tid) is draft:
                del publisher.tasks[tid]
            if isinstance(adapter, CliAdapter):
                await adapter.close_group()  # launch, pump or transport failure before result()
                adapter.release()
            await asyncio.to_thread(self.forget, tid, adapter)
            if deps_early:   # not awaited when the preparation ended before the test environment
                await asyncio.gather(deps_early, return_exceptions=True)
            if early:
                await early.close()   # before the directory it is in is released
            try:
                saved = outcome["accepted"] or outcome.get("handoff") and transfer and transfer.handoff_saved
                await asyncio.to_thread(self.task_residue, tid, workdir if directory_ready else None,
                                        bool(saved and not preserve and not handed))
            except Exception as e:
                log(f"task {tid} residue cleanup failed: {type(e).__name__}")
            # Repacking belongs to idle cleanup or the background cloud inventory. Even
            # after reporting success this coroutine still occupies a dispatch slot.
            if tid not in preparing:
                native_busy.discard(task.get("native_session_id"))
            cloud_kept = not snapshot_task and cloud_space.enabled(self)
            if directory_ready and not snapshot_task and not self.stopping:
                try:
                    await cloud_space.after_task(
                        self, workdir, task, outcome.get("native"), accepted=bool(outcome.get("accepted")))
                except Exception as e:
                    log(f"task {tid} cloud snapshot queue failed: {type(e).__name__}")
            try:
                if created_fd is not None:
                    await asyncio.to_thread(prep.discard_created, workdir, created_fd)
                if task.get("own_terminal") and not outcome["accepted"]:
                    preserve = True
                if directory_ready and not persistent and not preserve and not cloud_kept:
                    if managed and ctx.checkout_receipt:
                        if finished_checkout and not self.stopping:
                            policy = cleanup.Policy(self.work_root)
                            await asyncio.to_thread(policy.attempt, session_slim.remove_finished, policy, workdir,
                                                    finished_checkout, confirmed, task["repo"])
                    else:
                        await asyncio.to_thread(cleanup.remove_dir, self.work_root, workdir, confirmed=confirmed)
            finally:
                if not control and tid not in preparing:  # otherwise task_done releases all reservations together
                    self.busy_dirs.discard(workdir.name)

    async def workbench_history(self, task, owner, workdir, spec, ctx, emit, missing, in_git) -> str:
        """WB-HIST: optional files. Reuse verified local copies, download the rest within budget, never fail."""
        rows, downloaded, reused, space = [], {}, 0, []
        try:
            cache, available, need, skipped = await asyncio.to_thread(wb_history.plan, self.work_root, spec)
            reused = len(available)
            missing.extend(skipped)
            left = ctx.left()
            budget = spec["seconds"] if left is None else max(0.0, min(spec["seconds"], left / 2))
            deadline = time.monotonic() + budget
            signed = {}
            if need and budget > 0:
                try:
                    r = await asyncio.wait_for(self.post(f"/w/tasks/{task['id']}/history",
                                                         {**owner, "ids": [f["id"] for f in need]}), min(30.0, budget))
                    if r.status_code == 200:
                        signed = {f["id"]: f for f in r.json().get("files") or [] if isinstance(f, dict)}
                except Exception as e:
                    log(f"task {task['id']} history signing unavailable ({type(e).__name__})")
            todo = [f | {"url": signed[f["id"]].get("url")} for f in need if f["id"] in signed
                    and signed[f["id"]].get("sha256") == f["sha256"] and signed[f["id"]].get("size") == f["size"]]
            if todo:
                downloaded, _ = await asyncio.to_thread(wb_history.download, cache, todo, deadline, space)
                available.update(downloaded)
            missing.extend(f["id"] for f in need if f["id"] not in downloaded)
            rows = await asyncio.to_thread(wb_history.materialize, workdir, spec, available, task["id"], space)
            shown = {r["id"] for r in rows}
            missing.extend(i for i in available if i not in shown)
            if rows and in_git:
                await asyncio.to_thread(resguard.exclude_from_git, workdir, wb_history.EXCLUDE)
        except Exception as e:   # optional material never stops the order
            log(f"task {task['id']} history skipped ({type(e).__name__})")
            rows = []
            missing.extend(f["id"] for f in spec["files"])
        missing[:] = list(dict.fromkeys(missing))
        text = f"历史文件：本机复用 {reused} 份，下载 {len(downloaded)} 份，未带入 {len(missing)} 份"
        stats = {"reused": reused, "downloaded": len(downloaded), "missing": len(missing)}
        if space:   # warning only: the optional copies were skipped, the order goes on
            text += "；" + wb_history.SPACE_NOTE
            stats["low_space"] = len(set(space))
        await emit("prep", {"text": text, "stage": "历史文件", "history": stats})
        return wb_history.note(rows, len(missing), len(set(space)))

    def record(self, tid: str, adapter, workdir: Path, repo: Optional[str], persistent: bool) -> None:
        """Note the agent's process group (= its pid, start_new_session) in the state file."""
        proc = getattr(adapter, "proc", None)
        if proc is None:
            return
        try:
            self.procs.add(tid, proc.pid, str(workdir), repo, persistent)
        except Exception as e:
            log(f"task {tid} state file write failed: {e!r}")
        if getattr(self, "tracker", None) is not None:
            self.tracker.add_group(tid, proc.pid)

    def forget(self, tid: str, adapter) -> None:
        """Drop the task's row once its agent has exited; a still-running one stays for the next start."""
        proc = getattr(adapter, "proc", None) if adapter else None
        if proc is not None and proc.returncode is None:
            log(f"task {tid} agent pgid {proc.pid} still running at task end; kept in the state file")
            return
        try:
            self.procs.remove(tid)
        except Exception as e:
            log(f"task {tid} state file write failed: {e!r}")

    async def git(self, repo: str, *args: str) -> tuple[int, str]:
        return await asyncio.to_thread(prep._git, list(args), cwd=Path(repo).expanduser(),
                                       fresh=args[:2] == ("worktree", "add"))


LEAVE_SECONDS = 20   # after the last word to the server; systemd does not limit a worker that ends by itself (upgrade)


async def live() -> None:
    code = 1
    try:
        await Worker().run()
        code = 0
    finally:
        threads.leave(LEAVE_SECONDS, code)


def main() -> None:
    shield.setup()   # the supervisor divided the cgroup; this process only looks up where orders go
    asyncio.run(live())
