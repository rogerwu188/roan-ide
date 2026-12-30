import type { Repo } from '../../repository/repo-types'
import { quoteStartupArg } from '../../agent-launch/startup/tui-agent-startup-shell'
import { ROAN_CLI_SHELL_LAUNCHER } from '../../cli/roan-cli-display-command'

export function projectGroupSetupExample(
  repos: readonly Pick<Repo, 'id' | 'displayName'>[],
  platform: NodeJS.Platform
): string {
  const windows = platform === 'win32'
  const comment = windows ? 'REM' : '#'
  const shell = windows ? 'cmd' : 'posix'
  const command = windows ? 'roan' : ROAN_CLI_SHELL_LAUNCHER
  const workspaceName = windows ? '"%ROAN_WORKSPACE_NAME%"' : '"$ROAN_WORKSPACE_NAME"'
  return [
    `${comment} Repo IDs are local to this machine; review them before sharing this script.`,
    ...repos.flatMap((repo) => [
      `${comment} ${repo.displayName.replace(windows ? /[^\p{L}\p{N} ._/-]/gu : /[\r\n]/g, ' ')}`,
      `${command} worktree create --repo ${quoteStartupArg(`id:${repo.id}`, shell)} --name ${workspaceName} --json`
    ])
  ].join('\n')
}
