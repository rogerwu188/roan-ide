import { afterEach, describe, expect, it } from 'vitest'
import { nativeChatPreferenceFor, setPoolChatOnly } from './structured-native-chat-launch-route'

afterEach(() => setPoolChatOnly(false))

describe('agents that run on the compute pool', () => {
  it('open Claude and Codex as a chat, whatever this computer is set to', () => {
    const terminal = {
      agentDefaultSurface: 'terminal' as const,
      nativeChatProviders: { codex: false }
    }
    setPoolChatOnly(true)
    expect(nativeChatPreferenceFor(null, 'claude')).toBe(true)
    expect(nativeChatPreferenceFor(terminal, 'claude')).toBe(true)
    expect(nativeChatPreferenceFor(terminal, 'codex')).toBe(true)
    expect(nativeChatPreferenceFor(terminal, 'gemini')).toBe(false)
  })

  it('leave the user’s own choice alone when this computer may run agents', () => {
    expect(nativeChatPreferenceFor(null, 'claude')).toBe(false)
    expect(nativeChatPreferenceFor({ agentDefaultSurface: 'chat' }, 'claude')).toBe(true)
  })
})
