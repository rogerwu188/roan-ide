import { poolQuotaScene } from './fixtures/pool-quota-preview'

export const available = poolQuotaScene(880, false)
export const exhausted = poolQuotaScene(880, true)
export const details = poolQuotaScene(880, false, 'details')
export const low = poolQuotaScene(320, false, 'low')
