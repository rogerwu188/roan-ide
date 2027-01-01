import { expect, it } from 'vitest'
import { runningTurnLifecycleRevisions } from '../../native-chat/agent-session-wire/termination/structured-agent-session-stale-turn-verdict'
import { agentTurnVerdict } from '../../../shared/agent-status/lifecycle/agent-turn-outcome'
import { agentVerdictDisplayMark } from '../../../shared/agent-status/lifecycle/agent-main-agent-verdict'
import { exitedForSiteSwitch, markSiteSwitch, trackLiveGeneration } from './live-site-exit'

it('only the switched live child gets a neutral exit, preserving earlier faults and new connections', () => {
  const signal = new AbortController().signal
  trackLiveGeneration('earlier', '1', signal)
  trackLiveGeneration('current', '2', signal)
  const earlier = Date.now() - 1
  markSiteSwitch(signal)
  expect(exitedForSiteSwitch('earlier', '1', earlier)).toBe(false)
  expect(exitedForSiteSwitch('current', '1', Date.now())).toBe(false)
  expect(exitedForSiteSwitch('current', '2', Date.now())).toBe(true)
  trackLiveGeneration('current', '3', new AbortController().signal)
  expect(exitedForSiteSwitch('current', '3', Date.now())).toBe(false)
})

it('distinguishes a deliberate site change from an unexpected interruption in the journal', () => {
  for (const switched of [true, false]) {
    const [change] = runningTurnLifecycleRevisions(
      [
        {
          itemId: 'i',
          revision: 1,
          sequence: 1,
          observedAt: 1,
          body: { kind: 'turn', state: 'running', turnId: 't' }
        }
      ],
      { state: 'interrupted', completedAt: 2, outcome: switched ? 'superseded' : undefined }
    )
    if (change.kind !== 'item' || change.body.kind !== 'turn') throw new Error('Expected a turn')
    const outcome = agentTurnVerdict({
      state: change.body.state,
      outcome: change.body.outcome ?? null
    })!
    expect(agentVerdictDisplayMark({ state: 'done', mainAgent: { state: 'done', outcome } })).toBe(
      switched ? 'interrupted' : 'failed'
    )
  }
})
