#!/usr/bin/env bash
# Copyright (c) 2026 3 Body Labs. PolyForm Noncommercial 1.0.0: https://polyformproject.org/licenses/noncommercial/1.0.0
# Agent Runtime worker installer.
#   Linux: user-level systemd unit   agent-runtime-worker-<name>.service
#   macOS: user-level LaunchAgent    com.sampleproject.agent-runtime.worker.<name>   (NOT yet tested on a real Mac)
#
# The install dir is the checkout this script lives in (<dir>/deploy/install-worker.sh).
# Several instances on one machine = several checkouts + distinct --name (+ distinct --env-file).
# Safe to run again: it updates the env file, venv and service in place.
#
# Install:   deploy/install-worker.sh --server https://HOST --name NAME [--token-file F | --token T]
# Protect:   deploy/install-worker.sh --protect --name NAME   (existing Linux worker: memory protection, no restart)
# Uninstall: deploy/install-worker.sh --uninstall --name NAME [--env-file F] [--purge]
set -euo pipefail

case "${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}" in
  zh*) install_zh=1 ;;
  *) install_zh=0; export LC_ALL=C ;;
esac
msg() {
  if [ "$install_zh" = 1 ]; then printf '%s\n' "$2"; else printf '%s\n' "$1"; fi
}
say() { msg "[install-worker] $1" "[install-worker] $2"; }
die() { msg "[install-worker] ERROR: $1" "[install-worker] 错误：$2" >&2; exit 1; }

usage() {
  if [ "$install_zh" = 1 ]; then
    cat <<'EOF'
安装必填项
  --server URL        站点地址。仅 127.0.0.1 和 localhost 可用 HTTP，其余请用 HTTPS。
  --name NAME         终端名，可用英文字母、数字、点、下划线和短横线。
  --enroll CODE       在「终端池」选择「添加终端」获取一次性登记码，用来换取工位令牌。
                      也可使用 AGENT_RUNTIME_ENROLL_CODE 或 --enroll-file FILE。
  已有工位令牌时，可用 --token-file FILE（纯令牌或含 AGENT_RUNTIME_WORKER_TOKEN 的配置文件）、
  --token TOKEN 或 AGENT_RUNTIME_WORKER_TOKEN。也可按提示输入，输入时不显示。
可选项
  --env-file FILE     配置文件，默认 ~/.config/agent-runtime/env
  --work-root DIR     工作目录，默认 ~/agent-runtime-work
  --max-concurrency N 并发数，默认 2
  --adapters LIST     默认 claude_code,codex，仅使用 PATH 中可找到的工具。
  --python BIN        指定 Python 3.10 或更高版本。默认依次查找 PATH 中的 python3.13、
                      3.12、3.11、3.10、~/.local/share/uv/python/*/bin/python3 和 python3。
  --print-python      仅显示将使用的 Python，然后退出。
  --auto-upgrade      由 /install/worker.sh 启用。站点安装包更新后自动升级，Git 工作目录除外。
  --install-dir DIR   从指定目录安装和运行，默认使用本脚本所在的项目目录，可分别安装多个工位。
  --with-rustdesk     在 Linux 上从 GitHub 安装最新版 RustDesk，供远程协助使用。
                      不设置远程密码。安装失败不影响工位。
现有工位
  --protect --name NAME  在 Linux 上启用内存保护。服务不会重启，正在运行的任务不受影响。
卸载
  --uninstall --name NAME [--env-file FILE] [--install-dir DIR] [--purge]
  加上 --purge 会同时删除安装目录。
EOF
    return
  fi
  cat <<'EOF'
Required (install): --server URL       https://... (http only for 127.0.0.1/localhost)
                    --name NAME        machine/instance name, [A-Za-z0-9._-]
                    --enroll CODE      one-time enrollment code from /admin (Terminals > Add terminal); traded with the
                                       server for the worker token (also env AGENT_RUNTIME_ENROLL_CODE,
                                       or --enroll-file FILE holding the code)
                    or the worker token itself via --token-file FILE (plain token, or an env file with
                    AGENT_RUNTIME_WORKER_TOKEN=...), --token TOKEN, env AGENT_RUNTIME_WORKER_TOKEN,
                    or typed at the prompt (hidden)
Optional:           --env-file FILE     default ~/.config/agent-runtime/env
                    --work-root DIR     default ~/agent-runtime-work
                    --max-concurrency N default 2
                    --adapters LIST     default claude_code,codex (only those found on PATH are used)
                    --python BIN        Python >= 3.10 to use; default: the first >= 3.10 of
                                        python3.13/3.12/3.11/3.10 on PATH,
                                        ~/.local/share/uv/python/*/bin/python3, python3
                    --print-python      only show which Python would be used, then exit
                    --auto-upgrade      (set by /install/worker.sh) the worker replaces its own code
                                        from the server's /install/worker.tar.gz when the server's
                                        package changes; never for a git checkout
                    --install-dir DIR   checkout to install from/run (default: the checkout this
                                        script is in); lets one script install several instances
                    --with-rustdesk     also install RustDesk (remote desktop, for an engineer to get
                                        into this machine): Linux only, the .deb of the latest
                                        github.com/rustdesk/rustdesk release; a failure never stops
                                        the worker install. No RustDesk password is set.
Existing worker:    --protect --name NAME   (Linux) add the memory protection to an installed worker's
                    service; restarts nothing, running orders go on
Uninstall:          --uninstall --name NAME [--env-file FILE] [--install-dir DIR]
                    [--purge  (also delete the install dir)]
EOF
}

SERVER="" NAME="" TOKEN="${AGENT_RUNTIME_WORKER_TOKEN:-}" TOKEN_FILE=""
ENV_FILE="$HOME/.config/agent-runtime/env" WORK_ROOT="" MAXC="2" ADAPTERS="" PY_ARG="${PYTHON:-}" PY=""
UNINSTALL=0 PROTECT=0 PURGE=0 INSTALL_DIR_ARG="" ENROLL="${AGENT_RUNTIME_ENROLL_CODE:-}" PRINT_PYTHON=0 AUTO_UPGRADE=0
WITH_RUSTDESK=0
unset AGENT_RUNTIME_ENROLL_CODE  # keep the code out of child processes such as pip
while [ $# -gt 0 ]; do
  case "$1" in
    --enroll|--enroll-file|--install-dir|--server|--name|--token|--token-file|--env-file|--work-root|--max-concurrency|--adapters|--python)
      [ $# -gt 1 ] || die "Missing value for $1" "请为 $1 提供参数。" ;;
  esac
  case "$1" in
    --enroll) ENROLL="$2"; shift 2 ;;
    --enroll-file) [ -r "$2" ] || { msg "Cannot read --enroll-file $2" "无法读取登记码文件 $2。" >&2; exit 2; }
                   ENROLL="$(tr -d '[:space:]' < "$2")"; shift 2 ;;
    --install-dir) INSTALL_DIR_ARG="$2"; shift 2 ;;
    --server) SERVER="$2"; shift 2 ;;
    --name) NAME="$2"; shift 2 ;;
    --token) TOKEN="$2"; shift 2 ;;
    --token-file) TOKEN_FILE="$2"; shift 2 ;;
    --env-file) ENV_FILE="$2"; shift 2 ;;
    --work-root) WORK_ROOT="$2"; shift 2 ;;
    --max-concurrency) MAXC="$2"; shift 2 ;;
    --adapters) ADAPTERS="$2"; shift 2 ;;
    --python) PY_ARG="$2"; shift 2 ;;
    --print-python) PRINT_PYTHON=1; shift ;;
    --auto-upgrade) AUTO_UPGRADE=1; shift ;;
    --with-rustdesk) WITH_RUSTDESK=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --protect) PROTECT=1; shift ;;
    --purge) PURGE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) msg "Unknown option: $1" "未知选项：$1" >&2; usage >&2; exit 2 ;;
  esac
done

# version "X.Y.Z" of a python binary, empty if it does not run
py_version() {
  "$1" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null || true
}
py_ok() {  # "X.Y.Z" >= 3.10 ?
  local major minor
  IFS=. read -r major minor _ <<<"$1"
  [[ "$major" =~ ^[0-9]+$ && "$minor" =~ ^[0-9]+$ ]] || return 1
  [ "$major" -gt 3 ] || { [ "$major" -eq 3 ] && [ "$minor" -ge 10 ]; }
}
# --python / $PYTHON: use exactly that one. Otherwise the first >= 3.10 of python3.13, 3.12, 3.11,
# 3.10 on PATH, then ~/.local/share/uv/python/*/bin/python3, then python3 (macOS python3 is often 3.9).
pick_python() {
  local c v found=""
  if [ -n "$PY_ARG" ]; then
    command -v "$PY_ARG" >/dev/null 2>&1 || die "$PY_ARG not found (need Python >= 3.10)" "找不到 $PY_ARG。需要 Python 3.10 或更高版本。"
    v="$(py_version "$PY_ARG")"
    py_ok "$v" || die "$PY_ARG is ${v:-not runnable}; need Python >= 3.10" "$PY_ARG 的版本为 ${v:-无法运行}。需要 Python 3.10 或更高版本。"
    PY="$(command -v "$PY_ARG")"
    say "using Python $v: $PY (given)" "使用指定的 Python $v：$PY"
    return
  fi
  local cands=() tried=()
  for c in python3.13 python3.12 python3.11 python3.10; do
    command -v "$c" >/dev/null 2>&1 && cands+=("$(command -v "$c")")
  done
  for c in "$HOME"/.local/share/uv/python/*/bin/python3; do
    [ -x "$c" ] && cands+=("$c")
  done
  command -v python3 >/dev/null 2>&1 && cands+=("$(command -v python3)")
  for c in "${cands[@]+"${cands[@]}"}"; do
    v="$(py_version "$c")"
    if py_ok "$v"; then found="$c"; break; fi
    tried+=("$c=${v:-?}")
  done
  [ -n "$found" ] || die "no Python >= 3.10 found (tried: ${tried[*]:-none}). Install one or pass --python BIN." \
      "找不到 Python 3.10 或更高版本。已尝试 ${tried[*]:-无}。请安装或用 --python 指定路径。"
  PY="$found"
  say "using Python $v: $PY" "使用 Python $v：$PY"
}

[ -n "$NAME" ] || die "--name is required" "请用 --name 指定终端名。"
if [ "$PRINT_PYTHON" = 1 ]; then pick_python; exit 0; fi   # self-test hook: only resolve the python
[[ "$NAME" =~ ^[A-Za-z0-9._-]{1,40}$ ]] || die "Use only letters, digits, dots, underscores and hyphens for --name (max 40)." \
    "终端名最多 40 个字符，只能用英文字母、数字、点、下划线和短横线。"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -n "$INSTALL_DIR_ARG" ]; then
  [ -d "$INSTALL_DIR_ARG" ] || die "--install-dir $INSTALL_DIR_ARG does not exist" "安装目录 $INSTALL_DIR_ARG 不存在。"
  INSTALL_DIR="$(cd "$INSTALL_DIR_ARG" && pwd)"
  [ -f "$INSTALL_DIR/ar.py" ] || die "No ar.py in $INSTALL_DIR. Choose an agent-runtime directory." \
      "$INSTALL_DIR 中没有 ar.py。请选择 agent-runtime 项目目录。"
else
  INSTALL_DIR="$SCRIPT_DIR"
fi
[ -f "$INSTALL_DIR/ar.py" ] || die "run this script from inside an agent-runtime checkout" "请在 agent-runtime 项目目录中运行此脚本。"
VENV="$INSTALL_DIR/.venv"
OS="$(uname -s)"
# WSL puts the Windows PATH behind the Linux one. The worker must never pick up a Windows codex, claude, git or python.
IS_WSL=0
if grep -qi microsoft "${AGENT_RUNTIME_OSRELEASE:-/proc/sys/kernel/osrelease}" 2>/dev/null; then
  IS_WSL=1
  PATH="$(printf '%s' "$PATH" | tr ':' '\n' | grep -v '^/mnt/' | paste -sd: -)"
  export PATH
fi
case "$OS" in
  Linux)  UNIT="agent-runtime-worker-$NAME.service"; UNIT_PATH="$HOME/.config/systemd/user/$UNIT" ;;
  Darwin) LABEL="com.sampleproject.agent-runtime.worker.$NAME"; PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
          LOG_DIR="$INSTALL_DIR/logs" ;;
  *) die "unsupported OS: $OS" "不支持此系统：$OS" ;;
esac

# name recorded in an env file (default instance name is "worker"); empty if the file is absent
env_name() {
  [ -f "$1" ] || { echo ""; return; }
  local n; n="$(sed -n 's/^AGENT_RUNTIME_WORKER_NAME=//p' "$1" | tail -n 1)"
  echo "${n:-worker}"
}

# Memory protection as a drop-in, the same for a new install and --protect.
write_protection() {
  mkdir -p "$UNIT_PATH.d"
  {
    printf '[%s]\n' Service
    echo '# One order ended by the OOM killer must not stop the worker and every other order (default: stop).'
    echo 'OOMPolicy=continue'
    echo '# common/shield.py keeps the worker and its orders in separate cgroups.'
    echo 'Delegate=memory'
    echo '# cpu / io: the worker (preparation, heartbeat, push) before its orders. Not available to a user unit: ignored.'
    echo 'Delegate=cpu io'
    echo 'Environment=AGENT_RUNTIME_CGROUP_SPLIT=1'
    echo 'MemoryMin=512M'
  } > "$UNIT_PATH.d/10-memory-protection.conf"
  # As on upgrade, try the user slice and only the three local system parents.
  # The worker retries and reports the actual kernel values on its first check.
  if [ -x "$VENV/bin/python" ]; then
    "$VENV/bin/python" -I - "$INSTALL_DIR" "$IS_WSL" <<'PYEOF' || true
import sys
sys.path.insert(0, sys.argv[1])
from common import shield
from worker.machine_type import release_timer_installed
shield.install_parents(release_timer_installed(), sys.argv[2] == "1")
PYEOF
  fi
}

stop_service() {
  if [ "$OS" = Linux ]; then
    if [ -f "$UNIT_PATH" ]; then
      systemctl --user disable --now "$UNIT" >/dev/null 2>&1 || true
      rm -f "$UNIT_PATH" "$UNIT_PATH.d/10-memory-protection.conf"
      rmdir "$UNIT_PATH.d" 2>/dev/null || true
      systemctl --user daemon-reload
      say "removed systemd unit $UNIT" "已移除 systemd 服务 $UNIT。"
    fi
  else
    launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
    if [ -f "$PLIST" ]; then rm -f "$PLIST"; say "removed LaunchAgent $LABEL" "已移除 LaunchAgent $LABEL。"; fi
  fi
}

# ------------------------------------------------------------------ protect an installed worker
if [ "$PROTECT" = 1 ]; then
  [ "$OS" = Linux ] || die "--protect is for Linux with systemd. Macs do not need it." \
      "--protect 仅适用于使用 systemd 的 Linux。Mac 无需设置。"
  [ -f "$UNIT_PATH" ] || die "$UNIT is not installed for this user" "当前用户尚未安装 $UNIT。"
  write_protection
  systemctl --user daemon-reload
  say "Wrote $UNIT_PATH.d/10-memory-protection.conf. No services restarted." \
      "已写入 $UNIT_PATH.d/10-memory-protection.conf。服务未重启。"
  say "OOMPolicy=continue is active. Separate cgroups take effect at the next worker start or idle upgrade." \
      "OOMPolicy=continue 已生效。工位下次启动或空闲升级时将使用独立的控制组。"
  exit 0
fi

# ------------------------------------------------------------------ uninstall
if [ "$UNINSTALL" = 1 ]; then
  if [ "$PURGE" = 1 ]; then   # check before changing anything
    case "$INSTALL_DIR" in "$HOME"|"/"|"") die "refusing to purge $INSTALL_DIR" "为安全起见，无法删除 $INSTALL_DIR。" ;; esac
    if [ -n "$INSTALL_DIR_ARG" ] && [ "$INSTALL_DIR" = "$SCRIPT_DIR" ]; then
      die "Cannot delete $INSTALL_DIR. This script runs from there." "无法删除 $INSTALL_DIR。本脚本正在此目录中运行。"
    fi
  fi
  stop_service   # first, so the worker cannot re-register after we deregister it
  if [ "$(env_name "$ENV_FILE")" = "$NAME" ]; then
    if [ -x "$VENV/bin/python" ]; then
      AGENT_RUNTIME_ENV_FILE="$ENV_FILE" "$VENV/bin/python" "$INSTALL_DIR/ar.py" deregister \
        || say "Warning: Could not deregister the worker. It will appear offline." "警告：无法在站点注销工位。它会显示为离线。"
    fi
    rm -f "$ENV_FILE"
    say "removed env file $ENV_FILE" "已删除配置文件 $ENV_FILE。"
  elif [ -f "$ENV_FILE" ]; then
    say "Kept $ENV_FILE. It belongs to worker '$(env_name "$ENV_FILE")'." "已保留配置文件 $ENV_FILE。它属于工位「$(env_name "$ENV_FILE")」。"
  fi
  if [ "$PURGE" = 1 ]; then
    rm -rf "$INSTALL_DIR"
    say "deleted install dir $INSTALL_DIR" "已删除安装目录 $INSTALL_DIR。"
  fi
  say "uninstalled worker '$NAME'" "已卸载工位「$NAME」。"
  exit 0
fi

# ------------------------------------------------------------------ install
[ -n "$SERVER" ] || die "--server is required" "请用 --server 指定站点地址。"
case "$SERVER" in
  https://*) ;;
  http://127.0.0.1*|http://localhost*|http://\[::1\]*) ;;
  *) die "Use HTTPS for $SERVER. HTTP is allowed only for 127.0.0.1 or localhost." \
      "请为 $SERVER 使用 HTTPS。仅 127.0.0.1 和 localhost 可用 HTTP。" ;;
esac

pick_python   # sets PY or dies; prints which one it uses

existing="$(env_name "$ENV_FILE")"
if [ -n "$existing" ] && [ "$existing" != "$NAME" ]; then   # checked before an enrollment code is spent
  die "$ENV_FILE belongs to worker '$existing'. Use --env-file for '$NAME'." \
      "$ENV_FILE 属于工位「$existing」。请用 --env-file 为「$NAME」指定其他文件。"
fi

CLOUD_ID=""
if [ "$OS" = Linux ] && [ "$IS_WSL" = 0 ] && [ -n "$ENROLL" ]; then
  CLOUD_ID="$("$PY" -I - "$INSTALL_DIR" "$SERVER" "$ENV_FILE" <<'PYEOF'
import os, secrets, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from common import config, machine
previous = config.parse_env_file(Path(sys.argv[3])).get("AGENT_RUNTIME_CLOUD_ID", "")
identity = machine.enrollment_cloud_id(sys.argv[2], previous)
# A startup script can run before cloud-init publishes the provider markers.
if not identity and os.environ.get("AGENT_RUNTIME_CLOUD_SETUP") == "1":
    identity = secrets.token_hex(16)
print(identity)
PYEOF
)"
fi
if [ -n "$CLOUD_ID" ]; then
  [ "$(id -u)" != 0 ] || die "Switch to a regular user (for example, su - ubuntu). Run the same command again. The enrollment code has not been used." \
      "请切换到普通用户（例如 su - ubuntu），再用原命令接入，登记码尚未使用。"
  case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) export PATH="$HOME/.local/bin:$PATH" ;; esac
fi

# Finish dependency downloads before spending a one-time enrollment code.
# On Ubuntu a missing python3-venv can leave the interpreter behind without pip.
if [ ! -x "$VENV/bin/python" ] || { [ -n "$CLOUD_ID" ] && ! "$VENV/bin/python" -m pip --version >/dev/null 2>&1; }; then
  say "creating venv $VENV" "正在创建 Python 环境 $VENV。"
  "$PY" -m venv "$VENV" || {
    rc=$?
    [ -z "$CLOUD_ID" ] || die "Could not create the Python environment. On Ubuntu, install the matching python3-venv package. Run the same command again." \
        "创建 Python 环境失败。Ubuntu 请确认已安装对应版本的 python3-venv，再运行原命令。"
    exit "$rc"
  }
fi
"$VENV/bin/python" -m pip install -q --disable-pip-version-check -r "$INSTALL_DIR/deploy/requirements-worker.txt"
say "Python dependencies installed." "已安装 Python 依赖。"

if [ -n "$CLOUD_ID" ]; then
  # A user service must survive SSH logout and start at boot, including after a headless reboot.
  me="$(id -un)"
  if [ "$(loginctl show-user "$me" -p Linger --value 2>/dev/null)" != yes ]; then
    loginctl --no-ask-password enable-linger "$me" 2>/dev/null || sudo -n loginctl enable-linger "$me" \
      || die "Ask an admin to run loginctl enable-linger $me. Then try again. The enrollment code has not been used." \
          "请管理员运行 loginctl enable-linger $me 后再接入，登记码尚未使用。"
  fi
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  # Enabling linger can start the user manager asynchronously (e.g. su from root).
  for attempt in {1..11}; do
    systemctl --user show-environment >/dev/null 2>&1 && break
    [ "$attempt" -lt 11 ] || die "Cannot reach user services. Check systemd and dbus-user-session. Log in again and retry. The enrollment code has not been used." \
        "无法连接用户服务。请确认 systemd 和 dbus-user-session 可用，重新登录后再接入，登记码尚未使用。"
    sleep 1
  done
fi

if [ -n "$ENROLL" ]; then
  # trade the one-time code for the worker token; code and token go via env/stdout, never argv or logs
  # Python only (no curl fallback); User-Agent agent-runtime/<version> from common/version.py
  TOKEN="$(ARI_ZH="$install_zh" ARI_SERVER="$SERVER" ARI_CODE="$ENROLL" ARI_NAME="$NAME" ARI_INSTALL_DIR="$INSTALL_DIR" AGENT_RUNTIME_CLOUD_ID="$CLOUD_ID" "$PY" -I - <<'PYEOF'
import json, os, socket, sys, urllib.error, urllib.request
sys.path.insert(0, os.environ["ARI_INSTALL_DIR"])
from common import machine
from common.version import USER_AGENT
zh = os.environ["ARI_ZH"] == "1"
url = os.environ["ARI_SERVER"].rstrip("/") + "/w/enroll"
payload = {"code": os.environ["ARI_CODE"], "name": os.environ["ARI_NAME"],
           "host": machine.worker_host(socket.gethostname())}
if os.environ.get("AGENT_RUNTIME_CLOUD_SETUP") == "1":
    payload["instance_name"] = os.environ.get("AGENT_RUNTIME_INSTANCE_NAME", "")
body = json.dumps(payload).encode()
req = urllib.request.Request(url, data=body, method="POST",
                             headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
try:
    with urllib.request.urlopen(req, timeout=30) as r:
        print(json.load(r)["worker_token"])
except urllib.error.HTTPError as e:
    try:
        code = json.load(e).get("error_code", "")
    except Exception:
        code = ""
    messages = {
        "ENROLL_CODE_USED": ("this enrollment code was already used", "登记码已使用"),
        "ENROLL_CODE_EXPIRED": ("this enrollment code has expired", "登记码已过期"),
        "ENROLL_CODE_INVALID": ("unknown enrollment code", "登记码无效"),
    }
    en, cn = messages.get(code, (f"HTTP {e.code}", f"HTTP {e.code}"))
    if zh:
        sys.exit(f"[install-worker] 错误：登记失败，{cn}。请到终端池重新获取登记码。")
    sys.exit(f"[install-worker] ERROR: Enrollment failed: {en}. Get a new code in Terminals.")
except Exception as e:
    if zh:
        sys.exit(f"[install-worker] 错误：无法连接 {url}（{type(e).__name__}）。")
    sys.exit(f"[install-worker] ERROR: cannot reach {url}: {type(e).__name__}")
PYEOF
)" || exit 1
  ENROLL=""
  say "Enrolled. The worker token is hidden." "登记成功。工位令牌已隐藏。"
elif [ -n "$TOKEN_FILE" ]; then
  [ -r "$TOKEN_FILE" ] || die "cannot read --token-file $TOKEN_FILE" "无法读取令牌文件 $TOKEN_FILE。"
  if grep -q '^AGENT_RUNTIME_WORKER_TOKEN=' "$TOKEN_FILE"; then
    TOKEN="$(sed -n 's/^AGENT_RUNTIME_WORKER_TOKEN=//p' "$TOKEN_FILE" | tail -n 1)"
  else
    TOKEN="$(tr -d '[:space:]' < "$TOKEN_FILE")"
  fi
fi
if [ -z "$TOKEN" ]; then
  [ -t 0 ] || die "Provide a worker token with --token-file, --token or AGENT_RUNTIME_WORKER_TOKEN." \
      "请用 --token-file、--token 或 AGENT_RUNTIME_WORKER_TOKEN 提供工位令牌。"
  read -r -s -p "$(msg "Worker token: " "工位令牌：")" TOKEN; echo
fi
[ -n "$TOKEN" ] || die "empty worker token" "工位令牌为空。"

for cli in claude codex; do
  if cli_path="$(command -v "$cli")"; then
    say "Found $cli: $cli_path" "已找到 $cli：$cli_path"
  else say "$cli is not on PATH. This adapter will be unavailable." "在 PATH 中找不到 $cli。相应的工具将不可用。"; fi
done

# -- env file (600): only the worker's own keys are written; other lines are kept
mkdir -p "$(dirname "$ENV_FILE")"
chmod 700 "$(dirname "$ENV_FILE")" 2>/dev/null || true
ARI_ENV_FILE="$ENV_FILE" ARI_SERVER="$SERVER" ARI_TOKEN="$TOKEN" ARI_NAME="$NAME" ARI_MAXC="$MAXC" \
ARI_PATH="$PATH" ARI_WORK_ROOT="$WORK_ROOT" ARI_ADAPTERS="$ADAPTERS" ARI_AUTO="$AUTO_UPGRADE" ARI_CLOUD_ID="$CLOUD_ID" "$PY" - <<'PYEOF'
import os
path = os.environ["ARI_ENV_FILE"]
want = {
    "AGENT_RUNTIME_SERVER_URL": os.environ["ARI_SERVER"].rstrip("/"),
    "AGENT_RUNTIME_WORKER_TOKEN": os.environ["ARI_TOKEN"],
    "AGENT_RUNTIME_WORKER_NAME": os.environ["ARI_NAME"],
    "AGENT_RUNTIME_MAX_CONCURRENCY": os.environ["ARI_MAXC"],
    "AGENT_RUNTIME_WORKER_PATH": os.environ["ARI_PATH"],
}
if os.environ["ARI_CLOUD_ID"]:
    want["AGENT_RUNTIME_CLOUD_ID"] = os.environ["ARI_CLOUD_ID"]
if os.environ["ARI_WORK_ROOT"]:
    want["AGENT_RUNTIME_WORK_ROOT"] = os.path.expanduser(os.environ["ARI_WORK_ROOT"])
if os.environ["ARI_ADAPTERS"]:
    want["AGENT_RUNTIME_ADAPTERS"] = os.environ["ARI_ADAPTERS"]
if os.environ["ARI_AUTO"] == "1":
    want["AGENT_RUNTIME_AUTO_UPGRADE"] = "1"
lines = open(path).read().splitlines() if os.path.exists(path) else []
kept = [l for l in lines if l.split("=", 1)[0].strip() not in want]
fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    f.write("\n".join(kept + [f"{k}={v}" for k, v in want.items()]) + "\n")
os.chmod(path + ".tmp", 0o600)
os.replace(path + ".tmp", path)
PYEOF
say "Saved $ENV_FILE (mode 600). The token is hidden." "已保存 $ENV_FILE（权限 600）。令牌已隐藏。"

# -- check server + token (registers this instance); the service retries on its own if this fails
if AGENT_RUNTIME_ENV_FILE="$ENV_FILE" "$VENV/bin/python" "$INSTALL_DIR/ar.py" worker-check; then
  registered=1
  say "Site reached. Token accepted." "已连接站点。令牌验证通过。"
else
  registered=0
  say "Warning: The check failed. See the error above. The service will still be installed and will retry automatically." \
      "警告：检查失败，详情见上方提示。服务将继续安装并自动重试。"
fi

# -- service
if [ "$OS" = Linux ]; then
  mkdir -p "$(dirname "$UNIT_PATH")"
  cat > "$UNIT_PATH" <<EOF
[Unit]
Description=Agent Runtime worker ($NAME)
After=network-online.target

[Service]
Environment=AGENT_RUNTIME_ENV_FILE=$ENV_FILE
ExecStart=$VENV/bin/python $INSTALL_DIR/ar.py worker
WorkingDirectory=$INSTALL_DIR
Restart=always
RestartSec=5
KillMode=mixed
TimeoutStopSec=30
# systemd calculates these limits from physical RAM on each host.
MemoryHigh=73%
MemoryMax=80%

[Install]
WantedBy=default.target
EOF
  write_protection
  systemctl --user daemon-reload
  systemctl --user enable "$UNIT" >/dev/null
  systemctl --user restart "$UNIT"
  sleep 2
  systemctl --user is-active --quiet "$UNIT" || die "$UNIT did not start. Check systemctl --user status $UNIT" \
      "$UNIT 未启动。请运行 systemctl --user status $UNIT 查看状态。"
  say "Service $UNIT is active. View logs with journalctl --user -u $UNIT" \
      "服务 $UNIT 已启动。请运行 journalctl --user -u $UNIT 查看日志。"
  me="${USER:-$(id -un)}"
  if command -v loginctl >/dev/null 2>&1 && [ "$(loginctl show-user "$me" -p Linger --value 2>/dev/null)" != yes ]; then
    say "To start at boot without signing in, ask an admin to run loginctl enable-linger $me" \
        "如需无人登录时也能开机自启，请管理员运行 loginctl enable-linger $me"
  fi
else
  mkdir -p "$(dirname "$PLIST")" "$LOG_DIR"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$VENV/bin/python</string>
    <string>$INSTALL_DIR/ar.py</string>
    <string>worker</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>AGENT_RUNTIME_ENV_FILE</key><string>$ENV_FILE</string></dict>
  <key>WorkingDirectory</key><string>$INSTALL_DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>StandardOutPath</key><string>$LOG_DIR/worker.log</string>
  <key>StandardErrorPath</key><string>$LOG_DIR/worker.log</string>
</dict>
</plist>
EOF
  launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  launchctl enable "gui/$(id -u)/$LABEL"
  launchctl kickstart -k "gui/$(id -u)/$LABEL"
  say "LaunchAgent $LABEL loaded. See $LOG_DIR/worker.log for logs." "已加载 LaunchAgent $LABEL。日志位于 $LOG_DIR/worker.log。"
fi
say "Worker '$NAME' installed from $INSTALL_DIR." "已从 $INSTALL_DIR 安装工位「$NAME」。"

# -- optional RustDesk (remote desktop). Never fails the install; never sets a RustDesk password.
RUSTDESK_DOWNLOAD="https://rustdesk.com/download"
rustdesk_present() {
  command -v rustdesk >/dev/null 2>&1 || [ -x /usr/bin/rustdesk ] || [ -d /Applications/RustDesk.app ] \
    || [ -d "$HOME/Applications/RustDesk.app" ]
}
install_rustdesk() {
  [ "$OS" = Linux ] || { say "To install RustDesk on $OS, visit $RUSTDESK_DOWNLOAD" \
      "如需在 $OS 上安装 RustDesk，请前往 $RUSTDESK_DOWNLOAD"; return 1; }
  command -v dpkg >/dev/null 2>&1 || { say "No dpkg found. Install RustDesk from $RUSTDESK_DOWNLOAD" \
      "找不到 dpkg。请从这里安装 RustDesk：$RUSTDESK_DOWNLOAD"; return 1; }
  local arch rd_tmp url sudo=""
  arch="$(uname -m)"
  case "$arch" in
    x86_64|amd64) arch=x86_64 ;;
    aarch64|arm64) arch=aarch64 ;;
    *) say "RustDesk has no .deb package for $arch." "RustDesk 没有适用于 $arch 的 .deb 安装包。"; return 1 ;;
  esac
  if [ "$(id -u)" != 0 ]; then
    command -v sudo >/dev/null 2>&1 || { say "RustDesk needs root access. sudo is unavailable." \
        "安装 RustDesk 需要管理员权限。找不到 sudo。"; return 1; }
    sudo="sudo"
  fi
  rd_tmp="$(mktemp -d)" || return 1
  url="$(curl -fsSL --retry 3 https://api.github.com/repos/rustdesk/rustdesk/releases/latest 2>/dev/null \
         | grep -o "https://[^\"]*/rustdesk-[0-9][^\"/]*-$arch\.deb" | head -n1)"
  if [ -z "$url" ]; then
    say "Could not find the latest RustDesk .deb on GitHub." "未在 GitHub 上找到最新版 RustDesk 的 .deb 安装包。"
    rm -rf "$rd_tmp"
    return 1
  fi
  say "RustDesk: downloading $url" "正在下载 RustDesk：$url"
  if ! curl -fsSL --retry 3 -o "$rd_tmp/rustdesk.deb" "$url"; then
    say "RustDesk: download failed" "RustDesk 下载失败。"
    rm -rf "$rd_tmp"
    return 1
  fi
  if command -v apt-get >/dev/null 2>&1; then
    $sudo apt-get install -y "$rd_tmp/rustdesk.deb" >/dev/null 2>&1 || { rm -rf "$rd_tmp"; return 1; }
  else
    $sudo dpkg -i "$rd_tmp/rustdesk.deb" >/dev/null 2>&1 || { rm -rf "$rd_tmp"; return 1; }
  fi
  rm -rf "$rd_tmp"
  say "RustDesk installed. No password set. An engineer can set one here when needed." "已安装 RustDesk。尚未设置密码。需要时可由工程师在本机设置。"
}
if [ "$WITH_RUSTDESK" = 1 ] && ! rustdesk_present; then
  install_rustdesk || say "RustDesk was not installed. The worker is running." "未安装 RustDesk。工位已正常运行。"
fi
if [ -n "$CLOUD_ID" ]; then
  if [ "$registered" = 1 ]; then
    say "Connected. Open your site and go to Terminals. Sign in to Claude or GPT there, or skip sign-in to run API tasks only." \
      "已接入。请打开站点的「终端池」。可以登录自己的 Claude 或 GPT，也可以不登录，只跑本站的 API 任务。"
  fi
elif [ "$IS_WSL" = 0 ] && ! rustdesk_present; then
  say "For remote access, install RustDesk from $RUSTDESK_DOWNLOAD" "需要远程进入这台机器时安装 RustDesk：$RUSTDESK_DOWNLOAD"
fi
