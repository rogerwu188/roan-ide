import {
  compareAppVersions,
  isValidAppVersion
} from '../../../shared/app-lifecycle/identity/app-version'
import type { RoandManagedPastLiveTerminals } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import type { RoandActivationRecord } from '../activation/roand-activation-record'
import type { RoandUpdateForce } from '../activation/roand-update-plan'
import {
  refuseRoandHostDowngrade,
  type RoandHostVersionRefusal
} from '../activation/roand-host-version-admission'

export type ManagedRoandAutoUpdateSkip =
  | 'current'
  | 'no-template'
  | 'rolled-back'
  | 'failed-before'
  | 'migrating'
  | RoandHostVersionRefusal

/** Connect honors all skips; Update retries local failures/rollbacks; Force also lifts version skips. */
export type RoandUpdateIntent = 'connect' | 'update' | 'force'

export type ManagedRoandAutoUpdatePlan =
  | { action: 'update' }
  | { action: 'skip'; reason: ManagedRoandAutoUpdateSkip }

export function planManagedRoandAutoUpdate(input: {
  record: RoandActivationRecord
  candidateVersion: string | null
  appVersion: string
  failedBefore: boolean
}): ManagedRoandAutoUpdatePlan {
  const { record, candidateVersion } = input
  if (!candidateVersion) {
    return { action: 'skip', reason: 'no-template' }
  }
  if (record.active === candidateVersion) {
    return { action: 'skip', reason: 'current' }
  }
  if (record.rolledBackFrom === candidateVersion) {
    return { action: 'skip', reason: 'rolled-back' }
  }
  const refusal = refuseRoandHostDowngrade(record, candidateVersion, input.appVersion)
  if (refusal) {
    return { action: 'skip', reason: refusal }
  }
  // A stopped host has no serving fallback; retry even after a prior failed attempt.
  if (record.active === null && record.previous !== null) {
    return { action: 'update' }
  }
  return input.failedBefore ? { action: 'skip', reason: 'failed-before' } : { action: 'update' }
}

export function planRoandUpdateForIntent(
  intent: RoandUpdateIntent,
  input: Parameters<typeof planManagedRoandAutoUpdate>[0]
): ManagedRoandAutoUpdatePlan {
  if (intent === 'force') {
    return { action: 'update' }
  }
  if (intent === 'connect') {
    return planManagedRoandAutoUpdate(input)
  }
  const { rolledBackFrom: _retried, ...record } = input.record
  return planManagedRoandAutoUpdate({ ...input, record, failedBefore: false })
}

/** Full force over an uncounted census ends terminals roand runs itself, so it needs a confirmation, never a bare force. */
export function managedRoandUpdateForce(input: {
  force?: boolean
  pastLiveTerminals?: RoandManagedPastLiveTerminals
  /** The caller confirmed terminals roand runs itself end, as CLI `--force --yes` does. */
  endInProcessTerminals?: boolean
}): RoandUpdateForce | undefined {
  if (input.pastLiveTerminals) {
    return input.pastLiveTerminals.uncounted ? true : 'live-terminals'
  }
  if (!input.force) {
    return input.force
  }
  return input.endInProcessTerminals === true ? true : 'live-terminals'
}

export function admitRoandRecordForIntent(
  intent: RoandUpdateIntent,
  appVersion: string
): (record: RoandActivationRecord, candidateVersion: string) => string | null {
  return (record, candidateVersion) =>
    roandUpdateSkipRefusal(
      planRoandUpdateForIntent(intent, {
        record,
        candidateVersion,
        appVersion,
        failedBefore: false
      }),
      record,
      candidateVersion,
      appVersion
    )
}

export function roandUpdateSkipRefusal(
  plan: ManagedRoandAutoUpdatePlan,
  record: RoandActivationRecord,
  candidateVersion: string,
  appVersion: string
): string | null {
  if (plan.action !== 'skip' || plan.reason === 'current') {
    return null
  }
  return plan.reason === 'rolled-back'
    ? `This host's server rolled back from ${candidateVersion}, so a connect does not activate ` +
        'it again; choose Update or Force to retry it.'
    : `ROAN IDE ${record.activeAppVersion} last ran this host's server, newer than this ` +
        `ROAN IDE (${appVersion}). Update ROAN IDE to start it.`
}

/** Content hashes cannot order updates: compare ROAN IDE versions, or for legacy hosts offer only this desktop's previously deferred build. */
export function availableManagedRoandUpdate(input: {
  record: RoandActivationRecord
  candidateVersion: string | null
  appVersion: string
  /** The build this desktop's last Update or connect deferred on this host. */
  deferredCandidateVersion: string | null
}): string | null {
  const { record, candidateVersion, appVersion } = input
  const hostAppVersion = record.activeAppVersion
  if (!candidateVersion || record.active === null || !isValidAppVersion(appVersion)) {
    return null
  }
  const ordered = hostAppVersion
    ? isValidAppVersion(hostAppVersion) && compareAppVersions(appVersion, hostAppVersion) >= 0
    : input.deferredCandidateVersion === candidateVersion
  if (!ordered) {
    return null
  }
  // Connect rules: a build the user rolled back from is not advertised again.
  const plan = planManagedRoandAutoUpdate({
    record,
    candidateVersion,
    appVersion,
    failedBefore: false
  })
  return plan.action === 'update' ? candidateVersion : null
}

/** Update anyway was confirmed over one incumbent build; a build activated since then voids it. */
export function admitConfirmedIncumbent(
  admit: (record: RoandActivationRecord, candidateVersion: string) => string | null,
  incumbentVersion: string | null
): (record: RoandActivationRecord, candidateVersion: string) => string | null {
  return (record, candidateVersion) =>
    record.active !== incumbentVersion
      ? "This host's server changed since the update was confirmed. Review it and update again."
      : admit(record, candidateVersion)
}
