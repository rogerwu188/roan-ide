"""Why an order failed, in words: the one table the pages and the API share.

TABLE: error code -> (what happened, what to do next). A code that is not here is shown as it is.
view(t) is the `failure` field of the task list and the task detail. `neutral` marks 「未交付改动」: the executor
ended normally and said something but there was no code change; the page shows it without the red 失败. The order's
own status and error_code never change."""
import json
from typing import Optional

from common import command_tools, content_block
from common.executors import EXECUTOR_NAMES

LEGACY_SANDBOX_HINT = "这个项目在沙箱里运行，需要整机权限请申请。请在项目页点击「申请整机权限」，或使用 request_project_trust。"   # i18n-skip: stored error text
SANDBOX_HINT = "项目在沙箱中运行。请在项目页申请整机权限，或调用 request_project_trust。"
NO_CHANGES = "DELIVERY_NO_CHANGES"
REASSIGN = "请更换机器或执行器后重新提交"
MACHINE = "请联系管理员检查机器，或更换机器后重新提交"
ACCESS = "请按任务详情中的步骤授予终端权限后重新提交"
REPO = "请核对仓库地址和终端权限后重新提交"
CHECKOUT = "请填写仓库内的普通文件或目录后重新提交"

CLOUD_FAILED = "CLOUD_RESTORE_FAILED"
CLOUD_UNSTARTED = ("前序任务已受理但未启动，本次任务未启动", "请新建对话，重发未执行的要求并重新附上所需文件。")
CLOUD_PENDING = ("前序归档尚未完整发布，本次任务未启动。", "请等待归档发布完成。")
# The worker sends a fixed reason followed by the recovery advice. Keep the
# same words for failure cards and the localized error_msg and prep event.
CLOUD_REASONS = (
    "前序归档未发布，前序本机归档为空，无法核验会话和文件",
    "前序云端快照缺失", "前序云端归档清单为空", "前序归档清单或文件缺失（CLOUD_SNAPSHOT_MISSING）",
    "旧轮任务、来源或会话不符", "缺少可信的完单记录或本机副本与完单时不符", "旧轮工作副本来源不符",
    "旧轮本机清单残缺", "旧轮本机清单不完整", "旧轮会话记录缺失", "旧轮会话记录无法核验",
    "旧轮附件缺失或校验不符", "旧轮本机归档残缺或已变化", "本机目录已记入其他轮次",
    "旧轮本机副本已释放或归属不明", "缺少旧轮本机完单清单", "前序归档项目不符", "前序归档代次不符",
    "前序归档项目或目录不符", "取回清单或本机副本无法核验",
)

TABLE = {
    CLOUD_FAILED: ("上轮工作区无法核验，本次任务未启动", "请新建对话并重新附上所需文件。"),
    "BASE_REF_NOT_FOUND": ("未找到指定代码版本", "请填写分支名或完整的 40 位提交号"),
    NO_CHANGES: ("任务未产生代码变更", "请查看回执，核对任务要求和现有代码"),
    "OUTPUT_UPLOAD": ("部分输出文件上传失败", "请在任务详情中查看补传进度，或提交后续任务"),
    "NEEDS_CONFIRM": ("连接中断，任务不支持自动重试", "请核对上一轮进度后重新提交"),
    "RUN_TIMEOUT": ("运行超时", "请拆分任务或延长运行时限后重新提交"),
    "NO_PROGRESS": ("长时间无输出，任务已停止", "请检查最后的输出，提交后续任务或延长无进展时限"),
    "QUOTA": ("执行器额度已用完", "请等待额度恢复，或更换执行器后重新提交"),
    "MODEL_LIMIT": ("模型额度已用完", "请等待额度恢复，或更换模型或执行器后重新提交"),
    "MODEL_UNAVAILABLE": ("指定的模型不可用", "请更换模型或取消指定后重新提交"),
    "MEDIA_NOT_CONFIGURED": ("尚未接入图像与视频服务", "请联系管理员配置第三方 API 后重新提交"),
    "PROJECT_FORBIDDEN": ("无项目访问权限", "请联系项目负责人或管理员授权，或切换项目"),
    "DELIVERY_EVIDENCE_MISSING": ("未交付：缺少可核对的提交或推送记录", "请在回执中核对分支和提交，再确认是否提交后续任务"),
    "DELIVERY_PUSH_FAILED": ("未交付：代码推送失败", "请按回执中的失败原因处理后提交后续任务"),
    "PUSH_FAILED": ("代码推送失败", "请按回执中的失败原因处理后提交后续任务"),
    "PROVIDER": ("API 故障，已达改派上限", "请检查失败原因，待执行器通过环境检查后重新提交"),
    "CHANNEL_BUDGET": ("API 通道额度已用完", "请提高通道额度或切换来源后重新提交"),
    "AGENT_FAILED": ("执行器运行失败", "请查看回执和最后的输出，再重试或更换执行器"),
    command_tools.CODE: (command_tools.MESSAGE, REASSIGN),
    content_block.CODE: ("模型服务已拦截请求", "请修改任务内容后重新提交，禁止绕过拦截"),
    "WORKER_ERROR": ("终端程序异常", REASSIGN),
    "LEASE_EXPIRED": ("终端失联", REASSIGN),
    "MEM_PRESSURE": ("内存不足", REASSIGN),
    "WORKER_STOPPING": ("设备停止", REASSIGN),
    "WORKER_UPGRADE": ("设备停机维护", REASSIGN),
    "AGENT_SIGTERM": ("执行进程被中断", REASSIGN),
    "ADAPTER_UNAVAILABLE": ("执行器不可用", "请更换执行器后重新提交"),
    "EXECUTOR_MISSING": ("终端未安装执行器", "请更换执行器或机器后重新提交"),
    "WORKTREE_FAILED": ("准备代码目录失败", MACHINE),
    "BAD_CHECKPOINT": ("上次进度无法接续", "请核对上一轮推送的分支后重新提交"),
    "PARENT_COMMIT_UNAVAILABLE": ("无法获取父任务交付的提交", "请核对父任务分支和提交，或指定起点后重新提交"),
    "START_MISMATCH": ("代码起点未包含父任务交付的提交", "请更换机器后重新提交，或指定起点"),
    "REPO_AUTH": ("终端无仓库访问权限", ACCESS),
    "REPO_ACCESS_DENIED": ("终端无仓库访问权限", ACCESS),
    "REPO_UNREACHABLE": ("无法连接代码仓库", "请稍后重试，或更换机器后重新提交"),
    "REPO_FETCH_FAILED": ("拉取代码失败", "请稍后重试，或更换机器后重新提交"),
    "REPO_CLONE_FAILED": ("拉取代码失败", REPO),
    "REPO_CHECKOUT_FAILED": ("检出代码失败", REASSIGN),
    "ENV_BUILD_FAILED": ("准备运行环境失败", REASSIGN),
    "PREP_TIMEOUT": ("准备运行环境超时", "请稍后重试，或更换机器后重新提交"),
    "PREP_DISK_FULL": ("终端磁盘已满", MACHINE),
    "OUTPUT_DISK_FULL": ("终端磁盘已满", MACHINE),
    "LOW_DISK": ("终端磁盘不足", MACHINE),
    "LOW_MEM": ("终端内存不足", REASSIGN),
    "ATTACHMENT_DOWNLOAD": ("附件下载失败", "请稍后重试，或重新上传附件后提交任务"),
    "ATTACHMENT_DISK_FULL": ("终端磁盘空间不足，无法保存附件", "请清理磁盘，或更换机器后重新提交"),
    "ATTACHMENT_UNPACK": ("附件解压失败", "请检查压缩包，重新上传后提交任务"),
    "ATTACHMENT_SHA256": ("附件校验失败", "请重新上传附件后提交任务"),
    "BAD_CHECKOUT_PATHS": ("检出路径不可用", CHECKOUT),
    "BAD_CHECKOUT_ONLY": ("检出路径不可用", CHECKOUT),
    "CHECKOUT_PATH_MISSING": ("指定的文件或目录不存在", "请核对检出路径和代码版本后重新提交"),
    "CHECKOUT_SCOPE_MISMATCH": ("检出范围与任务不符", REASSIGN),
    "BAD_BASE_REF": ("代码版本格式不正确", "请填写分支名或完整的 40 位提交号"),
    "BAD_REPO": ("仓库地址不正确", REPO),
    "MERGE_REJECTED": ("合并请求被退回", "请按回执中的原因修改后重新提交"),
    "PREP_PATH_CONFLICT": ("代码目录被占用", REASSIGN),
    "OBJECTS_MISSING": ("代码文件不完整", REASSIGN),
    "UNVERIFIED_CHECKOUT": ("无法核对代码版本", REASSIGN),
    "UNSAFE_GIT_CONFIG": ("仓库的 Git 配置不安全", "请移除配置中的自定义命令后重新提交"),
    "PUSH_PROTECTED": ("目标分支受保护", "请更换目标分支后提交后续任务"),
    "PUSH_CREDENTIAL": ("推送凭据失效", "请检查仓库推送权限后提交后续任务"),
    "PUSH_CHECK_FAILED": ("推送前检查未通过", "请按回执中的失败原因处理后提交后续任务"),
    "PUSH_LEASE_LOST": ("推送前任务已被收回", "请核对任务分支后提交后续任务"),
    "LOCAL_CHANGES_INVALID": ("本地改动无法应用", "请重新上传本地改动后提交任务"),
    "LOCAL_SNAPSHOT_INVALID": ("本地项目文件无效", "请重新上传后提交任务"),
    "WORKSPACE_INVALID": ("本地项目文件无效", "请重新上传后提交任务"),
    "WORKSPACE_PREREQUISITE": ("本地项目缺少历史提交", "请让 bundle 自带全部历史后重新提交"),
    "WORKSPACE_EXPIRED": ("本地项目文件已过保留期", "请重新上传后提交任务"),
    **{code: ("终端的 Git 版本过低", "请升级 Git，或更换机器后重新提交")
       for code in ("SPARSE_UNSUPPORTED", "REPO_FILTER_UNSUPPORTED", "UNSUPPORTED_CHECKOUT")},
    **{code: ("终端沙箱不可用", MACHINE) for code in (
        "SANDBOX_CHECK_FAILED", "SANDBOX_INSTALL_FAILED", "SANDBOX_LEAKS", "SANDBOX_MANUAL_INSTALL",
        "SANDBOX_START_FAILED", "SANDBOX_TOOLS_MISSING", "SANDBOX_UNSUPPORTED")},
}

# result.push.cause, from the worker (worker/prep.py CAUSES): why a push failed. Anything else: the table's own words.
SAVED = "若提交已保存为输出文件，可在回执中下载"
PUSH_CAUSES = {
    "missing_objects": ("推送所需文件缺失，本机、镜像和远端均无法恢复", f"{SAVED}，核对后可提交后续任务"),
    "no_permission": ("无推送权限或凭据失效", "请检查仓库推送权限后提交后续任务"),
    "remote_rejected": ("远端拒绝了推送", f"请检查分支保护、远端钩子和目标分支的提交。{SAVED}"),
    "network": ("远端仓库连接失败、推送中断或超时", f"请稍后提交后续任务，或更换机器后重新提交。{SAVED}"),
    "disk_full": ("磁盘空间不足，推送失败", MACHINE),
}
PUSH_CODES = ("DELIVERY_PUSH_FAILED", "PUSH_FAILED")
CAUSE_SQL = """CASE WHEN tasks.status='failed' AND tasks.error_code IN ('DELIVERY_PUSH_FAILED','PUSH_FAILED')
  AND json_valid(tasks.result) THEN json_extract(tasks.result,'$.push.cause') END"""


def push_cause(result) -> Optional[str]:
    """The known cause in an order's result (parsed or as stored), else None."""
    try:
        r = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return None
    push = r.get("push") if isinstance(r, dict) else None
    cause = push.get("cause") if isinstance(push, dict) and not push.get("pushed") else None
    return cause if isinstance(cause, str) and cause in PUSH_CAUSES else None


# English copy for the codes whose pages and API fields carry an _en variant.
TABLE_EN = {
    command_tools.CODE: ("The task could not be completed because the execution environment has no command tools.",
                         "Switch to another machine or executor and resubmit the task."),
    content_block.CODE: ("The model service blocked this request",
                         "Rewrite the task and submit it again; do not retry or bypass the block"),
}

def _block_name(block, adapter=None):
    return content_block.block_name(block, adapter)


def _json(value, fallback):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return fallback
    return value if isinstance(value, type(fallback)) else fallback


def _content_block_view(t):
    """Dynamic copy for a content-policy block: the service name follows the executor that ran."""
    result = _json(t.get("result"), {})
    marker = result.get("content_blocked") if isinstance(result, dict) else None
    if t.get("error_code") not in content_block.ALIASES and not marker:
        return None
    stops = _json(t.get("stops"), [])
    stops = stops if isinstance(stops, list) else []
    previous = [s for s in stops if isinstance(s, dict) and s.get("reason") == content_block.CODE]
    prev = previous[-1] if previous else None
    adapter = t.get("adapter")
    name = _block_name(marker, adapter)
    if adapter not in content_block.SERVICES:
        said = t.get("error_msg") or ""
        for _key, (_, candidate) in content_block.SERVICES.items():
            if candidate in said:
                name = candidate
                break
    if prev:
        prev_name = _block_name(prev.get("content_blocked"), prev.get("adapter"))
        to_label = EXECUTOR_NAMES.get(adapter, adapter or "另一种执行器")
        return {
            "text": f"{prev_name} 已拦截请求，切换至 {to_label} 后，{name} 也已拦截请求",
            "text_en": f"{prev_name} blocked this request; after switching to {to_label}, {name} also blocked it",
            "next": "自动切换次数已达上限，请修改任务内容后重新提交",
            "next_en": "Already switched executors once; it will not switch again automatically. "
                       "Rewrite the task and submit it again.",
        }
    fixed = content_block.fixed_reason(t)
    if fixed:
        fixed_en = content_block.fixed_reason(t, english=True)
        return {
            "text": f"{name} 已拦截请求",
            "text_en": f"{name} blocked this request",
            "next": f"任务已指定{fixed}，请修改内容或取消指定后重新提交",
            "next_en": f"This order specified {fixed_en}, so it will not switch executors automatically. "
                       "Rewrite the task and submit it again, or submit again without that constraint.",
        }
    return {
        "text": f"{name} 已拦截请求",
        "text_en": f"{name} blocked this request",
        "next": "请修改任务内容后重新提交",
        "next_en": "Rewrite the task and submit it again (it will not be retried automatically).",
    }

# the list query has no result column: whether an unchanged delivery ended normally, asked only of those rows
NEUTRAL_SQL = f"""CASE WHEN tasks.status='failed' AND tasks.error_code='{NO_CHANGES}' AND json_valid(tasks.result)
  THEN json_extract(tasks.result,'$.exit_code') IS 0
       AND trim(coalesce(json_extract(tasks.result,'$.final_text'),''))<>'' ELSE 0 END"""


def text(code: Optional[str], adapter: Optional[str] = None, task: Optional[dict] = None) -> Optional[str]:
    if code in content_block.ALIASES:
        if task is not None:
            blocked = _content_block_view(task | {"error_code": code})
            if blocked:
                return blocked["text"]
        if adapter:
            return f"{content_block.service(adapter)[1]} 已拦截请求"
        return TABLE[content_block.CODE][0]
    return TABLE[code][0] if code in TABLE else None


def message(code: str) -> str:
    """One sentence for an error answered at once: what is wrong, what to do."""
    return "，".join(TABLE[code]) if code in TABLE else code


def has_sandbox_hint(message):
    return any(hint in (message or "") for hint in (SANDBOX_HINT, LEGACY_SANDBOX_HINT))


def neutral(t: dict) -> bool:
    if t.get("status") != "failed" or t.get("error_code") != NO_CHANGES:
        return False
    try:
        r = t.get("result")
        r = json.loads(r) if isinstance(r, str) else r
    except ValueError:
        return False
    return (isinstance(r, dict) and type(r.get("exit_code")) is int and r["exit_code"] == 0
            and isinstance(r.get("final_text"), str) and bool(r["final_text"].strip()))


def view(t: dict, quiet: Optional[bool] = None, cause: Optional[str] = None) -> Optional[dict]:
    """None for an order that did not fail. quiet, cause: what the list query found, its rows carry no result."""
    if t.get("status") != "failed":
        return None
    code = t.get("error_code") or ""
    blocked = _content_block_view(t) if code in content_block.ALIASES else None
    if blocked:
        what, todo, what_en, todo_en = blocked["text"], blocked["next"], blocked["text_en"], blocked["next_en"]
    else:
        what, todo = TABLE.get(code, (code or "未记录原因", ""))
        if code == CLOUD_FAILED:
            message = t.get("error_msg") or ""
            if not message:
                todo = "请查看任务详情中的恢复说明。"
            elif message.startswith(CLOUD_UNSTARTED[0]):
                what, todo = CLOUD_UNSTARTED
            elif "CLOUD_SNAPSHOT_PENDING" in message:
                what, todo = CLOUD_PENDING
            elif (reason := message.partition("。")[0]) in CLOUD_REASONS:
                what = "。".join((reason, what))
        if code in PUSH_CODES:
            cause = cause if cause in PUSH_CAUSES else push_cause(t.get("result"))
            if cause:
                what, todo = what.split("：")[0] + "：" + PUSH_CAUSES[cause][0], PUSH_CAUSES[cause][1]
        what_en, todo_en = TABLE_EN.get(code, (what, todo))
    if has_sandbox_hint(t.get("error_msg")):
        todo = SANDBOX_HINT
    return {"code": code, "text": what, "next": todo, "neutral": neutral(t) if quiet is None else quiet,
            "text_en": what_en, "next_en": todo_en}
