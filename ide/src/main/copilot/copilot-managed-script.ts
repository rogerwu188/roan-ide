import { buildPosixFormHookPostCommand } from '../agent-hooks/installation/scripts/hook-post-command'
import { buildWindowsAgentHookPostCommand } from '../agent-hooks/installation/commands/windows-agent-hook-post-command'
import { getSharedManagedScriptPath } from '../agent-hooks/installation/scripts/managed-hook-script-path'
import {
  WINDOWS_HOOK_ENDPOINT_LOAD_COMMAND,
  buildPosixHookPayloadCapture,
  buildPosixHookSpoolLines,
  buildWindowsHookEnvironmentGuardLines
} from '../agent-hooks/installation/scripts/hook-stdin-contract'

export function getManagedScriptFileName(): string {
  return process.platform === 'win32' ? 'copilot-hook.cmd' : 'copilot-hook.sh'
}

export function getManagedScriptPath(): string {
  return getSharedManagedScriptPath(getManagedScriptFileName())
}

export function getManagedScript(target: 'local' | 'posix' = 'local'): string {
  if (target === 'local' && process.platform === 'win32') {
    return [
      '@echo off',
      'setlocal DisableDelayedExpansion',
      // Why: Copilot consumes stdout for some hooks, so answer before any guard can exit.
      'echo {}',
      // Why: the direct registration passes the event as %1; the encoded fallback sets the env var.
      'if not "%~1"=="" set "ROAN_COPILOT_HOOK_EVENT=%~1"',
      // Why: refresh endpoint coordinates for PTYs surviving an ROAN IDE restart.
      WINDOWS_HOOK_ENDPOINT_LOAD_COMMAND,
      ...buildWindowsHookEnvironmentGuardLines(),
      buildWindowsAgentHookPostCommand('copilot', [
        '  --data-urlencode "hookEventName=%ROAN_COPILOT_HOOK_EVENT%" ^'
      ]),
      'exit /b 0',
      ''
    ].join('\r\n')
  }

  return [
    '#!/bin/sh',
    "printf '{}\\n'",
    ...buildPosixHookPayloadCapture(),
    ...buildPosixHookSpoolLines('copilot'),
    // Answer Copilot before endpoint refresh, stdin parsing or posting can fail.
    'if [ -n "$ROAN_AGENT_HOOK_ENDPOINT" ] && [ -r "$ROAN_AGENT_HOOK_ENDPOINT" ]; then',
    '  . "$ROAN_AGENT_HOOK_ENDPOINT" 2>/dev/null || :',
    'fi',
    'if [ -z "$ROAN_AGENT_HOOK_PORT" ] || [ -z "$ROAN_AGENT_HOOK_TOKEN" ] || [ -z "$ROAN_PANE_KEY" ]; then',
    '  spool_hook_event',
    '  exit 0',
    'fi',
    // Keep large tool payloads and tokens off curl's command line.
    ...buildPosixFormHookPostCommand({
      pathname: '/hook/copilot',
      includeLaunchToken: true,
      dataUrlencodeFields: [
        'paneKey=${ROAN_PANE_KEY}',
        'tabId=${ROAN_TAB_ID}',
        'worktreeId=${ROAN_WORKTREE_ID}',
        'hookEventName=${ROAN_COPILOT_HOOK_EVENT}',
        'env=${ROAN_AGENT_HOOK_ENV}',
        'version=${ROAN_AGENT_HOOK_VERSION}'
      ],
      suffix: ' >/dev/null 2>&1 || spool_hook_event'
    }),
    'exit 0',
    ''
  ].join('\n')
}
