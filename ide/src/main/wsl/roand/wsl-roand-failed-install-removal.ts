/** A slot this connect uploaded whose candidate then failed its start check is deleted, so the next connect re-uploads it instead of relaunching the same broken bytes. */
import { readRoandActivationRecord } from '../../managed-server/activation/roand-activation-record-store'
import { roandGcPinnedDirNames } from '../../managed-server/activation/roand-activation-record'
import {
  probeRoandSlotReadiness,
  provenLiveDaemonVersion
} from '../../managed-server/lifecycle/roand-managed-version-gc'
import { withRoandActivationLock } from '../../managed-server/activation/roand-activation-lock'
import { removeRemoteInstallVersionDir } from '../../managed-server/install/remote-install-gc'
import {
  ROAND_INSTALL_MODEL,
  remoteInstallDirName
} from '../../managed-server/install/remote-install-model'
import { readRoandGcTransactionPins } from '../../managed-server/activation/roand-gc-transaction-pins'
import {
  roandSlotDir,
  type RoandSlotOptions
} from '../../managed-server/activation/roand-recovery-slot'
import type { RoandDeployResult } from '../../managed-server/install/roand-remote-deploy'
import { isWslRoandSlotInUse } from './wsl-roand-slot-process-probe'

export async function removeFailedFreshWslRoandInstall(
  slot: RoandSlotOptions,
  deployed: RoandDeployResult
): Promise<void> {
  if (
    deployed.outcome !== 'installed-not-activated' ||
    !deployed.startCheckFailed ||
    !deployed.freshlyInstalled
  ) {
    return
  }
  const version = deployed.fullVersion
  try {
    // Under the activation fence, so no activator can preflight or launch this slot meanwhile.
    const outcome = await withRoandActivationLock(
      slot,
      async () => {
        if (!(await mayRemove(slot, version))) {
          return 'pinned'
        }
        const removed = await removeRemoteInstallVersionDir(
          slot.conn,
          ROAND_INSTALL_MODEL,
          roandSlotDir(slot, version),
          slot.host,
          { isDirLive: (dir) => isWslRoandSlotInUse(slot, dir) }
        )
        return removed ? 'removed' : 'in-use'
      },
      () => 'fenced'
    )
    console.warn(
      outcome === 'removed'
        ? `[wsl-roand] Removed roand ${version}, which failed its start check after install.`
        : `[wsl-roand] Kept failed roand ${version} (${outcome}): it may still be in use.`
    )
  } catch (error) {
    // The connect already failed; a cleanup error must not replace its reason.
    console.warn(`[wsl-roand] Could not remove failed roand ${version}:`, error)
  }
}

/** The GC's pins: active, rollback target, the active daemon's build and any journaled slot. */
async function mayRemove(slot: RoandSlotOptions, version: string): Promise<boolean> {
  const dirName = remoteInstallDirName(ROAND_INSTALL_MODEL, version)
  const record = await readRoandActivationRecord(slot)
  // Nothing active serves terminals; a daemon the rejected candidate left here is caught by the process probe.
  const liveDaemonVersion = record.active
    ? provenLiveDaemonVersion(await probeRoandSlotReadiness(slot, record.active))
    : null
  if (liveDaemonVersion === undefined) {
    return false
  }
  if (roandGcPinnedDirNames(record, liveDaemonVersion).includes(dirName)) {
    return false
  }
  const transaction = await readRoandGcTransactionPins(slot, { callerHoldsFence: true })
  return transaction.state === 'pinned' && !transaction.dirNames.includes(dirName)
}
