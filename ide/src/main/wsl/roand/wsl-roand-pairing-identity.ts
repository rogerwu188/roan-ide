import { pairedRuntimeConnectionFromOffer } from '../../../shared/remote-runtime/pairing/paired-runtime-connection'
import { parsePairingCode } from '../../../shared/remote-runtime/pairing/pairing'
import type { PairingOffer } from '../../../shared/remote-runtime/pairing/mobile-relay-pairing-offer'
import type { ServeReadiness } from '../../server/serve-readiness'
import {
  RoandManagedIdentityError,
  roandIdentityRefusal,
  verifyRoandPairingIdentity,
  type RoandTunnelIdentity
} from '../../managed-server/lifecycle/roand-managed-tunnel-identity'
import { tunneledRoandPairingCode } from '../../managed-server/lifecycle/roand-tunneled-pairing'
import { getPreferredPairingOffer } from '../../../shared/remote-runtime/host-catalog/runtime-environments'
import {
  buildWithPairingRepair,
  type ManagedRoandPairingRecovery
} from '../../managed-server/lifecycle/roand-managed-tunnel-pairing-recovery'
import type { WslRoandLaunch } from './wsl-roand-launch-contract'

/** The managed repair gate a refused enrolled token goes through, for one WSL host. */
export type WslRoandPairingRecovery = Omit<ManagedRoandPairingRecovery, 'ensure'> & {
  environmentId: string
}

/** Reconnect with enrolled token/pinned host key. Repair refusal once through the gate and verify the replacement; startup offers are for enrollment only. */
export async function resolveWslRoandPairing(
  launch: Extract<WslRoandLaunch, { outcome: 'ready' }>,
  localPort: number,
  paired: PairingOffer | null,
  verifyIdentity = verifyWslRoandIdentity,
  recovery?: WslRoandPairingRecovery
): Promise<string> {
  const verified = (offer: PairingOffer | null) =>
    verifyWslRoandPairing(launch, localPort, offer, verifyIdentity)
  // First-time pairing has no enrolled token to repair.
  if (!recovery || !paired) {
    return verified(paired)
  }
  let pairingOffer = ''
  await withWslIdentityWording(launch.distro, () =>
    buildWithPairingRepair(
      {
        ...recovery,
        ensure: async (environment) => {
          pairingOffer = await verified(getPreferredPairingOffer(environment))
        }
      },
      recovery.environmentId,
      async () => {
        pairingOffer = await verified(paired)
      }
    )
  )
  return pairingOffer
}

/** An enrolled WSL host's proven refusal names WSL causes and fixes (#49180); a guess stays as it was. */
async function withWslIdentityWording(distro: string, run: () => Promise<unknown>): Promise<void> {
  try {
    await run()
  } catch (error) {
    const proven =
      error instanceof RoandManagedIdentityError &&
      (error.sealed || error.kind === 'replaced-server')
    throw proven ? RoandManagedIdentityError.wslHostServer(distro, error) : error
  }
}

async function verifyWslRoandPairing(
  launch: Extract<WslRoandLaunch, { outcome: 'ready' }>,
  localPort: number,
  paired: PairingOffer | null,
  verifyIdentity: typeof verifyWslRoandIdentity
): Promise<string> {
  const pairingOffer = tunneledRoandPairingCode(launch.readiness, localPort, paired)
  const identity = await verifyIdentity(pairingOffer, launch.readiness)
  // A reset, not a restart: the account's key differed before launch and the server serves another.
  if (identity.verdict === 'foreign' && launch.pairedKeyChanged && servesOtherKey(launch, paired)) {
    throw RoandManagedIdentityError.wslHostKeyChanged(launch.distro, identity.detail)
  }
  if (identity.verdict === 'foreign' || identity.verdict === 'unpaired') {
    throw roandIdentityRefusal(launch.port, identity)
  }
  if (identity.verdict === 'unreachable') {
    console.warn(
      `[wsl] ROAN IDE server in ${launch.distro} did not answer its bridge: ${identity.detail}`
    )
  }
  return pairingOffer
}

/** False only when the server's own startup offer names the paired key; unknown counts as other. */
function servesOtherKey(
  launch: Extract<WslRoandLaunch, { outcome: 'ready' }>,
  paired: PairingOffer | null
): boolean {
  const { pairing } = launch.readiness
  const served = pairing.available ? parsePairingCode(pairing.url)?.publicKeyB64 : undefined
  return !served || served !== paired?.publicKeyB64
}

/** Whether the server behind a WSL bridge is the roand that published `readiness`. */
export async function verifyWslRoandIdentity(
  pairingOffer: string,
  readiness: ServeReadiness
): Promise<RoandTunnelIdentity> {
  const offer = parsePairingCode(pairingOffer)
  return offer
    ? verifyRoandPairingIdentity(pairedRuntimeConnectionFromOffer(offer), {
        runtimeId: readiness.runtimeId || null
      })
    : { verdict: 'foreign', detail: 'The ROAN IDE server in WSL published an invalid pairing offer.' }
}
