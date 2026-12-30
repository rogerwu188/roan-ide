import type { CopyTranslate } from '../i18n/english-translate'
function updateFeed(): string {
  const raw = typeof process === 'undefined' ? '' : process.env?.ROAN_UPDATE_FEED_URL?.trim()
  if (!raw) return ''
  try {
    const url = new URL(raw)
    if (url.protocol === 'https:' && !url.username && !url.password && !url.search && !url.hash) {
      return url.href.replace(/\/+$/, '') + '/'
    }
  } catch {
    // Invalid configuration disables updates.
  }
  return ''
}
export const ROAN_UPDATE_FEED_URL = updateFeed()
/** 不带 Windows channel，让 electron-updater 统一读取 latest-mac.yml / latest.yml。 */
export const ROAN_UPDATE_FEED_OPTIONS = {
  provider: 'generic',
  url: ROAN_UPDATE_FEED_URL,
  useMultipleRangeRequest: false
} as const

export function getRoanDownloadPageUrl(): string {
  return 'https://github.com/rogerwu188/roan-ide/releases'
}

function roanInstallerArch(platform: string, arch: string, translated: boolean) {
  if (platform === 'darwin' && (arch === 'arm64' || translated)) {
    return 'arm64'
  }
  if ((platform === 'darwin' || platform === 'win32') && arch === 'x64') {
    return 'x64'
  }
  return null
}

// Only accept builder file names. Never resolve arbitrary manifest URLs against the feed.
export function selectRoanInstaller(
  manifest: unknown,
  expectedVersion: string | undefined,
  platform: string,
  arch: string,
  translated: boolean
): { version: string; url: string; size: number } | null {
  if (!ROAN_UPDATE_FEED_URL) return null
  const cpu = roanInstallerArch(platform, arch, translated)
  if (!cpu || !manifest || typeof manifest !== 'object') {
    return null
  }
  const { version, files } = manifest as { version?: unknown; files?: unknown }
  if (
    typeof version !== 'string' ||
    !/^\d+\.\d+\.\d+$/.test(version) ||
    (expectedVersion !== undefined && version !== expectedVersion) ||
    !Array.isArray(files)
  ) {
    return null
  }
  const suffix = platform === 'darwin' ? `mac-${cpu}.dmg` : 'win-x64.exe'
  const name = `ROAN-IDE-${version}-${suffix}`
  const matches = files.filter((file) => file?.url === name)
  if (matches.length !== 1) {
    return null
  }
  const { size, sha512 } = matches[0]
  if (
    !Number.isSafeInteger(size) ||
    size <= 0 ||
    typeof sha512 !== 'string' ||
    !/^[A-Za-z0-9+/]{86}==$/.test(sha512)
  ) {
    return null
  }
  return { version, size, url: new URL(`../${version}/${name}`, ROAN_UPDATE_FEED_URL).href }
}

export const roanStagingText = (t: CopyTranslate) =>
  t(
    'roan.downloadedPreparingToInstallUpdateNotYetApplied',
    'Downloaded. Preparing to install. Update not yet applied.'
  )
export const roanDmgGuide = (t: CopyTranslate) =>
  t(
    'roan.saveYourWorkAndQuitROANIDEOpen',
    'Save your work and quit ROAN IDE. Open the DMG, drag the app to Applications and confirm replacement. Stop if the system blocks the installation.'
  )

export function roanUpdateFailureHint(message: string, t: CopyTranslate): string {
  if (/signature|code sign|codesign|signed by|notari[sz]|checksum|sha512|digest/i.test(message)) {
    return t(
      'roan.verificationFailedDontInstallThisUpdateCheckThe',
      'Verification failed. Don’t install this update. Check the official release again.'
    )
  }
  if (/ENOSPC|no space left|disk (?:is )?full/i.test(message)) {
    return t('roan.freeUpDiskSpaceAndTryAgain', 'Free up disk space and try again.')
  }
  if (/network|timed? ?out|ECONN|ENOTFOUND|ERR_INTERNET|HTTP|offline/i.test(message)) {
    return t(
      'roan.cantReachTheUpdateServerCheckYourConnection',
      'Can’t reach the update server. Check your connection and retry.'
    )
  }
  return t(
    'roan.updateIncompleteRetryOrDownloadTheOfficialInstaller',
    'Update incomplete. Retry or download the official installer.'
  )
}
