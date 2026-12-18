/** Plans an update past an incumbent roand proven not running (#52171): only daemons can hold terminals then. */
import type { RoandTerminalCensus } from '../../../shared/remote-runtime/roand-lifecycle/roand-terminal-census'
import {
  describeDaemonProtocols,
  roandBuildCanAttachDaemon,
  type RoandDaemonProtocolFacts
} from './roand-daemon-protocol-crossing'
import type { RoandUpdateDecision, RoandUpdateForce } from './roand-update-plan'

export function planPastStoppedIncumbent(input: {
  census: RoandTerminalCensus
  candidateVersion: string
  candidateDaemonProtocol: RoandDaemonProtocolFacts
  hostDaemonProtocols?: readonly number[]
  force?: RoandUpdateForce
}): RoandUpdateDecision {
  const because = input.census.unansweredBecause ?? 'The current roand is not running.'
  const daemons = input.hostDaemonProtocols
  if (daemons === undefined) {
    return {
      action: 'defer',
      code: 'roand_update_terminal_census_unavailable',
      reason:
        `${because} ROAN IDE could not check whether a terminal daemon is still running, so this ` +
        'update cannot tell whether work is running on the host. Retry.'
    }
  }
  if (daemons.length === 0) {
    return {
      action: 'proceed',
      preservesLiveDaemon: false,
      notes: [
        'The current roand is not running and no terminal daemon is running, so the update ' +
          'ends nothing.'
      ]
    }
  }
  const unattachable = daemons.filter(
    (protocol) => !roandBuildCanAttachDaemon(input.candidateDaemonProtocol, protocol)
  )
  if (unattachable.length > 0) {
    return {
      action: 'defer',
      code: 'roand_update_strands_live_terminals',
      reason:
        `${because} A terminal daemon on this host speaks ${describeDaemonProtocols(unattachable)}, ` +
        `which roand ${input.candidateVersion} cannot attach to. Updating now would leave any ` +
        'terminals or kept chats it runs unreachable. Update when they have finished.'
    }
  }
  // Either force passes: with roand stopped nothing runs in-process, and the kept daemon's terminals survive.
  if (!input.force) {
    return {
      action: 'defer',
      code: 'roand_update_terminal_census_unavailable',
      forceable: true,
      reason:
        `${because} A terminal daemon is still running, and with roand stopped nothing can ` +
        'count its terminals. Retry, or force the update: the daemon and its terminals are kept.'
    }
  }
  return {
    action: 'proceed',
    // The candidate can attach the daemon, so its uncounted terminals stay alive across the start.
    preservesLiveDaemon: true,
    notes: [
      'Forced while the current roand is not running and a terminal daemon is. The daemon is ' +
        'kept, and the outgoing version directory stays pinned against GC.'
    ]
  }
}
