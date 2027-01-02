// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { setRendererUiLanguage } from '@/i18n/i18n'
import type { RoanAuthStatus } from '../../../../shared/roan/auth-types'
import type { MemberQuota, QuotaSnapshot } from '../../../../shared/roan/member-quota'
import { rememberChatSite, setLiveActivity } from '../roan/chat-site'
import { PoolQuota } from '../roan/PoolQuota'
import { applyRoanAuthStatus, roanIdentityLabel } from '../roan/roan-auth-state'
import { RoanQuotaSegment } from './RoanQuotaSegment'
import { RoanStatusSegment } from './RoanStatusSegment'

const auth = (owner: string, me: RoanAuthStatus['me'] = { name: 'Alex' }): RoanAuthStatus => ({
  configured: true,
  source: 'keychain',
  keyPrefix: null,
  baseUrl: 'https://demo.invalid',
  siteName: 'demo.invalid',
  reviewOwner: owner,
  me
})
const limited: MemberQuota = {
  remaining: '49.89',
  state: 'ok',
  details: { limit: '60.00', used: '10.11', claude: '7.00', gpt: '3.11' }
}
let owners = 0
let owner: string
let getMemberQuota: ReturnType<
  typeof vi.fn<(owner: string, afterTurn?: boolean) => Promise<QuotaSnapshot | null>>
>

function answer(quota: MemberQuota | null, failures = 0) {
  getMemberQuota.mockImplementation(async () => ({
    quota,
    failures,
    updatedAt: Date.now(),
    nextRead: Date.now() + 30_000
  }))
}
const advance = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)))
const segment = (container: HTMLElement) => container.textContent

beforeEach(async () => {
  await setRendererUiLanguage('zh')
  vi.useFakeTimers()
  vi.spyOn(document, 'hasFocus').mockReturnValue(true)
  owner = `member-${++owners}`
  getMemberQuota = vi.fn()
  vi.stubGlobal('api', {
    roan: {
      getMemberQuota,
      onAuthChanged: () => () => {},
      getAuthStatus: () => new Promise(() => {})
    }
  })
  act(() => applyRoanAuthStatus(auth(owner)))
})
afterEach(() => {
  cleanup()
  act(() => applyRoanAuthStatus(null))
  vi.restoreAllMocks()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it.each([
  ['ok', 'text-foreground'],
  ['low', 'text-amber-700'],
  ['exhausted', 'text-destructive']
] as const)('shows the balance when the allowance is %s', async (state, tone) => {
  answer({ ...limited, state })
  render(<RoanQuotaSegment />)
  await advance(1)
  const button = screen.getByRole('button', { name: '剩余额度 $49.89' })
  expect(button.className).toContain(tone)
  fireEvent.click(button)
  expect(
    Array.from(document.querySelectorAll('[data-member-quota-details] dd'), (el) => el.textContent)
  ).toEqual(['$60.00', '$10.11', '$49.89', '$7.00', '$3.11'])
})

it('says unlimited in the status bar only, with usage when the site reports it', async () => {
  answer({ state: 'unlimited', used: '10.11' })
  const composer = render(<PoolQuota owner={owner} quotaOnly />)
  render(<RoanQuotaSegment />)
  await advance(1)
  expect(composer.container.textContent).toBe('')
  fireEvent.click(screen.getByRole('button', { name: '额度不限' }))
  expect(document.querySelector('[data-member-quota-details]')?.textContent).toBe(
    '总额度（官方计价）不限已用（官方计价）$10.11'
  )
  expect(getMemberQuota).toHaveBeenCalledTimes(1)
})

it('leaves usage out when an unlimited site does not report it', async () => {
  answer({ state: 'unlimited' })
  render(<RoanQuotaSegment />)
  await advance(1)
  fireEvent.click(screen.getByRole('button', { name: '额度不限' }))
  expect(document.querySelectorAll('[data-member-quota-details] dd')).toHaveLength(1)
})

it('shows nothing on a site without quotas', async () => {
  answer({ state: 'disabled' })
  const { container } = render(<RoanQuotaSegment />)
  await advance(1)
  expect(segment(container)).toBe('')
})

it('goes from loading to failed, and a click retries', async () => {
  answer(null, 1)
  const { container } = render(<RoanQuotaSegment />)
  expect(segment(container)).toBe('额度读取中')
  await advance(1)
  expect(segment(container)).toBe('额度读取中')
  answer(null, 2)
  await advance(60_000)
  expect(segment(container)).toBe('暂时读不到额度')
  answer(limited)
  fireEvent.click(screen.getByRole('button'))
  expect(segment(container)).toBe('额度读取中')
  await advance(1)
  expect(container.querySelector('button')?.getAttribute('aria-label')).toBe('剩余额度 $49.89')
})

it('keeps the last balance through failures', async () => {
  answer(limited)
  render(<RoanQuotaSegment />)
  await advance(1)
  getMemberQuota.mockRejectedValue(new Error('offline'))
  await advance(180_000)
  expect(getMemberQuota.mock.calls.length).toBeGreaterThan(2)
  expect(screen.getByRole('button', { name: '剩余额度 $49.89' })).toBeTruthy()
})

it('forgets the balance when the account or site changes, even if the old read lands late', async () => {
  answer(limited)
  const { container } = render(<RoanQuotaSegment />)
  await advance(1)
  const late = Promise.withResolvers<QuotaSnapshot>()
  getMemberQuota.mockReturnValueOnce(late.promise)
  await advance(60_000)
  getMemberQuota.mockReturnValue(new Promise(() => {}))
  act(() => applyRoanAuthStatus(auth(`${owner}-other`)))
  expect(segment(container)).toBe('额度读取中')
  late.resolve({ quota: limited, failures: 0, updatedAt: Date.now(), nextRead: Date.now() })
  await advance(1)
  expect(segment(container)).toBe('额度读取中')
  act(() => applyRoanAuthStatus(null))
  expect(segment(container)).toBe('')
})

it('refreshes once when a turn ends in any chat of this account', async () => {
  answer(limited)
  render(<RoanQuotaSegment />)
  render(<PoolQuota owner={owner} quotaOnly />)
  await advance(1)
  rememberChatSite(`${owner}-chat`, { owner, name: 'demo' })
  rememberChatSite(`${owner}-elsewhere`, { owner: 'someone-else', name: 'other' })
  setLiveActivity(`${owner}-elsewhere`, true)
  setLiveActivity(`${owner}-elsewhere`, false)
  setLiveActivity(`${owner}-chat`, false)
  expect(getMemberQuota).toHaveBeenCalledTimes(1)
  setLiveActivity(`${owner}-chat`, true)
  setLiveActivity(`${owner}-chat`, false)
  await advance(1)
  expect(getMemberQuota).toHaveBeenCalledTimes(2)
  expect(getMemberQuota).toHaveBeenLastCalledWith(owner, true)
})

it('writes a role once when the member is named after it', () => {
  const label = (name: string, role: string) =>
    roanIdentityLabel(auth(owner, { name, role, email: 'alex@example.com' }))
  expect(label(' 管理员 ', 'admin')).toBe('管理员 · alex@example.com · demo.invalid')
  expect(label('Alex', 'admin')).toBe('Alex · alex@example.com · 管理员 · demo.invalid')
  expect(label('项目负责人', 'owner')).toBe('项目负责人 · alex@example.com · demo.invalid')
  expect(label('管理员', 'member')).toBe('管理员 · alex@example.com · 成员 · demo.invalid')
  act(() =>
    applyRoanAuthStatus(
      auth(owner, { name: '管理员', role: 'admin', email: 'alex@example.com', live_v1: true })
    )
  )
  render(<RoanStatusSegment />)
  expect(screen.getByTestId('roan-status').textContent).toBe(
    '管理员 · alex@example.com · demo.invalid'
  )
})
