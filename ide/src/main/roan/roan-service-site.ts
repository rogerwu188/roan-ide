import { getAppEnvironment, hasAppEnvironment } from '../../shared/app-lifecycle/app-environment'
import { ROAN_DEFAULT_SCHEDULER_URL, schedulerOrigin } from '../../shared/roan/scheduler-url'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

export const ROAN_SETTINGS_FILE = 'roan-settings.json'

type Site = { baseUrl: string; activeOwner?: string | null }
type DesktopProvider = {
  current(): Site
  credential(baseUrl: string): Promise<{ key: string | null }>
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

export async function siteCredential(origin: string) {
  const current = serviceSite()
  // Only an unbound, first-party profile can use the older cloud session.
  if (
    !current.activeOwner &&
    current.activeOwner !== null &&
    current.baseUrl === ROAN_DEFAULT_SCHEDULER_URL
  ) {
    return null
  }
  if (!desktop || !current.activeOwner || origin !== current.baseUrl) {
    throw new Error('ROAN_ACCOUNT_CHANGED')
  }
  const assertCurrent = () => {
    const next = serviceSite()
    if (current.activeOwner !== next.activeOwner || current.baseUrl !== next.baseUrl) {
      throw new Error('ROAN_ACCOUNT_CHANGED')
    }
  }
  const { key } = await desktop.credential(origin)
  assertCurrent()
  if (!key) {
    throw new Error('ROAN_NOT_LOGGED_IN')
  }
  return { key, owner: current.activeOwner, assertCurrent }
}
