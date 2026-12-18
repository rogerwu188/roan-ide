/** Unknown failures, including older hosts without census support, stay unverifiable and never mean zero live terminals. */
import {
  ROAND_MANAGED_STOP_FENCE_RUNTIME_CAPABILITY,
  ROAND_TERMINAL_CENSUS_RUNTIME_CAPABILITY
} from '../../../shared/remote-runtime/protocol/roand-runtime-capabilities'
import { ELECTRON_REMOTE_RUNTIME_CLIENT_CAPABILITIES } from '../../../shared/remote-runtime/protocol/electron-remote-runtime-client-capabilities'
import type { PairedRuntimeConnection } from '../../../shared/remote-runtime/pairing/paired-runtime-connection'
import {
  getPreferredPairedRuntimeConnection,
  type KnownRuntimeEnvironment
} from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import {
  ROAND_TERMINAL_CENSUS_METHOD,
  RoandTerminalCensusSchema,
  type RoandTerminalCensus,
  UNVERIFIABLE_ROAND_TERMINAL_CENSUS
} from '../../../shared/remote-runtime/roand-lifecycle/roand-terminal-census'
import { sendRemoteRuntimeRequestOnSocket } from '../../../shared/remote-runtime/requests/remote-runtime-request-socket'
import type { RoandActivationRecord } from '../activation/roand-activation-record'
import { ensureRoandManagedTunnel } from './roand-managed-tunnel'
import { verifyRoandManagedServing } from './roand-managed-serving-verify'

export type RoandTerminalCensusRequestOptions = {
  releaseFinishedAutomationTerminals?: boolean
  /** Close the server's terminal admission this long before counting; 0 reopens it. */
  closeAdmissionForMs?: number
  admissionFenceId?: string
}

/** Wake idle servers behind ensured tunnels; failed wake/tunnel stays unverifiable. */
export async function collectManagedTerminalCensus(
  userDataPath: string,
  environment: KnownRuntimeEnvironment,
  record: RoandActivationRecord,
  timeoutMs = 15_000,
  options: RoandTerminalCensusRequestOptions = {}
): Promise<RoandTerminalCensus> {
  if (!record.active) {
    return { liveSessions: 0, startedSinceActivation: 0, daemonProtocolVersion: null }
  }
  const activatedAt = record.activatedAt ? Date.parse(record.activatedAt) : Number.NaN
  if (!Number.isFinite(activatedAt) || activatedAt < 0) {
    return UNVERIFIABLE_ROAND_TERMINAL_CENSUS
  }
  try {
    // Use the tunnel's returned pairing; re-pairing may have retired the caller's token.
    const current = await ensureRoandManagedTunnel(userDataPath, environment.id)
    // Wake before census, except for reopen: a stopped server has no admission to release.
    if (options.closeAdmissionForMs !== 0) {
      await verifyRoandManagedServing(userDataPath, environment.id)
    }
    return await requestRoandTerminalCensus(
      getPreferredPairedRuntimeConnection(current),
      activatedAt,
      timeoutMs,
      options
    )
  } catch {
    return UNVERIFIABLE_ROAND_TERMINAL_CENSUS
  }
}

export async function requestRoandTerminalCensus(
  connection: PairedRuntimeConnection,
  activatedAt: number,
  timeoutMs = 15_000,
  options: RoandTerminalCensusRequestOptions = {}
): Promise<RoandTerminalCensus> {
  try {
    const response = await sendRemoteRuntimeRequestOnSocket<unknown>(
      connection,
      ROAND_TERMINAL_CENSUS_METHOD,
      {
        activatedAt,
        ...(options.releaseFinishedAutomationTerminals
          ? { releaseFinishedAutomationTerminals: true }
          : {}),
        // Older servers safely omit both unsupported admission request and reply fields.
        ...(options.closeAdmissionForMs === undefined
          ? {}
          : { closeAdmissionForMs: options.closeAdmissionForMs }),
        ...(options.admissionFenceId ? { admissionFenceId: options.admissionFenceId } : {})
      },
      timeoutMs,
      undefined,
      (status) => {
        if (
          !status.ok ||
          !status.result.capabilities?.includes(ROAND_TERMINAL_CENSUS_RUNTIME_CAPABILITY)
        ) {
          throw new Error('This host’s ROAN IDE server does not report a terminal census.')
        }
        if (
          options.admissionFenceId &&
          !status.result.capabilities?.includes(ROAND_MANAGED_STOP_FENCE_RUNTIME_CAPABILITY)
        ) {
          throw new Error(
            'This host’s ROAN IDE server does not support a managed stop admission fence.'
          )
        }
      },
      undefined,
      ELECTRON_REMOTE_RUNTIME_CLIENT_CAPABILITIES,
      undefined,
      undefined
    )
    return response.ok
      ? { ...RoandTerminalCensusSchema.parse(response.result), answered: true }
      : UNVERIFIABLE_ROAND_TERMINAL_CENSUS
  } catch {
    return UNVERIFIABLE_ROAND_TERMINAL_CENSUS
  }
}
