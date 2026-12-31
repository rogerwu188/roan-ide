import { beforeEach, expect, it, vi } from 'vitest'
import { installRoanSiteProvider } from './roan-service-site'
import { siteAccount } from './site-account'

const state = vi.hoisted(() => ({
  baseUrl: 'https://example.test',
  activeOwner: 'one' as string | null,
  load: vi.fn(async () => ({ key: 'sample' }))
}))
installRoanSiteProvider({
  current: () => ({ baseUrl: state.baseUrl, activeOwner: state.activeOwner }),
  credential: state.load
})

beforeEach(() => {
  state.baseUrl = 'https://example.test'
  state.activeOwner = 'one'
  state.load.mockClear()
})

it('invalidates existing operations on account changes even when the site stays the same', async () => {
  const existing = await siteAccount()
  expect(existing?.current()).toBe(true)
  state.activeOwner = 'two'
  expect(existing?.current()).toBe(false)
  const next = await siteAccount()
  state.baseUrl = 'https://other.test'
  expect(next?.current()).toBe(false)
})

it('does not keep a credential returned after an account change or request a key after sign out', async () => {
  state.load.mockImplementationOnce(async () => {
    state.activeOwner = 'two'
    return { key: 'stale' }
  })
  expect(await siteAccount()).toBeNull()
  state.activeOwner = null
  expect(await siteAccount()).toBeNull()
  expect(state.load).toHaveBeenCalledTimes(1)
})
