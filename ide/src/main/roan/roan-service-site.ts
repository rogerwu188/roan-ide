import { getAppEnvironment, hasAppEnvironment } from '../../shared/app-lifecycle/app-environment'
import { ROAN_DEFAULT_SCHEDULER_URL, schedulerOrigin } from '../../shared/roan/scheduler-url'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import type { RoanKeychainSource } from './roan-keychain'

export const ROAN_SETTINGS_FILE = 'roan-settings.json'

type Site = { baseUrl: string; activeOwner?: string | null }
type DesktopProvider = {
  current(): Site
  credential(baseUrl: string): Promise<{ key: string | null; source?: RoanKeychainSource }>
}

// The same services also run on Node hosts, where Electron's keychain is unavailable.
let desktop: DesktopProvider | undefined
export function installRoanSiteProvider(provider: DesktopProvider): void {
  desktop = provider
}

export function serviceSite(): Site {
  if (desktop) {
    return desktop.current()
  }
  if (hasAppEnvironment()) {
    try {
      const file = join(getAppEnvironment().getPath('userData'), ROAN_SETTINGS_FILE)
      const raw = JSON.parse(readFileSync(file, 'utf8'))
      const baseUrl = schedulerOrigin(raw.baseUrl)
      if (baseUrl) {
        return { baseUrl, activeOwner: raw.activeOwner }
      }
    } catch {
      // A fresh host has no account file.
    }
  }
  return { baseUrl: ROAN_DEFAULT_SCHEDULER_URL }
}

export async function siteCredential(origin: string, usage?: 'pool') {
  const current = serviceSite()
  const unbound = current.activeOwner === undefined
  // Keep the legacy cloud fallback for non-pool callers.
  if (usage !== 'pool' && unbound && current.baseUrl === ROAN_DEFAULT_SCHEDULER_URL) {
    return null
  }
  const allowed = current.activeOwner || (usage === 'pool' && unbound)
  if (!desktop || origin !== current.baseUrl || !allowed) {
    throw new Error('ROAN_ACCOUNT_CHANGED')
  }
  const testKey = process.env.ROAN_TEST_KEY
  const assertCurrent = () => {
    const next = serviceSite()
    if (
      current.activeOwner !== next.activeOwner ||
      current.baseUrl !== next.baseUrl ||
      (usage === 'pool' && testKey !== process.env.ROAN_TEST_KEY)
    ) {
      throw new Error('ROAN_ACCOUNT_CHANGED')
    }
  }
  const { key, source } = await desktop.credential(origin)
  assertCurrent()
  if (!key) {
    throw new Error('ROAN_NOT_LOGGED_IN')
  }
  return { key, source, owner: current.activeOwner, assertCurrent }
}
