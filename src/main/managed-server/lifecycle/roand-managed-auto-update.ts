import {
  planManagedRoandAutoUpdate,
  type ManagedRoandAutoUpdateSkip
} from './roand-managed-update-decision'
import { RoandCrashLoopError } from './roand-managed-crash-loop'
import { materializeRoandArtifact } from '../../roand/artifact-slots/roand-artifact-materializer'
import {
  RoandArtifactsUnavailableError,
  RoandHostUnsupportedError
} from '../../roand/diagnostics/roand-host-unavailable'
import { findIncompleteManagedRoandMigration } from './roand-managed-migration-status'
import { ROAND_ACTIVATION_FENCE_BUSY_CODE } from '../activation/roand-activation-fence-hold'
import { resolveLinkedRoandContext } from './roand-managed-runtime-context'
import { runManagedRoandUpdate } from './roand-runtime-maintenance'
import { withManagedRoandLifecycle } from './roand-managed-lifecycle'
import type { RoandUpdateDeferCode } from '../activation/roand-update-plan'
import { readLocalFullVersion } from '../install/remote-versioned-install'

export type ManagedRoandAutoUpdateOutcome =
  | { outcome: 'skipped'; reason: ManagedRoandAutoUpdateSkip }
  | { outcome: 'updated'; activeVersion: string }
  | { outcome: 'deferred'; code: string; reason: string }
  /** Candidate rejection or update failure; consult host state before assuming the incumbent serves. */
  | { outcome: 'failed'; reason: string }

const WAITING_CODES: ReadonlySet<string> = new Set<
  RoandUpdateDeferCode | typeof ROAND_ACTIVATION_FENCE_BUSY_CODE
>([
  ROAND_ACTIVATION_FENCE_BUSY_CODE,
  'roand_update_terminals_running',
  'roand_update_terminal_census_unavailable',
  'roand_update_strands_live_terminals',
  'roand_update_daemon_protocol_unverifiable',
  'roand_update_ends_in_process_terminals',
  'roand_update_chats_running',
  'roand_update_chats_uncounted'
])

/** Temporary deferrals retry on later connects; interrupted activations require recovery. */
export function isWaitingRoandUpdateDeferral(code: string): boolean {
  return WAITING_CODES.has(code)
}

export async function autoUpdateManagedRoandEnvironment(
  userDataPath: string,
  args: {
    environmentId: string
    appVersion: string
    /** Read under the lifecycle lock to observe prior overlapping attempts. */
    failedBefore: () => boolean
    onUpdating: () => void
  }
): Promise<ManagedRoandAutoUpdateOutcome> {
  return await withManagedRoandLifecycle(userDataPath, args.environmentId, async (managed) => {
    // Restarting during migration would race cutover staging.
    if (findIncompleteManagedRoandMigration(userDataPath, managed.environment.id)) {
      return { outcome: 'skipped', reason: 'migrating' }
    }
    const context = await resolveLinkedRoandContext(managed.environment, managed.deployment)
    const candidateVersion = await bundledManagedRoandVersion(context.serverTarget)
    const plan = planManagedRoandAutoUpdate({
      record: context.activationRecord,
      candidateVersion,
      appVersion: args.appVersion,
      failedBefore: args.failedBefore()
    })
    if (plan.action === 'skip') {
      return { outcome: 'skipped', reason: plan.reason }
    }
    args.onUpdating()
    let lockedSkip: ManagedRoandAutoUpdateSkip | null = null
    try {
      const result = await runManagedRoandUpdate(userDataPath, managed, context, {
        // Another desktop may activate or stop a newer build during upload; recheck under the fence.
        admitRecord: (record) => {
          const locked = planManagedRoandAutoUpdate({
            record,
            candidateVersion,
            appVersion: args.appVersion,
            failedBefore: false
          })
          if (locked.action === 'update') {
            return null
          }
          lockedSkip = locked.reason
          return `Auto-update skipped under the host fence: ${locked.reason}.`
        }
      })
      if (lockedSkip) {
        return { outcome: 'skipped', reason: lockedSkip }
      }
      if (result.outcome !== 'deferred') {
        return { outcome: 'updated', activeVersion: result.activeVersion }
      }
      return isWaitingRoandUpdateDeferral(result.code)
        ? { outcome: 'deferred', code: result.code, reason: result.reason }
        : { outcome: 'failed', reason: result.reason }
    } catch (error) {
      // The host already runs this build; the brake's reason shows on its server status instead.
      if (error instanceof RoandCrashLoopError) {
        return { outcome: 'skipped', reason: 'current' }
      }
      return { outcome: 'failed', reason: error instanceof Error ? error.message : String(error) }
    }
  })
}

type RoandTarget = Parameters<typeof materializeRoandArtifact>[0]

// Packaged templates cannot change during this session; avoid repeated hashing.
const bundledVersions = new Map<RoandTarget, Promise<string | null>>()

/** This build's roand version for `target`; null when the build bundles none for it. */
export function bundledManagedRoandVersion(target: RoandTarget): Promise<string | null> {
  let version = bundledVersions.get(target)
  if (!version) {
    version = materializeRoandArtifact(target).then(readLocalFullVersion, (error: unknown) => {
      if (
        error instanceof RoandHostUnsupportedError ||
        error instanceof RoandArtifactsUnavailableError
      ) {
        return null
      }
      throw error
    })
    // A transient local failure must not stick for the session.
    version.catch(() => bundledVersions.delete(target))
    bundledVersions.set(target, version)
  }
  return version
}
