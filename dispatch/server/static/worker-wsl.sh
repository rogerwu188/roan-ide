# Linux side of worker.ps1. Runs as root inside the WSL Ubuntu, read from stdin: bash -s -- ACTION
# worker.ps1 puts SERVER, WORKER_SHA, CODE, WINROOT, DEFAULT_UID and DRIVE in front of it. ASCII only.
# Exit codes: 10 packages, 11 Node.js, 12 Codex / Claude Code, 13 enrollment, 14 systemd / user session,
#             15 no enrollment code, 16 uninstall, 17 enrollment code refused (used or expired)
set -uo pipefail

WSL_CONF="${WSL_CONF:-/etc/wsl.conf}"
OPENER="${OPENER:-/usr/local/bin/winopen}"

# merge_wsl_conf SECTION KEY VALUE [keep]: wsl.conf on stdin -> the same text with that one setting; every other line
# stays as it is. keep: a value that is there already wins.
merge_wsl_conf() {
  awk -v section="$1" -v key="$2" -v value="$3" -v keep="${4:-}" '
    function is(i) { return low[i] == "[" section "]" }
    function sets(i) { return index(low[i], key "=") == 1 }
    { line[NR] = $0; l = tolower($0); gsub(/[ \t\r]/, "", l); low[NR] = l
      if (l ~ /^\[/) { sub(/\].*/, "]", low[NR]); here = is(NR); if (here) head = 1 }
      else if (here && sets(NR)) has = 1 }
    END {
      here = 0
      for (i = 1; i <= NR; i++) {
        if (low[i] ~ /^\[/) {
          here = is(i); print line[i]
          if (here && !has) { print key "=" value; has = 1 }
        } else if (here && !keep && sets(i)) print key "=" value
        else print line[i]
      }
      if (!head) { if (NR) print ""; print "[" section "]"; print key "=" value }
    }'
}
set_wsl_conf() {
  local tmp from=/dev/null
  tmp="$(mktemp "$WSL_CONF.XXXXXX")" || return 1
  [ ! -f "$WSL_CONF" ] || from="$WSL_CONF"
  merge_wsl_conf "$@" < "$from" > "$tmp" && chmod 644 "$tmp" && mv "$tmp" "$WSL_CONF" || { rm -f "$tmp"; return 1; }
}

systemd_on() { [ -d /run/systemd/system ]; }

do_systemd() {
  if systemd_on; then echo ready; return 0; fi
  set_wsl_conf boot systemd true || return 14
  echo restart
}

do_boot() {
  local i
  for i in $(seq 60); do
    if systemd_on && systemctl list-units >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  return 14
}

# ---- the Linux account the worker runs as: never root
home_of() { getent passwd "$1" | cut -d: -f6; }
pick_user() {   # sets U and H; U stays empty when there is no ordinary account yet
  local name uid home shell first="" wanted=""
  U="" H=""
  while IFS=: read -r name _ uid _ _ home shell; do
    [ "$uid" -ge 1000 ] && [ "$uid" -lt 60000 ] || continue
    case "$shell" in */nologin|*/false) continue ;; esac
    if [ -f "$home/.config/agent-runtime/env" ]; then U="$name"; break; fi
    if [ "$uid" = "${DEFAULT_UID:-}" ]; then wanted="$name"; fi
    [ -n "$first" ] || first="$name"
  done < <(getent passwd)
  U="${U:-${wanted:-$first}}"
  [ -z "$U" ] || H="$(home_of "$U")"
}
clean_path() { echo "$H/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"; }
as_user() {   # a fresh environment, so nothing of the Windows PATH (/mnt/...) comes along
  local id keep=() v
  id="$(id -u "$U")"
  for v in http_proxy https_proxy no_proxy HTTP_PROXY HTTPS_PROXY NO_PROXY; do
    [ -z "${!v:-}" ] || keep+=("$v=${!v}")
  done
  runuser -u "$U" -- env -i -C "$H" HOME="$H" USER="$U" LOGNAME="$U" SHELL=/bin/bash LANG=C.UTF-8 \
    XDG_RUNTIME_DIR="/run/user/$id" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$id/bus" \
    PATH="$(clean_path)" "${keep[@]+"${keep[@]}"}" "$@"
}

install_node() {
  local v arch dir file base="https://nodejs.org/dist/latest-v24.x"
  v="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
  if [ "$v" -ge 20 ] 2>/dev/null && command -v npm >/dev/null; then return 0; fi
  case "$(uname -m)" in x86_64) arch=x64 ;; aarch64) arch=arm64 ;; *) return 11 ;; esac
  dir="$(mktemp -d)" || return 11
  (
    set -e
    cd "$dir"
    curl -fsSL --retry 5 --retry-delay 3 --connect-timeout 10 -o sums "$base/SHASUMS256.txt"
    file="$(awk -v end="-linux-$arch.tar.xz" 'substr($2, length($2) - length(end) + 1) == end { print $2; exit }' sums)"
    [ -n "$file" ]
    curl -fsSL --retry 5 --retry-delay 3 --connect-timeout 10 -o "$file" "$base/$file"
    awk -v f="$file" '$2 == f' sums | sha256sum -c --status
    rm -rf /usr/local/lib/nodejs.new
    mkdir -p /usr/local/lib/nodejs.new
    tar -xJf "$file" -C /usr/local/lib/nodejs.new --strip-components=1 --no-same-owner
    rm -rf /usr/local/lib/nodejs
    mv /usr/local/lib/nodejs.new /usr/local/lib/nodejs
    for b in node npm npx; do ln -sfn "/usr/local/lib/nodejs/bin/$b" "/usr/local/bin/$b"; done
  )
  v=$?
  rm -rf "$dir"
  [ "$v" = 0 ] || return 11
}

# Runs a command and says every ten seconds how much has arrived, so that a long download does not look stuck.
# worker.ps1 reads these lines too, for the Windows program.
arrived() { du -smc "$H/.npm" "$H/.local" "$H/.claude/downloads" "$H/.cache/claude" 2>/dev/null | tail -n 1 | cut -f1; }
with_progress() {
  local pid from now n=0
  from="$(arrived)"
  "$@" &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    sleep 1
    n=$((n + 1))
    [ $((n % ${PROGRESS_EVERY:-10})) = 0 ] || continue
    now=$(($(arrived) - from))
    printf '    %d MB  %d:%02d\n' $((now > 0 ? now : 0)) $((n / 60)) $((n % 60))
  done
  wait "$pid"
}

install_claude() {   # the official installer; npm where its site does not answer
  as_user bash -c 'set -o pipefail
    file="$(mktemp)" || exit 1
    trap "rm -f \"$file\"" EXIT
    curl -fsSL --retry 3 --retry-delay 3 --connect-timeout 10 -o "$file" https://claude.ai/install.sh || exit 1
    head -n 1 "$file" | grep -q "^#!" || exit 1   # a page that says "not available here"
    bash "$file" && command -v claude >/dev/null' \
    || as_user npm install -g --no-fund --no-audit --prefix "$H/.local" @anthropic-ai/claude-code
}

write_opener() {   # a way for a sign-in to open its page in the default browser of Windows
  local root
  root="$(wslpath -u "${WINROOT:-C:\\Windows}" 2>/dev/null)"
  printf '#!/bin/sh\nexec "%s/System32/rundll32.exe" url.dll,FileProtocolHandler "$1"\n' "${root:-/mnt/c/Windows}" \
    > "$OPENER" && chmod 755 "$OPENER"
}

write_drive() {   # the drive the Linux disk file is on: worker/ counts its free space too
  local mount
  mount="$(wslpath -u "${DRIVE:-C}:\\" 2>/dev/null)"
  as_user sh -c 'umask 077; mkdir -p "$HOME/.config/agent-runtime"; printf "%s\n" "$1" > "$HOME/.config/agent-runtime/windows-disk"' \
    _ "${mount:-/mnt/$(echo "${DRIVE:-C}" | tr 'A-Z' 'a-z')}"
}

do_setup() {
  local missing=() p i id
  for p in git curl ca-certificates python3 python3-venv xz-utils dbus-user-session; do
    dpkg -s "$p" 2>/dev/null | grep -q '^Status: install ok installed' || missing+=("$p")
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get -o DPkg::Lock::Timeout=300 -q update || return 10
    apt-get -o DPkg::Lock::Timeout=300 -q -y install "${missing[@]}" || return 10
  fi
  install_node || return 11
  pick_user
  if [ -z "$U" ]; then
    useradd -m -s /bin/bash roan || return 14   # no password: nobody is asked for one, and none can be used
    U=roan H="$(home_of roan)"
    as_user sh -c 'printf "prefix=%s\n" "$HOME/.local" > "$HOME/.npmrc"'
    set_wsl_conf user default "$U" keep || return 14   # Ubuntu opens as this account from its next start on
  fi
  loginctl enable-linger "$U" || return 14
  id="$(id -u "$U")"
  systemctl start "user@$id.service" || return 14
  for i in $(seq 30); do [ -S "/run/user/$id/bus" ] && break; sleep 1; done
  [ -S "/run/user/$id/bus" ] || return 14
  if ! as_user sh -c 'command -v codex' >/dev/null; then
    echo "Codex"
    with_progress as_user npm install -g --no-fund --no-audit --prefix "$H/.local" @openai/codex || return 12
  fi
  if ! as_user sh -c 'command -v claude' >/dev/null; then
    echo "Claude Code"
    with_progress install_claude || return 12
  fi
  as_user sh -c 'command -v codex && command -v claude' >/dev/null || return 12
  write_opener || return 14
  write_drive
}

env_value() { sed -n "s/^$1=//p" "$H/.config/agent-runtime/env" 2>/dev/null | tail -n 1; }
unit_of() { echo "agent-runtime-worker-$1.service"; }

code_refused() {   # asking does not use the code up; it goes in a file, not on curl's command line
  local file code
  file="$(mktemp)" || return 1
  printf 'Authorization: Bearer %s\n' "$CODE" > "$file"
  code="$(curl -sS --retry 3 --connect-timeout 10 -o /dev/null -w '%{http_code}' -H @"$file" "$SERVER/install/worker.tar.gz")"
  rm -f "$file"
  [ "$code" = 401 ]
}

do_connect() {
  local name file rc
  pick_user
  [ -n "$U" ] || return 14
  name="$(env_value AGENT_RUNTIME_WORKER_NAME)"
  if [ -z "$CODE" ]; then
    [ -n "$name" ] && [ -f "$H/.config/systemd/user/$(unit_of "$name")" ] || return 15
    as_user systemctl --user start "$(unit_of "$name")" || return 13
    return 0
  fi
  [ -n "$name" ] || name="$(hostname -s 2>/dev/null | tr -cd 'A-Za-z0-9._-' | cut -c1-40)"
  code_refused && return 17
  file="$(mktemp)" || return 13
  curl -fsSL --retry 5 --retry-delay 3 --connect-timeout 10 -o "$file" "$SERVER/install/worker.sh" \
    && echo "$WORKER_SHA  $file" | sha256sum -c --status || { rm -f "$file"; return 13; }
  chmod 644 "$file"
  # The code goes through stdin, so it is on no command line.
  printf '%s\n' "$CODE" | as_user bash -c 'IFS= read -r AGENT_RUNTIME_ENROLL_CODE; export AGENT_RUNTIME_ENROLL_CODE
    exec bash "$1" --name "$2" < /dev/null' _ "$file" "${name:-windows}"
  rc=$?
  rm -f "$file"
  [ "$rc" = 0 ] || return 13
}

do_status() {   # key=value lines for worker.ps1
  local name unit i state=offline dir
  pick_user
  [ -n "$U" ] || return 14
  echo "user=$U"
  name="$(env_value AGENT_RUNTIME_WORKER_NAME)"
  unit="$(unit_of "$name")"
  dir="$(sed -n 's/^WorkingDirectory=//p' "$H/.config/systemd/user/$unit" 2>/dev/null)"
  for i in 1 2 3 4 5 6; do
    if [ -n "$dir" ] && as_user systemctl --user is-active --quiet "$unit" \
        && as_user timeout 40 "$dir/.venv/bin/python" "$dir/ar.py" worker-check >/dev/null 2>&1; then
      state=online; break
    fi
    sleep 5
  done
  echo "worker=$state"
  echo "codex_path=$(as_user sh -c 'command -v codex')"
  echo "claude_path=$(as_user sh -c 'command -v claude')"
  if as_user timeout 40 codex login status >/dev/null 2>&1; then echo codex=yes; else echo codex=no; fi
  if as_user timeout 40 claude auth status >/dev/null 2>&1; then echo claude=yes; else echo claude=no; fi
}

do_restart() {
  local name
  pick_user
  name="$(env_value AGENT_RUNTIME_WORKER_NAME)"
  [ -n "$U" ] && [ -n "$name" ] || return 14
  as_user systemctl --user restart "$(unit_of "$name")" || return 14
}

do_login() {   # who signs in, and in whose window
  pick_user
  [ -n "$U" ] || return 14
  write_opener || return 14
  echo "user=$U"
}

do_uninstall() {
  local name unit dir
  pick_user
  [ -n "$U" ] || return 0
  name="$(env_value AGENT_RUNTIME_WORKER_NAME)"
  [ -n "$name" ] || return 0
  unit="$H/.config/systemd/user/$(unit_of "$name")"
  dir="$(sed -n 's/^WorkingDirectory=//p' "$unit" 2>/dev/null)"
  [ -n "$dir" ] || return 0
  as_user bash "$dir/deploy/install-worker.sh" --uninstall --name "$name" || return 16
  rm -f "$H/.config/agent-runtime/windows-disk" "$OPENER"
}

main() {
  # WSL adds the Windows PATH; a Windows codex, claude, git or python must never be picked up.
  export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
  cd /
  case "${1:-}" in
    systemd|boot|setup|connect|status|restart|login|uninstall) "do_$1" ;;
    *) echo "unknown action" >&2; return 2 ;;
  esac
}
