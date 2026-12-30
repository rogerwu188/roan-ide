#!/usr/bin/env node

import { createHash } from 'node:crypto'
import {
  chmodSync,
  copyFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  rmSync,
  writeFileSync
} from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import {
  ROAND_NODE_PTY_DIR,
  ROAND_NODE_RUNTIME_MARKER_FILENAME,
  ROAND_PROVIDER_EXEC_FILENAME,
  ROAND_PROVIDER_EXEC_SLOT_FILE,
  ROAND_SERVER_TARGET_FILENAME,
  ROAND_TEMPLATE_MANIFEST_FILENAME,
  ROAND_TEMPLATE_TARGETS_DIR,
  isRoandExecutableArtifact,
  roandNodePtySlotFiles,
  roandTemplateCommonFilenames,
  roandTemplateTargetFilenames
} from '../../../../src/shared/remote-runtime/roand-distribution/roand-artifacts.ts'
import {
  isRoandNativeBinaryArtifact,
  roandStandaloneTemplateCommonFilenames,
  roandStandaloneTemplateTargetFilenames
} from '../../../../src/shared/remote-runtime/roand-distribution/roand-standalone-artifacts.ts'
import { roandAgentBrowserNativeName } from '../../../../src/shared/remote-runtime/roand-distribution/roand-agent-browser-name.ts'
import {
  COMPAT_SERVER_TARGET_BASES,
  COMPAT_SERVER_TARGETS,
  ROAND_TEMPLATE_TARGETS,
  pinnedNodeRuntimeAsset
} from '../../../../src/shared/node-runtime/node-runtime-pin.ts'
import { ROAND_PREBUILDS_DIR } from '../prebuilds/build-roand-prebuilds.mjs'
import {
  COMPAT_SLOT_ADDONS,
  findCompatAddonGaps,
  findSlotProblems,
  readManifest
} from '../prebuilds/roand-prebuild-slot-contents.mjs'
import { runProcess } from '@roan/process-host'
import { verifyPackagedRoandTemplate } from './verify-packaged-roand-template.cjs'
import { readRoandMobileWebAssetFilenames } from '../server-bundle/roand-mobile-web-bundle.mjs'
import { assertNotDarkBuild, darkBuildMarkers } from '../../../dark-build-switches.cjs'
import { verifyNativeBinaryFormat } from '../../native-build/native-binary-format.mjs'
import glibcVerification from '../../native-build/linux/verify-linux-glibc-floor.cjs'

const root = resolve(import.meta.dirname, '../../../..')
const outputDir = join(root, 'out', 'roand-template')
const buildDir = join(root, 'out', '.roand-template-build')

function copy(source, destination, executable = false) {
  mkdirSync(dirname(destination), { recursive: true })
  copyFileSync(source, destination)
  if (executable && process.platform !== 'win32') {
    chmodSync(destination, 0o755)
  }
}

function sha256(path) {
  return createHash('sha256').update(readFileSync(path)).digest('hex')
}

const isStandaloneBunMode =
  process.argv.includes('--standalone-bun') ||
  process.env.ROAN_ROAND_STANDALONE_BUN === '1' ||
  process.env.ROAN_ROAND_STANDALONE_BUN === 'true'

function prebuiltSlotsDir() {
  const index = process.argv.indexOf('--prebuilt-slots-dir')
  if (index !== -1 && process.argv[index + 1]) {
    return resolve(process.argv[index + 1])
  }
  return process.env.ROAND_PREBUILT_SLOTS_DIR ? resolve(process.env.ROAND_PREBUILT_SLOTS_DIR) : null
}

/** One full package per target; Node mode needs out/roand-prebuilds, standalone Bun mode compiles via Bun or reuses prebuilt slots. */
async function buildTargetPackage(target) {
  const prebuiltRoot = prebuiltSlotsDir()
  if (isStandaloneBunMode && prebuiltRoot) {
    const prebuiltSlot = join(prebuiltRoot, target)
    if (existsSync(prebuiltSlot)) {
      return prebuiltSlot
    }
  }
  const packageDir = join(buildDir, target, 'roand')
  const scriptPath = isStandaloneBunMode
    ? join(root, 'config/scripts/roand-distribution/server-bundle/build-roand-bun.mjs')
    : join(root, 'config/scripts/roand-distribution/prebuilds/build-roand-node.mjs')
  const result = await runProcess({
    program: process.execPath,
    args: [
      '--disable-warning=MODULE_TYPELESS_PACKAGE_JSON',
      scriptPath,
      '--target',
      target,
      '--out-dir',
      packageDir
    ],
    cwd: root,
    // Desktop template omits optional ~10MB browsers per target; packaging references the app's own copy instead.
    // A checkout has no app copy, so ROAND_OMIT_AGENT_BROWSER=0 keeps drivers for local Chromium serve.
    env: { ...process.env, ROAND_OMIT_AGENT_BROWSER: process.env.ROAND_OMIT_AGENT_BROWSER ?? '1' },
    stdio: 'inherit',
    timeoutMs: null
  })
  if (result.code !== 0) {
    throw new Error(`roand ${target} package build failed with exit ${result.code ?? 'unknown'}`)
  }
  return packageDir
}

async function buildTargetPackagesInParallel(targets, concurrency = 4) {
  const packages = {}
  const queue = [...targets]
  let failure = null
  const workers = Array.from({ length: Math.min(concurrency, queue.length) }, async () => {
    // Why no early throw: exiting while siblings still write buildDir would orphan them into a retry.
    while (queue.length > 0 && !failure) {
      const target = queue.shift()
      try {
        packages[target] = await buildTargetPackage(target)
      } catch (error) {
        failure ??= error
      }
    }
  })
  await Promise.all(workers)
  if (failure) {
    throw failure
  }
  return packages
}

function stageTarget(target, packageDir) {
  const destination = join(outputDir, ROAND_TEMPLATE_TARGETS_DIR, target)
  const files = {}
  const [targetPlatform, targetArch, targetLibc] = target.split('-')
  const formatOptions = targetLibc ? { libc: targetLibc } : {}
  const targetFilenames = isStandaloneBunMode
    ? roandStandaloneTemplateTargetFilenames(target)
    : roandTemplateTargetFilenames(target)
  for (const filename of targetFilenames) {
    const staged = join(destination, ...filename.split('/'))
    const executable = isRoandExecutableArtifact(filename)
    copy(join(packageDir, ...filename.split('/')), staged, executable)
    if (isRoandNativeBinaryArtifact(filename)) {
      verifyNativeBinaryFormat(staged, targetPlatform, targetArch, formatOptions)
    }
    files[filename] = sha256(staged)
  }
  const browserName = roandAgentBrowserNativeName(
    targetPlatform,
    targetArch,
    target.endsWith('-musl') ? 'musl' : 'glibc'
  )
  const browserSource = join(packageDir, browserName)
  if (!existsSync(browserSource)) {
    return { files }
  }
  const browserDestination = join(destination, browserName)
  copy(browserSource, browserDestination, true)
  verifyNativeBinaryFormat(browserDestination, targetPlatform, targetArch, formatOptions)
  return { files, browserName, browserSha256: sha256(browserDestination) }
}

// Allow partial CI --targets only; shipped templates require every target.
export function requestedTemplateTargets(argv = process.argv) {
  const index = argv.indexOf('--targets')
  if (index === -1) {
    return ROAND_TEMPLATE_TARGETS
  }
  const targets = (argv[index + 1] ?? '').split(',').filter(Boolean)
  const unknown = targets.filter((target) => !ROAND_TEMPLATE_TARGETS.includes(target))
  if (targets.length === 0 || unknown.length > 0) {
    throw new Error(
      `--targets needs a comma-separated subset of ${ROAND_TEMPLATE_TARGETS.join(',')}; got ${argv[index + 1] ?? 'nothing'}`
    )
  }
  return [...new Set(targets)]
}

// Compat target reuses base package with slot addons/runtime marker swapped; omit missing slots so rung B reports unavailable.
function stageCompatTarget(compat, basePackageDir) {
  const problems = findSlotProblems(readManifest(ROAND_PREBUILDS_DIR), ROAND_PREBUILDS_DIR, [
    compat
  ])
  if (problems.length > 0) {
    process.stdout.write(
      `[build-roand-template] skipping compat target ${compat}: ${problems.join('; ')}\n`
    )
    return null
  }
  const destination = join(outputDir, ROAND_TEMPLATE_TARGETS_DIR, compat)
  const slotFiles = new Map([
    ...roandNodePtySlotFiles(compat).map((file) => [
      `${ROAND_NODE_PTY_DIR}/build/Release/${file}`,
      join(ROAND_PREBUILDS_DIR, compat, ...file.split('/'))
    ]),
    ...Object.entries(COMPAT_SLOT_ADDONS).map(([file, shipped]) => [
      shipped,
      join(ROAND_PREBUILDS_DIR, compat, ...file.split('/'))
    ]),
    [
      ROAND_PROVIDER_EXEC_FILENAME,
      join(ROAND_PREBUILDS_DIR, compat, ...ROAND_PROVIDER_EXEC_SLOT_FILE.split('/'))
    ]
  ])
  // Why fatal: the base binary would pass every check here and fail only on a compat host.
  const gaps = findCompatAddonGaps(roandTemplateTargetFilenames(compat), slotFiles)
  if (gaps.length > 0) {
    throw new Error(`compat target ${compat} would ship base-target addons: ${gaps.join(', ')}`)
  }
  const files = {}
  for (const filename of roandTemplateTargetFilenames(compat)) {
    const staged = join(destination, ...filename.split('/'))
    if (filename === ROAND_SERVER_TARGET_FILENAME) {
      mkdirSync(dirname(staged), { recursive: true })
      writeFileSync(staged, `${compat}\n`)
    } else if (filename === ROAND_NODE_RUNTIME_MARKER_FILENAME) {
      mkdirSync(dirname(staged), { recursive: true })
      writeFileSync(staged, `${pinnedNodeRuntimeAsset(compat).executableSha256}\n`)
    } else {
      const source = slotFiles.get(filename) ?? join(basePackageDir, ...filename.split('/'))
      copy(source, staged, isRoandExecutableArtifact(filename))
    }
    files[filename] = sha256(staged)
  }
  return { files }
}

/**
 * `--dark-test-template` lets a dark switch through for test servers only; the template then
 * carries the switch's marker, which packaging refuses.
 */
export function assertTemplateBuildAllowed(argv = process.argv, env = process.env) {
  if (!argv.includes('--dark-test-template')) {
    // The template is what releases ship as the server; a dark build must never become one.
    assertNotDarkBuild([], env)
  }
}

function sameBytes(left, right) {
  return sha256(left) === sha256(right)
}

async function main() {
  assertTemplateBuildAllowed()
  const templateTargets = requestedTemplateTargets()
  rmSync(buildDir, { recursive: true, force: true })
  const packages = await buildTargetPackagesInParallel(templateTargets)
  rmSync(outputDir, { recursive: true, force: true })
  mkdirSync(outputDir, { recursive: true })
  const [firstTarget] = templateTargets
  // Every package carries the same page: its manifest is a common file, checked byte for byte below.
  const mobileWebAssets = readRoandMobileWebAssetFilenames(packages[firstTarget])
  const commonArtifacts = isStandaloneBunMode
    ? roandStandaloneTemplateCommonFilenames(mobileWebAssets)
    : roandTemplateCommonFilenames(mobileWebAssets)
  for (const filename of commonArtifacts) {
    const source = join(packages[firstTarget], ...filename.split('/'))
    // Why check every target: the template keeps one copy, so a per-target difference would ship wrong bytes.
    for (const target of templateTargets) {
      if (!sameBytes(source, join(packages[target], ...filename.split('/')))) {
        throw new Error(`${filename} differs between ${firstTarget} and ${target} packages`)
      }
    }
    copy(source, join(outputDir, ...filename.split('/')), isRoandExecutableArtifact(filename))
  }
  const targets = Object.fromEntries(
    templateTargets.map((target) => [target, stageTarget(target, packages[target])])
  )
  // A partial CI template stages a compat target only beside its base target (Node-only).
  if (!isStandaloneBunMode) {
    for (const compat of COMPAT_SERVER_TARGETS.filter((candidate) =>
      templateTargets.includes(COMPAT_SERVER_TARGET_BASES[candidate])
    )) {
      const staged = stageCompatTarget(compat, packages[COMPAT_SERVER_TARGET_BASES[compat]])
      if (staged) {
        targets[compat] = staged
      }
    }
  }
  let targetAliases
  if (isStandaloneBunMode) {
    if (process.platform === 'linux') {
      for (const target of Object.keys(targets)) {
        if (target.startsWith('linux-') && target.endsWith('-glibc')) {
          const [, arch] = target.split('-')
          glibcVerification.verifyLinuxGlibcFloor(
            join(outputDir, ROAND_TEMPLATE_TARGETS_DIR, target),
            {
              targetArch: arch,
              glibcFloor: glibcVerification.SERVER_SLOT_GLIBC_FLOOR
            }
          )
        }
      }
    }
    if (Object.hasOwn(targets, 'linux-x64-glibc')) {
      // Alias linux-x64-glibc217 -> linux-x64-glibc only when every ELF in linux-x64-glibc passes the glibc 2.17 floor.
      const linuxX64Dir = join(outputDir, ROAND_TEMPLATE_TARGETS_DIR, 'linux-x64-glibc')
      const compatPrebuildsPresent = existsSync(
        join(root, 'out', 'roand-prebuilds', 'linux-x64-glibc217')
      )
      let meetsGlibc217 = false
      try {
        glibcVerification.verifyLinuxGlibcFloor(linuxX64Dir, {
          targetArch: 'x64',
          glibcFloor: glibcVerification.COMPAT_SLOT_GLIBC_FLOOR
        })
        meetsGlibc217 = true
      } catch (error) {
        if (compatPrebuildsPresent) {
          throw new Error(
            `[build-roand-template] linux-x64-glibc standalone Bun slot failed glibc 2.17 floor despite compat prebuilds: ${error instanceof Error ? error.message : String(error)}`
          )
        }
        process.stdout.write(
          `[build-roand-template] omitting linux-x64-glibc217 alias (base slot requires newer glibc): ${error instanceof Error ? error.message : String(error)}\n`
        )
      }
      if (meetsGlibc217) {
        targetAliases = { 'linux-x64-glibc217': 'linux-x64-glibc' }
      }
    }
  }
  const commonSha256 = Object.fromEntries(
    commonArtifacts.map((filename) => [filename, sha256(join(outputDir, filename))])
  )
  const manifestPayload = isStandaloneBunMode
    ? {
        schemaVersion: 6,
        runtime: 'standalone-bun',
        commonSha256,
        targets,
        ...(targetAliases ? { targetAliases } : {})
      }
    : { schemaVersion: 3, commonSha256, targets }
  writeFileSync(
    join(outputDir, ROAND_TEMPLATE_MANIFEST_FILENAME),
    `${JSON.stringify(manifestPayload, null, 2)}\n`
  )
  verifyPackagedRoandTemplate(join(root, 'out'), templateTargets)
  // Outside the manifest, so deploys never copy it; it marks the whole template as test-only.
  for (const marker of darkBuildMarkers()) {
    writeFileSync(join(outputDir, marker.fileName), marker.text)
  }
  rmSync(buildDir, { recursive: true, force: true })
  process.stdout.write(`[build-roand-template] ok — ${Object.keys(targets).length} targets\n`)
}

if (process.argv[1]?.endsWith('build-roand-template.mjs')) {
  await main()
}
