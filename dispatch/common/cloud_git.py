"""Canonical cloud receipt for a published commit. No URL, local path, session or free text."""
import hashlib
import json
import re

# Negotiated per lease. Workers without this capability receive a clean start.
CONTINUATION = "continuation_fallback_v1"


def continuation_notice(task):
    commit = (task.get("start_from") or {}).get("commit")
    if commit:
        return f"上轮未提交的文件没有恢复，已从提交 {commit[:10]} 继续。"
    if task.get("repo"):
        return "上轮未提交的文件没有恢复，已从项目基线继续。"
    return "上轮工作目录的文件没有恢复，已在新目录继续对话。"


def continuation_warning(task):  # i18n-skip: executor only
    return ("\n" + continuation_notice(task) +
            "上轮的本地改动和未上传文件不可用。仅使用本轮实际检出或校验取回的文件，"
            "不要假定历史路径仍有效，未核验的提交、产物和发布状态不能视为已交付。\n")


CATEGORY = "git"
PATH = "git/commit-v1.json"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def receipt(task, result, source):
    """Both ends derive the same bytes independently from completion, never from tracking refs."""
    push = result.get("push")
    head, base = result.get("commit_sha"), result.get("base_commit")
    if (not all(isinstance(task.get(k), str) and task[k] for k in ("id", "project", "leased_at", "repo"))
            or not task.get("push") or not isinstance(push, dict) or push.get("pushed") is not True
            or any(push.get(k) for k in ("skipped", "error", "lease_lost", "checkpoint", "round"))
            or not isinstance(push.get("branch"), str) or not push["branch"]
            or not all(isinstance(x, str) and x.strip("0") and re.fullmatch("[0-9a-f]{40}", x) for x in (head, base))
            or not isinstance(source, str) or not re.fullmatch("[0-9a-f]{64}", source)
            or head == base or push.get("commit_sha") != head or result.get("code_changed", True) is not True
            or result.get("task_id", task["id"]) != task["id"] or result.get("repo", task["repo"]) != task["repo"]
            or result.get("outputs", []) != [] or any(result.get(k) for k in (
                "outputs_delivery", "outputs_incomplete", "outputs_note", "folder_hashes", "push_backup",
                "history_unavailable", "native_session_id"))):
        return None
    return dict(version=1, task=task["id"], project=task["project"], generation=task["leased_at"],
                repository=digest(task["repo"]), source=source, branch=digest(push["branch"]), commit=head)


def encode(proof):
    return json.dumps(proof, sort_keys=True, separators=(",", ":")).encode()


def matches(item, proof):
    if (not isinstance(proof, dict) or type(proof.get("version")) is not int or proof["version"] != 1
            or set(proof) != {"version", "project", "task", "generation", "repository", "source", "branch", "commit"}
            or not all(isinstance(proof[k], str) and re.fullmatch("[0-9a-f]{64}", proof[k])
                       for k in ("source", "repository", "branch"))):
        return False
    data = encode(proof)
    return (item["category"] == CATEGORY and item["path"] == PATH and item.get("members") is None
            and item["size"] == len(data) and item["sha256"] == hashlib.sha256(data).hexdigest())
