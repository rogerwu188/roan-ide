import { app } from 'electron'
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs'
import { dirname, join } from 'node:path'
import type { RoanSettings } from '../../shared/roan/types'

export const ROAN_DEFAULT_SCHEDULER_URL = 'https://agents.roan.life'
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
    return { ok: false, errorMsg: '请填写调度中心地址' }
  }
  try {
    const parsed = new URL(trimmed)
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
      throw new Error('unsupported protocol')
    }
    return { ok: true, url: parsed.toString().replace(/\/+$/, '') }
  } catch {
    return { ok: false, errorMsg: '服务器地址无效，请输入 http(s):// 开头的地址' }
  }
}

export function resolveRoanBaseUrl(settings?: Partial<RoanSettings> | null): string {
  return envBaseUrl() ?? (settings?.baseUrl || ROAN_DEFAULT_SCHEDULER_URL).replace(/\/+$/, '')
}

const DEFAULT_SETTINGS: RoanSettings = {
  baseUrl: ROAN_DEFAULT_SCHEDULER_URL,
  // 隐藏项默认值：本机执行默认关；插件市场与自动更新关闭。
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

export function readRoanSettings(): RoanSettings {
  try {
    const raw = JSON.parse(readFileSync(settingsPath(), 'utf8')) as Partial<RoanSettings>
    const merged: RoanSettings = { ...DEFAULT_SETTINGS, ...raw }
    // 本机执行是显式「高级」开关，只接受 true 才启用。
    merged.localExecutionEnabled = raw.localExecutionEnabled === true
    merged.pluginMarketplaceEnabled = raw.pluginMarketplaceEnabled === true
    merged.autoUpdateEnabled = raw.autoUpdateEnabled === true
    merged.baseUrl = resolveRoanBaseUrl({ baseUrl: raw.baseUrl })
    merged.lastProject = cleanLastProject(raw.lastProject)
    return merged
  } catch {
    return { ...DEFAULT_SETTINGS, baseUrl: resolveRoanBaseUrl() }
  }
}

export function writeRoanSettings(patch: Partial<RoanSettings>): RoanSettings {
  const next: RoanSettings = { ...readRoanSettings(), ...patch }
  next.baseUrl = resolveRoanBaseUrl({ baseUrl: next.baseUrl })
  next.localExecutionEnabled = next.localExecutionEnabled === true
  next.pluginMarketplaceEnabled = next.pluginMarketplaceEnabled === true
  next.autoUpdateEnabled = next.autoUpdateEnabled === true
  next.lastProject = cleanLastProject(next.lastProject)
  try {
    mkdirSync(dirname(settingsPath()), { recursive: true })
    writeFileSync(settingsPath(), `${JSON.stringify(next, null, 2)}\n`, { mode: 0o600 })
  } catch (error) {
    console.warn('[roan] 写入设置失败:', error instanceof Error ? error.message : String(error))
  }
  return next
}

export function isRoanLocalExecutionEnabled(): boolean {
  return readRoanSettings().localExecutionEnabled === true
}
