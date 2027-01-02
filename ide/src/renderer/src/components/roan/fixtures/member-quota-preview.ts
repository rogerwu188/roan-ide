import { createNonSecureContextUuid } from '../../../../../shared/identifiers/non-secure-context-uuid'
import { parseMemberQuota } from '../../../../../shared/roan/member-quota'
import type { RoanMe } from '../../../../../shared/roan/auth-types'
import { applyRoanAuthStatus } from '../roan-auth-state'

const MEMBER: RoanMe = { name: '林宁', email: 'lin@example.com', live_v1: true }

export function installQuotaPreview(
  state: 'exhausted' | 'low' | 'ok' | 'unlimited' = 'ok',
  me = MEMBER,
  siteName = '示例工作室'
) {
  const [used, remaining, claude] = {
    exhausted: ['50.00', '0.00', '39.68'],
    low: ['45.00', '5.00', '34.68'],
    ok: ['31.42', '18.58', '21.10'],
    unlimited: ['31.42', null, '21.10']
  }[state]
  const quota = parseMemberQuota({
    enabled: true,
    unlimited: state === 'unlimited',
    price_basis: 'official',
    state,
    limit_usd: state === 'unlimited' ? null : '50.00',
    used_usd: used,
    remaining_usd: remaining,
    by_vendor: [
      { vendor: 'claude', usd: claude },
      { vendor: 'gpt', usd: '10.32' }
    ]
  })
  Object.assign(window.api, {
    roan: {
      getMemberQuota: async () => ({
        quota,
        updatedAt: Date.now(),
        nextRead: Date.now() + 30_000,
        failures: 0
      }),
      getPoolChatSupport: async () => ({ mode: 'live' })
    }
  })
  applyRoanAuthStatus({
    baseUrl: 'https://mirror.invalid',
    siteName,
    reviewOwner: createNonSecureContextUuid(),
    source: 'keychain',
    configured: true,
    keyPrefix: null,
    me
  })
}

export function clearQuotaPreview() {
  applyRoanAuthStatus(null)
  Reflect.deleteProperty(window.api, 'roan')
}

export async function checkPreviewDetails(expected = '$50.00,$31.42,$18.58,$21.10,$10.32') {
  await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
  const amounts = Array.from(
    document.querySelectorAll('[data-member-quota-details] dd'),
    (el) => el.textContent
  )
  if (amounts.join(',') !== expected) {
    throw new Error(`Missing or inconsistent quota details: ${amounts.join(',')}`)
  }
}
