/** Registered destinations must abort/prove empty, then unregister before fence release so later starts cannot reclaim the host. Never-registered destinations held nothing. */
import { removeManagedRoandEnvironment } from '../../../../shared/remote-runtime/host-store/runtime-environment-managed-roand-store'
import { listEnvironments } from '../../../../shared/remote-runtime/host-store/runtime-environment-store'
import type { KnownRuntimeEnvironment } from '../../../../shared/remote-runtime/host-catalog/runtime-environments'
import { closeRoandManagedTunnel } from '../../lifecycle/roand-managed-tunnel'
import {
  abortRoandMigrationCutover,
  type RoandMigrationAbortResult,
  type RoandMigrationCutoverContext,
  type RoandMigrationDestinationCatalog
} from './roand-migration-cutover-coordinator'
import { findRoandMigrationSourceCutoverForTarget } from '../../../persistence/migrating-roand-catalog/cutover-journals/roand-migration-cutover-journal'
import {
  releaseRoandMigrationFence,
  releaseUndeployedMigrationFence
} from '../../../ssh/migration-source/roand-migration-source-fence'

export async function abandonRoandConversion(args: {
  userDataPath: string
  store: RoandMigrationCutoverContext['store']
  claims: RoandMigrationCutoverContext['claims']
  targetId: string
  destinationFor: (environment: KnownRuntimeEnvironment) => RoandMigrationDestinationCatalog
}): Promise<RoandMigrationAbortResult | 'none'> {
  const cutover = findRoandMigrationSourceCutoverForTarget(args.userDataPath, args.targetId)
  // Committed delta chains resolve only through the delta flow.
  if (!cutover || cutover.supersedesMigrationId) {
    return 'none'
  }
  const isRegistered = async (id: string): Promise<boolean> =>
    (await listEnvironments(args.userDataPath)).some((entry) => entry.id === id)
  const environment = (await listEnvironments(args.userDataPath)).find(
    (entry) => entry.id === cutover.destinationEnvironmentId
  )
  if (!environment) {
    await releaseUndeployedMigrationFence({ ...args, isDestinationRegistered: isRegistered })
    return 'none'
  }
  const context = { ...args, destination: args.destinationFor(environment) }
  return abortRoandMigrationCutover(context, cutover.migrationId, async (aborted) => {
    await closeRoandManagedTunnel(environment.id).catch(() => undefined)
    await removeManagedRoandEnvironment(args.userDataPath, environment.id)
    await releaseRoandMigrationFence(context, aborted)
  })
}
