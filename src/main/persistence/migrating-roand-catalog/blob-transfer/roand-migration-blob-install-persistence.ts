import { ROAND_MIGRATION_BLOB_KIND_CONTRACTS } from '../../../../shared/roand-migration/roand-migration-blob-transfer'
import type { RoandMigrationManifest } from '../../../../shared/roand-migration/roand-migration-manifest'
import type { PersistedState } from '../../../../shared/roan-profiles/persisted-state-types'
import { parsePaneKey } from '../../../../shared/workspace-layout/stable-pane-id'
import { getDaemonHistoryDir } from '../../../daemon/launch/daemon-launch-paths'
import { getHistoryRoot } from '../../../pty/history/terminal-history-paths'
import type { StoreRuntimeState } from '../../loading-store/store-runtime-state'
import {
  findRoandMigrationImportReceipt,
  isRoandMigrationCommitDurable
} from '../catalog-commit/roand-catalog-receipt-ledger'
import {
  installRoandMigrationReceivedBlobs,
  installRoandMigrationReceivedTerminalHistory,
  type RoandMigrationBlobInstall
} from './roand-migration-blob-installers'
import { listRoandMigrationReceivedBlobNames } from './roand-migration-blob-staging'
import {
  roandMigrationStagingKey,
  type RoandMigrationRequestIdentity
} from './roand-migration-staged-file'

type RoandMigrationBlobInstallRuntime = Pick<
  StoreRuntimeState,
  | 'state'
  | 'roandMigrationBlobRoot'
  | 'roandTerminalRestoreHints'
  | 'paneShellPath'
  | 'deferredShellHistoryWorktreeIds'
  | 'writeGeneration'
  | 'lastDurableWriteGeneration'
  | 'roandMigrationCommitWriteGenerations'
>

type ClockOptions = { now?: () => Date }
type InstallOptions = ClockOptions & {
  /** Defer history installation while shells run in its worktree. */
  worktreeHasLiveShells?: (worktreeId: string) => boolean
}

const roandMigrationBlobInstallContext = Symbol('RoandMigrationBlobInstallPersistence')
type RoandMigrationBlobInstallContext = {
  runtime: RoandMigrationBlobInstallRuntime
  /** One terminal-history install at a time, so two never race on a blob; it never rejects. */
  terminalHistoryInstalls: Promise<void>
  /** Migrations queued but not started: a repeated trigger (state polls) adds no second install. */
  queuedTerminalHistory: Set<string>
}

export class RoandMigrationBlobInstallPersistence {
  readonly [roandMigrationBlobInstallContext]: RoandMigrationBlobInstallContext

  constructor(runtime: RoandMigrationBlobInstallRuntime) {
    this[roandMigrationBlobInstallContext] = {
      runtime,
      terminalHistoryInstalls: Promise.resolve(),
      queuedTerminalHistory: new Set()
    }
  }

  /** Settles once every terminal-history install queued so far has finished or failed. */
  whenRoandMigrationTerminalHistoryInstalled(): Promise<void> {
    return this[roandMigrationBlobInstallContext].terminalHistoryInstalls
  }

  /** Wait for durable commit or a restart could lose both the catalog and its consumed blobs. */
  installRoandMigrationReceivedBlobs(
    manifest: RoandMigrationManifest,
    options: InstallOptions = {}
  ): void {
    const receipt = findRoandMigrationImportReceipt(
      this[roandMigrationBlobInstallContext].runtime.state,
      manifest
    )
    if (receipt?.manifestSha256 !== manifest.manifestSha256) {
      return
    }
    installCommitted(this[roandMigrationBlobInstallContext], manifest, options)
  }

  /** Recover interrupted installs; disk-loaded receipts already prove durability. */
  installPendingRoandMigrationReceivedBlobs(options: InstallOptions = {}): void {
    const context = this[roandMigrationBlobInstallContext]
    const { runtime } = context
    for (const receipt of [
      ...(runtime.state.roandMigrationImportReceipts ?? []),
      ...(runtime.state.roandMigrationEvictedReceipts ?? [])
    ]) {
      try {
        installCommitted(context, receipt, options)
      } catch (error) {
        console.error(
          `[roand-migration] installing received blobs for ${receipt.migrationId} failed:`,
          error
        )
      }
    }
  }

  /** Only the runtime installs pending shell history. */
  hasPendingRoandMigrationShellHistory(): boolean {
    const { runtime } = this[roandMigrationBlobInstallContext]
    return [
      ...(runtime.state.roandMigrationImportReceipts ?? []),
      ...(runtime.state.roandMigrationEvictedReceipts ?? [])
    ].some((receipt) =>
      listRoandMigrationReceivedBlobNames(
        runtime.roandMigrationBlobRoot,
        receipt,
        'shell-history'
      ).some((key) => ROAND_MIGRATION_BLOB_KIND_CONTRACTS['shell-history'].key.test(key))
    )
  }

  installDeferredRoandMigrationShellHistory(
    worktreeId: string,
    options: InstallOptions = {}
  ): void {
    const { runtime } = this[roandMigrationBlobInstallContext]
    if (runtime.deferredShellHistoryWorktreeIds.has(worktreeId)) {
      this.installPendingRoandMigrationReceivedBlobs(options)
    }
  }

  /** Read without consuming. */
  peekRoandMigrationTerminalRestoreHint(
    paneKey: string,
    worktreeId: string,
    options: ClockOptions = {}
  ): string | null {
    return this[roandMigrationBlobInstallContext].runtime.roandTerminalRestoreHints.peek(
      paneKey,
      worktreeId,
      clock(options)
    )
  }

  /** Consume after spawn, even if it used a different cwd. */
  consumeRoandMigrationTerminalRestoreHint(paneKey: string, options: ClockOptions = {}): void {
    this[roandMigrationBlobInstallContext].runtime.roandTerminalRestoreHints.consume(
      paneKey,
      clock(options)
    )
  }
}

function installCommitted(
  context: RoandMigrationBlobInstallContext,
  migration: RoandMigrationRequestIdentity,
  options: InstallOptions
): void {
  if (!isRoandMigrationCommitDurable(context.runtime, migration)) {
    return
  }
  const install = blobInstall(context.runtime, migration, options)
  queueTerminalHistoryInstall(context, install)
  installRoandMigrationReceivedBlobs(install)
}

function queueTerminalHistoryInstall(
  context: RoandMigrationBlobInstallContext,
  install: RoandMigrationBlobInstall
): void {
  const key = roandMigrationStagingKey(install.migration)
  if (context.queuedTerminalHistory.has(key)) {
    return
  }
  context.queuedTerminalHistory.add(key)
  context.terminalHistoryInstalls = context.terminalHistoryInstalls.then(async () => {
    context.queuedTerminalHistory.delete(key)
    try {
      await installRoandMigrationReceivedTerminalHistory(install)
    } catch (error) {
      console.error(
        `[roand-migration] installing terminal history for ${install.migration.migrationId} failed:`,
        error
      )
    }
  })
}

function blobInstall(
  runtime: RoandMigrationBlobInstallRuntime,
  migration: RoandMigrationRequestIdentity,
  options: InstallOptions
): RoandMigrationBlobInstall {
  return {
    migration,
    root: runtime.roandMigrationBlobRoot,
    terminalRestoreHints: runtime.roandTerminalRestoreHints,
    shellHistoryRoot: getHistoryRoot(),
    terminalHistoryRoot: getDaemonHistoryDir(),
    paneShellPath: () => runtime.paneShellPath(runtime.state.settings?.terminalDefaultShell),
    worktreeHasLiveShells: options.worktreeHasLiveShells,
    deferredShellHistoryWorktreeIds: runtime.deferredShellHistoryWorktreeIds,
    paneWorktreeId: (paneKey) => findPaneWorktreeId(runtime.state, paneKey),
    workspacePath: (worktreeId) => findWorkspacePath(runtime.state, worktreeId),
    now: clock(options)
  }
}

function clock(options: ClockOptions): number {
  return (options.now ?? (() => new Date()))().getTime()
}

// A git worktree id carries its path; a folder workspace's is on its record.
function findWorkspacePath(state: PersistedState, worktreeId: string): string | null {
  const separator = worktreeId.indexOf('::')
  if (separator > 0) {
    return worktreeId.slice(separator + 2) || null
  }
  return state.folderWorkspaces.find((folder) => folder.id === worktreeId)?.folderPath ?? null
}

// The commit merged the moved session in with its worktree ids unchanged.
function findPaneWorktreeId(state: PersistedState, paneKey: string): string | null {
  const tabId = parsePaneKey(paneKey)?.tabId
  if (!tabId) {
    return null
  }
  const sessions = [state.workspaceSession, ...Object.values(state.workspaceSessionsByHostId ?? {})]
  for (const session of sessions) {
    for (const [worktreeId, tabs] of Object.entries(session?.tabsByWorktree ?? {})) {
      if (tabs.some((tab) => tab.id === tabId)) {
        return worktreeId
      }
    }
  }
  return null
}
