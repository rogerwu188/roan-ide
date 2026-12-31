const assert = require('node:assert/strict')
const { test } = require('node:test')
const { mkdirSync, mkdtempSync, rmSync, writeFileSync } = require('node:fs')
const { tmpdir } = require('node:os')
const { join } = require('node:path')
const { config, inputs } = require('./roan-config-fixture.cjs')
const {
  verifyMapping,
  verifyUnpackedOutput,
  verifyPackagedWatcher
} = require('../config/roan-packaged-resources.cjs')
const {
  verifyPackagedPluginResources
} = require('../config/scripts/desktop-distribution/runtime-verification/verify-packaged-plugin-resources.cjs')
const upstream = require('../config/electron-builder.config.cjs')

test('ROAN preserves upstream file rules, platform payloads and native builds', () => {
  for (const roan of [config(inputs), config({}, 'win32'), config({}, 'linux')]) {
    assert.deepEqual(roan.files, upstream.files)
    assert.equal(roan.beforeBuild, upstream.beforeBuild)
    assert.equal(roan.npmRebuild, true)
    for (const section of ['', 'mac', 'win', 'linux']) {
      const base = section ? upstream[section] : upstream
      const actual = section ? roan[section] : roan
      for (const field of ['asarUnpack', 'extraResources', 'extraFiles', 'signIgnore']) {
        for (const entry of base[field] ?? []) {
          assert(
            actual[field].some((item) => JSON.stringify(item) === JSON.stringify(entry)),
            `${section}.${field} lost ${JSON.stringify(entry)}`
          )
        }
      }
    }
    for (const platform of ['mac', 'linux', ...(process.platform === 'win32' ? ['win'] : [])]) {
      const targets = roan[platform].extraResources.map(({ to }) => to.replaceAll('\\', '/'))
      for (const dep of ['@roan/process-host', '@parcel/watcher', 'picomatch', 'semver', 'zod']) {
        assert(targets.includes('node_modules/' + dep), platform + ' missing ' + dep)
      }
    }
    assert.equal(roan.mac.artifactName, 'ROAN-IDE-${version}-mac-${arch}.${ext}')
    assert.equal(roan.dmg.artifactName, roan.mac.artifactName)
    assert.equal(roan.nsis.artifactName, 'ROAN-IDE-${version}-win-${arch}.${ext}')
  }
})

test('a watcher entry and a binding for the wrong CPU cannot pass the package check', async (t) => {
  const root = mkdtempSync(join(tmpdir(), 'roan-watcher-'))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const parcel = join(root, 'node_modules', '@parcel')
  const entry = join(root, 'app.asar.unpacked', 'out', 'main')
  mkdirSync(entry, { recursive: true })
  writeFileSync(join(entry, 'parcel-watcher-process-entry.js'), 'process.exit(0)')
  mkdirSync(join(parcel, 'watcher'), { recursive: true })
  writeFileSync(join(parcel, 'watcher', 'index.js'), 'module.exports = {}')
  mkdirSync(join(parcel, 'watcher-darwin-x64'))
  writeFileSync(join(parcel, 'watcher-darwin-x64', 'watcher.node'), 'other architecture')
  await assert.rejects(verifyPackagedWatcher(root, 'darwin', 'arm64'), /watcher-darwin-arm64/)
})

test('bundled plugins match the pinned index before packaging', () => {
  verifyPackagedPluginResources(join(__dirname, '../resources'))
})

test('new unpacked chunks must be on disk, while excluded source maps stay out', (t) => {
  const root = mkdtempSync(join(tmpdir(), 'roan-unpack-'))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const unpacked = join(root, 'app.asar.unpacked')
  const config = { files: ['!out/**/*.map'], asarUnpack: ['out/new-worker/**'] }
  const check = () => verifyUnpackedOutput(config, unpacked, root)
  mkdirSync(join(root, 'out/new-worker'), { recursive: true })
  writeFileSync(join(root, 'out/new-worker/chunk.js'), 'run()')
  writeFileSync(join(root, 'out/new-worker/chunk.js.map'), '{}')
  assert.throws(check, /chunk\.js/)
  mkdirSync(join(unpacked, 'out/new-worker'), { recursive: true })
  writeFileSync(join(unpacked, 'out/new-worker/chunk.js'), 'run()')
  check()
})

test('one missing or empty binary fails even when other helpers share its directory', (t) => {
  const root = mkdtempSync(join(tmpdir(), 'roan-copy-'))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const mapping = { from: 'build/${arch}', to: 'bin', filter: ['roan-sidecar'] }
  // Windows has no executable bit for the Mac rule to read.
  const platform = process.platform === 'win32' ? 'win32' : 'darwin'
  const check = () => verifyMapping(mapping, root, 'arm64', platform, root)
  mkdirSync(join(root, 'build/arm64'), { recursive: true })
  mkdirSync(join(root, 'bin'))
  writeFileSync(join(root, 'build/arm64/roan-sidecar'), 'binary')
  writeFileSync(join(root, 'bin/roan-terminal-host'), 'binary')
  assert.throws(check, /roan-sidecar/)
  const sidecar = join(root, 'bin/roan-sidecar')
  writeFileSync(sidecar, '', { mode: 0o755 })
  assert.throws(check, /roan-sidecar/)
  writeFileSync(sidecar, 'binary')
  check()
})
