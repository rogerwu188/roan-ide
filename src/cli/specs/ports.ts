import type { CommandSpec } from '../discovery/command-spec'
import { CLI_GLOBAL_FLAGS as GLOBAL_FLAGS } from '../../shared/cli/cli-argument-boundary'

export const PORTS_COMMAND_SPECS: CommandSpec[] = [
  {
    path: ['ports'],
    summary: 'List the listening ports ROAN IDE detected for a workspace',
    usage: 'roan ports [--worktree <selector>] [--all] [--json]',
    allowedFlags: [...GLOBAL_FLAGS, 'worktree', 'all'],
    notes: [
      'Defaults to the ROAN IDE workspace that contains the current directory.',
      'Scans the host the workspace runs on and lists the ports ROAN IDE tied to it, by process working directory (match=cwd) or command line (match=command).',
      '--all lists every listener found on that host, including other workspaces and processes ROAN IDE could not tie to one. A native folder workspace needs --all, because ROAN IDE does not tie ports to folders.',
      'url is the address the dev server printed in an ROAN IDE terminal; it is missing when ROAN IDE did not see one.'
    ],
    examples: [
      'roan ports',
      'roan ports --worktree branch:feature/login --json',
      'roan ports --all',
      "roan ports --json | jq -r '.result.ports[0].advertisedUrl'"
    ]
  }
]
