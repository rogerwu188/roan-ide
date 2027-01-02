import { PluginKvStore } from './plugin-storage-store'
import { PLUGIN_STORAGE_TOTAL_MAX_BYTES } from '../../../shared/plugins/workers/plugin-host-api-storage-schemas'
import { mkdir, mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const storageMocks = vi.hoisted(() => ({
  available: true,
  backend: 'gnome_libsecret',
  encryptString: vi.fn((value: string) => Buffer.from(`encrypted:${value}`, 'utf8')),
  decryptString: vi.fn((value: Buffer) => {
    const text = value.toString('utf8')
    if (!text.startsWith('encrypted:')) {
      throw new Error('wrong key or corrupt ciphertext')
    }
    return text.slice('encrypted:'.length)
  })
}))

vi.mock('electron', () => ({
  safeStorage: {
    isEncryptionAvailable: () => storageMocks.available,
    encryptString: storageMocks.encryptString,
    decryptString: storageMocks.decryptString,
    getSelectedStorageBackend: () => storageMocks.backend
  }
}))

import { PluginSecretsStore } from './plugin-secrets-store'

const roots: string[] = []
const originalPlatform = process.platform

async function tempRoot(): Promise<string> {
  const root = await mkdtemp(join(tmpdir(), 'roan-plugin-secrets-'))
  roots.push(root)
  return root
}

beforeEach(() => {
  storageMocks.available = true
  storageMocks.backend = 'gnome_libsecret'
  storageMocks.encryptString.mockImplementation((value) =>
    Buffer.from(`encrypted:${value}`, 'utf8')
  )
  storageMocks.decryptString.mockImplementation((value) => {
    const text = value.toString('utf8')
    if (!text.startsWith('encrypted:')) {
      throw new Error('wrong key or corrupt ciphertext')
    }
    return text.slice('encrypted:'.length)
  })
})

afterEach(async () => {
  Object.defineProperty(process, 'platform', { value: originalPlatform })
  await Promise.all(roots.splice(0).map((root) => rm(root, { recursive: true, force: true })))
})

describe('PluginSecretsStore', () => {
  it('fails closed without OS encryption and writes no plaintext file', async () => {
    const root = await tempRoot()
    storageMocks.available = false
    const store = new PluginSecretsStore(root, 'acme.demo')

    expect(store.set('token', 'plaintext')).toMatchObject({ ok: false })
    expect(store.get('token')).toMatchObject({ ok: true, value: null })
    await expect(readFile(join(root, 'acme.demo', 'secrets.json.enc'))).rejects.toMatchObject({
      code: 'ENOENT'
    })
  })
})

it('preserves an oversized plugin store and a newer vault byte for byte', async () => {
  const root = await tempRoot()
  const dir = join(root, 'acme.demo')
  await mkdir(dir)
  const huge = 'x'.repeat(PLUGIN_STORAGE_TOTAL_MAX_BYTES + 1)
  const future = '{"version":2,"encrypted":"opaque"}'
  await writeFile(join(dir, 'storage.json'), huge)
  await writeFile(join(dir, 'secrets.json.enc'), future)
  expect(new PluginKvStore(root, 'acme.demo', 'storage.json').set('other', true).ok).toBe(false)
  expect(new PluginSecretsStore(root, 'acme.demo').set('other', 'test').ok).toBe(false)
  expect(await readFile(join(dir, 'storage.json'), 'utf8')).toBe(huge)
  expect(await readFile(join(dir, 'secrets.json.enc'), 'utf8')).toBe(future)
})

it('keeps the damaged original before saving new settings', async () => {
  const root = await tempRoot()
  const dir = join(root, 'acme.demo')
  await mkdir(dir)
  await writeFile(join(dir, 'settings.json'), '{broken')
  const settings = new PluginKvStore(root, 'acme.demo', 'settings.json')
  expect(settings.set('compact', true).ok).toBe(true)
  const copy = (await readdir(dir)).find((name) => name.startsWith('settings.json.corrupt-'))
  expect(await readFile(join(dir, copy!), 'utf8')).toBe('{broken')
  expect(settings.get('compact')).toBe(true)
})
