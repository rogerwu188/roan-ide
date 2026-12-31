import { afterEach, expect, it, vi } from 'vitest'
import { findRoanSites } from './roan-sites'

afterEach(() => vi.unstubAllGlobals())

const alpha = { name: 'Alpha', url: 'https://alpha.example' }
const beta = { name: 'Beta', url: 'https://beta.example' }

it.each([[], [alpha], [alpha, beta]].map((sites) => ({ sites })))(
  'returns the available choices for $sites',
  async ({ sites }) => {
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      expect(url).toBe('http://127.0.0.1:8787/v1/ide/find-site')
      expect(new Headers(init.headers).has('authorization')).toBe(false)
      expect(init.redirect).toBe('error')
      expect(init.body).toBe('{"email":"member@example.org"}')
      return Response.json({ sites })
    })
    expect(await findRoanSites(' member@example.org ')).toEqual({ kind: 'found', sites })
  }
)

it('rejects unsafe origins and collapses duplicate sites', async () => {
  vi.stubGlobal('fetch', async () =>
    Response.json({
      sites: [
        alpha,
        { ...alpha, url: `${alpha.url}/` },
        { url: 'http://bad.example' },
        { url: 'https://u:p@bad.example' }
      ]
    })
  )
  expect(await findRoanSites('member@example.org')).toEqual({ kind: 'found', sites: [alpha] })
})

it('allows manual entry when discovery is absent or timed out, and distinguishes throttling', async () => {
  vi.stubGlobal('fetch', async () => new Response('', { status: 404 }))
  expect(await findRoanSites('member@example.org')).toEqual({ kind: 'manual' })
  vi.stubGlobal('fetch', async () => {
    throw new DOMException('timeout', 'TimeoutError')
  })
  expect(await findRoanSites('member@example.org')).toEqual({ kind: 'manual' })
  vi.stubGlobal('fetch', async () => new Response('', { status: 429 }))
  expect(await findRoanSites('member@example.org')).toEqual({ kind: 'limited' })
})
