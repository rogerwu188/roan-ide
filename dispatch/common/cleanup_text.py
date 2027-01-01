"""Explanations shared by the worker log and the cleanup receipt."""
import re


def open_by(program):
    return f"任务已结束，目录仍被 {program} 打开"


def valid_program(value):
    """Only an executable name can go in a receipt, never argv or a path."""
    return isinstance(value, str) and " -" not in value and bool(re.fullmatch(r"[\w.+-][\w.+() -]{0,119}", value))


def open_label(summary):
    """Only attribute an entire group to a program if every directory names it."""
    rows = [r for r in summary.get("kept_details", ()) if r["reason"] == "directory_open"]
    programs = {r.get("program") for r in rows}
    if len(programs) == 1 and len(rows) == summary.get("kept_reasons", {}).get("directory_open"):
        program, = programs
        if valid_program(program):
            return open_by(program)
    return KEPT["directory_open"]


KEPT = {
    "cloud_empty": "归档标为完成，但没有文件。工位会逐项核实远端提交和产出，核实前保留目录。",
    "cloud_full": "暂时没有足够的可用空间写入归档。工位会先清理已备份的目录和缓存，再重试。",
    "push_failed": "无法确认救援分支已保存提交。保留本地代码，稍后重新核实。",
    "git_error": "正在打包保存仓库和改动，核对云端副本后清理。",
    "cloud_pending": "完整归档未完成。工位只核对代码和正式成果，缺少的会重试保存，过程文件直接清理。",
    "cloud_unverified": "归档核验未通过。工位会重新核对远端代码和已上传的产出。",
    "cloud_extra": "还有文件未核实。工位只补存代码和正式成果，不等待完整归档。",
    "unknown": "暂时无法确认目录能否安全删除。下轮会重新检查占用和任务状态。",
    "running": "任务或进程正在使用目录。下轮确认已不再使用后再清理。",
    "directory_open": "任务已结束，目录仍被程序打开",
    "session_latest": "这是会话的最新任务。工位保留对话记录和代码起点，清理过程文件。",
    "continuable": "可以继续对话。工位清理工作目录，继续时按保存的代码起点重新检出。",
    "session_busy": "后续任务正在运行或排队。等它结束后再检查。",
    "not_finished": "任务正在排队或执行。结束后再检查。",
    "retention": "任务还在保留期内。到期或空间不足时再检查。",
    "dirty": "有未提交的改动。工位会重试备份，保存成功前保留原件。",
    "unpushed_kept": "有提交还没在远端找到。工位会重试备份，确认保存后再清理。",
    "outputs_not_uploaded": "有产出尚未确认上传。下轮会核对文件内容，确认一致后再清理。",
    "outputs_pending": "产出还在上传。上传完成后会核对文件再清理。",
    "not_reached": "本轮时间用完了。下轮会接着检查这些目录。",
    "unverifiable": "无法核实远端副本。下轮会重新核对，原件先保留。",
    "protected": "目录受保护或含疑似密钥。疑似密钥不会上传，受保护的文件会留在本机。",
    "unknown_task": "调度端没有确认任务状态。工位会在下轮重新查询。",
    "no_remote": "找不到可信的远端仓库。先保留本地代码，下轮重试备份。",
    "rescue_pack": "代码打包失败。已保留原件，下轮清理时自动重试。",
    "rescue_upload": "代码上传失败。已保留原件，下轮清理时自动重试。",
    "rescue_verify": "云端文件读回校验失败。已保留原件，下轮清理时自动重试。",
    "repo_in_use": "其他工作目录仍依赖这个仓库，下轮清理时重新检查。",
    "unsafe_repo": "仓库里有无法自动核对的内容，原件先保留。",
    "snapshot_pending": "任务中途保存的进度还没有核对，先保留目录。下轮清理时再向调度中心核对，确认不用续做后自动清理。",
}

# Why a directory is still held for its work snapshot (worker/snapshot_marks.py).
SNAPSHOT_WHY = {
    "running": "任务仍在运行，中途保存的进度还要用，先保留目录。",
    "waiting": "任务在等待换机续做，中途保存的进度还要用，先保留目录。",
    "unknown": "调度中心查不到这个任务，无法确认进度是否还要用，先保留目录。",
    "failed": "没能从调度中心查到任务状态，先保留目录。",
    "unanswered": "调度中心没有说明是否还有进度等待续做，先保留目录。",
    "unreadable": "进度保护记录无法读取或对不上任务，先保留目录。",
    "stuck": "任务已结束，但进度保护记录没能删除，先保留目录。",
    "check": "正式清理时会先向调度中心核对进度，再决定是否清理。",
}

# What the worker does about it by itself, or who has to.
NEXT = {
    "running": "不再占用后自动清理。",
    "directory_open": "下一轮重新检查。",
    "not_finished": "任务结束后自动检查。",
    "session_busy": "后续任务结束后自动检查。",
    "session_latest": "会话有新任务或满保留期后清理。",
    "continuable": "超过可继续时间后清理。",
    "retention": "到期或空间不足时清理。",
    "not_reached": "下一轮接着上次的进度处理。",
    "salvage_deferred": "下一轮从已保存的部分继续。",
    "git_error": "下一轮重新打包保存。",
    "dirty": "下一轮重新备份改动。",
    "unpushed_kept": "下一轮重新保存提交。",
    "push_failed": "下一轮重新推送并核对。",
    "no_remote": "下一轮改为打包保存。",
    "outputs_not_uploaded": "下一轮补传缺少的文件。",
    "outputs_pending": "上传完成后自动核对并清理。",
    "rescue_pack": "下一轮重新打包。",
    "rescue_upload": "下一轮继续上传。",
    "rescue_verify": "下一轮重新上传并读回核对。",
    "repo_in_use": "依赖它的目录清理后再处理。",
    "unsafe_repo": "需要人工查看这个仓库，其他目录继续清理。",
    "unsafe_path": "需要人工查看目录里的链接或特殊文件。",
    "protected": "需要人工确认后处理，不会上传。",
    "unverifiable": "下一轮重新核对。",
    "unknown_task": "下一轮重新查询任务状态。",
    "cloud_full": "先清理其他目录，有空间后重试。",
    "snapshot_pending": "下一轮重新向调度中心核对，确认任务已结束且不用续做后自动清理。",
    "unknown": "下一轮重新检查。",
}
