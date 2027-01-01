import { parseMemberQuota, type QuotaSnapshot } from '../../shared/roan/member-quota'
import { serviceSite, siteCredential } from './roan-service-site'
import { siteUrl } from './site-account'

type Entry = QuotaSnapshot & { pending?: Promise<void> }

// Share the read budget across windows and providers. Never accept a site URL from the renderer.
const accounts = new Map<string, Entry>()

export async function getMemberQuota(
  owner: string,
  afterTurn = false
): Promise<QuotaSnapshot | null> {
  const { baseUrl, activeOwner } = serviceSite()
  if (!owner || owner !== activeOwner) {
    return null
  }
  const id = JSON.stringify([baseUrl, owner])
  const entry: Entry = accounts.get(id) ?? { quota: null, nextRead: 0, updatedAt: 0 }
  accounts.set(id, entry)
  // A turn that ended during a read needs a newer snapshot. Other windows share it.
  if (afterTurn && entry.pending) {
    await entry.pending
  }
  if (!entry.pending && (afterTurn || Date.now() >= entry.nextRead)) {
    entry.pending = readQuota(baseUrl, owner, entry).finally(() => {
      entry.pending = undefined
    })
  }
  await entry.pending
  const current = serviceSite()
  if (current.baseUrl !== baseUrl || current.activeOwner !== owner) {
    return null
  }
  return { quota: entry.quota, nextRead: entry.nextRead, updatedAt: entry.updatedAt }
}

async function readQuota(baseUrl: string, owner: string, entry: Entry): Promise<void> {
  try {
    const login = await siteCredential(baseUrl)
    if (login?.owner !== owner) {
      return
    }
    login.assertCurrent()
    const started = Date.now()
    entry.nextRead = started + 30_000
    const response = await fetch(siteUrl(baseUrl, '/v1/me/quota'), {
      headers: { Authorization: `Bearer ${login.key}`, Accept: 'application/json' },
      redirect: 'error',
      cache: 'no-store',
      signal: AbortSignal.timeout(5000)
    })
    const quota =
      response.status === 404
        ? null
        : response.ok
          ? parseMemberQuota(await response.json())
          : undefined
    login.assertCurrent()
    if (quota !== undefined) {
      entry.quota = quota
      entry.updatedAt = started
    }
  } catch {
    // A display-only read cannot invalidate a login or gate a send.
  }
}
