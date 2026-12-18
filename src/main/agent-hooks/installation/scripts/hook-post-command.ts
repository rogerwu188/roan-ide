import type { AgentHookSource } from '../../../../shared/agent-hook-listener/transport/agent-hook-relay'
import { ROAN_HOOK_RAW_JSON_TRANSPORT } from '../../../../shared/agent-hook-listener/configuration/agent-hook-types'
import { AGENT_HOOK_METADATA_CACHE_DIR } from '../../../../shared/agent-hook-listener/transport/agent-hook-spool'
import {
  escapeCurlConfigValueLines,
  posixCurlCommand,
  resolveCurlFdLine,
  resolveEndpointCurlConfigLines
} from './posix-hook-curl-config'

export {
  buildPosixFormHookPostCommand,
  posixCurlCommand,
  type PosixFormHookPostOptions
} from './posix-hook-curl-config'

const PACK_HOOK_METADATA = `printf '%s\\037%s\\037%s\\037%s\\037%s\\037%s' "$ROAN_PANE_KEY" "$ROAN_TAB_ID" "$ROAN_AGENT_LAUNCH_TOKEN" "$ROAN_WORKTREE_ID" "$ROAN_AGENT_HOOK_ENV" "$ROAN_AGENT_HOOK_VERSION" | base64 | tr -d '\\n'`

/** Defines the pane's file in the endpoint's metadata cache: `roan_hook_cache_file` names it,
 *  `roan_hook_cache_read` reads its two lines (packed header, agent process) and `roan_hook_cache_write`
 *  replaces it; and `roan_hook_pack_metadata`, which reuses the packed header and sibling `.curl` config
 *  while every input matches. */
export function buildPosixHookMetadataCacheLines(): string[] {
  return [
    'roan_hook_cache_file() {',
    '  roan_hook_cache_path=',
    // A stale variable must not create state for an absent ROAN IDE installation.
    '  [ -r "${ROAN_AGENT_HOOK_ENDPOINT:-}" ] || return 1',
    '  roan_hook_cache_id=$ROAN_PANE_KEY',
    // Name it like the spool file, which may sit on a Windows drive under WSL.
    '  while :; do case "$roan_hook_cache_id" in *[/:]*) roan_hook_cache_id="${roan_hook_cache_id%%[/:]*}_${roan_hook_cache_id#*[/:]}" ;; *) break ;; esac; done',
    `  roan_hook_cache_path="\${ROAN_AGENT_HOOK_ENDPOINT%/*}/${AGENT_HOOK_METADATA_CACHE_DIR}/pane-$roan_hook_cache_id"`,
    '}',
    // Older scripts read only the first line, and rewrite the file without the second.
    'roan_hook_cache_read() {',
    '  roan_hook_cache_line= roan_hook_cache_agent=',
    '  [ -r "$roan_hook_cache_path" ] || return 0',
    '  { IFS= read -r roan_hook_cache_line; IFS= read -r roan_hook_cache_agent; } 2>/dev/null < "$roan_hook_cache_path"',
    '}',
    'roan_hook_cache_write() {',
    '  [ -d "${1%/*}" ] || mkdir -m 700 "${1%/*}" 2>/dev/null || return 0',
    '  umask 077',
    // Rename so a concurrent event never reads half a line; a failed write must not leave the old lines.
    // `true`, not `:`: a failed redirect on a special builtin exits a POSIX shell.
    `  printf '%s\\n' "$2" \${3:+"$3"} 2>/dev/null > "$1.$$" && mv -f "$1.$$" "$1" 2>/dev/null || { true 2>/dev/null > "$1"; [ ! -e "$1.$$" ] || rm -f "$1.$$" 2>/dev/null; }`,
    '}',
    'roan_hook_meta_curl_write() {',
    '  [ -d "${1%/*}" ] || mkdir -m 700 "${1%/*}" 2>/dev/null || return 1',
    '  umask 077',
    // Keep packed metadata (which embeds launchToken) in an owner-only curl config off argv.
    `  printf 'header = "X-ROAN IDE-Agent-Hook-Meta: %s"\\n' "$2" 2>/dev/null > "$1.curl.$$" && mv -f "$1.curl.$$" "$1.curl" 2>/dev/null || { rm -f "$1.curl" "$1.curl.$$" 2>/dev/null; return 1; }`,
    '}',
    'roan_hook_pack_metadata() {',
    // Length prefixes keep different inputs from forming the same key.
    '  roan_hook_meta_key="${#ROAN_PANE_KEY}:$ROAN_PANE_KEY ${#ROAN_TAB_ID}:$ROAN_TAB_ID ${#ROAN_AGENT_LAUNCH_TOKEN}:$ROAN_AGENT_LAUNCH_TOKEN ${#ROAN_WORKTREE_ID}:$ROAN_WORKTREE_ID ${#ROAN_AGENT_HOOK_ENV}:$ROAN_AGENT_HOOK_ENV ${#ROAN_AGENT_HOOK_VERSION}:$ROAN_AGENT_HOOK_VERSION"',
    '  roan_hook_meta_file= roan_hook_meta_curl= roan_hook_cache_agent=',
    '  if roan_hook_cache_file; then',
    '    roan_hook_meta_file=$roan_hook_cache_path',
    '    roan_hook_cache_read',
    '    roan_hook_metadata=${roan_hook_cache_line%% *}',
    '    if [ -n "$roan_hook_metadata" ] && [ "${roan_hook_cache_line#* }" = "$roan_hook_meta_key" ]; then',
    '      roan_hook_meta_curl_line=',
    '      [ ! -r "$roan_hook_meta_file.curl" ] || { IFS= read -r roan_hook_meta_curl_line; } 2>/dev/null < "$roan_hook_meta_file.curl"',
    '      if [ "$roan_hook_meta_curl_line" = "header = \\"X-ROAN IDE-Agent-Hook-Meta: $roan_hook_metadata\\"" ] || roan_hook_meta_curl_write "$roan_hook_meta_file" "$roan_hook_metadata"; then',
    '        roan_hook_meta_curl="$roan_hook_meta_file.curl"',
    '      fi',
    '      return 0',
    '    fi',
    '  fi',
    `  roan_hook_metadata=$(${PACK_HOOK_METADATA}) && [ -n "$roan_hook_metadata" ] || return 1`,
    '  if [ -n "$roan_hook_meta_file" ]; then',
    // Write .curl before the cache key so a concurrent hit on the new key never observes an older .curl.
    '    if roan_hook_meta_curl_write "$roan_hook_meta_file" "$roan_hook_metadata"; then',
    '      roan_hook_meta_curl="$roan_hook_meta_file.curl"',
    '    fi',
    '    roan_hook_cache_write "$roan_hook_meta_file" "$roan_hook_metadata $roan_hook_meta_key" "$roan_hook_cache_agent"',
    '  fi',
    '  return 0',
    '}'
  ]
}

type PosixAgentHookPostOptions = {
  curlCommand?: string
  indent?: string
  decisionHeaderVar?: string
  /** Take the header from `buildPosixHookMetadataCacheLines` instead of packing it every event. */
  cachedMetadata?: boolean
  /** Convert -K config paths via wslpath when curlCommand may resolve to Windows curl.exe under WSL. */
  windowsCurlFallback?: boolean
}

export function buildPosixAgentHookPostCommand(
  source: AgentHookSource,
  options: PosixAgentHookPostOptions = {}
): string[] {
  const rawCurlCommand = options.curlCommand ?? 'curl'
  const curlCommand = posixCurlCommand(rawCurlCommand)
  const indent = options.indent ?? '  '
  // Only Claude's and Codex's scripts capture this; the host checks the attachment before trusting it.
  const tmux = source === 'claude' || source === 'codex'
  // Names the decision format the script prints; absent, ROAN IDE never waits on plugins.
  const decisionLine = options.decisionHeaderVar
    ? `-H "X-ROAN IDE-Hook-Decision: \${${options.decisionHeaderVar}:-}" \\`
    : null
  const url = `"http://127.0.0.1:\${ROAN_AGENT_HOOK_PORT}/hook/${source}"`
  const packMetadata = options.cachedMetadata
    ? ['  roan_hook_pack_metadata && {']
    : [`  roan_hook_metadata=$(${PACK_HOOK_METADATA}) &&`, '  [ -n "$roan_hook_metadata" ] && {']

  const rawJsonInvoke = (
    cfgFlags: readonly string[],
    lineIndent: string,
    prefix = '',
    suffix = ''
  ): string[] => [
    `${lineIndent}${prefix}printf '%s' "$payload" | ${curlCommand} -sS -X POST ${url} \\`,
    `${lineIndent}${indent}--connect-timeout "\${connect_timeout:-0.5}" --max-time "\${max_time:-1.5}" \\`,
    `${lineIndent}${indent}--noproxy "127.0.0.1" \\`,
    ...cfgFlags.map((flag) => `${lineIndent}${indent}${flag} \\`),
    `${lineIndent}${indent}-H "Content-Type: application/json" \\`,
    `${lineIndent}${indent}-H "X-ROAN IDE-Agent-Hook-Meta-Encoding: base64" \\`,
    `${lineIndent}${indent}-H "X-ROAN IDE-Agent-Process: \${roan_agent_process:-}" \\`,
    ...(tmux ? [`${lineIndent}${indent}-H "X-ROAN IDE-Tmux-Pane: \${roan_tmux_pane:-}" \\`] : []),
    ...(decisionLine ? [`${lineIndent}${indent}${decisionLine}`] : []),
    `${lineIndent}${indent}--data-binary @-${suffix}`
  ]

  const formInvoke = (
    cfgFlags: readonly string[],
    lineIndent: string,
    prefix = '',
    suffix = ''
  ): string[] => [
    `${lineIndent}${prefix}printf '%s' "$payload" | ${curlCommand} -sS -X POST ${url} \\`,
    `${lineIndent}${indent}--connect-timeout "\${connect_timeout:-0.5}" --max-time "\${max_time:-1.5}" \\`,
    `${lineIndent}${indent}--noproxy "127.0.0.1" \\`,
    ...cfgFlags.map((flag) => `${lineIndent}${indent}${flag} \\`),
    `${lineIndent}${indent}-H "Content-Type: application/x-www-form-urlencoded" \\`,
    ...(decisionLine ? [`${lineIndent}${indent}${decisionLine}`] : []),
    `${lineIndent}${indent}--data-urlencode "paneKey=\${ROAN_PANE_KEY}" \\`,
    `${lineIndent}${indent}--data-urlencode "tabId=\${ROAN_TAB_ID}" \\`,
    `${lineIndent}${indent}--data-urlencode "worktreeId=\${ROAN_WORKTREE_ID}" \\`,
    `${lineIndent}${indent}--data-urlencode "env=\${ROAN_AGENT_HOOK_ENV}" \\`,
    `${lineIndent}${indent}--data-urlencode "version=\${ROAN_AGENT_HOOK_VERSION}" \\`,
    `${lineIndent}${indent}--data-urlencode "agentProcess=\${roan_agent_process:-}" \\`,
    ...(tmux ? [`${lineIndent}${indent}--data-urlencode "tmuxPane=\${roan_tmux_pane:-}" \\`] : []),
    `${lineIndent}${indent}--data-urlencode "payload@-"${suffix}`
  ]

  const rawJsonWindowsBranch = options.windowsCurlFallback
    ? [
        `    case ${rawCurlCommand} in`,
        '      (*.exe)',
        '        roan_win_tok_cfg= roan_win_meta_cfg= roan_win_tmp_cfg=',
        '        [ -z "$roan_hook_token_cfg" ] || roan_win_tok_cfg=$(wslpath -w "$roan_hook_token_cfg" 2>/dev/null || true)',
        '        [ -z "${roan_hook_meta_curl:-}" ] || [ ! -r "$roan_hook_meta_curl" ] || roan_win_meta_cfg=$(wslpath -w "$roan_hook_meta_curl" 2>/dev/null || true)',
        '        if [ -n "$roan_win_tok_cfg" ] && [ -n "$roan_win_meta_cfg" ]; then',
        ...rawJsonInvoke(['-K "$roan_win_tok_cfg"', '-K "$roan_win_meta_cfg"'], '          '),
        '        else',
        ...escapeCurlConfigValueLines('roan_curl_tok', '"$ROAN_AGENT_HOOK_TOKEN"', '          '),
        '          umask 077',
        '          roan_win_tmp_cfg=$(mktemp "${TMPDIR:-/tmp}/.roan-hook-curl.XXXXXX" 2>/dev/null) &&',
        `          printf 'header = "X-ROAN IDE-Agent-Hook-Token: %s"\\nheader = "X-ROAN IDE-Agent-Hook-Meta: %s"\\n' "$roan_curl_tok" "$roan_hook_metadata" > "$roan_win_tmp_cfg" 2>/dev/null &&`,
        '          roan_win_tmp_path=$(wslpath -w "$roan_win_tmp_cfg" 2>/dev/null) &&',
        ...rawJsonInvoke(['-K "$roan_win_tmp_path"'], '          '),
        '          roan_win_rc=$?',
        '          [ -z "$roan_win_tmp_cfg" ] || rm -f "$roan_win_tmp_cfg" 2>/dev/null || :',
        '          (exit "$roan_win_rc")',
        '        fi',
        '        ;;',
        '      (*)'
      ]
    : []

  const rawJsonPosixIndent = options.windowsCurlFallback ? '        ' : '    '
  const rawJsonPosixBody = options.cachedMetadata
    ? [
        `${rawJsonPosixIndent}if [ -n "$roan_hook_token_cfg" ] && [ -n "\${roan_hook_meta_curl:-}" ] && [ -r "$roan_hook_meta_curl" ]; then`,
        ...rawJsonInvoke(
          ['-K "$roan_hook_token_cfg"', '-K "$roan_hook_meta_curl"'],
          `${rawJsonPosixIndent}  `
        ),
        `${rawJsonPosixIndent}else`,
        resolveCurlFdLine(`${rawJsonPosixIndent}  `),
        ...escapeCurlConfigValueLines(
          'roan_curl_tok',
          '"$ROAN_AGENT_HOOK_TOKEN"',
          `${rawJsonPosixIndent}  `
        ),
        ...rawJsonInvoke(
          ['-K "$roan_curl_fd"'],
          `${rawJsonPosixIndent}  `,
          `printf 'header = "X-ROAN IDE-Agent-Hook-Token: %s"\\nheader = "X-ROAN IDE-Agent-Hook-Meta: %s"\\n' "$roan_curl_tok" "$roan_hook_metadata" | { `,
          '; } 3<&0'
        ),
        `${rawJsonPosixIndent}fi`
      ]
    : [
        resolveCurlFdLine(rawJsonPosixIndent),
        ...escapeCurlConfigValueLines(
          'roan_curl_tok',
          '"$ROAN_AGENT_HOOK_TOKEN"',
          rawJsonPosixIndent
        ),
        ...rawJsonInvoke(
          ['-K "$roan_curl_fd"'],
          rawJsonPosixIndent,
          `printf 'header = "X-ROAN IDE-Agent-Hook-Token: %s"\\nheader = "X-ROAN IDE-Agent-Hook-Meta: %s"\\n' "$roan_curl_tok" "$roan_hook_metadata" | { `,
          '; } 3<&0'
        )
      ]

  const formWindowsBranch = options.windowsCurlFallback
    ? [
        `  case ${rawCurlCommand} in`,
        '    (*.exe)',
        ...escapeCurlConfigValueLines('roan_curl_tok', '"$ROAN_AGENT_HOOK_TOKEN"', '      '),
        ...escapeCurlConfigValueLines(
          'roan_curl_launch',
          '"${ROAN_AGENT_LAUNCH_TOKEN:-}"',
          '      '
        ),
        '      umask 077',
        '      roan_win_tmp_cfg=$(mktemp "${TMPDIR:-/tmp}/.roan-hook-curl.XXXXXX" 2>/dev/null) &&',
        `      printf 'header = "X-ROAN IDE-Agent-Hook-Token: %s"\\ndata-urlencode = "launchToken=%s"\\n' "$roan_curl_tok" "$roan_curl_launch" > "$roan_win_tmp_cfg" 2>/dev/null &&`,
        '      roan_win_tmp_path=$(wslpath -w "$roan_win_tmp_cfg" 2>/dev/null) &&',
        ...formInvoke(['-K "$roan_win_tmp_path"'], '      '),
        '      roan_win_rc=$?',
        '      [ -z "$roan_win_tmp_cfg" ] || rm -f "$roan_win_tmp_cfg" 2>/dev/null || :',
        '      (exit "$roan_win_rc")',
        '      ;;',
        '    (*)'
      ]
    : []

  const formPosixIndent = options.windowsCurlFallback ? '      ' : '  '
  const formPosixBody = [
    resolveCurlFdLine(formPosixIndent),
    ...escapeCurlConfigValueLines('roan_curl_tok', '"$ROAN_AGENT_HOOK_TOKEN"', formPosixIndent),
    ...escapeCurlConfigValueLines(
      'roan_curl_launch',
      '"${ROAN_AGENT_LAUNCH_TOKEN:-}"',
      formPosixIndent
    ),
    ...formInvoke(
      ['-K "$roan_curl_fd"'],
      formPosixIndent,
      `printf 'header = "X-ROAN IDE-Agent-Hook-Token: %s"\\ndata-urlencode = "launchToken=%s"\\n' "$roan_curl_tok" "$roan_curl_launch" | { `,
      '; } 3<&0'
    )
  ]

  return [
    `if [ "\${ROAN_AGENT_HOOK_TRANSPORT:-}" = "${ROAN_HOOK_RAW_JSON_TRANSPORT}" ] && command -v base64 >/dev/null 2>&1 && command -v tr >/dev/null 2>&1; then`,
    ...packMetadata,
    ...(options.cachedMetadata || options.windowsCurlFallback
      ? resolveEndpointCurlConfigLines('    ')
      : []),
    ...rawJsonWindowsBranch,
    ...rawJsonPosixBody,
    ...(options.windowsCurlFallback ? ['        ;;', '    esac'] : []),
    '  }',
    'else',
    ...formWindowsBranch,
    ...formPosixBody,
    ...(options.windowsCurlFallback ? ['      ;;', '  esac'] : []),
    'fi'
  ]
}
