/** Release conversion setups stranded before staging by refused SSH forwarding. Stop any activated slot, unregister, then use undeployed-fence release; source rows remain intact for retry. */
import { listEnvironments } from '../../../../shared/remote-runtime/host-store/runtime-environment-store'
import { removeManagedRoandEnvironment } from '../../../../shared/remote-runtime/host-store/runtime-environment-managed-roand-store'
import { findRoandMigrationSourceCutoverForTarget } from '../../../persistence/migrating-roand-catalog/cutover-journals/roand-migration-cutover-journal'
import { releaseUndeployedMigrationFence } from '../../../ssh/migration-source/roand-migration-source-fence'
import { closeRoandManagedTunnel } from '../../lifecycle/roand-managed-tunnel'
import type { SshTargetRoandClaims } from '../../../ssh/targets/ssh-target-roand-claims'
import { withRoandActivationLock } from '../../activation/roand-activation-lock'
import { withDeactivatedVersionCommitted } from '../../activation/roand-activation-record'
import {
  readRoandActivationRecord,
  writeRoandActivationRecord
} from '../../activation/roand-activation-record-store'
import { managedRoandSlot } from '../../lifecycle/roand-managed-runtime-context'
import { resolveRoandRemoteContext } from '../../install/roand-remote-context'
import { roandStopFreedTheHost } from '../../install/roand-remote-process-control'
import { roandSlotDir, stopRoandSlot } from '../../activation/roand-recovery-slot'

import {
  getSshConnectionManager,
  getSshTargetRegistryStore
} from '../../../ssh/targets/ssh-target-registry'
import { errorMessage } from '../../../../shared/errors/error-message'

export async function releaseUnreachableRoandSetup(args: {
  userDataPath: string
  claims: SshTargetRoandClaims
  targetId: string
  signal?: AbortSignal
}): Promise<void> {
  const cutover = findRoandMigrationSourceCutoverForTarget(args.userDataPath, args.targetId)
  // Staged/committed destinations require their own evidence before release.
  if (cutover?.phase !== 'source-fenced') {
    return
  }
  const environmentId = cutover.destinationEnvironmentId
  await closeRoandManagedTunnel(environmentId).catch(() => undefined)
  await stopStrandedRoand(args.targetId, args.signal).catch((error: unknown) => {
    console.warn(`[roand] Could not stop the unreachable setup's server: ${errorMessage(error)}`)
  })
  const isRegistered = async (id: string): Promise<boolean> =>
    (await listEnvironments(args.userDataPath)).some((entry) => entry.id === id)
  // Unregister first so an interrupted release leaves a recoverable undeployed fence.
  if (await isRegistered(environmentId)) {
    await removeManagedRoandEnvironment(args.userDataPath, environmentId)
  }
  await releaseUndeployedMigrationFence({
    userDataPath: args.userDataPath,
    claims: args.claims,
    targetId: args.targetId,
    isDestinationRegistered: isRegistered,
    signal: args.signal
  })
}

/** Clear active only after proven slot exit; daemon terminals may outlive it. */
async function stopStrandedRoand(targetId: string, signal?: AbortSignal): Promise<void> {
  const target = getSshTargetRegistryStore()?.getTarget(targetId)
  const connectionManager = getSshConnectionManager()
  if (!target || !connectionManager) {
    return
  }
  const context = await resolveRoandRemoteContext(
    target,
    await connectionManager.connect(target),
    signal
  )
  if (!context.activationRecord.active) {
    return
  }
  // Port is irrelevant because this recovery never launches a slot.
  const slot = managedRoandSlot(context, 0, signal)
  await withRoandActivationLock(
    slot,
    async () => {
      const record = await readRoandActivationRecord(slot)
      if (!record.active) {
        return
      }
      const stopped = await stopRoandSlot(slot, roandSlotDir(slot, record.active), false)
      if (roandStopFreedTheHost(stopped)) {
        await writeRoandActivationRecord(slot, withDeactivatedVersionCommitted(record))
      }
    },
    () => undefined
  )
}
