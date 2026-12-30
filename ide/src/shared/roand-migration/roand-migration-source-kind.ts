/** Legacy SSH omits source.kind to preserve signed bytes/digests. Other kinds must set kind and omit sshTargetId:
 * older destinations strip unknown fields, then fail parsing instead of importing a non-SSH source as SSH. */
import type {
  RoandMigrationLocalWslManifestSource,
  RoandMigrationManifestSource,
  RoandMigrationSshManifestSource
} from './roand-migration-manifest'
import { ROAND_MIGRATION_LOCAL_WSL_SOURCE_RUNTIME_CAPABILITY } from '../remote-runtime/protocol/roand-runtime-capabilities'

export const ROAND_MIGRATION_SSH_RELAY_SOURCE_KIND = 'ssh-relay' as const

/** Non-SSH kinds and the destination capability that proves a destination parses each one. */
export const ROAND_MIGRATION_SOURCE_KIND_CAPABILITIES = {
  'local-wsl': ROAND_MIGRATION_LOCAL_WSL_SOURCE_RUNTIME_CAPABILITY
} as const

export type RoandMigrationNonSshSourceKind = keyof typeof ROAND_MIGRATION_SOURCE_KIND_CAPABILITIES
export type RoandMigrationSourceKind =
  | typeof ROAND_MIGRATION_SSH_RELAY_SOURCE_KIND
  | RoandMigrationNonSshSourceKind

export const ROAND_MIGRATION_SOURCE_KIND_UNKNOWN = 'roand_migration_source_kind_unknown'

/** A manifest source as it travels: this build may not know every field a newer peer signed. */
export type RoandMigrationWireSource = Readonly<Record<string, unknown>>

export function roandMigrationManifestSourceKind(
  source: RoandMigrationWireSource
): RoandMigrationSourceKind {
  if (source.kind === undefined) {
    return ROAND_MIGRATION_SSH_RELAY_SOURCE_KIND
  }
  // An explicit 'ssh-relay' is refused too: SSH has exactly one encoding, so one digest.
  if (isNonSshSourceKind(source.kind)) {
    return source.kind
  }
  throw new Error(ROAND_MIGRATION_SOURCE_KIND_UNKNOWN)
}

function isNonSshSourceKind(kind: unknown): kind is RoandMigrationNonSshSourceKind {
  return typeof kind === 'string' && Object.hasOwn(ROAND_MIGRATION_SOURCE_KIND_CAPABILITIES, kind)
}

/** The capability a destination must advertise before it may see this source; null for SSH. */
export function requiredRoandMigrationSourceCapability(
  source: RoandMigrationWireSource
): string | null {
  const kind = roandMigrationManifestSourceKind(source)
  return kind === ROAND_MIGRATION_SSH_RELAY_SOURCE_KIND
    ? null
    : ROAND_MIGRATION_SOURCE_KIND_CAPABILITIES[kind]
}

export function isRoandMigrationLocalWslSource(
  source: RoandMigrationManifestSource
): source is RoandMigrationLocalWslManifestSource {
  return 'kind' in source && source.kind === 'local-wsl'
}

/** For the SSH conversion's own steps: a WSL manifest reaching them is a bug, never a fallback. */
export function requireRoandMigrationSshSource(
  source: RoandMigrationManifestSource
): RoandMigrationSshManifestSource {
  if (isRoandMigrationLocalWslSource(source)) {
    throw new Error('roand_migration_source_not_ssh')
  }
  return source
}
