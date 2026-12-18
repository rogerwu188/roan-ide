import type { SshManagedServerStatus } from './ssh-types'

/** Unserved hosts block new ROAN IDE terminals; bridged hosts remain connected for their old terminals. */
export function isSshHostMoveBlocked(status: SshManagedServerStatus | undefined): boolean {
  return status?.kind === 'relay' && !status.bridged
}
