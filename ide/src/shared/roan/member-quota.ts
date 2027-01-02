export type VendorUsage = { claude: string; gpt: string; other?: string }
export type QuotaDetails = { limit: string; used: string } & VendorUsage
export type LimitedQuota = {
  remaining: string
  state: 'ok' | 'low' | 'exhausted'
  details?: QuotaDetails
}
export type UnlimitedQuota = { state: 'unlimited'; used?: string; vendors?: VendorUsage }
export type MemberQuota = LimitedQuota | UnlimitedQuota | { state: 'disabled' }
/** A null quota has never been read. `failures` counts reads since the last success. */
export type QuotaSnapshot = {
  quota: MemberQuota | null
  nextRead: number
  updatedAt: number
  failures: number
}

export function isLimitedQuota(quota: { state: string } | null): quota is LimitedQuota {
  return quota?.state === 'ok' || quota?.state === 'low' || quota?.state === 'exhausted'
}

function amount(value: unknown): value is string {
  return typeof value === 'string' && /^\d+\.\d{2}$/.test(value)
}

// These strings are already rounded by the site. Never reconstruct totals from vendor rows.
function vendorUsage(rows: unknown): VendorUsage | undefined {
  if (!Array.isArray(rows)) {
    return
  }
  const result: VendorUsage = { claude: '0.00', gpt: '0.00' }
  for (const row of rows) {
    if (!row || typeof row !== 'object' || !amount(row.usd)) {
      return
    }
    if (row.vendor === 'claude' || row.vendor === 'gpt') {
      const vendor: 'claude' | 'gpt' = row.vendor
      result[vendor] = row.usd
    } else if (row.vendor === 'other' && row.usd !== '0.00') {
      result.other = row.usd
    }
  }
  return result
}

// An unknown response is a failed read, not a change to the member's allowance.
export function parseMemberQuota(value: unknown): MemberQuota | undefined {
  if (!value || typeof value !== 'object') {
    return
  }
  const { enabled, unlimited, price_basis, remaining_usd, state, limit_usd, used_usd, by_vendor } =
    value as Record<string, unknown>
  if (enabled === false) {
    return { state: 'disabled' }
  }
  const vendors = vendorUsage(by_vendor)
  if (unlimited === true || state === 'unlimited') {
    if (price_basis !== 'official' || !amount(used_usd)) {
      return { state: 'unlimited' }
    }
    return { state: 'unlimited', used: used_usd, ...(vendors ? { vendors } : {}) }
  }
  if (
    enabled !== true ||
    unlimited !== false ||
    price_basis !== 'official' ||
    !amount(remaining_usd) ||
    (state !== 'ok' && state !== 'low' && state !== 'exhausted')
  ) {
    return
  }
  const details =
    vendors && amount(limit_usd) && amount(used_usd)
      ? { limit: limit_usd, used: used_usd, ...vendors }
      : undefined
  if (!details && by_vendor !== undefined) {
    return
  }
  return { remaining: remaining_usd, state, ...(details ? { details } : {}) }
}

export const MEMBER_QUOTA_EXHAUSTED = 'MEMBER_QUOTA_EXHAUSTED'

export function quotaRejection(result: { status?: number; errorCode?: string; errorMsg?: string }) {
  return result.status === 402 && result.errorCode === MEMBER_QUOTA_EXHAUSTED
    ? result.errorMsg
    : undefined
}

export function quotaResponse(
  status: number,
  body: unknown,
  language?: string
): string | undefined {
  if (status !== 402 || !body || typeof body !== 'object') {
    return
  }
  const outer = body as Record<string, unknown>
  const detail =
    outer.detail && typeof outer.detail === 'object'
      ? (outer.detail as Record<string, unknown>)
      : outer
  if (
    (detail.error_code ?? detail.code ?? outer.error_code ?? outer.code) !== MEMBER_QUOTA_EXHAUSTED
  ) {
    return
  }
  const fields = ['error_msg', 'message']
  const locale = language?.split('-')[0]
  for (const field of [
    ...(locale ? fields.map((key) => `${key}_${locale}`) : []),
    ...fields,
    'detail',
    'error_msg_en',
    'message_en'
  ]) {
    const message = detail[field] ?? outer[field]
    if (typeof message === 'string' && message.trim()) {
      return message
    }
  }
  return undefined
}
