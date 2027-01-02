import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { expect, it, vi } from 'vitest'
import { createBrowserProfileSiteStore } from './browser-profile-site-store'

vi.mock('electron', () => ({ app: {} }))
vi.mock('node:fs', async (getOriginal) => {
  const fs = await getOriginal<typeof import('node:fs')>()
  return { ...fs, readFileSync: vi.fn(fs.readFileSync) }
})

it('replays edits and removals after a read denial without replacing unrelated site choices', () => {
  const directory = mkdtempSync(join(tmpdir(), 'roan-site-permissions-'))
  try {
    const fileName = 'sites.json'
    const path = join(directory, fileName)
    const saved = JSON.stringify({
      version: 1,
      profiles: { a: { old: 'allow', skip: 'deny', edit: 'a' } }
    })
    writeFileSync(path, saved)
    const store = createBrowserProfileSiteStore<string>({
      fileName,
      description: 'site preferences',
      parseEntry: (value) => (typeof value === 'string' ? value : null)
    })
    store.configure(directory)
    const deny = (): never => {
      throw Object.assign(new Error('denied'), { code: 'EACCES' })
    }
    vi.mocked(readFileSync).mockImplementationOnce(deny).mockImplementationOnce(deny)
    store.set('a', 'skip', null)
    store.update('a', 'edit', (old) => (old ?? '') + 'b')
    expect(store.isSaved()).toBe(false)
    expect(readFileSync(path, 'utf8')).toBe(saved)
    expect(store.get('a', 'edit')).toBe('ab')
    expect(store.isSaved()).toBe(true)
    expect(JSON.parse(readFileSync(path, 'utf8')).profiles.a).toEqual({ old: 'allow', edit: 'ab' })
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})
