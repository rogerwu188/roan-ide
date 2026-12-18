import { RoandBindAddressError } from '../../../shared/remote-runtime/roand-lifecycle/roand-bind-address'
import { RoandBundledRuntimeError } from '../runtime-launch/roand-bundled-runtime'
import { RoandInstanceLockError } from '../instance-lock/roand-data-root-privacy'
import { ProfileStateAccessError } from '../../persistence/profile-state/access/profile-state-access-error'
import { ROAND_EXIT_CONFIGURATION } from './roand-configuration-exit'
import { SINGLE_INSTANCE_ALREADY_RUNNING_EXIT_CODE } from '../../../shared/app-lifecycle/launch/single-instance-exit-code'
import { ROAND_EXIT_TERMINALS_NOT_DURABLE } from '../../../shared/remote-runtime/serve-supervisor/serve-supervised-terminal-durability'
import { RoandTerminalsNotDurableError } from './roand-serve-supervision'

export const ROAND_EXIT_FAILED = 1

export function resolveRoandExitCode(error: unknown): number {
  // Supervisors wait for an existing holder instead of abandoning the host.
  if (
    error instanceof RoandInstanceLockError &&
    error.code === 'roand_instance_lock_holder_unverifiable'
  ) {
    return SINGLE_INSTANCE_ALREADY_RUNNING_EXIT_CODE
  }
  if (error instanceof RoandTerminalsNotDurableError) {
    return ROAND_EXIT_TERMINALS_NOT_DURABLE
  }
  return error instanceof RoandInstanceLockError ||
    error instanceof RoandBindAddressError ||
    error instanceof RoandBundledRuntimeError ||
    error instanceof ProfileStateAccessError
    ? ROAND_EXIT_CONFIGURATION
    : ROAND_EXIT_FAILED
}
