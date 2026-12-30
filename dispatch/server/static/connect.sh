#!/usr/bin/env bash
# Copyright (c) 2026 3 Body Labs. PolyForm Noncommercial 1.0.0: https://polyformproject.org/licenses/noncommercial/1.0.0
# Connect this machine's client to the task scheduler, in one command:
#
#   __INSTALL_CURL__ '<instance>/install/connect.sh' | bash -s -- --code 'ecc_...'
#   __INSTALL_CURL__ '<instance>/install/connect.sh' | bash -s -- --client codex --instance roan-agent
#   __INSTALL_CURL__ '<instance>/install/connect.sh' | bash -s -- --clients claude_code,codex,orca --instance roan-agent
# Batch mode requires Python 3.8+ (3.11+ or tomli for existing Codex TOML).
# It never replaces conflicting entries; an entry this script wrote for the same site (e.g. after a key reset)
# is updated in place. See docs/connect-batch-script.md.
# Claude desktop needs node/npx (>= 18): without one, the current Node.js LTS is downloaded from nodejs.org/dist,
# checked against SHASUMS256.txt and unpacked into ~/.roan/node (no admin password, no shell profile change).
#
# The one-time code (made in /admin: 成员 -> 接入方 -> 添加接入方) is traded for this caller's own key, and the
# client it was made for is configured: Claude desktop, Codex, Claude Code, Cursor, Orca, Gemini CLI or ar.py.
# --client claude_code|cursor --project <name>: bind this working directory to one project in ./.mcp.json
# or ./.cursor/mcp.json (X-Roan-Project only; the key still comes from ROAN_KEY, never written here).
# also writes the default-dispatch rule block (CLAUDE.md / AGENTS.md / GEMINI.md, or
# .cursor/rules/roan-pool.mdc for Cursor in a repo or with --project) and the /roan command; --uninstall removes them.
# - the key is written only into that client's configuration (mode 600); it is never printed
# - a configuration file that already exists is copied to <file>.bak-<time> first
# - running it again for the same instance name replaces that one entry, nothing is added twice
# - if something this client needs is missing, it stops before the code is used and before any file is touched
# - if it fails after the code was traded, the same command can simply be run again (until the key has connected)
# Claude desktop on macOS: when this run changed its configuration and the app is running, it asks (on the
# terminal) whether to quit and reopen Claude so the new connector is loaded; --no-restart never asks.
# Works with bash 3.2 (macOS) and later. Needs curl. Under bash 3.2 a "$name" directly followed by a non-ASCII
# character reads that character's bytes as part of the name: always write ${name} there.

set +x
set -euo pipefail
umask 077

CLAIMED=0; FINISHED=0
NO_RESTART=0; DESKTOP_CHANGED=0; DESKTOP_STATE=""
RULE_TEXT=""; PROJECT_LEVEL=0
ROAN_RULE_BEGIN='<!-- ROAN-POOL:BEGIN -->'
ROAN_RULE_END='<!-- ROAN-POOL:END -->'
ROAN_COMMAND_TEXT='# /roan — 一定派单
把下面的任务描述作为 prompt 调用 ROAN 算力池连接器的 submit_task 派单，不在本地执行；能识别当前仓库时带上 repo。
任务描述：$ARGUMENTS
派完立即回报单号（task id），并用 list_events 跟进回执。'
# fallback copy of server/mcp_app.py POOL_RULE_TEXT; the server's text is preferred (claim response / endpoint)
FALLBACK_RULE_TEXT='开发、编程、内容生成和测试等任务默认通过 ROAN 算力池连接器的 submit_task 提交。
仅以下情况保留在本机：依赖本机文件、屏幕或登录状态，仍在讨论且任务未明确，或用户明确要求「本地做」。
通常省略 adapter 和 prefer，按 get_dispatch_rules 返回的当前规则自动选择执行器。工位繁忙时等待原任务，不要另建任务切换到 API。
提交前简要说明将使用算力池，提交后返回任务编号。追加修改时使用 continue_from 和 append_if_active=true 续接原任务。
Use submit_task to send development, coding, generation and test tasks to the ROAN pool by default. Keep work local only for local files, screen access, local sign-in, open discussions without a defined task, or an explicit request to run locally ("本地做").'
# the code was traded but the configuration is not in place: the same command works again
trap 'if [ "$CLAIMED" = 1 ] && [ "$FINISHED" != 1 ]; then printf "%s\n" "配置没写完，把同一条命令再跑一遍即可（15 分钟内）。" >&2; fi' EXIT

# ---- Node.js: use a working node/npx (>= 18) from PATH, else a private copy in ~/.roan/node ----
# No administrator password, no system directories, no brew, no shell profile changes.
NODE_BIN="node"; NPX_BIN="npx"; NODE_PATH_ENV=""; NODE_NEW=0; NODE_FAIL=""
VERIFY_LINE="接好后在新对话里说：用算力池的 list_my_projects 看看我能用哪些项目"

node_ok() {
  local v
  [ -x "$1" ] && [ -x "$2" ] || return 1
  v="$("$1" --version 2>/dev/null)" || return 1
  v="${v#v}"; v="${v%%.*}"
  [[ "$v" =~ ^[0-9]+$ ]] || return 1
  [ "$v" -ge 18 ]
}

# PATH for apps that do not read the user's shell PATH (Claude desktop starts npx itself)
node_path_env() {
  local out="" d
  for d in "$@" /usr/local/bin /usr/bin /bin /usr/sbin /sbin; do
    case ":$out:" in *":$d:"*) ;; *) out="${out:+$out:}$d" ;; esac
  done
  printf '%s' "$out"
}

ensure_node() {
  local node npx root="$HOME/.roan/node"
  NODE_FAIL=""; NODE_NEW=0
  node="$(command -v node 2>/dev/null || true)"; npx="$(command -v npx 2>/dev/null || true)"
  case "$node" in /*) ;; *) node="" ;; esac
  case "$npx" in /*) ;; *) npx="" ;; esac
  if [ -n "$node" ] && [ -n "$npx" ] && node_ok "$node" "$npx"; then
    NODE_BIN="$node"; NPX_BIN="$npx"; NODE_PATH_ENV="$(node_path_env "${npx%/*}" "${node%/*}")"
    return 0
  fi
  if ! node_ok "$root/current/bin/node" "$root/current/bin/npx"; then
    install_node || return 1
    NODE_NEW=1
  fi
  NODE_BIN="$root/current/bin/node"; NPX_BIN="$root/current/bin/npx"
  NODE_PATH_ENV="$(node_path_env "$root/current/bin")"
}

install_node() {
  # ROAN_NODE_DIST_URL only exists so tests can serve local fixtures.
  local dist="${ROAN_NODE_DIST_URL:-https://nodejs.org/dist}" fallback="v26.15.1" root="$HOME/.roan/node"
  local os arch key ver="" file dir tmp want="" got h f avail t rc
  local again="检查网络后把同一条命令再跑一遍；也可以从 https://nodejs.org 下载 LTS 安装包装好，再跑一遍"
  case "$(uname -s 2>/dev/null)" in
    Darwin) os=darwin ;;
    Linux) os=linux ;;
    MINGW*|MSYS*|CYGWIN*|Windows*)
      NODE_FAIL="Windows 上不能自动安装 Node.js。请从 https://nodejs.org 下载 Windows 安装包（LTS 版 .msi）装好，重开终端后再跑一遍"; return 1 ;;
    *) NODE_FAIL="这个系统不能自动安装 Node.js。请从 https://nodejs.org 下载 LTS 版装好，再跑一遍"; return 1 ;;
  esac
  case "$(uname -m 2>/dev/null)" in
    arm64|aarch64) arch=arm64 ;;
    x86_64|amd64) arch=x64 ;;
    *) NODE_FAIL="这种处理器不能自动安装 Node.js。请从 https://nodejs.org 下载 LTS 版装好，再跑一遍"; return 1 ;;
  esac
  # a shell running under Rosetta reports x86_64 on Apple silicon
  if [ "$os$arch" = darwinx64 ] && [ "$(sysctl -n hw.optional.arm64 2>/dev/null || true)" = 1 ]; then arch=arm64; fi
  for t in curl tar; do
    command -v "$t" >/dev/null 2>&1 || { NODE_FAIL="缺少 $t 命令，不能自动安装 Node.js。请从 https://nodejs.org 下载 LTS 安装包装好，再跑一遍"; return 1; }
  done
  case "$os-$arch" in darwin-*) key="osx-$arch-tar" ;; *) key="$os-$arch" ;; esac
  # newest entry whose "lts" is a name (not false) and that ships this platform's archive
  ver="$(curl -fsSL --connect-timeout 10 --max-time 60 "$dist/index.json" 2>/dev/null | tr '{' '\n' \
         | grep -E '"lts":[[:space:]]*"' | grep -F "\"$key\"" | head -n 1 \
         | sed -n 's/.*"version":[[:space:]]*"\(v[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)".*/\1/p' || true)"
  [ -n "$ver" ] || ver="$fallback"
  mkdir -p "$root" || { NODE_FAIL="建不了目录 ${root}。请检查主目录权限后再跑一遍"; return 1; }
  chmod 700 "$HOME/.roan" "$root" 2>/dev/null || true
  if node_ok "$root/$ver/bin/node" "$root/$ver/bin/npx"; then
    ln -sfn "$ver" "$root/current"; return 0
  fi
  avail="$(df -Pk "$root" 2>/dev/null | { read -r _ || true; read -r _ _ _ avail _ || true; printf '%s' "${avail:-}"; } || true)"
  if [[ "$avail" =~ ^[0-9]+$ ]] && [ "$avail" -lt 204800 ]; then
    NODE_FAIL="磁盘空间不够（安装 Node.js 需要约 200 MB）。清理一些空间后再跑一遍"; return 1
  fi
  dir="node-$ver-$os-$arch"; file="$dir.tar.gz"
  printf '%s\n' "正在安装 Node.js（约 30–50 MB，只需一次）…" >&2
  tmp="$(mktemp -d "$root/.download-XXXXXX" 2>/dev/null)" || { NODE_FAIL="建不了临时目录（磁盘可能满了）。清理一些空间后再跑一遍"; return 1; }
  rc=0
  { curl -fsSL --connect-timeout 15 --max-time 120 -o "$tmp/SHASUMS256.txt" "$dist/$ver/SHASUMS256.txt" 2>/dev/null \
    && curl -fsSL --connect-timeout 15 --max-time 900 -o "$tmp/$file" "$dist/$ver/$file" 2>/dev/null; } || rc=$?
  if [ "$rc" != 0 ]; then
    rm -rf "${tmp:?}"
    if [ "$rc" = 23 ]; then NODE_FAIL="磁盘空间不够，Node.js 没下载完。清理一些空间后再跑一遍"
    else NODE_FAIL="下载 Node.js 失败，连不上 nodejs.org（网络不通或被拦截）。$again"; fi
    return 1
  fi
  while read -r h f || [ -n "${h:-}" ]; do
    if [ "$f" = "$file" ] || [ "$f" = "*$file" ]; then want="$h"; fi
  done < "$tmp/SHASUMS256.txt"
  if command -v shasum >/dev/null 2>&1; then got="$(shasum -a 256 "$tmp/$file" 2>/dev/null || true)"
  elif command -v sha256sum >/dev/null 2>&1; then got="$(sha256sum "$tmp/$file" 2>/dev/null || true)"
  else
    rm -rf "${tmp:?}"
    NODE_FAIL="缺少 shasum / sha256sum，无法校验下载的 Node.js，没有安装。请从 https://nodejs.org 下载 LTS 安装包装好，再跑一遍"; return 1
  fi
  got="${got%% *}"
  if ! [[ "$want" =~ ^[0-9a-f]{64}$ ]] || [ "$got" != "$want" ]; then
    rm -rf "${tmp:?}"
    NODE_FAIL="下载的 Node.js 校验不符（SHA-256 与官方不一致），已删除，没有安装。可能下载不完整或被篡改，换个网络再跑一遍"; return 1
  fi
  if ! tar -xzf "$tmp/$file" -C "$tmp" 2>/dev/null || ! [ -x "$tmp/$dir/bin/node" ]; then
    rm -rf "${tmp:?}"
    NODE_FAIL="Node.js 解压失败（磁盘可能满了）。清理一些空间后再跑一遍"; return 1
  fi
  rm -rf "${root:?}/${ver:?}"
  if ! mv "$tmp/$dir" "$root/$ver"; then
    rm -rf "${tmp:?}"
    NODE_FAIL="Node.js 没装进 ${root}。请检查主目录权限和磁盘空间后再跑一遍"; return 1
  fi
  rm -rf "${tmp:?}"
  chmod -R go-w "$root/$ver" 2>/dev/null || true
  ln -sfn "$ver" "$root/current"
  if ! node_ok "$root/current/bin/node" "$root/current/bin/npx"; then
    NODE_FAIL="Node.js 装好了但运行不了（${root}/${ver}）。请从 https://nodejs.org 下载 LTS 安装包装好，再跑一遍"; return 1
  fi
  printf '%s\n' "已装好 Node.js ${ver}：${root}/current（只给这个用户用，没有改动系统目录和 shell 配置）" >&2
}

# Cursor and Gemini CLI only need some node to run this script's JSON writer: any node on PATH will do.
ensure_any_node() {
  local n
  n="$(command -v node 2>/dev/null || true)"
  case "$n" in /*) NODE_BIN="$n"; NODE_FAIL=""; return 0 ;; esac
  ensure_node
}

# For the batch helper (Python): one tab-separated line
node_report() {
  if ensure_node; then printf 'ok\t%s\t%s\t%s\n' "$NPX_BIN" "$NODE_PATH_ENV" "$NODE_NEW"
  else printf 'fail\t%s\n' "$NODE_FAIL"; fi
}

# ensure_node (ensure_any_node with $3 = any), or stop with a summary line ($1 = label, $2 = extra note)
need_node() {
  if [ "${3:-}" = any ]; then ensure_any_node && return 0
  else ensure_node && return 0; fi
  say ""
  say "${1}：没有接上——Node.js 没装上：${NODE_FAIL}${2:-}"
  say "有 1 项没有接上，见上"
  say ""
  say "$VERIFY_LINE"
  exit 1
}

# the closing summary for a single client
single_summary() {
  local line
  case "$1" in
    claude_desktop)
      local note=""
      if [ "$NODE_NEW" = 1 ]; then note="（已为你装好 Node.js）"; fi
      case "$DESKTOP_STATE" in
        restarted) line="Claude 桌面：已接好${note}，已帮你重启。新开一个对话即可" ;;
        closed) line="Claude 桌面：已接好${note}。现在打开 Claude，新开一个对话" ;;
        pending) line="Claude 桌面：配置已写好${note}，但要完全退出 Claude（按 ⌘Q，不是关窗口）再打开才生效" ;;
        same) line="Claude 桌面：已接好（配置没有变化）。如果 Claude 里还看不到算力池，完全退出 Claude（按 ⌘Q，不是关窗口）再打开" ;;
        *) line="Claude 桌面：已接好${note}。请完全退出后重新打开，再新开一个对话" ;;
      esac ;;
    codex) line="Codex：已接好。请重新打开 Codex" ;;
    claude_code) line="Claude Code：已接好。请新开一个 Claude Code 会话" ;;
    cursor) line="Cursor：已接好。请完全退出后重新打开 Cursor" ;;
    gemini) line="Gemini CLI：已接好。请新开一个 gemini 会话" ;;
    orca) line="Orca：已接好。在 Orca 里新开 Claude Code / Codex 会话" ;;
    ar) line="ar.py：已接好。现在就可以用，例如：ar.py workers" ;;
    *) return 0 ;;
  esac
  say ""
  say "$line"
  say ""
  say "$VERIFY_LINE"
}

desktop_running() { pgrep -x Claude >/dev/null 2>&1; }

# macOS only, after Claude desktop's configuration was written (single, --code and --clients modes): the app reads it only at start, so offer to
# quit it normally (no kill) and open it again. Sets DESKTOP_STATE for single_summary:
#   same (this run changed nothing) | closed (not running) | restarted | pending (the user must quit and reopen)
# The answer is read from the terminal itself (the key was read from it too, hidden); ROAN_TTY exists only so
# tests can stand in for /dev/tty. Everything it prints goes to stderr; batch mode reads DESKTOP_STATE from stdout.
desktop_restart() {
  local tty="${ROAN_TTY:-/dev/tty}" answer="" waited=0
  DESKTOP_STATE=""
  [ "$(uname -s 2>/dev/null)" = Darwin ] || return 0
  if [ "$DESKTOP_CHANGED" != 1 ]; then DESKTOP_STATE=same; return 0; fi
  if ! desktop_running; then DESKTOP_STATE=closed; return 0; fi
  DESKTOP_STATE=pending
  [ "$NO_RESTART" = 1 ] && return 0
  ( : <"$tty" ) 2>/dev/null || return 0
  printf '\n' >&2
  printf '%s' "现在帮你重启 Claude 桌面让它生效吗？正在进行的对话会中断。回车＝重启，输入 n＝稍后自己重启：" >&2
  read -r answer 2>/dev/null <"$tty" || { printf '\n' >&2; return 0; }
  answer="$(printf '%s' "$answer" | tr -d '[:space:]')"
  case "$answer" in ""|y|Y|yes|Yes|YES|是|好) ;; *) return 0 ;; esac
  osascript -e 'tell application "Claude" to quit' >/dev/null 2>&1 || { printf '%s\n' "没能让 Claude 退出。" >&2; return 0; }
  while desktop_running; do
    waited=$((waited + 1))
    if [ "$waited" -gt 30 ]; then printf '%s\n' "Claude 15 秒内没有退出（可能有对话框在等你确认）。" >&2; return 0; fi
    sleep 0.5
  done
  open -a Claude >/dev/null 2>&1 || { printf '%s\n' "Claude 已退出，但没能重新打开。" >&2; return 0; }
  DESKTOP_STATE=restarted
}

main() {
  local SERVER="__AR_SERVER_URL__" CODE="" AUTO=0 CLIENT="" INSTANCE="roan" PROJECT="" UNINSTALL=0
  # Reserve batch mode before legacy options can consume --clients as a value.
  local option
  for option in "$@"; do
    case "$option" in
      --clients|--clients=*) batch_config "$@"; return ;;
    esac
  done
  while [ $# -gt 0 ]; do
    case "$1" in
      --code) CODE="${2:-}"; shift 2 ;;
      --code=*) CODE="${1#--code=}"; shift ;;
      --server) SERVER="${2:-}"; shift 2 ;;
      --client) CLIENT="${2:-}"; shift 2 ;;
      --auto) AUTO=1; shift ;;
      --instance) INSTANCE="${2:-}"; shift 2 ;;
      --uninstall) UNINSTALL=1; shift ;;
      --no-restart) NO_RESTART=1; shift ;;
      # --project <name>: bind this directory to a project; bare --project: only write the
      # project-level Cursor rule/command into this directory. Both make Cursor files project-level.
      --project) PROJECT_LEVEL=1; shift
        if [ $# -gt 0 ] && [[ "$1" != -* ]]; then PROJECT="$1"; shift; fi ;;
      --project=*) PROJECT_LEVEL=1; PROJECT="${1#--project=}"; shift ;;
      *) die "用法：__INSTALL_CURL__ '<实例>/install/connect.sh' | bash -s -- --code 'ecc_...'" ;;
    esac
  done
  if [ "$UNINSTALL" = 1 ]; then
    uninstall_rules "$CLIENT"
    return
  fi
  [[ "$SERVER" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]] || die "实例地址不对：$SERVER"
  if [ -n "$PROJECT" ]; then
    # a working directory's connector is bound to one project. Claude Code and Cursor read a
    # directory-level MCP config; the key stays in the environment (or the user-level config), never here.
    [ -n "$CLIENT" ] && [ "$AUTO" = 0 ] && [ -z "$CODE" ] || die "--project 只能和 --client claude_code 或 --client cursor 一起用"
    [[ "$INSTANCE" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$ ]] || die "请检查实例名"
    case "$CLIENT" in
      claude_code|cursor)
        write_project_config "$CLIENT" "$INSTANCE" "$SERVER" "$PROJECT"
        ensure_rule_text "$SERVER"
        install_client_rules "$CLIENT"
        print_usage_lines
        return ;;
      claude_desktop|codex|gemini|orca)
        say "这个客户端没有目录级配置，不能用 --project 绑定目录；派单时会按 repo 或显式 project 自动判断项目。"
        PROJECT="" ;;
      *) die "请选择 claude_code 或 cursor" ;;
    esac
  fi
  if [ -n "$CLIENT" ]; then
    [[ "$AUTO" = 0 && -z "$CODE" && "$INSTANCE" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$ ]] || die "请检查接入参数"
    local TARGET SECRET="${ROAN_KEY:-}"
    unset ROAN_KEY
    case "$CLIENT" in
      claude_desktop)
        need_node "Claude 桌面"
        TARGET="$(desktop_file)" ;;
      claude_code)
        command -v claude >/dev/null || die "需要 Claude Code"
        TARGET="${CLAUDE_CONFIG_DIR:-$HOME}/.claude.json" ;;
      codex) TARGET="${CODEX_HOME:-$HOME/.codex}/config.toml" ;;
      cursor)
        [ -d "$HOME/.cursor" ] || die "未检测到 ~/.cursor，请先启动 Cursor。"
        need_node "Cursor" "" any
        TARGET="$HOME/.cursor/mcp.json" ;;
      gemini)
        command -v gemini >/dev/null 2>&1 || die "需要 Gemini CLI"
        need_node "Gemini CLI" "" any
        TARGET="$(gemini_file)" ;;
      orca)
        command -v claude >/dev/null 2>&1 || command -v codex >/dev/null 2>&1 || die "Orca 需要本机装 Claude Code 或 Codex"
        TARGET="" ;;
      *) die "请选择 claude_desktop、claude_code、codex、cursor、orca 或 gemini" ;;
    esac
    if [ -z "$SECRET" ]; then
      read -rs -p "粘贴个人接入密钥并回车（输入隐藏）：" SECRET </dev/tty
      printf '\n' >&2
    fi
    [[ "$SECRET" =~ ^ark_c_[A-Za-z0-9_-]{20,}$ ]] || die "密钥格式不对"
    ensure_rule_text "$SERVER"
    if [ "$CLIENT" = orca ]; then
      write_orca_configs "$INSTANCE" "$SERVER" "$SECRET"
      orca_done "$INSTANCE"
    else
      write_config "$CLIENT" "$INSTANCE" "$SERVER" "$TARGET" "$SECRET"
    fi
    print_usage_lines
    if [ "$CLIENT" = claude_desktop ]; then desktop_restart; fi
    single_summary "$CLIENT"
    return
  fi
  if [ "$AUTO" = 1 ]; then
    [[ -z "$CODE" && "$INSTANCE" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$ ]] || die "请检查实例名和接入参数"
    [[ "${ROAN_KEY:-}" =~ ^ark_c_[A-Za-z0-9_-]{20,}$ ]] || die "请先设置 ROAN_KEY"
    ensure_rule_text "$SERVER"
    auto_config "$SERVER" "$INSTANCE"
    print_usage_lines
    return
  fi
  [[ "$CODE" =~ ^ecc_[A-Za-z0-9_-]{20,}$ ]] || die "缺少接入码：--code 'ecc_...'（在后台「添加接入方」生成）"
  command -v curl >/dev/null 2>&1 || die "需要 curl"

  # 1. what is this code for? (does not use the code up)
  local resp
  resp="$(claim "$SERVER" "$CODE" "&check=1")" || exit 1
  local TYPE INST KIND SESSION URL NAME LABEL
  TYPE="$(val "$resp" AR_CLIENT_TYPE)"; INST="$(val "$resp" AR_INSTANCE)"; KIND="$(val "$resp" AR_KIND)"
  NAME="$(val "$resp" AR_NAME)"; LABEL="$(val "$resp" AR_CLIENT_LABEL)"
  SESSION="$(val "$resp" AR_SESSION)"; URL="$(val "$resp" AR_SERVER_URL)"
  [[ "$INST" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$ ]] || die "服务器返回的实例名不对"
  [[ "$URL" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]] || die "服务器返回的实例地址不对"
  [[ "$SESSION" =~ ^[A-Za-z0-9._-]{0,40}$ ]] || die "服务器返回的会话名不对"

  # 2. is this machine ready for that client? (nothing has been written yet, the code is still good)
  local FILE=""
  case "$TYPE" in
    claude_desktop|cursor)
      if [ "$TYPE" = cursor ]; then
        FILE="$HOME/.cursor/mcp.json"
        [ -d "$HOME/.cursor" ] || die "未检测到 ~/.cursor，请先启动 Cursor。"
        need_node "Cursor" "（接入码还没用掉，没有改动任何配置文件）" any
      else
        FILE="$(desktop_file)"
        need_node "Claude 桌面" "（接入码还没用掉，没有改动任何配置文件）"
      fi
      if [ -s "$FILE" ] && ! AR_FILE="$FILE" "$NODE_BIN" -e 'JSON.parse(require("fs").readFileSync(process.env.AR_FILE,"utf8"))' >/dev/null 2>&1; then
        die "现有配置不是合法的 JSON，没有改动它：${FILE}（先修好或挪走它，再跑一遍；接入码还没用掉）"
      fi ;;
    codex) FILE="${CODEX_HOME:-$HOME/.codex}/config.toml" ;;
    claude_code)
      command -v claude >/dev/null 2>&1 || die "这台机器没有 claude 命令（Claude Code）。装好后把同一条命令再跑一遍（接入码还没用掉）。"
      FILE="$HOME/.claude.json" ;;
    orca)
      command -v claude >/dev/null 2>&1 || command -v codex >/dev/null 2>&1 || die "Orca 需要本机装 Claude Code 或 Codex。装好后把同一条命令再跑一遍（接入码还没用掉）。" ;;
    gemini)
      command -v gemini >/dev/null 2>&1 || die "需要 Gemini CLI"
      need_node "Gemini CLI" "（接入码还没用掉，没有改动任何配置文件）" any
      FILE="$(gemini_file)" ;;
    ar) FILE="$HOME/.config/agent-runtime/client.env" ;;
    *) die "这个接入码的客户端类型（${TYPE}）不需要在机器上配置" ;;
  esac

  # 3. trade the code for the key (now the code is used)
  resp="$(claim "$SERVER" "$CODE" "")" || exit 1
  CLAIMED=1
  local KEY
  RULE_TEXT="$(printf '%s\n' "$resp" | sed -n 's/^AR_RULE[0-9][0-9]*=//p')"
  rule_text_ok "$RULE_TEXT" || RULE_TEXT="$FALLBACK_RULE_TEXT"
  KEY="$(val "$resp" AR_KEY)"; resp=""
  [[ "$KEY" =~ ^ark_c_[A-Za-z0-9_-]{20,}$ ]] || die "服务器没有返回 Key"

  # 4. write that client's configuration
  if [ "$TYPE" = orca ]; then
    write_orca_configs "$INST" "$URL" "$KEY"
  else
    write_config "$TYPE" "$INST" "$URL" "$FILE" "$KEY"
  fi
  KEY=""

  # 5. a session: its standard start prompt
  if [ "$KIND" = "session" ] && [ -n "$SESSION" ]; then
    session_prompt "$TYPE" "$SESSION"
  fi

  FINISHED=1
  print_usage_lines
  if [ "$TYPE" = claude_desktop ]; then desktop_restart; fi
  say ""
  case "$TYPE" in
    claude_desktop)
      if [ -n "$DESKTOP_STATE" ]; then say "已接入：${NAME}（${LABEL}）。"
      else say "已接入：${NAME}（${LABEL}）。重启 Claude 后生效。"; fi ;;
    codex) say "已接入：${NAME}（${LABEL}）。重启 Codex 后生效。" ;;
    claude_code) say "已接入：${NAME}（${LABEL}）。重启 Claude Code 后生效。" ;;
    cursor) say "已接入：${NAME}（${LABEL}）。重启 Cursor 后生效。" ;;
    orca) orca_done "$INST" ;;
    ar) say "已接入：${NAME}（${LABEL}）。现在就可以用，例如：ar.py workers" ;;
  esac
  single_summary "$TYPE"
}

desktop_file() {
  if [ "$(uname -s)" = "Darwin" ]; then printf '%s\n' "$HOME/Library/Application Support/Claude/claude_desktop_config.json"
  else printf '%s\n' "$HOME/.config/Claude/claude_desktop_config.json"; fi
}

gemini_file() {
  command -v gemini >/dev/null 2>&1 || die "需要 Gemini CLI"
  local file="${GEMINI_CLI_HOME:-$HOME/.gemini}/settings.json"
  if [ -s "$file" ] && ! AR_FILE="$file" "$NODE_BIN" -e '
    const c = JSON.parse(require("fs").readFileSync(process.env.AR_FILE, "utf8"));
    const object = v => v !== null && typeof v === "object" && !Array.isArray(v);
    if (!object(c) || ("mcpServers" in c && !object(c.mcpServers))) process.exit(1);
  ' >/dev/null 2>&1; then
    die "Gemini CLI 配置无效，请先检查 ${file}，原文件没有改动。"
  fi
  printf '%s\n' "$file"
}

auto_config() {
  local URL="$1" INST="$2" FILE KEY="$ROAN_KEY" found=0 failed=0
  unset ROAN_KEY
  FILE="$(desktop_file)"
  if [ -d "$(dirname "$FILE")" ] || [ -d /Applications/Claude.app ] || [ -d "$HOME/Applications/Claude.app" ]; then
    found=1
    if ensure_node; then
      write_config claude_desktop "$INST" "$URL" "$FILE" "$KEY"
    else
      say "跳过 Claude 桌面：Node.js 没装上：${NODE_FAIL}"; failed=1
    fi
  fi
  FILE="${CODEX_HOME:-$HOME/.codex}/config.toml"
  if command -v codex >/dev/null 2>&1 || [ -d "$(dirname "$FILE")" ] || [ -d /Applications/Codex.app ] || [ -d "$HOME/Applications/Codex.app" ]; then
    found=1
    write_config codex "$INST" "$URL" "$FILE" "$KEY"
  fi
  if command -v claude >/dev/null 2>&1; then
    found=1
    write_config claude_code "$INST" "$URL" "${CLAUDE_CONFIG_DIR:-$HOME}/.claude.json" "$KEY"
  fi
  if [ -d "$HOME/.cursor" ]; then
    found=1
    if ensure_any_node; then
      # Match the workbench JSON even when --instance specifies a project.
      write_config cursor roan "$URL" "$HOME/.cursor/mcp.json" "$KEY"
    else
      say "跳过 Cursor：Node.js 没装上：${NODE_FAIL}"; failed=1
    fi
  fi
  if command -v gemini >/dev/null 2>&1; then
    found=1
    if ensure_any_node && FILE="$(gemini_file)"; then
      write_config gemini "$INST" "$URL" "$FILE" "$KEY"
    else
      failed=1
    fi
  fi
  [ "$found" = 1 ] || die "未检测到 Claude 桌面、Codex、Claude Code、Cursor 或 Gemini CLI。"
  [ "$failed" = 0 ] || return 1
}

# Orca runs the local claude / codex CLIs, which read their own MCP config: write whichever are installed.
write_orca_configs() {
  local INST="$1" URL="$2" KEY="$3" any=0
  if command -v claude >/dev/null 2>&1; then
    any=1
    write_config claude_code "$INST" "$URL" "${CLAUDE_CONFIG_DIR:-$HOME}/.claude.json" "$KEY"
  fi
  if command -v codex >/dev/null 2>&1; then
    any=1
    write_config codex "$INST" "$URL" "${CODEX_HOME:-$HOME/.codex}/config.toml" "$KEY"
  fi
  [ "$any" = 1 ] || die "Orca 需要本机装 Claude Code 或 Codex"
}

orca_done() {
  say "已接入 Orca。在 Orca 里新开的 Claude Code / Codex 会话即可用 ${1} 的派单工具；已开的会话需重开。"
}

write_config() {
  local TYPE="$1" INST="$2" URL="$3" FILE="$4" KEY="$5" BACKUP=""
  case "$TYPE" in
    claude_desktop|cursor|gemini)
      mkdir -p "$(dirname "$FILE")"; backup "$FILE"
      local wrote
      wrote="$(AR_TYPE="$TYPE" AR_FILE="$FILE" AR_INST="$INST" AR_URL="$URL/mcp" AR_KEY="$KEY" \
        AR_NPX="$NPX_BIN" AR_PATH="$NODE_PATH_ENV" "$NODE_BIN" -e '
        const fs = require("fs"), f = process.env.AR_FILE;
        let c = {};
        if (fs.existsSync(f)) { const t = fs.readFileSync(f, "utf8"); if (t.trim()) c = JSON.parse(t); }
        if (typeof c !== "object" || c === null || Array.isArray(c)) throw new Error("not an object");
        if (typeof c.mcpServers !== "object" || c.mcpServers === null || Array.isArray(c.mcpServers)) c.mcpServers = {};
        const { AR_INST: name, AR_URL: url } = process.env;
        const before = JSON.stringify(c.mcpServers[name]);
        const authorization = "Bearer " + process.env.AR_KEY;
        if (process.env.AR_TYPE === "gemini") {
          c.mcpServers[name] = { httpUrl: url, headers: { Authorization: authorization } };
        } else if (process.env.AR_TYPE === "cursor") {
          c.mcpServers[name] = { url, headers: { Authorization: authorization } };
        } else {
          const args = ["-y", "mcp-remote", url, "--header", "Authorization:${AUTH_HEADER}"];
          if (url.startsWith("http://")) args.push("--allow-http");
          // an absolute npx plus PATH: the desktop app does not read the shell PATH
          const env = { AUTH_HEADER: authorization };
          if (process.env.AR_PATH) env.PATH = process.env.AR_PATH;
          c.mcpServers[name] = { command: process.env.AR_NPX || "npx", args, env };
        }
        const tmp = f + ".tmp-" + process.pid;
        fs.writeFileSync(tmp, JSON.stringify(c, null, 2) + "\n", { mode: 0o600 });
        fs.renameSync(tmp, f);
        process.stdout.write(before === JSON.stringify(c.mcpServers[name]) ? "same" : "changed");
      ' 2>/dev/null)" || die "没写成：${FILE}（原文件没有变）"
      if [ "$TYPE" = claude_desktop ] && [ "$wrote" != same ]; then DESKTOP_CHANGED=1; fi
      chmod 600 "$FILE"
      if [ "$TYPE" = gemini ]; then
        say "已接入 Gemini CLI。新开 gemini 会话即可用 ${INST} 的派单工具。"
      else
        local label="Claude 桌面"
        if [ "$TYPE" = cursor ]; then label="Cursor"; fi
        say "已写入 ${label}的配置：${FILE}（mcpServers.${INST}）"
      fi ;;
    codex)
      mkdir -p "$(dirname "$FILE")"; backup "$FILE"
      local TMP="$FILE.tmp-$$"
      # drop an earlier [mcp_servers.<name>] table (and its sub-tables), keep everything else as it is
      if [ -f "$FILE" ]; then
        awk -v n="$INST" '
          BEGIN { a = "[mcp_servers." n "]"; b = "[mcp_servers." n "."; c = "[mcp_servers.\"" n "\"]"; d = "[mcp_servers.\"" n "\"." }
          /^[[:space:]]*\[/ { l = $0; sub(/^[[:space:]]+/, "", l)
                              skip = (index(l, a) == 1 || index(l, b) == 1 || index(l, c) == 1 || index(l, d) == 1) }
          !skip { lines[++k] = $0 }
          END { while (k > 0 && lines[k] ~ /^[[:space:]]*$/) k--; for (i = 1; i <= k; i++) print lines[i] }
        ' "$FILE" > "$TMP"
        [ -s "$TMP" ] && printf '\n' >> "$TMP"
      else : > "$TMP"; fi
      # http_headers: a static header in the file itself (the desktop app does not see shell environment variables)
      printf '[mcp_servers.%s]\nurl = "%s/mcp"\nhttp_headers = { "Authorization" = "Bearer %s" }\n' "$INST" "$URL" "$KEY" >> "$TMP"
      chmod 600 "$TMP"; mv -f "$TMP" "$FILE"
      say "已写入 Codex 的配置：${FILE}（[mcp_servers.$INST]）"
      if command -v codex >/dev/null 2>&1 && ! codex mcp get "$INST" 2>/dev/null | grep -q 'http_headers: Authorization'; then
        say "注意：本机的 codex 没有认出这段配置里的 http_headers，可能版本太旧；升级 codex 后再试。"
      fi ;;
    claude_code)
      backup "$FILE"
      claude mcp remove --scope user "$INST" >/dev/null 2>&1 || true
      claude mcp add --scope user --transport http "$INST" "$URL/mcp" --header "Authorization: Bearer $KEY" >/dev/null 2>&1 \
        || die "claude mcp add 没成功。"
      say "已写入 Claude Code 的配置：${FILE}（${INST}）" ;;
    ar)
      mkdir -p "$(dirname "$FILE")"; backup "$FILE"
      local TMP="$FILE.tmp-$$"
      printf 'AGENT_RUNTIME_SERVER_URL=%s\nAGENT_RUNTIME_CLIENT_KEY=%s\n' "$URL" "$KEY" > "$TMP"
      chmod 600 "$TMP"; mv -f "$TMP" "$FILE"
      say "已写入 ar.py 的接入配置：$FILE" ;;
  esac
  [ -n "$BACKUP" ] && say "原文件已备份：$BACKUP"
  install_client_rules "$TYPE"
  return 0
}

# bind this working directory to one project. The file carries only the project header and a
# reference to the personal key (ROAN_KEY); the key itself is never written into a repository directory.
write_project_config() {
  local TYPE="$1" INST="$2" SERVER="$3" PROJECT="$4" FILE REL AUTH PATTERN TOP PREFIX EXCLUDE
  case "$PROJECT" in
    *'"'*|*\\*|*$'\n'*|*$'\r'*) die "项目名不能包含引号、反斜杠或换行" ;;
  esac
  PROJECT="$(printf '%s' "$PROJECT" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
  [ -n "$PROJECT" ] || die "请给出项目名：--project <项目名>"
  case "$TYPE" in
    claude_code) FILE="$PWD/.mcp.json"; REL=".mcp.json"; AUTH='${ROAN_KEY}' ;;
    cursor) FILE="$PWD/.cursor/mcp.json"; REL=".cursor/mcp.json"; AUTH='${env:ROAN_KEY}' ;;
    *) die "这个客户端不支持目录级项目绑定" ;;
  esac
  mkdir -p "$(dirname "$FILE")"
  backup "$FILE"
  {
    printf '{\n  "mcpServers": {\n    "%s": {\n' "$INST"
    if [ "$TYPE" = claude_code ]; then printf '      "type": "http",\n'; fi
    printf '      "url": "%s/mcp",\n' "$SERVER"
    printf '      "headers": {\n        "Authorization": "Bearer %s",\n        "X-Roan-Project": "%s"\n      }\n' "$AUTH" "$PROJECT"
    printf '    }\n  }\n}\n'
  } > "$FILE"
  chmod 600 "$FILE"
  say "已把当前目录绑定到项目「${PROJECT}」：${FILE}（${INST}）"
  say "个人密钥仍从环境变量 ROAN_KEY 读取（或用户级配置），这个文件里没有密钥。"
  TOP="$(git -C . rev-parse --show-toplevel 2>/dev/null || true)"
  if [ -n "$TOP" ] && [ -d "$TOP/.git" ]; then
    PREFIX="$(git -C . rev-parse --show-prefix 2>/dev/null || true)"
    PATTERN="${PREFIX}${REL}"
    EXCLUDE="$TOP/.git/info/exclude"
    mkdir -p "$(dirname "$EXCLUDE")"
    if ! grep -qxF "$PATTERN" "$EXCLUDE" 2>/dev/null; then
      if [ -s "$EXCLUDE" ] && [ -n "$(tail -c 1 "$EXCLUDE")" ]; then printf '\n' >> "$EXCLUDE"; fi
      printf '%s\n' "$PATTERN" >> "$EXCLUDE"
    fi
    say "已把 ${PATTERN} 加入 ${EXCLUDE}（不改动 .gitignore）。"
  else
    say "当前目录不在 git 仓库里；如果以后纳入版本管理，请把 ${REL} 加入 .gitignore。"
  fi
  say "重启 Claude Code / Cursor 后生效；不带 --project 时行为不变。"
}

# ---- user-level default dispatch rule + /roan command ----
claude_dir() { printf '%s\n' "${CLAUDE_CONFIG_DIR:-$HOME/.claude}"; }
codex_dir() { printf '%s\n' "${CODEX_HOME:-$HOME/.codex}"; }
gemini_dir() { printf '%s\n' "${GEMINI_CLI_HOME:-$HOME/.gemini}"; }

rule_text_ok() {
  case "$1" in *submit_task*) ;; *) return 1 ;; esac
  case "$1" in *AR_KEY*|*ark_c_*|*AR_CLIENT_TYPE*) return 1 ;; esac
  return 0
}

# Prefer the server's text (GET /v1/dispatch-rules/text); fall back to the same text built into this script.
ensure_rule_text() {
  local server="$1" fetched=""
  if rule_text_ok "${RULE_TEXT:-}"; then return 0; fi
  if command -v curl >/dev/null 2>&1; then
    fetched="$(curl -fsS --connect-timeout 2 --max-time 4 "$server/v1/dispatch-rules/text" 2>/dev/null || true)"
    if rule_text_ok "$fetched"; then RULE_TEXT="$fetched"; return 0; fi
  fi
  RULE_TEXT="$FALLBACK_RULE_TEXT"
}

# Replace the marked block in place, or append it; never appends a second copy. Pure bash (no grep/awk/mv needed).
upsert_block() {
  local file="$1" text="$2" line out="" skip=0
  mkdir -p "$(dirname "$file")"
  if [ -f "$file" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
      if [ "$skip" = 1 ]; then
        case "$line" in *"$ROAN_RULE_END"*) skip=0 ;; esac
        continue
      fi
      case "$line" in *"$ROAN_RULE_BEGIN"*) skip=1; continue ;; esac
      out+="$line"$'\n'
    done < "$file"
  fi
  while [[ "$out" == *$'\n\n' ]]; do out="${out%$'\n'}"; done
  if [ -n "$out" ]; then
    printf '%s\n%s\n%s\n%s\n' "$out" "$ROAN_RULE_BEGIN" "$text" "$ROAN_RULE_END" > "$file"
  else
    printf '%s\n%s\n%s\n' "$ROAN_RULE_BEGIN" "$text" "$ROAN_RULE_END" > "$file"
  fi
  chmod 600 "$file" 2>/dev/null || true
}

remove_block() {
  local file="$1" line out="" skip=0 saw=0
  [ -f "$file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    if [ "$skip" = 1 ]; then
      case "$line" in *"$ROAN_RULE_END"*) skip=0 ;; esac
      continue
    fi
    case "$line" in *"$ROAN_RULE_BEGIN"*) skip=1; saw=1; continue ;; esac
    out+="$line"$'\n'
  done < "$file"
  [ "$saw" = 1 ] || return 0
  while [[ "$out" == *$'\n\n' ]]; do out="${out%$'\n'}"; done
  printf '%s' "$out" > "$file"
}

has_marker() {
  local file="$1" line
  [ -f "$file" ] || return 1
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in *"$ROAN_RULE_BEGIN"*) return 0 ;; esac
  done < "$file"
  return 1
}

remove_marked_file() {
  local file="$1"
  has_marker "$file" || return 0
  if command -v rm >/dev/null 2>&1; then rm -f "$file"; else : > "$file"; fi
}

write_command_file() {
  local file="$1"
  mkdir -p "$(dirname "$file")"
  printf '%s\n%s\n%s\n' "$ROAN_RULE_BEGIN" "$ROAN_COMMAND_TEXT" "$ROAN_RULE_END" > "$file"
  chmod 600 "$file" 2>/dev/null || true
}

cursor_project_root() {
  local root=""
  if [ "$PROJECT_LEVEL" = 1 ]; then printf '%s\n' "$PWD"; return 0; fi
  if command -v git >/dev/null 2>&1; then
    root="$(git rev-parse --show-toplevel 2>/dev/null || true)"
  fi
  [ -n "$root" ] || return 1
  printf '%s\n' "$root"
}

write_cursor_project_files() {
  local root="$1" rule="$root/.cursor/rules/roan-pool.mdc"
  mkdir -p "$(dirname "$rule")"
  {
    printf '%s\n' '---'
    printf '%s\n' 'description: ROAN 算力池默认派单规则'
    printf '%s\n' 'alwaysApply: true'
    printf '%s\n' '---'
    printf '%s\n%s\n%s\n' "$ROAN_RULE_BEGIN" "$RULE_TEXT" "$ROAN_RULE_END"
  } > "$rule"
  chmod 600 "$rule" 2>/dev/null || true
  write_command_file "$root/.cursor/commands/roan.md"
}

paste_rule_text() {
  say "----------------------------------------------------------------"
  say "$RULE_TEXT"
  say "----------------------------------------------------------------"
}

install_client_rules() {
  local TYPE="$1" root
  case "$TYPE" in
    claude_code)
      upsert_block "$(claude_dir)/CLAUDE.md" "$RULE_TEXT"
      write_command_file "$(claude_dir)/commands/roan.md" ;;
    codex)
      upsert_block "$(codex_dir)/AGENTS.md" "$RULE_TEXT"
      write_command_file "$(codex_dir)/prompts/roan.md" ;;
    gemini)
      upsert_block "$(gemini_dir)/GEMINI.md" "$RULE_TEXT" ;;
    cursor)
      if root="$(cursor_project_root)"; then
        write_cursor_project_files "$root"
      else
        say ""
        say "Cursor 的用户级规则不在文件里：打开 Cursor 设置 → Rules，把下面这段粘贴进去（或在仓库目录 / 带 --project 重跑本命令，写入项目级 .cursor/rules/roan-pool.mdc 和 /roan 命令）："
        paste_rule_text
      fi ;;
    claude_desktop)
      say ""
      say "Claude 桌面 / 网页没有说明文件：打开 设置 → 个人偏好，把下面这段粘贴进去："
      paste_rule_text ;;
  esac
}

uninstall_rules() {
  local client="$1" all=0 root
  [ -z "$client" ] && all=1
  if [ "$all" = 1 ] || [ "$client" = claude_code ] || [ "$client" = orca ]; then
    remove_block "$(claude_dir)/CLAUDE.md"
    remove_marked_file "$(claude_dir)/commands/roan.md"
  fi
  if [ "$all" = 1 ] || [ "$client" = codex ] || [ "$client" = orca ]; then
    remove_block "$(codex_dir)/AGENTS.md"
    remove_marked_file "$(codex_dir)/prompts/roan.md"
  fi
  if [ "$all" = 1 ] || [ "$client" = gemini ]; then
    remove_block "$(gemini_dir)/GEMINI.md"
  fi
  if [ "$all" = 1 ] || [ "$client" = cursor ]; then
    if root="$(cursor_project_root)"; then
      remove_marked_file "$root/.cursor/rules/roan-pool.mdc"
      remove_marked_file "$root/.cursor/commands/roan.md"
    fi
  fi
  say "已移除 ROAN 算力池规则块与 /roan 命令（如有）。"
}

print_usage_lines() {
  say ""
  say "怎么派单："
  say "  ① 直接说任务即可，默认进算力池"
  say "  ② 想确保派出就用「/roan 任务描述」"
  say "  ③ 想在本机做就说「本地做」"
}

session_prompt() {
    local TYPE="$1" SESSION="$2"
    local CHECK="check_inbox(target=\"$SESSION\")" ACK="ack_ticket(task_id)" DONE="done_ticket(task_id, receipt=\"做了什么、结果在哪、没做成的部分和原因\")"
    if [ "$TYPE" = "ar" ]; then
      CHECK="ar.py inbox $SESSION"; ACK="ar.py ack <id>"; DONE="ar.py done <id> \"做了什么、结果在哪、没做成的部分和原因\""
    fi
    say ""
    say "把下面这段交给会话「${SESSION}」作为启动提示词："
    say "----------------------------------------------------------------"
    say "你是会话「${SESSION}」。每 3 分钟做一轮："
    say "1. 查收：$CHECK"
    say "2. 没有单子：这一轮什么都不做。"
    say "3. 有单子：从最早的一张开始，一次一张："
    say "   a. $ACK    —— 先收单，再动手"
    say "   b. 按单子的 prompt 把事情做完"
    say "   c. $DONE"
    say "4. 做不了的单子也要 done，回执里写明原因，不要放着不管。"
    say "5. 每轮都要查收一次，哪怕手上有事：查收本身就是你的在线心跳。"
    say "----------------------------------------------------------------"
}

say() { printf '%s\n' "$*"; }
die() { printf '%s\n' "$*" >&2; exit 1; }

# value of NAME=... in the server's answer (taken as text, never evaluated)
val() { printf '%s\n' "$1" | sed -n "s/^$2=//p" | head -n 1; }

# POST the code; prints the answer's name=value lines, or explains the refusal and fails
claim() {
  local out status body
  out="$(curl -sS -X POST -H 'Content-Type: application/json' -d "{\"code\":\"$2\"}" -w '\n%{http_code}' \
         "$1/v1/connect/claim?format=sh$3")" || { printf '%s\n' "连不上调度中心：$1" >&2; return 1; }
  status="${out##*$'\n'}"; body="${out%$'\n'*}"
  if [ "$status" != "200" ]; then
    case "$body" in
      *CONNECT_CODE_USED*) printf '%s\n' "这个接入码已经用过，而且它的 Key 已经连通过（或已被吊销）。要重新接入，请在后台重新生成一条命令。" >&2 ;;
      *CONNECT_CODE_VOID*) printf '%s\n' "这条命令已作废：后台之后又为同一个接入方生成过新的命令。请用最新的那一条。" >&2 ;;
      *CONNECT_CODE_EXPIRED*) printf '%s\n' "这个接入码过期了（15 分钟有效）。请在后台重新生成一条命令。" >&2 ;;
      *CONNECT_CODE_INVALID*) printf '%s\n' "接入码不对。请从后台完整复制那条命令。" >&2 ;;
      *) printf '%s\n' "调度中心拒绝了请求（HTTP ${status}）。" >&2 ;;
    esac
    return 1
  fi
  printf '%s\n' "$body"
}

# copy an existing file aside before it is changed; sets BACKUP (a variable of main)
backup() {
  [ -f "$1" ] || return 0
  local b="$1.bak-$(date +%Y%m%d-%H%M%S)" n=1
  while [ -e "$b" ]; do n=$((n + 1)); b="$1.bak-$(date +%Y%m%d-%H%M%S)-$n"; done
  cp -p "$1" "$b"; chmod 600 "$b"; BACKUP="$b"
}

# Batch mode only accepts user-level targets. Validate the entire command before
# probing clients, reading a key or touching any files.
batch_config() {
  local clients="" item remaining seen="" secret
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --clients|--clients=*)
        [ -z "$clients" ] || die "不能重复指定 --clients"
        if [ "$1" = --clients ]; then shift; clients="${1:-}"
        else clients="${1#--clients=}"; fi
        [ -n "$clients" ] || die "--clients 不能为空" ;;
      --instance|--server)
        case ",$seen," in *,"$1",*) die "请勿重复指定参数" ;; esac
        seen="$seen,$1"
        if [ "$1" = --instance ]; then INSTANCE="${2:-}"; else SERVER="${2:-}"; fi
        shift
        [ "$#" -gt 0 ] || die "缺少参数值" ;;
      --no-restart) NO_RESTART=1 ;;
      *) die "--clients 只能搭配 --instance 和 --server，不能与单选、自动、项目、接入码或卸载参数混用" ;;
    esac
    shift
  done
  remaining="$clients,"
  while [ -n "$remaining" ]; do
    item="${remaining%%,*}"; remaining="${remaining#*,}"
    case "$item" in
      claude_desktop|claude_code|codex|cursor|gemini|orca) ;;
      *) die "--clients 含空项或不支持的客户端" ;;
    esac
  done
  [[ "$INSTANCE" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$ ]] || die "请检查实例名"
  [[ "$SERVER" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]] || die "请检查实例地址"
  if [[ "$SERVER" == http://* && ! "$SERVER" =~ ^http://(localhost|127[.]0[.]0[.]1)(:[0-9]{1,5})?$ ]]; then
    die "远端站点必须使用 HTTPS，请从 HTTPS 站点重新复制安装命令"
  fi
  local py_help="批量配置需要 Python 3.8 以上版本。请从 https://www.python.org/downloads/ 安装 Python 3.11 或更新版本，重开终端执行 python3 --version 确认后重试。"
  command -v python3 >/dev/null 2>&1 || die "$py_help"
  # Never pass a key as an external command argument or via the helper environment.
  export -n secret
  secret="${ROAN_KEY:-}"
  unset ROAN_KEY
  python3 -I -B -c 'import sys; sys.exit(sys.version_info < (3, 8))' </dev/null 2>/dev/null || die "$py_help"
  local node_src
  node_src="$(declare -f node_ok node_path_env ensure_node install_node node_report)"
  # the same restart as the single-client modes, run by the helper once everything is configured
  local restart_src
  restart_src="$(declare -f desktop_running desktop_restart)"
  printf '%s' "$secret" | python3 -I -B -X utf8 - "$clients" "$INSTANCE" "$SERVER" \
    "$FALLBACK_RULE_TEXT" "$ROAN_COMMAND_TEXT" "$ROAN_RULE_BEGIN" "$ROAN_RULE_END" \
    "${BASH:-/bin/bash}" "$node_src" "$VERIFY_LINE" "$restart_src" "$NO_RESTART" 3<&0 <<'PY_BATCH'
import sys

import getpass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import warnings

_, names, instance, server, rule, command, begin, end, bash, node_src, verify, restart_src, no_restart = sys.argv
selected = set(names.split(","))
labels = {"claude_desktop": "Claude 桌面", "claude_code": "Claude Code",
          "codex": "Codex", "cursor": "Cursor", "gemini": "Gemini CLI", "orca": "Orca"}
if not os.getenv("HOME") or not Path(os.environ["HOME"]).is_absolute():
    sys.exit("请检查用户主目录")
home = Path.home()
url = server + "/mcp"
platform = sys.platform
applications = (Path("/Applications"), home / "Applications")
desktop = home / ("Library/Application Support/Claude" if platform == "darwin" else ".config/Claude")
claude = Path(os.getenv("CLAUDE_CONFIG_DIR") or home / ".claude")
codex = Path(os.getenv("CODEX_HOME") or home / ".codex")
gemini = Path(os.getenv("GEMINI_CLI_HOME") or home / ".gemini")
cursor = home / ".cursor"
files = {
    "claude_desktop": desktop / "claude_desktop_config.json",
    "claude_code": Path(os.getenv("CLAUDE_CONFIG_DIR") or home) / ".claude.json",
    "codex": codex / "config.toml",
    "cursor": cursor / "mcp.json",
    "gemini": gemini / "settings.json",
}
cli = {"claude_code": "claude", "codex": "codex", "gemini": "gemini"}
backends = [name for name in ("claude_code", "codex")
            if "orca" in selected and shutil.which(cli[name])]


def detected(name):
    if name == "claude_desktop":
        return desktop.is_dir() or any((p / "Claude.app").is_dir()
                                       for p in applications)
    if name == "cursor":
        return cursor.is_dir() or (
            platform == "darwin" and any((p / "Cursor.app").is_dir() for p in applications)
        )
    if name == "codex" and (codex.is_dir() or any((p / "Codex.app").is_dir()
                                                for p in applications)):
        return True
    return bool(shutil.which(cli[name]))


class Conflict(Exception):
    pass


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Conflict("JSON 有重复字段")
    return result


def reject_constant(value):
    raise ValueError()


def elsewhere(name):
    return Conflict(f"{labels[name]} 里已有一个同名但指向别处的配置（{instance}），没有改动它。"
                    f"要用新的，先在 {files[name]} 里删掉这一段再跑一遍")


def script_json_auth(name, e):
    """The old key of an entry this script wrote for this same site, or None."""
    if not isinstance(e, dict):
        return None
    if name == "claude_desktop":
        args, env, cmd = e.get("args"), e.get("env"), e.get("command")
        if not (set(e) == {"command", "args", "env"} and isinstance(cmd, str)
                and (cmd == "npx" or (cmd.startswith("/") and cmd.endswith("/npx")))
                and isinstance(env, dict) and "AUTH_HEADER" in env
                and set(env) <= {"AUTH_HEADER", "PATH"}
                and all(isinstance(v, str) for v in env.values())
                and isinstance(args, list) and args[:2] == ["-y", "mcp-remote"]
                and args[3:5] == ["--header", "Authorization:${AUTH_HEADER}"]
                and args[5:] in ([], ["--allow-http"]) and len(args) >= 5):
            return None
        return env["AUTH_HEADER"] if args[2] == url else None
    field = "httpUrl" if name == "gemini" else "url"
    keys = {field, "headers"} | ({"type"} if name == "claude_code" else set())
    headers = e.get("headers")
    if not (set(e) == keys and e.get("type", "http") == "http" and isinstance(headers, dict)
            and set(headers) == {"Authorization"} and isinstance(headers["Authorization"], str)):
        return None
    return headers["Authorization"] if e[field] == url else None


def json_members(text, pos):
    """(key, value start, value end) of the JSON object whose "{" ends just before pos."""
    decoder = json.JSONDecoder()
    space = re.compile(r"[ \t\r\n,]*")
    colon = re.compile(r"[ \t\r\n]*:[ \t\r\n]*")
    while True:
        pos = space.match(text, pos).end()
        if text[pos] == "}":
            return
        key, pos = decoder.raw_decode(text, pos)
        pos = colon.match(text, pos).end()
        _, end = decoder.raw_decode(text, pos)
        yield key, pos, end
        pos = end


def merge_json(name, old, auth, node=None):
    doc = json.loads(old, object_pairs_hook=unique, parse_constant=reject_constant)
    if not isinstance(doc, dict) or not isinstance(doc.get("mcpServers", {}), dict):
        raise Conflict("JSON 配置结构无效")
    entries = doc.get("mcpServers", {})
    if name == "claude_desktop":
        args = ["-y", "mcp-remote", url, "--header", "Authorization:${AUTH_HEADER}"]
        if url.startswith("http://"):
            args.append("--allow-http")
        env = {"AUTH_HEADER": auth}
        npx = "npx"
        if node:
            # The desktop app does not read the shell PATH: absolute npx, and a PATH with node first.
            npx, env["PATH"] = node["npx"], node["path"]
        entry = {"command": npx, "args": args, "env": env}
    else:
        entry = {"httpUrl" if name == "gemini" else "url": url,
                 "headers": {"Authorization": auth}}
        if name == "claude_code":
            entry["type"] = "http"
    if instance in entries:
        if entries[instance] == entry:
            return old, "same"
        previous = script_json_auth(name, entries[instance])
        if previous is None:
            raise elsewhere(name)
        # Replace only this entry's value; every other byte stays as it was.
        start = None
        for key, vstart, vend in json_members(old, old.index("{") + 1):
            if key == "mcpServers":
                for k, s1, e1 in json_members(old, vstart + 1):
                    if k == instance:
                        start, stop = s1, e1
                break
        if start is None:
            raise Conflict("无法安全合并 JSON")
        line_start = old.rfind("\n", 0, start) + 1
        indent = re.match(r"[ \t]*", old[line_start:start]).group()
        value = json.dumps(entry, indent=2).replace("\n", "\n" + indent)
        merged = old[:start] + value + old[stop:]
        doc["mcpServers"][instance] = entry
        if json.loads(merged, object_pairs_hook=unique) != doc:
            raise Conflict("无法安全合并 JSON")
        return merged, ("updated" if previous != auth else "changed")
    # Insert into the validated object without round-tripping unrelated values
    # (including high-precision numbers), whitespace or escapes.
    pos = old.index("{") + 1
    if "mcpServers" in doc:
        decoder = json.JSONDecoder()
        for _ in doc:
            key, pos = decoder.raw_decode(old, old.index('"', pos))
            pos = old.index(":", pos) + 1
            if key == "mcpServers":
                pos = old.index("{", pos) + 1
                break
            _, pos = decoder.raw_decode(old, re.compile(r"\s*").match(old, pos).end())
        fragment, nonempty = {instance: entry}, bool(entries)
    else:
        fragment, nonempty = {"mcpServers": {instance: entry}}, bool(doc)
    inserted = json.dumps(fragment, indent=2)[1:-1].rstrip()
    merged = old[:pos] + inserted + ("," if nonempty else "\n") + old[pos:]
    doc.setdefault("mcpServers", {})[instance] = entry
    if json.loads(merged, object_pairs_hook=unique) != doc:
        raise Conflict("无法安全合并 JSON")
    return merged, "new"


def merge_toml(old, auth):
    block = (f'[mcp_servers.{instance}]\nurl = "{url}"\n'
             f'http_headers = {{ "Authorization" = "{auth}" }}\n')
    if old == block:
        return block, "same"
    if not old:
        return block, "new"
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError:
            raise Conflict("请安装 Python 3.11 或更新版本，执行 python3 --version 确认后重试，或使用含 tomli 的 Python 环境")
    doc = tomllib.loads(old)
    entries = doc.get("mcp_servers", {})
    if not isinstance(entries, dict):
        raise Conflict("TOML 配置结构无效")
    entry = tomllib.loads(block)["mcp_servers"][instance]
    if instance in entries:
        e = entries[instance]
        if e == entry:
            return old, "same"
        headers = e.get("http_headers") if isinstance(e, dict) else None
        if not (isinstance(e, dict) and set(e) == {"url", "http_headers"} and e["url"] == url
                and isinstance(headers, dict) and set(headers) == {"Authorization"}
                and isinstance(headers["Authorization"], str)):
            raise elsewhere("codex")
        # Replace only this table (header through its last non-blank line).
        name = re.escape(instance)
        heads = list(re.finditer(r'(?m)^[ \t]*\[[ \t]*mcp_servers[ \t]*\.[ \t]*(?:' + name + '|"' + name
                                 + r'")[ \t]*\][ \t]*(?:#[^\n]*)?(?:\n|$)', old))
        if len(heads) != 1:
            raise Conflict("无法安全合并 TOML")
        start = heads[0].start()
        following = re.compile(r"(?m)^[ \t]*\[").search(old, heads[0].end())
        stop = following.start() if following else len(old)
        body = old[start:stop]
        stop = start + len(body.rstrip(" \t\r\n"))
        if stop < len(old) and old[stop] == "\n":
            stop += 1
        merged = old[:start] + block + old[stop:]
        doc["mcp_servers"][instance] = entry
        if tomllib.loads(merged) != doc:
            raise Conflict("无法安全合并 TOML")
        return merged, ("updated" if headers["Authorization"] != auth else "changed")
    merged = old + "\n\n" + block
    doc.setdefault("mcp_servers", {})[instance] = entry
    if tomllib.loads(merged) != doc:
        raise Conflict("无法安全合并 TOML")
    return merged, "new"


def rules(name):
    block = f"{begin}\n{rule}\n{end}\n"
    cmd = f"{begin}\n{command}\n{end}\n"
    if name == "claude_code":
        return {claude / "CLAUDE.md": block, claude / "commands/roan.md": cmd}
    if name == "codex":
        return {codex / "AGENTS.md": block, codex / "prompts/roan.md": cmd}
    if name == "gemini":
        return {gemini / "GEMINI.md": block}
    return {}


def check_user_path(path):
    # Check every destination, including rule/command subdirectories that
    # may themselves be a checkout or a linked worktree.
    if not path.is_absolute() or ".." in path.parts or any(p.is_symlink() for p in (path, *path.parents)):
        raise Conflict("路径不安全，请检查符号链接和配置目录")
    if any(os.path.lexists(p / ".git") for p in path.parents):
        raise Conflict("用户配置或规则位于项目中，请检查配置目录")


def read_file(path):
    check_user_path(path)
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_nlink != 1:
        raise Conflict("目标不是普通独立文件")
    return path.read_bytes().decode("utf-8")


def merge_rule(path, old, addition):
    if not old:
        return addition
    if begin in old or end in old:
        # A prior single-client install may have fetched a different revision
        # of the server rule. Leave the entire block and surrounding edits intact.
        lines = old.splitlines()
        if (old.count(begin) == old.count(end) == 1 and begin in lines and end in lines
                and lines.index(begin) < lines.index(end)):
            return old
        raise Conflict("已有规则标记不完整或重复")
    if path.name == "roan.md":
        raise Conflict("已有手写规则或命令")
    return old + "\n\n" + addition


def stage(path, content, prefix):
    check_user_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=prefix, delete=False) as f:
        try:
            f.write(content.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            os.unlink(f.name)
            raise
        return Path(f.name)


def commit(changes):
    # Stage everything before replacing anything. Commit the MCP file last.
    pending, backups, written = {}, {}, []
    try:
        for path, (old, new) in changes.items():
            pending[path] = stage(path, new, ".roan-")
            if old is not None:
                backups[path] = stage(path, old, path.name + ".bak-")
        for path, tmp in pending.items():
            if read_file(path) != changes[path][0]:
                raise Conflict("文件已被其他程序修改")
            os.replace(tmp, path)
            written.append(path)
    except BaseException:
        for path in reversed(written):
            if path in backups:
                os.replace(backups[path], path)
            else:
                path.unlink()
        raise
    finally:
        for tmp in pending.values():
            tmp.unlink(missing_ok=True)


def configure(name, auth):
    target = files[name]
    old = read_file(target)
    if name == "codex":
        new, how = merge_toml(old or "", auth)
    else:
        new, how = merge_json(name, "{}" if old is None else old, auth,
                              node if name == "claude_desktop" else None)
    changes = {}
    additions = rules(name)
    for path, addition in additions.items():
        before = read_file(path)
        after = merge_rule(path, before, addition)
        if before != after:
            changes[path] = before, after
    if old != new or target.stat().st_mode & 0o077:
        changes[target] = old, new
    commit(changes)
    if how == "updated":
        return "已更新为新密钥"
    return "已配置" if changes else "已配置（无需更改）"


def ensure_node():
    """Node.js for the clients that need it: the user's own (>= 18) or a private copy in ~/.roan/node."""
    try:
        out = subprocess.run([bash, "-c", node_src + "\nnode_report"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, text=True, encoding="utf-8").stdout
    except OSError:
        out = ""
    parts = out.strip("\n").split("\n")[-1].split("\t")
    if len(parts) == 4 and parts[0] == "ok" and parts[1].startswith("/"):
        return {"npx": parts[1], "path": parts[2], "new": parts[3] == "1"}
    reason = parts[1] if len(parts) == 2 and parts[0] == "fail" else "自动安装没有完成"
    return reason


results, ready, notes = {}, [], {}
node = None
# Claude desktop runs npx; Gemini CLI only needs a node (it is itself a Node.js program).
if ("claude_desktop" in selected and detected("claude_desktop")) or (
        "gemini" in selected and detected("gemini") and not shutil.which("node")):
    node = ensure_node()
for name in files:
    if name not in selected and name not in backends:
        continue
    if not detected(name):
        results[name] = "未检测到，请先安装或启动"
        notes[name] = (f"这台电脑上没找到 {labels[name]}",
                       f"先安装并打开一次 {labels[name]}，再把同一条命令跑一遍")
    elif not isinstance(node, dict) and (name == "claude_desktop" or (
            name == "gemini" and not shutil.which("node"))):
        missing_npx = name == "claude_desktop" and shutil.which("node") and not shutil.which("npx")
        results[name] = ("未检测到 npx" if missing_npx else "未检测到 Node.js") + "，自动安装 Node.js 没有成功"
        notes[name] = ("Node.js 没装上：" + str(node), "")
    else:
        ready.append(name)

if ready:
    with os.fdopen(3, encoding="utf-8") as source:
        key = source.read()
    if not key:
        # Refuse getpass's echoing fallback when no controlling terminal exists.
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            key = getpass.getpass("粘贴个人接入密钥并回车（输入隐藏）：")
        except (EOFError, OSError, getpass.GetPassWarning, KeyboardInterrupt):
            sys.exit("未能隐藏输入，请在交互终端重试")
    if not re.fullmatch(r"ark_c_[A-Za-z0-9_-]{20,}", key):
        sys.exit("密钥格式不对")
    for name in ready:
        try:
            results[name] = configure(name, "Bearer " + key)
        except Conflict as exc:
            results[name] = "失败：" + str(exc)
            if "没有改动它" in str(exc):
                notes[name] = (str(exc), "")
            else:
                notes[name] = (str(exc), f"处理好 {files[name]} 后把同一条命令再跑一遍")
        except (ValueError, RecursionError):
            results[name] = "失败：配置格式无效，请检查原文件"
            notes[name] = (f"{files[name]} 的格式不对", "先修好或挪走这个文件，再把同一条命令跑一遍")
        except Exception:
            results[name] = "失败：无法安全读写，请检查目录和权限"
            notes[name] = (f"无法安全读写 {files[name]}", "检查这个目录的权限后再把同一条命令跑一遍")


def good(result):
    return result.startswith("已配置") or result.startswith("已更新")


def restart_desktop(changed):
    """connect.sh's desktop_restart (macOS only): same | closed | restarted | pending, or "" elsewhere."""
    script = (restart_src + "\nDESKTOP_CHANGED=" + ("1" if changed else "0")
              + "; NO_RESTART=" + ("1" if no_restart == "1" else "0")
              + '; desktop_restart; printf "%s" "$DESKTOP_STATE"')
    sys.stdout.flush()
    try:
        out = subprocess.run([bash, "-c", script], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             text=True, encoding="utf-8").stdout
    except OSError:
        return ""
    return out.strip() if out.strip() in ("same", "closed", "restarted", "pending") else ""


# Asked once, after every client is configured (the hidden key input is over) and before the summary.
desktop_state = ""
if good(results.get("claude_desktop", "")) and "claude_desktop" in ready:
    desktop_state = restart_desktop(results["claude_desktop"] != "已配置（无需更改）")


failed = any(not good(result) for result in results.values())
if "orca" in selected:
    failed = failed or not backends
    results["orca"] = ("；".join(labels[n] + " " + results[n] for n in backends)
                       or "未检测到本地 Claude Code 或 Codex 命令")
for name, label in labels.items():
    if name in selected:
        print(label + "：" + results[name])
ok = [n for n in ready if good(results[n])]
if ok:
    if desktop_state and ok == ["claude_desktop"]:
        print("仅完成用户级配置，尚未验证连接。Claude 桌面怎么生效见结尾。")
    elif desktop_state:
        print("仅完成用户级配置，尚未验证连接。Claude 桌面怎么生效见结尾；其他客户端请重启客户端或重开会话，等待客户端握手。")
    else:
        print("仅完成用户级配置，尚未验证连接。请重启客户端或重开会话，等待客户端握手。")
    if "claude_desktop" in ok or "cursor" in ok:
        if "claude_desktop" in ok:
            print("Claude 桌面：将以下规则粘贴到设置 → 个人偏好。")
        if "cursor" in ok:
            print("Cursor：将以下规则粘贴到设置 → Rules → User Rules。")
        print(rule)

reopen = {"claude_desktop": "请完全退出后重新打开，再新开一个对话", "codex": "请重新打开 Codex",
          "claude_code": "请新开一个 Claude Code 会话", "cursor": "请完全退出后重新打开 Cursor",
          "gemini": "请新开一个 gemini 会话", "orca": "在 Orca 里新开 Claude Code / Codex 会话"}
summary, missing, last = [], 0, None
for name, label in labels.items():
    if name not in selected:
        continue
    if name == "orca":
        bad = [n for n in backends if not good(results[n])]
        if backends and not bad:
            summary.append(f"{label}：已接好。{reopen[name]}")
            continue
        missing += 1
        if not backends:
            summary.append(f"{label}：没有接上——没找到本机的 Claude Code 或 Codex 命令。先装好其中一个，再把同一条命令跑一遍")
        else:
            summary.append(f"{label}：没有接上——{'、'.join(labels[n] for n in bad)} 没配好。见上面对应的行")
        continue
    result = results[name]
    if good(result):
        done = "已更新为新密钥" if result.startswith("已更新") else "已接好"
        note = "（已为你装好 Node.js）" if name == "claude_desktop" and isinstance(node, dict) and node["new"] else ""
        if name == "claude_desktop" and desktop_state == "restarted":
            summary.append(f"{label}：{done}{note}，已帮你重启。新开一个对话即可")
        elif name == "claude_desktop" and desktop_state == "closed":
            summary.append(f"{label}：{done}{note}。现在打开 Claude，新开一个对话")
        elif name == "claude_desktop" and desktop_state == "same":
            summary.append(f"{label}：已接好（配置没有变化）。如果 Claude 里还看不到算力池，"
                           "完全退出 Claude（按 ⌘Q，不是关窗口）再打开")
        elif name == "claude_desktop" and desktop_state == "pending":
            # set apart just before the last line, as in single-client mode
            last = f"{label}：配置已写好{note}，但要完全退出 Claude（按 ⌘Q，不是关窗口）再打开才生效"
        else:
            summary.append(f"{label}：{done}{note}。{reopen[name]}")
    else:
        missing += 1
        reason, step = notes.get(name, (result, "处理好后把同一条命令再跑一遍"))
        reason = reason.rstrip("。")
        summary.append(f"{label}：没有接上——{reason}。" + (step if step else ""))
print()
for line in summary:
    print(line)
if missing:
    print(f"有 {missing} 项没有接上，见上")
if last:
    if summary or missing:
        print()
    print(last)
print()
print(verify)
sys.exit(0 if not failed else (2 if ok else 1))
PY_BATCH
}

main "$@"
