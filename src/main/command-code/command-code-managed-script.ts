import { buildPosixFormHookPostCommand } from '../agent-hooks/installation/scripts/hook-post-command'
import { ROAN_AGENT_HOOKS_DISABLED_ENV } from '../../shared/agent-hook-listener/transport/agent-hook-suppression-env'
import { buildPosixScrubSafeEnvRestoreLines } from '../../shared/agent-hook-listener/transport/agent-hook-scrub-safe-env'
import { buildWindowsAgentHookPostCommand } from '../agent-hooks/installation/commands/windows-agent-hook-post-command'
import {
  WINDOWS_HOOK_ENDPOINT_LOAD_COMMAND,
  buildPosixHookPayloadCapture,
  buildPosixHookSpoolLines,
  buildWindowsHookEnvironmentGuardLines
} from '../agent-hooks/installation/scripts/hook-stdin-contract'

export type CommandCodeManagedScriptTarget = 'local' | 'posix'

export function buildCommandCodeManagedScript(
  target: CommandCodeManagedScriptTarget = 'local'
): string {
  if (target === 'local' && process.platform === 'win32') {
    return [
      '@echo off',
      'setlocal DisableDelayedExpansion',
      `if "%${ROAN_AGENT_HOOKS_DISABLED_ENV}%"=="1" exit /b 0`,
      // The pane may still carry a port and token from before ROAN IDE restarted.
      WINDOWS_HOOK_ENDPOINT_LOAD_COMMAND,
      'if "%ROAN_AGENT_HOOK_TOKEN%"=="" if not "%ROAN_AGENT_HOOK_PORT%"=="" call :sourceEndpointByPort',
      ...buildWindowsHookEnvironmentGuardLines(),
      buildWindowsAgentHookPostCommand('command-code'),
      'exit /b 0',
      ':sourceEndpointByPort',
      'if not defined APPDATA exit /b 0',
      // CALL reparses arguments, so pass paths through variables and read the port without a child cmd.
      'set "ROAN_COMMAND_CODE_ENDPOINT_DIR=%APPDATA%\\roan-dev\\agent-hooks"',
      'call :scanEndpointDir',
      // Per-worktree profiles live one level down; FOR /R needs a literal root.
      'if not defined ROAN_AGENT_HOOK_TOKEN if exist "%APPDATA%\\roan-dev-wt" for /d %%D in ("%APPDATA%\\roan-dev-wt\\*") do (',
      '  set "ROAN_COMMAND_CODE_ENDPOINT_DIR=%%~fD\\agent-hooks"',
      '  call :scanEndpointDir',
      ')',
      'set "ROAN_COMMAND_CODE_ENDPOINT_DIR=%APPDATA%\\roan\\agent-hooks"',
      'call :scanEndpointDir',
      'exit /b 0',
      ':scanEndpointDir',
      'if defined ROAN_AGENT_HOOK_TOKEN exit /b 0',
      'if exist "%ROAN_COMMAND_CODE_ENDPOINT_DIR%" for /r "%ROAN_COMMAND_CODE_ENDPOINT_DIR%" %%F in (endpoint.cmd) do if exist "%%~fF" (',
      '  set "ROAN_COMMAND_CODE_ENDPOINT_FILE=%%~fF"',
      // A candidate can be locked or disappear between enumeration and FOR /F.
      '  call :maybeSourceEndpoint 2>nul',
      ')',
      'exit /b 0',
      ':maybeSourceEndpoint',
      'if defined ROAN_AGENT_HOOK_TOKEN exit /b 0',
      'for /f "usebackq tokens=1,* delims==" %%K in ("%ROAN_COMMAND_CODE_ENDPOINT_FILE%") do if "%%K"=="set ROAN_AGENT_HOOK_PORT" if "%%L"=="%ROAN_AGENT_HOOK_PORT%" call "%%ROAN_COMMAND_CODE_ENDPOINT_FILE%%" 2>nul',
      'exit /b 0',
      ''
    ].join('\r\n')
  }

  return [
    '#!/bin/sh',
    // Command Code strips TOKEN-named variables from hook env; pane identity survives.
    ...buildPosixScrubSafeEnvRestoreLines(),
    ...buildPosixHookPayloadCapture(),
    `if [ "\${${ROAN_AGENT_HOOKS_DISABLED_ENV}:-}" = 1 ]; then exit 0; fi`,
    ...buildPosixHookSpoolLines('command-code'),
    '__roan_read_ancestor_var() {',
    '  __roan_name="$1"',
    '  __roan_pid="${PPID:-}"',
    '  while [ -n "$__roan_pid" ] && [ "$__roan_pid" != "0" ] && [ "$__roan_pid" != "1" ]; do',
    '    __roan_env=""',
    '    if [ -r "/proc/$__roan_pid/environ" ]; then',
    '      __roan_env=$(tr "\\000" "\\n" < "/proc/$__roan_pid/environ" 2>/dev/null)',
    '    fi',
    '    if [ -z "$__roan_env" ]; then',
    '      __roan_env=$(ps eww -p "$__roan_pid" -o command= 2>/dev/null | tr " " "\\n")',
    '    fi',
    // A scrubbed hook may recover identity, but must never cross a background launch.
    `    if printf '%s\\n' "$__roan_env" | grep -qx '${ROAN_AGENT_HOOKS_DISABLED_ENV}=1'; then return 1; fi`,
    '    __roan_value=$(printf "%s\\n" "$__roan_env" | sed -n "s/^${__roan_name}=//p" | head -n 1)',
    '    if [ -n "$__roan_value" ]; then',
    '      printf "%s\\n" "$__roan_value"',
    '      return 0',
    '    fi',
    '    __roan_pid=$(ps -o ppid= -p "$__roan_pid" 2>/dev/null | tr -d " ")',
    '  done',
    '  return 1',
    '}',
    '__roan_fill_token_from_ancestor() {',
    '  __roan_value=$(__roan_read_ancestor_var ROAN_AGENT_HOOK_TOKEN) || return 0',
    '  [ -n "$__roan_value" ] && export "ROAN_AGENT_HOOK_TOKEN=$__roan_value"',
    '}',
    '__roan_endpoint_value() {',
    '  __roan_endpoint_name="$1"',
    '  __roan_endpoint_path="$2"',
    '  sed -n "s/^${__roan_endpoint_name}=//p" "$__roan_endpoint_path" 2>/dev/null | head -n 1',
    '}',
    '__roan_fill_from_endpoint_file() {',
    '  __roan_endpoint_path="$1"',
    '  [ -r "$__roan_endpoint_path" ] || return 0',
    '  __roan_endpoint_port=$(__roan_endpoint_value ROAN_AGENT_HOOK_PORT "$__roan_endpoint_path")',
    '  if [ -n "${ROAN_AGENT_HOOK_PORT:-}" ] && [ -n "$__roan_endpoint_port" ] && [ "$__roan_endpoint_port" != "$ROAN_AGENT_HOOK_PORT" ]; then',
    '    if [ "$__roan_endpoint_path" = "${ROAN_AGENT_HOOK_ENDPOINT:-}" ]; then ROAN_AGENT_HOOK_ENDPOINT=; fi',
    '    return 0',
    '  fi',
    '  for __roan_endpoint_name in ROAN_AGENT_HOOK_PORT ROAN_AGENT_HOOK_TOKEN ROAN_AGENT_HOOK_ENV ROAN_AGENT_HOOK_VERSION; do',
    '    eval "__roan_current=\\${$__roan_endpoint_name:-}"',
    '    [ -z "$__roan_current" ] || continue',
    '    __roan_endpoint_value=$(__roan_endpoint_value "$__roan_endpoint_name" "$__roan_endpoint_path")',
    '    [ -n "$__roan_endpoint_value" ] && export "$__roan_endpoint_name=$__roan_endpoint_value"',
    '  done',
    '}',
    'if [ -n "$ROAN_AGENT_HOOK_ENDPOINT" ] && [ -r "$ROAN_AGENT_HOOK_ENDPOINT" ]; then',
    '  __roan_fill_from_endpoint_file "$ROAN_AGENT_HOOK_ENDPOINT"',
    'fi',
    '# Recover stripped token metadata by matching the preserved loopback port.',
    'if [ -z "$ROAN_AGENT_HOOK_TOKEN" ] && [ -n "$ROAN_AGENT_HOOK_PORT" ]; then',
    '  for endpoint in \\',
    '    "$HOME/Library/Application Support/roan-dev/agent-hooks"/*/endpoint.env \\',
    '    "$HOME/Library/Application Support/roan-dev/agent-hooks/endpoint.env" \\',
    '    "${XDG_CONFIG_HOME:-$HOME/.config}/roan-dev/agent-hooks"/*/endpoint.env \\',
    '    "${XDG_CONFIG_HOME:-$HOME/.config}/roan-dev/agent-hooks/endpoint.env" \\',
    '    "$HOME/Library/Application Support/roan-dev-wt"/*/agent-hooks/*/endpoint.env \\',
    '    "${XDG_CONFIG_HOME:-$HOME/.config}/roan-dev-wt"/*/agent-hooks/*/endpoint.env \\',
    '    "$HOME/Library/Application Support/roan/agent-hooks/endpoint.env" \\',
    '    "${XDG_CONFIG_HOME:-$HOME/.config}/roan/agent-hooks/endpoint.env"; do',
    '    [ -r "$endpoint" ] || continue',
    '    endpoint_port=$(sed -n "s/^ROAN_AGENT_HOOK_PORT=//p" "$endpoint" | head -n 1)',
    '    if [ "$endpoint_port" = "$ROAN_AGENT_HOOK_PORT" ]; then',
    '      __roan_fill_from_endpoint_file "$endpoint"',
    '      ROAN_AGENT_HOOK_ENDPOINT="$endpoint"',
    '      break',
    '    fi',
    '  done',
    'fi',
    // Last resort for hosts without an endpoint file: read only the token from the parent TUI.
    'if [ -z "$ROAN_AGENT_HOOK_TOKEN" ] && [ -n "$ROAN_PANE_KEY" ] && [ -n "$ROAN_AGENT_HOOK_PORT" ]; then',
    '  ROAN_AGENT_HOOK_ENDPOINT=',
    '  __roan_fill_token_from_ancestor',
    'fi',
    'if [ -z "$ROAN_AGENT_HOOK_PORT" ] || [ -z "$ROAN_AGENT_HOOK_TOKEN" ] || [ -z "$ROAN_PANE_KEY" ]; then',
    '  spool_hook_event',
    '  exit 0',
    'fi',
    // Bound stalled posts and keep payloads and tokens off curl argv.
    ...buildPosixFormHookPostCommand({
      pathname: '/hook/command-code',
      includeLaunchToken: true,
      dataUrlencodeFields: [
        'paneKey=${ROAN_PANE_KEY}',
        'tabId=${ROAN_TAB_ID}',
        'worktreeId=${ROAN_WORKTREE_ID}',
        'env=${ROAN_AGENT_HOOK_ENV}',
        'version=${ROAN_AGENT_HOOK_VERSION}'
      ],
      suffix: ' >/dev/null 2>&1 || spool_hook_event'
    }),
    'exit 0',
    ''
  ].join('\n')
}
