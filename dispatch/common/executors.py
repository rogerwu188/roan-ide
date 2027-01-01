"""Display and capacity metadata only. Registration never enables an executor."""

EXECUTOR_NAMES = {"claude_code": "Claude", "codex": "Codex", "gemini": "Gemini"}
CLOUD_PLATFORMS = {"BEDROCK": "AWS Bedrock", "VERTEX": "Google Vertex AI", "FOUNDRY": "Microsoft Foundry"}
DEFAULT_SLOTS = {"claude_code": 5, "codex": 5, "gemini": 1}

# The vendor's own install command and the sign-in, run by the person in a terminal of that machine (macOS and Linux:
# https://antigravity.google/docs/getting-started/?tab=cli). It also updates an older agy.
AGY_INSTALL = "curl -fsSL https://antigravity.google/cli/install.sh | bash"
AGY_LOGIN = "agy login"

# Only these fixed codes cross the worker boundary. Raw CLI messages never reach the page.
GEMINI_SETUP_HINTS = {
    "owner_required": "未启用，请在「接入订阅账号」中确认。",
    "account": "请检查账号类型和终端环境。",
    "usage_failed": "用量查询失败，请检查 agy 版本和账号权限。",
    "usage_format": "无法识别官方用量格式，请运行 python -m worker.gemini 检查环境。",
}

PROBE_AUTH = "未登录或登录已失效"
PROBE_MISSING = "找不到命令 {0}"
PROBE_EXIT = "退出码 {0}"
WAIT_TIMEOUT = "自检已启动，等待结果超时"
STARTUP_SILENCE_S = 180
STARTUP_LABEL = "启动无响应，暂停接收任务"


def startup_blocked(timeouts, silent_s):
    return timeouts >= 2 or (timeouts == 1 and silent_s >= STARTUP_SILENCE_S)
