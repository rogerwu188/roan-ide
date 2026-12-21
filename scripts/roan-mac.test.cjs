// Offline only. All Apple commands, signing inputs and builder callbacks are synthetic.
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const { gzipSync, gunzipSync } = require('node:zlib')
const { tmpdir } = require('node:os')
const { join } = require('node:path')
const { createHash } = require('node:crypto')
const { config, keys, inputs } = require('./roan-config-fixture.cjs')
const { verify, notarize } = require('./roan-mac.cjs')

test('release requires signing and notarization, explicit local dev, independent Windows', () => {
  for (const key of keys) assert.throws(() => config({ ...inputs, [key]: ' ' }), new RegExp(key))
  assert.throws(() => config({ ...inputs, CSC_IDENTITY_AUTO_DISCOVERY: 'false' }))
  assert.throws(() => config({ CI: 'true', ROAN_MAC_DEV: '1' }))
  assert.equal(config({ ROAN_MAC_DEV: '1' }).mac.identity, '-')
  assert.equal(config({}, 'win32').forceCodeSigning, false)
  const { mac, dmg, forceCodeSigning } = config(inputs)
  assert(forceCodeSigning && mac.hardenedRuntime && mac.notarize && mac.timestamp && dmg.sign)
  assert.equal(mac.identity, undefined)
  assert(mac.binaries.includes('Contents/MacOS/roan-provider-exec'))
})

test('release and dev mac configs ship and check roan-provider-exec; Windows stays independent', async () => {
  const helper = { from: 'native/provider-exec/.build/darwin-${arch}/roan-provider-exec', to: 'MacOS/roan-provider-exec' }
  for (const env of [inputs, { ROAN_MAC_DEV: '1' }]) {
    const built = config(env)
    assert.equal(JSON.stringify(built.mac.extraFiles.filter(f => f.to === helper.to)), JSON.stringify([helper]))
    for (const hook of ['beforePack', 'afterPack', 'afterSign', 'artifactBuildCompleted']) assert.equal(typeof built[hook], 'function')
  }
  const release = config(inputs)
  assert(release.forceCodeSigning && release.mac.notarize && release.mac.hardenedRuntime && release.dmg.sign)
  assert.equal(config({ ROAN_MAC_DEV: '1' }).mac.identity, '-')
  const win = config({}, 'win32')
  assert.equal(win.forceCodeSigning, false)
  // Config objects come from the vm realm, so compare their JSON.
  assert.equal(JSON.stringify(win.win.target), JSON.stringify([{ target: 'nsis', arch: ['x64'] }]))
  // Windows packing must never try to build or require the POSIX helper.
  await win.beforePack({ electronPlatformName: 'win32', arch: 1 })
  await win.afterPack({ electronPlatformName: 'win32', arch: 1, appOutDir: '/nonexistent' })
  await win.afterSign({ electronPlatformName: 'win32', arch: 1, appOutDir: '/nonexistent' })
  await win.artifactBuildCompleted({ file: '/nonexistent/ROAN-IDE-0.1.5-win-x64.exe', arch: 1 })
})

const version = '0.1.5'
const names = ['zip', 'dmg'].flatMap(ext => ['arm64', 'x64'].map(a => `ROAN-IDE-${version}-mac-${a}.${ext}`))
const yaml = { stringify: JSON.stringify, parse: JSON.parse }
function fixture(t, fault) {
  const root = fs.mkdtempSync(join(tmpdir(), 'roan-test-'))
  t.after(() => fs.rmSync(root, { recursive: true, force: true }))
  for (const name of names) fs.writeFileSync(join(root, name), name)
  const events = []
  let current
  const exec = (tool, ...args) => {
    const path = args.at(-1)
    events.push([tool, ...args])
    if (tool === 'ditto' || (tool === 'hdiutil' && args[0] === 'attach')) {
      const dir = tool === 'ditto' ? path : args.at(-2)
      current = tool === 'ditto' ? args.at(-2) : path
      const app = join(dir, 'ROAN IDE.app/Contents')
      for (const file of ['MacOS/ROAN IDE', 'MacOS/roan-provider-exec', 'Frameworks/Helper', 'Resources/addon.node']) {
        if (fault === 'provider' && current.endsWith('arm64.zip') && file.includes('provider')) continue
        fs.mkdirSync(join(app, file, '..'), { recursive: true })
        fs.writeFileSync(join(app, file), Buffer.from('cffaedfe', 'hex'), { mode: 0o755 })
      }
    } else if (tool === 'hdiutil') {
      fs.rmSync(join(path, 'ROAN IDE.app'), { recursive: true })
    } else if (tool === 'plutil') {
      return { CFBundleIdentifier: 'life.roan.ide', CFBundleShortVersionString: version,
        CFBundleExecutable: 'ROAN IDE' }[args[1]]
    } else if (tool === 'file') return 'Mach-O 64-bit executable'
    else if (tool === 'lipo') return current.includes('arm64') || fault === 'arch' ? 'arm64' : 'x86_64'
    else if (tool === 'codesign' && args[0] === '-dv') {
      if (fault === 'adhoc' && path.endsWith('provider-exec')) return 'Signature=adhoc'
      return [
        'Authority=Developer ID Application: Fixture',
        'TeamIdentifier=' + (fault === 'team' ? 'other' : 'fixture'),
        fault === 'runtime' && path.endsWith('Helper') ? '' : 'CodeDirectory v=20500 flags=0x10000(runtime)',
        fault === 'timestamp' && path.endsWith('addon.node') ? '' : 'Timestamp=Today'
      ].join('\n')
    } else if (tool === 'codesign' && args.includes('--deep') && fault === 'deep') throw Error('deep')
    else if (tool === 'spctl') {
      if (fault === 'Gatekeeper' && current?.endsWith('x64.dmg') && path.endsWith('.app')) throw Error(fault)
      return fault === 'source' ? 'accepted' : 'source=Notarized Developer ID'
    } else if (tool === 'xcrun' && fault === 'ticket') throw Error('ticket')
  }
  const build = async (path, format, map) => {
    events.push(['map', path])
    assert.equal(format, 'gzip')
    const bytes = fs.readFileSync(path)
    const part = { offset: 0, sizes: [fault === 'shortMap' ? 1 : bytes.length], checksums: ['fixture'] }
    if (fault !== 'blockmap') fs.writeFileSync(map, gzipSync(JSON.stringify({ version: '2', files: [part] })))
    return { size: fault === 'size' ? 1 : bytes.length,
      sha512: fault === 'hash' ? 'stale' : createHash('sha512').update(bytes).digest('base64') }
  }
  return { root, events, go: () => verify(root, version, 'fixture', exec, build, yaml) }
}

test('verify four downloads before regenerating maps and legacy ZIP metadata', async t => {
  const { go, root, events } = fixture(t)
  await go()
  const meta = JSON.parse(fs.readFileSync(join(root, 'latest-mac.yml')))
  assert.deepEqual(meta.files.map(f => f.url), names)
  assert.equal(meta.path, names[0])
  assert.equal(meta.sha512, meta.files[0].sha512)
  for (const f of meta.files) {
    assert.equal(f.size, f.url.length)
    assert.equal(f.sha512, createHash('sha512').update(f.url).digest('base64'))
    assert.equal(JSON.parse(gunzipSync(fs.readFileSync(join(root, f.url + '.blockmap')))).files[0].sizes[0], f.size)
  }
  assert(events.slice(-4).every(e => e[0] === 'map'))
  for (const [tool, count] of [['spctl', 6], ['ditto', 2], ['hdiutil', 4], ['xcrun', 6]]) {
    assert.equal(events.filter(e => e[0] === tool).length, count)
  }
})

for (const [fault, error] of Object.entries({
  provider: /roan-provider-exec/, arch: /architecture/, adhoc: /Wrong signer/, team: /Wrong signer/,
  runtime: /runtime/, timestamp: /timestamp/, deep: /deep/, ticket: /ticket/, Gatekeeper: /Gatekeeper/,
  source: /notarization/, size: /Stale size/, hash: /Stale SHA512/, blockmap: /blockmap/, shortMap: /Invalid blockmap/
})) {
  test('reject ' + fault, async t => {
    const { root, go, events } = fixture(t, fault)
    await assert.rejects(go(), error)
    assert(!fs.existsSync(join(root, 'latest-mac.yml')))
    if (fault === 'Gatekeeper') assert.equal(events.at(-1)[1], 'detach')
  })
}

test('DMG submission requires Accepted before stapling', t => {
  const { root } = fixture(t)
  const file = join(root, names[2])
  const calls = []
  for (const status of ['Invalid', 'Accepted']) {
    const submit = () => notarize(file, (...args) => {
      if (args[0] === 'codesign') return 'Authority=Developer ID Application: Fixture\nTeamIdentifier=1\nTimestamp=Today'
      calls.push(args[1])
      return JSON.stringify({ status })
    }, inputs)
    if (status === 'Invalid') assert.throws(submit, /rejected/)
    else submit()
  }
  assert.deepEqual(calls, ['notarytool', 'notarytool', 'stapler'])
})
