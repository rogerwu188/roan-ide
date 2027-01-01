import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { installRoanSiteProvider } from './roan-service-site'
import { loadRoanKey } from './roan-keychain'
import type * as fs from 'node:fs'
import { randomUUID } from 'node:crypto'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { liveAccess } from './live/live-client'
import { liveChannelUrl } from './live/live-protocol'
import { requireRoanNativeExecution } from './roan-execution'
import {
  changeNativeExecution,
  resetNativeExecution,
  executionSettings
} from './roan-execution-session'
import { readAccountSettings, writeRoanSettings } from './roan-settings'
import { getRoanAuthStatus } from './roan-auth-status'
import { roanBaseUrl, submitTask } from './roan-client'
import { consumeLoginSite } from './roan-auth-links'
import { processCallback } from './roan-auth-flow'
import {
  cancelRoanWebAuth,
  handleRoanLoginDeepLink,
  parseRoanLoginServer,
  startRoanWebAuth
} from './roan-web-auth'

const mock = vi.hoisted(() => ({
  dir: '',
  key: '',
  /** 凭据签发服务器；null 表示任何服务器都能读到（旧测试的默认行为）。 */
  keyServer: null as string | null,
  beforeSave: null as (() => Promise<void>) | null,
  email: 'test@example.invalid',
  role: undefined as string | undefined,
  files: new Map<string, string>()
}))

vi.mock('electron', () => ({
  shell: { openExternal: vi.fn() },
  app: { getPath: () => mock.dir },
  BrowserWindow: { getAllWindows: () => [] }
}))
vi.mock('node:fs', async (importOriginal) => ({
  ...(await importOriginal<typeof fs>()),
  readFileSync: (path: string) => mock.files.get(path),
  writeFileSync: (path: string, contents: string) => mock.files.set(path, contents),
  unlinkSync: (path: string) => mock.files.delete(path),
  mkdirSync: () => undefined
}))
vi.mock('./roan-keychain', () => ({
  saveRoanKey: async ({ key }: { key: string }) => {
    await mock.beforeSave?.()
    mock.key = key
  },
  deleteRoanKey: async () => {
    mock.key = ''
  },
  loadRoanKey: async (baseUrl?: string) =>
    mock.keyServer && baseUrl !== mock.keyServer
      ? { source: 'none', key: null }
      : { source: 'keychain', key: mock.key, email: mock.email, role: mock.role },
  redactKey: () => 'unavailable'
}))

beforeEach(async () => {
  mock.dir = await mkdtemp(join(tmpdir(), 'roan-auth-'))
  installRoanSiteProvider({ current: readAccountSettings, credential: loadRoanKey })
  mock.key = randomUUID()
  mock.keyServer = null
  mock.beforeSave = null
  mock.role = undefined
  mock.files.clear()
  vi.stubEnv('ROAN_SCHEDULER_URL', '')
})
afterEach(async () => {
  resetNativeExecution()
  await cancelRoanWebAuth()
  await rm(mock.dir, { recursive: true, force: true })
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
})

it.each([
  [404, 'tasks'],
  [401, 'live'],
  [403, 'live'],
  [503, 'live']
] as const)(
  'only a missing endpoint permits the workspace task transport (%i)',
  async (status, mode) => {
    vi.stubGlobal('fetch', async (url: string) =>
      new URL(url).pathname === '/v1/me'
        ? Response.json({ name: 'Tester', email: mock.email, task_v1: true })
        : Response.json({}, { status })
    )
    const client = await liveAccess()
    expect(await client.support()).toEqual({ mode, providers: ['claude', 'codex'] })
  }
)

it.each(['https://mirror.roan.example.com', 'https://compute.example.invalid:9443'])(
  'keeps live credentials and cleanup on the signed-in site %s',
  async (site) => {
    const other = 'https://different.example.invalid'
    mock.keyServer = site
    writeRoanSettings({ baseUrl: site })
    const requests: string[] = []
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      if (new URL(url).pathname === '/v1/ide/site') {
        expect(url).toBe(`${site}/v1/ide/site`)
        expect(new Headers(init.headers).has('authorization')).toBe(false)
        return Response.json({ name: 'Test site' })
      }
      requests.push([init.method, url].join(' '))
      expect(new Headers(init.headers).get('Authorization')).toBe(`Bearer ${mock.key}`)
      expect(init.redirect).toBe('error')
      switch (new URL(url).pathname) {
        case '/v1/me':
          return Response.json({ name: 'Tester', role: 'member', email: mock.email, live_v1: true })
        case '/v1/me/live':
          return Response.json({
            available: true,
            adapters: [{ adapter: 'codex', models: ['fictional'] }]
          })
        case '/v1/live':
          return Response.json({ id: 'test', channel: `${other}/v1/live/test/channel` })
        default:
          return Response.json({})
      }
    })

    const client = await liveAccess()
    expect(await client.support()).toEqual({ mode: 'live', providers: ['codex'] })
    await expect(client.start({ adapter: 'codex', sessionId: 'desktop' })).rejects.toThrow(
      'Invalid live channel address'
    )
    writeRoanSettings({ baseUrl: other })
    await expect(client.catalog('codex')).rejects.toThrow()
    expect(requests).toEqual([
      `GET ${site}/v1/me`,
      `GET ${site}/v1/me/live`,
      `GET ${site}/v1/me/live`,
      `POST ${site}/v1/live`,
      `DELETE ${site}/v1/live/test`
    ])
  }
)

it('only allows the live session channel on the original host, port and secure transport', () => {
  const site = 'https://customer.example.invalid:9443'
  const path = '/v1/live/test/channel'
  expect(liveChannelUrl(site, 'test', path).href).toBe(site + path)
  expect(liveChannelUrl(site, 'test', `wss://customer.example.invalid:9443${path}`).href).toBe(
    site + path
  )
  for (const url of [
    `ws://customer.example.invalid:9443${path}`,
    `https://customer.example.invalid${path}`,
    `//mirror.example.invalid${path}`,
    `https://user@customer.example.invalid:9443${path}`,
    `${path}?token=should-not-appear`,
    '/v1/live/another/channel'
  ]) {
    expect(() => liveChannelUrl(site, 'test', url)).toThrow('Invalid live channel address')
  }
})

it('a login deep link cannot change the destination of the active credential', async () => {
  const destinations: string[] = []
  vi.stubGlobal('fetch', async (url: string) => {
    if (new URL(url).pathname === '/v1/ide/site') {
      return Response.json({ name: 'Test site' })
    }
    destinations.push(new URL(url).origin)
    return Response.json({ via: 'client', role: 'member', name: 'Tester', live_v1: true })
  })
  const issuer = roanBaseUrl()
  mock.keyServer = issuer
  expect(await handleRoanLoginDeepLink('roan://login?server=https://second.roan.example.com')).toBe(
    'confirm'
  )
  expect(consumeLoginSite()).toBe('https://second.roan.example.com')
  await getRoanAuthStatus()
  await cancelRoanWebAuth()
  await getRoanAuthStatus()
  expect(destinations).toEqual([issuer, issuer])
  expect(roanBaseUrl()).toBe(issuer)
})

it('a link selects a site without contacting it, changing the account or starting authorization', async () => {
  const current = roanBaseUrl()
  const requests: string[] = []
  vi.stubGlobal('fetch', async (url: string) => {
    requests.push(url)
    return Response.json({ name: 'Demo' })
  })
  for (const server of [
    'https://mirror.roan.example.com',
    'https://self.example',
    'https://agents.roan.example.com'
  ]) {
    mock.keyServer = server
    expect(await handleRoanLoginDeepLink(`roan://login?server=${encodeURIComponent(server)}`)).toBe(
      'confirm'
    )
    expect(consumeLoginSite()).toBe(server)
    expect(consumeLoginSite()).toBeNull()
    expect(roanBaseUrl()).toBe(current)
  }
  expect(requests).toEqual([])
  expect(mock.files.size).toBe(0)
  vi.stubEnv('ROAN_SCHEDULER_URL', 'https://pinned.roan.example.com')
  expect(await handleRoanLoginDeepLink('roan://login?server=https://other.example')).toBe('focus')
  expect(consumeLoginSite()).toBeNull()
})

it('prepopulates the email but rejects a different issuer before using its key', async () => {
  const next = await startRoanWebAuth('https://a.example', { email: 'one+two@example.org' })
  const params = new URL(next.url!).searchParams
  expect(params.get('email')).toBe('one+two@example.org')
  const requested: string[] = []
  vi.stubGlobal('fetch', async (url: string) => {
    requested.push(url)
    return Response.json({ key: 'wrong', base_url: 'https://b.example' })
  })
  expect(
    await processCallback({ code: 'eci_demo', state: params.get('state')!, error: '' })
  ).toMatchObject({ ok: false, errorCode: 'ISSUER_MISMATCH' })
  expect(requested).toEqual(['https://a.example/v1/connect/ide/exchange'])
})

async function switchServer(profile: () => Promise<Response>) {
  const next = await startRoanWebAuth('https://second.example.invalid')
  if (!next.url) {
    throw new Error('Failed to start browser authorization')
  }
  const state = new URL(next.url).searchParams.get('state') ?? ''
  vi.stubGlobal('fetch', async (url: string) =>
    new URL(url).pathname === '/v1/connect/ide/exchange'
      ? Response.json({ key: randomUUID(), role: 'admin', email: mock.email })
      : profile()
  )
  return processCallback({ state, code: `eci_${randomUUID()}`, error: '' })
}

it('preserves the active session when the new server cannot confirm the identity', async () => {
  const previous = mock.key
  const issuer = roanBaseUrl()
  const result = await switchServer(async () => new Response(null, { status: 401 }))
  expect(result.ok).toBe(false)
  expect(mock.key === previous).toBe(true)
  expect(roanBaseUrl()).toBe(issuer)
})

it('can cancel a pending profile lookup without losing the active session', async () => {
  const previous = mock.key
  const issuer = roanBaseUrl()
  const result = await switchServer(async () => {
    await cancelRoanWebAuth()
    return Response.json({ name: 'Tester' })
  })
  expect(result.ok).toBe(false)
  expect(mock.key === previous).toBe(true)
  expect(roanBaseUrl()).toBe(issuer)
})

it('serializes cancellation with the final keychain write', async () => {
  const entered = Promise.withResolvers<void>()
  const proceed = Promise.withResolvers<void>()
  mock.beforeSave = () => {
    entered.resolve()
    return proceed.promise
  }
  const result = switchServer(async () => Response.json({ name: 'Tester' }))
  await entered.promise
  const cancellation = cancelRoanWebAuth()
  proceed.resolve()
  expect((await result).ok).toBe(true)
  expect((await cancellation).ok).toBe(false)
  expect(Boolean(mock.key)).toBe(true)
  expect(roanBaseUrl()).toBe('https://second.example.invalid')
})

it('rejects credentials, query strings and any cleartext server in login links', () => {
  for (const server of [
    'https://user@host.invalid',
    'https://host.invalid/?a=b',
    'http://host.invalid',
    'http://127.0.0.1:8787'
  ]) {
    expect(parseRoanLoginServer(`roan://login?server=${encodeURIComponent(server)}`)).toBeNull()
  }
})

it('does not promote a member from an old keychain role', async () => {
  vi.stubGlobal('fetch', async () =>
    Response.json({
      name: 'Tester',
      via: 'client',
      role: 'member',
      role_label: '成员',
      email: null
    })
  )
  mock.role = 'admin'
  const member = await getRoanAuthStatus()
  expect(member.me?.email).toBe(mock.email)
  expect(member.me?.role).toBe('member')
  expect(member.localExecutionEnabled).toBe(false)
  expect(JSON.stringify(member).includes(mock.key)).toBe(false)
})

it('requires a live admin, a session opt-in and explicit personal quota consent', async () => {
  let role = 'member'
  vi.stubGlobal('fetch', async () => Response.json({ name: 'Tester', role, email: mock.email }))
  writeRoanSettings({ localExecutionEnabled: true, roanPoolClaudeEnabled: true })
  expect(executionSettings().localExecutionEnabled).toBe(false)
  expect(executionSettings().roanPoolClaudeEnabled).toBe(true)
  expect(executionSettings().roanPoolCodexEnabled).toBe(true)
  const member = await getRoanAuthStatus()
  expect(() => changeNativeExecution(member, true)).toThrow()
  role = 'admin'
  const admin = await getRoanAuthStatus()
  await expect(requireRoanNativeExecution('claude')).rejects.toThrow()
  changeNativeExecution(admin, true)
  await expect(requireRoanNativeExecution('claude', async () => false)).rejects.toThrow()
  await expect(requireRoanNativeExecution('codex', async () => false)).rejects.toThrow()
  const personalTurn = await requireRoanNativeExecution('codex', async () => true)
  await personalTurn()
  expect(executionSettings().roanPoolClaudeEnabled).toBe(false)
  expect(executionSettings().roanPoolCodexEnabled).toBe(false)
  role = 'member'
  await expect(personalTurn()).rejects.toThrow()
  role = 'admin'
  expect((await getRoanAuthStatus()).localExecutionEnabled).toBe(false)
})

it('cannot carry an outstanding approval into another login', async () => {
  vi.stubGlobal('fetch', async () => Response.json({ name: 'Tester', role: 'admin' }))
  const admin = await getRoanAuthStatus()
  changeNativeExecution(admin, true)
  await expect(
    requireRoanNativeExecution('personal', async () => {
      resetNativeExecution()
      changeNativeExecution(admin, true)
      return true
    })
  ).rejects.toThrow()
  await expect(requireRoanNativeExecution('personal', async () => false)).rejects.toThrow()
})

it('rejects a draft from the previous server or account before dispatch', async () => {
  vi.stubGlobal('fetch', async () =>
    Response.json({ name: 'Tester', role: 'admin', email: mock.email })
  )
  const { reviewOwner, me } = await getRoanAuthStatus()
  expect(me?.role).toBe('admin')
  expect(reviewOwner).toBeTruthy()
  const input = { prompt: 'Review', project: 'site', continueFrom: 'a', expectedOwner: reviewOwner }
  const previous = mock.email
  try {
    mock.email = 'second@example.invalid'
    expect((await submitTask(input)).errorCode).toBe('ROAN_ACCOUNT_CHANGED')
    mock.email = previous
    vi.stubEnv('ROAN_SCHEDULER_URL', 'https://second.example.invalid')
    expect((await submitTask(input)).errorCode).toBe('ROAN_ACCOUNT_CHANGED')
  } finally {
    mock.email = previous
  }
})

it('suspends an opted-in admin during an outage and only restores the same verified identity', async () => {
  let response = () => Response.json({ name: 'Tester', role: 'admin' })
  vi.stubGlobal('fetch', async () => response())
  changeNativeExecution(await getRoanAuthStatus(), true)
  const oldTurn = await requireRoanNativeExecution('personal', async () => true)
  response = () => new Response(null, { status: 503 })
  await expect(oldTurn()).rejects.toThrow()
  expect(executionSettings().localExecutionEnabled).toBe(false)
  await expect(requireRoanNativeExecution('session')).rejects.toThrow()
  response = () => Response.json({ name: 'Tester', role: 'admin' })
  expect((await getRoanAuthStatus()).localExecutionEnabled).toBe(true)
  response = () => {
    throw new Error('offline')
  }
  await expect(oldTurn()).rejects.toThrow()
  response = () => Response.json({ name: 'Tester', role: 'member' })
  expect((await getRoanAuthStatus()).localExecutionEnabled).toBe(false)
  response = () => Response.json({ name: 'Tester', role: 'admin' })
  const admin = await getRoanAuthStatus()
  expect(admin.localExecutionEnabled).toBe(false)
  changeNativeExecution(admin, true)
  await expect(oldTurn()).rejects.toThrow()
})

it('bounds an unresponsive identity check and discards a late admin reply', async () => {
  vi.useFakeTimers()
  try {
    const admin = () => Response.json({ name: 'Tester', role: 'admin' })
    vi.stubGlobal('fetch', async () => admin())
    changeNativeExecution(await getRoanAuthStatus(), true)
    const late = Promise.withResolvers<Response>()
    vi.stubGlobal('fetch', () => late.promise)
    const attempt = getRoanAuthStatus()
    await vi.advanceTimersByTimeAsync(12_000)
    expect(await attempt).toMatchObject({ me: null, localExecutionEnabled: false })
    late.resolve(admin())
    await vi.runAllTimersAsync()
    expect(executionSettings().localExecutionEnabled).toBe(false)
  } finally {
    vi.useRealTimers()
  }
})

it('admits live sessions without granting a member a personal process and revokes stale grants', async () => {
  let identity = { name: 'Lin', role: 'member', live_v1: true }
  vi.stubGlobal('fetch', async () => Response.json(identity))
  const consent = async () => {
    throw new Error('unexpected personal consent')
  }
  const verify = await requireRoanNativeExecution('executor', consent)
  await verify()
  await requireRoanNativeExecution('session', consent)
  for (const channel of ['personal', 'claude', 'codex'] as const) {
    await expect(requireRoanNativeExecution(channel, consent)).rejects.toThrow()
  }
  expect(executionSettings().localExecutionEnabled).toBe(false)
  identity = { ...identity, name: 'Sam' }
  await expect(verify()).rejects.toThrow()
  identity = { ...identity, name: 'Lin', live_v1: false }
  await expect(verify()).rejects.toThrow()
  await expect(requireRoanNativeExecution('executor', consent)).rejects.toThrow()
  identity.live_v1 = true
  const beforeSignOut = await requireRoanNativeExecution('session', consent)
  resetNativeExecution()
  await expect(beforeSignOut()).rejects.toThrow()
})

it.each([
  [true, true],
  [true, false],
  [false, true],
  [false, false]
])(
  'discovers live=%s and tasks=%s for a site with an older identity response',
  async (live, tasks) => {
    vi.stubGlobal('fetch', async (url: string) => {
      const path = new URL(url).pathname
      if (path === '/v1/me') {
        return Response.json({ name: 'Taylor', role: 'member' })
      }
      if (path === '/v1/me/live' && live) {
        return Response.json({
          available: true,
          adapters: [{ adapter: 'codex', models: ['sample'] }]
        })
      }
      if (path === '/v1/tasks' && tasks) {
        return Response.json({ tasks: [] })
      }
      return Response.json({}, { status: 404 })
    })
    const { canUsePoolExecutor, shouldUseTaskPoolChat } =
      await import('../../shared/roan/execution-policy')
    const status = await getRoanAuthStatus()
    expect(canUsePoolExecutor(status)).toBe(live || tasks)
    expect(shouldUseTaskPoolChat(status)).toBe(tasks && !live)
    expect(canUsePoolExecutor({ ...status, configured: false })).toBe(false)
    expect(canUsePoolExecutor({ ...status, errorCode: 'UNAUTHORIZED' })).toBe(false)
    const access = expect(requireRoanNativeExecution('pool'))
    await (live ? access.resolves.toBeTypeOf('function') : access.rejects.toThrow())
  }
)

it.each(['claude_code', 'codex'] as const)(
  'starts %s with the signed-in site model and no local model, key or MCP settings',
  async (adapter) => {
    const site = 'https://member.example.invalid'
    writeRoanSettings({ baseUrl: site })
    const launches: unknown[] = []
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      const { origin, pathname } = new URL(url)
      expect(origin).toBe(site)
      if (pathname === '/v1/me') {
        return Response.json({ name: 'Lee', email: mock.email, role: 'member', task_v1: true })
      }
      if (pathname === '/v1/me/live') {
        return Response.json({
          available: true,
          adapters: [
            { adapter, models: ['first', 'chosen'], default_model: 'chosen', efforts: ['low'] }
          ]
        })
      }
      if (pathname === '/v1/live') {
        launches.push(JSON.parse(String(init.body)))
        // Stop at the HTTP boundary, before saving any live ids to the user profile.
        return Response.json({ error: 'rejected' }, { status: 400 })
      }
      return Response.json({}, { status: 404 })
    })
    expect((await getRoanAuthStatus()).me?.live_v1).toBe(true)
    const client = await liveAccess()
    const input = { adapter, sessionId: 'fresh' }
    await expect(client.start(input)).rejects.toThrow()
    await expect(
      client.start({ ...input, model: 'old-local', effort: 'unsupported' })
    ).rejects.toThrow()
    await expect(client.start({ ...input, model: 'first', effort: 'low' })).rejects.toThrow()
    expect(launches).toEqual([
      { adapter, model: 'chosen', idempotency_key: expect.any(String) },
      { adapter, model: 'chosen', idempotency_key: expect.any(String) },
      { adapter, model: 'first', effort: 'low', idempotency_key: expect.any(String) }
    ])
  }
)

it('reuses one live request across a lost response and a recovering site', async () => {
  const creates: string[] = []
  let discoveries = 0
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    switch (new URL(url).pathname) {
      case '/v1/me':
        return Response.json({ name: 'Tester', email: mock.email, live_v1: true })
      case '/v1/me/live':
        if (!discoveries++) {
          return Response.json({}, { status: 503 })
        }
        return Response.json({
          available: true,
          adapters: [{ adapter: 'codex', models: ['fictional'] }]
        })
      case '/v1/live':
        creates.push(String(init.body))
        if (creates.length === 1) {
          throw new Error('lost response')
        }
        return Response.json({}, { status: creates.length === 2 ? 502 : 403 })
      default:
        return Response.json({})
    }
  })
  const client = await liveAccess()
  await expect(client.start({ adapter: 'codex', sessionId: 'desktop' })).rejects.toThrow()
  expect(discoveries).toBe(2)
  expect(creates).toHaveLength(3)
  expect(new Set(creates).size).toBe(1)
  expect(JSON.parse(creates[0]).idempotency_key).toBeTruthy()
})
