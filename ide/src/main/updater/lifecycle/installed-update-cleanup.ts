import { createHash } from 'node:crypto'
import { constants, type Stats } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, isAbsolute, join, relative, resolve } from 'node:path'
import type { App } from 'electron'
import {
  hasReachedAppVersion,
  isValidAppVersion
} from '../../../shared/app-lifecycle/identity/app-version'
import {
  isShipItRunningForBundleId,
  listProcessCommands
} from '../../../shared/desktop-distribution/macos/shipit-process-listing'
import {
  windowsInstallLockPath,
  windowsLocalAppDataRoot
} from '../../../shared/remote-runtime/serve-supervisor/serve-bundle-coordination'
import { lstat, open, readdir, realpath, rm, unlink } from '../../filesystem/asar-transparent-fs'
import { readAsarPackageVersion } from '../../startup/quit/asar-package-version'

const APP_ID = 'life.roan.ide'
const CACHE_NAME = 'roan-ide-updater'
const INSTALLERS = {
  darwin: /^ROAN-IDE-(\d[\w.+-]*)-mac-(?:arm64|x64)\.zip$/,
  win32: /^ROAN-IDE-(\d[\w.+-]*)-win-(?:arm64|x64)\.exe$/
}

type CleanupOptions = {
  platform: 'darwin' | 'win32'
  cacheRoot: string
  tempRoot?: string
  version: string
  launchedAt: number
  isIdle: () => boolean
  readInstalledVersion: () => Promise<string | null>
  listProcesses: () => Promise<string | null>
}

async function inspect(path: string): Promise<Stats | undefined> {
  try {
    return await lstat(path)
  } catch (error) {
    if (!(error instanceof Error && 'code' in error && error.code === 'ENOENT')) {
      throw error
    }
    return undefined
  }
}

// Canonicalize the system root (macOS /var is an alias), never a link inside it.
async function systemRoot(path: string): Promise<string | undefined> {
  const root = resolve(path)
  if (!isAbsolute(path) || dirname(root) === root || !(await inspect(root))?.isDirectory()) {
    return undefined
  }
  const actual = await realpath(root)
  if (
    process.platform === 'darwin' &&
    /^\/(var|tmp)\//.test(root) &&
    actual === '/private' + root
  ) {
    return actual
  }
  return relative(root, actual) === '' ? actual : undefined
}

async function directoryNames(path: string): Promise<string[] | null> {
  const stat = await inspect(path)
  if (!stat) {
    return []
  }
  if (!stat.isDirectory() || (await realpath(path)) !== path) {
    return null
  }
  return readdir(path)
}

async function oldEntry(path: string, launchedAt: number): Promise<Stats | undefined> {
  if ((await realpath(dirname(path))) !== dirname(path)) {
    return undefined
  }
  const stat = await inspect(path)
  if (
    !stat ||
    stat.isSymbolicLink() ||
    (process.getuid && stat.uid !== process.getuid()) ||
    Math.max(stat.mtimeMs, stat.ctimeMs) >= launchedAt
  ) {
    return undefined
  }
  return stat
}

const READ_ONLY = constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0)

async function readReceipt(path: string, launchedAt: number) {
  const stat = await oldEntry(path, launchedAt)
  if (!stat?.isFile() || stat.size > 16 * 1024) {
    return null
  }
  const file = await open(path, READ_ONLY)
  try {
    const data: unknown = JSON.parse(await file.readFile('utf8'))
    if (
      typeof data === 'object' &&
      data !== null &&
      'fileName' in data &&
      typeof data.fileName === 'string' &&
      'sha512' in data &&
      typeof data.sha512 === 'string' &&
      /^[a-zA-Z0-9+/]{86}==$/.test(data.sha512)
    ) {
      return { fileName: data.fileName, sha512: data.sha512 }
    }
    return null
  } catch (error) {
    if (error instanceof SyntaxError) {
      return null
    }
    throw error
  } finally {
    await file.close()
  }
}

// MacUpdater copies the last download to update.zip; NSIS copies the installed EXE to installer.exe.
async function matchesReceipt(
  path: string,
  sha512: string,
  options: CleanupOptions
): Promise<boolean> {
  if (!(await oldEntry(path, options.launchedAt))?.isFile()) {
    return false
  }
  const file = await open(path, READ_ONLY)
  try {
    const hash = createHash('sha512')
    for await (const chunk of file.createReadStream({ autoClose: false })) {
      if (!options.isIdle()) {
        return false
      }
      hash.update(chunk)
    }
    return hash.digest('base64') === sha512
  } finally {
    await file.close()
  }
}

async function installerBusy(root: string, options: CleanupOptions): Promise<boolean> {
  if (options.platform === 'win32') {
    const lock = windowsInstallLockPath(root)
    const parent = await inspect(dirname(lock))
    return !!parent && (!parent.isDirectory() || !!(await inspect(lock)))
  }
  const stagingRoot = join(root, `${APP_ID}.ShipIt`)
  const staging = await directoryNames(stagingRoot)
  if (!staging) {
    return true
  }
  // Squirrel leaves ShipItState.plist behind after a finished install, so only one written since launch is live.
  for (const name of staging) {
    if (name === 'ShipItState.plist' || name.startsWith('update.')) {
      if (!(await oldEntry(join(stagingRoot, name), options.launchedAt))) {
        return true
      }
    }
  }
  const listing = await options.listProcesses()
  return listing === null || isShipItRunningForBundleId(listing, APP_ID)
}

export async function cleanInstalledUpdates(options: CleanupOptions): Promise<void> {
  const { platform, version, launchedAt, isIdle } = options
  if (!isIdle() || !isValidAppVersion(version)) {
    return
  }
  const root = await systemRoot(options.cacheRoot)
  if (!root) {
    return
  }
  const cache = join(root, CACHE_NAME)
  const pending = join(cache, 'pending')
  const cacheNames = await directoryNames(cache)
  const pendingNames = cacheNames?.includes('pending') ? await directoryNames(pending) : []
  if (!cacheNames || !pendingNames || pendingNames.some((name) => /^(?:\d+-)?temp-/.test(name))) {
    return
  }

  const reached = (name: string): boolean =>
    hasReachedAppVersion(version, INSTALLERS[platform].exec(name)?.[1] ?? null)
  const files = [
    ...cacheNames.filter(reached).map((name) => join(cache, name)),
    ...pendingNames.filter(reached).map((name) => join(pending, name))
  ]
  const receiptPath = join(pending, 'update-info.json')
  const hasReceipt = pendingNames.includes('update-info.json')
  const receipt = hasReceipt ? await readReceipt(receiptPath, launchedAt) : null
  const installed = receipt && reached(receipt.fileName)
  const backups = new Set<string>()
  if (
    platform === 'darwin' &&
    options.tempRoot &&
    (!hasReceipt || installed) &&
    ![...cacheNames, ...pendingNames].some((name) => INSTALLERS.darwin.test(name) && !reached(name))
  ) {
    const temp = await systemRoot(options.tempRoot)
    if (temp) {
      for (const name of await readdir(temp)) {
        if (/^life\.roan\.ide\.ShipIt\.[A-Za-z0-9]+$/.test(name)) {
          backups.add(join(temp, name))
        }
      }
    }
  }
  if (!files.length && !backups.size && !installed) {
    return
  }
  if ((await options.readInstalledVersion()) !== version || !isIdle()) {
    return
  }

  if (installed) {
    const copy = join(cache, platform === 'darwin' ? 'update.zip' : 'installer.exe')
    if (await matchesReceipt(copy, receipt.sha512, options)) {
      files.unshift(copy)
    }
    files.push(receiptPath)
  }
  if (!isIdle() || (await installerBusy(root, options))) {
    return
  }
  // A second instance may have started a download while the cached copy was being hashed.
  const latest = await directoryNames(pending)
  if (
    latest?.length !== pendingNames.length ||
    latest.some((name) => !pendingNames.includes(name))
  ) {
    return
  }
  let failure: unknown
  for (const path of [...files, ...backups]) {
    if (!isIdle()) {
      break
    }
    try {
      const stat = await oldEntry(path, launchedAt)
      if (!stat || !isIdle()) {
        continue
      }
      if (backups.has(path)) {
        if (stat.isDirectory()) {
          await rm(path, { recursive: true, force: true })
        }
      } else if (stat.isFile() && !(failure && path === receiptPath)) {
        await unlink(path)
      }
    } catch (error) {
      failure ??= error
    }
  }
  if (failure) {
    throw failure
  }
}

export async function cleanInstalledUpdatesForApp(app: App, isIdle: () => boolean): Promise<void> {
  const platform = process.platform
  if (
    (platform !== 'darwin' && platform !== 'win32') ||
    !app.isPackaged ||
    app.getName() !== 'ROAN IDE' ||
    (platform === 'darwin' && process.execPath.includes(`/${APP_ID}.ShipIt.`))
  ) {
    return
  }
  await cleanInstalledUpdates({
    platform,
    cacheRoot:
      platform === 'win32'
        ? windowsLocalAppDataRoot(homedir())
        : join(homedir(), 'Library', 'Caches'),
    tempRoot: platform === 'darwin' ? app.getPath('temp') : undefined,
    version: app.getVersion(),
    launchedAt: Date.now() - process.uptime() * 1000,
    isIdle,
    readInstalledVersion: () => readAsarPackageVersion(app.getAppPath()),
    listProcesses: listProcessCommands
  })
}
