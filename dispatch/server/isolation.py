"""「命令隔离」 in words: the line in a machine's 能力 on 终端池 and the line in an order's detail, Chinese and English.
Dispatch checks failures reported by worker/isolation.py for protected jobs and local snapshot follow-ups.
The terminal page hides warnings on full-access machines where app.sandbox_used is false."""
import json
import re
from typing import Any, Optional

from common import autofix

ITEM = "isolation"
CODE = re.compile(r"^[A-Z][A-Z0-9_]{1,47}$")
STATES = ("on", "off", "refused", "trusted", "own", "unverified", "unknown")
WHY = re.compile(r"^[a-z, ]{1,60}$")       # the missing packages

REASON = {
    "SANDBOX_TOOLS_MISSING": ("缺少组件 {why}", "this machine lacks {why}"),
    "SANDBOX_MANUAL_INSTALL": ("缺少组件 {why}，无法自动安装", "this machine lacks {why} and cannot install that by itself"),
    "SANDBOX_INSTALL_FAILED": ("缺少组件 {why}，自动安装失败", "this machine lacks {why} and the automatic install failed"),
    "SANDBOX_USERNS_RESTRICTED": ("Ubuntu 默认安全设置阻止隔离组件启动", "Ubuntu's default security setting stops the isolation tool from starting"),
    "SANDBOX_USERNS_DISABLED": ("系统或容器禁止普通用户创建隔离环境", "this system or container does not let ordinary users create an isolated environment"),
    "SANDBOX_START_FAILED": ("隔离组件启动失败", "the isolation tool failed to start"),
    "SANDBOX_LEAKS": ("隔离未生效，仍可访问目录外的文件或网络", "it started, but did not block outside files or the network"),
    "SANDBOX_UNSUPPORTED": ("当前系统无可用隔离组件", "this system has no isolation tool"),
}
IMPACT = {
    "off": ("未启用完全访问的项目仍可通过命令访问本机其他文件。",
            "When a project without full access runs commands on this machine, they can reach other files on it."),
    "refused": ("未启用完全访问的项目无法在本机执行 Claude 命令。",
                "When a project without full access uses Claude on this machine, its commands are refused and do not run."),
}
TASK = {
    "on": ("已隔离", "Isolated"),
    "off": ("未隔离，命令可访问本机其他文件", "Not isolated. Commands could reach other files on this machine"),
    "refused": ("隔离启动失败，Claude 命令被拒绝", "Isolation could not start. Claude's commands are refused"),
    "trusted": ("已启用完全访问，任务未隔离", "Not isolated. This task ran with full access"),
    "own": ("使用 Codex 内置隔离", "Codex's own isolation"),
    "unverified": ("隔离由执行器管理，尚未核实", "Left to the executor, not verified"),
    "unknown": ("启动时无环境检查结果", "Not known. The machine had no check result when the task started"),
}


def protected_job(task: dict) -> bool:
    """Tasks that must stay isolated even on a full-access project."""
    return bool(task.get("local_snapshot") or task.get("controller_job") or task.get("internal_job") == "answer")


def reason(code: Optional[str], why: Optional[str]) -> Optional[tuple[str, str]]:
    pair = REASON.get(code or "")
    if not pair:
        return None
    names = why if isinstance(why, str) and WHY.match(why) else None
    return (pair[0].format(why=names.replace(", ", "、") if names else "bubblewrap / socat"),
            pair[1].format(why=names.replace(", ", " and ") if names else "bubblewrap / socat"))


def steps(code: str, missing: Optional[str], host: str) -> list[dict]:
    """Numbered steps, both languages. A machine Ubuntu restricts gets its permission first, the tools second:
    the other way round every command would be refused in between."""
    own = list(autofix.entry(code).get("manual") or [])
    if code.startswith("SANDBOX_USERNS_") and missing:
        own += autofix.entry("SANDBOX_TOOLS_MISSING")["manual"]
    out = [{"text": f"使用 RustDesk 连接 {host}，在终端中粘贴并执行以下命令。",
            "text_en": f"Connect to {host} with RustDesk and open a terminal. Copy each command below, paste it and press Enter"}]
    for s in own:
        cmd = s.get("cmd") or {}
        cmd = cmd.get("any") or cmd.get("linux")
        out.append({"text": s["text"], "text_en": s["text_en"], **({"cmd": cmd} if cmd else {})})
    out.append({"text": "返回此页，选择「重新检查」。", "text_en": "Come back here and click “Check again”"})
    return [{"n": i, **s} for i, s in enumerate(out, 1)]


def machine_view(caps: Optional[dict], host: str) -> Optional[dict]:
    """The machine's line, or None when its worker does not report it (older code, no check yet)."""
    r = ((caps or {}).get("items") or {}).get(ITEM)
    if not isinstance(r, dict):
        return None
    if r.get("ok"):
        return {"state": "on", "text": "命令隔离正常", "text_en": "Command isolation: working"}
    inst = r.get("install") or {}
    code = r.get("code") or ""
    if code == "SANDBOX_TOOLS_MISSING" and inst.get("state") == "failed" and inst.get("code") in (
            "SANDBOX_MANUAL_INSTALL", "SANDBOX_INSTALL_FAILED"):
        code = inst["code"]         # a later check only sees that they are missing
    why = reason(code, r.get("why"))
    state = {"outside": "off", "refused": "refused"}.get(r.get("effect"))
    if not (why and state):
        return {"state": "unknown", "code": code, "text": "命令隔离状态未知，将自动重试",
                "text_en": "Command isolation: not determined, it will be checked again", "recheck": True}
    busy = inst.get("state") == "installing"
    return {"state": state, "code": code, "detail": r.get("detail"), "installing": busy, "recheck": not busy,
            "text": f"命令隔离未生效：{why[0]}" + ("，正在自动安装" if busy else ""),
            "text_en": f"Command isolation: not in effect, because {why[1]}" + (". Installing now" if busy else ""),
            "impact": IMPACT[state][0], "impact_en": IMPACT[state][1],
            "steps": [] if busy else steps(code, r.get("why"), host)}


def clean(d: Any) -> Optional[dict]:
    """`isolation` of an order's `started` event, reduced to known values."""
    if not isinstance(d, dict) or d.get("state") not in STATES:
        return None
    out = {"state": d["state"]}
    if isinstance(d.get("code"), str) and CODE.match(d["code"]):
        out["code"] = d["code"]
    if isinstance(d.get("why"), str) and WHY.match(d["why"]):
        out["why"] = d["why"]
    return out


def task_view(stored: Any) -> Optional[dict]:
    """The stored value of an order with its words, or None (older worker, not started)."""
    try:
        d = clean(json.loads(stored) if isinstance(stored, str) else stored)
    except ValueError:
        d = None
    if d is None:
        return None
    zh, en = TASK[d["state"]]
    why = reason(d.get("code"), d.get("why")) if d["state"] in ("off", "refused") else None
    return d | {"text": zh + (f"（{why[0]}）" if why else ""), "text_en": en + (f" ({why[1]})" if why else "")}
