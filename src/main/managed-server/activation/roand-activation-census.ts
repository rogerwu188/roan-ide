/** Which census an activation may plan on, and when it asks the candidate which daemons are alive. */
import type { RoandDeployOptions } from '../install/roand-remote-deploy'
import type { RoandActivationRecord } from './roand-activation-record'
import { planRoandUpdate, type RoandUpdateForce } from './roand-update-plan'
import {
  isAnsweredRoandTerminalCensus,
  type RoandTerminalCensus,
  UNVERIFIABLE_ROAND_TERMINAL_CENSUS
} from '../../../shared/remote-runtime/roand-lifecycle/roand-terminal-census'
import {
  censusNeedsHostDaemonProtocols,
  CURRENT_ROAND_DAEMON_PROTOCOL
} from './roand-daemon-protocol-crossing'

export type RoandUpdatePlan = ReturnType<typeof planRoandUpdate>

export function countedLockedRecord(
  options: Pick<RoandDeployOptions, 'censusRecord'>,
  record: RoandActivationRecord
): boolean {
  const counted = options.censusRecord
  return (
    !counted || (counted.active === record.active && counted.activatedAt === record.activatedAt)
  )
}

/** A census of another incumbent cannot authorize stopping this one. */
export function censusForLockedRecord(
  options: Pick<RoandDeployOptions, 'censusRecord' | 'census'>,
  record: RoandActivationRecord
): RoandTerminalCensus {
  return countedLockedRecord(options, record) ? options.census : UNVERIFIABLE_ROAND_TERMINAL_CENSUS
}

/** Old hosts cannot name mixed generations, nor a dead daemon count sessions; the candidate can. */
export function asksCandidateForLiveDaemons(
  census: RoandTerminalCensus,
  force: RoandUpdateForce | undefined
): boolean {
  // Only full force probes an uncounted census: a failed probe must not mark a deferred host incompatible.
  return (
    censusNeedsHostDaemonProtocols(census) ||
    // A stopped incumbent leaves only daemons to rule out, and only the candidate can (#52171).
    census.incumbentStopped === true ||
    (force === true && census.liveSessions === null && isAnsweredRoandTerminalCensus(census))
  )
}

/** Whether a deferral may still clear once the candidate names the live daemons. */
export function awaitsCandidateDaemonProbe(
  census: RoandTerminalCensus,
  plan: RoandUpdatePlan,
  asksCandidate: boolean
): boolean {
  return (
    asksCandidate &&
    plan.action === 'defer' &&
    (plan.code === 'roand_update_daemon_protocol_unverifiable' || census.incumbentStopped === true)
  )
}

export function roandUpdatePlanner(
  record: RoandActivationRecord,
  candidateVersion: string,
  force: RoandUpdateForce | undefined
): (census: RoandTerminalCensus, hostDaemonProtocols?: readonly number[]) => RoandUpdatePlan {
  return (census, hostDaemonProtocols) =>
    planRoandUpdate({
      record,
      candidateVersion,
      census,
      candidateDaemonProtocol: CURRENT_ROAND_DAEMON_PROTOCOL,
      ...(hostDaemonProtocols ? { hostDaemonProtocols } : {}),
      ...(force !== undefined ? { force } : {})
    })
}
