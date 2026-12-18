import { createHash } from 'node:crypto'
import { existsSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import {
  ROAND_MOBILE_WEB_MANIFEST,
  ROAND_VERSION,
  roandArtifactFilenames
} from '../../../../src/shared/remote-runtime/roand-distribution/roand-artifacts.ts'
import { roandStandaloneArtifactFilenames } from '../../../../src/shared/remote-runtime/roand-distribution/roand-standalone-artifacts.ts'
import { readRoandMobileWebAssetFilenames } from './roand-mobile-web-bundle.mjs'

/** The runtime enters through `.runtime-node`'s executableSha256 string, never its bytes (design D2). */
export function computeRoandFullVersion(
  artifactDir,
  { target, agentBrowserFilename, standalone = false }
) {
  const hash = createHash('sha256')
  const filenames = standalone
    ? roandStandaloneArtifactFilenames(
        target,
        existsSync(join(artifactDir, ROAND_MOBILE_WEB_MANIFEST))
          ? readRoandMobileWebAssetFilenames(artifactDir)
          : null
      )
    : roandArtifactFilenames(target, readRoandMobileWebAssetFilenames(artifactDir))
  for (const filename of filenames) {
    const artifactPath = join(artifactDir, filename)
    if (!existsSync(artifactPath)) {
      const manifestFile = standalone
        ? 'src/shared/remote-runtime/roand-distribution/roand-standalone-artifacts.ts'
        : 'src/shared/remote-runtime/roand-distribution/roand-artifacts.ts'
      throw new Error(
        `roand declares ${filename} in ${standalone ? 'STANDALONE_COMMON_FILES' : 'ROAND_ARTIFACTS'} ` +
          `but never emitted it. Add the build step, or drop it from ${manifestFile}.`
      )
    }
    hash.update(readFileSync(artifactPath))
  }
  if (agentBrowserFilename && existsSync(join(artifactDir, agentBrowserFilename))) {
    hash.update(readFileSync(join(artifactDir, agentBrowserFilename)))
  }
  return `${ROAND_VERSION}+${hash.digest('hex').slice(0, 12)}`
}
