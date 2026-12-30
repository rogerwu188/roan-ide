import type { SshTarget } from '../../../shared/remote-runtime/ssh/ssh-types'
import type { WslRoandHostTarget } from '../../wsl/roand/wsl-roand-host-target'
import type { RemoteInstallTransport } from './remote-install-transport'
import type { RoandLaunchDetach } from './roand-remote-launch'

/** Host target for in-place local Linux roand management without SSH or WSL. */
export type LocalRoandHostTarget = {
  readonly kind: 'local'
  readonly id: string
  readonly label: string
}

/** Only id/label have the same meaning across host kinds. */
export type RoandHostTarget = SshTarget | WslRoandHostTarget | LocalRoandHostTarget

export function isWslRoandHostTarget(target: RoandHostTarget): target is WslRoandHostTarget {
  return 'kind' in target && target.kind === 'wsl'
}

export function isLocalRoandHostTarget(target: RoandHostTarget): target is LocalRoandHostTarget {
  return 'kind' in target && target.kind === 'local'
}

export type RoandHostTransport = RemoteInstallTransport & {
  readonly cleanupTransport?: RoandHostTransport
  getTarget(): RoandHostTarget
  /** Absent on SSH, which detaches with nohup. */
  readonly roandLaunchDetach?: RoandLaunchDetach
  /** Pass client-only host facts at launch; SSH adds none. */
  readonly roandLaunchEnv?: (
    launch: RoandLaunchEnvRequest
  ) => Promise<readonly RoandLaunchEnvEntry[]>
  /** The same host with `signal` also cancelling every command; its cleanup transport stays uncancelled. */
  readonly withOperationSignal?: (signal: AbortSignal) => RoandHostTransport
  /** POSIX transport whose every host command first runs the fence statement. */
  readonly withCommandFence?: (fence: string) => RoandHostTransport
}

/** The slot being launched; entries only its own build understands must check the version. */
export type RoandLaunchEnvRequest = { readonly fullVersion: string }

/** `keep-existing` applies the value only when the launching shell has none, so a user's own setting wins. */
export type RoandLaunchEnvEntry = readonly [name: string, value: string, mode?: 'keep-existing']
