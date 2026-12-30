import type { ManagedRoandPreloadApi } from '../../../../../preload/api/runtime/managed-roand-api'
import { isWebClientLocation } from '@/app-shell/platform/web-client-location'

/** Web fallback stubs cannot manage SSH hosts. */
export function getManagedRoandApi(): ManagedRoandPreloadApi | undefined {
  return isWebClientLocation() ? undefined : window.api.runtimeEnvironments.managedRoand
}
