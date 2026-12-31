import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { installRoanSiteProvider, siteCredential } from './roan-service-site'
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
