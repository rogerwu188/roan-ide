import {
  parseMemberQuota,
  type MemberQuota,
  type QuotaSnapshot
} from '../../shared/roan/member-quota'
import { serviceSite, siteCredential } from './roan-service-site'
import { siteUrl } from './site-account'

type Entry = QuotaSnapshot & { pending?: Promise<void>; turnReadAt?: number }

// Every window reports the same finished turn, a few milliseconds apart.
const SAME_TURN_MS = 100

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
  const entry: Entry = accounts.get(id) ?? {
    quota: null,
    nextRead: 0,
    updatedAt: 0,
    failures: 0
  }
  accounts.set(id, entry)
  // A turn that ended during a read needs a newer snapshot. Other windows share it.
  const sameTurn = Date.now() - (entry.turnReadAt ?? 0) < SAME_TURN_MS
  if (afterTurn && entry.pending && !sameTurn) {
    await entry.pending
  }
  if (!entry.pending && (afterTurn || Date.now() >= entry.nextRead)) {
    entry.turnReadAt = afterTurn ? Date.now() : undefined
    entry.pending = readQuota(baseUrl, owner, entry).finally(() => {
      entry.pending = undefined
    })
  }
  await entry.pending
  const current = serviceSite()
  if (current.baseUrl !== baseUrl || current.activeOwner !== owner) {
    return null
  }
  const { quota, nextRead, updatedAt, failures } = entry
  return { quota, nextRead, updatedAt, failures }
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
    // Sites older than the quota feature have no such route.
    const quota: MemberQuota | undefined =
      response.status === 404
        ? { state: 'disabled' }
        : response.ok
          ? parseMemberQuota(await response.json())
          : undefined
    login.assertCurrent()
    if (quota) {
      entry.quota = quota
      entry.updatedAt = started
      entry.failures = 0
      return
    }
  } catch {
    // A display-only read cannot invalidate a login or gate a send.
  }
  entry.failures++
}
