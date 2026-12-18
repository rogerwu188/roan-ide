import { expect, it } from 'vitest'
import {
  ROAND_LAUNCHER_FILENAME,
  ROAND_NATIVE_CHAT_VISUALS_ARTIFACTS,
  ROAND_RIPGREP_LICENSE_ARTIFACTS,
  ROAND_SERVER_ENTRY_FILENAME,
  ROAND_WINDOWS_REGISTRY_FILENAME,
  roandArtifactFilenames,
  roandRipgrepArtifact,
  roandTemplateCommonFilenames,
  roandTemplatePackagedRipgrep
} from './roand-artifacts'
import {
  roandStandaloneTargetNativeArtifacts,
  roandStandaloneTemplateCommonFilenames
} from './roand-standalone-artifacts'

function rootWorkerEntries(filenames: string[]): string[] {
  return filenames.filter((name) => !name.includes('/') && name.endsWith('.js')).sort()
}

// A misnamed or missing entry here only surfaces as "entry not found" when a worker
// first spawns on a remote host (#54917: the list named computer-use-sidecar-entry.js,
// which no build emits; the bundles emit computer-sidecar.js).
it('standalone slots ship exactly the Node slots’ worker entries', () => {
  const nodeWorkers = rootWorkerEntries(roandTemplateCommonFilenames([])).filter(
    // The compiled roand binary replaces the launcher and server bundles.
    (name) => name !== ROAND_LAUNCHER_FILENAME && name !== ROAND_SERVER_ENTRY_FILENAME
  )
  expect(rootWorkerEntries(roandStandaloneTemplateCommonFilenames([]))).toEqual(nodeWorkers)
})

// The build stages resources/licenses/ripgrep verbatim; a stale name here (the list
// used to declare ripgrep/licenses/COPYING) breaks full artifact hashing at build time.
it('standalone slots list exactly the staged ripgrep license files', () => {
  expect(
    roandStandaloneTemplateCommonFilenames([]).filter((name) =>
      name.startsWith('ripgrep/licenses/')
    )
  ).toEqual([...ROAND_RIPGREP_LICENSE_ARTIFACTS])
})

// Same staging, same risk: the list used to declare native-chat-visuals/*.png files
// that no longer exist in resources/native-chat-visuals.
it('standalone slots list exactly the staged native-chat-visuals files', () => {
  expect(
    roandStandaloneTemplateCommonFilenames([]).filter((name) =>
      name.startsWith('native-chat-visuals/')
    )
  ).toEqual([...ROAND_NATIVE_CHAT_VISUALS_ARTIFACTS])
})

// Desktop packaging deduplicates ripgrep in every template; a schema-6 standalone
// manifest must stay referenceable or the post-compaction verify refuses the app.
it('accepts packaged ripgrep references for schema 5 and standalone schema 6', () => {
  for (const schemaVersion of [5, 6]) {
    expect(roandTemplatePackagedRipgrep(schemaVersion, 'darwin-arm64', true)).toBe(
      roandRipgrepArtifact('darwin-arm64')
    )
  }
  expect(() => roandTemplatePackagedRipgrep(3, 'darwin-arm64', true)).toThrow(
    /Invalid packaged ripgrep/
  )
})

// Its readers (WSL install check, managed policy, PATH) only resolve the staged binding in a slot.
it('every Windows slot carries the registry binding, so a build or install without it fails', () => {
  for (const target of ['win32-x64', 'win32-arm64']) {
    expect(roandArtifactFilenames(target, [])).toContain(ROAND_WINDOWS_REGISTRY_FILENAME)
    expect(roandStandaloneTargetNativeArtifacts(target)).toContain(ROAND_WINDOWS_REGISTRY_FILENAME)
  }
  expect(roandArtifactFilenames('linux-x64-glibc', [])).not.toContain(
    ROAND_WINDOWS_REGISTRY_FILENAME
  )
})
