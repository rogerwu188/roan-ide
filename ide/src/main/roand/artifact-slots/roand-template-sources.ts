import { dirname, join } from 'node:path'
import {
  ROAND_TEMPLATE_TARGETS_DIR,
  isRoandExecutableArtifact,
  roandArtifactFilenames,
  roandTemplateCommonFilenames,
  roandTemplatePackagedRipgrep,
  roandTemplateTargetFilenames
} from '../../../shared/remote-runtime/roand-distribution/roand-artifacts'
import {
  roandStandaloneArtifactFilenames,
  roandStandaloneTemplateCommonFilenames,
  roandStandaloneTemplateTargetFilenames
} from '../../../shared/remote-runtime/roand-distribution/roand-standalone-artifacts'
import type { NodeRuntimeTarget } from '../../../shared/node-runtime/node-runtime-pin'
import type { ArtifactSource, ExpectedSha256 } from './roand-artifact-source-verification'
import {
  isStandaloneBunTemplateManifest,
  resolveManifestTarget,
  type RoandTemplateManifest
} from './roand-template-manifest'
import { RoandHostUnsupportedError } from '../diagnostics/roand-host-unavailable'

export function resolveTemplateArtifactSources(
  templateDir: string,
  target: NodeRuntimeTarget,
  manifest: RoandTemplateManifest,
  mobileWebAssets: readonly string[]
): ArtifactSource[] {
  const resolvedTarget = resolveManifestTarget(manifest, target)
  const targetDir = join(templateDir, ROAND_TEMPLATE_TARGETS_DIR, resolvedTarget)
  const targetManifest = manifest.targets[resolvedTarget]
  if (!targetManifest) {
    if (isStandaloneBunTemplateManifest(manifest) && target === 'linux-x64-glibc217') {
      throw new RoandHostUnsupportedError(
        'This host has Linux glibc below 2.28, which the standalone ROAN IDE server does not support (minimum glibc 2.28 required).'
      )
    }
    throw new RoandHostUnsupportedError(`Packaged roand template does not support ${target}`)
  }
  const packagedRipgrep = roandTemplatePackagedRipgrep(
    manifest.schemaVersion,
    resolvedTarget,
    targetManifest.packagedRipgrep
  )
  const standalone = isStandaloneBunTemplateManifest(manifest)
  const shared = manifest.packagedCommonPaths
  const targetFiles = new Set(
    standalone
      ? roandStandaloneTemplateTargetFilenames(resolvedTarget)
      : roandTemplateTargetFilenames(resolvedTarget)
  )
  const allFilenames = standalone
    ? roandStandaloneArtifactFilenames(resolvedTarget, mobileWebAssets)
    : roandArtifactFilenames(resolvedTarget, mobileWebAssets)
  const required = allFilenames.map((filename) => {
    const rel = shared && Object.hasOwn(shared, filename) ? shared[filename] : undefined
    const root =
      rel || filename === packagedRipgrep
        ? dirname(templateDir)
        : targetFiles.has(filename)
          ? targetDir
          : templateDir
    return {
      filename,
      path: join(root, ...(rel ?? filename).split('/')),
      executable: isRoandExecutableArtifact(filename)
    }
  })
  if (!targetManifest.browserName) {
    return required
  }
  return [
    ...required,
    {
      filename: targetManifest.browserName,
      path: join(
        targetManifest.packagedBrowser ? dirname(templateDir) : targetDir,
        targetManifest.browserName
      ),
      executable: true
    }
  ]
}

export function resolveExpectedTemplateSha256(
  target: NodeRuntimeTarget,
  manifest: RoandTemplateManifest,
  mobileWebAssets: readonly string[]
): Map<string, ExpectedSha256> {
  const resolvedTarget = resolveManifestTarget(manifest, target)
  const targetManifest = manifest.targets[resolvedTarget]
  if (!targetManifest) {
    if (isStandaloneBunTemplateManifest(manifest) && target === 'linux-x64-glibc217') {
      throw new RoandHostUnsupportedError(
        'This host has Linux glibc below 2.28, which the standalone ROAN IDE server does not support (minimum glibc 2.28 required).'
      )
    }
    throw new RoandHostUnsupportedError(`Packaged roand template does not support ${target}`)
  }
  const standalone = isStandaloneBunTemplateManifest(manifest)
  const expected = new Map<string, ExpectedSha256>()
  const commonFiles = standalone
    ? roandStandaloneTemplateCommonFilenames(mobileWebAssets)
    : roandTemplateCommonFilenames(mobileWebAssets)
  for (const filename of commonFiles) {
    const sha256 = manifest.commonSha256[filename]
    if (!sha256) {
      throw new Error(`Packaged roand template manifest omits ${filename}`)
    }
    expected.set(filename, { sha256, label: `roand template ${filename}` })
  }
  const targetFiles = standalone
    ? roandStandaloneTemplateTargetFilenames(resolvedTarget)
    : roandTemplateTargetFilenames(resolvedTarget)
  for (const filename of targetFiles) {
    const sha256 = targetManifest.files[filename]
    if (!sha256) {
      throw new Error(`Packaged roand template manifest omits ${target} ${filename}`)
    }
    expected.set(filename, { sha256, label: `${target} ${filename}` })
  }
  if (targetManifest.browserName && targetManifest.browserSha256) {
    if (expected.has(targetManifest.browserName)) {
      throw new Error(`Packaged roand template ${target} browser name collides with a slot file`)
    }
    expected.set(targetManifest.browserName, {
      sha256: targetManifest.browserSha256,
      label: `${target} browser`
    })
  }
  return expected
}
