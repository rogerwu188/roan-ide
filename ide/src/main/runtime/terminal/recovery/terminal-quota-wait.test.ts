import { afterEach, expect, it, vi } from 'vitest'
import { TerminalQuotaWait } from './terminal-quota-wait'
import { makeRow, movedToDone, NOW } from './terminal-usage-limit.test-fixture'
afterEach(() => {
  vi.useRealTimers()
})
it('resumes only a limited local CLI with the original input, process and conversation', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(NOW)
  const rows = new Map(
    ['same', 'replaced', 'typed', 'other', 'chat', 'closed', 'unknown', 'remote'].map((key) => [
      key,
      makeRow({
        paneKey: key,
        providerSession: { key: 'session_id', id: key },
        ...(key === 'chat' ? { providerSessionOnly: true } : {}),
        ...(key === 'unknown' ? { mainAgent: undefined } : {}),
        ...(key === 'other'
          ? { mainAgent: { state: 'done', stateStartedAt: NOW, outcome: 'success' } }
          : {})
      })
    ])
  )
  const resumed: string[] = []
  const closed = new Map<string, () => void>()
  let typed = false
  const waits = new TerminalQuotaWait({
    read: (key) => rows.get(key) ?? null,
    target: (key) => ({
      ptyId: key,
      handle: key,
      inputRevision: typed && key === 'typed' ? 2 : 1,
      processIncarnation: key
    }),
    exited: (id, fn) => {
      closed.set(id, fn)
      return () => closed.delete(id)
    },
    resume: async (t, valid) => {
      if (valid()) {
        resumed.push(t.ptyId)
      }
    }
  })
  for (const key of rows.keys()) {
    waits.observe(
      movedToDone({
        paneKey: key,
        workspace: { worktreeId: 'w', sshHostId: key === 'remote' ? 'ssh:h' : null }
      })
    )
  }
  typed = true
  rows.set('replaced', makeRow({ providerSession: { key: 'session_id', id: 'new' } }))
  closed.get('closed')?.()
  await vi.advanceTimersByTimeAsync(7199999)
  expect(resumed).toEqual([])
  await vi.advanceTimersByTimeAsync(1)
  expect(resumed).toEqual(['same'])
  expect(closed.size).toBe(0)
})
