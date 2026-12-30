import { expect, it } from 'vitest'
import { guardRoanRpc, installRoanNativeGuard } from './roan-native-guard'

it('checks native replays, forwarded session actions and IDE prompts without screening terminal input', async () => {
  const restore = installRoanNativeGuard(async () => {
    throw new Error('denied')
  })
  try {
    for (const forwarded of [false, true]) {
      for (const method of [
        'agent.launchReplay',
        'agentSession.ensure',
        'agentSession.send',
        'agentSession.restartResume',
        'agentSession.queuedMessagesResume',
        'orchestration.workerStart',
        'terminal.ensureAgentSession'
      ]) {
        await expect(guardRoanRpc(method, {}, forwarded)).rejects.toThrow('denied')
      }
      for (const intent of [
        { agentPrompt: true },
        { requireAgentStatus: 'sendable' },
        { resolvedLaunchDraft: { text: 'continue', createdAt: 1 } }
      ]) {
        await expect(guardRoanRpc('terminal.send', intent, forwarded)).rejects.toThrow('denied')
      }
      expect(guardRoanRpc('terminal.send', { text: 'claude\r' }, forwarded)).toBeUndefined()
      expect(guardRoanRpc('terminal.create', { command: 'echo codex' }, forwarded)).toBeUndefined()
      expect(guardRoanRpc('agentSession.history', {}, forwarded)).toBeUndefined()
      expect(guardRoanRpc('agentSession.cancel', {}, forwarded)).toBeUndefined()
    }
  } finally {
    restore()
  }
})
