import { expect, it, vi } from 'vitest'
import { siteClientDocument } from './bot-tool-oauth-document'
const send = vi.hoisted(() => vi.fn())
vi.mock('../../network/http-client', () => ({ getMainHttpClient: () => ({ fetch: send }) }))
vi.mock('../../roan/roan-service-site', () => ({
  serviceSite: () => ({ baseUrl: 'https://demo.invalid' })
}))
vi.mock('./bot-tool-oauth', () => ({ BotToolSignInError: Error }))
const client_id = 'https://demo.invalid/docs/oauth/client-metadata.json'
const doc = {
  client_id,
  redirect_uris: ['http://127.0.0.1/callback'],
  token_endpoint_auth_method: 'none'
}
it('accepts a matching public site client without sending credentials', async () => {
  send.mockResolvedValueOnce(Response.json(doc))
  await expect(siteClientDocument()).resolves.toEqual({ client_id })
  expect(send).toHaveBeenCalledWith(
    client_id,
    expect.objectContaining({ credentials: 'omit', redirect: 'manual' })
  )
})
it.each([
  { client_id: 'https://other.invalid/' },
  { redirect_uris: [] },
  { token_endpoint_auth_method: 'client_secret_post' }
])('rejects unsuitable metadata %o', async (overrides) => {
  send.mockResolvedValueOnce(Response.json({ ...doc, ...overrides }))
  await expect(siteClientDocument()).rejects.toThrow('unsupported')
})
