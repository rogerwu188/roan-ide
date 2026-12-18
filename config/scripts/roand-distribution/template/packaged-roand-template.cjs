// Desktop deployment template ships JS/addons for every target, with no Node runtime (D2); SSH/managed deployments materialize its slots.
// Reseal SignPath-modified binaries: node config/scripts/packaged-roand-template.cjs --reseal-signed <appDir> <signedListFile>.
const { createHash } = require('node:crypto')
const {
  closeSync,
  existsSync,
  openSync,
  readFileSync,
  readSync,
  readdirSync,
  writeFileSync
} = require('node:fs')
const { basename, join, relative, resolve, sep } = require('node:path')
const {
  ROAND_TEMPLATE_MANIFEST_FILENAME,
  ROAND_TEMPLATE_TARGETS_DIR
} = require('../../../../src/shared/remote-runtime/roand-distribution/roand-artifacts.ts')
const { verifyPackagedRoandTemplate } = require('./verify-packaged-roand-template.cjs')
const {
  compactPackagedRoandRipgrep,
  resealSignedDarwinPackagedRipgrep,
  resealSignedPackagedRipgrep
} = require('./compact-packaged-roand-ripgrep.cjs')
const { compactPackagedRoandTemplate } = require('./compact-packaged-roand-template.cjs')
const {
  referencePackagedRoandBrowser,
  resealSignedPackagedBrowser
} = require('./packaged-roand-browser.cjs')

const ROAND_TEMPLATE_RESOURCE_DIR = 'roand-template'
const roandTemplateExtraResource = { from: 'out/roand-template', to: ROAND_TEMPLATE_RESOURCE_DIR }
// Why a second entry: electron-builder's copy filter always drops a source's root node_modules.
const roandTemplateNodeModulesExtraResource = {
  from: `${roandTemplateExtraResource.from}/node_modules`,
  to: `${ROAND_TEMPLATE_RESOURCE_DIR}/node_modules`
}
// Exclude whole tree from automatic codesign (ELF/PE); afterPack signs darwin files and reseals their hashes before app signing.
const roandTemplateMacSignIgnore = ['/roand-template/']

/** Only the roand server binary gets the app entitlements; template helpers sign with defaults. */
function roandTemplateMacEntitlements(binaryPath, appEntitlementsPath) {
  return basename(binaryPath) === 'roand' ? appEntitlementsPath : undefined
}

// Mach-O thin (both byte orders, 32/64-bit) and fat headers.
const MACH_O_MAGICS = new Set(['feedface', 'feedfacf', 'cefaedfe', 'cffaedfe', 'cafebabe'])

/** Release packaging sets it; dev and local builds may ship without the template. */
function isRoandTemplateRequired(env = process.env) {
  return env.ROAN_REQUIRE_ROAND_TEMPLATE === '1'
}

// Why: electron-builder only warns on a missing extraResources source.
function assertRoandTemplateBuilt(
  projectDir = join(__dirname, '../../..', '..'),
  env = process.env
) {
  const manifest = join(
    projectDir,
    roandTemplateExtraResource.from,
    ROAND_TEMPLATE_MANIFEST_FILENAME
  )
  if (isRoandTemplateRequired(env) && !existsSync(manifest)) {
    throw new Error(
      `ROAN_REQUIRE_ROAND_TEMPLATE=1 but ${manifest} is missing; download the merged template ` +
        'from the release template job, or build it with `pnpm build:roand-template`.'
    )
  }
}

function sha256(path) {
  return createHash('sha256').update(readFileSync(path)).digest('hex')
}

function isMachO(path) {
  const fd = openSync(path, 'r')
  try {
    const header = Buffer.alloc(4)
    return readSync(fd, header, 0, 4, 0) === 4 && MACH_O_MAGICS.has(header.toString('hex'))
  } finally {
    closeSync(fd)
  }
}

/** Template-relative paths of the darwin targets' Mach-O files, which macOS signing rewrites. */
function findRoandTemplateMachOFiles(templateDir) {
  const targetsDir = join(templateDir, ROAND_TEMPLATE_TARGETS_DIR)
  return readdirSync(targetsDir)
    .filter((target) => target.startsWith('darwin-'))
    .flatMap((target) =>
      readdirSync(join(targetsDir, target), { recursive: true, withFileTypes: true })
        .filter((entry) => entry.isFile() && isMachO(join(entry.parentPath, entry.name)))
        .map((entry) =>
          relative(templateDir, join(entry.parentPath, entry.name)).split(sep).join('/')
        )
    )
    .sort()
}

// Reseal only signer-named files; verify all others against build hashes so resealing cannot launder unrelated changes.
function resealRoandTemplateManifest(templateDir, signedPaths) {
  const manifestPath = join(templateDir, ROAND_TEMPLATE_MANIFEST_FILENAME)
  const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'))
  for (const path of signedPaths) {
    const segments = path.split('/')
    const target =
      segments[0] === ROAND_TEMPLATE_TARGETS_DIR ? manifest.targets?.[segments[1]] : undefined
    const filename = segments.slice(2).join('/')
    const digest = () => sha256(join(templateDir, ...segments))
    if (target?.files && Object.hasOwn(target.files, filename)) {
      const newDigest = digest()
      target.files[filename] = newDigest
      // Signing mutates `roand` / `roand.exe` bytes, so refresh `.build-hash` to match the signed binary.
      if (
        (filename === 'roand' || filename === 'roand.exe') &&
        Object.hasOwn(target.files, '.build-hash')
      ) {
        const buildHashPath = join(
          templateDir,
          ROAND_TEMPLATE_TARGETS_DIR,
          segments[1],
          '.build-hash'
        )
        writeFileSync(buildHashPath, `${newDigest.slice(0, 16)}\n`)
        target.files['.build-hash'] = sha256(buildHashPath)
      }
    } else if (target && target.browserName === filename) {
      target.browserSha256 = digest()
    } else if (!target && Object.hasOwn(manifest.commonSha256 ?? {}, path)) {
      manifest.commonSha256[path] = digest()
    } else {
      throw new Error(`[packaged-roand-template] ${path} is not a template manifest entry`)
    }
  }
  writeFileSync(manifestPath, `${JSON.stringify(manifest, null, 2)}\n`)
}

// Notarization requires Developer ID on nested Mach-O: afterPack signs, reseals and verifies exact shipped bytes.
async function finalizePackagedRoandTemplate(resourcesDir, options) {
  const { platform, env = process.env, signMacBinary } = options
  const templateDir = join(resourcesDir, ROAND_TEMPLATE_RESOURCE_DIR)
  if (!existsSync(templateDir)) {
    if (isRoandTemplateRequired(env)) {
      throw new Error(`Packaged app is missing the roand deployment template: ${templateDir}`)
    }
    console.log('[packaged-roand-template] skipped: this build ships no roand template')
    return { signedDarwinRipgrep: false }
  }
  // Deduplicate byte-identical ripgrep (including darwin-*) before macOS signing rewrites Mach-O bytes.
  compactPackagedRoandRipgrep(resourcesDir)
  let signedDarwinRipgrep = false
  if (platform === 'darwin') {
    for (const rgArch of ['darwin-x64', 'darwin-arm64']) {
      const rgPath = join(resourcesDir, 'ripgrep', rgArch, 'rg')
      if (existsSync(rgPath)) {
        await signMacBinary(rgPath)
        signedDarwinRipgrep = true
      }
    }
    resealSignedDarwinPackagedRipgrep(resourcesDir)
    const machO = findRoandTemplateMachOFiles(templateDir)
    for (const path of machO) {
      await signMacBinary(join(templateDir, ...path.split('/')))
    }
    resealRoandTemplateManifest(templateDir, machO)
  }
  referencePackagedRoandBrowser(resourcesDir)
  compactPackagedRoandTemplate(resourcesDir)
  return { signedDarwinRipgrep }
}

/** `inner-signing-list.txt` lines are app-relative Windows paths; keep the template's. */
function resealSignedWindowsApp(appDir, signedListFile) {
  const prefix = `resources/${ROAND_TEMPLATE_RESOURCE_DIR}/`
  const signedAppPaths = readFileSync(signedListFile, 'utf8')
    .split(/\r?\n/)
    .map((line) => line.trim().replaceAll('\\', '/'))
  const signed = signedAppPaths
    .filter((line) => line.startsWith(prefix))
    .map((line) => line.slice(prefix.length))
  const resourcesDir = join(appDir, 'resources')
  if (!existsSync(join(resourcesDir, ROAND_TEMPLATE_RESOURCE_DIR))) {
    if (isRoandTemplateRequired()) {
      throw new Error(`Signed app is missing the roand deployment template under ${resourcesDir}`)
    }
    console.log('[packaged-roand-template] skipped reseal: this build ships no roand template')
    return
  }
  resealRoandTemplateManifest(join(resourcesDir, ROAND_TEMPLATE_RESOURCE_DIR), signed)
  const signedResources = signedAppPaths
    .filter((path) => path.startsWith('resources/'))
    .map((path) => path.slice(10))
  resealSignedPackagedRipgrep(resourcesDir, signedResources)
  resealSignedPackagedBrowser(resourcesDir, signedResources)
  verifyPackagedRoandTemplate(resourcesDir)
  console.log(`[packaged-roand-template] resealed ${signed.length} signed template file(s)`)
}

module.exports = {
  ROAND_TEMPLATE_RESOURCE_DIR,
  assertRoandTemplateBuilt,
  finalizePackagedRoandTemplate,
  findRoandTemplateMachOFiles,
  isRoandTemplateRequired,
  roandTemplateExtraResource,
  roandTemplateNodeModulesExtraResource,
  roandTemplateMacEntitlements,
  roandTemplateMacSignIgnore,
  resealRoandTemplateManifest,
  resealSignedWindowsApp
}

if (require.main === module) {
  const [flag, appDir, signedListFile] = process.argv.slice(2)
  if (flag !== '--reseal-signed' || !appDir || !signedListFile) {
    console.error('usage: packaged-roand-template.cjs --reseal-signed <appDir> <signedListFile>')
    process.exit(2)
  }
  resealSignedWindowsApp(resolve(appDir), resolve(signedListFile))
}
