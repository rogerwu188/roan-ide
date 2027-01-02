// @vitest-environment happy-dom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { rememberChatSite, setChatAuth, useOtherChatSite } from './chat-site'

afterEach(() => {
  cleanup()
  setChatAuth(null)
})

it('updates the site notice when the binding arrives and when the owner changes', () => {
  const status = {
    configured: true,
    source: 'env' as const,
    keyPrefix: null,
    baseUrl: 'https://example.test',
    me: {},
    reviewOwner: 'alice'
  }
  setChatAuth(status)
  const { result } = renderHook(() => useOtherChatSite('site-test-chat'))
  expect(result.current).toBeUndefined()
  act(() => rememberChatSite('site-test-chat', { owner: 'bob', name: 'Garden' }))
  expect(result.current).toBe('Garden')
  act(() => setChatAuth({ ...status, reviewOwner: 'bob' }))
  expect(result.current).toBeUndefined()
})
