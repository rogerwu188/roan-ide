/** How this copy of ROAN IDE was installed; decides the last step the user takes to delete the app. */
export type RoanUninstallInstallKind =
  | 'mac-app'
  | 'mac-homebrew'
  | 'windows-installer'
  | 'linux-appimage'
  | 'linux-package'
  | 'unknown'

/** One part of the cleanup, run in this order. */
export type RoanUninstallStep =
  | 'agent-hooks'
  | 'cli-command'
  | 'background-service'
  | 'hook-scripts'
  | 'ssh-hosts'
  | 'terminal-daemon'

export const ROAN_UNINSTALL_STEPS: readonly RoanUninstallStep[] = [
  'agent-hooks',
  'cli-command',
  'background-service',
  'hook-scripts',
  'ssh-hosts',
  // Last, so no other step depends on it; it ends the user's open terminals.
  'terminal-daemon'
]

/**
 * `kept-shared`: another ROAN IDE build still uses it, so it stays.
 * `needs-user`: ROAN IDE can't do it from here (an offline SSH host); the entry names what to run.
 */
export type RoanUninstallEntryState = 'present' | 'removed' | 'kept-shared' | 'needs-user' | 'error'

/** A file ROAN IDE changes; `roanData` is set when it sits in ROAN IDE's own data folder. */
export type RoanUninstallPath = {
  /** The full path, with the home folder shown as `~`. */
  path: string
  /** `relative` is the part after the account home or the data folder. */
  roanData: { kind: 'codex-account' | 'app-data'; relative: string } | null
}

export type RoanUninstallAgentEntry = {
  agent: string
  /** Every file ROAN IDE changes or deletes for this agent. */
  paths: RoanUninstallPath[]
  state: RoanUninstallEntryState
  /** One short line, e.g. "Permission denied". */
  detail: string | null
}

export type RoanUninstallHostEntry = {
  hostId: string
  label: string
  connected: boolean
  state: RoanUninstallEntryState
  detail: string | null
}

export type RoanUninstallSimpleEntry = {
  /** What the row shows on the right: a path, a command name, or a service label. */
  location: string
  state: RoanUninstallEntryState
  detail: string | null
  /** Internal, not rendered: the directory the background service units were found in when planned. */
  unitDirectory?: string
}

/** What would change, and after a step runs, what did. Steps with nothing to do are null or empty. */
export type RoanUninstallPlan = {
  installKind: RoanUninstallInstallKind
  agents: RoanUninstallAgentEntry[]
  cliCommand: (RoanUninstallSimpleEntry & { commandName: string }) | null
  backgroundService: RoanUninstallSimpleEntry | null
  hookScripts: RoanUninstallSimpleEntry | null
  hosts: RoanUninstallHostEntry[]
  /** This machine's terminal daemon, present only while one is running; stopping it ends open terminals. */
  terminalDaemon: RoanUninstallSimpleEntry | null
  /** Set when another ROAN IDE build (stable, RC or dev) still uses the shared hooks. */
  otherRoanBuildName: string | null
  /** The app bundle, AppImage or install folder to reveal, when there is one. */
  appPath: string | null
  /** The command that deletes the app when the OS needs one (Homebrew, apt, dnf). */
  removeAppCommand: string | null
}

export type RoanUninstallRunStepArgs = {
  step: RoanUninstallStep
  /** Retry only these agents or hosts. */
  only?: string[]
}

export type RoanUninstallFinishAction = 'quit' | 'reveal-app' | 'open-windows-uninstaller'
