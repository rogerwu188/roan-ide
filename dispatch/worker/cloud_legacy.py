"""Additional requirements for a server-authorized legacy local restore."""
import hashlib
import json
import os
import zipfile
import zlib
from datetime import datetime
from pathlib import Path

from common import config, session_usage
from worker import attachments, cleanup, prep


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _checkout(root, path, repo, head):
    checkout = path / "repo"
    if not repo:
        return not os.path.lexists(checkout)
    if prep.is_local_path(repo) or not cleanup.inside(root, checkout / ".git"):
        return False
    for url in prep.clone_urls(repo, config.get("AGENT_RUNTIME_GIT_BASE") or ""):
        mirror = prep.borrowed_cache(root, checkout, url)
        if mirror and prep.managed_checkout(checkout, mirror, url):
            return bool(head and prep.head(checkout) == head)
    return False


def _matches_reply(record, native, start, proof):
    """The old index has no member hashes. Bind the last reply to this lease and session."""
    if not 0 < record["size"] <= session_usage.MAX_BYTES:
        return False
    codex = record["path"].startswith(".codex/")
    bound = matched = False
    try:
        with os.fdopen(os.open(record["abs"], os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            for raw in stream:
                if stream.tell() > session_usage.MAX_BYTES:
                    return False
                row = json.loads(raw)
                kind = row.get("type")
                if codex:
                    msg = row.get("payload")
                    if kind == "session_meta":
                        if bound or msg.get("id") != native:
                            return False
                        bound = True
                        continue
                    if not bound or not isinstance(msg, dict):
                        continue
                    if kind == "event_msg" and msg.get("type") == "agent_message":
                        text = msg.get("message")
                    elif kind == "response_item" and msg.get("type") == "message" and msg.get("role") == "assistant":
                        text = "".join(b["text"] for b in msg["content"] if b.get("type") == "output_text")
                    else:
                        continue
                else:
                    if kind != "assistant":
                        continue
                    if row.get("sessionId") != native:
                        return False
                    text = "".join(b["text"] for b in row["message"]["content"] if b.get("type") == "text")
                if text:
                    stamp = session_usage.parse_time(row.get("timestamp"))
                    matched = bool(stamp and start <= stamp.timestamp() <= proof["finished"]
                                   and _digest(text.strip()) == proof["reply"])
    except (AttributeError, KeyError, TypeError, ValueError, OSError, OverflowError, RecursionError):
        return False
    return matched


def _pending_session(cloud, worker, proof, job, start):
    """An old empty upload list may omit a session covered by BOTH inventories.

    Only reconsider that index, never a damaged list or an empty publication.
    A new scan must reproduce the original inventory and pass the normal
    exclusion rules. It cannot introduce workspace files or waive an input.
    """
    source = Path(job["workdir"])
    if (proof["files"] or job.get("stay") != [] or not job.get("built_at")
            or not cloud._intact(job) or not cloud._current(job)):
        raise cloud.CloudRestoreError("旧轮本机清单不完整")
    native, = job["native_ids"]
    primary = [f for f in cloud._session_files(source, [native])
               if f["path"].endswith(native + ".jsonl")]
    if not primary:
        raise cloud.CloudRestoreError("旧轮会话记录缺失")
    if (len(primary) != 1 or cloud._target_path(Path.home(), source, primary[0]) != primary[0]["abs"]
            or not _matches_reply(primary[0], native, start, proof)):
        raise cloud.CloudRestoreError("旧轮会话记录无法核验")
    if job.get("reindexed_session") and job.get("frozen"):
        return  # Recheck the reply on retry, never rebuild the frozen copy.
    if job.get("reindexed_session") or job.get("frozen") or job.get("session_files") != []:
        raise cloud.CloudRestoreError("旧轮本机清单不完整")
    scan = cloud._build_pending(worker, dict(job, accepted=False, reindexed_session=True))
    if scan["inventory"] != job["inventory"] or any(it["category"] != "session" for it in scan["items"]):
        raise cloud.CloudRestoreError("旧轮本机清单不完整")
    job.update(scan, accepted=True)


def verify(worker, task, destination, obj, job):
    """Under the normal restore lock. Do not infer completion from a later scan.

    An adopted directory gets its timestamp from /accepted, not from a local
    stage before the completion POST. An old item list alone cannot establish
    when it was first inventoried. Require the original finish inventory too.
    """
    from worker import cloud_space as cloud

    proof = obj["pending_proof"] if "pending_proof" in obj else obj["legacy"]
    native = task.get("native_session_id")
    path = Path(job["workdir"])
    if (not getattr(worker, "url", None) or not native or not task.get("session_key")
            or job["native_ids"] != [native] or cloud._state_file(worker, job["dir"]).is_symlink()
            or worker.worker_id != proof["worker"] or job["project"] != proof["project"]
            or job["task"] != task.get("continued_from") or job["task"] != proof["task"]
            or job["generation"] != proof["generation"] or task["id"] != proof["successor"]
            or task["leased_at"] != proof["leased_at"] or task["attempt"] != proof["attempt"]
            or _digest(task.get("repo") or "") != proof["repo"] or _digest(task["session_key"]) != proof["session"]
            or _digest(native) != proof["native"] or _digest(str(path)) != proof["directory"]
            or (path != destination and os.path.lexists(destination))):
        raise cloud.CloudRestoreError("旧轮任务、来源或会话不符")
    start = datetime.fromisoformat(job["generation"].replace("Z", "+00:00")).timestamp()
    # _send_snapshot refuses an empty index locally, before any publish.
    # Only a fresh grant for a still-NULL snapshot can reconsider that index.
    pending_empty = "pending_proof" in obj and job.get("items") == []
    allowed = (None, "PAUSED", "NETWORK", "CLOUD_SPACE_FULL")
    if pending_empty:
        allowed += ("CLOUD_SNAPSHOT_EMPTY",)
    if (job.get("accepted") is not True or not start <= job["finished_at"] < proof["finished"]
            or job.get("ready") or job.get("uploaded_at") or job.get("deleted_at")
            or not job.get("finish_inventory") or not job.get("cache") or not job.get("token")
            or job.get("build_blocked") or job.get("blocked") not in allowed
            or cloud._finish_inventory(worker, job) != job["finish_inventory"]):
        raise cloud.CloudRestoreError("缺少可信的完单记录或本机副本与完单时不符")
    if not _checkout(Path(worker.work_root), path, task.get("repo"), proof["head"]):
        raise cloud.CloudRestoreError("旧轮工作副本来源不符")

    # No repack or other background maintenance may change the tree we just checked.
    if pending_empty or job.get("reindexed_session"):
        _pending_session(cloud, worker, proof, job, start)
    elif job.get("items") is None:
        if any(job.get(k) for k in ("manifest", "inventory", "built_at", "frozen")):
            raise cloud.CloudRestoreError("旧轮本机清单残缺")
        job.update(cloud._build_pending(worker, dict(job, accepted=False)), accepted=True)
    if not cloud._intact(job) or job.get("stay") or job.get("build_blocked"):
        raise cloud.CloudRestoreError("旧轮本机清单不完整")
    require_files(worker, task, destination, proof, job)
    if not job.get("frozen"):
        cloud._verify_local(worker, job, True)
    verify_frozen(worker, job)


def verify_frozen(worker, job):
    """A warm restore may skip every target. Verify the independent copy as well."""
    from worker import cloud_space as cloud

    if (not cloud._frozen_current(worker, job)
            or any(not cloud._member_local(Path(it["abs"]), it) or not _pack_matches(it) for it in job["items"])
            or cloud._finish_inventory(worker, job) != job.get("finish_inventory")):
        raise cloud.CloudRestoreError("旧轮本机归档残缺或已变化")


def _pack_matches(item):
    if not item.get("members"):
        return not item.get("pack")
    try:
        with zipfile.ZipFile(item["abs"]) as archive:
            if len(archive.infolist()) != len(item["members"]):
                return False
            for entry in item["members"]:
                if archive.getinfo(entry["path"]).file_size != entry["size"]:
                    return False
                with archive.open(entry["path"]) as member:
                    digest = hashlib.sha256()
                    for chunk in iter(lambda: member.read(1 << 20), b""):
                        digest.update(chunk)
                if digest.hexdigest() != entry["sha256"]:
                    return False
    except (KeyError, OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error):
        return False
    return True


def _portable(cloud, worker, task, source, destination, proof, sessions):
    # Independent project turns receive different directories. A Codex
    # rollout is global: both resolutions must name the same unique file.
    root = Path(worker.work_root)
    project = root / "projects" / proof["project"]
    native = task["native_session_id"]
    if ("subdir" not in proof or source != project / proof["task"] or destination != project / proof["successor"]
            or os.path.lexists(destination) or not cleanup.inside(root, destination)):
        return False
    if task.get("adapter") == "claude_code" and proof.get("directory_bound") is True:
        # Only a direct, completion-bound web session may copy its verified log to a new project path.
        return all(f["path"].startswith(".claude/projects/") and (target := cloud._target_path(
            Path.home(), destination, f)) and not os.path.lexists(target) for f in sessions)
    if (task.get("adapter") != "codex" or len(sessions) != 1
            or not sessions[0]["path"].startswith(".codex/")):
        return False
    base = cloud.exec_model_report.codex_home() / "sessions"
    return (cloud._target_path(Path.home(), destination, sessions[0]) == sessions[0]["abs"]
            and list(base.glob(f"*/*/*/rollout-*-{native}.jsonl")) == [sessions[0]["abs"]])


def require_files(worker, task, destination, proof, job):
    from worker import cloud_space as cloud

    native = task.get("native_session_id")
    path = Path(job["workdir"])
    if (native not in job["native_ids"] or _digest(native) != proof["native"]
            or _digest(str(path)) != proof["directory"] or job["task"] != proof["task"]
            or job["generation"] != proof["generation"] or task["id"] != proof["successor"]
            or task["attempt"] != proof["attempt"] or task["leased_at"] != proof["leased_at"]):
        raise cloud.CloudRestoreError("旧轮任务、来源或会话不符")
    # Check the actual session and every required attachment even when all
    # targets are already present and the ordinary restore would skip the ZIP.
    members = {}
    for item in job["items"]:
        for member in item.get("members") or [item]:
            key = (member["category"], member["path"])
            if key in members or member["category"] != item["category"]:
                raise cloud.CloudRestoreError("旧轮本机清单不完整")
            members[key] = member
    sessions = cloud._session_files(path, [native])
    if not sessions or not any(f["size"] > 0 and f["path"].endswith(native + ".jsonl") for f in sessions):
        raise cloud.CloudRestoreError("旧轮会话记录缺失")
    subdir = task.get("work_subdir")
    if ((subdir and destination != Path(worker.work_root) / subdir)
            or ("subdir" in proof and proof["subdir"] != _digest(subdir or ""))):
        raise cloud.CloudRestoreError("前序归档项目或目录不符")
    if path != destination:
        recorded = {p for category, p in members if category == "session"}
        if (job["native_ids"] != [native] or recorded != {f["path"] for f in sessions}
                or not _portable(cloud, worker, task, path, destination, proof, sessions)):
            raise cloud.CloudRestoreError("旧轮会话记录无法核验")
    for f in sessions:
        entry = members.get(("session", f["path"]))
        if (not entry or cloud._target_path(Path.home(), path, entry) != f["abs"]
                or not cloud._member_local(f["abs"], entry)):
            raise cloud.CloudRestoreError("旧轮会话记录无法核验")
    taken = set()
    for f in proof["files"]:
        category = f["category"]
        name = attachments.safe_local_name(f["name"], taken if category == "attachment" else set())
        rel = {"attachment": "attachments/", "output": "outputs/"}[category] + name
        entry = members.get((category, rel))
        target = entry and cloud._target_path(Path.home(), path, entry)
        if (not target or entry["sha256"] != f["sha256"] or entry["size"] != f["size"]
                or not cloud._member_local(target, f)):
            raise cloud.CloudRestoreError("旧轮附件缺失或校验不符")


PENDING_EMPTY = "前序归档未发布，前序本机归档为空，无法核验会话和文件"

REFUSALS = {
    "CLOUD_SNAPSHOT_ABSENT": "前序云端快照缺失",
    "CLOUD_SNAPSHOT_EMPTY": "前序云端归档清单为空",
    "CLOUD_TURN_UNSTARTED": "前序任务已受理但未启动",
    "CLOUD_SNAPSHOT_MISSING": "前序归档清单或文件缺失（CLOUD_SNAPSHOT_MISSING）",
}


def message(reason):
    if reason == REFUSALS["CLOUD_TURN_UNSTARTED"]:
        return "前序任务已受理但未启动，本次任务未启动。请新建对话，重发未执行的要求并重新附上所需文件。"
    if "CLOUD_SNAPSHOT_PENDING" in reason or reason.startswith(("无法联系服务端", "服务端取回失败", "云空间已关闭")):
        return f"云空间取回失败：{reason}"
    return f"{reason}。上轮工作区无法核验，本次任务未启动。请新建对话并重新附上所需文件。"
