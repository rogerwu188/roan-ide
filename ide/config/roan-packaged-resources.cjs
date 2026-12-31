const { fork } = require('node:child_process')
const {
  globSync,
  lstatSync,
  mkdtempSync,
  readdirSync,
  realpathSync,
  rmSync,
  statSync,
  writeFileSync
} = require('node:fs')
const { tmpdir } = require('node:os')
const { join, matchesGlob, relative, resolve } = require('node:path')
const { normalizeElectronArchitecture } = require('./packaged-runtime-node-modules.cjs')
const {
  assertMobileWebBundleBuilt
} = require('./scripts/desktop-distribution/runtime-verification/verify-packaged-mobile-web-bundle.cjs')

const root = resolve(__dirname, '..')
const targets = { darwin: 'mac', linux: 'linux', win32: 'win' }

function requireFile(path, executable = false, allowEmpty = false) {
  const stat = lstatSync(path, { throwIfNoEntry: false })
  if (!stat?.isFile() || (!allowEmpty && !stat.size) || (executable && !(stat.mode & 0o111))) {
    throw new Error('Missing or invalid packaged resource: ' + path)
  }
}

// Check the copy before upstream removes foreign CPUs and deduplicates template files.
function verifyMapping(mapping, base, arch, platform, projectDir = root) {
  const expand = (value) => value.replaceAll('${arch}', arch)
  const { from, to, filter } =
    typeof mapping === 'string' ? { from: mapping, to: mapping } : mapping
  const source = resolve(projectDir, expand(from))
  const target = join(base, expand(to))
  const input = statSync(source, { throwIfNoEntry: false })
  if (!input) {
    if (from === 'resources/onboarding/feature-wall') {
      console.warn('[roan-resources] Missing tour media sources: ' + source)
      return
    }
    throw new Error('Missing packaging input: ' + source)
  }
  if (input.isFile()) {
    requireFile(target)
    return
  }
  if (to.replaceAll('\\', '/').startsWith('node_modules/')) {
    // The upstream prune and import checks cover the package's runtime files.
    requireFile(join(target, 'package.json'))
    return
  }
  if (to === 'roand-template' || to === 'roand-template/node_modules') {
    // Upstream checks all files against the template's hash manifest during compaction.
    if (!statSync(target, { throwIfNoEntry: false })?.isDirectory()) {
      throw new Error('Missing packaged template directory: ' + target)
    }
    return
  }
  if (from === 'resources/onboarding/feature-wall') {
    const {
      FEATURE_WALL_TILES
    } = require('../src/shared/feature-education/explore/feature-wall-tiles.ts')
    for (const tile of FEATURE_WALL_TILES) {
      if (tile.kind !== 'media') continue
      for (const name of [tile.gifPath, tile.posterPath, tile.recordedAtPath]) {
        requireFile(join(target, name))
      }
    }
  }
  let matched = 0
  for (const entry of readdirSync(source, { recursive: true, withFileTypes: true })) {
    if (!entry.isFile()) continue
    const file = join(entry.parentPath, entry.name)
    const name = relative(source, file)
    if (filter && !filter.some((pattern) => matchesGlob(name, expand(pattern)))) continue
    const executable = to === 'bin' && platform !== 'win32'
    requireFile(join(target, name), executable, statSync(file).size === 0)
    matched++
  }
  if (!matched) throw new Error('No matching resources in ' + source)
}

// Check emitted files, including new workers and chunks. Some legacy globs no longer
// emit any files, and the original afterPack deliberately prunes unused shared JS.
function verifyUnpackedOutput(config, unpacked, projectDir = root) {
  const patterns = config.asarUnpack.filter((pattern) => pattern.startsWith('out/'))
  const exclude = config.files
    .filter((pattern) => typeof pattern === 'string' && pattern.startsWith('!out/'))
    .map((pattern) => pattern.slice(1))
  let count = 0
  for (const entry of globSync(patterns, { cwd: projectDir, exclude, withFileTypes: true })) {
    if (!entry.isFile()) continue
    const source = join(entry.parentPath, entry.name)
    requireFile(join(unpacked, relative(projectDir, source)), false, statSync(source).size === 0)
    count++
  }
  console.log('[roan-resources] verified ' + count + ' unpacked build files')
}

function verifyResourceCopies(config, context, resources) {
  const { electronPlatformName: platform, arch } = context
  const cpu = normalizeElectronArchitecture(arch)
  const files = platform === 'darwin' ? join(resources, '..') : context.appOutDir
  for (const section of [config, config[targets[platform]]]) {
    for (const [key, base] of [
      ['extraResources', resources],
      ['extraFiles', files]
    ]) {
      for (const mapping of section[key] ?? []) verifyMapping(mapping, base, cpu, platform)
    }
  }
  requireFile(join(resources, 'app.asar'))
  verifyUnpackedOutput(config, join(resources, 'app.asar.unpacked'))
  assertMobileWebBundleBuilt(join(resources, 'app.asar.unpacked', 'out', 'mobile-web'))
}

function verifyRuntimeResources(resources, platform) {
  const exe = platform === 'win32' ? '.exe' : ''
  for (const name of ['roan-terminal-host', 'roan-sidecar', 'journal-file-lock']) {
    requireFile(join(resources, 'bin', name + exe), !exe)
  }
  if (!exe) requireFile(join(resources, 'bin', platform === 'darwin' ? 'roan' : 'roan-ide'), true)
  for (const dependency of ['picomatch', 'semver']) {
    requireFile(join(resources, 'node_modules', dependency, 'index.js'))
  }
}

// The watched folder stays locked on Windows until the watcher process is gone.
async function stopWatcher(child) {
  if (child.exitCode !== null || child.signalCode !== null) return
  await new Promise((resolve) => {
    const timer = setTimeout(() => child.kill(), 3000)
    const giveUp = setTimeout(resolve, 6000)
    child.once('exit', () => {
      clearTimeout(timer)
      clearTimeout(giveUp)
      resolve()
    })
    if (child.connected) child.disconnect()
  })
}

// The entry can start even when the first subscription will fail to load the native binding.
async function verifyPackagedWatcher(resources, platform, arch) {
  const cpu = normalizeElectronArchitecture(arch)
  const parcel = join(resources, 'node_modules', '@parcel')
  requireFile(join(parcel, 'watcher', 'index.js'))
  const libc =
    platform === 'linux'
      ? process.report.getReport().header.glibcVersionRuntime
        ? '-glibc'
        : '-musl'
      : ''
  requireFile(join(parcel, `watcher-${platform}-${cpu}${libc}`, 'watcher.node'))
  if (platform !== process.platform || cpu !== process.arch) return

  const entry = resolve(resources, 'app.asar.unpacked/out/main/parcel-watcher-process-entry.js')
  const dir = realpathSync(mkdtempSync(join(tmpdir(), 'roan-watch-')))
  const file = join(dir, 'sample.txt')
  let child
  let timer
  try {
    child = fork(entry, [], {
      cwd: dir,
      execArgv: ['--no-global-search-paths'],
      env: { SystemRoot: process.env.SystemRoot, HOME: dir, USERPROFILE: dir },
      windowsHide: true,
      stdio: ['ignore', 'ignore', 'inherit', 'ipc']
    })
    await new Promise((resolve, reject) => {
      timer = setTimeout(
        () => reject(new Error('Packaged watcher did not deliver a file change')),
        15000
      )
      child.once('error', reject)
      child.once('exit', (code) => reject(new Error('Packaged watcher exited: ' + code)))
      child.on('message', (message) => {
        if (message.op === 'subscribe-failed' || message.op === 'watch-error') {
          reject(new Error('Packaged watcher: ' + message.message))
        } else if (message.op === 'subscribed') {
          try {
            writeFileSync(file, 'check')
          } catch (error) {
            reject(error)
          }
        } else if (
          message.op === 'events' &&
          message.events.some((event) => relative(file, event.path) === '')
        ) {
          resolve()
        }
      })
      child.send({ op: 'subscribe', id: 1, dir, opts: {} })
    })
  } finally {
    clearTimeout(timer)
    if (child) await stopWatcher(child)
    try {
      rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 })
    } catch (error) {
      // Windows can hold a watched folder a moment longer. An empty temp folder must not fail the build.
      console.warn('[roan-resources] temp folder not removed: ' + error.code)
    }
  }
}

module.exports = {
  verifyMapping,
  verifyUnpackedOutput,
  verifyResourceCopies,
  verifyRuntimeResources,
  verifyPackagedWatcher
}
