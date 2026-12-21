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
    const local = ['127.0.0.1', 'localhost', '[::1]'].includes(parsed.hostname)
    if (
      parsed.username ||
      parsed.password ||
      parsed.search ||
      parsed.hash ||
      parsed.pathname !== '/' ||
      (parsed.protocol !== 'https:' && !(local && parsed.protocol === 'http:'))
    ) {
      throw new Error('unsupported protocol')
    }
    return { ok: true, url: parsed.toString().replace(/\/+$/, '') }
  } catch {
    return { ok: false, errorMsg: '请使用 HTTPS 调度中心地址，本机调试可用 HTTP' }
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
    // 任务仅由调度中心执行，忽略旧版的本机开关。
    merged.localExecutionEnabled = false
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
  next.localExecutionEnabled = false
  next.pluginMarketplaceEnabled = next.pluginMarketplaceEnabled === true
  next.autoUpdateEnabled = next.autoUpdateEnabled === true
  next.lastProject = cleanLastProject(next.lastProject)
  mkdirSync(dirname(settingsPath()), { recursive: true })
  writeFileSync(settingsPath(), `${JSON.stringify(next, null, 2)}\n`, { mode: 0o600 })
  return next
}

export function isRoanLocalExecutionEnabled(): boolean {
  return readRoanSettings().localExecutionEnabled === true
}
