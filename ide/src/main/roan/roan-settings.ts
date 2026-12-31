import { translateMain } from '../i18n/main-translate'
import { reviewOwner } from './roan-review-comments'
import { app } from 'electron'
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs'
import { readFile } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import type { RoanAccount, RoanSettings } from '../../shared/roan/types'
import { ROAN_DEFAULT_SCHEDULER_URL, schedulerOrigin } from '../../shared/roan/scheduler-url'

import { ROAN_SETTINGS_FILE } from './roan-service-site'

export { ROAN_DEFAULT_SCHEDULER_URL, ROAN_SETTINGS_FILE }

function envBaseUrl(): string | null {
  const raw = process.env.ROAN_SCHEDULER_URL?.trim()
  return raw ? schedulerOrigin(raw) : null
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
  return envBaseUrl() ?? schedulerOrigin(settings?.baseUrl || '') ?? ROAN_DEFAULT_SCHEDULER_URL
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

type Preferences = Pick<RoanSettings, 'lastModel' | 'lastProject' | 'pluginMarketplaceEnabled'>
type SavedAccount = RoanAccount & {
  legacy?: boolean
  signedOut?: boolean
  preferences?: Preferences
}
type SettingsFile = RoanSettings & { activeOwner?: string | null; accounts?: SavedAccount[] }

export function readAccountSettings(): SettingsFile {
  try {
    const raw = JSON.parse(readFileSync(settingsPath(), 'utf8')) as Partial<SettingsFile>
    const merged: SettingsFile = { ...DEFAULT_SETTINGS, ...raw }
    // 本机权限只保留在当前主进程的会话中，不能由磁盘设置授予。
    merged.localExecutionEnabled = false
    merged.pluginMarketplaceEnabled = raw.pluginMarketplaceEnabled === true
    // 旧版会把默认的 false 一起写进文件，只有用户自己拨过开关的值才算数。
    merged.autoUpdateEnabled = raw.autoUpdateChosen === true ? raw.autoUpdateEnabled === true : false
    merged.autoUpdateChosen = raw.autoUpdateChosen === true
    merged.baseUrl = resolveRoanBaseUrl({ baseUrl: raw.baseUrl })
    merged.lastProject = cleanLastProject(raw.lastProject)
    merged.lastModel = cleanLastProject(raw.lastModel)
    if (raw.accounts !== undefined) {
      merged.accounts = Array.isArray(raw.accounts)
        ? raw.accounts.filter(
            (a) =>
              a &&
              typeof a.baseUrl === 'string' &&
              schedulerOrigin(a.baseUrl) === a.baseUrl &&
              !!a.owner &&
              reviewOwner(a.baseUrl, a.email) === a.owner
          )
        : []
    }
    return merged
  } catch {
    return { ...DEFAULT_SETTINGS, baseUrl: resolveRoanBaseUrl() }
  }
}

function publicSettings({
  activeOwner: _owner,
  accounts: _accounts,
  ...settings
}: SettingsFile): RoanSettings {
  return settings
}

export function readRoanSettings(): RoanSettings {
  return publicSettings(readAccountSettings())
}

export function savedAccounts(): RoanAccount[] {
  return (readAccountSettings().accounts ?? [])
    .filter((a) => !a.signedOut)
    .map(({ owner, baseUrl, email, siteName }) => ({ owner, baseUrl, email, siteName }))
}

export function activateAccount(account: (RoanAccount & { legacy?: boolean }) | null): void {
  const current = readAccountSettings()
  const accounts = current.accounts ?? []
  const previous = accounts.find((a) => a.owner === current.activeOwner)
  if (previous) {
    previous.preferences = {
      lastProject: current.lastProject,
      lastModel: current.lastModel,
      pluginMarketplaceEnabled: current.pluginMarketplaceEnabled
    }
    if (!account) {
      previous.signedOut = true
    }
  }
  const existing = accounts.find((a) => a.owner === account?.owner)
  const preferences =
    account?.legacy && current.activeOwner === undefined && current.baseUrl === account.baseUrl
      ? current
      : existing?.preferences
  saveSettings({
    ...current,
    activeOwner: account?.owner ?? null,
    accounts: account
      ? [
          { ...account, preferences: existing?.preferences },
          ...accounts.filter((a) => a.owner !== account.owner)
        ]
      : accounts,
    baseUrl: account?.baseUrl ?? current.baseUrl,
    lastProject: preferences?.lastProject,
    lastModel: preferences?.lastModel,
    pluginMarketplaceEnabled: preferences?.pluginMarketplaceEnabled ?? false
  })
}

export function writeRoanSettings(patch: Partial<RoanSettings>): RoanSettings {
  const next: SettingsFile = { ...readAccountSettings(), ...patch }
  next.baseUrl = resolveRoanBaseUrl({ baseUrl: next.baseUrl })
  next.localExecutionEnabled = false
  next.pluginMarketplaceEnabled = next.pluginMarketplaceEnabled === true
  next.autoUpdateEnabled = next.autoUpdateEnabled === true
  next.autoUpdateChosen = next.autoUpdateChosen === true || patch.autoUpdateEnabled !== undefined
  next.lastProject = cleanLastProject(next.lastProject)
  next.lastModel = cleanLastProject(next.lastModel)
  saveSettings(next)
  return publicSettings(next)
}

function saveSettings(next: SettingsFile): void {
  mkdirSync(dirname(settingsPath()), { recursive: true })
  writeFileSync(settingsPath(), `${JSON.stringify(next, null, 2)}\n`, { mode: 0o600 })
}
