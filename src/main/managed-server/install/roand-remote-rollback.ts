// Rollback restores a pre-activation snapshot: older builds may not understand newer state.
// Stop, rescue, restore, then launch; the rescue and fenced journal allow recovery of interrupted steps.
import { logRoandActivationOutcome } from '../activation/roand-activation-outcome-log'
import type { RoandHostTransport } from './roand-host-transport'
import type { RoandActivationRecord } from '../activation/roand-activation-record'
import type { RoandTerminalCensus } from '../../../shared/remote-runtime/roand-lifecycle/roand-terminal-census'
import type { RoandActivationVerdict } from '../activation/roand-activation-gate'
import type { RoandDaemonProtocolFacts } from '../activation/roand-daemon-protocol-crossing'
import { readRoandActivationRecord } from '../activation/roand-activation-record-store'
import { sameRoandActivationRecord } from '../activation/roand-activation-transaction'
import type { RemoteHostPlatform } from '../../ssh/remote-host/ssh-remote-platform'
import {
  resolveRoandActivationReadinessTimeout,
  withRoandActivationLock
} from '../activation/roand-activation-lock'
import { roandActivationFenceRefusal } from '../activation/roand-activation-fence-hold'
import { ROAND_STARTUP_READINESS_TIMEOUT_MS } from '../../../shared/remote-runtime/roand-distribution/roand-profile-preflight'
import { rollbackRoandLocked } from '../lifecycle/roand-rollback-transition'

export type RoandRollbackOptions = {
  conn: RoandHostTransport
  host: RemoteHostPlatform
  remoteHome: string
  record: RoandActivationRecord
  nodePath: string
  userDataDir: string
  bindHost: string
  port: number
  census: RoandTerminalCensus
  /** Close terminal admission, then recount under the host lock; any failure is unverifiable. */
  recountCensus: (admissionFenceId?: string) => Promise<RoandTerminalCensus>
  /** Reopen admission if rollback leaves the incumbent serving. */
  releaseIncumbentAdmission: (admissionFenceId?: string) => Promise<void>
  /** Expected hash from the client's copy of the rollback target. */
  targetBuildHash: string
  /** Protocol facts from the same target bytes. */
  targetDaemonProtocol: RoandDaemonProtocolFacts
  readinessTimeoutMs?: number
  now?: () => Date
  sleep?: (ms: number) => Promise<void>
  signal?: AbortSignal
}

export type RoandRollbackResult =
  | { outcome: 'rolled-back'; target: string; discarded: string[]; verdict: RoandActivationVerdict }
  | { outcome: 'refused'; code: string; reason: string }
  | { outcome: 'failed'; code: string; reason: string }

export async function rollbackRoand(input: RoandRollbackOptions): Promise<RoandRollbackResult> {
  const options = {
    ...input,
    readinessTimeoutMs: resolveRoandActivationReadinessTimeout(
      input.readinessTimeoutMs,
      ROAND_STARTUP_READINESS_TIMEOUT_MS
    )
  }
  return logRoandActivationOutcome(
    `rollback to ${options.record.previous ?? 'none'}`,
    () =>
      withRoandActivationLock(
        options,
        async (lock) => {
          if (
            !sameRoandActivationRecord(await readRoandActivationRecord(options), options.record)
          ) {
            return {
              outcome: 'refused',
              code: 'roand_rollback_record_changed',
              reason:
                'The host activation record changed while this rollback was waiting. Refresh the ' +
                'host state and review the new rollback target before trying again.'
            }
          }
          return rollbackRoandLocked(options, lock)
        },
        async () => {
          const { code, reason } = await roandActivationFenceRefusal(options, 'rollback')
          return { outcome: 'refused', code, reason }
        }
      ),
    ['rolled-back']
  )
}
