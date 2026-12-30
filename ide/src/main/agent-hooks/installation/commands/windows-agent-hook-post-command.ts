import type { AgentHookSource } from '../../../../shared/agent-hook-listener/transport/agent-hook-relay'

/** Extra form lines precede payload@- and must end with ` ^`. */
export function buildWindowsAgentHookPostCommand(
  source: AgentHookSource | { delayedExpansion: AgentHookSource; stdinFile?: string },
  extraFormLines: readonly string[] = []
): string {
  const delayed = typeof source === 'object'
  const delimiter = delayed ? '!' : '%'
  const sourceName = delayed ? source.delayedExpansion : source
  const stdinPrefix = delayed && source.stdinFile ? `<"${source.stdinFile}" ` : ''
  const env = (name: string): string => `${delimiter}${name}${delimiter}`
  const invoke = (authArg: string): string =>
    [
      `  ${stdinPrefix}"${env('SystemRoot')}\\System32\\curl.exe" -sS -X POST "http://127.0.0.1:${env('ROAN_AGENT_HOOK_PORT')}/hook/${sourceName}" ^`,
      '    --connect-timeout 0.5 --max-time 1.5 ^',
      '    --noproxy "127.0.0.1" ^',
      '    -H "Content-Type: application/x-www-form-urlencoded" ^',
      `    ${authArg} ^`,
      `    --data-urlencode "paneKey=${env('ROAN_PANE_KEY')}" ^`,
      `    --data-urlencode "tabId=${env('ROAN_TAB_ID')}" ^`,
      `    --data-urlencode "launchToken=${env('ROAN_AGENT_LAUNCH_TOKEN')}" ^`,
      `    --data-urlencode "worktreeId=${env('ROAN_WORKTREE_ID')}" ^`,
      `    --data-urlencode "env=${env('ROAN_AGENT_HOOK_ENV')}" ^`,
      `    --data-urlencode "version=${env('ROAN_AGENT_HOOK_VERSION')}" ^`,
      ...extraFormLines.map((line) => `  ${line}`),
      '    --data-urlencode "payload@-" >nul 2>nul'
    ].join('\r\n')
  // Avoid PowerShell startup; qualify curl to prevent repo-local payload interception.
  return [
    'set "ROAN_HOOK_CURL_CFG="',
    `if defined ROAN_AGENT_HOOK_CURL_CONFIG if exist "${env('ROAN_AGENT_HOOK_CURL_CONFIG')}" set "ROAN_HOOK_CURL_CFG=${env('ROAN_AGENT_HOOK_CURL_CONFIG')}"`,
    'if defined ROAN_HOOK_CURL_CFG (',
    invoke(`-K "${env('ROAN_HOOK_CURL_CFG')}"`),
    ') else (',
    invoke(`-H "X-ROAN IDE-Agent-Hook-Token: ${env('ROAN_AGENT_HOOK_TOKEN')}"`),
    ')'
  ].join('\r\n')
}

// curl.exe avoids PowerShell startup and code-page corruption of UTF-8 payloads.
export function buildWindowsAgentHookCurlPostCommand(source: AgentHookSource): string {
  const invoke = (authArg: string): string =>
    [
      '  "%SystemRoot%\\System32\\curl.exe" -sS -X POST',
      `"http://127.0.0.1:%ROAN_AGENT_HOOK_PORT%/hook/${source}"`,
      '--connect-timeout 0.5 --max-time 1.5 --noproxy "127.0.0.1"',
      '-H "Content-Type: application/x-www-form-urlencoded"',
      authArg,
      '--data-urlencode "paneKey=%ROAN_PANE_KEY%"',
      '--data-urlencode "tabId=%ROAN_TAB_ID%"',
      '--data-urlencode "launchToken=%ROAN_AGENT_LAUNCH_TOKEN%"',
      '--data-urlencode "worktreeId=%ROAN_WORKTREE_ID%"',
      '--data-urlencode "env=%ROAN_AGENT_HOOK_ENV%"',
      '--data-urlencode "version=%ROAN_AGENT_HOOK_VERSION%"',
      '--data-urlencode "payload@-"',
      '>nul 2>&1'
    ].join(' ')
  return [
    'set "ROAN_HOOK_CURL_CFG="',
    'if defined ROAN_AGENT_HOOK_CURL_CONFIG if exist "%ROAN_AGENT_HOOK_CURL_CONFIG%" set "ROAN_HOOK_CURL_CFG=%ROAN_AGENT_HOOK_CURL_CONFIG%"',
    'if defined ROAN_HOOK_CURL_CFG (',
    invoke('-K "%ROAN_HOOK_CURL_CFG%"'),
    ') else (',
    invoke('-H "X-ROAN IDE-Agent-Hook-Token: %ROAN_AGENT_HOOK_TOKEN%"'),
    ')'
  ].join('\r\n')
}
