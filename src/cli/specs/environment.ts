import type { CommandSpec } from '../discovery/command-spec'
import { CLI_GLOBAL_FLAGS as GLOBAL_FLAGS } from '../../shared/cli/cli-argument-boundary'
import { LOCAL_COMMAND_FLAGS } from '../arguments/args'

export const ENVIRONMENT_COMMAND_SPECS: CommandSpec[] = [
  {
    path: ['host', 'name'],
    summary: 'Show or set the name this ROAN IDE runtime reports to connected clients',
    usage: 'roan host name [--name <name>] [--json]',
    allowedFlags: [...GLOBAL_FLAGS, 'name'],
    notes: [
      'With --name, updates the answering runtime over its authenticated connection. Use an empty value to return to the detected computer name.',
      'Without --name, prints the name and platform the answering runtime reports.'
    ],
    examples: ['roan host name', 'roan host name --name build-server']
  },
  {
    path: ['host', 'list'],
    summary: 'List every machine this ROAN IDE host can target, and how to name each one',
    usage: 'roan host list [--include-wsl] [--json]',
    allowedFlags: [...LOCAL_COMMAND_FLAGS, 'include-wsl'],
    booleanFlags: ['include-wsl'],
    notes: [
      'Answers "what can I target and what do I pass" in one place: this machine, the SSH targets registered on it, and the ROAN IDE servers paired with it.',
      'The three kinds are reached differently. A paired ROAN IDE server is a connection, selected with --environment <name>. An SSH target is a machine the connected ROAN IDE host reaches, selected with --host ssh:<id>. Passing one where the other belongs is the most common way to get an empty or missing-host answer.',
      'Commands that take --host also accept any name this list prints, such as --host "this machine" or --host <ssh-target-name> (except `roan host rm`, which takes only the ssh:<target-id> form). A name two hosts share is refused with the exact flag for each.',
      'SSH rows include the detected remote platform after that target has connected (linux, darwin, or win32); disconnected or older targets report platform unknown.',
      'SSH rows also include whether the target is currently connected and its lifecycle status when known.',
      'Use --include-wsl to contact paired desktops for their WSL hosts and selectors. This leaves stopped distros asleep.',
      'Paired-server rows come from the pairing store and report platform unknown; ask one server directly with `roan host name --environment <name>`.',
      "SSH targets are read from this machine's own ROAN IDE runtime, so this lists that machine's targets and not another server's. Run `roan host list` on the other machine to see the targets registered there.",
      '--environment and --pairing-code are rejected rather than ignored: paired servers come from this machine\u2019s pairing store, so a routed answer would describe two machines at once.',
      'To see which of these hosts a project is set up on, run `roan project setups --environment local` for this machine and `roan project setups --environment <id>` for each paired server.'
    ],
    examples: ['roan host list', 'roan host list --json', 'roan host list --include-wsl']
  },
  {
    path: ['host', 'rm'],
    destructive: true,
    summary: 'Remove one saved SSH target from this ROAN IDE host',
    usage: 'roan host rm --host ssh:<target-id> [--json]',
    allowedFlags: [...LOCAL_COMMAND_FLAGS, 'host'],
    notes: [
      'Removes the target the same way Settings does: its connection closes, and the passive ~/.ssh/config import does not add the alias back. Restore removed hosts in Settings brings it back.',
      'Takes only the --host ssh:<target-id> form that `roan host list` prints. This machine and paired ROAN IDE servers are refused; remove a paired server with `roan environment rm`.',
      '--environment and --pairing-code are rejected rather than ignored: SSH targets are removed from this machine\u2019s own ROAN IDE runtime.'
    ],
    examples: [
      'roan host rm --host ssh:ssh-1783599077486-fyasux',
      'roan host rm --host ssh:ssh-1783599077486-fyasux --json'
    ]
  },
  {
    path: ['environment', 'add'],
    summary: 'Save a remote ROAN IDE runtime environment from a pairing code',
    usage: 'roan environment add --name <name> --pairing-code <code> [--json]',
    allowedFlags: [...LOCAL_COMMAND_FLAGS, 'pairing-code', 'name'],
    examples: ['roan environment add --name work-laptop --pairing-code roan://pair?code=...']
  },
  {
    path: ['environment', 'list'],
    summary: 'List saved ROAN IDE runtime environments',
    usage: 'roan environment list [--json]',
    allowedFlags: [...LOCAL_COMMAND_FLAGS],
    notes: [
      'Answers from this machine\u2019s pairing store. --environment and --pairing-code are rejected rather than ignored, because there is no other host that could answer.'
    ]
  },
  {
    path: ['environment', 'show'],
    summary: 'Show one saved ROAN IDE runtime environment',
    usage: 'roan environment show --environment <selector> [--json]',
    allowedFlags: [...LOCAL_COMMAND_FLAGS, 'environment']
  },
  {
    path: ['environment', 'rm'],
    destructive: true,
    summary: 'Remove one saved ROAN IDE runtime environment',
    usage: 'roan environment rm --environment <selector> [--json]',
    allowedFlags: [...LOCAL_COMMAND_FLAGS, 'environment']
  }
]
