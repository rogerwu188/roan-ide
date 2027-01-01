"""Fixed placement exclusions for queued runs, independent of resource class and load."""
import re

from common import deployment, trial_isolation
from server import console_batch, parsed, resource_rules

BUILD_MIN_MIB = 2048
DISK_REPORT_TTL_S = 180  # Same physical heartbeat window as worker_disk_view.

TEXT = {
    "trial_unavailable": trial_isolation.MESSAGE,
    "sandbox_unavailable": "没有沙箱可用的终端。请联系管理员修复终端的命令隔离并重新检查，恢复后任务会自动开始。",
    "prep_disk_full": "本任务在此机器准备时磁盘空间不足",
    "merge_disk_low": "磁盘剩余不足 5 GB，暂停接收自动合并任务",
    "both_excluded": "构建工位受工作盘限制，该终端不接收其他机器故障后改派的编程任务",
    "build_excluded": "工作盘可用空间不足 2 GiB，暂停接收构建和编译任务",
    "build_disk_pending": "该终端等待工作盘心跳，暂缓接收构建和编译任务",
    "failover_excluded": "该终端不接收其他机器故障后改派的编程任务，请更换机器或会话",
}

# Extend only the admission vocabulary. Feed these aliases through the same
# action/negation/background checks as a canonical build, even for explicit light.
_ALIAS = re.compile(
    r"(?<![\w.-])(?:npm|pnpm|yarn|bun)(?:\s+[-\w./@=*]+){0,6}?\s+(?:build|bundle|compile|pack|package)\b"
    r"|\b(?:nuxt|astro|turbo|rollup|ng|vue-cli-service|react-scripts|tsup|svelte-kit|nx|tauri)\s+(?:run\s+)?build\b"
    r"|\b(?:tsc\s+(?:--build|-b)|cmake\s+--build|docker\s+buildx\s+build)\b"
    r"|(?:执行|跑|运行|调用|使用|用|通过|\b(?:run|invoke|use|execute)\s+)\s*(?:一下|一遍|一次)?\s*(?:esbuild|webpack|rollup|tsup)\b"
    r"|(?:^\s*|\bnpx\s+|\bexec\s+|/|&&\s*)(?:esbuild|webpack|rollup|tsup)(?=\s+[-.\w/]|\s*$)"
    r"|(?:前端|网页|客户端|项目|代码|生产环境|web|ui|esbuild)\s*(?:构建|打包|编译|build\b)"
    r"|(?:构建|编译|打包)\s*(?:一下|一遍)?\s*(?:前端|客户端|代码|web|ui|生产包|发布包|安装包|应用)"
    r"|\b(?:front[- ]?end|web|ui|production)\s+(?:build|bundle)\b"
    r"|\b(?:node\s+(?:\S+/)?build\.[cm]?js|esbuild\.build(?:sync)?\s*\()"
    r"|打包(?:这个|整个|该)?项目|\bbuild\s*前端|打包编译|编译打包|打包构建|构建打包"
    r"|\b(?:build|compile|bundle)\s+(?:the\s+)?(?:front[- ]?end|web|app|ui|project)\b", re.ASCII)
_CONTEXT = re.compile(r"背景|历史|此前|之前|上次|昨天|曾经|只读|仅看|只看|复审|排查|日志|示例|文档|教程|如何|分析|解释|查看|检查|"
                      r"\b(?:background|previously|yesterday|read.only|review|inspect|explain|diagnose|debug|logs?)\b")
_META = re.compile(r"\s*(?:的)?(?:报错|失败|日志|配置|脚本|说明|记录|产物|仅供参考|仅作示例|未执行|版本|依赖|"
                   r"触发|导致|遇到|时|曾|已|oom|--version|--help|logs?\b|failed\b)")
_EXEC = re.compile(r"^(?:请|再|实际|重新|执行|跑|运行|调用|必须|run\b|execute\b)")
_READ_ONLY = re.compile(r"只读|仅供参考|仅作示例|\bread[- ]only\b")
_LIST = re.compile(r"禁止$|不要$|严禁$|构建|打包|编译|build|webpack")
_BREAK = re.compile(r"但是|(?<!不)但|然后|随后|并且|并(?=查看|检查|运行|执行|记录|输出)|\b(?:but|then)\b"
                    r"|[，,]\s*(?=再|实际|重新|请|执行|运行|调用|run\b|execute\b)")


def requests_build(title, prompt):
    """Only the requested work in the body counts. Titles often quote old incidents."""
    text = resource_rules._strip((prompt or "").replace("`", " "))
    read_only = _READ_ONLY.search(text)
    for step in resource_rules._SENTENCE_RE.split(_BREAK.sub("。", text)):
        # A background label or a ban can introduce a whole command list.
        context = denied = False
        for part in re.split(r"[，,：:]", step):   # i18n-skip
            part = part.strip()
            if not part:
                continue
            if context or (read_only and not _EXEC.match(part)):
                continue
            context = bool(_CONTEXT.search(part))
            normalized = _ALIAS.sub(" npm run build ", part)
            if not context and not denied and "build" in resource_rules.heavy_terms(None, normalized):
                if any(m.lastgroup.startswith("build") and not _META.match(normalized, m.end())
                       for m in resource_rules._ACTION_RE.finditer(normalized)):
                    return True
            denied = denied or (resource_rules._first_negation(part) >= 0 and bool(_LIST.search(part)))
    return False


def disk_free_mib(s, host, fresh):
    batch = None if fresh else console_batch.current()
    return batch.get(("disk_free", host), lambda: _read_disk_free(s, host, False)) if batch else _read_disk_free(s, host, fresh)


def _read_disk_free(s, host, fresh):
    row = s.admission_sample(host, fresh)
    if not row or type(row["disk_free_mb"]) is not int or row["disk_free_mb"] < 0:
        return None
    try:
        seen = parsed.utc(row["reported_at"])
    except (TypeError, ValueError):
        return None
    age = parsed.utc(s.now()) - seen
    if 0 <= age.total_seconds() <= DISK_REPORT_TTL_S:
        return row["disk_free_mb"]
    return None


@console_batch.once
def _mirror(s):
    # Managed mirror instances may have no public host during setup.
    env = s.config.ENV_FILE
    return env.parent.parent == s.mirror_storage.ROOT and env.parent.name != "main"


def disk_state(s, host):
    """The latest reading as `exclusion` sees it: enough for a build, too little, or unknown."""
    free = disk_free_mib(s, host, True)
    return free if free is None else free >= BUILD_MIN_MIB


def exclusion(s, task, host, *, fresh=False):
    if task.get("status") != "queued" or task.get("kind") != "run" or not s.primary_site():
        return None
    if _mirror(s):
        return None
    num = s.machine_row(host)["num"]
    if num in deployment.NO_CODE_FAILOVER and task.get("stops"):
        kind = task.get("task_type") or s.dispatch.infer_task_type(
            task.get("title"), task.get("prompt"), task.get("repo"), task.get("push"))
        if kind == "coding":
            stops = task["stops"]
            if not isinstance(stops, list):
                stops = s._json_list(stops)
            for stop in stops:
                if not isinstance(stop, dict) or stop.get("reason") not in s.AVOID_HOST:
                    continue
                source = stop.get("host") or (s.accounting_host(stop.get("worker_id")) or {}).get("host")
                if source and source != host:
                    return "failover_excluded"
    # Read the physical sample again at claim time, independent of alarm hysteresis.
    free = disk_free_mib(s, host, fresh)
    if free is None and num not in deployment.REQUIRE_BUILD_SAMPLE:
        return None
    if free is not None and free >= BUILD_MIN_MIB:
        return None
    batch = None if fresh else console_batch.current()
    if batch.get(("build", task["id"], bool(task.get("prompt"))), lambda: requests_build(task.get("title"), task.get("prompt"))) if batch and task.get(
            "id") else requests_build(task.get("title"), task.get("prompt")):
        return "build_disk_pending" if free is None else "build_excluded"
    return None
