export const ROAN_UPDATE_FEED_URL =
  'https://s3api.arkfs.co/drama01/arvia/downloads/roan-ide/latest/'

/** 不带 Windows channel，让 electron-updater 统一读取 latest-mac.yml / latest.yml。 */
export const ROAN_UPDATE_FEED_OPTIONS = {
  provider: 'generic',
  url: ROAN_UPDATE_FEED_URL,
  useMultipleRangeRequest: false
} as const

export function getRoanDownloadPageUrl(): string {
  return 'https://ide.roan.life/'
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

export const ROAN_STAGING_TEXT = '下载完成，正在准备安装，尚未更新'
export const ROAN_DMG_GUIDE =
  '请手动更新。保存工作并退出 ROAN IDE，打开 DMG，将应用拖入“应用程序”并确认替换。若系统拦截，请停止安装。'

export function roanUpdateFailureHint(message: string): string {
  if (/signature|code sign|codesign|signed by|notari[sz]|checksum|sha512|digest/i.test(message)) {
    return '更新包未通过验证，请勿安装。请重新检查官方版本。'
  }
  if (/ENOSPC|no space left|disk (?:is )?full/i.test(message)) {
    return '磁盘空间不足，请清理空间后重试。'
  }
  if (/network|timed? ?out|ECONN|ENOTFOUND|ERR_INTERNET|HTTP|offline/i.test(message)) {
    return '连接更新源失败，请检查网络后重试。'
  }
  return '更新未完成，请重试或手动下载官方安装包。'
}
