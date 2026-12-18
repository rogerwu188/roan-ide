import { randomUUID } from 'node:crypto'
import { existsSync } from 'node:fs'
import { chmod, copyFile, mkdir, readFile, rename, rm, utimes, writeFile } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import { getAppEnvironment } from '../../../shared/app-lifecycle/app-environment'
import { waitForPromiseWithSignal } from '../../../shared/concurrency/abort-signal-reason'
import {
  ROAND_MOBILE_WEB_DIR,
  ROAND_MOBILE_WEB_MANIFEST,
  ROAND_NODE_RUNTIME_MARKER_FILENAME,
  ROAND_SERVER_TARGET_FILENAME,
  ROAND_TEMPLATE_MANIFEST_FILENAME,
  ROAND_TEMPLATE_TARGETS_DIR,
  ROAND_VERSION_FILENAME,
  compareCodeUnits,
  isRoandMobileWebAssetPath
} from '../../../shared/remote-runtime/roand-distribution/roand-artifacts'
import {
  pinnedNodeRuntimeAsset,
  type NodeRuntimeTarget
} from '../../../shared/node-runtime/node-runtime-pin'
import { findRoandCachePath } from '../../node-runtime/roand-cache-path'
import type { PinnedRuntimeMaterializeOptions } from '../../node-runtime/pinned-runtime-materializer'
import {
  readRoandArtifactVerificationRecord,
  type RoandArtifactVerificationRecord
} from './roand-artifact-verification-record'
import { roandArtifactSlotName } from './roand-artifact-slot-name'
import {
  recordedSlotFromSignatures,
  rememberVerification,
  sameHashes,
  slotMatchesRecord,
  verifiedArtifactIdentity,
  verifyCompleteArtifact
} from './roand-artifact-source-verification'
import {
  resolveExpectedTemplateSha256,
  resolveTemplateArtifactSources
} from './roand-template-sources'
import {
  isStandaloneBunTemplateManifest,
  RoandTemplateManifestSchema,
  resolveManifestTarget,
  type RoandTemplateManifest
} from './roand-template-manifest'
import { RoandArtifactsUnavailableError } from '../diagnostics/roand-host-unavailable'

type MaterializeOptions = PinnedRuntimeMaterializeOptions & {
  templateDir?: string
  cacheRoot?: string
  /** WSL wake only: trust recorded stat signatures instead of rehashing bytes. */
  trustVerificationRecord?: boolean
}

const materializations = new Map<string, Promise<string>>()
// Retain handed-out slots: concurrent deployments may still be reading them.
const materializedVersions = new Set<string>()
// Callers that trust no record on disk (SSH, local serve) remember what this process hashed.
const processVerificationRecords = new Map<string, RoandArtifactVerificationRecord>()

export function materializedRoandArtifactVersions(): ReadonlySet<string> {
  return materializedVersions
}

/** Reference the runtime separately from the verified slot. */
export async function materializeRoandArtifact(
  target: NodeRuntimeTarget,
  options: MaterializeOptions = {}
): Promise<string> {
  options.signal?.throwIfAborted()
  const templateDir = options.templateDir ?? resolveRoandTemplateDir()
  const cacheRoot =
    options.cacheRoot ?? join(getAppEnvironment().getPath('userData'), 'roand-artifacts')
  const trustVerificationRecord = options.trustVerificationRecord === true
  // SSH/local callers must not join fills that trust verification records.
  const key = `${templateDir}\0${cacheRoot}\0${target}\0${trustVerificationRecord}`
  const existing = materializations.get(key)
  if (existing) {
    return waitForPromiseWithSignal(existing, options.signal)
  }
  // Cancellation detaches one caller; the bounded cache fill still serves other deployments.
  const pending = assembleRoandArtifact({
    templateDir,
    cacheRoot,
    target,
    trustVerificationRecord
  }).finally(() => materializations.delete(key))
  materializations.set(key, pending)
  return waitForPromiseWithSignal(pending, options.signal)
}

export async function assembleRoandArtifact(args: {
  templateDir: string
  cacheRoot: string
  target: NodeRuntimeTarget
  manifest?: RoandTemplateManifest
  now?: () => number
  /** Disabled for SSH/local serve: no record on disk, only what this process already hashed. */
  trustVerificationRecord?: boolean
}): Promise<string> {
  const trust = args.trustVerificationRecord === true
  const manifest = args.manifest ?? (await readTemplateManifest(args.templateDir))
  const mobileWebAssets = templateMobileWebAssets(manifest)
  const sources = resolveTemplateArtifactSources(
    args.templateDir,
    args.target,
    manifest,
    mobileWebAssets
  )
  const expected = resolveExpectedTemplateSha256(args.target, manifest, mobileWebAssets)
  const targetRoot = join(args.cacheRoot, args.target)
  const nowMs = (args.now ?? Date.now)()
  const record = trust
    ? await readRoandArtifactVerificationRecord(targetRoot)
    : (processVerificationRecords.get(targetRoot) ?? null)
  const identity = await verifiedArtifactIdentity(sources, expected, record, nowMs)
  const remember = (slot: Parameters<typeof rememberVerification>[3]): Promise<void> =>
    trust
      ? rememberVerification(targetRoot, record, identity, slot)
      : rememberVerification(targetRoot, record, identity, slot, async (root, next) => {
          processVerificationRecords.set(root, next)
        })
  await verifyTemplateMarkers(args.templateDir, args.target, manifest)
  const { fullVersion, sourceHashes } = identity
  const recordedSlot =
    record && record.contentDigest === identity.contentDigest && sameHashes(record, sourceHashes)
      ? record.slot
      : null
  let verifiedSlot: RoandArtifactVerificationRecord['slot'] = null
  const cached = await findRoandCachePath(
    (attempt) => join(targetRoot, roandArtifactSlotName(fullVersion, attempt)),
    async (path) => {
      if (await slotMatchesRecord(path, fullVersion, sources, recordedSlot, nowMs)) {
        verifiedSlot = recordedSlot
        return true
      }
      const signatures = await verifyCompleteArtifact(
        path,
        fullVersion,
        sources,
        sourceHashes,
        nowMs
      )
      if (!signatures) {
        return false
      }
      verifiedSlot = recordedSlotFromSignatures(path, sources, signatures)
      return true
    }
  )
  const targetDir = cached.path
  materializedVersions.add(fullVersion)
  if (cached.verified) {
    const now = new Date()
    await utimes(targetDir, now, now).catch(() => undefined)
    await remember(verifiedSlot)
    return targetDir
  }
  await mkdir(targetRoot, { recursive: true })
  const stagingDir = join(targetRoot, `.staging-${process.pid}-${randomUUID()}`)
  try {
    for (const source of sources) {
      const destination = join(stagingDir, source.filename)
      await mkdir(dirname(destination), { recursive: true })
      await copyFile(source.path, destination)
      if (source.executable && !args.target.startsWith('win32-')) {
        await chmod(destination, 0o755)
      }
    }
    await writeFile(join(stagingDir, ROAND_VERSION_FILENAME), `${fullVersion}\n`, { mode: 0o600 })
    if (!(await verifyCompleteArtifact(stagingDir, fullVersion, sources, sourceHashes, nowMs))) {
      throw new Error('Roand artifact sources changed while copying')
    }
    try {
      await rename(stagingDir, targetDir)
    } catch (error) {
      if (!(await verifyCompleteArtifact(targetDir, fullVersion, sources, sourceHashes, nowMs))) {
        throw new Error(`Roand artifact cache entry is unavailable or corrupted: ${targetDir}`, {
          cause: error
        })
      }
    }
    // Fresh copies are unsettled, so the next launch must hash again.
    await remember(null)
    return targetDir
  } finally {
    await rm(stagingDir, { recursive: true, force: true })
  }
}

/** Read asset names from the verified template manifest without extra WSL-wake file reads. */
function templateMobileWebAssets(manifest: RoandTemplateManifest): string[] {
  const prefix = `${ROAND_MOBILE_WEB_DIR}/`
  const assets = Object.keys(manifest.commonSha256).filter(
    (filename) => filename.startsWith(prefix) && filename !== ROAND_MOBILE_WEB_MANIFEST
  )
  // Asset names become slot copy destinations; reject paths that escape.
  const unsafe = assets.find(
    (filename) => !isRoandMobileWebAssetPath(filename.slice(prefix.length))
  )
  if (unsafe) {
    throw new Error(`Packaged roand template names an unsafe page asset: ${unsafe}`)
  }
  return assets.sort(compareCodeUnits)
}

async function readTemplateManifest(templateDir: string): Promise<RoandTemplateManifest> {
  return RoandTemplateManifestSchema.parse(
    JSON.parse(await readFile(join(templateDir, ROAND_TEMPLATE_MANIFEST_FILENAME), 'utf8'))
  )
}

async function verifyTemplateMarkers(
  templateDir: string,
  target: NodeRuntimeTarget,
  manifest: RoandTemplateManifest
): Promise<void> {
  const resolvedTarget = resolveManifestTarget(manifest, target)
  const targetDir = join(templateDir, ROAND_TEMPLATE_TARGETS_DIR, resolvedTarget)
  if (
    (await readFile(join(targetDir, ROAND_SERVER_TARGET_FILENAME), 'utf8')).trim() !==
    resolvedTarget
  ) {
    throw new Error(`Packaged roand template target identity does not match ${resolvedTarget}`)
  }
  if (isStandaloneBunTemplateManifest(manifest)) {
    return
  }
  // Match this client’s runtime pin: it is the runtime the client will upload.
  const runtimeReference = await readFile(
    join(targetDir, ROAND_NODE_RUNTIME_MARKER_FILENAME),
    'utf8'
  )
  if (runtimeReference.trim() !== pinnedNodeRuntimeAsset(target).executableSha256) {
    throw new Error(`Packaged roand template ${target} does not reference the pinned Node`)
  }
}

export function getRoandTemplateCandidates(): string[] {
  const candidates: string[] = []
  if (process.env.ROAN_ROAND_TEMPLATE_PATH) {
    candidates.push(process.env.ROAN_ROAND_TEMPLATE_PATH)
  }
  if (process.resourcesPath) {
    candidates.push(join(process.resourcesPath, 'roand-template'))
  }
  const appPath = getAppEnvironment().getAppPath()
  candidates.push(
    join(appPath, 'out', 'roand-template'),
    join(appPath, 'resources', 'roand-template')
  )
  return [...new Set(candidates)]
}

export function hasRoandTemplate(): boolean {
  return getRoandTemplateCandidates().some((candidate) => existsSync(candidate))
}

function resolveRoandTemplateDir(): string {
  const found = getRoandTemplateCandidates().find((candidate) => existsSync(candidate))
  if (!found) {
    throw new RoandArtifactsUnavailableError('The packaged roand deployment template is missing')
  }
  return found
}

export function resetRoandArtifactMaterializationsForTests(): void {
  materializations.clear()
  processVerificationRecords.clear()
}
