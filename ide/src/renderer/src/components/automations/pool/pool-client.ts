import type { AutomationApi } from '../../../../../shared/roan/automations'

export const poolRequest: AutomationApi = async (request) => {
  try {
    return await window.api.roan.automation(request)
  } catch {
    return { ok: false, status: 0, errorCode: 'NETWORK_ERROR' }
  }
}
