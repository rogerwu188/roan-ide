import { afterEach, describe, expect, it, vi } from 'vitest'

vi.mock('../profile-index-store', () => ({
  ensureActiveRoanProfile: () => ({ profile: { cloud: { userId: 'usr_1' } } })
}))
vi.mock('../cloud-session/profile-cloud-session-refresh', () => ({
  runWithFreshRoanCloudSession: async (
    _config: unknown,
    _active: unknown,
    _path: string,
    operation: (session: unknown) => Promise<unknown>
  ) => ({
    status: 'ok',
    value: await operation({ accessToken: 'access-1', capabilities: {} })
  })
}))

import { installFakeAppEnvironment } from '../../../../config/scripts/test-runtime/environment/vitest-host-ports-setup'
import { setMainHttpClient } from '../../network/http-client'
import {
  acceptedTicketUrl,
  CLOUD_CONSOLE_TICKET_PATH,
  openRoanCloudConsole
} from './cloud-console-link'

describe('acceptedTicketUrl', () => {
  const allowed = ['https://console.ide.roan.example.com', 'https://agents.roan.example.com']

  it('opens a ticket URL only on an allowed origin, without credentials, over http(s)', () => {
    const ticket = 'https://console.ide.roan.example.com/console/ticket?t=abc'
    expect(acceptedTicketUrl(ticket, allowed)).toBe(ticket)
    expect(acceptedTicketUrl('https://console.ide.roan.example.com.evil.test/console', allowed)).toBeNull()
    expect(acceptedTicketUrl('https://evil.test/?u=https://console.ide.roan.example.com', allowed)).toBeNull()
    expect(acceptedTicketUrl('https://user:pw@console.ide.roan.example.com/console', allowed)).toBeNull()
    expect(acceptedTicketUrl('http://console.ide.roan.example.com/console', allowed)).toBeNull()
    expect(acceptedTicketUrl('javascript:alert(1)', allowed)).toBeNull()
    expect(acceptedTicketUrl('file:///etc/passwd', allowed)).toBeNull()
    expect(acceptedTicketUrl({ url: ticket }, allowed)).toBeNull()
    expect(acceptedTicketUrl('not a url', allowed)).toBeNull()
  })
})

describe('openRoanCloudConsole', () => {
  afterEach(() => {
    setMainHttpClient(null)
    installFakeAppEnvironment()
  })

  it("mints the ticket through the app's session fetch by default", async () => {
    const sessionFetch = vi.fn(async (url: string) => {
      const ticketUrl = new URL('/console/ticket?t=abc', url).toString()
      return new Response(JSON.stringify({ url: ticketUrl }))
    })
    installFakeAppEnvironment({ isPackaged: () => true })
    setMainHttpClient({ fetch: sessionFetch, proxySession: () => null })
    const openBrowser = vi.fn(async () => undefined)
    await expect(openRoanCloudConsole('/tmp/roan', 'home', openBrowser)).resolves.toEqual({
      status: 'opened',
      signedIn: true
    })
    expect(sessionFetch).toHaveBeenCalledWith(
      expect.stringContaining(CLOUD_CONSOLE_TICKET_PATH),
      expect.objectContaining({ method: 'POST', credentials: 'omit' })
    )
  })
})
