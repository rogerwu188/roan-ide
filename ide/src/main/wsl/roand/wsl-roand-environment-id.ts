import { wslDistroHolderKey } from '../discovery/wsl-distro-holder-record'
import type { WslRoandHostTarget } from './wsl-roand-host-target'

const WSL_ROAND_ENVIRONMENT_ID_PREFIX = 'wsl:'

/** Every registered WSL host's environment id. */
export function defaultWslRoandEnvironmentId(distro: string): string {
  return `${WSL_ROAND_ENVIRONMENT_ID_PREFIX}${wslDistroHolderKey(distro)}`
}

/** Synchronous, for callers that only hold an environment id. */
export function isWslRoandEnvironmentId(environmentId: string): boolean {
  return environmentId.startsWith(WSL_ROAND_ENVIRONMENT_ID_PREFIX)
}

/** The deploy target for a distro; an explicit environment id or label wins. */
export function wslRoandHostTarget(
  distro: string,
  options: { environmentId?: string; label?: string }
): WslRoandHostTarget {
  return {
    kind: 'wsl',
    id: options.environmentId ?? defaultWslRoandEnvironmentId(distro),
    distro,
    label: options.label ?? distro
  }
}
