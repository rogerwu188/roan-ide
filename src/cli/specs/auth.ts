import type { CommandSpec } from '../discovery/command-spec'
import { CLI_GLOBAL_FLAGS as GLOBAL_FLAGS } from '../../shared/cli/cli-argument-boundary'

// Separate from `roan account` (agent accounts): this is the host's own ROAN IDE account.
export const AUTH_COMMAND_SPECS: CommandSpec[] = [
  {
    path: ['auth', 'login'],
    summary: "Sign this host's ROAN IDE in to your ROAN IDE account",
    usage: 'roan auth login [--org <id|name>] [--switch] [--json]',
    allowedFlags: [...GLOBAL_FLAGS, 'org', 'switch'],
    notes: [
      'Prints a link to open in any browser, and a code. Sign in there, check the page shows the same code, and approve; nothing is pasted back.',
      'The running ROAN IDE on this host keeps the sign-in; this command never writes it. Start ROAN IDE on this host first.',
      '--switch replaces an account that is already signed in. --org picks the organization when you belong to more than one.'
    ],
    examples: ['roan auth login', 'roan auth login --org Acme', 'roan auth login --switch']
  },
  {
    path: ['auth', 'status'],
    summary: "Show which ROAN IDE account this host's ROAN IDE is signed in to",
    usage: 'roan auth status [--json]',
    allowedFlags: [...GLOBAL_FLAGS],
    notes: ['Exits 0 when signed in and 1 otherwise.'],
    examples: ['roan auth status']
  },
  {
    path: ['auth', 'logout'],
    summary: "Sign this host's ROAN IDE out of its ROAN IDE account",
    usage: 'roan auth logout [--json]',
    allowedFlags: [...GLOBAL_FLAGS],
    examples: ['roan auth logout']
  }
]
