import { createHash } from 'node:crypto'
import { mkdir, mkdtemp, readdir, rename, rm, symlink, utimes, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, expect, it } from 'vitest'
import { cleanInstalledUpdates } from './installed-update-cleanup'

const mac = 'ROAN-IDE-0.1.33-mac-arm64.zip'
const win = 'ROAN-IDE-0.1.33-win-x64.exe'
const newer = 'ROAN-IDE-0.1.100-mac-arm64.zip'
const backup = 'life.roan.ide.ShipIt.aB1234'
const shipIt = '/Applications/ROAN IDE.app/Contents/Frameworks/Squirrel.framework/Resources/ShipIt'
let root: string
let cacheRoot: string
let cache: string
let pending: string
let tempRoot: string

beforeEach(async () => {
  root = await mkdtemp(join(tmpdir(), 'roan-installed-update-'))
  cacheRoot = join(root, 'Caches')
  cache = join(cacheRoot, 'roan-ide-updater')
  pending = join(cache, 'pending')
  tempRoot = join(root, 'temp')
  await mkdir(pending, { recursive: true })
  await mkdir(tempRoot)
})

afterEach(async () => {
  await rm(root, { recursive: true, force: true })
})

function clean(overrides: Partial<Parameters<typeof cleanInstalledUpdates>[0]> = {}) {
  return cleanInstalledUpdates({
    platform: 'darwin',
    cacheRoot,
    tempRoot,
    version: '0.1.33',
    launchedAt: Date.now() + 1000,
    isIdle: () => true,
    readInstalledVersion: async () => '0.1.33',
    listProcesses: async () => '',
    ...overrides
  })
}

async function downloaded(name: string, copy: string) {
  await writeFile(join(pending, name), 'payload')
  const sha512 = createHash('sha512').update('payload').digest('base64')
  await writeFile(join(pending, 'update-info.json'), JSON.stringify({ fileName: name, sha512 }))
  await writeFile(join(cache, copy), 'payload')
}

it('removes only installed ROAN packages and its own old ShipIt directories', async () => {
  await downloaded(mac, 'update.zip')
  await writeFile(join(cache, 'ROAN-IDE-0.1.9-mac-x64.zip'), '')
  await writeFile(join(pending, 'Other-0.1.9-mac-x64.zip'), '')
  await writeFile(join(pending, 'ROAN-IDE-invalid-mac-arm64.zip'), '')
  await mkdir(join(tempRoot, backup))
  await writeFile(join(tempRoot, backup, 'old bundle'), '')
  await mkdir(join(tempRoot, 'another.app.ShipIt.aB1234'))
  await mkdir(join(tempRoot, 'life.roan.ide.ShipIt.aB1234.extra'))
  await mkdir(join(tempRoot, 'life.roan.ide.ShipIt'))

  await clean({ listProcesses: async () => shipIt + ' another.app.ShipIt' })

  expect(await readdir(cache)).toEqual(['pending'])
  expect((await readdir(pending)).sort()).toEqual([
    'Other-0.1.9-mac-x64.zip',
    'ROAN-IDE-invalid-mac-arm64.zip'
  ])
  expect((await readdir(tempRoot)).sort()).toEqual([
    'another.app.ShipIt.aB1234',
    'life.roan.ide.ShipIt',
    'life.roan.ide.ShipIt.aB1234.extra'
  ])
})

it('preserves the newer pending download, its copy, receipt and staging on a failed upgrade', async () => {
  await downloaded(newer, 'update.zip')
  await writeFile(join(pending, mac), 'older')
  await mkdir(join(tempRoot, backup))

  await clean()

  expect((await readdir(pending)).sort()).toEqual([newer, 'update-info.json'])
  expect(await readdir(cache)).toContain('update.zip')
  expect(await readdir(tempRoot)).toEqual([backup])
})

it('keeps Windows installers during NSIS installation and deletes the verified pair afterwards', async () => {
  await downloaded(win, 'installer.exe')
  await writeFile(join(pending, 'ROAN-IDE-0.2.0-win-x64.exe'), 'next')
  const lock = join(cacheRoot, 'ROAN IDE', 'install.lock')
  await mkdir(join(cacheRoot, 'ROAN IDE'))
  await writeFile(lock, '42')
  await clean({ platform: 'win32' })
  expect(await readdir(pending)).toContain(win)
  expect(await readdir(cache)).toContain('installer.exe')

  await rm(lock)
  await clean({ platform: 'win32' })
  expect(await readdir(pending)).toEqual(['ROAN-IDE-0.2.0-win-x64.exe'])
  expect(await readdir(cache)).toEqual(['pending'])
})

it('never infers the version of an unrelated fixed-name copy from stale metadata', async () => {
  await downloaded(win, 'installer.exe')
  await writeFile(join(cache, 'installer.exe'), 'different package')
  await clean({ platform: 'win32' })
  expect(await readdir(cache)).toContain('installer.exe')
})

it('stops when another instance starts downloading during cleanup', async () => {
  await downloaded(mac, 'update.zip')
  await mkdir(join(tempRoot, backup))
  await clean({
    listProcesses: async () => {
      await writeFile(join(pending, 'temp-' + newer), 'downloading')
      return ''
    }
  })
  expect((await readdir(pending)).sort()).toEqual([mac, 'temp-' + newer, 'update-info.json'])
  expect(await readdir(cache)).toContain('update.zip')
  expect(await readdir(tempRoot)).toContain(backup)
})

it('rejects redirected system roots even when their final component looks ordinary', async () => {
  await downloaded(mac, 'update.zip')
  await mkdir(join(tempRoot, backup))
  const link = join(root, 'link')
  await symlink(root, link, 'junction')
  await clean({ cacheRoot: join(link, 'Caches') })
  expect(await readdir(pending)).toContain(mac)
  await clean({ tempRoot: join(link, 'temp') })
  expect(await readdir(tempRoot)).toEqual([backup])
})

it('leaves packages and backups alone until the install is confirmed and the updater is idle', async () => {
  await downloaded(mac, 'update.zip')
  await mkdir(join(tempRoot, backup))
  await clean({ readInstalledVersion: async () => '0.1.24' })
  await clean({ readInstalledVersion: async () => null })
  await clean({ launchedAt: Date.now() - 60_000 })
  await clean({ listProcesses: async () => shipIt + ' life.roan.ide.ShipIt' })
  await clean({ listProcesses: async () => null })
  let idle = true
  await clean({
    isIdle: () => idle,
    listProcesses: async () => {
      idle = false
      return ''
    }
  })
  const partial = join(pending, '0-temp-' + newer)
  await writeFile(partial, 'partial')
  await clean()
  expect(await readdir(pending)).toContain('0-temp-' + newer)
  await rm(partial)
  const staging = join(cacheRoot, 'life.roan.ide.ShipIt')
  await mkdir(staging)
  const state = join(staging, 'ShipItState.plist')
  await writeFile(state, '')
  const sinceLaunch = new Date(Date.now() + 60_000)
  await utimes(state, sinceLaunch, sinceLaunch)
  await clean()
  expect((await readdir(pending)).sort()).toEqual([mac, 'update-info.json'])
  expect(await readdir(cache)).toContain('update.zip')
  expect(await readdir(tempRoot)).toEqual([backup])
})

// The layout a Mac really had after updating 0.1.24 to 0.1.33: Squirrel never removes its state file or logs.
it('cleans up after a finished Mac update although the state file from that install is still there', async () => {
  await downloaded(mac, 'update.zip')
  await writeFile(join(cache, 'current.blockmap'), '')
  await writeFile(join(pending, 'current.blockmap'), '')
  await mkdir(join(tempRoot, backup))
  const staging = join(cacheRoot, 'life.roan.ide.ShipIt')
  await mkdir(staging)
  for (const name of ['ShipItState.plist', 'ShipIt_stderr.log', 'ShipIt_stdout.log']) {
    await writeFile(join(staging, name), '')
  }

  await clean()

  expect(await readdir(pending)).toEqual(['current.blockmap'])
  expect((await readdir(cache)).sort()).toEqual(['current.blockmap', 'pending'])
  expect(await readdir(tempRoot)).toEqual([])
  expect(await readdir(staging)).toHaveLength(3)
})

it('does not traverse links at the cache, pending or ShipIt boundaries', async () => {
  await downloaded(mac, 'update.zip')
  const outside = join(root, 'outside')
  await rename(cache, outside)
  await symlink(outside, cache, 'junction')
  await clean()
  expect(await readdir(join(outside, 'pending'))).toContain(mac)
  await rm(cache)
  await mkdir(cache)
  await symlink(join(outside, 'pending'), pending, 'junction')
  await clean()
  expect(await readdir(join(outside, 'pending'))).toContain(mac)
  await rm(pending)
  await mkdir(pending)
  await symlink(outside, join(tempRoot, backup), 'junction')
  await mkdir(join(tempRoot, 'life.roan.ide.ShipIt.old123'))
  await symlink(outside, join(tempRoot, 'life.roan.ide.ShipIt.old123', 'nested'), 'junction')
  await clean()
  expect(await readdir(tempRoot)).toEqual([backup])
  expect(await readdir(join(outside, 'pending'))).toContain(mac)
})

it.runIf(process.platform !== 'win32')(
  'ignores linked installers, linked receipts and traversal in metadata',
  async () => {
    const outside = join(root, mac)
    await writeFile(outside, 'payload')
    await symlink(outside, join(pending, mac))
    await writeFile(join(cache, 'update.zip'), 'payload')
    const sha512 = createHash('sha512').update('payload').digest('base64')
    await writeFile(join(root, 'receipt'), JSON.stringify({ fileName: mac, sha512 }))
    const info = join(pending, 'update-info.json')
    await symlink(join(root, 'receipt'), info)
    await clean()
    expect(await readdir(pending)).toContain('update-info.json')
    await rm(info)
    await writeFile(info, JSON.stringify({ fileName: '../../../' + mac, sha512 }))
    await clean()
    expect(await readdir(pending)).toContain(mac)
    expect(await readdir(cache)).toContain('update.zip')
    expect(await readdir(root)).toContain(mac)
  }
)
