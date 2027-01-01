import { createNonSecureContextUuid } from '../../../../../shared/identifiers/non-secure-context-uuid'
import { parseMemberQuota } from '../../../../../shared/roan/member-quota'
import { applyRoanAuthStatus } from '../roan-auth-state'

export function installQuotaPreview(state: 'exhausted' | 'low' | 'ok' = 'ok') {
  const [used, remaining, claude] = {
    exhausted: ['50.00', '0.00', '39.68'],
    low: ['45.00', '5.00', '34.68'],
    ok: ['31.42', '18.58', '21.10']
  }[state]
  const quota = parseMemberQuota({
    enabled: true,
    unlimited: false,
    price_basis: 'official',
    state,
    limit_usd: '50.00',
    used_usd: used,
    remaining_usd: remaining,
    by_vendor: [
      { vendor: 'claude', usd: claude },
      { vendor: 'gpt', usd: '10.32' }
    ]
  })
  Object.assign(window.api, {
    roan: {
      getMemberQuota: async () => ({ quota, updatedAt: Date.now(), nextRead: Date.now() + 30_000 }),
      getPoolChatSupport: async () => ({ mode: 'live' })
    }
  })
  applyRoanAuthStatus({
    baseUrl: 'https://mirror.invalid',
    siteName: '示例工作室',
    reviewOwner: createNonSecureContextUuid(),
    source: 'keychain',
    configured: true,
    keyPrefix: null,
    me: { name: '林宁', email: 'lin@example.com', live_v1: true }
  })
}

export function clearQuotaPreview() {
  applyRoanAuthStatus(null)
  Reflect.deleteProperty(window.api, 'roan')
}

export async function checkPreviewDetails() {
  await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
  const amounts = Array.from(
    document.querySelectorAll('[data-member-quota-details] dd'),
    (el) => el.textContent
  )
  if (amounts.join(',') !== '$50.00,$31.42,$18.58,$21.10,$10.32') {
    throw new Error(`Missing or inconsistent quota details: ${amounts.join(',')}`)
  }
}
