import type { CommandSpec } from '../discovery/command-spec'
import { LOCAL_COMMAND_FLAGS } from '../arguments/args'

export const AGENT_HOOK_COMMAND_SPECS: CommandSpec[] = [
  {
    path: ['agent', 'hooks', 'prepare-codex'],
    summary: "Prepare a WSL pane's ROAN IDE-managed Codex home before a shell launch",
    usage: 'roan agent hooks prepare-codex',
    allowedFlags: [...LOCAL_COMMAND_FLAGS]
  },
  {
    path: ['agent', 'hooks', 'status'],
    summary: 'Show whether ROAN IDE-managed agent status hooks are enabled',
    usage: 'roan agent hooks status [--json]',
    allowedFlags: [...LOCAL_COMMAND_FLAGS],
    examples: ['roan agent hooks status', 'roan agent hooks status --json']
  },
  {
    path: ['agent', 'hooks', 'off'],
    summary: 'Disable ROAN IDE-managed agent status hooks and remove local hook entries',
    usage: 'roan agent hooks off [--json]',
    allowedFlags: [...LOCAL_COMMAND_FLAGS],
    examples: ['roan agent hooks off']
  },
  {
    path: ['agent', 'hooks', 'on'],
    summary: 'Enable ROAN IDE-managed agent status hooks',
    usage: 'roan agent hooks on [--json]',
    allowedFlags: [...LOCAL_COMMAND_FLAGS],
    examples: ['roan agent hooks on']
  }
]
