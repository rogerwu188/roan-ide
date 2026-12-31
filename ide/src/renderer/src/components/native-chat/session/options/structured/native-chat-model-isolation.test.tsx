// @vitest-environment happy-dom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { useNativeChatHarnessSwitch } from './use-native-chat-harness-switch'
import { clearDraftMemoryForTests } from '../../../drafts/native-chat-composer-draft-memory'
import {
  createMemoryNativeChatComposerDraftStorage,
  setNativeChatComposerDraftStorageForTests
} from '../../../drafts/native-chat-composer-draft-storage'
import {
  nativeChatComposerDraftWritesSettled,
  resetNativeChatComposerDraftPersistenceForTests
} from '../../../drafts/native-chat-composer-draft-persistence'
import {
  hydrateNativeChatComposerDrafts,
  resetNativeChatComposerDraftLoadForTests
} from '../../../drafts/native-chat-composer-draft-load'

vi.mock('@/runtime/native-chat/requests/structured-agent-session-call', () => ({
  callStructuredAgentSession: () => Promise.resolve({ ok: true })
}))

const chat = (sessionId: string, activeAgent: string) => ({
  sessionId,
  activeAgent,
  target: { kind: 'local' as const },
  fence: 1,
  transportEnabled: true
})
const GPT = chat('gpt-chat', 'codex')
const CLAUDE = chat('claude-chat', 'claude')
const mount = (initialProps: typeof GPT) =>
  renderHook((props: typeof GPT) => useNativeChatHarnessSwitch(props), { initialProps })
type Mounted = ReturnType<typeof mount>

const expectOwnAgent = (hook: Mounted, agent: string) => {
  expect(hook.result.current?.selectedAgent).toBe(agent)
  expect(hook.result.current?.pendingSwitch).toBeNull()
  expect(hook.result.current?.targetSelection).toEqual({ agent })
}
const pick = (hook: Mounted, agent: string, model: string) =>
  act(async () => {
    await hook.result.current?.switchTo(agent, { model }, model)
  })

beforeEach(async () => {
  setNativeChatComposerDraftStorageForTests(createMemoryNativeChatComposerDraftStorage())
  resetNativeChatComposerDraftLoadForTests()
  Object.defineProperty(window, 'api', {
    configurable: true,
    value: { updater: { getVersion: () => Promise.resolve('1.4.312') } }
  })
  await hydrateNativeChatComposerDrafts()
})

afterEach(() => {
  cleanup()
  clearDraftMemoryForTests()
  resetNativeChatComposerDraftPersistenceForTests()
  setNativeChatComposerDraftStorageForTests(null)
})

it('keeps each chat on its own agent when one pane swaps between tabs', async () => {
  const pane = mount(GPT)
  pane.rerender(CLAUDE)
  await pick(pane, 'codex', 'gpt-6.2-sol')
  await pick(pane, 'claude', 'opus')
  pane.rerender(GPT)
  expectOwnAgent(pane, 'codex')
  await pick(pane, 'claude', 'opus')
  pane.rerender(CLAUDE)
  expectOwnAgent(pane, 'claude')
})

it('keeps the GPT chat on GPT after the pane closes for a file and reopens', async () => {
  const claude = mount(CLAUDE)
  await pick(claude, 'claude', 'opus')
  claude.unmount()
  expectOwnAgent(mount(GPT), 'codex')
})

it('keeps a pick in its own chat after saved drafts reload on restart', async () => {
  const claude = mount(CLAUDE)
  await pick(claude, 'codex', 'gpt-6.2-sol')
  claude.unmount()
  await nativeChatComposerDraftWritesSettled()
  clearDraftMemoryForTests()
  resetNativeChatComposerDraftLoadForTests()
  await hydrateNativeChatComposerDrafts()
  expectOwnAgent(mount(GPT), 'codex')
  expect(mount(CLAUDE).result.current?.pendingSwitch?.agent).toBe('codex')
})

it('does not carry a pick into another new chat, or change the first chat', async () => {
  const gpt = mount(GPT)
  await pick(gpt, 'claude', 'opus')
  const fresh = mount(chat('new-chat', 'codex'))
  expectOwnAgent(fresh, 'codex')
  await pick(gpt, 'codex', 'gpt-6.2-sol')
  await pick(fresh, 'claude', 'opus')
  expectOwnAgent(gpt, 'codex')
})
