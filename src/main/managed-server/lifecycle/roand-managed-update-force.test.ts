import { describe, expect, it } from 'vitest'
import type { RoandTerminalCensus } from '../../../shared/remote-runtime/roand-lifecycle/roand-terminal-census'
import { emptyRoandActivationRecord } from '../activation/roand-activation-record'
import { CURRENT_ROAND_DAEMON_PROTOCOL } from '../activation/roand-daemon-protocol-crossing'
import { planRoandUpdate } from '../activation/roand-update-plan'
import { managedRoandUpdateForce } from './roand-managed-update-decision'

// What a released roand answers when its daemon never started: no session or in-process count.
const OLDER_SERVER_UNCOUNTED: RoandTerminalCensus = {
  liveSessions: null,
  startedSinceActivation: null,
  daemonProtocolVersion: null,
  answered: true
}

function planWith(force: ReturnType<typeof managedRoandUpdateForce>) {
  return planRoandUpdate({
    record: { ...emptyRoandActivationRecord(), active: 'v1' },
    candidateVersion: 'v2',
    census: OLDER_SERVER_UNCOUNTED,
    candidateDaemonProtocol: CURRENT_ROAND_DAEMON_PROTOCOL,
    // The candidate proved no daemon alive: the only terminals left run inside roand.
    hostDaemonProtocols: [],
    force
  })
}

describe('managedRoandUpdateForce', () => {
  it('keeps a bare force (CLI --force) deferring over an uncounted census', () => {
    const force = managedRoandUpdateForce({ force: true })
    expect(force).toBe('live-terminals')
    expect(planWith(force)).toMatchObject({ action: 'defer', forceable: true })
  })

  it('lets a confirmed force (CLI --force --yes) pass once no daemon is alive', () => {
    const force = managedRoandUpdateForce({ force: true, endInProcessTerminals: true })
    expect(force).toBe(true)
    expect(planWith(force)).toMatchObject({ action: 'proceed', preservesLiveDaemon: false })
  })

  it('ignores the confirmation without force', () => {
    expect(managedRoandUpdateForce({ force: false, endInProcessTerminals: true })).toBe(false)
    expect(managedRoandUpdateForce({ endInProcessTerminals: true })).toBeUndefined()
  })

  it('keeps the desktop Update anyway levels', () => {
    expect(
      managedRoandUpdateForce({
        force: true,
        pastLiveTerminals: { incumbentVersion: 'v1', uncounted: true }
      })
    ).toBe(true)
    expect(managedRoandUpdateForce({ pastLiveTerminals: { incumbentVersion: 'v1' } })).toBe(
      'live-terminals'
    )
  })
})
