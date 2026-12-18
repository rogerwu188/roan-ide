import { hasModernAutomationLaunchSetup } from '../../../../shared/automations/launch/automation-launch-setup'
import { automationCanonicalLaunchSetup } from '../../../../shared/automations/launch/automation-canonical-launch-setup'
import { AUTOMATION_LAUNCH_SETUP_RUNTIME_CAPABILITY } from '../../../../shared/automations/automation-runtime-capabilities'
import {
  parseRoandMigrationCatalogAbortResult,
  parseRoandMigrationCatalogState
} from '../../../../shared/roand-migration/roand-migration-catalog-state'

import type {
  RoandMigrationCatalogAbortResult,
  RoandMigrationCatalogState,
  RoandMigrationManifest
} from '../../../../shared/roand-migration/roand-migration-manifest'

import {
  findUnsupportedMigrationBlobKind,
  roandMigrationBlobKindUnsupportedBlocker
} from '../../../../shared/roand-migration/roand-migration-blob-transfer'

import type { RoandMigrationBlobDescriptor } from '../../../../shared/roand-migration/roand-migration-blob-transfer'
import { roandMigrationManifestBlobs } from '../../../../shared/roand-migration/roand-migration-automation-run-history'
import { parsePairingCode } from '../../../../shared/remote-runtime/pairing/pairing'
import { assertRoandMigrationRequestFits } from './roand-migration-request-budget'
import { hasExtraAgentArgs } from '../../../../shared/agent-launch/startup/automation-extra-agent-args'
import { requiredRoandMigrationSourceCapability } from '../../../../shared/roand-migration/roand-migration-source-kind'
import type { CatalogRequestOptions } from './roand-migration-request'
import { sendSupportedMigrationRequest } from './roand-migration-request'

type RoandCatalogMigrationOperation = 'abort' | 'commit' | 'stage' | 'state'

const METHOD_BY_OPERATION: Record<RoandCatalogMigrationOperation, string> = {
  abort: 'roand.migration.abortCatalog',
  commit: 'roand.migration.commitCatalog',
  stage: 'roand.migration.stageCatalog',
  state: 'roand.migration.catalogState'
}

export function stageRemoteRoandMigrationCatalog(
  pairingCode: string,
  manifest: RoandMigrationManifest,
  options: CatalogRequestOptions = {}
): Promise<RoandMigrationCatalogState> {
  return requestCatalogState(pairingCode, 'stage', manifest, options)
}

/** Expected blobs make the destination refuse incomplete commits. */
export async function commitRemoteRoandMigrationCatalog(
  pairingCode: string,
  manifest: RoandMigrationManifest,
  options: CatalogRequestOptions & {
    expectedBlobs?: readonly RoandMigrationBlobDescriptor[]
  } = {}
): Promise<RoandMigrationCatalogState> {
  const result = await request(pairingCode, 'commit', manifest, options, options.expectedBlobs)
  return parseRoandMigrationCatalogState(result, manifest)
}

export function readRemoteRoandMigrationCatalogState(
  pairingCode: string,
  manifest: RoandMigrationManifest,
  options: CatalogRequestOptions = {}
): Promise<RoandMigrationCatalogState> {
  return requestCatalogState(pairingCode, 'state', manifest, options)
}

export async function abortRemoteRoandMigrationCatalog(
  pairingCode: string,
  manifest: RoandMigrationManifest,
  options: CatalogRequestOptions = {}
): Promise<RoandMigrationCatalogAbortResult> {
  const result = await request(pairingCode, 'abort', manifest, options)
  const parsed = parseRoandMigrationCatalogAbortResult(result, manifest)
  // Older already-absent replies prove no durability, unlike real aborts.
  if (parsed.state === 'absent' && !parsed.aborted && parsed.durableAbsent !== true) {
    throw new Error('roand_migration_abort_durability_unverifiable:destination_update_required')
  }
  return parsed
}

async function requestCatalogState(
  pairingCode: string,
  operation: Exclude<RoandCatalogMigrationOperation, 'abort'>,
  manifest: RoandMigrationManifest,
  options: CatalogRequestOptions
): Promise<RoandMigrationCatalogState> {
  const result = await request(pairingCode, operation, manifest, options)
  return parseRoandMigrationCatalogState(result, manifest)
}

async function request(
  pairingCode: string,
  operation: RoandCatalogMigrationOperation,
  manifest: RoandMigrationManifest,
  options: CatalogRequestOptions,
  expectedBlobs: readonly RoandMigrationBlobDescriptor[] = []
): Promise<unknown> {
  const pairing = parsePairingCode(pairingCode)
  if (!pairing) {
    throw new Error('roand_migration_pairing_code_invalid')
  }
  // Preserve exact { manifest } wire shape for blob-free and SSH moves.
  const params = expectedBlobs.length > 0 ? { manifest, expectedBlobs } : { manifest }
  // Validation-size limits can exceed sealed-frame capacity; reject before the host closes the socket.
  assertRoandMigrationRequestFits(params)
  const imports = operation === 'stage' || operation === 'commit'
  const carriesExtraAgentArgs =
    imports &&
    (manifest.payload.dormantState?.automations ?? []).some((automation) =>
      hasExtraAgentArgs(automation.extraAgentArgs)
    )
  // An older host would drop the blob a manifest names and import without its rows.
  const requiredBlobs = imports
    ? [...expectedBlobs, ...roandMigrationManifestBlobs(manifest)]
    : expectedBlobs
  const response = await sendSupportedMigrationRequest(
    pairing,
    METHOD_BY_OPERATION[operation],
    params,
    options,
    carriesExtraAgentArgs,
    // Recheck source capabilities on every operation; older hosts may misparse non-SSH sources.
    requiredRoandMigrationSourceCapability(manifest.source),
    // Hosts without blob capability would strip expectedBlobs and commit unchecked.
    (capabilities) => {
      if (
        imports &&
        (manifest.payload.dormantState?.automations ?? []).some((automation) =>
          hasModernAutomationLaunchSetup(automationCanonicalLaunchSetup(automation))
        ) &&
        !capabilities.includes(AUTOMATION_LAUNCH_SETUP_RUNTIME_CAPABILITY)
      ) {
        throw new Error(
          'Update ROAN IDE on the destination host to keep automation agent launch settings.'
        )
      }
      const unsupported = findUnsupportedMigrationBlobKind(requiredBlobs, capabilities)
      if (unsupported) {
        throw new Error(roandMigrationBlobKindUnsupportedBlocker(unsupported))
      }
    }
  )
  if (!response.ok) {
    throw new Error(`roand_migration_${operation}_failed:${response.error.message}`)
  }
  return response.result
}
