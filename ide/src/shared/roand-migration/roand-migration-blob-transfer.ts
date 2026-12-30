/** Opaque migration blobs travel beside the signed catalog. Gate each kind by its destination capability:
 * older destinations drop unknown kinds, so clients must refuse before staging. */
import { z } from 'zod'
import { lazyZodSchema } from '../schema/lazy-zod-schema'
import {
  ROAND_MIGRATION_SCROLLBACK_CHUNK_BYTES,
  RoandMigrationChunkBase64Schema,
  RoandMigrationDigestSchema,
  RoandMigrationIdentitySchema,
  decodeRoandMigrationChunk
} from './roand-migration-scrollback'
import { requiredRecord } from './roand-migration-dormant-value-validation'
import { assertUniqueKeys } from './roand-migration-manifest-fields'
import { ROAND_MIGRATION_BLOB_CHANNEL_RUNTIME_CAPABILITY } from '../remote-runtime/protocol/roand-runtime-capabilities'

export const ROAND_MIGRATION_BLOB_KINDS = [
  'terminal-restore-hints',
  'shell-history',
  'agent-session-records',
  'terminal-history',
  'automation-run-history'
] as const

export type RoandMigrationBlobKind = (typeof ROAND_MIGRATION_BLOB_KINDS)[number]

type RoandMigrationBlobKindContract = {
  /** Filename-safe, dot-free and lowercase, so a key is one path segment on any filesystem. */
  key: RegExp
  maxBytes: number
  capability: string
}

const MIB = 1024 * 1024

export const ROAND_MIGRATION_BLOB_KIND_CONTRACTS: Record<
  RoandMigrationBlobKind,
  RoandMigrationBlobKindContract
> = {
  // One JSON document per migration; the received directory already scopes it to the migration.
  'terminal-restore-hints': {
    key: /^migration$/,
    maxBytes: 4 * MIB,
    capability: 'roand.migration-blob.terminal-restore-hints.v1'
  },
  // `hashWorktreeId` (16 hex) plus the shell whose history file it is.
  'shell-history': {
    key: /^[a-f0-9]{16}-(?:zsh|bash|fish)$/,
    maxBytes: 64 * MIB,
    capability: 'roand.migration-blob.shell-history.v1'
  },
  // The agent session id; agent CLIs mint lowercase UUID-like ids.
  'agent-session-records': {
    key: /^[a-z0-9][a-z0-9_-]{0,127}$/,
    maxBytes: 64 * MIB,
    capability: 'roand.migration-blob.agent-session-records.v1'
  },
  // 16 hex of the pane key's sha256; the session id it restores as travels inside.
  'terminal-history': {
    key: /^[a-f0-9]{16}$/,
    maxBytes: 16 * MIB,
    capability: 'roand.migration-blob.terminal-history.v1'
  },
  // One document per migration; the signed manifest names its digest, and commit imports it.
  'automation-run-history': {
    key: /^migration$/,
    maxBytes: 64 * MIB,
    capability: 'roand.migration-blob.automation-run-history.v1'
  }
}

// The same bound the shared chunk decoder enforces for both channels.
export const ROAND_MIGRATION_BLOB_CHUNK_BYTES = ROAND_MIGRATION_SCROLLBACK_CHUNK_BYTES
export const MAX_ROAND_MIGRATION_BLOBS = 1024
export const MAX_ROAND_MIGRATION_BLOB_TOTAL_BYTES = 256 * MIB

/** Byte-for-byte what the destination must hold; empty content is sent as no blob at all. */
export type RoandMigrationBlobDescriptor = {
  blobKind: RoandMigrationBlobKind
  key: string
  sha256: string
  byteLength: number
}

export type RoandMigrationBlobUploadState = RoandMigrationBlobDescriptor & {
  receivedBytes: number
}

export const ROAND_MIGRATION_DESTINATION_BLOB_KIND_UNSUPPORTED =
  'roand_migration_destination_blob_kind_unsupported'

// Windows refuses these as file names whatever the extension, so a key must never be one.
const WINDOWS_RESERVED_FILE_NAME = /^(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?$/i

export const RoandMigrationBlobDescriptorSchema = lazyZodSchema(() =>
  z
    .object({
      blobKind: z.enum(ROAND_MIGRATION_BLOB_KINDS),
      key: z.string().max(256),
      sha256: RoandMigrationDigestSchema,
      byteLength: z.number().int().min(1)
    })
    .superRefine((value, context) => {
      const contract = ROAND_MIGRATION_BLOB_KIND_CONTRACTS[value.blobKind]
      if (!contract.key.test(value.key) || WINDOWS_RESERVED_FILE_NAME.test(value.key)) {
        context.addIssue({
          code: 'custom',
          message: 'roand_migration_blob_key_invalid'
        })
      }
      if (value.byteLength > contract.maxBytes) {
        context.addIssue({ code: 'custom', message: 'roand_migration_blob_too_large' })
      }
    })
)

// Not strict: an older host must ignore optional fields a newer client adds.
export const RoandMigrationBlobChunkRequestSchema = lazyZodSchema(() =>
  z.object({
    migrationId: RoandMigrationIdentitySchema,
    manifestSha256: RoandMigrationDigestSchema,
    blob: RoandMigrationBlobDescriptorSchema,
    offset: z.number().int().nonnegative().max(MAX_ROAND_MIGRATION_BLOB_TOTAL_BYTES),
    bytesBase64: RoandMigrationChunkBase64Schema
  })
)

export type RoandMigrationBlobChunkRequest = z.infer<typeof RoandMigrationBlobChunkRequestSchema>

export type RoandMigrationBlobChunkResult = {
  migrationId: string
  manifestSha256: string
  blobKind: RoandMigrationBlobKind
  key: string
  receivedBytes: number
}

export function parseRoandMigrationBlobDescriptor(value: unknown): RoandMigrationBlobDescriptor {
  const parsed = RoandMigrationBlobDescriptorSchema.safeParse(value)
  if (!parsed.success) {
    throw new Error(parsed.error.issues[0]?.message ?? 'roand_migration_blob_descriptor_invalid')
  }
  return {
    blobKind: parsed.data.blobKind,
    key: parsed.data.key,
    sha256: parsed.data.sha256,
    byteLength: parsed.data.byteLength
  }
}

export function assertRoandMigrationBlobSet(
  descriptors: readonly RoandMigrationBlobDescriptor[]
): void {
  if (descriptors.length > MAX_ROAND_MIGRATION_BLOBS) {
    throw new Error('roand_migration_blobs_too_many')
  }
  assertUniqueKeys([...descriptors], roandMigrationBlobIdentity, 'roand_migration_blob_duplicate')
  const total = descriptors.reduce((sum, entry) => sum + entry.byteLength, 0)
  if (total > MAX_ROAND_MIGRATION_BLOB_TOTAL_BYTES) {
    throw new Error('roand_migration_blobs_too_large')
  }
}

export function roandMigrationBlobIdentity(
  descriptor: Pick<RoandMigrationBlobDescriptor, 'blobKind' | 'key'>
): string {
  return `${descriptor.blobKind}\0${descriptor.key}`
}

export function sameRoandMigrationBlob(
  left: RoandMigrationBlobDescriptor,
  right: RoandMigrationBlobDescriptor
): boolean {
  return (
    left.blobKind === right.blobKind &&
    left.key === right.key &&
    left.sha256 === right.sha256 &&
    left.byteLength === right.byteLength
  )
}

/** The channel plus each kind's capability; empty when nothing is sent. */
export function requiredMigrationBlobCapabilities(
  descriptors: readonly Pick<RoandMigrationBlobDescriptor, 'blobKind'>[]
): string[] {
  if (descriptors.length === 0) {
    return []
  }
  const kinds = new Set(descriptors.map((entry) => entry.blobKind))
  return [
    ROAND_MIGRATION_BLOB_CHANNEL_RUNTIME_CAPABILITY,
    ...ROAND_MIGRATION_BLOB_KINDS.filter((kind) => kinds.has(kind)).map(
      (kind) => ROAND_MIGRATION_BLOB_KIND_CONTRACTS[kind].capability
    )
  ]
}

/** The first kind the destination cannot install, so the refusal names what would be lost. */
export function findUnsupportedMigrationBlobKind(
  descriptors: readonly Pick<RoandMigrationBlobDescriptor, 'blobKind'>[],
  capabilities: readonly string[]
): RoandMigrationBlobKind | null {
  const advertised = new Set(capabilities)
  for (const descriptor of descriptors) {
    if (
      !advertised.has(ROAND_MIGRATION_BLOB_CHANNEL_RUNTIME_CAPABILITY) ||
      !advertised.has(ROAND_MIGRATION_BLOB_KIND_CONTRACTS[descriptor.blobKind].capability)
    ) {
      return descriptor.blobKind
    }
  }
  return null
}

export function roandMigrationBlobKindUnsupportedBlocker(kind: RoandMigrationBlobKind): string {
  return `${ROAND_MIGRATION_DESTINATION_BLOB_KIND_UNSUPPORTED}:${kind}:Update ROAN IDE on this host to move this project's ${kind} to it.`
}

export function decodeRoandMigrationBlobChunk(bytesBase64: string): Buffer {
  return decodeRoandMigrationChunk(bytesBase64, 'roand_migration_blob_chunk_invalid')
}

/** Absent on hosts that predate blobs or hold none staged; both mean every blob starts at 0. */
export function parseRoandMigrationBlobUploadStates(
  value: unknown
): RoandMigrationBlobUploadState[] | undefined {
  if (value === undefined) {
    return undefined
  }
  if (!Array.isArray(value) || value.length > MAX_ROAND_MIGRATION_BLOBS) {
    throw new Error('roand_migration_blob_state_invalid')
  }
  const uploads = value.map((entry) => {
    // Fails closed on an unknown kind by design: only blobs this desktop staged can appear here.
    const record = requiredRecord(entry, 'roand_migration_blob_state_invalid')
    const descriptor = parseRoandMigrationBlobDescriptor(record)
    if (
      !Number.isSafeInteger(record.receivedBytes) ||
      Number(record.receivedBytes) < 0 ||
      Number(record.receivedBytes) > descriptor.byteLength
    ) {
      throw new Error('roand_migration_blob_state_invalid')
    }
    return { ...descriptor, receivedBytes: Number(record.receivedBytes) }
  })
  assertRoandMigrationBlobSet(uploads)
  return uploads
}

export function parseRoandMigrationBlobChunkResult(
  value: unknown,
  request: RoandMigrationBlobChunkRequest
): RoandMigrationBlobChunkResult {
  const record = requiredRecord(value, 'roand_migration_blob_chunk_result_invalid')
  const receivedBytes = request.offset + decodeRoandMigrationBlobChunk(request.bytesBase64).length
  if (
    record.migrationId !== request.migrationId ||
    record.manifestSha256 !== request.manifestSha256 ||
    record.blobKind !== request.blob.blobKind ||
    record.key !== request.blob.key ||
    record.receivedBytes !== receivedBytes
  ) {
    throw new Error('roand_migration_blob_chunk_result_invalid')
  }
  return {
    migrationId: request.migrationId,
    manifestSha256: request.manifestSha256,
    blobKind: request.blob.blobKind,
    key: request.blob.key,
    receivedBytes
  }
}

/** Kinds this build's destination accepts: installed after commit, or imported by the commit itself. */
export const ROAND_MIGRATION_INSTALLABLE_BLOB_KINDS: readonly RoandMigrationBlobKind[] = [
  'terminal-restore-hints',
  'shell-history',
  'terminal-history',
  'automation-run-history'
]

/** Moved panes' terminal history installs only on a WSL host, the one destination a WSL move has. */
export function advertisedRoandMigrationBlobCapabilities(host: { wslHost: boolean }): string[] {
  return [
    ROAND_MIGRATION_BLOB_CHANNEL_RUNTIME_CAPABILITY,
    ...ROAND_MIGRATION_INSTALLABLE_BLOB_KINDS.filter(
      (kind) => kind !== 'terminal-history' || host.wslHost
    ).map((kind) => ROAND_MIGRATION_BLOB_KIND_CONTRACTS[kind].capability)
  ]
}
