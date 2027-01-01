#!/bin/bash
set +x +v
set -Eeuo pipefail
umask 077
exec >>/var/log/roan-setup.log 2>&1
setup_locale="${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}"
case "$setup_locale" in
  zh*) msg() { printf '%s\n' "$2"; } ;;
  *) setup_locale=C; export LC_ALL=C; msg() { printf '%s\n' "$1"; } ;;
esac
stage="$(msg "initialization" "初始化")"
setup_error() {
  local now
  now="$(date -u +%FT%TZ)"
  msg "$now $stage failed at line $2 (exit $1)" "$now ${stage}失败。行号 $2，退出码 $1。"
}
trap 'setup_error "$?" "$LINENO"' ERR
exec 9>/run/roan-setup.lock
flock 9
umask 022
echo "$(date -u +%FT%TZ) $(msg "Starting terminal setup" "开始安装终端。")"
server='@SERVER@'
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a

stage="$(msg "selecting a regular user" "选择普通用户")"
account="$(getent passwd | awk -F: '$3 >= 1000 && $3 < 65534 && $7 !~ /(nologin|false)$/ {
  if (!first || $1 == "ubuntu") first=$1
} END {print first}')"
if [[ -z "$account" ]]; then
  msg "No regular login account found" "找不到可以登录的普通用户。"
  exit 1
fi
uid="$(id -u "$account")"
as_user() {
  # PAM may reset the caller's locale when switching users.
  runuser -u "$account" -- env -u LC_ALL -u LC_MESSAGES LANG="$setup_locale" XDG_RUNTIME_DIR="/run/user/$uid" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" "$@"
}

stage="$(msg "installing Ubuntu packages" "安装 Ubuntu 软件包")"
apt-get -o Acquire::Retries=3 update
apt-get -o DPkg::Lock::Timeout=300 install -y python3-venv git curl ca-certificates tar \
  dbus-user-session bubblewrap socat ripgrep jq build-essential unzip
# Since Ubuntu 24.04 ordinary programs may not create an isolated environment. On the hosts we open ourselves,
# allow bubblewrap alone; the protection of the system stays on.
if [[ '@WORKER_NAME@' != worker && ! -e /etc/apparmor.d/bwrap &&
      "$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null || true)" == 1 ]]; then
  printf '%s\n' 'abi <abi/4.0>,' 'include <tunables/global>' 'profile bwrap /usr/bin/bwrap flags=(unconfined) {' \
    '  userns,' '}' >/etc/apparmor.d/bwrap
  apparmor_parser -r /etc/apparmor.d/bwrap
fi

stage="$(msg "installing Node.js 24" "安装 Node.js 24")"
if [[ "$(node -p process.versions.node 2>/dev/null || true)" != 24.* ]] || ! command -v npm >/dev/null; then
  setup="$(curl -fsSL --retry 3 https://deb.nodesource.com/setup_24.x)"
  [[ -n "$setup" ]]
  bash -c "$setup"
  apt-get -o DPkg::Lock::Timeout=300 install -y nodejs
fi
stage="$(msg "installing Claude Code and Codex" "安装 Claude Code 和 Codex")"
if ! command -v claude >/dev/null || ! command -v codex >/dev/null || ! claude --version || ! codex --version; then
  npm install -g @anthropic-ai/claude-code @openai/codex
  claude --version
  codex --version
fi

stage="$(msg "enabling automatic startup" "启用开机自启")"
loginctl enable-linger "$account"
systemctl start "user@$uid.service"
as_user systemctl --user show-environment >/dev/null

# Managed instances already have a unique name and need no metadata lookup.
name='@WORKER_NAME@'
if [[ "$name" == worker ]]; then
  # Prefer the instance name. A private IP address is not a useful display name.
  stage="$(msg "reading the instance name" "读取云服务器名称")"
  name="$(jq -r '.ds.meta_data as $m | $m.name // $m.instance_name // $m["instance-name"] // $m.compute.name //
    $m["local-hostname"] // $m.local_hostname // .v1.local_hostname // empty' \
    /run/cloud-init/instance-data.json 2>/dev/null || true)"
  if [[ "$(cat /run/cloud-init/cloud-id 2>/dev/null || true)" == aws ||
        "$(cat /sys/devices/virtual/dmi/id/sys_vendor 2>/dev/null || true)" == "Amazon EC2" ]]; then
    token="$(curl -fs --noproxy '*' --max-time 2 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' \
      http://169.254.169.254/latest/api/token || true)"
    if [[ -n "$token" ]]; then
      tag="$(curl -fs --noproxy '*' --max-time 2 -H "X-aws-ec2-metadata-token: $token" \
        http://169.254.169.254/latest/meta-data/tags/instance/Name || true)"
      name="${tag:-$name}"
    fi
  elif [[ -z "$name" ]]; then
    name="$(hostname -s 2>/dev/null || true)"
  fi
fi

stage="$(msg "installing the terminal" "安装终端")"
# Only the pipe carries the code across the user boundary. Never pass it as an argument.
@ENROLL_SOURCE@ | as_user bash -euo pipefail -c '
  read -r code
  cd "$HOME"
  server=$1
  envfile="$HOME/.config/agent-runtime/env"
  unit=agent-runtime-worker-@WORKER_NAME@.service
  if [[ -s "$envfile" ]]; then
    grep -Fxq "AGENT_RUNTIME_SERVER_URL=$server" "$envfile" &&
      grep -Fxq "AGENT_RUNTIME_WORKER_NAME=@WORKER_NAME@" "$envfile" &&
      grep -q "^AGENT_RUNTIME_WORKER_TOKEN=wkt_" "$envfile" ||
      { echo "$3"; exit 1; }
    if [[ -f "$HOME/.config/systemd/user/$unit" ]]; then
      systemctl --user daemon-reload
      systemctl --user enable --now "$unit"
      systemctl --user is-active --quiet "$unit"
    else
      bash "$HOME/agent-runtime-worker/deploy/install-worker.sh" --server "$server" \
        --name @WORKER_NAME@ --token-file "$envfile" --auto-upgrade
    fi
  else
    script="$(curl -fsS --retry 5 --retry-all-errors --connect-timeout 10 "$server/install/worker.sh")"
    [[ "$script" == "#!"* ]] || { echo "$4"; exit 1; }
    AGENT_RUNTIME_CLOUD_SETUP=1 AGENT_RUNTIME_INSTANCE_NAME="$2" AGENT_RUNTIME_ENROLL_CODE="$code" \
      bash -s -- --name @WORKER_NAME@ <<<"$script"
  fi
' setup "$server" "$name" \
  "$(msg "A different terminal configuration already exists" "已存在其他终端配置。")" \
  "$(msg "Invalid worker installer" "工位安装脚本无效。")" 2>&1 | sed -E 's/enr_[A-Za-z0-9_-]+/[redacted]/g'

echo "$(date -u +%FT%TZ) $(msg "Terminal installed" "终端已安装。")"
if [[ -e /var/run/reboot-required && ! -e /run/roan-reboot-scheduled ]]; then
  stage="$(msg "scheduling reboot" "安排重启")"
  shutdown -r +1
  touch /run/roan-reboot-scheduled
fi
