import { AGENT_HOOK_CURL_CONFIG_FILE_NAME } from '../../../../shared/agent-hook-listener/transport/endpoint-publication'

// Older curl needs C numeric parsing; keep the parent script's UTF-8 locale unchanged.
export function posixCurlCommand(curlCommand = 'curl'): string {
  return `LC_ALL= LC_NUMERIC=C ${curlCommand}`
}

// Keep token/launchToken values safe inside curl -K double-quoted strings with zero forks on normal IDs.
// Balanced case patterns `(pat)` are required so macOS /bin/sh (bash 3.2) parses them inside $(...).
export function escapeCurlConfigValueLines(
  targetVar: string,
  sourceExpr: string,
  indent: string
): string[] {
  return [
    `${indent}${targetVar}=${sourceExpr}`,
    `${indent}case "$${targetVar}" in (*[!A-Za-z0-9._:/-]*) ${targetVar}=$(printf '%s' "$${targetVar}" | LC_ALL=C tr '\\r\\n' '  ' | LC_ALL=C sed 's/\\\\/\\\\\\\\/g; s/"/\\\\"/g') ;; esac`
  ]
}

export function resolveEndpointCurlConfigLines(indent: string): string[] {
  return [
    `${indent}roan_hook_token_cfg=`,
    `${indent}case "\${ROAN_AGENT_HOOK_ENDPOINT:-}" in (*/*)`,
    `${indent}  roan_hook_token_cfg_cand="\${ROAN_AGENT_HOOK_ENDPOINT%/*}/${AGENT_HOOK_CURL_CONFIG_FILE_NAME}"`,
    `${indent}  roan_hook_token_cfg_line=`,
    // Verify the sibling file matches the active token (handles rollbacks, mixed versions, and PTY-env fallbacks) with zero forks.
    `${indent}  [ ! -r "$roan_hook_token_cfg_cand" ] || { IFS= read -r roan_hook_token_cfg_line; } 2>/dev/null < "$roan_hook_token_cfg_cand"`,
    `${indent}  [ "$roan_hook_token_cfg_line" != "header = \\"X-ROAN IDE-Agent-Hook-Token: $ROAN_AGENT_HOOK_TOKEN\\"" ] || roan_hook_token_cfg="$roan_hook_token_cfg_cand"`,
    `${indent};; esac`
  ]
}

export function resolveCurlFdLine(indent: string): string {
  return `${indent}roan_curl_fd=/dev/fd/3; [ -d /dev/fd ] || roan_curl_fd=/proc/self/fd/3`
}

export type PosixFormHookPostOptions = {
  pathname: string
  includeLaunchToken?: boolean
  dataUrlencodeFields: readonly string[]
  suffix?: string
  failOnHttpError?: boolean
}

/** Shared POSIX form-urlencoded POST builder that keeps hook/launch tokens off curl's argv. */
export function buildPosixFormHookPostCommand(options: PosixFormHookPostOptions): string[] {
  const curlCommand = posixCurlCommand()
  const url = `"http://127.0.0.1:\${ROAN_AGENT_HOOK_PORT}${options.pathname}"`
  const suffix = options.suffix ?? ''
  const curlLines = (
    cfgFlags: readonly string[],
    lineIndent: string,
    prefix = '',
    tail = ''
  ): string[] => [
    `${lineIndent}${prefix}printf '%s' "$payload" | ${curlCommand} -sS${options.failOnHttpError ? ' --fail' : ''} -X POST ${url} \\`,
    `${lineIndent}  --connect-timeout 0.5 --max-time 1.5 \\`,
    `${lineIndent}  --noproxy "127.0.0.1" \\`,
    ...cfgFlags.map((flag) => `${lineIndent}  ${flag} \\`),
    `${lineIndent}  -H "Content-Type: application/x-www-form-urlencoded" \\`,
    ...options.dataUrlencodeFields.map((field) => `${lineIndent}  --data-urlencode "${field}" \\`),
    `${lineIndent}  --data-urlencode "payload@-"${tail}`
  ]

  if (options.includeLaunchToken) {
    return [
      '{',
      ...resolveEndpointCurlConfigLines('  '),
      '  if [ -n "$roan_hook_token_cfg" ] && [ -z "${ROAN_AGENT_LAUNCH_TOKEN:-}" ]; then',
      ...curlLines(['-K "$roan_hook_token_cfg"', '--data-urlencode "launchToken="'], '    '),
      '  else',
      resolveCurlFdLine('    '),
      ...escapeCurlConfigValueLines('roan_curl_tok', '"$ROAN_AGENT_HOOK_TOKEN"', '    '),
      ...escapeCurlConfigValueLines('roan_curl_launch', '"${ROAN_AGENT_LAUNCH_TOKEN:-}"', '    '),
      ...curlLines(
        ['-K "$roan_curl_fd"'],
        '    ',
        `printf 'header = "X-ROAN IDE-Agent-Hook-Token: %s"\\ndata-urlencode = "launchToken=%s"\\n' "$roan_curl_tok" "$roan_curl_launch" | { `,
        '; } 3<&0'
      ),
      '  fi',
      `}${suffix}`
    ]
  }

  return [
    '{',
    ...resolveEndpointCurlConfigLines('  '),
    '  if [ -n "$roan_hook_token_cfg" ]; then',
    ...curlLines(['-K "$roan_hook_token_cfg"'], '    '),
    '  else',
    resolveCurlFdLine('    '),
    ...escapeCurlConfigValueLines('roan_curl_tok', '"$ROAN_AGENT_HOOK_TOKEN"', '    '),
    ...curlLines(
      ['-K "$roan_curl_fd"'],
      '    ',
      `printf 'header = "X-ROAN IDE-Agent-Hook-Token: %s"\\n' "$roan_curl_tok" | { `,
      '; } 3<&0'
    ),
    '  fi',
    `}${suffix}`
  ]
}
