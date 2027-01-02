import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { it, expect } from 'vitest'
import { BrowserExtensionProfileDocumentStore } from './browser-extension-profile-document-store'
import { BrowserExtensionProfileStateStore } from './browser-extension-profile-state-store'

it('keeps unreadable extension data and retries a repaired file', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'extension-store-'))
  try {
    const docs = new BrowserExtensionProfileDocumentStore(dir)
    const states = new BrowserExtensionProfileStateStore(dir)
    mkdirSync(join(dir, 'sync-storage', 'p'), { recursive: true })
    const doc = join(dir, 'sync-storage', 'p', 'a.json')
    const state = join(dir, 'profile-state.json')
    writeFileSync(doc, '{')
    const partial = JSON.stringify({ p: { a: { grantedPermissions: ['tabs'] }, b: null } })
    writeFileSync(state, partial)
    expect(states.read('p', 'a').grantedPermissions).toEqual(['tabs'])
    expect(() => states.forgetProfile('p')).toThrow()
    expect(() => docs.write('p', 'a', { new: true })).toThrow()
    await states.flush()
    expect(readFileSync(state, 'utf8')).toBe(partial)
    expect(readFileSync(doc, 'utf8')).toBe('{')
    writeFileSync(doc, JSON.stringify({ old: true }))
    expect(docs.read('p', 'a')).toEqual({ old: true })
    await docs.close()
    await states.close()
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

it('retries unreadable sync items and permission records before merging and saving', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'extension-retry-'))
  try {
    const docs = new BrowserExtensionProfileDocumentStore(dir)
    const states = new BrowserExtensionProfileStateStore(dir)
    const doc = join(dir, 'sync-storage', 'p', 'a.json')
    const state = join(dir, 'profile-state.json')
    mkdirSync(doc, { recursive: true })
    mkdirSync(state)
    const grant = () =>
      states.update('p', 'a', (old) => ({
        ...old,
        grantedPermissions: [...old.grantedPermissions, 'cookies']
      }))
    expect(() => docs.write('p', 'a', { stale: true })).toThrow()
    expect(grant).toThrow()
    rmSync(doc, { recursive: true })
    rmSync(state, { recursive: true })
    writeFileSync(doc, JSON.stringify({ theme: 'dark' }))
    writeFileSync(
      state,
      JSON.stringify({
        p: { a: { grantedPermissions: ['tabs'] }, b: { grantedPermissions: ['history'] } }
      })
    )
    grant()
    for (const change of [{ page: 3 }, { zoom: 2 }]) {
      docs.write('p', 'a', { ...docs.read('p', 'a'), ...change })
    }
    await Promise.all([docs.close(), states.close()])
    expect(JSON.parse(readFileSync(doc, 'utf8'))).toEqual({ theme: 'dark', page: 3, zoom: 2 })
    expect(JSON.parse(readFileSync(state, 'utf8')).p).toMatchObject({
      a: { grantedPermissions: ['tabs', 'cookies'] },
      b: { grantedPermissions: ['history'] }
    })
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
