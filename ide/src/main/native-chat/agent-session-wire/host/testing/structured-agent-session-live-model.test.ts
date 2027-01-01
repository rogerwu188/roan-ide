import { liveModelLabel } from '../../../../../shared/roan/live-model-label'
import { describe, expect, it } from 'vitest'
import {
  dispatchSessionRoute,
  type SessionRoute
} from '../../providers/structured-agent-session-acquisition-route'
import { claudeAndCodexDeclared } from '../../providers/testing/structured-agent-session-adapter-router.test-fixture'
import { HOST_TEST_SESSION as sessionId } from './structured-agent-session-host-test-data.test-fixture'
import { createQueuedMessageTestRig } from './structured-agent-session-queued-message-rig.test-fixture'
import { eventually } from './structured-agent-session-queued-message-rig-provider.test-fixture'

it('keeps the newer model pick when a queued send uses a fallback', async () => {
  const route: SessionRoute = {
    state: 'live',
    registration: claudeAndCodexDeclared().registration('codex')!,
    live: {
      catalog: { adapter: 'codex', models: ['gpt-5.3', 'gpt-5.4'], default_model: 'gpt-5.4' }
    }
  }
  const rig = await createQueuedMessageTestRig({
    readOptions: async () => ({ models: [], current: {} }),
    wrapAdapter: (adapter) => ({
      ...adapter,
      dispatch: dispatchSessionRoute(new Map([[sessionId, route]]), () => adapter)
    })
  })
  const pick = (model: string) =>
    rig.store.replaceSessionOptions({
      sessionId,
      fence: rig.store.getConversation(sessionId)!.currentFence,
      options: { model, effort: 'medium' },
      now: 1_700_000_000_000
    })
  const notices = async () => {
    const history = await rig.host.history({ sessionId, direction: 'tail' })
    if (!history.ok) {
      throw new Error('history refused')
    }
    return history.page.items.filter(
      (row) => row.body.kind === 'status' && row.body.tone === 'notice'
    )
  }
  try {
    await pick('gpt-5.2')
    const first = await rig.workingSend({ carried: { model: 'gpt-5.2' } })
    await eventually(async () => expect(await notices()).toHaveLength(1))
    const [notice] = await notices()
    expect(rig.store.getRecord(sessionId)?.options).toMatchObject({
      model: 'gpt-5.4',
      effort: 'medium'
    })
    expect((await rig.host.readOptions(sessionId)).current.model).toBe('gpt-5.4')
    await rig.settleAccepted(first, 'first')
    await pick('gpt-5.3')
    const next = await rig.workingSend({ carried: { model: 'gpt-5.1' } })
    await rig.settleAccepted(next, 'second')
    expect(await notices()).toEqual([notice])
    expect((await rig.host.readOptions(sessionId)).current.model).toBe('gpt-5.3')
  } finally {
    await rig.dispose()
  }
})

describe.each([
  { agent: 'codex', old: 'gpt-6.2-astra', actual: 'gpt-6.3-astra', fallback: 'gpt-6.3' },
  {
    agent: 'claude',
    old: 'claude-opus-4-6',
    actual: 'claude-opus-4-8',
    fallback: 'claude-sonnet-4-6'
  }
] as const)('resuming a $agent chat with a retired model', ({ agent, old, actual, fallback }) => {
  it.each(['retry', 'follow-up', 'resolved'] as const)(
    'updates the picker and explains the actual model on %s',
    async (kind) => {
      const route: SessionRoute = {
        state: 'live',
        registration: claudeAndCodexDeclared().registration(agent)!,
        live: {
          catalog: {
            adapter: agent === 'codex' ? 'codex' : 'claude_code',
            models: [old, fallback, actual],
            default_model: fallback
          }
        }
      }
      const rig = await createQueuedMessageTestRig({
        agent: agent === 'claude' ? agent : undefined,
        readOptions: async () => ({ models: [], current: {} }),
        wrapAdapter: (adapter) => ({
          ...adapter,
          dispatch: dispatchSessionRoute(new Map([[sessionId, route]]), () => adapter)
        })
      })
      try {
        await rig.store.replaceSessionOptions({
          sessionId,
          fence: rig.store.getConversation(sessionId)!.currentFence,
          options: { model: old, effort: 'medium' },
          now: 1_700_000_000_000
        })
        const previous = await rig.workingSend({ carried: { model: old } })
        await rig.settleRejected(previous, 'Earlier message failed')
        route.live!.catalog.models = [fallback, actual]
        rig.dispatch.mockResolvedValueOnce({
          state: 'admitted',
          ranOptions: kind === 'resolved' ? {} : { model: actual }
        })
        // Retry can carry the original choice. A follow-up may only have the saved selection.
        const next = await rig.workingSend(
          kind === 'follow-up' ? undefined : { carried: { model: kind === 'retry' ? old : actual } }
        )
        await eventually(async () => {
          const history = await rig.host.history({ sessionId, direction: 'tail' })
          if (!history.ok) {
            throw new Error('history refused')
          }
          const notices = history.page.items.flatMap(({ body }) =>
            body.kind === 'status' && body.tone === 'notice' ? [body.text] : []
          )
          expect(notices).toHaveLength(1)
          expect(notices[0]).toContain(liveModelLabel(agent, old))
          expect(notices[0]).toContain(liveModelLabel(agent, actual))
        })
        expect(rig.store.getRecord(sessionId)?.options).toMatchObject({
          model: actual,
          effort: 'medium'
        })
        expect((await rig.host.readOptions(sessionId)).current.model).toBe(actual)
        await rig.settleAccepted(next, 'continued')
      } finally {
        await rig.dispose()
      }
    }
  )
})

it('refreshes an open chat before each turn and records both switches and the effort reset', async () => {
  const first = 'gpt-6.3-astra'
  const second = 'gpt-6.2-astra'
  let available = first
  let efforts = ['medium']
  const route: SessionRoute = {
    state: 'live',
    registration: claudeAndCodexDeclared().registration('codex')!,
    live: {
      catalog: { adapter: 'codex', models: [first] },
      refresh: async () => ({
        adapter: 'codex',
        models: ['other', available],
        default_model: available,
        efforts
      })
    }
  }
  const rig = await createQueuedMessageTestRig({
    readOptions: async () => ({ models: [], current: {} }),
    wrapAdapter: (adapter) => ({
      ...adapter,
      dispatch: dispatchSessionRoute(new Map([[sessionId, route]]), () => adapter)
    })
  })
  try {
    await rig.store.replaceSessionOptions({
      sessionId,
      fence: rig.store.getConversation(sessionId)!.currentFence,
      options: { model: first, effort: 'medium' },
      now: 1_700_000_000_000
    })
    const initial = await rig.workingSend({ carried: { model: first, effort: 'medium' } })
    await rig.settleAccepted(initial, 'initial')
    for (const [index, model] of [second, first, first].entries()) {
      const old = available
      available = model
      if (index === 2) {
        efforts = ['high']
      }
      const id = await rig.workingSend({ carried: { model: old, effort: 'medium' } })
      const sent = rig.dispatch.mock.calls.at(-1)![0]
      expect(sent.body.blocks).toEqual([{ type: 'text', text: 'work on this' }])
      expect(sent.executionOptions).toEqual(index === 2 ? { model } : { model, effort: 'medium' })
      await eventually(() => {
        expect(rig.store.getRecord(sessionId)?.options).toEqual(
          index === 2 ? { model } : { model, effort: 'medium' }
        )
      })
      await rig.settleAccepted(id, `item-${index}`)
      expect((await rig.host.readOptions(sessionId)).current.model).toBe(model)
    }
    const history = await rig.host.history({ sessionId, direction: 'tail' })
    if (!history.ok) {
      throw new Error('history refused')
    }
    const notices = history.page.items.flatMap(({ body }) =>
      body.kind === 'status' && body.tone === 'notice' ? [body.text] : []
    )
    expect(notices).toEqual([
      expect.stringMatching(/6\.3.*6\.2/),
      expect.stringMatching(/6\.2.*6\.3/)
    ])
  } finally {
    await rig.dispose()
  }
})
