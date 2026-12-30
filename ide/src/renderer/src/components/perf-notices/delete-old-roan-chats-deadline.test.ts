import { afterEach, expect, it, vi } from 'vitest'
import { requestOldRoanChatDeletion } from './DeleteOldRoanChatsDialog'
import type { OldRoanChatsDeletion } from '../../../../shared/workspace-cleanup/old-roan-chats'

const settings = vi.hoisted(() => ({ deleteRoanChatsWithWorkspace: true }))
vi.mock('@/store/index', () => ({ useAppStore: { getState: () => ({ settings }) } }))

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  settings.deleteRoanChatsWithWorkspace = true
})

it('keeps the outcome uncertain when the setting write outlasts the renderer deadline', async () => {
  vi.useFakeTimers()
  settings.deleteRoanChatsWithWorkspace = false
  const reply = Promise.withResolvers<{ ok: true; result: OldRoanChatsDeletion }>()
  vi.stubGlobal('window', { api: { runtime: { call: () => reply.promise } } })
  const result = requestOldRoanChatDeletion('preview')
  await vi.advanceTimersByTimeAsync(600_000)
  settings.deleteRoanChatsWithWorkspace = true
  reply.resolve({ ok: true, result: { status: 'done', deleted: 1, bytes: 1024, left: 0 } })
  expect(await result).toEqual({ status: 'reply-unknown' })
})

it('reports uncertainty when the host reply is missing even with the setting on', async () => {
  vi.useFakeTimers()
  const reply = Promise.withResolvers<{ ok: true; result: OldRoanChatsDeletion }>()
  vi.stubGlobal('window', { api: { runtime: { call: () => reply.promise } } })
  const result = requestOldRoanChatDeletion('preview')
  await vi.advanceTimersByTimeAsync(600_000)
  expect(await result).toEqual({ status: 'reply-unknown' })
  reply.resolve({ ok: true, result: { status: 'done', deleted: 1, bytes: 1024, left: 0 } })
})
