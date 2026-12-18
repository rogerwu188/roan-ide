import type { SshTarget, SshTargetOwner } from './ssh-types'

/** The runtime id phase-3 builds wrote into `owner` before the fence moved to `roandFence`. */
const LEGACY_MANAGED_ROAND_RUNTIME_ID_PREFIX = 'managed-roand:'

/** The managed ROAN IDE server this host serves, or null for a direct SSH host. */
export function getManagedRoandFenceEnvironmentId(
  target: Pick<SshTarget, 'roandFence'> | undefined
): string | null {
  return target?.roandFence?.environmentId || null
}

/** Every server id a managed-host claim names: its fence and any unfinished setup. */
export function getManagedRoandClaimEnvironmentIds(
  target: Pick<SshTarget, 'roandFence' | 'roandProvisioning'>
): string[] {
  return [target.roandFence?.environmentId, target.roandProvisioning?.requestId].filter(
    (id): id is string => id !== undefined
  )
}

/** Reads a legacy `owner` fence, only to migrate it to `roandFence` on load. */
export function getLegacyManagedRoandOwnerEnvironmentId(
  owner: SshTargetOwner | undefined
): string | null {
  if (!owner?.runtimeId.startsWith(LEGACY_MANAGED_ROAND_RUNTIME_ID_PREFIX)) {
    return null
  }
  return owner.runtimeId.slice(LEGACY_MANAGED_ROAND_RUNTIME_ID_PREFIX.length) || null
}

export function isEphemeralRuntimeSshOwner(owner: SshTargetOwner | undefined): boolean {
  return (
    owner?.type === 'on-demand-runtime' && getLegacyManagedRoandOwnerEnvironmentId(owner) === null
  )
}

/** Every VM a recipe makes shares its label, so the runtime id keeps their server names unique. */
export function managedRoandServerName(target: Pick<SshTarget, 'label' | 'owner'>): string {
  const runtimeId = isEphemeralRuntimeSshOwner(target.owner) ? target.owner?.runtimeId : undefined
  return runtimeId ? `${target.label} VM ${runtimeId.slice(-8)}` : target.label
}

/** Refusal for a new desktop automation on a host whose managed ROAN IDE server owns its automations. */
export function moveProjectToManagedHostFirst(host: string): string {
  return `Move this project to ${host} first.`
}
