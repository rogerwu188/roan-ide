import type { RoanSite, RoanSiteLookup } from '../../shared/roan/types'
import { ROAN_DEFAULT_SCHEDULER_URL, schedulerOrigin } from '../../shared/roan/scheduler-url'
import { readAccountSettings } from './roan-settings'
import { roanRequest } from './roan-http'

export function siteName(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() && !/^https?:/i.test(value.trim())
    ? value.trim().slice(0, 120)
    : undefined
}

export async function findRoanSites(email: string): Promise<RoanSiteLookup> {
  if (typeof email !== 'string' || email.length > 320 || !/^[^\s@]+@[^\s@]+$/.test(email.trim())) {
    return { kind: 'invalid' }
  }
  const result = await roanRequest<{ sites: unknown[] }>('POST', '/v1/ide/find-site', {
    baseUrl: ROAN_DEFAULT_SCHEDULER_URL,
    key: null,
    body: { email: email.trim() },
    timeoutMs: 5000
  })
  if (result.status === 429) {
    return { kind: 'limited' }
  }
  if (!result.ok || !Array.isArray(result.data?.sites)) {
    return { kind: 'manual' }
  }
  const sites = new Map<string, RoanSite>()
  for (const item of result.data.sites) {
    if (!item || typeof item !== 'object' || !('url' in item) || typeof item.url !== 'string') {
      continue
    }
    const url = schedulerOrigin(item.url)
    if (!url?.startsWith('https://')) {
      continue
    }
    const name = siteName('name' in item && item.name)
    sites.set(url, { url, name: name ?? new URL(url).hostname })
  }
  if (!sites.size && result.data.sites.length) {
    return { kind: 'manual' }
  }
  const preferred = readAccountSettings().accounts?.find(
    (a) => a.email.toLowerCase() === email.trim().toLowerCase() && sites.has(a.baseUrl)
  )?.baseUrl
  const options = [...sites.values()].sort(
    (a, b) => Number(b.url === preferred) - Number(a.url === preferred)
  )
  return { kind: 'found', sites: options, preferred }
}

export async function fetchRoanSiteName(baseUrl: string): Promise<string | undefined> {
  const result = await roanRequest<{ name: unknown }>('GET', '/v1/ide/site', {
    baseUrl,
    key: null,
    timeoutMs: 2000
  })
  return result.ok ? siteName(result.data?.name) : undefined
}
