// Open forwards prove no identity; require an authenticated status call from the pinned server.
import { parsePairingCode } from '../../../shared/remote-runtime/pairing/pairing'
import {
  pairedRuntimeConnectionFromOffer,
  type PairedRuntimeConnection
} from '../../../shared/remote-runtime/pairing/paired-runtime-connection'
import { ROAND_MANAGED_REMOTE_PORT } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import {
  isRecoverableRemoteRuntimeConnectionError,
  toRemoteRuntimeClientErrorLike
} from '../../../shared/remote-runtime/remote-runtime-client-error-classification'
import { RemoteRuntimeClientError } from '../../../shared/remote-runtime/remote-runtime-client-error'
import {
  getPreferredPairedRuntimeConnection,
  type KnownRuntimeEnvironment
} from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import { verifyRuntimePairingIdentity } from '../../runtime/hosts/identity/runtime-environment-identity-verification'
import type { ServeReadiness } from '../../server/serve-readiness'
import { roandBoundPort } from './roand-managed-bound-port'
import { tunneledRoandPairingCode } from './roand-tunneled-pairing'
import { RoandManagedPairingRepairFailedError } from './roand-managed-pairing-repair-failure'
import { quotePosixShellUnlessPlain } from '../../../shared/shell/launch/shell-argument-quoting'
import { RUNTIME_SERVER_REPLACED_STATUS_CODE } from '../../../shared/remote-runtime/host-status/runtime-host-status'

/** Unreachable proves no identity; unpaired is a refusal sealed by the pinned server key. */
export type RoandTunnelIdentity =
  | { verdict: 'verified' }
  /** `sealed`: the pinned key's handshake itself refused (close 4001/4003), not a guess from an odd answer. */
  | { verdict: 'foreign' | 'unreachable' | 'unpaired'; detail: string; sealed?: true }

export const ROAND_IDENTITY_MISMATCH_CODE = 'roand_identity_mismatch'

/** `foreign-port`: another process answered; `replaced-server`: the host's own slot serves another key. */
export type RoandIdentityMismatchKind = 'foreign-port' | 'replaced-server'

export class RoandManagedIdentityError extends Error {
  readonly code = ROAND_IDENTITY_MISMATCH_CODE
  private constructor(
    readonly kind: RoandIdentityMismatchKind,
    explanation: string,
    detail: string,
    /** A sealed refusal, not a catch-all `foreign` answer a restart can produce. */
    readonly sealed = false,
    /** A pinned WSL host's server now holds another key; already WSL-worded, never wrapped twice. */
    readonly wslHostKeyChanged = false
  ) {
    super(`${ROAND_IDENTITY_MISMATCH_CODE}: ${explanation}: ${detail}`)
    this.name = 'RoandManagedIdentityError'
  }

  static foreignPort(
    remotePort: number,
    detail: string,
    sealed = false
  ): RoandManagedIdentityError {
    return new RoandManagedIdentityError(
      'foreign-port',
      `the server on remote port ${remotePort} is not this host’s ROAN IDE server ` +
        '(another ROAN IDE may be using that port)',
      detail,
      sealed
    )
  }

  /** SSH access alone can't re-pin a different server key, so only the user can re-pair. */
  static replacedServer(
    environment: { id: string; name: string },
    detail: string
  ): RoandManagedIdentityError {
    const environmentName = environment.name
    // Why the id: a name is free text, so pasting it into a shell could expand or pick another server.
    const selector = quotePosixShellUnlessPlain(environment.id)
    return new RoandManagedIdentityError(
      'replaced-server',
      `${environmentName} is not the ROAN IDE server this desktop paired with (ROAN IDE now connects ` +
        'to the host as a different SSH user, or the server was reinstalled), so reconnecting ' +
        `won’t restore access. To pair with the host’s current server, open the ⋯ menu on ` +
        `${environmentName} in Settings › Remote ROAN IDE Servers and choose Forget… (or run ` +
        `\`roan environment forget --environment ${selector} --yes\`), then click ` +
        'Connect on the SSH host',
      detail
    )
  }

  /** A WSL host's distro serves another key under its own account (#49180); keeps the refusal's kind. */
  static wslHostServer(
    distro: string,
    refused: RoandManagedIdentityError
  ): RoandManagedIdentityError {
    if (refused.wslHostKeyChanged) {
      return refused
    }
    const detail = refused.message.replace(`${ROAND_IDENTITY_MISMATCH_CODE}: `, '')
    return new RoandManagedIdentityError(
      refused.kind,
      wslHostServerExplanation(distro),
      detail,
      refused.sealed
    )
  }

  /** A pinned WSL host refused by a server whose account holds another key: sealed, it ends retries. */
  static wslHostKeyChanged(distro: string, detail: string): RoandManagedIdentityError {
    return new RoandManagedIdentityError(
      'foreign-port',
      wslHostServerExplanation(distro),
      detail,
      true,
      true
    )
  }
}

function wslHostServerExplanation(distro: string): string {
  return (
    `the ROAN IDE server in ${distro} is not the one this desktop paired with (it was ` +
    'reinstalled or its identity was reset), so reconnecting won’t restore access. Remove ' +
    'the WSL host and add it again'
  )
}

/** The refusal `wslHostKeyChanged` builds: this host's paired server no longer exists. */
export function isWslHostKeyChangedRefusal(error: unknown): error is RoandManagedIdentityError {
  return error instanceof RoandManagedIdentityError && error.wslHostKeyChanged
}

/** Status code of a refusal automatic retries can't clear (the pairing must change); null otherwise. */
export function managedRoandRefusalNeedingUserCode(error: unknown): string | null {
  if (error instanceof RoandManagedIdentityError && error.kind === 'replaced-server') {
    return RUNTIME_SERVER_REPLACED_STATUS_CODE
  }
  return error instanceof RoandManagedPairingRepairFailedError ? 'unauthorized' : null
}

export const ROAND_PAIRING_REJECTED_CODE = 'roand_pairing_rejected'

export class RoandManagedPairingRejectedError extends Error {
  readonly code = ROAND_PAIRING_REJECTED_CODE
  constructor(detail: string) {
    super(
      `${ROAND_PAIRING_REJECTED_CODE}: this host’s ROAN IDE server no longer accepts ` +
        `this desktop's pairing (its saved devices were reset, or this desktop was removed ` +
        `there), so reconnecting alone won't restore access: ${detail}`
    )
    this.name = 'RoandManagedPairingRejectedError'
  }
}

export function roandIdentityRefusal(
  remotePort: number,
  identity: Exclude<RoandTunnelIdentity, { verdict: 'verified' }>
): Error {
  return identity.verdict === 'unpaired'
    ? new RoandManagedPairingRejectedError(identity.detail)
    : RoandManagedIdentityError.foreignPort(remotePort, identity.detail, identity.sealed === true)
}

// Key rejection closes the socket instead of returning a status reply.
const FOREIGN_CLOSE_CODES = new Set([4001, 4003])

export function classifyRoandTunnelIdentityFailure(error: unknown): RoandTunnelIdentity {
  const detail = error instanceof Error ? error.message : String(error)
  // Only sealed access-grant refusals prove the pinned server answered.
  if (
    error instanceof RemoteRuntimeClientError &&
    error.code === 'unauthorized' &&
    error.pairingStage === 'access-grant'
  ) {
    return { verdict: 'unpaired', detail }
  }
  if (error instanceof RemoteRuntimeClientError && FOREIGN_CLOSE_CODES.has(error.closeCode ?? 0)) {
    return { verdict: 'foreign', detail, sealed: true }
  }
  return isRecoverableRemoteRuntimeConnectionError(toRemoteRuntimeClientErrorLike(error))
    ? { verdict: 'unreachable', detail }
    : { verdict: 'foreign', detail }
}

export async function verifyRoandPairingIdentity(
  connection: PairedRuntimeConnection,
  expected: Pick<KnownRuntimeEnvironment, 'runtimeId' | 'pairedDeviceId'>
): Promise<RoandTunnelIdentity> {
  try {
    await verifyRuntimePairingIdentity(connection, expected)
    return { verdict: 'verified' }
  } catch (error) {
    return classifyRoandTunnelIdentityFailure(error)
  }
}

export function verifyManagedRoandTunnelIdentity(
  environment: KnownRuntimeEnvironment
): Promise<RoandTunnelIdentity> {
  if (!environment.roandDeployment) {
    return Promise.resolve({ verdict: 'verified' })
  }
  // Runtime/device IDs can change or become stale; pinned-key handshake and token acceptance prove identity.
  return verifyRoandPairingIdentity(getPreferredPairedRuntimeConnection(environment), {
    runtimeId: null
  })
}

/** Fresh deploys have no saved pairing; reread readiness after foreign answers to follow port changes. */
export function deployedRoandTunnelChecks(
  initial: ServeReadiness,
  rereadReadiness: () => Promise<ServeReadiness>
) {
  let readiness = initial
  return {
    readiness: () => readiness,
    remotePort: roandBoundPort(initial) ?? ROAND_MANAGED_REMOTE_PORT,
    rereadRemotePort: async () => {
      readiness = await rereadReadiness()
      return roandBoundPort(readiness) ?? ROAND_MANAGED_REMOTE_PORT
    },
    verify: async (localPort: number): Promise<RoandTunnelIdentity> => {
      const pairing = parsePairingCode(tunneledRoandPairingCode(readiness, localPort))
      return pairing
        ? verifyRoandPairingIdentity(pairedRuntimeConnectionFromOffer(pairing), {
            runtimeId: readiness.runtimeId || null
          })
        : { verdict: 'foreign', detail: 'This host’s ROAN IDE server published an invalid pairing.' }
    }
  }
}
