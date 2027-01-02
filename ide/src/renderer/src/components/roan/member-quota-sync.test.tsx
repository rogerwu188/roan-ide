// @vitest-environment happy-dom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { useMemberQuota, markQuotaExhausted } from './member-quota'
import { ChatDraft, type ChatApi } from './project-chat'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

function site(owner: string) {
  vi.useFakeTimers()
  const focus = vi.spyOn(document, 'hasFocus').mockReturnValue(true)
  const reads: number[] = []
  let remaining = '18.58'
  const getMemberQuota = async (account: string) => {
    if (account !== owner) {
      return null
    }
    reads.push(Date.now())
    return {
      quota: { remaining, state: remaining === '0.00' ? 'exhausted' : 'ok' },
      updatedAt: Date.now(),
      failures: 0,
      nextRead: Date.now() + 30_000
    }
  }
  vi.stubGlobal('api', { roan: { getMemberQuota } })
  const chat = () =>
    renderHook((working: boolean) => useMemberQuota(owner, working), { initialProps: false })
  return {
    reads,
    focus,
    chat,
    set: (amount: string) => {
      remaining = amount
    },
    advance: (n: number) =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(n)
      })
  }
}

it('shares a single balance in simultaneous chats and updates both when either finishes', async () => {
  const api = site('concurrent')
  const claude = api.chat()
  const gpt = api.chat()
  await api.advance(1)
  claude.rerender(true)
  gpt.rerender(true)
  api.set('9.50')
  claude.rerender(false)
  await api.advance(1)
  expect(gpt.result.current).toMatchObject({ remaining: '9.50' })
  api.set('0.00')
  gpt.rerender(false)
  await api.advance(1)
  expect(claude.result.current).toMatchObject({ remaining: '0.00' })
  expect(api.reads).toHaveLength(3)
})

it('sees a web top-up within a foreground minute, suspends in the background and refreshes on focus', async () => {
  const api = site('top-up')
  api.set('0.00')
  const view = api.chat()
  await api.advance(1)
  expect(view.result.current).toMatchObject({ remaining: '0.00' })
  api.set('16.25')
  await api.advance(59_999)
  expect(view.result.current).toMatchObject({ remaining: '16.25' })
  api.focus.mockReturnValue(false)
  api.set('32.00')
  await api.advance(120_000)
  expect(api.reads).toHaveLength(2)
  api.focus.mockReturnValue(true)
  act(() => {
    window.dispatchEvent(new Event('focus'))
  })
  await api.advance(1)
  expect(view.result.current).toMatchObject({ remaining: '32.00' })
})

it('lets the site decide a new chat and a continuation independently of stale balances in both directions', async () => {
  const api = site('stale')
  const view = api.chat()
  await api.advance(1)
  const scope = { expectedOwner: 'stale', project: 'example' }
  const first = new ChatDraft(scope, null)
  const followUp = new ChatDraft(scope, 'previous')
  first.edit('First turn')
  followUp.edit('Continue here')
  const reason = 'Quota used up. Please contact your administrator.'
  let toppedUp = false
  const requests: string[] = []
  const remote: ChatApi = {
    submitTask: async ({ continueFrom }) => {
      requests.push(continueFrom ?? 'new')
      if (!toppedUp) {
        return { ok: false, status: 402, errorCode: 'MEMBER_QUOTA_EXHAUSTED', errorMsg: reason }
      }
      return {
        ok: true,
        task: {
          id: 'next',
          project: scope.project,
          kind: 'run',
          status: 'queued',
          continued_from: continueFrom
        }
      }
    }
  }
  expect(view.result.current).toMatchObject({ remaining: '18.58' })
  await Promise.all([first.send(remote, () => 'a'), followUp.send(remote, () => 'b')])
  expect(first.snapshot().quotaRefusal).toBe(reason)
  expect(followUp.snapshot().quotaRefusal).toBe(reason)
  api.set('0.00')
  act(() => markQuotaExhausted('stale'))
  await api.advance(1)
  toppedUp = true
  expect(view.result.current).toMatchObject({ remaining: '0.00' })
  expect((await followUp.send(remote, () => 'c'))?.id).toBe('next')
  expect(requests).toEqual(['new', 'previous', 'previous'])
  expect(first.snapshot().text).toBe('First turn')
})
