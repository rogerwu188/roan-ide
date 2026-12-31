import { afterEach, expect, it, vi } from 'vitest'
import { getPoolChat, refreshPoolTask } from './pool-chat'

const auth = vi.hoisted(() => ({ reviewOwner: 'one' }))
vi.mock('./roan-auth-state', () => ({ getRoanAuthState: () => ({ status: auth }) }))

afterEach(() => vi.unstubAllGlobals())

it('keeps an old tab for its owner and discards a late reply after switching sites', async () => {
  const first = { owner: 'one', tab: 'same' }
  const second = { owner: 'two', tab: 'same' }
  const taskId = ('t_' + String(1).padStart(16, '0'))
  const saved = new Map([
    ['roan.pool-chat.v1.same', JSON.stringify({ owner: 'one', project: 'old', taskId })],
    ['roan.pool-chat.v1.["two","same"]', JSON.stringify({ owner: 'two', project: 'new', taskId })]
  ])
  const delayed = Promise.withResolvers<unknown>()
  vi.stubGlobal('window', {
    localStorage: { getItem: (key: string) => saved.get(key) },
    api: {
      roan: {
        getTask: () =>
          auth.reviewOwner === 'one'
            ? delayed.promise
            : Promise.resolve({ ok: true, task: { id: taskId, title: 'second' } })
      }
    }
  })
  expect(getPoolChat(first).chat?.project).toBe('old')
  const pending = refreshPoolTask(first, taskId)
  auth.reviewOwner = 'two'
  expect(getPoolChat(second).chat?.project).toBe('new')
  await refreshPoolTask(second, taskId)
  delayed.resolve({ ok: true, task: { id: taskId, title: 'first' } })
  await pending
  expect(getPoolChat(second).task).toMatchObject({ title: 'second' })
  expect(getPoolChat(first).task).toBeUndefined()
  expect(getPoolChat({ owner: 'third', tab: 'same' })).toEqual({})
})
