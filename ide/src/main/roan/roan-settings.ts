import { translateMain } from '../i18n/main-translate'
import { app } from 'electron'
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs'
import { readFile } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import type { RoanSettings } from '../../shared/roan/types'
import { ROAN_DEFAULT_SCHEDULER_URL, schedulerOrigin } from '../../shared/roan/scheduler-url'

export { ROAN_DEFAULT_SCHEDULER_URL }
export const ROAN_SETTINGS_FILE = 'roan-settings.json'

function envBaseUrl(): string | null {
  const raw = process.env.ROAN_SCHEDULER_URL?.trim()
  return raw ? raw.replace(/\/+$/, '') : null
}

export function normalizeRoanBaseUrl(
  raw: string
): { ok: true; url: string } | { ok: false; errorMsg: string } {
  const trimmed = (raw ?? '').trim().replace(/\/+$/, '')
  if (!trimmed) {
    return { ok: false, errorMsg: translateMain('roan.enterTheROANOSURL', 'Enter the ROAN OS URL') }
  }
  const url = schedulerOrigin(trimmed)
  if (url) {
    return { ok: true, url }
  }
  return {
    ok: false,
    errorMsg: translateMain(
      'roan.useHTTPSForROANOSHTTPIsAllowed',
      'Use HTTPS for ROAN OS. HTTP is allowed for local debugging.'
    )
  }
}

export function resolveRoanBaseUrl(settings?: Partial<RoanSettings> | null): string {
  return envBaseUrl() ?? (settings?.baseUrl || ROAN_DEFAULT_SCHEDULER_URL).replace(/\/+$/, '')
}

const DEFAULT_SETTINGS: RoanSettings = {
  baseUrl: ROAN_DEFAULT_SCHEDULER_URL,
  // 默认值：本机执行和插件市场关闭；自动更新关闭。
  localExecutionEnabled: false,
  pluginMarketplaceEnabled: false,
  autoUpdateEnabled: false
}

function cleanLastProject(value: unknown): string | undefined {
  const trimmed = typeof value === 'string' ? value.trim() : ''
  return trimmed || undefined
}

function settingsPath(): string {
  return join(app.getPath('userData'), ROAN_SETTINGS_FILE)
}

export async function readRoanBaseUrl(): Promise<string> {
  try {
    const raw: unknown = JSON.parse(await readFile(settingsPath(), 'utf8'))
    if (raw && typeof raw === 'object' && 'baseUrl' in raw && typeof raw.baseUrl === 'string') {
      return resolveRoanBaseUrl({ baseUrl: raw.baseUrl })
    }
  } catch {
    // As in readRoanSettings, a missing or unreadable file uses the default.
  }
  return resolveRoanBaseUrl()
}

export function readRoanSettings(): RoanSettings {
  try {
    const raw = JSON.parse(readFileSync(settingsPath(), 'utf8')) as Partial<RoanSettings>
    const merged: RoanSettings = { ...DEFAULT_SETTINGS, ...raw }
    // 本机权限只保留在当前主进程的会话中，不能由磁盘设置授予。
    merged.localExecutionEnabled = false
    merged.pluginMarketplaceEnabled = raw.pluginMarketplaceEnabled === true
    // 旧版会把默认的 false 一起写进文件，只有用户自己拨过开关的值才算数。
    merged.autoUpdateEnabled = raw.autoUpdateChosen === true ? raw.autoUpdateEnabled === true : false
    merged.autoUpdateChosen = raw.autoUpdateChosen === true
    merged.baseUrl = resolveRoanBaseUrl({ baseUrl: raw.baseUrl })
    merged.lastProject = cleanLastProject(raw.lastProject)
    merged.lastModel = cleanLastProject(raw.lastModel)
    return merged
  } catch {
    return { ...DEFAULT_SETTINGS, baseUrl: resolveRoanBaseUrl() }
  }
}

export function writeRoanSettings(patch: Partial<RoanSettings>): RoanSettings {
  const next: RoanSettings = { ...readRoanSettings(), ...patch }
  next.baseUrl = resolveRoanBaseUrl({ baseUrl: next.baseUrl })
  next.localExecutionEnabled = false
  next.pluginMarketplaceEnabled = next.pluginMarketplaceEnabled === true
  next.autoUpdateEnabled = next.autoUpdateEnabled === true
  next.autoUpdateChosen = next.autoUpdateChosen === true || patch.autoUpdateEnabled !== undefined
  next.lastProject = cleanLastProject(next.lastProject)
  next.lastModel = cleanLastProject(next.lastModel)
  mkdirSync(dirname(settingsPath()), { recursive: true })
  writeFileSync(settingsPath(), `${JSON.stringify(next, null, 2)}\n`, { mode: 0o600 })
  return next
}
