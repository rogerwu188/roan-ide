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

usage() {
  cat <<'EOF'
Required (install): --server URL       https://... (http only for 127.0.0.1/localhost)
                    --name NAME        machine/instance name, [A-Za-z0-9._-]
                    --enroll CODE      one-time enrollment code from /admin (终端池 → 添加终端); traded with the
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
    --enroll) ENROLL="$2"; shift 2 ;;
    --enroll-file) [ -r "$2" ] || { echo "cannot read --enroll-file $2" >&2; exit 2; }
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
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

say() { printf '[install-worker] %s\n' "$*"; }
die() { printf '[install-worker] ERROR: %s\n' "$*" >&2; exit 1; }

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
    command -v "$PY_ARG" >/dev/null 2>&1 || die "$PY_ARG not found (need Python >= 3.10)"
    v="$(py_version "$PY_ARG")"
    py_ok "$v" || die "$PY_ARG is ${v:-not runnable}; need Python >= 3.10"
    PY="$(command -v "$PY_ARG")"
    say "using Python $v: $PY (given)"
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
  [ -n "$found" ] || die "no Python >= 3.10 found (tried: ${tried[*]:-none}); install one or pass --python BIN"
  PY="$found"
  say "using Python $v: $PY"
}

[ -n "$NAME" ] || die "--name is required"
if [ "$PRINT_PYTHON" = 1 ]; then pick_python; exit 0; fi   # self-test hook: only resolve the python
[[ "$NAME" =~ ^[A-Za-z0-9._-]{1,40}$ ]] || die "--name may only use letters, digits, . _ - (max 40)"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -n "$INSTALL_DIR_ARG" ]; then
  [ -d "$INSTALL_DIR_ARG" ] || die "--install-dir $INSTALL_DIR_ARG does not exist"
  INSTALL_DIR="$(cd "$INSTALL_DIR_ARG" && pwd)"
  [ -f "$INSTALL_DIR/ar.py" ] || die "--install-dir $INSTALL_DIR is not an agent-runtime checkout (no ar.py)"
else
  INSTALL_DIR="$SCRIPT_DIR"
fi
[ -f "$INSTALL_DIR/ar.py" ] || die "run this script from inside an agent-runtime checkout"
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
  *) die "unsupported OS: $OS" ;;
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
}

stop_service() {
  if [ "$OS" = Linux ]; then
    if [ -f "$UNIT_PATH" ]; then
      systemctl --user disable --now "$UNIT" >/dev/null 2>&1 || true
      rm -f "$UNIT_PATH" "$UNIT_PATH.d/10-memory-protection.conf"
      rmdir "$UNIT_PATH.d" 2>/dev/null || true
      systemctl --user daemon-reload
      say "removed systemd unit $UNIT"
    fi
  else
    launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
    if [ -f "$PLIST" ]; then rm -f "$PLIST"; say "removed LaunchAgent $LABEL"; fi
  fi
}

# ------------------------------------------------------------------ protect an installed worker
if [ "$PROTECT" = 1 ]; then
  [ "$OS" = Linux ] || die "--protect is for Linux (systemd); a Mac needs nothing here"
  [ -f "$UNIT_PATH" ] || die "$UNIT is not installed for this user"
  write_protection
  systemctl --user daemon-reload
  say "wrote $UNIT_PATH.d/10-memory-protection.conf; nothing restarted"
  say "in force now: OOMPolicy=continue. At the worker's next start (its next idle upgrade): separate cgroups"
  exit 0
fi

# ------------------------------------------------------------------ uninstall
if [ "$UNINSTALL" = 1 ]; then
  if [ "$PURGE" = 1 ]; then   # check before changing anything
    case "$INSTALL_DIR" in "$HOME"|"/"|"") die "refusing to purge $INSTALL_DIR" ;; esac
    if [ -n "$INSTALL_DIR_ARG" ] && [ "$INSTALL_DIR" = "$SCRIPT_DIR" ]; then
      die "refusing to purge $INSTALL_DIR: it is the checkout this script runs from"
    fi
  fi
  stop_service   # first, so the worker cannot re-register after we deregister it
  if [ "$(env_name "$ENV_FILE")" = "$NAME" ]; then
    if [ -x "$VENV/bin/python" ]; then
      AGENT_RUNTIME_ENV_FILE="$ENV_FILE" "$VENV/bin/python" "$INSTALL_DIR/ar.py" deregister \
        || say "warning: could not deregister from the server (it will show as offline)"
    fi
    rm -f "$ENV_FILE"
    say "removed env file $ENV_FILE"
  elif [ -f "$ENV_FILE" ]; then
    say "env file $ENV_FILE belongs to worker '$(env_name "$ENV_FILE")', left untouched"
  fi
  if [ "$PURGE" = 1 ]; then
    rm -rf "$INSTALL_DIR"
    say "deleted install dir $INSTALL_DIR"
  fi
  say "uninstalled worker '$NAME'"
  exit 0
fi

# ------------------------------------------------------------------ install
[ -n "$SERVER" ] || die "--server is required"
case "$SERVER" in
  https://*) ;;
  http://127.0.0.1*|http://localhost*|http://\[::1\]*) ;;
  *) die "--server must be https:// (http only for 127.0.0.1/localhost): $SERVER" ;;
esac

pick_python   # sets PY or dies; prints which one it uses

existing="$(env_name "$ENV_FILE")"
if [ -n "$existing" ] && [ "$existing" != "$NAME" ]; then   # checked before an enrollment code is spent
  die "$ENV_FILE already belongs to worker '$existing'; pass --env-file for instance '$NAME'"
fi

CLOUD_ID=""
if [ "$OS" = Linux ] && [ "$IS_WSL" = 0 ] && [ -n "$ENROLL" ]; then
  CLOUD_ID="$("$PY" -I - "$INSTALL_DIR" "$SERVER" "$ENV_FILE" <<'PYEOF'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from common import config, machine
previous = config.parse_env_file(Path(sys.argv[3])).get("AGENT_RUNTIME_CLOUD_ID", "")
print(machine.enrollment_cloud_id(sys.argv[2], previous))
PYEOF
)"
fi
if [ -n "$CLOUD_ID" ]; then
  [ "$(id -u)" != 0 ] || die "请切换到普通用户（例如 su - ubuntu），再用原命令接入，登记码尚未使用。"
  case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) export PATH="$HOME/.local/bin:$PATH" ;; esac
fi

# Finish dependency downloads before spending a one-time enrollment code.
# On Ubuntu a missing python3-venv can leave the interpreter behind without pip.
if [ ! -x "$VENV/bin/python" ] || { [ -n "$CLOUD_ID" ] && ! "$VENV/bin/python" -m pip --version >/dev/null 2>&1; }; then
  say "creating venv $VENV"
  "$PY" -m venv "$VENV" || {
    rc=$?
    [ -z "$CLOUD_ID" ] || die "创建 Python 环境失败。Ubuntu 请确认已安装对应版本的 python3-venv，再运行原命令。"
    exit "$rc"
  }
fi
"$VENV/bin/python" -m pip install -q --disable-pip-version-check -r "$INSTALL_DIR/deploy/requirements-worker.txt"
say "python deps installed"

if [ -n "$CLOUD_ID" ]; then
  # A user service must survive SSH logout and start at boot, including after a headless reboot.
  me="$(id -un)"
  if [ "$(loginctl show-user "$me" -p Linger --value 2>/dev/null)" != yes ]; then
    loginctl --no-ask-password enable-linger "$me" 2>/dev/null || sudo -n loginctl enable-linger "$me" \
      || die "请管理员运行 loginctl enable-linger $me 后再接入，登记码尚未使用。"
  fi
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  # Enabling linger can start the user manager asynchronously (e.g. su from root).
  for attempt in {1..11}; do
    systemctl --user show-environment >/dev/null 2>&1 && break
    [ "$attempt" -lt 11 ] || die "无法连接用户服务。请确认 systemd 和 dbus-user-session 可用，重新登录后再接入，登记码尚未使用。"
    sleep 1
  done
fi

if [ -n "$ENROLL" ]; then
  # trade the one-time code for the worker token; code and token go via env/stdout, never argv or logs
  # Python only (no curl fallback); User-Agent agent-runtime/<version> from common/version.py
  TOKEN="$(ARI_SERVER="$SERVER" ARI_CODE="$ENROLL" ARI_NAME="$NAME" ARI_INSTALL_DIR="$INSTALL_DIR" AGENT_RUNTIME_CLOUD_ID="$CLOUD_ID" "$PY" -I - <<'PYEOF'
import json, os, socket, sys, urllib.error, urllib.request
sys.path.insert(0, os.environ["ARI_INSTALL_DIR"])
from common import machine
from common.version import USER_AGENT
url = os.environ["ARI_SERVER"].rstrip("/") + "/w/enroll"
body = json.dumps({"code": os.environ["ARI_CODE"], "name": os.environ["ARI_NAME"],
                   "host": machine.worker_host(socket.gethostname())}).encode()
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
    msg = {"ENROLL_CODE_USED": "this enrollment code was already used",
           "ENROLL_CODE_EXPIRED": "this enrollment code has expired",
           "ENROLL_CODE_INVALID": "unknown enrollment code"}.get(code, f"HTTP {e.code} {code}")
    sys.exit(f"[install-worker] ERROR: enrollment refused: {msg}; get a new one from /admin (添加设备)")
except Exception as e:
    sys.exit(f"[install-worker] ERROR: cannot reach {url}: {type(e).__name__}")
PYEOF
)" || exit 1
  ENROLL=""
  say "enrolled with the server (worker token received, not shown)"
elif [ -n "$TOKEN_FILE" ]; then
  [ -r "$TOKEN_FILE" ] || die "cannot read --token-file $TOKEN_FILE"
  if grep -q '^AGENT_RUNTIME_WORKER_TOKEN=' "$TOKEN_FILE"; then
    TOKEN="$(sed -n 's/^AGENT_RUNTIME_WORKER_TOKEN=//p' "$TOKEN_FILE" | tail -n 1)"
  else
    TOKEN="$(tr -d '[:space:]' < "$TOKEN_FILE")"
  fi
fi
if [ -z "$TOKEN" ]; then
  [ -t 0 ] || die "no worker token given (--token-file / --token / AGENT_RUNTIME_WORKER_TOKEN)"
  read -r -s -p "worker token: " TOKEN; echo
fi
[ -n "$TOKEN" ] || die "empty worker token"

for cli in claude codex; do
  if command -v "$cli" >/dev/null 2>&1; then say "found $cli: $(command -v "$cli")"
  else say "note: $cli not on PATH - that adapter will not be offered"; fi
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
say "wrote $ENV_FILE (mode 600; token not shown)"

# -- check server + token (registers this instance); the service retries on its own if this fails
if AGENT_RUNTIME_ENV_FILE="$ENV_FILE" "$VENV/bin/python" "$INSTALL_DIR/ar.py" worker-check; then
  say "server reachable, token accepted"
else
  say "warning: check failed (see above). The service is installed anyway and keeps retrying with backoff."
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
  systemctl --user is-active --quiet "$UNIT" || die "$UNIT did not start: systemctl --user status $UNIT"
  say "systemd unit $UNIT active (logs: journalctl --user -u $UNIT)"
  me="${USER:-$(id -un)}"
  if command -v loginctl >/dev/null 2>&1 && [ "$(loginctl show-user "$me" -p Linger --value 2>/dev/null)" != yes ]; then
    say "note: to start at boot without logging in, an admin runs: loginctl enable-linger $me"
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
  say "LaunchAgent $LABEL loaded (logs: $LOG_DIR/worker.log)"
fi
say "worker '$NAME' installed from $INSTALL_DIR"

# -- optional RustDesk (remote desktop). Never fails the install; never sets a RustDesk password.
RUSTDESK_DOWNLOAD="https://rustdesk.com/download"
rustdesk_present() {
  command -v rustdesk >/dev/null 2>&1 || [ -x /usr/bin/rustdesk ] || [ -d /Applications/RustDesk.app ] \
    || [ -d "$HOME/Applications/RustDesk.app" ]
}
install_rustdesk() {
  [ "$OS" = Linux ] || { say "RustDesk: on $OS install it from $RUSTDESK_DOWNLOAD"; return 1; }
  command -v dpkg >/dev/null 2>&1 || { say "RustDesk: no dpkg (not Debian/Ubuntu); install it from $RUSTDESK_DOWNLOAD"; return 1; }
  local arch rd_tmp url sudo=""
  case "$(uname -m)" in
    x86_64|amd64) arch=x86_64 ;;
    aarch64|arm64) arch=aarch64 ;;
    *) say "RustDesk: no .deb for $(uname -m)"; return 1 ;;
  esac
  if [ "$(id -u)" != 0 ]; then
    command -v sudo >/dev/null 2>&1 || { say "RustDesk: needs root (no sudo)"; return 1; }
    sudo="sudo"
  fi
  rd_tmp="$(mktemp -d)" || return 1
  url="$(curl -fsSL --retry 3 https://api.github.com/repos/rustdesk/rustdesk/releases/latest 2>/dev/null \
         | grep -o "https://[^\"]*/rustdesk-[0-9][^\"/]*-$arch\.deb" | head -n1)"
  if [ -z "$url" ]; then say "RustDesk: could not find the latest .deb on GitHub"; rm -rf "$rd_tmp"; return 1; fi
  say "RustDesk: downloading $url"
  if ! curl -fsSL --retry 3 -o "$rd_tmp/rustdesk.deb" "$url"; then
    say "RustDesk: download failed"; rm -rf "$rd_tmp"; return 1
  fi
  if command -v apt-get >/dev/null 2>&1; then
    $sudo apt-get install -y "$rd_tmp/rustdesk.deb" >/dev/null 2>&1 || { rm -rf "$rd_tmp"; return 1; }
  else
    $sudo dpkg -i "$rd_tmp/rustdesk.deb" >/dev/null 2>&1 || { rm -rf "$rd_tmp"; return 1; }
  fi
  rm -rf "$rd_tmp"
  say "RustDesk installed (no password set: an engineer sets one on the machine when needed)"
}
if [ "$WITH_RUSTDESK" = 1 ] && ! rustdesk_present; then
  install_rustdesk || say "RustDesk was not installed (the worker is installed and runs as usual)"
fi
if [ -n "$CLOUD_ID" ]; then
  say "云主机只接站点 API 任务。请安装所需的命令行工具，无需登录订阅账号或填写模型密钥。"
elif [ "$IS_WSL" = 0 ] && ! rustdesk_present; then
  say "需要远程进入这台机器时安装 RustDesk：$RUSTDESK_DOWNLOAD"
fi
