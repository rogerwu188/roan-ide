#!/usr/bin/env bash
# Copyright (c) 2026 3 Body Labs. AGPL-3.0-only. https://www.gnu.org/licenses/agpl-3.0.txt
# Connect this machine's client to the task scheduler, in one command:
#
#   __INSTALL_CURL__ '<instance>/install/connect.sh' | bash -s -- --code 'ecc_...'
#   __INSTALL_CURL__ '<instance>/install/connect.sh' | bash -s -- --client codex --instance roan-agent --lang en
# --lang zh|en|ja|ko|es selects the console language. Omit for the original Chinese installer and bilingual rule.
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

# fallback copy of server/mcp_app.py POOL_RULE_TEXT; the server's text is preferred (claim response / endpoint)
FALLBACK_RULE_TEXT='开发、编程、内容生成和测试等任务默认通过 ROAN 算力池连接器的 submit_task 提交。
仅以下情况保留在本机：依赖本机文件、屏幕或登录状态，仍在讨论且任务未明确，或用户明确要求「本地做」。
通常省略 adapter 和 prefer，按 get_dispatch_rules 返回的当前规则自动选择执行器。工位繁忙时等待原任务，不要另建任务切换到 API。
提交前简要说明将使用算力池，提交后返回任务编号。追加修改时使用 continue_from 和 append_if_active=true 续接原任务。
Use submit_task to send development, coding, generation and test tasks to the ROAN pool by default. Keep work local only for local files, screen access, local sign-in, open discussions without a defined task, or an explicit request to run locally ("本地做").'
# the code was traded but the configuration is not in place: the same command works again
trap 'if [ "$CLAIMED" = 1 ] && [ "$FINISHED" != 1 ]; then printf "%s\n" "$m_retry" >&2; fi' EXIT

# ---- Node.js: use a working node/npx (>= 18) from PATH, else a private copy in ~/.roan/node ----
# No administrator password, no system directories, no brew, no shell profile changes.
NODE_BIN="node"; NPX_BIN="npx"; NODE_PATH_ENV=""; NODE_NEW=0; NODE_FAIL=""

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
  local again="$m_node_retry"
  case "$(uname -s 2>/dev/null)" in
    Darwin) os=darwin ;;
    Linux) os=linux ;;
    MINGW*|MSYS*|CYGWIN*|Windows*)
      NODE_FAIL="$m_node_windows"; return 1 ;;
    *) NODE_FAIL="$m_node_os"; return 1 ;;
  esac
  case "$(uname -m 2>/dev/null)" in
    arm64|aarch64) arch=arm64 ;;
    x86_64|amd64) arch=x64 ;;
    *) NODE_FAIL="$m_node_cpu"; return 1 ;;
  esac
  # a shell running under Rosetta reports x86_64 on Apple silicon
  if [ "$os$arch" = darwinx64 ] && [ "$(sysctl -n hw.optional.arm64 2>/dev/null || true)" = 1 ]; then arch=arm64; fi
  for t in curl tar; do
    command -v "$t" >/dev/null 2>&1 || { NODE_FAIL="$(printf -- "$m_node_tool" "$t")"; return 1; }
  done
  case "$os-$arch" in darwin-*) key="osx-$arch-tar" ;; *) key="$os-$arch" ;; esac
  # newest entry whose "lts" is a name (not false) and that ships this platform's archive
  ver="$(curl -fsSL --connect-timeout 10 --max-time 60 "$dist/index.json" 2>/dev/null | tr '{' '\n' \
         | grep -E '"lts":[[:space:]]*"' | grep -F "\"$key\"" | head -n 1 \
         | sed -n 's/.*"version":[[:space:]]*"\(v[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)".*/\1/p' || true)"
  [ -n "$ver" ] || ver="$fallback"
  mkdir -p "$root" || { NODE_FAIL="$(printf -- "$m_node_folder" "${root}")"; return 1; }
  chmod 700 "$HOME/.roan" "$root" 2>/dev/null || true
  if node_ok "$root/$ver/bin/node" "$root/$ver/bin/npx"; then
    ln -sfn "$ver" "$root/current"; return 0
  fi
  avail="$(df -Pk "$root" 2>/dev/null | { read -r _ || true; read -r _ _ _ avail _ || true; printf '%s' "${avail:-}"; } || true)"
  if [[ "$avail" =~ ^[0-9]+$ ]] && [ "$avail" -lt 204800 ]; then
    NODE_FAIL="$m_node_space"; return 1
  fi
  dir="node-$ver-$os-$arch"; file="$dir.tar.gz"
  printf '%s\n' "$m_node_install" >&2
  tmp="$(mktemp -d "$root/.download-XXXXXX" 2>/dev/null)" || { NODE_FAIL="$m_node_temp"; return 1; }
  rc=0
  { curl -fsSL --connect-timeout 15 --max-time 120 -o "$tmp/SHASUMS256.txt" "$dist/$ver/SHASUMS256.txt" 2>/dev/null \
    && curl -fsSL --connect-timeout 15 --max-time 900 -o "$tmp/$file" "$dist/$ver/$file" 2>/dev/null; } || rc=$?
  if [ "$rc" != 0 ]; then
    rm -rf "${tmp:?}"
    if [ "$rc" = 23 ]; then NODE_FAIL="$m_node_full"
    else NODE_FAIL="$(printf -- "$m_node_network" "$again")"; fi
    return 1
  fi
  while read -r h f || [ -n "${h:-}" ]; do
    if [ "$f" = "$file" ] || [ "$f" = "*$file" ]; then want="$h"; fi
  done < "$tmp/SHASUMS256.txt"
  if command -v shasum >/dev/null 2>&1; then got="$(shasum -a 256 "$tmp/$file" 2>/dev/null || true)"
  elif command -v sha256sum >/dev/null 2>&1; then got="$(sha256sum "$tmp/$file" 2>/dev/null || true)"
  else
    rm -rf "${tmp:?}"
    NODE_FAIL="$m_node_digest"; return 1
  fi
  got="${got%% *}"
  if ! [[ "$want" =~ ^[0-9a-f]{64}$ ]] || [ "$got" != "$want" ]; then
    rm -rf "${tmp:?}"
    NODE_FAIL="$m_node_mismatch"; return 1
  fi
  if ! tar -xzf "$tmp/$file" -C "$tmp" 2>/dev/null || ! [ -x "$tmp/$dir/bin/node" ]; then
    rm -rf "${tmp:?}"
    NODE_FAIL="$m_node_extract"; return 1
  fi
  rm -rf "${root:?}/${ver:?}"
  if ! mv "$tmp/$dir" "$root/$ver"; then
    rm -rf "${tmp:?}"
    NODE_FAIL="$(printf -- "$m_node_write" "${root}")"; return 1
  fi
  rm -rf "${tmp:?}"
  chmod -R go-w "$root/$ver" 2>/dev/null || true
  ln -sfn "$ver" "$root/current"
  if ! node_ok "$root/current/bin/node" "$root/current/bin/npx"; then
    NODE_FAIL="$(printf -- "$m_node_run" "${root}" "${ver}")"; return 1
  fi
  printf '%s\n' "$(printf -- "$m_node_done" "${ver}" "${root}")" >&2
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
  say "$(printf -- "$m_node_failed" "${1}" "${NODE_FAIL}" "${2:-}")"
  say "$m_failed_one"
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
      if [ "$NODE_NEW" = 1 ]; then note="$m_node_note"; fi
      case "$DESKTOP_STATE" in
        restarted) line="$(printf -- "$m_restarted" "${note}")" ;;
        closed) line="$(printf -- "$m_closed" "${note}")" ;;
        pending) line="$(printf -- "$m_pending" "${note}")" ;;
        same) line="$m_same" ;;
        *) line="$(printf -- "$m_desktop_done" "${note}")" ;;
      esac ;;
    codex) line="$m_codex_done" ;;
    claude_code) line="$m_claude_done" ;;
    cursor) line="$m_cursor_done" ;;
    gemini) line="$m_gemini_done" ;;
    orca) line="$m_orca_done" ;;
    ar) line="$m_ar_done" ;;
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
  printf '%s' "$m_restart_ask" >&2
  read -r answer 2>/dev/null <"$tty" || { printf '\n' >&2; return 0; }
  answer="$(printf '%s' "$answer" | tr -d '[:space:]')"
  case "$answer" in ""|y|Y|yes|Yes|YES|是|好) ;; *) return 0 ;; esac
  osascript -e 'tell application "Claude" to quit' >/dev/null 2>&1 || { printf '%s\n' "$m_restart_quit" >&2; return 0; }
  while desktop_running; do
    waited=$((waited + 1))
    if [ "$waited" -gt 30 ]; then printf '%s\n' "$m_restart_timeout" >&2; return 0; fi
    sleep 0.5
  done
  open -a Claude >/dev/null 2>&1 || { printf '%s\n' "$m_restart_open" >&2; return 0; }
  DESKTOP_STATE=restarted
}

main() {
  local SERVER="__AR_SERVER_URL__" CODE="" AUTO=0 CLIENT="" INSTANCE="roan" PROJECT="" UNINSTALL=0
  # Read the language before validation, including errors in batch mode.
  local arg expect_lang=0 invalid=0
  for arg in "$@"; do
    if [ "$expect_lang" = 1 ]; then
      CONNECT_LANG="$arg"; expect_lang=0
    else
      case "$arg" in
        --lang|--lang=*)
          [ -z "$CONNECT_LANG" ] || invalid=1
          if [ "$arg" = --lang ]; then expect_lang=1; continue; fi
          CONNECT_LANG="${arg#--lang=}" ;;
        *) continue ;;
      esac
    fi
    case "$CONNECT_LANG" in zh|en|ja|ko|es) ;; *) invalid=1; CONNECT_LANG="" ;; esac
  done
  load_messages
  if [ "$expect_lang" = 1 ] || [ "$invalid" = 1 ]; then die "$m_language"; fi
  # Reserve batch mode before legacy options can consume --clients as a value.
  local option
  for option in "$@"; do
    case "$option" in
      --clients|--clients=*) batch_config "$@"; return ;;
    esac
  done
  while [ $# -gt 0 ]; do
    case "$1" in
      --lang) shift 2 ;;
      --lang=*) shift ;;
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
      *) die "${m_usage}__INSTALL_CURL__ '<${m_server}>/install/connect.sh' | bash -s -- --code 'ecc_...'" ;;
    esac
  done
  if [ "$UNINSTALL" = 1 ]; then
    uninstall_rules "$CLIENT"
    return
  fi
  [[ "$SERVER" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]] || die "$(printf -- "$m_bad_url" "$SERVER")"
  if [ -n "$PROJECT" ]; then
    # a working directory's connector is bound to one project. Claude Code and Cursor read a
    # directory-level MCP config; the key stays in the environment (or the user-level config), never here.
    [ -n "$CLIENT" ] && [ "$AUTO" = 0 ] && [ -z "$CODE" ] || die "$m_project_client"
    [[ "$INSTANCE" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$ ]] || die "$m_instance"
    case "$CLIENT" in
      claude_code|cursor)
        write_project_config "$CLIENT" "$INSTANCE" "$SERVER" "$PROJECT"
        ensure_rule_text "$SERVER"
        install_client_rules "$CLIENT"
        print_usage_lines
        return ;;
      claude_desktop|codex|gemini|orca)
        say "$m_no_binding"
        PROJECT="" ;;
      *) die "$m_choose" ;;
    esac
  fi
  if [ -n "$CLIENT" ]; then
    [[ "$AUTO" = 0 && -z "$CODE" && "$INSTANCE" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$ ]] || die "$m_options"
    local TARGET SECRET="${ROAN_KEY:-}"
    unset ROAN_KEY
    case "$CLIENT" in
      claude_desktop)
        need_node "$m_desktop"
        TARGET="$(desktop_file)" ;;
      claude_code)
        command -v claude >/dev/null || die "$m_need_claude"
        TARGET="${CLAUDE_CONFIG_DIR:-$HOME}/.claude.json" ;;
      codex) TARGET="${CODEX_HOME:-$HOME/.codex}/config.toml" ;;
      cursor)
        [ -d "$HOME/.cursor" ] || die "$m_need_cursor"
        need_node "Cursor" "" any
        TARGET="$HOME/.cursor/mcp.json" ;;
      gemini)
        command -v gemini >/dev/null 2>&1 || die "$m_need_gemini"
        need_node "Gemini CLI" "" any
        TARGET="$(gemini_file)" ;;
      orca)
        command -v claude >/dev/null 2>&1 || command -v codex >/dev/null 2>&1 || die "$m_need_orca"
        TARGET="" ;;
      *) die "$m_client" ;;
    esac
    if [ -z "$SECRET" ]; then
      read -rs -p "$m_prompt" SECRET </dev/tty || die "$m_hidden"
      printf '\n' >&2
    fi
    [[ "$SECRET" =~ ^ark_c_[A-Za-z0-9_-]{20,}$ ]] || die "$m_key"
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
    [[ -z "$CODE" && "$INSTANCE" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$ ]] || die "$m_instance_options"
    [[ "${ROAN_KEY:-}" =~ ^ark_c_[A-Za-z0-9_-]{20,}$ ]] || die "$m_env"
    ensure_rule_text "$SERVER"
    auto_config "$SERVER" "$INSTANCE"
    print_usage_lines
    return
  fi
  [[ "$CODE" =~ ^ecc_[A-Za-z0-9_-]{20,}$ ]] || die "$m_code"
  command -v curl >/dev/null 2>&1 || die "$m_curl"

  # 1. what is this code for? (does not use the code up)
  local resp
  resp="$(claim "$SERVER" "$CODE" "&check=1")" || exit 1
  local TYPE INST KIND SESSION URL NAME LABEL
  TYPE="$(val "$resp" AR_CLIENT_TYPE)"; INST="$(val "$resp" AR_INSTANCE)"; KIND="$(val "$resp" AR_KIND)"
  NAME="$(val "$resp" AR_NAME)"; LABEL="$(val "$resp" AR_CLIENT_LABEL)"
  SESSION="$(val "$resp" AR_SESSION)"; URL="$(val "$resp" AR_SERVER_URL)"
  [[ "$INST" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$ ]] || die "$m_server_instance"
  [[ "$URL" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]] || die "$m_server_url"
  [[ "$SESSION" =~ ^[A-Za-z0-9._-]{0,40}$ ]] || die "$m_server_session"

  if [ -n "$CONNECT_LANG" ]; then
    case "$TYPE" in
      claude_desktop) LABEL="$m_desktop" ;;
      codex) LABEL="$m_codex_desktop" ;;
      ar) LABEL="$m_ar_label" ;;
    esac
  fi

  # 2. is this machine ready for that client? (nothing has been written yet, the code is still good)
  local FILE=""
  case "$TYPE" in
    claude_desktop|cursor)
      if [ "$TYPE" = cursor ]; then
        FILE="$HOME/.cursor/mcp.json"
        [ -d "$HOME/.cursor" ] || die "$m_need_cursor"
        need_node "Cursor" "$m_unused" any
      else
        FILE="$(desktop_file)"
        need_node "$m_desktop" "$m_unused"
      fi
      if [ -s "$FILE" ] && ! AR_FILE="$FILE" "$NODE_BIN" -e 'JSON.parse(require("fs").readFileSync(process.env.AR_FILE,"utf8"))' >/dev/null 2>&1; then
        die "$(printf -- "$m_invalid_json" "${FILE}")"
      fi ;;
    codex) FILE="${CODEX_HOME:-$HOME/.codex}/config.toml" ;;
    claude_code)
      command -v claude >/dev/null 2>&1 || die "$m_claim_claude"
      FILE="$HOME/.claude.json" ;;
    orca)
      command -v claude >/dev/null 2>&1 || command -v codex >/dev/null 2>&1 || die "$m_claim_orca" ;;
    gemini)
      command -v gemini >/dev/null 2>&1 || die "$m_need_gemini"
      need_node "Gemini CLI" "$m_unused" any
      FILE="$(gemini_file)" ;;
    ar) FILE="$HOME/.config/agent-runtime/client.env" ;;
    *) die "$(printf -- "$m_unnecessary" "${TYPE}")" ;;
  esac

  # 3. trade the code for the key (now the code is used)
  resp="$(claim "$SERVER" "$CODE" "")" || exit 1
  CLAIMED=1
  local KEY
  RULE_TEXT="$(printf '%s\n' "$resp" | sed -n 's/^AR_RULE[0-9][0-9]*=//p')"
  rule_text_ok "$RULE_TEXT" || RULE_TEXT="$FALLBACK_RULE_TEXT"
  KEY="$(val "$resp" AR_KEY)"; resp=""
  [[ "$KEY" =~ ^ark_c_[A-Za-z0-9_-]{20,}$ ]] || die "$m_no_key"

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
      if [ -n "$DESKTOP_STATE" ]; then say "$(printf -- "$m_claimed" "${NAME}" "${LABEL}")"
      else say "$(printf -- "$m_claim_restart" "${NAME}" "${LABEL}" "Claude")"; fi ;;
    codex) say "$(printf -- "$m_claim_restart" "${NAME}" "${LABEL}" "Codex")" ;;
    claude_code) say "$(printf -- "$m_claim_restart" "${NAME}" "${LABEL}" "Claude Code")" ;;
    cursor) say "$(printf -- "$m_claim_restart" "${NAME}" "${LABEL}" "Cursor")" ;;
    orca) orca_done "$INST" ;;
    ar) say "$(printf -- "$m_claim_ar" "${NAME}" "${LABEL}")" ;;
  esac
  single_summary "$TYPE"
}

desktop_file() {
  if [ "$(uname -s)" = "Darwin" ]; then printf '%s\n' "$HOME/Library/Application Support/Claude/claude_desktop_config.json"
  else printf '%s\n' "$HOME/.config/Claude/claude_desktop_config.json"; fi
}

gemini_file() {
  command -v gemini >/dev/null 2>&1 || die "$m_need_gemini"
  local file="${GEMINI_CLI_HOME:-$HOME/.gemini}/settings.json"
  if [ -s "$file" ] && ! AR_FILE="$file" "$NODE_BIN" -e '
    const c = JSON.parse(require("fs").readFileSync(process.env.AR_FILE, "utf8"));
    const object = v => v !== null && typeof v === "object" && !Array.isArray(v);
    if (!object(c) || ("mcpServers" in c && !object(c.mcpServers))) process.exit(1);
  ' >/dev/null 2>&1; then
    die "$(printf -- "$m_bad_gemini" "${file}")"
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
      say "$(printf -- "$m_skip" "$m_desktop" "$NODE_FAIL")"; failed=1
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
      say "$(printf -- "$m_skip" Cursor "$NODE_FAIL")"; failed=1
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
  [ "$found" = 1 ] || die "$m_none"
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
  [ "$any" = 1 ] || die "$m_need_orca"
}

orca_done() {
  say "$(printf -- "$m_orca" "${1}")"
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
      ' 2>/dev/null)" || die "$(printf -- "$m_write_failed" "${FILE}")"
      if [ "$TYPE" = claude_desktop ] && [ "$wrote" != same ]; then DESKTOP_CHANGED=1; fi
      chmod 600 "$FILE"
      if [ "$TYPE" = gemini ]; then
        say "$(printf -- "$m_gemini" "${INST}")"
      else
        local label="$m_desktop"
        if [ "$TYPE" = cursor ]; then label="Cursor"; fi
        say "$(printf -- "$m_wrote" "${label}" "${FILE}" "${INST}")"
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
      say "$(printf -- "$m_codex" "${FILE}" "$INST")"
      if command -v codex >/dev/null 2>&1 && ! codex mcp get "$INST" 2>/dev/null | grep -q 'http_headers: Authorization'; then
        say "$m_old_codex"
      fi ;;
    claude_code)
      backup "$FILE"
      claude mcp remove --scope user "$INST" >/dev/null 2>&1 || true
      claude mcp add --scope user --transport http "$INST" "$URL/mcp" --header "Authorization: Bearer $KEY" >/dev/null 2>&1 \
        || die "$m_claude_error"
      say "$(printf -- "$m_claude" "${FILE}" "${INST}")" ;;
    ar)
      mkdir -p "$(dirname "$FILE")"; backup "$FILE"
      local TMP="$FILE.tmp-$$"
      printf 'AGENT_RUNTIME_SERVER_URL=%s\nAGENT_RUNTIME_CLIENT_KEY=%s\n' "$URL" "$KEY" > "$TMP"
      chmod 600 "$TMP"; mv -f "$TMP" "$FILE"
      say "$(printf -- "$m_ar" "$FILE")" ;;
  esac
  [ -n "$BACKUP" ] && say "$(printf -- "$m_backup" "$BACKUP")"
  install_client_rules "$TYPE"
  return 0
}

# bind this working directory to one project. The file carries only the project header and a
# reference to the personal key (ROAN_KEY); the key itself is never written into a repository directory.
write_project_config() {
  local TYPE="$1" INST="$2" SERVER="$3" PROJECT="$4" FILE REL AUTH PATTERN TOP PREFIX EXCLUDE
  case "$PROJECT" in
    *'"'*|*\\*|*$'\n'*|*$'\r'*) die "$m_bad_project" ;;
  esac
  PROJECT="$(printf '%s' "$PROJECT" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
  [ -n "$PROJECT" ] || die "$m_project"
  case "$TYPE" in
    claude_code) FILE="$PWD/.mcp.json"; REL=".mcp.json"; AUTH='${ROAN_KEY}' ;;
    cursor) FILE="$PWD/.cursor/mcp.json"; REL=".cursor/mcp.json"; AUTH='${env:ROAN_KEY}' ;;
    *) die "$m_unsupported" ;;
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
  say "$(printf -- "$m_bound" "${PROJECT}" "${FILE}" "${INST}")"
  say "$m_env_key"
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
    say "$(printf -- "$m_exclude" "${PATTERN}" "${EXCLUDE}")"
  else
    say "$(printf -- "$m_not_git" "${REL}")"
  fi
  say "$m_reopen"
}

# ---- user-level default dispatch rule + /roan command ----
claude_dir() { printf '%s\n' "${CLAUDE_CONFIG_DIR:-$HOME/.claude}"; }
codex_dir() { printf '%s\n' "${CODEX_HOME:-$HOME/.codex}"; }
gemini_dir() { printf '%s\n' "${GEMINI_CLI_HOME:-$HOME/.gemini}"; }

rule_text_ok() {
  # A server predating --lang can still return its legacy bilingual rule.
  if [ -n "$CONNECT_LANG" ] && [ "$1" != "$FALLBACK_RULE_TEXT" ]; then return 1; fi
  case "$1" in *submit_task*) ;; *) return 1 ;; esac
  case "$1" in *AR_KEY*|*ark_c_*|*AR_CLIENT_TYPE*) return 1 ;; esac
  return 0
}

# Prefer the server's text (GET /v1/dispatch-rules/text); fall back to the same text built into this script.
ensure_rule_text() {
  local server="$1" fetched=""
  if rule_text_ok "${RULE_TEXT:-}"; then return 0; fi
  if command -v curl >/dev/null 2>&1; then
    fetched="$(curl -fsS -H "X-AR-Lang: $CONNECT_LANG" --connect-timeout 2 --max-time 4 "$server/v1/dispatch-rules/text" 2>/dev/null || true)"
    if rule_text_ok "$fetched"; then RULE_TEXT="$fetched"; return 0; fi
  fi
  RULE_TEXT="$FALLBACK_RULE_TEXT"
}

# Keep user-written text on both sides of the block byte for byte, even
# without a final newline. One newline separates an appended block from it.
edit_block() {
  local file="$1" text="$2" old="" before after block=""
  if [ -f "$file" ]; then
    IFS= read -r -d '' old < "$file" || true
  fi
  if [ -n "$text" ]; then
    block="$ROAN_RULE_BEGIN"$'\n'"$text"$'\n'"$ROAN_RULE_END"
  fi
  case "$old" in
    *"$ROAN_RULE_BEGIN"*"$ROAN_RULE_END"*)
      before="${old%%"$ROAN_RULE_BEGIN"*}"
      after="${old#*"$ROAN_RULE_END"}"
      case "$before$after" in *"$ROAN_RULE_BEGIN"*|*"$ROAN_RULE_END"*) die "$m_markers" ;; esac
      if [ -z "$block" ]; then
        after="${after#$'\n'}"
        # The blank line preceding a final managed block belongs to the installer.
        if [ -z "$after" ]; then before="${before%$'\n'}"; fi
      fi ;;
    *"$ROAN_RULE_BEGIN"*|*"$ROAN_RULE_END"*) die "$m_markers" ;;
    *)
      [ -n "$block" ] || return 0
      before="$old"; after=$'\n'
      if [ -n "$before" ]; then before+=$'\n'; fi ;;
  esac
  if [ -z "$text$before$after" ] && [ "${file##*/}" = roan.md ] && command -v rm >/dev/null 2>&1; then
    rm -f "$file"
    return
  fi
  mkdir -p "$(dirname "$file")"
  printf '%s%s%s' "$before" "$block" "$after" > "$file"
  if [ -n "$text" ]; then chmod 600 "$file" 2>/dev/null || true; fi
}

upsert_block() { edit_block "$1" "$2"; }
remove_block() { edit_block "$1" ""; }
write_command_file() { edit_block "$1" "$ROAN_COMMAND_TEXT"; }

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
    printf '%s\n' "$m_description"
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
        say "$m_cursor_paste"
        paste_rule_text
      fi ;;
    claude_desktop)
      say ""
      say "$m_desktop_paste"
      paste_rule_text ;;
  esac
}

uninstall_rules() {
  local client="$1" all=0 root
  [ -z "$client" ] && all=1
  if [ "$all" = 1 ] || [ "$client" = claude_code ] || [ "$client" = orca ]; then
    remove_block "$(claude_dir)/CLAUDE.md"
    remove_block "$(claude_dir)/commands/roan.md"
  fi
  if [ "$all" = 1 ] || [ "$client" = codex ] || [ "$client" = orca ]; then
    remove_block "$(codex_dir)/AGENTS.md"
    remove_block "$(codex_dir)/prompts/roan.md"
  fi
  if [ "$all" = 1 ] || [ "$client" = gemini ]; then
    remove_block "$(gemini_dir)/GEMINI.md"
  fi
  if [ "$all" = 1 ] || [ "$client" = cursor ]; then
    if root="$(cursor_project_root)"; then
      local rule="$root/.cursor/rules/roan-pool.mdc"
      if [ -f "$rule" ] && grep -qF "$ROAN_RULE_BEGIN" "$rule"; then rm -f "$rule"; fi
      remove_block "$root/.cursor/commands/roan.md"
    fi
  fi
  say "$m_removed"
}

print_usage_lines() {
  say ""
  say "$m_how"
  say "$m_direct"
  say "$m_slash"
  say "$m_locally"
}

session_prompt() {
    local TYPE="$1" SESSION="$2"
    local CHECK="check_inbox(target=\"$SESSION\")" ACK="ack_ticket(task_id)" DONE="done_ticket(task_id, receipt=\"${m_receipt}\")"
    if [ "$TYPE" = "ar" ]; then
      CHECK="ar.py inbox $SESSION"; ACK="ar.py ack <id>"; DONE="ar.py done <id> \"${m_receipt}\""
    fi
    say ""
    say "$(printf -- "$m_session_prompt" "${SESSION}")"
    say "----------------------------------------------------------------"
    say "$(printf -- "$m_session" "${SESSION}")"
    say "$(printf -- "$m_inbox" "$CHECK")"
    say "$m_empty"
    say "$m_oldest"
    say "$(printf -- "$m_ack" "$ACK")"
    say "$m_do"
    say "   c. $DONE"
    say "$m_finish"
    say "$m_heartbeat"
    say "----------------------------------------------------------------"
}

say() { printf '%s\n' "$*"; }
die() { printf '%s\n' "$*" >&2; exit 1; }

# value of NAME=... in the server's answer (taken as text, never evaluated)
val() { printf '%s\n' "$1" | sed -n "s/^$2=//p" | head -n 1; }

# POST the code; prints the answer's name=value lines, or explains the refusal and fails
claim() {
  local out status body
  out="$(curl -sS -X POST -H "X-AR-Lang: $CONNECT_LANG" -H 'Content-Type: application/json' -d "{\"code\":\"$2\"}" -w '\n%{http_code}' \
         "$1/v1/connect/claim?format=sh$3")" || { printf '%s\n' "$(printf -- "$m_offline" "$1")" >&2; return 1; }
  status="${out##*$'\n'}"; body="${out%$'\n'*}"
  if [ "$status" != "200" ]; then
    case "$body" in
      *CONNECT_CODE_USED*) printf '%s\n' "$m_used" >&2 ;;
      *CONNECT_CODE_VOID*) printf '%s\n' "$m_void" >&2 ;;
      *CONNECT_CODE_EXPIRED*) printf '%s\n' "$m_expired" >&2 ;;
      *CONNECT_CODE_INVALID*) printf '%s\n' "$m_invalid" >&2 ;;
      *) printf '%s\n' "$(printf -- "$m_refused" "${status}")" >&2 ;;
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
        [ -z "$clients" ] || die "$m_repeated"
        if [ "$1" = --clients ]; then shift; clients="${1:-}"
        else clients="${1#--clients=}"; fi
        [ -n "$clients" ] || die "$m_required" ;;
      --instance|--server)
        case ",$seen," in *,"$1",*) die "$m_duplicate" ;; esac
        seen="$seen,$1"
        if [ "$1" = --instance ]; then INSTANCE="${2:-}"; else SERVER="${2:-}"; fi
        shift
        [ "$#" -gt 0 ] || die "$m_missing" ;;
      --lang) shift ;;
      --lang=*) ;;
      --no-restart) NO_RESTART=1 ;;
      *) die "$m_incompatible" ;;
    esac
    shift
  done
  remaining="$clients,"
  while [ -n "$remaining" ]; do
    item="${remaining%%,*}"; remaining="${remaining#*,}"
    case "$item" in
      claude_desktop|claude_code|codex|cursor|gemini|orca) ;;
      *) die "$m_list" ;;
    esac
  done
  [[ "$INSTANCE" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$ ]] || die "$m_instance"
  [[ "$SERVER" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]] || die "$m_address"
  if [[ "$SERVER" == http://* && ! "$SERVER" =~ ^http://(localhost|127[.]0[.]0[.]1)(:[0-9]{1,5})?$ ]]; then
    die "$m_https"
  fi
  local py_help="$m_python"
  command -v python3 >/dev/null 2>&1 || die "$py_help"
  # Never pass a key as an external command argument or via the helper environment.
  export -n secret
  secret="${ROAN_KEY:-}"
  unset ROAN_KEY
  python3 -I -B -c 'import sys; sys.exit(sys.version_info < (3, 8))' </dev/null 2>/dev/null || die "$py_help"
  local node_src
  node_src="$(declare -p "${node_messages[@]}"; declare -f node_ok node_path_env ensure_node install_node node_report)"
  # the same restart as the single-client modes, run by the helper once everything is configured
  local restart_src
  restart_src="$(declare -p "${restart_messages[@]}"; declare -f desktop_running desktop_restart)"
  printf '%s' "$secret" | python3 -I -B -X utf8 - "$clients" "$INSTANCE" "$SERVER" \
    "$FALLBACK_RULE_TEXT" "$ROAN_COMMAND_TEXT" "$ROAN_RULE_BEGIN" "$ROAN_RULE_END" \
    "${BASH:-/bin/bash}" "$node_src" "$VERIFY_LINE" "$restart_src" "$NO_RESTART" "$CONNECT_LANG" "$MESSAGES" 3<&0 <<'PY_BATCH'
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

_, names, instance, server, rule, command, begin, end, bash, node_src, verify, restart_src, no_restart, lang, messages = sys.argv
m = dict(line.split("=", 1) for line in messages.splitlines())
colon, comma, separator = ("：", "、", "；") if lang in ("", "zh", "ja") else (": ", ", ", "; ")
selected = set(names.split(","))
labels = {"claude_desktop": m["desktop"], "claude_code": "Claude Code",
          "codex": "Codex", "cursor": "Cursor", "gemini": "Gemini CLI", "orca": "Orca"}
if not os.getenv("HOME") or not Path(os.environ["HOME"]).is_absolute():
    sys.exit(m["home"])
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


class OtherSite(Conflict):
    pass


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Conflict(m["json_dup"])
    return result


def reject_constant(value):
    raise ValueError()


def elsewhere(name):
    return OtherSite(m["elsewhere"] % (labels[name], instance, files[name]))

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
        raise Conflict(m["json"])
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
            raise Conflict(m["merge_json"])
        line_start = old.rfind("\n", 0, start) + 1
        indent = re.match(r"[ \t]*", old[line_start:start]).group()
        value = json.dumps(entry, indent=2).replace("\n", "\n" + indent)
        merged = old[:start] + value + old[stop:]
        doc["mcpServers"][instance] = entry
        if json.loads(merged, object_pairs_hook=unique) != doc:
            raise Conflict(m["merge_json"])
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
        raise Conflict(m["merge_json"])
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
            raise Conflict(m["tomli"])
    doc = tomllib.loads(old)
    entries = doc.get("mcp_servers", {})
    if not isinstance(entries, dict):
        raise Conflict(m["toml"])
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
            raise Conflict(m["merge_toml"])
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
            raise Conflict(m["merge_toml"])
        return merged, ("updated" if headers["Authorization"] != auth else "changed")
    merged = old + "\n\n" + block
    doc.setdefault("mcp_servers", {})[instance] = entry
    if tomllib.loads(merged) != doc:
        raise Conflict(m["merge_toml"])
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
        raise Conflict(m["path"])
    if any(os.path.lexists(p / ".git") for p in path.parents):
        raise Conflict(m["in_repo"])


def read_file(path):
    check_user_path(path)
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_nlink != 1:
        raise Conflict(m["file"])
    return path.read_bytes().decode("utf-8")


def merge_rule(path, old, addition):
    if not old:
        return addition
    if begin in old or end in old:
        # A legacy command keeps an existing server revision. A language choice
        # replaces only the managed section, including in a /roan file.
        lines = old.splitlines()
        if (old.count(begin) == old.count(end) == 1 and begin in lines and end in lines
                and lines.index(begin) < lines.index(end)):
            if lang:
                return old[:old.index(begin)] + addition.rstrip("\n") + old[old.index(end) + len(end):]
            return old
        raise Conflict(m["markers"])
    if path.name == "roan.md":
        raise Conflict(m["manual"])
    return old + ("\n" if lang else "\n\n") + addition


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
                raise Conflict(m["modified"])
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
        return m["updated"]
    return m["configured"] if changes else m["unchanged"]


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
    reason = parts[1] if len(parts) == 2 and parts[0] == "fail" else m["incomplete"]
    return reason


results, ready, notes = {}, [], {}
successful = set()
node = None
# Claude desktop runs npx; Gemini CLI only needs a node (it is itself a Node.js program).
if ("claude_desktop" in selected and detected("claude_desktop")) or (
        "gemini" in selected and detected("gemini") and not shutil.which("node")):
    node = ensure_node()
for name in files:
    if name not in selected and name not in backends:
        continue
    if not detected(name):
        results[name] = m["absent"]
        notes[name] = (m["not_found"] % labels[name],
                       m["first"] % labels[name])
    elif not isinstance(node, dict) and (name == "claude_desktop" or (
            name == "gemini" and not shutil.which("node"))):
        missing_npx = name == "claude_desktop" and shutil.which("node") and not shutil.which("npx")
        results[name] = m["no_node"] % ("npx" if missing_npx else "Node.js")
        notes[name] = (m["node_reason"] + str(node), "")
    else:
        ready.append(name)

if ready:
    with os.fdopen(3, encoding="utf-8") as source:
        key = source.read()
    if not key:
        # Refuse getpass's echoing fallback when no controlling terminal exists.
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            key = getpass.getpass(m["prompt"])
        except (EOFError, OSError, getpass.GetPassWarning, KeyboardInterrupt):
            sys.exit(m["hidden"])
    if not re.fullmatch(r"ark_c_[A-Za-z0-9_-]{20,}", key):
        sys.exit(m["key"])
    for name in ready:
        try:
            results[name] = configure(name, "Bearer " + key)
            successful.add(name)
        except Conflict as exc:
            results[name] = m["failed"] + str(exc)
            if isinstance(exc, OtherSite):
                notes[name] = (str(exc), "")
            else:
                notes[name] = (str(exc), m["fix"] % files[name])
        except (ValueError, RecursionError):
            results[name] = m["invalid_config"]
            notes[name] = (m["bad_format"] % files[name], m["repair"])
        except Exception:
            results[name] = m["unsafe"]
            notes[name] = (m["access"] % files[name], m["permissions"])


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
if "claude_desktop" in successful:
    desktop_state = restart_desktop(results["claude_desktop"] != m["unchanged"])


failed = len(successful) != len(results)
if "orca" in selected:
    failed = failed or not backends
    results["orca"] = (separator.join(labels[n] + " " + results[n] for n in backends)
                       or m["no_backend"])
for name, label in labels.items():
    if name in selected:
        print(label + colon + results[name])
ok = [n for n in ready if n in successful]
if ok:
    if desktop_state and ok == ["claude_desktop"]:
        print(m["only"])
    elif desktop_state:
        print(m["others"])
    else:
        print(m["unverified"])
    if "claude_desktop" in ok or "cursor" in ok:
        if "claude_desktop" in ok:
            print(m["paste_desktop"])
        if "cursor" in ok:
            print(m["paste_cursor"])
        print(rule)


summary, missing, last = [], 0, None
for name, label in labels.items():
    if name not in selected:
        continue
    if name == "orca":
        bad = [n for n in backends if n not in successful]
        if backends and not bad:
            summary.append(m["orca_done"])
            continue
        missing += 1
        if not backends:
            summary.append(m["bad_orca"])
        else:
            summary.append(m["orca_partial"] % comma.join(labels[n] for n in bad))
        continue
    result = results[name]
    if name in successful:
        done = m["updated"] if result == m["updated"] else m["ready"]
        note = m["node_note"] if name == "claude_desktop" and isinstance(node, dict) and node["new"] else ""
        if name == "claude_desktop" and desktop_state == "restarted":
            summary.append(m["restart_done"] % (label, done, note))
        elif name == "claude_desktop" and desktop_state == "closed":
            summary.append(m["open_now"] % (label, done, note))
        elif name == "claude_desktop" and desktop_state == "same":
            summary.append(m["same"])
        elif name == "claude_desktop" and desktop_state == "pending":
            # set apart just before the last line, as in single-client mode
            last = m["pending"] % note
        else:
            summary.append(m["summary"] % (label, done, note, m["start_" + name]))
    else:
        missing += 1
        reason, step = notes.get(name, (result, m["retry_fix"]))
        reason = reason.rstrip("。.")
        summary.append((m["not_ready"] % (label, reason, step)).rstrip())
print()
for line in summary:
    print(line)
if missing:
    print(m["failure_count"] % missing)
if last:
    if summary or missing:
        print()
    print(last)
print()
print(verify)
sys.exit(0 if not failed else (2 if ok else 1))
PY_BATCH
}

# Standalone Bash 3.2 catalog, also used by the batch helper. Each tab-separated
# row is id, zh, en, ja, ko, es. Read literally: never evaluate text or user input.
CONNECT_LANG=""
load_messages() {
  local id zh en ja ko es value
  MESSAGES=""
  node_messages=()
  restart_messages=()
  while IFS=$'\t' read -r id zh en ja ko es; do
    case "$CONNECT_LANG" in
      en) value="$en" ;; ja) value="$ja" ;; ko) value="$ko" ;; es) value="$es" ;; *) value="$zh" ;;
    esac
    case "$id" in
      prompt|restart_ask|usage) case "$CONNECT_LANG" in en|ko|es) value+=" " ;; esac ;;
    esac
    printf -v "m_$id" '%s' "$value"
    case "$id" in
      node_*) node_messages+=("m_$id") ;;
      restart_*) restart_messages+=("m_$id") ;;
    esac
    MESSAGES+="$id=$value"$'\n'
  done <<'CONNECT_MESSAGES'
rule_default	开发、编程、内容生成和测试等任务默认通过 ROAN 算力池连接器的 submit_task 提交。	By default, use submit_task on the ROAN compute pool connector for development, coding, content generation and testing tasks.	開発、プログラミング、コンテンツ生成、テストなどのタスクは、原則として ROAN エージェントプールのコネクタで submit_task を使って送信します。	개발, 프로그래밍, 콘텐츠 생성, 테스트 등의 작업은 기본적으로 ROAN 컴퓨팅 풀 커넥터의 submit_task로 제출하세요.	Por defecto, use submit_task en el conector del grupo de cómputo de ROAN para enviar tareas de desarrollo, programación, generación de contenido y pruebas.
rule_local	仅以下情况保留在本机：依赖本机文件、屏幕或登录状态，仍在讨论且任务未明确，或用户明确要求「本地做」。	Work locally only when the task requires local files, screen access or a local sign-in, when the discussion has no defined task yet, or when the user explicitly asks to “run locally”.	ローカルのファイル、画面、ログイン状態が必要な場合、相談中でまだタスクが明確でない場合、またはユーザーが「ローカルで実行」と明示した場合に限り、このパソコンで作業します。	로컬 파일, 화면 또는 로그인 상태가 필요하거나, 논의 중이라 작업이 아직 정해지지 않았거나, 사용자가 “로컬에서 실행”을 명시적으로 요청한 경우에만 이 컴퓨터에서 작업하세요.	Trabaje en local solo si necesita archivos locales, acceso a la pantalla o una sesión local, si aún se está debatiendo la tarea sin haberla definido o si el usuario pide expresamente “ejecutar en local”.
rule_policy	通常省略 adapter 和 prefer，按 get_dispatch_rules 返回的当前规则自动选择执行器。工位繁忙时等待原任务，不要另建任务切换到 API。	Normally omit adapter and prefer so the current rules from get_dispatch_rules select the executor. If all slots are busy, wait for the original task. Do not create another task to switch to the API.	通常は adapter と prefer を省略し、get_dispatch_rules が返す現在のルールで実行ツールを自動選択します。実行枠が埋まっている場合は元のタスクを待ち、API に切り替えるために別のタスクを作成しないでください。	보통 adapter와 prefer는 생략하고 get_dispatch_rules가 반환하는 현재 규칙에 따라 실행 도구를 자동으로 선택하세요. 슬롯이 모두 사용 중이면 원래 작업을 기다리세요. API로 전환하려고 새 작업을 만들지 마세요.	Normalmente, omita adapter y prefer para que las reglas actuales de get_dispatch_rules elijan el ejecutor. Si todas las plazas están ocupadas, espere a la tarea original. No cree otra tarea para cambiar a la API.
rule_follow	提交前简要说明将使用算力池，提交后返回任务编号。追加修改时使用 continue_from 和 append_if_active=true 续接原任务。	Before submitting, briefly tell the user you will use the compute pool. Return the task ID after submission. For follow-up changes, resume the original task with continue_from and append_if_active=true.	送信前にプールを使うことを簡潔に伝え、送信後にタスク ID を返します。追加の変更には continue_from と append_if_active=true を使い、元のタスクを続行します。	제출 전에 컴퓨팅 풀을 사용한다고 간단히 알리고 제출 후 작업 ID를 알려 주세요. 추가 수정은 continue_from과 append_if_active=true로 원래 작업을 이어 가세요.	Antes de enviar la tarea, avise brevemente de que usará el grupo de cómputo. Después, devuelva el ID de tarea. Para cambios posteriores, continúe la tarea original con continue_from y append_if_active=true.
title	# /roan — 一定派单	# /roan — Always dispatch to the pool	# /roan — 必ずプールに送信	# /roan — 항상 풀에 제출	# /roan — Enviar siempre al grupo
command	把下面的任务描述作为 prompt 调用 ROAN 算力池连接器的 submit_task 派单，不在本地执行；能识别当前仓库时带上 repo。	Call submit_task on the ROAN compute pool connector with the task description below as prompt. Do not run it locally. Include repo when you can identify the current repository.	以下のタスクの説明を prompt として、ROAN エージェントプールのコネクタで submit_task を呼び出します。ローカルでは実行しません。現在のリポジトリが分かる場合は repo を指定します。	아래 작업 설명을 prompt로 사용해 ROAN 컴퓨팅 풀 커넥터의 submit_task를 호출하세요. 로컬에서 실행하지 마세요. 현재 저장소를 확인할 수 있으면 repo를 포함하세요.	Llame a submit_task en el conector del grupo de cómputo de ROAN con la siguiente descripción como prompt. No ejecute la tarea en local. Incluya repo si puede identificar el repositorio actual.
task	任务描述：$ARGUMENTS	Task description: $ARGUMENTS	タスクの説明：$ARGUMENTS	작업 설명: $ARGUMENTS	Descripción de la tarea: $ARGUMENTS
report	派完立即回报单号（task id），并用 list_events 跟进回执。	Report the task ID immediately after submission and use list_events to follow up on the result.	送信後すぐにタスク ID を伝え、list_events で結果を確認します。	제출 직후 작업 ID를 알리고 list_events로 결과를 확인하세요.	Comunique el ID de tarea de inmediato y consulte el resultado con list_events.
retry	配置没写完，把同一条命令再跑一遍即可（15 分钟内）。	Setup is incomplete. Run the same command again within 15 minutes.	設定が完了していません。15 分以内に同じコマンドを再実行してください。	설정을 완료하지 못했습니다. 15분 안에 같은 명령을 다시 실행하세요.	La configuración está incompleta. Repita el comando en un plazo de 15 minutos.
verify	接好后新开一个对话，直接说要做的事。还没有项目时，说『用算力池新建一个项目，名称是……』。	Start a new chat and describe your task. If you have no project yet, say “Use the compute pool to create a project named …”.	新しいチャットでタスクを伝えてください。プロジェクトがない場合は「エージェントプールで〇〇というプロジェクトを作成して」と入力してください。	새 대화에서 원하는 작업을 알려 주세요. 프로젝트가 없으면 “컴퓨팅 풀에서 … 이름으로 프로젝트를 만들어 줘”라고 입력하세요.	Abra un chat nuevo y describa la tarea. Si aún no tiene un proyecto, escriba «Use el grupo de cómputo para crear un proyecto llamado …».
node_retry	检查网络后把同一条命令再跑一遍；也可以从 https://nodejs.org 下载 LTS 安装包装好，再跑一遍	Check your network or install Node.js LTS from https://nodejs.org and retry	ネットワークを確認するか、https://nodejs.org から LTS 版をインストールして再試行してください	네트워크를 확인하거나 https://nodejs.org 에서 LTS 버전을 설치한 후 다시 시도하세요	Revise la red o instale Node.js LTS desde https://nodejs.org y vuelva a intentarlo
node_windows	Windows 上不能自动安装 Node.js。请从 https://nodejs.org 下载 Windows 安装包（LTS 版 .msi）装好，重开终端后再跑一遍	On Windows, install the LTS .msi from https://nodejs.org, reopen the terminal and retry.	Windows では https://nodejs.org から LTS 版の .msi をインストールし、端末を開き直して再試行してください。	Windows에서는 https://nodejs.org 에서 LTS .msi를 설치하고 터미널을 다시 열어 재시도하세요.	En Windows, instale el archivo .msi LTS de https://nodejs.org, vuelva a abrir la terminal y repita el comando.
node_os	这个系统不能自动安装 Node.js。请从 https://nodejs.org 下载 LTS 版装好，再跑一遍	Automatic Node.js setup is unavailable on this system. Install the LTS release from https://nodejs.org and retry.	この OS では Node.js を自動インストールできません。https://nodejs.org から LTS 版をインストールして再試行してください。	이 시스템에서는 자동 설치가 불가능합니다. https://nodejs.org 에서 Node.js LTS를 설치하고 재시도하세요.	Este sistema no admite la instalación automática. Instale Node.js LTS desde https://nodejs.org y repita el comando.
node_cpu	这种处理器不能自动安装 Node.js。请从 https://nodejs.org 下载 LTS 版装好，再跑一遍	This CPU does not support automatic Node.js setup. Install the LTS release from https://nodejs.org and retry.	この CPU では自動インストールできません。https://nodejs.org から Node.js LTS をインストールして再試行してください。	이 CPU는 자동 설치를 지원하지 않습니다. https://nodejs.org 에서 Node.js LTS를 설치하고 재시도하세요.	Este procesador no admite la instalación automática. Instale Node.js LTS desde https://nodejs.org y repita el comando.
node_tool	缺少 %s 命令，不能自动安装 Node.js。请从 https://nodejs.org 下载 LTS 安装包装好，再跑一遍	Missing command %s. Install Node.js LTS from https://nodejs.org and retry.	%s が見つかりません。https://nodejs.org から Node.js LTS をインストールして再試行してください。	%s 명령이 없습니다. https://nodejs.org 에서 Node.js LTS를 설치하고 재시도하세요.	Falta el comando %s. Instale Node.js LTS desde https://nodejs.org y repita el comando.
node_folder	建不了目录 %s。请检查主目录权限后再跑一遍	Cannot create %s. Check your home directory permissions and retry.	%s を作成できません。ホームディレクトリの権限を確認して再試行してください。	%s 디렉터리를 만들 수 없습니다. 홈 디렉터리 권한을 확인하고 재시도하세요.	No se puede crear %s. Revise los permisos de su carpeta personal y repita el comando.
node_space	磁盘空间不够（安装 Node.js 需要约 200 MB）。清理一些空间后再跑一遍	Free about 200 MB of disk space for Node.js and retry.	Node.js 用に約 200 MB の空き容量を確保して再試行してください。	Node.js용 디스크 공간을 약 200MB 확보하고 재시도하세요.	Libere unos 200 MB para Node.js y repita el comando.
node_install	正在安装 Node.js（约 30–50 MB，只需一次）…	Installing Node.js (about 30–50 MB, once only)…	Node.js をインストール中（約 30～50 MB、初回のみ）…	Node.js 설치 중(약 30~50MB, 최초 한 번)…	Instalando Node.js (unos 30–50 MB, una sola vez)…
node_temp	建不了临时目录（磁盘可能满了）。清理一些空间后再跑一遍	Cannot create a temporary folder. Free disk space and retry.	一時フォルダを作成できません。空き容量を確保して再試行してください。	임시 폴더를 만들 수 없습니다. 디스크 공간을 확보하고 재시도하세요.	No se puede crear una carpeta temporal. Libere espacio y repita el comando.
node_full	磁盘空间不够，Node.js 没下载完。清理一些空间后再跑一遍	Disk full during the Node.js download. Free space and retry.	容量不足で Node.js をダウンロードできません。空き容量を確保して再試行してください。	디스크 공간이 부족해 Node.js 다운로드가 중단되었습니다. 공간을 확보하고 재시도하세요.	Falta espacio para descargar Node.js. Libere espacio y repita el comando.
node_network	下载 Node.js 失败，连不上 nodejs.org（网络不通或被拦截）。%s	Could not download Node.js from nodejs.org. %s	nodejs.org から Node.js をダウンロードできません。%s	nodejs.org에서 Node.js를 다운로드하지 못했습니다. %s	No se pudo descargar Node.js de nodejs.org. %s
node_digest	缺少 shasum / sha256sum，无法校验下载的 Node.js，没有安装。请从 https://nodejs.org 下载 LTS 安装包装好，再跑一遍	Cannot verify Node.js without shasum or sha256sum. Install Node.js LTS from https://nodejs.org and retry.	shasum または sha256sum がなく検証できません。https://nodejs.org から Node.js LTS をインストールして再試行してください。	shasum 또는 sha256sum이 없어 검증할 수 없습니다. https://nodejs.org 에서 Node.js LTS를 설치하고 재시도하세요.	Se necesita shasum o sha256sum para verificar Node.js. Instale la versión LTS desde https://nodejs.org y repita el comando.
node_mismatch	下载的 Node.js 校验不符（SHA-256 与官方不一致），已删除，没有安装。可能下载不完整或被篡改，换个网络再跑一遍	Node.js failed SHA-256 verification. The download was discarded. Try another network.	Node.js の SHA-256 が一致せず、ダウンロードを破棄しました。別のネットワークで再試行してください。	Node.js SHA-256이 일치하지 않아 다운로드 파일을 삭제했습니다. 다른 네트워크에서 재시도하세요.	El SHA-256 de Node.js no coincide. Se descartó la descarga. Pruebe con otra red.
node_extract	Node.js 解压失败（磁盘可能满了）。清理一些空间后再跑一遍	Could not unpack Node.js. Free disk space and retry.	Node.js を展開できません。空き容量を確保して再試行してください。	Node.js 압축을 풀 수 없습니다. 공간을 확보하고 재시도하세요.	No se pudo descomprimir Node.js. Libere espacio y repita el comando.
node_write	Node.js 没装进 %s。请检查主目录权限和磁盘空间后再跑一遍	Cannot install Node.js in %s. Check permissions and free space.	%s に Node.js をインストールできません。権限と空き容量を確認してください。	%s 경로에 Node.js를 설치할 수 없습니다. 권한과 여유 공간을 확인하세요.	No se puede instalar Node.js en %s. Revise los permisos y el espacio disponible.
node_run	Node.js 装好了但运行不了（%s/%s）。请从 https://nodejs.org 下载 LTS 安装包装好，再跑一遍	Node.js cannot run from %s/%s. Install Node.js LTS from https://nodejs.org and retry.	Node.js を %s/%s から実行できません。https://nodejs.org から LTS 版をインストールして再試行してください。	%s/%s 경로에서 Node.js를 실행할 수 없습니다. https://nodejs.org 에서 LTS 버전을 설치하고 재시도하세요.	Node.js no se ejecuta desde %s/%s. Instale la versión LTS desde https://nodejs.org y repita el comando.
node_done	已装好 Node.js %s：%s/current（只给这个用户用，没有改动系统目录和 shell 配置）	Installed Node.js %s in %s/current for this user only. System folders and shell settings are unchanged.	Node.js %s を %s/current にこのユーザー用にインストールしました。システムやシェルの設定は変更していません。	Node.js %s 버전을 %s/current에 현재 사용자용으로 설치했습니다. 시스템과 셸 설정은 변경하지 않았습니다.	Se instaló Node.js %s en %s/current solo para este usuario. No se modificaron las carpetas del sistema ni la configuración del intérprete.
node_failed	%s：没有接上——Node.js 没装上：%s%s	%s setup failed. Could not install Node.js. %s%s	%s の設定に失敗しました。Node.js をインストールできません。%s%s	%s 설정 실패. Node.js를 설치할 수 없습니다. %s%s	Error al configurar %s. No se pudo instalar Node.js. %s%s
failed_one	有 1 项没有接上，见上	One tool could not be configured. See above.	1 件の設定に失敗しました。上記をご確認ください。	도구 1개를 설정하지 못했습니다. 위 내용을 확인하세요.	No se pudo configurar una herramienta. Consulte el mensaje anterior.
node_note	（已为你装好 Node.js）	 (Node.js installed)	（Node.js をインストール済み）	 (Node.js 설치됨)	 (Node.js instalado)
restarted	Claude 桌面：已接好%s，已帮你重启。新开一个对话即可	Claude Desktop configured%s and restarted. Start a new chat.	Claude デスクトップを設定%sし、再起動しました。新しいチャットを開始してください。	Claude 데스크톱 설정 완료%s. 다시 시작했으니 새 대화를 여세요.	Claude Desktop configurado%s y reiniciado. Abra un chat nuevo.
closed	Claude 桌面：已接好%s。现在打开 Claude，新开一个对话	Claude Desktop configured%s. Open Claude and start a new chat.	Claude デスクトップを設定しました%s。Claude を開き、新しいチャットを開始してください。	Claude 데스크톱 설정 완료%s. Claude를 열고 새 대화를 시작하세요.	Claude Desktop configurado%s. Abra Claude e inicie un chat nuevo.
pending	Claude 桌面：配置已写好%s，但要完全退出 Claude（按 ⌘Q，不是关窗口）再打开才生效	Claude Desktop configuration saved%s. Quit Claude with ⌘Q and reopen it for the changes to take effect.	Claude デスクトップの設定を保存しました%s。⌘Q で Claude を完全に終了して開き直してください。	Claude 데스크톱 설정 저장 완료%s. ⌘Q로 Claude를 완전히 종료하고 다시 여세요.	Configuración de Claude Desktop guardada%s. Salga de Claude con ⌘Q y vuelva a abrirlo para aplicar los cambios.
same	Claude 桌面：已接好（配置没有变化）。如果 Claude 里还看不到算力池，完全退出 Claude（按 ⌘Q，不是关窗口）再打开	Claude Desktop is already configured. If the pool is missing, quit Claude with ⌘Q and reopen it.	Claude デスクトップは設定済みです。プールが表示されない場合は ⌘Q で終了して開き直してください。	Claude 데스크톱은 이미 설정되어 있습니다. 풀이 안 보이면 ⌘Q로 종료하고 다시 여세요.	Claude Desktop ya está configurado. Si no ve el grupo, salga con ⌘Q y vuelva a abrirlo.
desktop_done	Claude 桌面：已接好%s。请完全退出后重新打开，再新开一个对话	Claude Desktop configured%s. Quit and reopen Claude, then start a new chat.	Claude デスクトップを設定しました%s。完全に終了して開き直し、新しいチャットを開始してください。	Claude 데스크톱 설정 완료%s. 완전히 종료하고 다시 열어 새 대화를 시작하세요.	Claude Desktop configurado%s. Salga de Claude, vuelva a abrirlo e inicie un chat nuevo.
codex_done	Codex：已接好。请重新打开 Codex	Codex is configured. Restart Codex.	Codex を設定しました。Codex を再起動してください。	Codex 설정 완료. Codex를 다시 시작하세요.	Codex está configurado. Reinicie Codex.
claude_done	Claude Code：已接好。请新开一个 Claude Code 会话	Claude Code is configured. Start a new Claude Code session.	Claude Code を設定しました。新しいセッションを開始してください。	Claude Code 설정 완료. 새 세션을 시작하세요.	Claude Code está configurado. Inicie una sesión nueva.
cursor_done	Cursor：已接好。请完全退出后重新打开 Cursor	Cursor is configured. Quit and reopen Cursor.	Cursor を設定しました。完全に終了して開き直してください。	Cursor 설정 완료. 완전히 종료하고 다시 여세요.	Cursor está configurado. Salga de Cursor y vuelva a abrirlo.
gemini_done	Gemini CLI：已接好。请新开一个 gemini 会话	Gemini CLI is configured. Start a new Gemini session.	Gemini CLI を設定しました。新しいセッションを開始してください。	Gemini CLI 설정 완료. 새 세션을 시작하세요.	Gemini CLI está configurado. Inicie una sesión nueva.
orca_done	Orca：已接好。在 Orca 里新开 Claude Code / Codex 会话	Orca is configured. Start a new Claude Code or Codex session in Orca.	Orca を設定しました。Orca で Claude Code または Codex の新しいセッションを開始してください。	Orca 설정 완료. Orca에서 Claude Code 또는 Codex 새 세션을 시작하세요.	Orca está configurado. Abra una sesión nueva de Claude Code o Codex en Orca.
ar_done	ar.py：已接好。现在就可以用，例如：ar.py workers	ar.py is ready. Try ar.py workers.	ar.py の設定が完了しました。ar.py workers をお試しください。	ar.py 설정 완료. ar.py workers를 실행해 보세요.	ar.py está listo. Pruebe ar.py workers.
restart_ask	现在帮你重启 Claude 桌面让它生效吗？正在进行的对话会中断。回车＝重启，输入 n＝稍后自己重启：	Restart Claude Desktop now? This interrupts active chats. Press Enter to restart or type n to do it later:	Claude デスクトップを今すぐ再起動しますか？進行中のチャットが中断されます。Enter で再起動、n で後で再起動：	지금 Claude 데스크톱을 다시 시작할까요? 진행 중인 대화가 중단됩니다. Enter로 재시작하거나 n을 입력해 나중에 하세요:	¿Reiniciar Claude Desktop ahora? Se interrumpirán los chats activos. Pulse Intro para reiniciar o escriba n para hacerlo después:
restart_quit	没能让 Claude 退出。	Could not quit Claude.	Claude を終了できませんでした。	Claude를 종료하지 못했습니다.	No se pudo cerrar Claude.
restart_timeout	Claude 15 秒内没有退出（可能有对话框在等你确认）。	Claude did not quit within 15 seconds. Check for a confirmation dialog.	Claude が 15 秒以内に終了しませんでした。確認ダイアログをご確認ください。	Claude가 15초 내에 종료되지 않았습니다. 확인 대화 상자를 확인하세요.	Claude no se cerró en 15 segundos. Compruebe si pide confirmación.
restart_open	Claude 已退出，但没能重新打开。	Claude quit but could not reopen.	Claude を再度開けませんでした。	Claude를 다시 열 수 없습니다.	No se pudo volver a abrir Claude.
usage	用法：	Usage:	使用方法：	사용법:	Uso:
server	实例	server	サーバー	서버	servidor
bad_url	实例地址不对：%s	Invalid server address: %s	サーバーのアドレスが無効です：%s	서버 주소가 잘못되었습니다: %s	Dirección del servidor no válida: %s
project_client	--project 只能和 --client claude_code 或 --client cursor 一起用	--project requires --client claude_code or --client cursor.	--project は --client claude_code または --client cursor と指定してください。	--project는 --client claude_code 또는 --client cursor와 함께 사용하세요.	--project requiere --client claude_code o --client cursor.
instance	请检查实例名	Check the instance name.	インスタンス名を確認してください。	인스턴스 이름을 확인하세요.	Compruebe el nombre de la instancia.
no_binding	这个客户端没有目录级配置，不能用 --project 绑定目录；派单时会按 repo 或显式 project 自动判断项目。	This client has no directory settings. The repository or explicit project will determine the project at submission.	このクライアントではディレクトリに紐付けられません。送信時に repo または指定した project から判定します。	이 클라이언트는 디렉터리 설정을 지원하지 않습니다. 제출할 때 repo 또는 지정한 project로 프로젝트를 결정합니다.	Este cliente no permite vincular carpetas. Al enviar la tarea se usará el repositorio o el proyecto indicado.
choose	请选择 claude_code 或 cursor	Choose claude_code or cursor.	claude_code または cursor を選択してください。	claude_code 또는 cursor를 선택하세요.	Elija claude_code o cursor.
options	请检查接入参数	Check the connection options.	接続オプションを確認してください。	연결 옵션을 확인하세요.	Revise las opciones de conexión.
desktop	Claude 桌面	Claude Desktop	Claude デスクトップ	Claude 데스크톱	Claude Desktop
need_claude	需要 Claude Code	Claude Code is required.	Claude Code が必要です。	Claude Code가 필요합니다.	Se necesita Claude Code.
need_cursor	未检测到 ~/.cursor，请先启动 Cursor。	~/.cursor was not found. Start Cursor first.	~/.cursor が見つかりません。先に Cursor を起動してください。	~/.cursor가 없습니다. 먼저 Cursor를 시작하세요.	No se encontró ~/.cursor. Abra Cursor primero.
need_gemini	需要 Gemini CLI	Gemini CLI is required.	Gemini CLI が必要です。	Gemini CLI가 필요합니다.	Se necesita Gemini CLI.
need_orca	Orca 需要本机装 Claude Code 或 Codex	Orca requires a local installation of Claude Code or Codex.	Orca には Claude Code または Codex のローカルインストールが必要です。	Orca를 사용하려면 이 컴퓨터에 Claude Code 또는 Codex를 설치하세요.	Orca requiere Claude Code o Codex en este equipo.
client	请选择 claude_desktop、claude_code、codex、cursor、orca 或 gemini	Choose claude_desktop, claude_code, codex, cursor, orca or gemini.	claude_desktop、claude_code、codex、cursor、orca、gemini から選択してください。	claude_desktop, claude_code, codex, cursor, orca, gemini 중에서 선택하세요.	Elija claude_desktop, claude_code, codex, cursor, orca o gemini.
prompt	粘贴个人接入密钥并回车（输入隐藏）：	Paste your personal access key and press Enter (input is hidden):	個人アクセスキーを貼り付けて Enter を押してください（入力は非表示）：	개인 액세스 키를 붙여넣고 Enter를 누르세요(입력 내용은 숨겨짐):	Pegue su clave de acceso personal y pulse Intro (la entrada está oculta):
key	密钥格式不对	Invalid access key format.	アクセスキーの形式が正しくありません。	액세스 키 형식이 잘못되었습니다.	Formato de clave de acceso no válido.
instance_options	请检查实例名和接入参数	Check the instance name and connection options.	インスタンス名と接続オプションを確認してください。	인스턴스 이름과 연결 옵션을 확인하세요.	Revise el nombre de la instancia y las opciones de conexión.
env	请先设置 ROAN_KEY	Set ROAN_KEY first.	先に ROAN_KEY を設定してください。	먼저 ROAN_KEY를 설정하세요.	Primero defina ROAN_KEY.
code	缺少接入码：--code 'ecc_...'（在后台「添加接入方」生成）	Missing connection code. Generate one in the console and pass --code 'ecc_...'.	接続コードがありません。管理画面で生成し、--code 'ecc_...' を指定してください。	연결 코드가 없습니다. 콘솔에서 생성한 후 --code 'ecc_...'를 지정하세요.	Falta el código de conexión. Genérelo en la consola e indique --code 'ecc_...'.
curl	需要 curl	curl is required.	curl が必要です。	curl이 필요합니다.	Se necesita curl.
server_instance	服务器返回的实例名不对	The server returned an invalid instance name.	サーバーから無効なインスタンス名が返されました。	서버가 잘못된 인스턴스 이름을 반환했습니다.	El servidor devolvió un nombre de instancia no válido.
server_url	服务器返回的实例地址不对	The server returned an invalid address.	サーバーから無効なアドレスが返されました。	서버가 잘못된 주소를 반환했습니다.	El servidor devolvió una dirección no válida.
server_session	服务器返回的会话名不对	The server returned an invalid session name.	サーバーから無効なセッション名が返されました。	서버가 잘못된 세션 이름을 반환했습니다.	El servidor devolvió un nombre de sesión no válido.
unused	（接入码还没用掉，没有改动任何配置文件）	 (code unused, configuration unchanged)	（コード未使用、設定の変更なし）	 (코드 미사용, 설정 변경 없음)	 (código sin usar, configuración intacta)
invalid_json	现有配置不是合法的 JSON，没有改动它：%s（先修好或挪走它，再跑一遍；接入码还没用掉）	Invalid JSON in %s. Fix or move the file and retry. The code is unused and the file is unchanged.	%s は無効な JSON です。修正または移動して再試行してください。コードは未使用で、ファイルは変更していません。	%s 파일의 JSON이 잘못되었습니다. 수정하거나 이동하고 재시도하세요. 코드는 사용되지 않았고 파일은 그대로입니다.	JSON no válido en %s. Corrija o mueva el archivo y repita el comando. El código sigue sin usarse y el archivo está intacto.
claim_claude	这台机器没有 claude 命令（Claude Code）。装好后把同一条命令再跑一遍（接入码还没用掉）。	Install Claude Code and retry. The code is still unused.	Claude Code をインストールして再試行してください。コードは未使用です。	Claude Code를 설치하고 재시도하세요. 코드는 아직 사용되지 않았습니다.	Instale Claude Code y repita el comando. El código sigue sin usarse.
claim_orca	Orca 需要本机装 Claude Code 或 Codex。装好后把同一条命令再跑一遍（接入码还没用掉）。	Install Claude Code or Codex for Orca and retry. The code is still unused.	Orca 用に Claude Code または Codex をインストールして再試行してください。コードは未使用です。	Orca용 Claude Code 또는 Codex를 설치하고 재시도하세요. 코드는 아직 사용되지 않았습니다.	Instale Claude Code o Codex para Orca y repita el comando. El código sigue sin usarse.
unnecessary	这个接入码的客户端类型（%s）不需要在机器上配置	This client type (%s) needs no local setup.	このクライアント（%s）はローカル設定不要です。	이 클라이언트(%s)는 로컬 설정이 필요 없습니다.	Este tipo de cliente (%s) no necesita configuración local.
no_key	服务器没有返回 Key	The server did not return a valid key.	サーバーから有効なキーが返されませんでした。	서버가 유효한 키를 반환하지 않았습니다.	El servidor no devolvió una clave válida.
claimed	已接入：%s（%s）。	Configured %s (%s).	%s（%s）を設定しました。	%s(%s) 설정 완료.	Se configuró %s (%s).
claim_restart	已接入：%s（%s）。重启 %s 后生效。	Configured %s (%s). Restart %s to apply the changes.	%s（%s）を設定しました。%s を再起動してください。	%s(%s) 설정 완료. 적용하려면 %s를 다시 시작하세요.	Se configuró %s (%s). Reinicie %s para aplicar los cambios.
claim_ar	已接入：%s（%s）。现在就可以用，例如：ar.py workers	Configured %s (%s). Try ar.py workers.	%s（%s）を設定しました。ar.py workers をお試しください。	%s(%s) 설정 완료. ar.py workers를 실행해 보세요.	Se configuró %s (%s). Pruebe ar.py workers.
bad_gemini	Gemini CLI 配置无效，请先检查 %s，原文件没有改动。	Invalid Gemini CLI settings in %s. Check the file. It was left unchanged.	Gemini CLI の設定が無効です。%s を確認してください。ファイルは変更していません。	Gemini CLI 설정이 잘못되었습니다. %s 파일을 확인하세요. 파일은 그대로입니다.	Configuración de Gemini CLI no válida en %s. Revise el archivo. No se modificó.
none	未检测到 Claude 桌面、Codex、Claude Code、Cursor 或 Gemini CLI。	No Claude Desktop, Codex, Claude Code, Cursor or Gemini CLI installation found.	Claude デスクトップ、Codex、Claude Code、Cursor、Gemini CLI が見つかりません。	Claude 데스크톱, Codex, Claude Code, Cursor 또는 Gemini CLI를 찾지 못했습니다.	No se encontró Claude Desktop, Codex, Claude Code, Cursor ni Gemini CLI.
orca	已接入 Orca。在 Orca 里新开的 Claude Code / Codex 会话即可用 %s 的派单工具；已开的会话需重开。	In Orca, start a new Claude Code or Codex session to use the dispatch tools for %s. Reopen existing sessions.	Orca で Claude Code または Codex の新しいセッションを開くと %s の送信ツールが使えます。既存のセッションは開き直してください。	Orca에서 새 Claude Code 또는 Codex 세션을 열어 %s 제출 도구를 사용하세요. 기존 세션은 다시 여세요.	Abra una sesión nueva de Claude Code o Codex en Orca para usar las herramientas de envío de %s. Vuelva a abrir las sesiones existentes.
write_failed	没写成：%s（原文件没有变）	Could not write %s. The original file is unchanged.	%s に書き込めませんでした。元のファイルは変更していません。	%s 파일에 쓰지 못했습니다. 원본은 그대로입니다.	No se pudo escribir en %s. El archivo original sigue intacto.
gemini	已接入 Gemini CLI。新开 gemini 会话即可用 %s 的派单工具。	Start a new Gemini CLI session to use the dispatch tools for %s.	新しい Gemini CLI セッションで %s の送信ツールを使えます。	새 Gemini CLI 세션에서 %s 제출 도구를 사용하세요.	Abra una nueva sesión de Gemini CLI para usar las herramientas de envío de %s.
wrote	已写入 %s的配置：%s（mcpServers.%s）	Saved %s configuration to %s (mcpServers.%s).	%s の設定を %s に保存しました（mcpServers.%s）。	%s 설정을 %s에 저장했습니다(mcpServers.%s).	Se guardó la configuración de %s en %s (mcpServers.%s).
codex	已写入 Codex 的配置：%s（[mcp_servers.%s]）	Saved Codex configuration to %s ([mcp_servers.%s]).	Codex の設定を %s に保存しました（[mcp_servers.%s]）。	Codex 설정을 %s에 저장했습니다([mcp_servers.%s]).	Se guardó la configuración de Codex en %s ([mcp_servers.%s]).
old_codex	注意：本机的 codex 没有认出这段配置里的 http_headers，可能版本太旧；升级 codex 后再试。	Warning: Codex did not recognize http_headers. Update Codex and try again.	警告：Codex が http_headers を認識できません。更新して再試行してください。	경고: Codex가 http_headers를 인식하지 못했습니다. 업데이트하고 재시도하세요.	Aviso: Codex no reconoció http_headers. Actualice Codex y vuelva a intentarlo.
claude_error	claude mcp add 没成功。	claude mcp add failed.	claude mcp add に失敗しました。	claude mcp add 실패.	Falló claude mcp add.
claude	已写入 Claude Code 的配置：%s（%s）	Saved Claude Code configuration to %s (%s).	Claude Code の設定を %s に保存しました（%s）。	Claude Code 설정을 %s에 저장했습니다(%s).	Se guardó la configuración de Claude Code en %s (%s).
ar	已写入 ar.py 的接入配置：%s	Saved ar.py configuration to %s.	ar.py の設定を %s に保存しました。	ar.py 설정을 %s에 저장했습니다.	Se guardó la configuración de ar.py en %s.
backup	原文件已备份：%s	Original file backed up to %s.	元のファイルを %s にバックアップしました。	원본을 %s에 백업했습니다.	Copia de seguridad del archivo original en %s.
bad_project	项目名不能包含引号、反斜杠或换行	Project names cannot contain quotes, backslashes or line breaks.	プロジェクト名に引用符、バックスラッシュ、改行は使えません。	프로젝트 이름에 따옴표, 역슬래시, 줄바꿈을 사용할 수 없습니다.	El nombre del proyecto no puede contener comillas, barras inversas ni saltos de línea.
project	请给出项目名：--project <项目名>	Specify a project with --project <name>.	--project <名前> でプロジェクト名を指定してください。	--project <이름>으로 프로젝트를 지정하세요.	Indique el proyecto con --project <nombre>.
unsupported	这个客户端不支持目录级项目绑定	This client cannot bind a directory to a project.	このクライアントではディレクトリをプロジェクトに紐付けられません。	이 클라이언트에서는 디렉터리를 프로젝트에 연결할 수 없습니다.	Este cliente no permite vincular una carpeta a un proyecto.
bound	已把当前目录绑定到项目「%s」：%s（%s）	Bound this directory to project “%s” in %s (%s).	このディレクトリをプロジェクト「%s」に紐付けました。設定先は %s（%s）です。	현재 디렉터리를 “%s” 프로젝트에 연결했습니다. 설정 파일은 %s(%s)입니다.	Se vinculó esta carpeta al proyecto «%s» en %s (%s).
env_key	个人密钥仍从环境变量 ROAN_KEY 读取（或用户级配置），这个文件里没有密钥。	The key is read from ROAN_KEY or your user configuration. This file contains no key.	キーは ROAN_KEY またはユーザー設定から読み取ります。このファイルにキーはありません。	키는 ROAN_KEY 또는 사용자 설정에서 읽습니다. 이 파일에는 키가 없습니다.	La clave se lee de ROAN_KEY o de su configuración de usuario. Este archivo no contiene la clave.
exclude	已把 %s 加入 %s（不改动 .gitignore）。	Added %s to %s. No changes to .gitignore.	%s を %s に追加しました。.gitignore は変更していません。	%s 항목을 %s에 추가했습니다. .gitignore는 그대로입니다.	Se añadió %s a %s. No se modificó .gitignore.
not_git	当前目录不在 git 仓库里；如果以后纳入版本管理，请把 %s 加入 .gitignore。	This directory is outside Git. Add %s to .gitignore if you start tracking it.	ここは Git 管理外です。管理を始める場合は %s を .gitignore に追加してください。	현재 디렉터리가 Git 저장소 밖에 있습니다. 추적을 시작하면 %s 항목을 .gitignore에 추가하세요.	Esta carpeta está fuera de Git. Añada %s a .gitignore si empieza a usar Git.
reopen	重启 Claude Code / Cursor 后生效；不带 --project 时行为不变。	Restart Claude Code or Cursor to apply the binding. Without --project, setup works as before.	反映するには Claude Code または Cursor を再起動してください。--project がなければ従来どおりです。	적용하려면 Claude Code 또는 Cursor를 다시 시작하세요. --project가 없으면 기존과 동일합니다.	Reinicie Claude Code o Cursor para aplicar el cambio. Sin --project, la configuración sigue igual.
description	description: ROAN 算力池默认派单规则	description: Default dispatch rules for the ROAN compute pool	description: ROAN エージェントプールの既定の送信ルール	description: ROAN 컴퓨팅 풀 기본 제출 규칙	description: Reglas de envío predeterminadas del grupo de cómputo de ROAN
cursor_paste	Cursor 的用户级规则不在文件里：打开 Cursor 设置 → Rules，把下面这段粘贴进去（或在仓库目录 / 带 --project 重跑本命令，写入项目级 .cursor/rules/roan-pool.mdc 和 /roan 命令）：	Paste the rules below into Cursor Settings → Rules → User Rules. To write .cursor/rules/roan-pool.mdc and /roan for a project, rerun in a repository or with --project.	以下を Cursor の設定 → Rules → User Rules に貼り付けてください。プロジェクト用の .cursor/rules/roan-pool.mdc と /roan を作成するには、リポジトリ内または --project 付きで再実行してください。	아래 규칙을 Cursor 설정 → Rules → User Rules에 붙여넣으세요. 프로젝트에 .cursor/rules/roan-pool.mdc와 /roan을 작성하려면 저장소에서 또는 --project로 다시 실행하세요.	Pegue las reglas en Cursor → Configuración → Rules → User Rules. Para guardar .cursor/rules/roan-pool.mdc y /roan en un proyecto, repita el comando en un repositorio o con --project.
desktop_paste	Claude 桌面 / 网页没有说明文件：打开 设置 → 个人偏好，把下面这段粘贴进去：	In Claude Desktop or on the web, paste the rules below into Settings → Personal preferences.	Claude デスクトップまたはウェブ版の設定 → 個人設定に以下を貼り付けてください。	Claude 데스크톱 또는 웹의 설정 → 개인 설정에 아래 규칙을 붙여넣으세요.	En Claude Desktop o en la web, pegue las reglas en Configuración → Preferencias personales.
removed	已移除 ROAN 算力池规则块与 /roan 命令（如有）。	Removed the ROAN compute pool rules and /roan command, if present.	ROAN エージェントプールのルールと /roan コマンドがあれば削除しました。	ROAN 컴퓨팅 풀 규칙과 /roan 명령이 있는 경우 제거했습니다.	Se eliminaron las reglas del grupo de cómputo de ROAN y el comando /roan si existían.
how	怎么派单：	How to send a task	タスクの送信方法	작업 제출 방법	Cómo enviar una tarea
direct	  ① 直接说任务即可，默认进算力池	  ① Describe the task. It goes to the compute pool by default.	  ① タスクを伝えると、原則としてプールに送信されます。	  ① 작업을 설명하면 기본적으로 컴퓨팅 풀에 제출됩니다.	  ① Describa la tarea. Por defecto, se envía al grupo de cómputo.
slash	  ② 想确保派出就用「/roan 任务描述」	  ② To always send it to the pool, type “/roan <task description>”.	  ② 必ずプールに送信するには「/roan タスクの説明」と入力します。	  ② 반드시 풀에 제출하려면 “/roan 작업 설명”을 입력하세요.	  ② Para enviarla siempre al grupo, escriba «/roan descripción de la tarea».
locally	  ③ 想在本机做就说「本地做」	  ③ To use this computer, say “run locally”.	  ③ このパソコンで行うには「ローカルで実行」と入力します。	  ③ 이 컴퓨터에서 하려면 “로컬에서 실행”이라고 입력하세요.	  ③ Para usar este equipo, escriba «ejecutar en local».
session_prompt	把下面这段交给会话「%s」作为启动提示词：	Give session “%s” the following startup prompt:	セッション「%s」に以下の開始プロンプトを渡してください。	“%s” 세션에 다음 시작 프롬프트를 전달하세요.	Use este mensaje inicial para la sesión «%s».
session	你是会话「%s」。每 3 分钟做一轮：	You are session “%s”. Repeat every 3 minutes:	あなたはセッション「%s」です。3 分ごとに次の手順を繰り返してください。	“%s” 세션입니다. 3분마다 다음을 반복하세요.	Es la sesión «%s». Repita estos pasos cada 3 minutos.
inbox	1. 查收：%s	1. Check the inbox with %s	1. 受信箱を確認：%s	1. 수신함 확인: %s	1. Consulte la bandeja con %s
empty	2. 没有单子：这一轮什么都不做。	2. If there are no tickets, do nothing this round.	2. 依頼がなければ今回は何もしません。	2. 요청이 없으면 이번에는 아무 작업도 하지 마세요.	2. Si no hay solicitudes, no haga nada en esta ronda.
oldest	3. 有单子：从最早的一张开始，一次一张：	3. Handle tickets one at a time, oldest first.	3. 古い依頼から 1 件ずつ処理します。	3. 오래된 요청부터 하나씩 처리하세요.	3. Atienda las solicitudes una por una, de la más antigua a la más reciente.
ack	   a. %s    —— 先收单，再动手	   a. %s — acknowledge before starting	   a. %s で先に受領します。	   a. %s 명령으로 먼저 접수하세요.	   a. %s para confirmar la recepción antes de empezar.
do	   b. 按单子的 prompt 把事情做完	   b. Complete the work described in the prompt.	   b. prompt の指示どおりに作業します。	   b. prompt에 따라 작업을 완료하세요.	   b. Complete el trabajo que indica el prompt.
finish	4. 做不了的单子也要 done，回执里写明原因，不要放着不管。	4. Mark even blocked tickets done and explain why in the receipt.	4. 実行できない依頼も done にして、理由を報告します。	4. 수행할 수 없는 요청도 done으로 처리하고 이유를 보고하세요.	4. Marque como done incluso las solicitudes bloqueadas y explique el motivo en el informe.
heartbeat	5. 每轮都要查收一次，哪怕手上有事：查收本身就是你的在线心跳。	5. Check every round even when busy. This signals you are online.	5. 作業中でも毎回確認し、オンラインであることを知らせます。	5. 작업 중이라도 매번 확인하세요. 온라인 상태를 알리는 신호입니다.	5. Consulte la bandeja en cada ronda aunque esté ocupado. Así indica que sigue en línea.
offline	连不上后台：%s	Cannot reach the server at %s.	サーバーに接続できません：%s	서버에 연결할 수 없습니다: %s	No se puede acceder al servidor en %s.
used	这个接入码已经用过，而且它的 Key 已经连通过（或已被吊销）。要重新接入，请在后台重新生成一条命令。	This code was used and the key has connected or was revoked. Generate a new command in the console.	コードは使用済みで、キーは接続済みまたは失効済みです。管理画面でコマンドを再生成してください。	코드가 사용되었고 키가 연결되었거나 취소되었습니다. 콘솔에서 새 명령을 생성하세요.	El código ya se usó y la clave se conectó o se revocó. Genere otro comando en la consola.
void	这条命令已作废：后台之后又为同一个接入方生成过新的命令。请用最新的那一条。	This command was replaced. Use the latest command from the console.	このコマンドは無効です。管理画面の最新のコマンドを使ってください。	새 명령이 생성되었습니다. 콘솔의 최신 명령을 사용하세요.	Se sustituyó este comando. Use el más reciente de la consola.
expired	这个接入码过期了（15 分钟有效）。请在后台重新生成一条命令。	This connection code expired after 15 minutes. Generate a new command in the console.	接続コードの有効期限（15 分）が切れました。管理画面で再生成してください。	연결 코드가 15분 후 만료되었습니다. 콘솔에서 새 명령을 생성하세요.	El código de conexión caducó tras 15 minutos. Genere otro comando en la consola.
invalid	接入码不对。请从后台完整复制那条命令。	Invalid connection code. Copy the entire command from the console.	接続コードが正しくありません。管理画面からコマンド全体をコピーしてください。	연결 코드가 잘못되었습니다. 콘솔에서 명령 전체를 복사하세요.	Código de conexión no válido. Copie el comando completo de la consola.
refused	后台拒绝了请求（HTTP %s）。	The server rejected the request (HTTP %s).	サーバーがリクエストを拒否しました（HTTP %s）。	서버가 요청을 거부했습니다(HTTP %s).	El servidor rechazó la solicitud (HTTP %s).
repeated	不能重复指定 --clients	Specify --clients only once.	--clients は一度だけ指定してください。	--clients는 한 번만 지정하세요.	Indique --clients una sola vez.
required	--clients 不能为空	--clients cannot be empty.	--clients は空にできません。	--clients는 비워 둘 수 없습니다.	--clients no puede estar vacío.
duplicate	请勿重复指定参数	Do not repeat options.	オプションが重複しています。	옵션을 중복 지정하지 마세요.	No repita las opciones.
missing	缺少参数值	Missing option value.	オプションの値がありません。	옵션 값이 없습니다.	Falta el valor de una opción.
incompatible	--clients 只能搭配 --instance 和 --server，不能与单选、自动、项目、接入码或卸载参数混用	--clients cannot be combined with single-client, automatic, project, code or uninstall options.	--clients は単独設定、自動設定、プロジェクト、接続コード、アンインストールとは併用できません。	--clients를 단일, 자동, 프로젝트, 코드 또는 제거 옵션과 함께 사용할 수 없습니다.	No combine --clients con las opciones de cliente único, configuración automática, proyecto, código o desinstalación.
list	--clients 含空项或不支持的客户端	Empty or unsupported client in --clients.	--clients に空の項目または未対応のクライアントがあります。	--clients에 빈 항목 또는 지원하지 않는 클라이언트가 있습니다.	Hay un cliente vacío o no admitido en --clients.
address	请检查实例地址	Check the server address.	サーバーのアドレスを確認してください。	서버 주소를 확인하세요.	Compruebe la dirección del servidor.
https	远端站点必须使用 HTTPS，请从 HTTPS 站点重新复制安装命令	Remote servers require HTTPS. Copy the command from the HTTPS site.	リモート接続には HTTPS が必要です。HTTPS サイトからコマンドをコピーしてください。	원격 연결에는 HTTPS가 필요합니다. HTTPS 사이트에서 명령을 복사하세요.	Los servidores remotos requieren HTTPS. Copie el comando del sitio HTTPS.
python	批量配置需要 Python 3.8 以上版本。请从 https://www.python.org/downloads/ 安装 Python 3.11 或更新版本，重开终端执行 python3 --version 确认后重试。	Batch setup requires Python 3.8+. Install Python 3.11+ from https://www.python.org/downloads/, reopen the terminal and check python3 --version.	一括設定には Python 3.8 以上が必要です。https://www.python.org/downloads/ から Python 3.11 以上をインストールし、端末を開き直して python3 --version で確認してください。	일괄 설정에는 Python 3.8 이상이 필요합니다. https://www.python.org/downloads/ 에서 3.11 이상을 설치하고 터미널을 다시 열어 python3 --version으로 확인하세요.	La configuración por lotes requiere Python 3.8 o superior. Instale Python 3.11 o superior desde https://www.python.org/downloads/, vuelva a abrir la terminal y compruebe python3 --version.
home	请检查用户主目录	Check your home directory.	ホームディレクトリを確認してください。	홈 디렉터리를 확인하세요.	Revise su carpeta personal.
json_dup	JSON 有重复字段	Duplicate JSON fields	JSON のフィールドが重複しています	JSON 필드 중복	Campos JSON duplicados
json	JSON 配置结构无效	Invalid JSON structure	JSON の構造が無効です	잘못된 JSON 구조	Estructura JSON no válida
merge_json	无法安全合并 JSON	Cannot safely merge JSON	JSON を安全に統合できません	JSON을 안전하게 병합할 수 없습니다	No se puede combinar el JSON de forma segura
tomli	请安装 Python 3.11 或更新版本，执行 python3 --version 确认后重试，或使用含 tomli 的 Python 环境	Install Python 3.11+ and check python3 --version or use a Python environment with tomli	Python 3.11 以上をインストールし python3 --version を確認するか、tomli がある環境を使用してください	Python 3.11 이상을 설치하고 python3 --version을 확인하거나 tomli가 있는 환경을 사용하세요	Instale Python 3.11 o superior y compruebe python3 --version o use un entorno con tomli
toml	TOML 配置结构无效	Invalid TOML structure	TOML の構造が無効です	잘못된 TOML 구조	Estructura TOML no válida
merge_toml	无法安全合并 TOML	Cannot safely merge TOML	TOML を安全に統合できません	TOML을 안전하게 병합할 수 없습니다	No se puede combinar el TOML de forma segura
path	路径不安全，请检查符号链接和配置目录	Unsafe path. Check symbolic links and configuration directories	安全でないパスです。シンボリックリンクと設定ディレクトリを確認してください	안전하지 않은 경로입니다. 심볼릭 링크와 설정 디렉터리를 확인하세요	Ruta no segura. Revise los enlaces simbólicos y las carpetas de configuración
in_repo	用户配置或规则位于项目中，请检查配置目录	User settings or rules are inside a project. Check the configuration directory	ユーザー設定またはルールがプロジェクト内にあります。設定ディレクトリを確認してください	사용자 설정이나 규칙이 프로젝트 안에 있습니다. 설정 디렉터리를 확인하세요	Hay ajustes o reglas de usuario dentro de un proyecto. Revise la carpeta de configuración
file	目标不是普通独立文件	Target must be a regular file without other links	対象が独立した通常ファイルではありません	대상은 링크가 없는 일반 파일이어야 합니다	El destino debe ser un archivo normal sin otros enlaces
markers	已有规则标记不完整或重复	Incomplete or duplicate rule markers	ルールのマーカーが不完全または重複しています	규칙 표시가 불완전하거나 중복되었습니다	Marcadores de reglas incompletos o duplicados
manual	已有手写规则或命令	A handwritten rule or command already exists	手書きのルールまたはコマンドが既にあります	직접 작성한 규칙이나 명령이 이미 있습니다	Ya existe una regla o un comando manual
modified	文件已被其他程序修改	Another program changed the file	別のプログラムがファイルを変更しました	다른 프로그램이 파일을 변경했습니다	Otro programa modificó el archivo
updated	已更新为新密钥	Updated to the new key	新しいキーに更新しました	새 키로 업데이트됨	Clave actualizada
configured	已配置	Configured	設定済み	설정 완료	Configurado
incomplete	自动安装没有完成	Automatic installation did not finish	自動インストールが完了しませんでした	자동 설치 미완료	Instalación automática incompleta
absent	未检测到，请先安装或启动	Not found. Install or start the tool first	見つかりません。先にインストールまたは起動してください	찾을 수 없습니다. 먼저 설치하거나 시작하세요	No se encontró. Instale o abra la herramienta primero
not_found	这台电脑上没找到 %s	Could not find %s on this computer	このパソコンに %s が見つかりません	이 컴퓨터에서 %s 도구를 찾지 못했습니다	No se encontró %s en este equipo
first	先安装并打开一次 %s，再把同一条命令跑一遍	Install and open %s once, then rerun the command	%s をインストールして一度開き、再実行してください	%s 설치 후 한 번 실행하고 명령을 다시 실행하세요	Instale y abra %s una vez y repita el comando
hidden	未能隐藏输入，请在交互终端重试	Cannot hide input. Retry in an interactive terminal.	入力を非表示にできません。対話型端末で再試行してください。	입력을 숨길 수 없습니다. 대화형 터미널에서 재시도하세요.	No se puede ocultar la entrada. Repita el comando en una terminal interactiva.
fix	处理好 %s 后把同一条命令再跑一遍	Resolve the issue in %s and retry	%s を修正して再試行してください	%s 파일을 수정하고 재시도하세요	Corrija el problema en %s y repita el comando
invalid_config	失败：配置格式无效，请检查原文件	Failed. Check the original configuration file for formatting errors	失敗。設定ファイルの形式を確認してください	실패. 원본 설정 파일의 형식을 확인하세요	Error. Revise el formato del archivo original
unsafe	失败：无法安全读写，请检查目录和权限	Failed. Check directory permissions for safe access	失敗。ディレクトリとアクセス権を確認してください	실패. 디렉터리와 접근 권한을 확인하세요	Error. Revise la carpeta y los permisos de acceso
no_backend	未检测到本地 Claude Code 或 Codex 命令	No local Claude Code or Codex command found	Claude Code または Codex が見つかりません	로컬 Claude Code 또는 Codex 명령이 없습니다	No se encontró Claude Code ni Codex en este equipo
only	仅完成用户级配置，尚未验证连接。Claude 桌面怎么生效见结尾。	User settings saved. Connection not yet verified. See the final instructions for Claude Desktop.	ユーザー設定を保存しました。接続は未確認です。末尾の Claude デスクトップの手順をご覧ください。	사용자 설정만 저장했습니다. 연결은 아직 확인되지 않았습니다. 마지막 Claude 데스크톱 안내를 확인하세요.	Ajustes guardados. Conexión sin verificar. Consulte las instrucciones finales para Claude Desktop.
others	仅完成用户级配置，尚未验证连接。Claude 桌面怎么生效见结尾；其他客户端请重启客户端或重开会话，等待客户端握手。	User settings saved. Connection not yet verified. See the final instructions for Claude Desktop. Restart other tools or sessions to connect.	ユーザー設定を保存しました。接続は未確認です。Claude デスクトップは末尾の手順を参照し、他のツールやセッションは再起動してください。	사용자 설정만 저장했습니다. 연결은 아직 확인되지 않았습니다. Claude 데스크톱은 마지막 안내를 확인하고 다른 도구나 세션은 다시 시작하세요.	Ajustes guardados. Conexión sin verificar. Consulte las instrucciones finales para Claude Desktop. Reinicie las demás herramientas o sesiones.
unverified	仅完成用户级配置，尚未验证连接。请重启客户端或重开会话，等待客户端握手。	User settings saved. Connection not yet verified. Restart your tools or start new sessions to connect.	ユーザー設定を保存しました。接続は未確認です。ツールを再起動するか新しいセッションを開始してください。	사용자 설정만 저장했습니다. 연결은 아직 확인되지 않았습니다. 도구나 세션을 다시 시작하세요.	Ajustes de usuario guardados. Conexión sin verificar. Reinicie las herramientas o abra sesiones nuevas para conectar.
paste_desktop	Claude 桌面：将以下规则粘贴到设置 → 个人偏好。	Claude Desktop: paste the rules below into Settings → Personal preferences.	Claude デスクトップ：以下を設定 → 個人設定に貼り付けてください。	Claude 데스크톱: 다음 규칙을 설정 → 개인 설정에 붙여넣으세요.	Claude Desktop: pegue las reglas en Configuración → Preferencias personales.
paste_cursor	Cursor：将以下规则粘贴到设置 → Rules → User Rules。	Cursor: paste the rules below into Settings → Rules → User Rules.	Cursor：以下を設定 → Rules → User Rules に貼り付けてください。	Cursor: 다음 규칙을 설정 → Rules → User Rules에 붙여넣으세요.	Cursor: pegue las reglas en Configuración → Rules → User Rules.
unchanged	已配置（无需更改）	Already configured	設定済み（変更なし）	이미 설정됨(변경 없음)	Ya configurado
failed	失败：	Failed: 	失敗：	실패: 	Error:
no_node	未检测到 %s，自动安装 Node.js 没有成功	Missing %s. Automatic Node.js installation failed	%s がなく、Node.js の自動インストールに失敗しました	%s 없음. Node.js 자동 설치 실패	Falta %s. Falló la instalación automática de Node.js
node_reason	Node.js 没装上：	Could not install Node.js: 	Node.js をインストールできません：	Node.js 설치 실패: 	No se pudo instalar Node.js:
bad_format	%s 的格式不对	Invalid format in %s	%s の形式が無効です	%s 형식 오류	Formato no válido en %s
repair	先修好或挪走这个文件，再把同一条命令跑一遍	Fix or move this file and retry	ファイルを修正または移動して再試行してください	파일을 수정하거나 이동하고 재시도하세요	Corrija o mueva el archivo y repita el comando
access	无法安全读写 %s	Cannot safely read or write %s	安全に読み書きできません：%s	안전하게 읽거나 쓸 수 없음: %s	No se puede leer o escribir de forma segura en %s
permissions	检查这个目录的权限后再把同一条命令跑一遍	Check directory permissions and retry	ディレクトリの権限を確認して再試行してください	디렉터리 권한을 확인하고 재시도하세요	Revise los permisos de la carpeta y repita el comando
bad_orca	Orca：没有接上——没找到本机的 Claude Code 或 Codex 命令。先装好其中一个，再把同一条命令跑一遍	Orca setup failed. Install Claude Code or Codex and retry.	Orca の設定に失敗しました。Claude Code または Codex をインストールして再試行してください。	Orca 설정 실패. Claude Code 또는 Codex를 설치하고 재시도하세요.	Error al configurar Orca. Instale Claude Code o Codex y repita el comando.
orca_partial	Orca：没有接上——%s 没配好。见上面对应的行	Orca setup failed. See the errors for %s above.	Orca の設定に失敗しました。上記の %s のエラーをご確認ください。	Orca 설정 실패. 위의 %s 오류를 확인하세요.	Error al configurar Orca. Consulte los errores de %s.
not_ready	%s：没有接上——%s。%s	%s setup failed. %s. %s	%s の設定に失敗しました。%s。%s	%s 설정 실패. %s. %s	Error al configurar %s. %s. %s
failure_count	有 %s 项没有接上，见上	Tools that could not be configured: %s. See above.	設定できなかったツールは %s 件です。上記をご確認ください。	설정하지 못한 도구 수: %s. 위 내용을 확인하세요.	Herramientas sin configurar: %s. Consulte los mensajes anteriores.
ready	已接好	Configured	設定済み	설정 완료	Configurado
retry_fix	处理好后把同一条命令再跑一遍	Resolve the issue and retry	修正して再試行してください	문제를 해결한 후 재시도하세요	Solucione el problema y repita el comando
summary	%s：%s%s。%s	%s: %s%s. %s	%s：%s%s。%s	%s: %s%s. %s	%s: %s%s. %s
restart_done	%s：%s%s，已帮你重启。新开一个对话即可	%s: %s%s. Restarted. Start a new chat.	%s：%s%s。再起動しました。新しいチャットを開始してください。	%s: %s%s. 다시 시작했습니다. 새 대화를 여세요.	%s: %s%s. Se ha reiniciado. Abra un chat nuevo.
open_now	%s：%s%s。现在打开 Claude，新开一个对话	%s: %s%s. Open Claude and start a new chat.	%s：%s%s。Claude を開き、新しいチャットを開始してください。	%s: %s%s. Claude를 열고 새 대화를 시작하세요.	%s: %s%s. Abra Claude e inicie un chat nuevo.
start_claude_desktop	请完全退出后重新打开，再新开一个对话	Quit and reopen Claude, then start a new chat.	完全に終了して開き直し、新しいチャットを開始してください。	완전히 종료하고 다시 열어 새 대화를 시작하세요.	Salga de Claude, vuelva a abrirlo e inicie un chat nuevo.
start_codex	请重新打开 Codex	Restart Codex.	Codex を再起動してください。	Codex를 다시 시작하세요.	Reinicie Codex.
start_claude_code	请新开一个 Claude Code 会话	Start a new Claude Code session.	新しい Claude Code セッションを開始してください。	새 Claude Code 세션을 시작하세요.	Inicie una nueva sesión de Claude Code.
start_cursor	请完全退出后重新打开 Cursor	Quit and reopen Cursor.	Cursor を完全に終了して開き直してください。	Cursor를 완전히 종료하고 다시 여세요.	Salga de Cursor y vuelva a abrirlo.
start_gemini	请新开一个 gemini 会话	Start a new Gemini session.	新しい Gemini セッションを開始してください。	새 Gemini 세션을 시작하세요.	Inicie una nueva sesión de Gemini.
skip	跳过 %s：Node.js 没装上：%s	Skipping %s. Node.js setup failed. %s	%s をスキップします。Node.js のインストールに失敗しました。%s	%s 건너뜀. Node.js 설치 실패. %s	Se omite %s. Falló la instalación de Node.js. %s
receipt	做了什么、结果在哪、没做成的部分和原因	work done, result location, unfinished work and reasons	作業内容、結果の場所、未完了の項目と理由	작업 내용, 결과 위치, 미완료 항목과 이유	trabajo realizado, ubicación del resultado, tareas pendientes y motivos
elsewhere	%s 里已有一个同名但指向别处的配置（%s），没有改动它。要用新的，先在 %s 里删掉这一段再跑一遍	%s already has an entry named %s pointing elsewhere. It was left unchanged. To replace it, remove that entry from %s and retry	%s に別の接続先を指す同名の設定（%s）があり、変更していません。置き換えるには %s から該当項目を削除して再試行してください	%s에 다른 주소를 사용하는 같은 이름(%s)의 설정이 있어 변경하지 않았습니다. 교체하려면 %s에서 해당 항목을 제거하고 재시도하세요	%s ya tiene una entrada llamada %s que apunta a otro sitio. Se dejó intacta. Para sustituirla, elimine esa entrada de %s y repita el comando
language	请选择语言 zh、en、ja、ko 或 es	Choose zh, en, ja, ko or es.	zh、en、ja、ko、es から選択してください。	zh, en, ja, ko, es 중에서 선택하세요.	Elija zh, en, ja, ko o es.
codex_desktop	Codex 桌面	Codex Desktop	Codex デスクトップ	Codex 데스크톱	Codex Desktop
ar_label	命令行 ar.py	ar.py CLI	ar.py コマンドライン	ar.py 명령줄	Línea de comandos de ar.py
CONNECT_MESSAGES
  VERIFY_LINE="$m_verify"
  ROAN_COMMAND_TEXT="$m_title
$m_command
$m_task
$m_report"
  if [ -n "$CONNECT_LANG" ]; then
    FALLBACK_RULE_TEXT="$m_rule_default
$m_rule_local
$m_rule_policy
$m_rule_follow"
  fi
}

main "$@"
