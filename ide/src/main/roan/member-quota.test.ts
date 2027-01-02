import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { installRoanSiteProvider } from './roan-service-site'
import { getMemberQuota } from './member-quota'

const regular = {
  enabled: true,
  unlimited: false,
  price_basis: 'official',
  limit_usd: '50.00',
  used_usd: '31.42',
  remaining_usd: '18.58',
  state: 'ok'
}
const exhausted = { ...regular, used_usd: '51.20', remaining_usd: '0.00', state: 'exhausted' }
let site = 'https://first.example'
let member = 0
let owner: string
let answer: () => Response | Promise<Response>
let reads = 0

beforeEach(() => {
  vi.useFakeTimers()
  owner = String(++member)
  site = 'https://first.example'
  reads = 0
  installRoanSiteProvider({
    current: () => ({ baseUrl: site, activeOwner: owner }),
    credential: async () => ({ key: 'test-member' })
  })
  answer = () => Response.json(regular)
  vi.stubGlobal('fetch', (url: URL, init: RequestInit) => {
    if (
      url.href !== `${site}/v1/me/quota` ||
      new Headers(init.headers).get('Authorization') !== 'Bearer test-member' ||
      init.redirect !== 'error'
    ) {
      throw new Error('Invalid site request')
    }
    reads++
    return answer()
  })
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

async function read(value?: unknown) {
  if (value) {
    answer = () => Response.json(value)
  }
  return (await getMemberQuota(owner))?.quota
}

it('uses the official remaining amount for both providers and concurrent windows', async () => {
  const results = await Promise.all([read(), read()])
  expect(results).toEqual([
    { remaining: '18.58', state: 'ok' },
    { remaining: '18.58', state: 'ok' }
  ])
  expect(reads).toBe(1)
})

it('shows the remaining cents near the limit', async () => {
  expect(
    await read({ ...regular, used_usd: '49.99', remaining_usd: '0.01', state: 'low' })
  ).toEqual({ remaining: '0.01', state: 'low' })
})

it('shows zero for an overrun', async () => {
  expect(await read(exhausted)).toEqual({ remaining: '0.00', state: 'exhausted' })
})

it.each([
  [
    'unlimited',
    () =>
      Response.json({
        ...regular,
        unlimited: true,
        limit_usd: null,
        remaining_usd: null,
        state: 'unlimited'
      }),
    { state: 'unlimited', used: '31.42' }
  ],
  ['disabled', () => Response.json({ enabled: false }), { state: 'disabled' }],
  ['legacy site', () => new Response(null, { status: 404 }), { state: 'disabled' }]
] as const)('replaces an old balance for %s', async (_, respond, state) => {
  expect(await read()).toBeTruthy()
  vi.advanceTimersByTime(30_000)
  answer = respond
  expect(await read()).toEqual(state)
})

it('keeps the last number on a failed or malformed read', async () => {
  const previous = await read()
  for (const respond of [
    () => new Response(null, { status: 503 }),
    () => Response.json({}),
    () => Promise.reject(new Error('offline'))
  ]) {
    answer = respond
    vi.advanceTimersByTime(30_000)
    expect(await read()).toEqual(previous)
  }
  expect(reads).toBe(4)
})

it('refreshes after a top-up without a new login, at most once per 30 seconds', async () => {
  await read(exhausted)
  vi.advanceTimersByTime(29_999)
  expect(await read(regular)).toMatchObject({ remaining: '0.00' })
  vi.advanceTimersByTime(1)
  expect(await read()).toMatchObject({ remaining: '18.58' })
  expect(reads).toBe(2)
})

it('discards a late response when the account or site changes', async () => {
  const old = owner
  answer = () => {
    site = 'https://second.example'
    return Response.json(regular)
  }
  expect(await read()).toBeUndefined()
  expect(await read(exhausted)).toEqual({ remaining: '0.00', state: 'exhausted' })
  owner = 'different'
  expect(await getMemberQuota(old)).toBeNull()
  answer = () => new Response(null, { status: 503 })
  expect(await read()).toBeNull()
})

it('copies the site totals and per-vendor amounts even if rounded rows differ from the total', async () => {
  expect(
    await read({
      ...regular,
      by_vendor: [
        { vendor: 'claude', usd: '21.10' },
        { vendor: 'gpt', usd: '10.31' },
        { vendor: 'other', usd: '0.02' }
      ]
    })
  ).toEqual({
    remaining: '18.58',
    state: 'ok',
    details: { limit: '50.00', used: '31.42', claude: '21.10', gpt: '10.31', other: '0.02' }
  })
  vi.advanceTimersByTime(30_000)
  expect(await read({ ...regular, by_vendor: [{ vendor: 'claude', usd: '31.42' }] })).toMatchObject(
    { details: { limit: '50.00', used: '31.42', claude: '31.42', gpt: '0.00' } }
  )
})

it('refreshes immediately when two chats finish during an older read and shares the new snapshot', async () => {
  const first = Promise.withResolvers<Response>()
  answer = () => first.promise
  const opening = getMemberQuota(owner)
  await vi.advanceTimersByTimeAsync(5)
  const claude = getMemberQuota(owner, true)
  const gpt = getMemberQuota(owner, true)
  answer = () => Response.json(exhausted)
  first.resolve(Response.json(regular))
  expect(await opening).toMatchObject({ quota: { remaining: '18.58' } })
  for (const result of await Promise.all([claude, gpt])) {
    expect(result).toMatchObject({ quota: { remaining: '0.00' } })
  }
  expect(reads).toBe(2)
  answer = () => Response.json(regular)
  expect(await getMemberQuota(owner, true)).toMatchObject({ quota: { remaining: '18.58' } })
  expect(reads).toBe(3)
})

it('counts consecutive failures, never reads one as unlimited, and starts over after a success', async () => {
  answer = () => new Response(null, { status: 503 })
  expect(await getMemberQuota(owner)).toMatchObject({ quota: null, failures: 1 })
  vi.advanceTimersByTime(30_000)
  answer = () => Response.json({ enabled: true })
  expect(await getMemberQuota(owner)).toMatchObject({ quota: null, failures: 2 })
  answer = () => Response.json(regular)
  expect(await getMemberQuota(owner, true)).toMatchObject({
    quota: { remaining: '18.58' },
    failures: 0
  })
})

it('reads once when several windows report the same finished turn', async () => {
  const response = Promise.withResolvers<Response>()
  answer = () => response.promise
  const first = getMemberQuota(owner, true)
  await vi.advanceTimersByTimeAsync(20)
  const second = getMemberQuota(owner, true)
  response.resolve(Response.json(regular))
  expect(await second).toEqual(await first)
  expect(reads).toBe(1)
})
