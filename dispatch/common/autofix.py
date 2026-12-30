"""one table for every capability error code — what the worker does by itself before it tries again,
and the numbered steps a person follows when that did not help.

The worker (worker/provision.py) handles a failing capability at most MAX_ATTEMPTS times (AGENT_RUNTIME_AUTOFIX_MAX,
default 3). Before each new try it runs the repair registered for the last failure's code (worker/runtime.repair:
delete a half-written or wrong download, rebuild a directory, switch to a tools directory this user owns, fetch the
repository again, ...), never the same install unchanged. After MAX_ATTEMPTS failures it stops ("需要手动处理") and
the admin page shows this table's steps for that code. A code whose `wait` is set (the external work disk is not
mounted) is not counted: the worker looks again every 10 minutes and the page says what it waits for.

Fields of an entry:
    reason   the cause, in plain words (shown after 「原因：」)
    repair   the worker's repair action (a key of worker/runtime.REPAIRS) or None (try again only)
    auto     what that repair does, in plain words (the receipt and the page)
    wait     set: an outside condition the worker waits for (not counted, no repair)
    manual   the code's own steps: [{"text": ..., "cmd": {"macos": ..., "linux": ..., "any": ...}}]; manual_steps()
             puts "open a terminal on <host>" before and "come back and click 重新检查" after them
    auto_fix False: trying again cannot help (go to manual at once)
Nothing here may hold a secret: steps are shown to admins and copied into terminals.
Placeholders: {host} {repo} {path} (the path the failure names) {tools} (the worker's tools directory) {item}.
"""
import os
import re
from typing import Optional

ENV_MAX = "AGENT_RUNTIME_AUTOFIX_MAX"
DEFAULT_MAX = 3


def max_attempts() -> int:
    try:
        return max(1, min(int(os.environ.get(ENV_MAX) or DEFAULT_MAX), 20))
    except ValueError:
        return DEFAULT_MAX


MAX_ATTEMPTS = max_attempts()

RESTART = {"macos": 'launchctl kickstart -k "gui/$(id -u)/$(launchctl list | awk \'/com.sampleproject.agent-runtime.worker/{print $3; exit}\')"',
           "linux": "systemctl --user restart 'agent-runtime-worker-*.service'"}
LOGS = {"macos": "tail -n 200 ~/agent-runtime/logs/worker.log",
        "linux": "journalctl --user -u 'agent-runtime-worker-*' -n 200 --no-pager"}
NET = lambda host: {"any": f"curl -sSI https://{host} | head -1"}   # noqa: E731

SANDBOX_INSTALL = {"text": "安装两个组件（会要求输入这台机器的登录密码）。不是 Ubuntu / Debian 的，用系统自己的软件管理器装同名软件",
                   "text_en": "Install the two tools (it asks for this machine's login password). On a system other than "
                              "Ubuntu / Debian, install the same names with its own package manager",
                   "cmd": {"any": "sudo apt-get install -y bubblewrap socat"}}

FIXES: dict[str, dict] = {
    # 示例工位 12-22: the tools live on sampleproject, a disk image on the external disk MOVESPEED, not attached. Not a
    # failed program (not counted as one); its own repair, attaching that image, is tried at most 3 times.
    "TOOLS_DIR_UNAVAILABLE": {
        "reason": "工具所在的盘 {volume} 没有挂上", "repair": "attach_volume", "not_counted": True,
        "auto": "在已挂载的外接盘里找同名磁盘映像（{volume}.sparsebundle / .dmg，3 层以内），找到就用 hdiutil 挂上再重试；"
                "盘一出现自动继续安装，不用点",
        "manual_fn": "volume", "manual": [{"text": "(volume)"}]},
    "TOOLS_DIR_NO_PERMISSION": {
        "reason": "工具目录没有写权限", "repair": "user_tools_dir",
        "auto": "在工作目录所在的盘上新建一个属于本用户的工具目录（tools-<用户名>），以后装到那里",
        "manual": [{"text": "把工具目录交还给运行 worker 的用户（会要求输入这台电脑的登录密码）",
                    "cmd": {"any": 'sudo chown -R "$(whoami)" "{path}"'}},
                   {"text": "确认现在能写入（显示「可以写入」才算好）",
                    "cmd": {"any": 'touch "{path}/.ar-write-test" && rm "{path}/.ar-write-test" && echo 可以写入'}}]},   # i18n-skip
    "TOOLS_DISK_FULL": {
        "reason": "工作盘空间不够", "repair": "clean_downloads", "auto": "删掉下载残留和没装完的目录后再试",
        "manual": [{"text": "看工作盘还剩多少空间（Avail 一列）", "cmd": {"any": 'df -h "{tools}"'}},
                   {"text": "在这台机器上清出至少 2 GB 空间（例如清空废纸篓、删掉不用的大文件）"}]},
    # 示例工位 12-22: upstream re-uploaded micromamba 2.10.0-0 under the same names; the pinned sha256 was the old file's.
    # Trying again cannot help: one fresh download, then it needs a new worker version (never a hand install).
    "RUNTIME_CHECKSUM_MISMATCH": {
        "reason": "下载的文件与官方校验值不一致", "repair": "clean_downloads", "max_tries": 2,
        "auto": "删掉已下载的文件重新下载并再校验一次；仍不符就转手动（上游换了文件，要升级执行器）",
        "manual_text": "{reason}，重新下载 1 次仍不符（多为上游换了文件），需要手动处理",
        "frame": False,
        "manual": [{"text": "这是上游文件变更（{detail}）：在这台机器上手工安装解决不了，需要升级执行器版本"},
                   {"text": "请把这行信息发给管理员：本面板最下面「这一行的原文」"},
                   {"text": "管理员升级执行器后，回到终端池在这一行点「重新检查」"}]},
    "RUNTIME_DOWNLOAD_FAILED": {
        "reason": "下载失败", "repair": "clean_downloads", "auto": "删掉下载残留，重新下载",
        "manual": [{"text": "检查 github.com 连接，HTTP/2 200 或 302 表示正常。", "cmd": NET("github.com")},
                   {"text": "不通时检查网络、代理和防火墙"}]},
    "UV_MISSING": {
        "reason": "uv 没装上", "repair": "clean_downloads", "auto": "删掉下载残留，重新下载 uv",
        "manual": [{"text": "检查能不能连上 github.com", "cmd": NET("github.com")}]},
    "PYTHON_MISSING": {
        "reason": "没有够新的 Python", "repair": "clean_downloads", "auto": "删掉下载残留，用 uv 重新安装 Python",
        "manual": [{"text": "检查能不能连上 github.com（Python 从那里下载）", "cmd": NET("github.com")}]},
    "ENV_BUILD_FAILED": {
        "reason": "引擎环境没建成", "repair": "rebuild_env",
        "auto": "删掉没建完的环境，重新取仓库代码（含引用到的同仓库文件），再重建",
        "manual": [{"text": "检查能不能连上 pypi.org（环境里的包从那里下载）", "cmd": NET("pypi.org/simple/")},
                   {"text": "把本页这一行的文字（含 ENV_BUILD_FAILED 后面的原因）发给管理员"}]},
    "ENGINE_PREFLIGHT_FAILED": {
        "reason": "引擎自检没通过", "repair": None, "auto_fix": False, "auto": "不自动重试（重装解决不了）",
        "manual": [{"text": "安装 ffmpeg",
                    "cmd": {"macos": "brew install ffmpeg", "linux": "sudo apt-get install -y ffmpeg"}}]},
    "BLENDER_MISSING": {
        "reason": "Blender 没装上", "repair": "clean_downloads", "auto": "删掉下载残留，重新下载官方便携版 Blender",
        "manual": [{"text": "检查能不能连上 download.blender.org", "cmd": NET("download.blender.org")}]},
    "BLENDER_TOO_OLD": {
        "reason": "Blender 版本太旧", "repair": "clean_downloads", "auto": "改装官方便携版 Blender 3.6",
        "manual": [{"text": "看看是哪个旧 Blender", "cmd": {"any": "which blender; blender --version | head -1"}},
                   {"text": "卸掉它（或删掉 worker 环境文件里的 sampleproject_BLENDER），然后重启 worker", "cmd": RESTART}]},
    "BLENDER_RENDER_FAILED": {
        "reason": "Blender 试渲染失败", "repair": None, "auto_fix": False, "auto": "不自动重试（缺系统库，重装解决不了）",
        "manual": [{"text": "装 Blender 需要的系统库",
                    "cmd": {"linux": "sudo apt-get install -y libxi6 libxxf86vm1 libxfixes3 libxrender1 libgl1 libxkbcommon0 libsm6",
                            "macos": "xattr -dr com.apple.quarantine \"{tools}/blender\""}}]},
    "AGE_MISSING": {
        "reason": "age 没装上", "repair": "clean_downloads", "auto": "删掉下载残留，重新下载 age",
        "manual": [{"text": "直接装 age", "cmd": {"macos": "brew install age", "linux": "sudo apt-get install -y age"}}]},
    "TESSERACT_MISSING": {
        "reason": "缺 tesseract（含中英文语言包）", "repair": "rebuild_tesseract",
        "auto": "清掉没装完的 tesseract 和缓存，按 brew / apt-get / conda-forge 重新安装",
        "manual": [{"text": "直接装 tesseract 和中英文语言包",
                    "cmd": {"macos": "brew install tesseract tesseract-lang",
                            "linux": "sudo apt-get install -y tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim"}}]},
    "TESSERACT_INSTALL_FAILED": {
        "reason": "tesseract 安装失败", "repair": "rebuild_tesseract",
        "auto": "清掉没装完的 tesseract、micromamba 安装包和缓存，重新安装",
        "manual": [{"text": "直接装 tesseract 和中英文语言包",
                    "cmd": {"macos": "brew install tesseract tesseract-lang",
                            "linux": "sudo apt-get install -y tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim"}}]},
    "WHISPER_MODEL_MISSING": {
        "reason": "缺 whisper 模型", "repair": "clean_downloads",
        "auto": "从 huggingface.co/ggerganov/whisper.cpp 下载 ggml-base.bin（约 141 MB，校验大小和 sha256）到工作盘的工具目录",
        "manual": [{"text": "手工下载模型到工作盘（约 141 MB）",
                    "cmd": {"any": 'mkdir -p "{tools}/models" && curl -fL -o "{tools}/models/ggml-base.bin" '
                                   'https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin'}},
                   {"text": "核对校验值，应为 60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe",
                    "cmd": {"macos": 'shasum -a 256 "{tools}/models/ggml-base.bin"',
                            "linux": 'sha256sum "{tools}/models/ggml-base.bin"'}}]},
    "RUNTIME_UNSUPPORTED_PLATFORM": {
        "reason": "这台机器没有官方便携包", "repair": None, "auto_fix": False, "auto": "不自动重试（没有可装的包）",
        "manual": [{"text": "按该软件官网说明手工安装到这台机器（装在 PATH 能找到的位置）"}]},
    # 命令隔离 (worker/isolation.py; server/isolation.py shows these steps in both languages)
    "SANDBOX_TOOLS_MISSING": {
        "reason": "缺少命令隔离的组件", "repair": None, "auto": "有免密 sudo 时用 apt-get 安装 bubblewrap 和 socat",
        "manual": [SANDBOX_INSTALL]},
    "SANDBOX_MANUAL_INSTALL": {
        "reason": "缺少命令隔离的组件，不能自动安装", "repair": None, "auto_fix": False,
        "auto": "不自动安装（没有免密 sudo，或没有 apt-get）", "manual": [SANDBOX_INSTALL]},
    "SANDBOX_INSTALL_FAILED": {
        "reason": "命令隔离的组件没装上", "repair": None, "auto": "更新软件列表后重新安装", "manual": [SANDBOX_INSTALL]},
    "SANDBOX_USERNS_RESTRICTED": {
        "reason": "Ubuntu 的默认安全设置不让 bubblewrap 启动", "repair": None, "auto_fix": False,
        "auto": "不自动处理（不改系统安全设置）",
        "manual": [{"text": "只给 bubblewrap 放行。Ubuntu 24.04 起默认不让普通程序建立隔离环境；这条命令只加一份给 bubblewrap "
                            "的规则，不关闭整机的保护",
                    "text_en": "Allow bubblewrap only. Since Ubuntu 24.04, ordinary programs may not create an isolated "
                               "environment. This adds one rule for bubblewrap and leaves the system protection on",
                    "cmd": {"any": "printf '%s\\n' 'abi <abi/4.0>,' 'include <tunables/global>' "
                                   "'profile bwrap /usr/bin/bwrap flags=(unconfined) {' '  userns,' '}' "
                                   "| sudo tee /etc/apparmor.d/bwrap && sudo systemctl reload apparmor"}}]},
    "SANDBOX_USERNS_DISABLED": {
        "reason": "系统或容器不允许普通用户建立隔离环境", "repair": None, "auto_fix": False,
        "auto": "不自动处理（不改系统安全设置）",
        "manual": [{"text": "看是哪一项关着（max_user_namespaces 为 0，或 unprivileged_userns_clone 为 0）",
                    "text_en": "See which setting is off (max_user_namespaces or unprivileged_userns_clone is 0)",
                    "cmd": {"any": "sysctl user.max_user_namespaces kernel.unprivileged_userns_clone"}},
                   {"text": "把输出发给这台机器的管理员，由管理员决定要不要放开；在容器里要改容器的启动设置",
                    "text_en": "Send the output to whoever manages this machine. They decide whether to allow it. "
                               "In a container, its start settings have to change"}]},
    "SANDBOX_START_FAILED": {
        "reason": "命令隔离启动失败", "repair": None, "auto_fix": False, "auto": "不自动重试（重装解决不了）",
        "manual": [{"text": "看启动时报什么错，把输出发给管理员", "text_en": "See the error and send the output to your administrator",
                    "cmd": {"any": "socat -V | head -2; bwrap --unshare-user --unshare-net --unshare-pid --ro-bind / / "
                                   "--dev /dev --proc /proc true; echo $?"}}]},
    "SANDBOX_LEAKS": {
        "reason": "命令隔离没有拦住目录外的文件或网络", "repair": None, "auto_fix": False, "auto": "不自动重试（重装解决不了）",
        "manual": [{"text": "把这一行发给管理员", "text_en": "Send this line to your administrator"}]},
    "SANDBOX_UNSUPPORTED": {
        "reason": "这个系统上没有隔离组件", "repair": None, "auto_fix": False, "auto": "不自动重试（没有可装的包）",
        "manual": [{"text": "把这一行发给管理员。macOS 自带 sandbox-exec，缺了多半是系统不完整",
                    "text_en": "Send this line to your administrator. macOS ships sandbox-exec, so without it the system is incomplete"}]},
    "INSTALL_INTERRUPTED": {
        "reason": "上次安装被 worker 重启打断", "repair": "clean_downloads", "auto": "删掉上次没装完的残留，重新安装",
        "manual": []},
}

GENERIC = [{"text": "重启 worker", "cmd": RESTART},
           {"text": "看 worker 日志最后 200 行，找 provision 或 self-check 开头的那几行", "cmd": LOGS},
           {"text": "把本页这一行的文字（含错误码）和日志里那几行发给管理员"}]


def entry(code: Optional[str]) -> dict:
    return FIXES.get(code or "") or {}


def has_steps(code: Optional[str]) -> bool:
    return bool(entry(code).get("manual"))


def reason(code: Optional[str], **ctx) -> str:
    r = entry(code).get("reason") or (code or "未知原因")
    r = re.sub(r" ?\{(\w+)\} ?", lambda m: "" if not ctx.get(m.group(1)) else m.group(0), r)   # unknown: left out
    return re.sub(r"\{(\w+)\}", lambda m: str(ctx[m.group(1)]), r)


def auto_fix(code: Optional[str]) -> bool:
    """Whether trying again (after the repair) can help."""
    return entry(code).get("auto_fix", True)


def waits(code: Optional[str]) -> bool:
    return bool(entry(code).get("wait"))


def not_counted(code: Optional[str]) -> bool:
    """Not a failed program: the install's own count stays; only the code's repair is counted."""
    return bool(entry(code).get("not_counted") or entry(code).get("wait"))


def _fill(text: str, ctx: dict) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: str(ctx.get(m.group(1)) or {"tools": "<工具目录>", "path": "<目录>"}
                                             .get(m.group(1), m.group(0))), text)


def _cmd(c: Optional[dict], os_name: Optional[str], ctx: dict) -> Optional[dict]:
    """{"cmd": one command} for a known OS, else {"cmds": {os: command}} (macOS / Linux both shown)."""
    if not c:
        return None
    if "any" in c:
        return {"cmd": _fill(c["any"], ctx)}
    if os_name in c:
        return {"cmd": _fill(c[os_name], ctx)}
    return {"cmds": {k: _fill(v, ctx) for k, v in c.items()}}


def volume_steps(host: str, os_name: Optional[str], volume: Optional[str], image: Optional[str],
                 path: Optional[str], why: Optional[str]) -> list[dict]:
    """TOOLS_DIR_UNAVAILABLE: the disk the tools are on. Names come from what the machine found, never fixed."""
    vol = volume or (os.path.basename(path.rstrip("/")) if path else "工作盘")
    if image:
        parts = [x for x in image.split("/") if x]
        disk = parts[1] if len(parts) > 2 and parts[0] == "Volumes" else os.path.dirname(image)
        where = " → ".join([disk, *parts[2:-1]]) if parts[:1] == ["Volumes"] else os.path.dirname(image)
        pw = "，按提示输入这个映像的口令" if why == "encrypted" else ""
        return [{"text": f"在 {host} 这台 Mac 上确认外接盘 {disk} 已插好"},
                {"text": f"打开访达，进 {where}，双击 {parts[-1]}{pw}", "cmd": f'hdiutil attach "{image}"'},
                {"text": f"桌面或访达边栏出现 {vol}"},
                {"text": "回到终端池，在这一行点「重新检查」"}]
    if (os_name or "").lower() in ("macos", "darwin", "mac") or (path or "").startswith("/Volumes/"):
        return [{"text": f"在 {host} 这台 Mac 上插好存放 {vol} 的外接盘（{vol} 本身是外接盘，或是外接盘里的 {vol}.sparsebundle / .dmg 磁盘映像）"},
                {"text": f"打开访达：{vol} 是磁盘映像就找到并双击它；是外接盘就确认已插好、访达里能看到"},
                {"text": f"桌面或访达边栏出现 {vol}"},
                {"text": "回到终端池，在这一行点「重新检查」"}]
    return [{"text": f"在 {host} 上插好名为 {vol} 的外接盘"},
            {"text": "确认它已挂上（能列出内容就说明挂上了）", "cmd": f'ls "{path or vol}"'},
            {"text": "回到终端池，在这一行点「重新检查」"}]


def manual_steps(code: Optional[str], host: str, os_name: Optional[str] = None, **ctx) -> dict:
    """The numbered steps for one failing capability: {"steps": [{"n", "text", "cmd"|"cmds"?}], "generic": bool}.
    os_name: "macos" | "linux" | None (unknown: both commands are given)."""
    ctx = {k: v for k, v in ctx.items() if v} | {"host": host}
    if entry(code).get("manual_fn") == "volume":
        steps = volume_steps(host, os_name, ctx.get("volume"), ctx.get("image"), ctx.get("path"), ctx.get("why"))
        for i, st in enumerate(steps, 1):
            st["n"] = i
        return {"steps": steps, "generic": False}
    if entry(code).get("frame") is False:
        what = re.split(r"[\s:]", str(ctx.get("detail") or ""))[0] or code     # the file it is about, nothing more
        steps = [{"text": _fill(st["text"], ctx | {"detail": what})} for st in entry(code)["manual"]]
        for i, st in enumerate(steps, 1):
            st["n"] = i
        return {"steps": steps, "generic": False}
    own = entry(code).get("manual") or []
    body = own + ([] if own else GENERIC)
    osn = "macos" if (os_name or "").lower() in ("macos", "darwin", "mac") else "linux" if (os_name or "").lower() in ("linux", "wsl") else None
    term = "Windows：在开始菜单打开 Ubuntu" if (os_name or "").lower() == "wsl" else "macOS：按 ⌘+空格 搜「终端」打开" if osn == "macos" else "Linux：按 Ctrl+Alt+T" if osn == "linux" \
        else "macOS：⌘+空格 搜「终端」；Linux：Ctrl+Alt+T"
    steps = [{"text": f"用 RustDesk 连上 {host}，以运行 worker 的那个用户登录"},
             {"text": f"打开终端（{term}）；下面带「复制」的命令，点「复制」后粘贴进终端回车"}]
    for s in body:
        one = {"text": _fill(s["text"], ctx)}
        one.update(_cmd(s.get("cmd"), osn, ctx) or {})
        steps.append(one)
    steps.append({"text": "返回本页并选择「重新检查」，自动修复次数将重置为 0。"})
    for i, s in enumerate(steps, 1):
        s["n"] = i
    return {"steps": steps, "generic": not own}


def codes_without_steps(codes) -> list[str]:
    """For the receipt: which of these error codes fall back to the generic steps."""
    return sorted({c for c in codes if c and not has_steps(c)})
