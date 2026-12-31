"""ROAN IDE local project (docs/ide-workspace.md), shared by the scheduler and the worker."""
import re

FEATURE = "workspace_v1"
VERSION = 1
FIELDS = ("attachment_id", "head", "branch", "repo")
IN_REF = "refs/roan/workspace"
OUT_REF = "refs/roan/result"
IN_ROLE, OUT_ROLE, UPLOAD_ROLE = "workspace_in", "workspace_out", "workspace_up"
RESULT_NAME = "result.bundle"
MIME = "application/x-git-bundle"
INVALID, PREREQUISITE, EXPIRED = "WORKSPACE_INVALID", "WORKSPACE_PREREQUISITE", "WORKSPACE_EXPIRED"
SHA = re.compile(r"[0-9a-f]{40}")
ATTACHMENT = re.compile(r"a_[0-9a-f]{16}")
# What the worker tells the user. Here, so that the page's word lists have them; whole sentences, to be translated whole.
TEXTS = {
    "fields": "本地项目文件无效：任务内容不完整",
    "checksum": "本地项目文件无效：大小或校验值不符",
    "no_commit": "本地项目文件无效：缺少要检出的提交",
    "wrong_ref": "本地项目文件无效：引用 {ref} 不存在，或不指向提交 {sha}",
    "verify": "本地项目文件无效：git bundle verify 未通过",
    "damaged": "本地项目文件无效：内容已损坏",
    "not_commit": "本地项目文件无效：引用不是一个提交",
    "paths": "本地项目文件无效：无法检出文件，可能含有不允许的路径",
    "not_bundle": "本地项目文件无效：不是 git bundle",
    "partial_clone": "本地项目文件无效：不支持部分克隆或 SHA-256 的 bundle",
    "header": "本地项目文件无效：文件头不完整",
    "no_remote": "本地项目缺少前置提交 {sha}，而且没有远端地址。请让 bundle 自带全部历史。",
    "not_on_remote": "本地项目缺少前置提交 {sha}，从远端也没有取到。请让 bundle 自带全部历史。",
    "no_access": "本地项目缺少前置提交 {sha}，工位没有远端仓库的读取权限。请让 bundle 自带全部历史。",
    "no_directory": "无法创建本地项目目录",
    "gone": "项目目录 repo/ 已不存在，改动没能带回。",
    "unreadable": "项目里有文件读取失败，改动没能带回。",
    "disk": "工位磁盘空间不足，改动没能带回。",
    "pack": "打包改动时出错，改动没能带回。",
    "too_large": "改动打包后为 {size} MB，超过单个附件上限 {limit} MB，没能带回。",
    "refused": "改动上传被拒绝（{code}），没能带回。",
    "network": "改动上传失败，网络或服务器不可用。",
    "storage": "改动上传失败，存储不可用。",
    "mismatch": "改动上传后校验不一致，没能带回。",
}


def is_sha(value) -> bool:
    return isinstance(value, str) and bool(SHA.fullmatch(value))


def branch_ok(name) -> bool:
    """`git check-ref-format --branch`, without running git on a name someone else chose."""
    if not isinstance(name, str) or not name or name in ("@", "HEAD") or name.startswith("-"):
        return False
    try:
        if len(name.encode()) > 255:
            return False
    except UnicodeEncodeError:
        return False
    if re.search(r"[\x00-\x20\x7f~^:?*\[\\]", name) or ".." in name or "@{" in name or name.endswith("."):
        return False
    return all(part and not part.startswith(".") and not part.endswith(".lock") for part in name.split("/"))


def parse(value) -> dict:
    """The submitted field with every key present, or ValueError with what is wrong."""
    if not isinstance(value, dict):
        raise ValueError("workspace 必须是对象")
    if unknown := sorted(str(k)[:40] for k in set(value) - set(FIELDS)):
        raise ValueError("workspace 不支持字段 " + "、".join(unknown[:5]))
    if not isinstance(value.get("attachment_id"), str) or not ATTACHMENT.fullmatch(value["attachment_id"]):
        raise ValueError("workspace.attachment_id 必须是已上传附件的 ID")
    if not is_sha(value.get("head")):
        raise ValueError("workspace.head 必须是 40 位小写十六进制提交号")
    if not branch_ok(value.get("branch")):
        raise ValueError("workspace.branch 不是有效的分支名")
    repo = value.get("repo")
    if repo is not None and not isinstance(repo, str):
        raise ValueError("workspace.repo 必须是仓库地址或 null")
    return {"attachment_id": value["attachment_id"], "head": value["head"], "branch": value["branch"],
            "repo": (repo or "").strip() or None}
