import type * as fs from 'node:fs'
import { randomUUID } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { requireRoanNativeExecution } from './roan-execution'
import {
  changeNativeExecution,
  resetNativeExecution,
  executionSettings
} from './roan-execution-session'
import { writeRoanSettings } from './roan-settings'
import { getRoanAuthStatus } from './roan-auth-status'
import { roanBaseUrl, submitTask } from './roan-client'
import { processCallback } from './roan-auth-flow'
import {
  cancelRoanWebAuth,
  consumeRoanWebAuthResult,
  handleRoanLoginDeepLink,
  parseRoanLoginServer,
  startRoanWebAuth
} from './roan-web-auth'

const mock = vi.hoisted(() => ({
  key: '',
  /** 凭据签发服务器；null 表示任何服务器都能读到（旧测试的默认行为）。 */
  keyServer: null as string | null,
  beforeSave: null as (() => Promise<void>) | null,
  email: 'test@example.invalid',
  role: undefined as string | undefined,
  files: new Map<string, string>()
}))

vi.mock('electron', () => ({
  app: { getPath: () => 'memory' },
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

beforeEach(() => {
  mock.key = randomUUID()
  mock.keyServer = null
  mock.beforeSave = null
  mock.role = undefined
  mock.files.clear()
  vi.stubEnv('ROAN_SCHEDULER_URL', '')
  vi.stubEnv('ROAN_WEB_AUTH_NO_BROWSER', '1')
})
afterEach(async () => {
  resetNativeExecution()
  await cancelRoanWebAuth()
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
})

it('a login deep link cannot change the destination of the active credential', async () => {
  const destinations: string[] = []
  vi.stubGlobal('fetch', async (url: string) => {
    destinations.push(new URL(url).origin)
    return Response.json({ via: 'client', role: 'member', name: 'Tester' })
  })
  const issuer = roanBaseUrl()
  mock.keyServer = issuer
  expect(await handleRoanLoginDeepLink('roan://login?server=second.roan.example.com')).toBe('started')
  await getRoanAuthStatus()
  await cancelRoanWebAuth()
  await getRoanAuthStatus()
  expect(destinations).toEqual([issuer, issuer])
  expect(roanBaseUrl()).toBe(issuer)
})

describe('roan://login deep link', () => {
  const started: string[] = []
  beforeEach(() => {
    started.length = 0
    vi.stubGlobal('fetch', async (url: string) => {
      started.push(new URL(url).origin)
      return Response.json({ name: 'Tester', role: 'admin', email: mock.email })
    })
  })

  it('only focuses when the server is missing, cleartext or not allow-listed', async () => {
    mock.keyServer = roanBaseUrl()
    consumeRoanWebAuthResult()
    for (const link of [
      'roan://login',
      'roan://login?server=http%3A%2F%2Fagents.roan.example.com',
      'roan://login?server=https%3A%2F%2Fevil.example',
      'roan://login?server=https%3A%2F%2Fevilroan.example.com',
      'roan://login?server=http%3A%2F%2F127.0.0.1%3A8787'
    ]) {
      expect(await handleRoanLoginDeepLink(link)).toBe('focus')
    }
    expect(consumeRoanWebAuthResult()).toBeNull()
    expect(started).toEqual([])
  })

  it('starts web authorization for an allow-listed server the IDE is not signed in to', async () => {
    mock.keyServer = roanBaseUrl()
    expect(
      await handleRoanLoginDeepLink('roan://login?server=https%3A%2F%2Fmirror.roan.example.com')
    ).toBe('started')
    expect(pendingAuthServer()).toBe('https://mirror.roan.example.com')
    // 授权完成前不切换服务器。
    expect(roanBaseUrl()).toBe('https://agents.roan.example.com')
  })

  it('only focuses when already signed in to that server', async () => {
    mock.keyServer = roanBaseUrl()
    expect(
      await handleRoanLoginDeepLink(`roan://login?server=${encodeURIComponent(roanBaseUrl())}`)
    ).toBe('already-connected')
    expect(started).toEqual([roanBaseUrl()])
  })

  it('switches to a saved, signed-in server outside roan.example.com', async () => {
    const saved = 'https://ar.corp.example'
    mock.keyServer = saved
    expect(await handleRoanLoginDeepLink(`roan://login?server=${encodeURIComponent(saved)}`)).toBe(
      'switched'
    )
    expect(roanBaseUrl()).toBe(saved)
  })

  it('ignores a server pinned away by ROAN_SCHEDULER_URL', async () => {
    vi.stubEnv('ROAN_SCHEDULER_URL', 'https://pinned.roan.example.com')
    expect(
      await handleRoanLoginDeepLink('roan://login?server=https%3A%2F%2Fmirror.roan.example.com')
    ).toBe('focus')
  })
})

/** 正在进行的网页授权所针对的服务器（主进程把会话持久化到 userData）。 */
function pendingAuthServer(): string | undefined {
  const raw = [...mock.files.entries()].find(([path]) =>
    path.endsWith('roan-web-auth-pending.json')
  )?.[1]
  return raw ? (JSON.parse(raw) as { baseUrl?: string }).baseUrl : undefined
}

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
  expect(executionSettings().roanPoolClaudeEnabled).toBe(false)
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
    await vi.advanceTimersByTimeAsync(4_000)
    expect(await attempt).toMatchObject({ me: null, localExecutionEnabled: false })
    late.resolve(admin())
    await vi.runAllTimersAsync()
    expect(executionSettings().localExecutionEnabled).toBe(false)
  } finally {
    vi.useRealTimers()
  }
})
