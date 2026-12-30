import { app, net, shell } from 'electron'
import { parse } from 'yaml'
import { compareAppVersions } from '../../shared/app-lifecycle/identity/app-version'
import {
  getRoanDownloadPageUrl,
  ROAN_UPDATE_FEED_URL,
  selectRoanInstaller
} from '../../shared/updater/roan-update'
import { isWindowsSignatureMismatchFailure } from '../../shared/updater/updater-windows-signature-check'
import { getLoadedUpdateStatus } from './updater-service-slot'

export async function openOfficialInstaller(expectedVersion?: string): Promise<boolean> {
  const platform = process.platform
  const status = getLoadedUpdateStatus()
  if (
    !ROAN_UPDATE_FEED_URL ||
    (platform !== 'darwin' && platform !== 'win32') ||
    (status.state === 'error' && isWindowsSignatureMismatchFailure(status.message))
  ) {
    await shell.openExternal(getRoanDownloadPageUrl())
    return true
  }
  if (status.state === 'not-available' && status.unsupportedSystemUpdate) {
    return false
  }
  const name = platform === 'darwin' ? 'latest-mac.yml' : 'latest.yml'
  const options = {
    credentials: 'omit',
    cache: 'no-store',
    redirect: 'error',
    signal: AbortSignal.timeout(10000)
  } as const
  const response = await net.fetch(ROAN_UPDATE_FEED_URL + name, options)
  if (response.status !== 200 || Number(response.headers.get('content-length')) > 256 * 1024) {
    return false
  }
  const source = await response.text()
  if (source.length > 256 * 1024) {
    return false
  }
  const manifest = parse(source, { maxAliasCount: 0, logLevel: 'silent' })
  const installer = selectRoanInstaller(
    manifest,
    expectedVersion,
    platform,
    process.arch,
    platform === 'darwin' && app.runningUnderARM64Translation
  )
  if (!installer || compareAppVersions(installer.version, app.getVersion()) <= 0) {
    return false
  }
  // A partially published release can have a manifest but no usable DMG yet.
  const asset = await net.fetch(installer.url, { ...options, method: 'HEAD' })
  if (asset.status !== 200 || Number(asset.headers.get('content-length')) !== installer.size) {
    return false
  }
  await shell.openExternal(installer.url)
  return true
}
