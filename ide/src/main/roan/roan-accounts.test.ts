import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { installRoanSiteProvider, siteCredential } from './roan-service-site'
import { liveAccess } from './live/live-client'
import { readPool } from './roan-client'
import { bindLiveSite, liveChatSite, liveMapping } from './live/live-site'
import { getRoanAuthStatus } from './roan-auth-status'
import { switchRoanAccount } from './roan-auth-flow'
import { findRoanSites } from './roan-sites'
import { loadRoanKey, saveRoanKey, deleteRoanKey } from './roan-keychain'
import { reviewOwner } from './roan-review-comments'
import {
  activateAccount,
  readRoanSettings,
  readAccountSettings,
  writeRoanSettings,
  ROAN_SETTINGS_FILE
} from './roan-settings'
import {
  checkAttachmentForRemove,
  checkDraftForUpload,
  forgetAttachment,
  markDraftSubmitted,
  rememberAttachment
} from './roan-chat-drafts'
import { roanRequest } from './roan-http'

const state = vi.hoisted(() => ({ dir: '' }))
vi.mock('electron', () => ({
  app: { getPath: () => state.dir },
  BrowserWindow: { getAllWindows: () => [] },
  safeStorage: {
    isEncryptionAvailable: () => true,
    encryptString: (s: string) => Buffer.from(s),
    decryptString: (s: Buffer) => s.toString()
  }
}))

const email = 'demo@example.org'
const main = 'http://127.0.0.1:8787'
const mirror = 'https://mirror.example.org'
const member = (baseUrl: string, address = email) => ({
  baseUrl,
  email: address,
  owner: reviewOwner(baseUrl, address)!
})
const requests: [string, string | null][] = []
beforeEach(() => {
  state.dir = mkdtempSync(join(tmpdir(), 'roan-accounts-'))
  vi.stubEnv('ROAN_SCHEDULER_URL', '')
  vi.stubEnv('ROAN_TEST_KEY', '')
  vi.stubGlobal('process', Object.create(process, { platform: { value: 'linux' } }))
  requests.length = 0
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    const target = new URL(url)
    const auth = new Headers(init.headers).get('authorization')
    requests.push([target.origin, auth])
    if (target.pathname === '/v1/ide/site') {
      return Response.json({ name: 'Example' })
    }
    if (target.pathname === '/v1/ide/find-site') {
      return Response.json({
        sites: [
          { url: main, name: 'Main' },
          { url: mirror, name: 'Mirror' }
        ]
      })
    }
    return Response.json({
      name: 'Demo',
      task_v1: true,
      email: auth === 'Bearer another' ? 'another@example.org' : email
    })
  })
})
afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
  rmSync(state.dir, { recursive: true, force: true })
})

describe.each([main, mirror])('pool access at %s', (baseUrl) => {
  function legacyKey(key: string) {
    const stored = Buffer.from(JSON.stringify({ baseUrl, key })).toString('base64url')
    writeFileSync(join(state.dir, 'roan-scheduler-key.bin'), `roan-v1.${stored}`)
  }

  beforeEach(() => {
    installRoanSiteProvider({ current: readAccountSettings, credential: loadRoanKey })
    vi.stubEnv('ROAN_SCHEDULER_URL', baseUrl === main ? '' : baseUrl)
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      const { origin, pathname } = new URL(url)
      if (pathname === '/v1/ide/site') {
        return Response.json({ name: 'Example' })
      }
      const auth = new Headers(init.headers).get('authorization')
      requests.push([origin, auth])
      if (origin !== baseUrl || !auth) {
        return new Response(null, { status: 401 })
      }
      switch (pathname) {
        case '/v1/me':
          return Response.json({
            name: 'Demo',
            email: auth === 'Bearer no-email' ? undefined : email,
            live_v1: true
          })
        case '/v1/me/live':
          return Response.json({
            available: true,
            adapters: [{ adapter: 'codex', models: ['one'] }]
          })
        case '/v1/live':
          return Response.json({ id: 'demo' })
        case '/v1/pool/summary':
          return Response.json({ total: 4, available: 3 })
        default:
          return Response.json({ workers: [] })
      }
    })
  })

  it.each([
    ['env', 'with-email'],
    ['env', 'no-email'],
    ['keychain', 'with-email'],
    ['keychain', 'no-email']
  ])('uses an unbound %s credential (%s) without saving an account', async (source, key) => {
    if (source === 'env') {
      vi.stubEnv('ROAN_TEST_KEY', key)
    } else {
      vi.stubEnv('ROAN_SCHEDULER_URL', baseUrl)
      legacyKey(key)
    }
    expect(await readPool()).toMatchObject({ summary: { slots: { total: 4, available: 3 } } })
    const client = await liveAccess()
    await client.check()
    expect(await client.start({ adapter: 'codex', sessionId: 'new' })).toMatchObject({
      id: 'demo',
      baseUrl
    })
    expect(requests.every(([site, token]) => site === baseUrl && token === `Bearer ${key}`)).toBe(
      true
    )
    expect(existsSync(join(state.dir, ROAN_SETTINGS_FILE))).toBe(false)
    if (key === 'with-email') {
      expect((await liveChatSite('new'))?.owner).toBe(member(baseUrl).owner)
    }
  })

  it('keeps the original keychain login and preferences across the first account binding', async () => {
    vi.stubEnv('ROAN_SCHEDULER_URL', '')
    writeRoanSettings({ baseUrl, lastProject: 'saved' })
    legacyKey('original')
    expect((await readPool()).ok).toBe(true)
    const client = await liveAccess()
    expect(readAccountSettings()).toMatchObject({
      activeOwner: member(baseUrl).owner,
      lastProject: 'saved'
    })
    expect((await readPool()).ok).toBe(true)
    expect((await client.support()).providers).toEqual(['codex'])
    activateAccount(member(baseUrl, 'other@example.org'))
    await expect(client.check()).rejects.toThrow('ROAN_ACCOUNT_CHANGED')
  })

  it('rejects a different bound account and an explicit sign-out despite a test key', async () => {
    vi.stubEnv('ROAN_TEST_KEY', 'with-email')
    activateAccount(member(baseUrl))
    expect((await readPool()).ok).toBe(true)
    await (await liveAccess()).check()
    for (const account of [member(baseUrl, 'other@example.org'), null]) {
      activateAccount(account)
      await expect(readPool()).rejects.toThrow('ROAN_ACCOUNT_CHANGED')
      await expect(liveAccess()).rejects.toThrow('ROAN_ACCOUNT_CHANGED')
    }
  })

  it('does not use a different key from the one verified at chat startup', async () => {
    vi.stubEnv('ROAN_TEST_KEY', 'with-email')
    const fetch = globalThis.fetch
    vi.stubGlobal('fetch', (url: string, init: RequestInit) => {
      if (url.endsWith('/v1/me')) {
        vi.stubEnv('ROAN_TEST_KEY', 'no-email')
      }
      return fetch(url, init)
    })
    await expect(liveAccess()).rejects.toThrow('ROAN_ACCOUNT_CHANGED')
  })

  it.each(['account', 'site', 'key'])(
    'discards in-flight requests when the %s changes',
    async (change) => {
      vi.stubEnv('ROAN_TEST_KEY', 'with-email')
      const client = await liveAccess()
      const fetch = globalThis.fetch
      vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
        if (url.endsWith('/v1/workers')) {
          if (change === 'account') {
            activateAccount(member(baseUrl, 'other@example.org'))
          } else if (change === 'site') {
            vi.stubEnv('ROAN_SCHEDULER_URL', baseUrl === main ? mirror : main)
          } else {
            vi.stubEnv('ROAN_TEST_KEY', 'no-email')
          }
        }
        return fetch(url, init)
      })
      await expect(readPool()).rejects.toThrow('ROAN_ACCOUNT_CHANGED')
      await expect(client.support()).rejects.toThrow('ROAN_ACCOUNT_CHANGED')
    }
  )
})

it('distinguishes a fresh installation from an account missing its credential', async () => {
  expect((await getRoanAuthStatus()).resumeOwner).toBeNull()
  const previous = member(mirror)
  activateAccount(previous)
  const status = await getRoanAuthStatus()
  expect(status.resumeOwner).toBe(previous.owner)
  expect(status.reviewOwner).toBeUndefined()
})
it('keeps old main credentials and selections across site and member changes', async () => {
  writeFileSync(join(state.dir, 'roan-scheduler-key.bin'), 'old-secret')
  expect((await loadRoanKey()).key).toBeNull()
  const stored = JSON.stringify({ baseUrl: main, key: 'old-secret', email })
  writeFileSync(join(state.dir, 'roan-scheduler-key.bin'), 'roan-v1.' + Buffer.from(stored).toString('base64url'))
  writeRoanSettings({ lastProject: 'old', lastModel: 'first' })
  const original = await getRoanAuthStatus()
  expect(original.reviewOwner).toBe(member(main).owner)
  expect(await loadRoanKey(mirror)).toMatchObject({ key: null })
  const second = member(mirror)
  const third = member(mirror, 'another@example.org')
  await saveRoanKey({ ...second, key: 'second-secret' })
  activateAccount(second)
  expect(readRoanSettings().lastProject).toBeUndefined()
  writeRoanSettings({ lastProject: 'new', lastModel: 'next' })
  await saveRoanKey({ ...third, key: 'another' })
  activateAccount(third)
  expect(readRoanSettings().lastModel).toBeUndefined()
  expect((await loadRoanKey()).key).toBe('another')
  expect((await switchRoanAccount(second.owner)).ok).toBe(true)
  expect(readRoanSettings()).toMatchObject({ lastProject: 'new', lastModel: 'next' })
  expect(await findRoanSites(email)).toMatchObject({ preferred: mirror })
  expect((await switchRoanAccount(member(main).owner)).ok).toBe(true)
  expect(readRoanSettings()).toMatchObject({ lastProject: 'old', lastModel: 'first' })
  expect((await loadRoanKey()).key).toBe('old-secret')
  // Signing in reads the identity and then the live catalog, always with that site's own credential.
  const sent = requests.filter(([, key]) => key).map((request) => request.join(' '))
  expect(sent.filter((request, index) => request !== sent[index - 1])).toEqual([
    `${main} Bearer old-secret`,
    `${mirror} Bearer second-secret`,
    `${main} Bearer old-secret`
  ])
  await deleteRoanKey()
  activateAccount(null)
  expect((await loadRoanKey()).key).toBeNull()
  expect((await loadRoanKey(mirror, second.owner)).key).toBe('second-secret')
  expect(readFileSync(join(state.dir, ROAN_SETTINGS_FILE), 'utf8')).not.toContain('secret')
})

it('cannot attach the saved credential to a different origin', async () => {
  await saveRoanKey({ ...member(mirror), key: 'second-secret' })
  activateAccount(member(mirror))
  expect((await roanRequest('GET', '//other.example/escape')).ok).toBe(false)
  expect(requests).toEqual([])
  expect((await loadRoanKey(main)).key).toBeNull()
  expect((await loadRoanKey(main, member(mirror).owner)).key).toBeNull()
})

it('keeps uploads independent when both sites return the same draft and attachment IDs', () => {
  const first = { ...member(main), project: 'demo' }
  const second = { ...member(mirror), project: 'demo' }
  const id = 'a_0123456789abcdef'
  const draft = ('t_' + String(1).padStart(16, '0'))
  rememberAttachment(id, draft, first)
  rememberAttachment(id, draft, second)
  markDraftSubmitted(draft, first.owner)
  expect(checkDraftForUpload(draft, first)).toMatchObject({
    ok: false,
    errorCode: 'ALREADY_SUBMITTED'
  })
  expect(checkDraftForUpload(draft, second)).toEqual({ ok: true })
  forgetAttachment(id, first.owner)
  expect(checkAttachmentForRemove(id, second)).toEqual({ ok: true, draftId: draft })
  expect(checkAttachmentForRemove(id, first).ok).toBe(false)
})

it('rejects sharing with an unbound credential and invalidates retries after switching', async () => {
  installRoanSiteProvider({ current: readAccountSettings, credential: loadRoanKey })
  const account = member(mirror)
  activateAccount(account)
  await expect(siteCredential(mirror)).rejects.toThrow('ROAN_NOT_LOGGED_IN')
  await saveRoanKey({ ...account, key: 'share-test' })
  await expect(siteCredential(main)).rejects.toThrow('ROAN_ACCOUNT_CHANGED')
  const granted = await siteCredential(mirror)
  expect(granted?.key).toBe('share-test')
  activateAccount(member(mirror, 'second@example.org'))
  expect(() => granted?.assertCurrent()).toThrow('ROAN_ACCOUNT_CHANGED')
})

it('keeps both new and pre-upgrade chats attached to the original site across A, B, A', async () => {
  const first = member(main)
  const second = member(mirror)
  await saveRoanKey({ ...first, key: 'secret' })
  await saveRoanKey({ ...second, key: 'mirror-secret' })
  activateAccount(second)
  activateAccount(first)
  const a = await getRoanAuthStatus()
  await bindLiveSite('new', undefined, a)
  const identity = JSON.stringify([a.baseUrl, a.me?.email, a.me?.name])
  writeFileSync(liveMapping(identity, 'claude_code', 'provider'), 'history')
  expect((await switchRoanAccount(second.owner)).ok).toBe(true)
  const b = await getRoanAuthStatus()
  await expect(bindLiveSite('new', undefined, b)).rejects.toThrow()
  await expect(bindLiveSite('old', 'provider', b)).rejects.toThrow()
  expect((await liveChatSite('new'))?.owner).toBe(first.owner)
  expect((await switchRoanAccount(first.owner)).ok).toBe(true)
  await bindLiveSite('old', 'provider', await getRoanAuthStatus())
  expect((await liveChatSite('old'))?.owner).toBe(first.owner)
  expect(readFileSync(liveMapping(identity, 'claude_code', 'provider'), 'utf8')).toBe('history')
})
