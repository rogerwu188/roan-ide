// Offline only. All Apple commands, signing inputs and builder callbacks are synthetic.
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const { gzipSync, gunzipSync } = require('node:zlib')
const { tmpdir } = require('node:os')
const { join } = require('node:path')
const { createHash } = require('node:crypto')
const { config, keys, inputs } = require('./roan-config-fixture.cjs')
const { verify, notarize, notaryCredentials } = require('./roan-mac.cjs')
const { createMacSigner } = require('./roan-mac-sign.cjs')
const { verifyPackagedCli } = require('../config/roan-packaged-cli.cjs')
const {
  UNPACKED_NODE_ENTRIES,
  verifyPackagedLiveChannel,
  verifyPackagedNodeEntries
} = require('../config/roan-packaged-node-entries.cjs')

test('release requires signing and notarization, explicit local dev, independent Windows', () => {
  for (const key of keys) {
    assert.throws(() => config({ ...inputs, [key]: ' ' }), new RegExp(key))
  }
  assert.throws(() => config({ ...inputs, CSC_IDENTITY_AUTO_DISCOVERY: 'false' }))
  assert.throws(() => config({ CI: 'true', ROAN_MAC_DEV: '1' }))
  assert.equal(config({ ROAN_MAC_DEV: '1' }).mac.identity, '-')
  assert.equal(config({}, 'win32').forceCodeSigning, false)
  const { mac, dmg, forceCodeSigning } = config(inputs)
  assert(forceCodeSigning && mac.hardenedRuntime && mac.notarize && mac.timestamp && dmg.sign)
  assert.equal(mac.identity, undefined)
  assert(mac.binaries.includes('Contents/MacOS/roan-provider-exec'))
})

test('CLI, terminal daemon and relay load from unpacked files in development and release bundles', () => {
  for (const built of [config(inputs), config({ ROAN_MAC_DEV: '1' }), config({}, 'win32')]) {
    for (const file of [
      'out/package.json',
      'out/cli/**',
      'out/shared/**',
      'out/main/daemon-entry.js',
      'out/main/daemon-relay-entry.js',
      'out/main/chunks/node-*.js'
    ]) {
      assert(built.asarUnpack.includes(file), file)
    }
  }
})

test('session scanner and other child-process entries are unpacked in every bundle', () => {
  // The upstream config is the reference: an entry added there must also ship unpacked here.
  const upstream = fs.readFileSync(join(__dirname, '../config/electron-builder.config.cjs'), 'utf8')
  const start = upstream.indexOf('asarUnpack: [')
  const list = upstream.slice(start, upstream.indexOf('\n  ],', start))
  const expected = [...list.matchAll(/'(out\/main\/[^/*']+\.js)'/g)].map((match) => match[1])
  assert(expected.includes('out/main/session-scanner-service-entry.js'))
  for (const built of [config(inputs), config({ ROAN_MAC_DEV: '1' }), config({}, 'win32')]) {
    assert(built.asarUnpack.includes('out/main/example-project-channel.js'))
    assert.deepEqual(
      expected.filter((entry) => !built.asarUnpack.includes(entry)),
      []
    )
  }
})

test('plain Node starts the live channel only when its transitive chunks are unpacked', (t) => {
  const entry = 'out/main/example-project-channel.js'
  assert(UNPACKED_NODE_ENTRIES.includes(entry))
  const resources = fs.mkdtempSync(join(tmpdir(), 'example-project-resources-'))
  t.after(() => fs.rmSync(resources, { recursive: true, force: true }))
  const unpacked = join(resources, 'app.asar.unpacked')
  const chunks = join(unpacked, 'out/main/chunks')
  fs.mkdirSync(chunks, { recursive: true })
  fs.writeFileSync(join(unpacked, entry), "require('./chunks/node-live.js')")
  fs.writeFileSync(join(chunks, 'node-live.js'), "require('./node-wire.js')")
  assert.throws(() => verifyPackagedLiveChannel(resources), /Cannot find module.*node-wire\.js/)
  fs.writeFileSync(join(chunks, 'node-wire.js'), 'process.stdin.resume()')
  verifyPackagedLiveChannel(resources)
})

test('afterPack rejects a missing or empty child-process entry in each shipping architecture', async (t) => {
  const root = fs.mkdtempSync(join(tmpdir(), 'roan-entry-check-'))
  t.after(() => fs.rmSync(root, { recursive: true }))
  for (const [platform, arch] of [
    ['darwin', 3],
    ['darwin', 1],
    ['win32', 1]
  ]) {
    const appOutDir = join(root, `${platform}-${arch}`)
    const packager = { appInfo: { productFilename: 'ROAN IDE' } }
    const context = { appOutDir, electronPlatformName: platform, arch, packager }
    const resources =
      platform === 'darwin'
        ? join(appOutDir, 'ROAN IDE.app', 'Contents', 'Resources')
        : join(appOutDir, 'resources')
    const unpacked = join(resources, 'app.asar.unpacked')
    for (const entry of ['out/cli/index.js', ...UNPACKED_NODE_ENTRIES]) {
      fs.mkdirSync(join(unpacked, entry, '..'), { recursive: true })
      fs.writeFileSync(join(unpacked, entry), '// entry\n')
    }
    verifyPackagedNodeEntries(context)
    const scanner = join(unpacked, 'out/main/session-scanner-service-entry.js')
    fs.writeFileSync(scanner, '')
    assert.throws(() => verifyPackagedNodeEntries(context), /session-scanner-service-entry\.js/)
    fs.rmSync(scanner)
    const built = platform === 'darwin' ? config(inputs) : config({}, platform)
    await assert.rejects(built.afterPack(context), /session-scanner-service-entry\.js/)
  }
})

test('afterPack rejects a missing CLI in each shipping architecture', async (t) => {
  const root = fs.mkdtempSync(join(tmpdir(), 'roan-cli-check-'))
  t.after(() => fs.rmSync(root, { recursive: true }))
  for (const [platform, arch] of [
    ['darwin', 3],
    ['darwin', 1],
    ['win32', 1]
  ]) {
    const appOutDir = join(root, `${platform}-${arch}`)
    const packager = { appInfo: { productFilename: 'ROAN IDE' } }
    const context = { appOutDir, electronPlatformName: platform, arch, packager }
    const built = platform === 'darwin' ? config(inputs) : config({}, platform)
    await assert.rejects(built.afterPack(context), /Missing or invalid packaged CLI/)
    const resources =
      platform === 'darwin'
        ? join(appOutDir, 'ROAN IDE.app', 'Contents', 'Resources')
        : join(appOutDir, 'resources')
    const directory = join(resources, 'app.asar.unpacked', 'out', 'cli')
    fs.mkdirSync(directory, { recursive: true })
    const entry = join(directory, 'index.js')
    fs.writeFileSync(entry, '')
    assert.throws(() => verifyPackagedCli(context), /Missing or invalid packaged CLI/)
    fs.writeFileSync(entry, '#!/usr/bin/env node\n')
    verifyPackagedCli(context)
  }
})

test('release and dev mac configs ship and check roan-provider-exec; Windows stays independent', async () => {
  const helper = {
    from: 'native/provider-exec/.build/darwin-${arch}/roan-provider-exec',
    to: 'MacOS/roan-provider-exec'
  }
  for (const env of [inputs, { ROAN_MAC_DEV: '1' }]) {
    const built = config(env)
    assert.equal(
      JSON.stringify(built.mac.extraFiles.filter((f) => f.to === helper.to)),
      JSON.stringify([helper])
    )
    for (const hook of ['beforePack', 'afterPack', 'afterSign', 'artifactBuildCompleted']) {
      assert.equal(typeof built[hook], 'function')
    }
  }
  const release = config(inputs)
  assert(
    release.forceCodeSigning &&
      release.mac.notarize &&
      release.mac.hardenedRuntime &&
      release.dmg.sign
  )
  assert.equal(config({ ROAN_MAC_DEV: '1' }).mac.identity, '-')
  const win = config({}, 'win32')
  assert.equal(win.forceCodeSigning, false)
  // Config objects come from the vm realm, so compare their JSON.
  assert.equal(JSON.stringify(win.win.target), JSON.stringify([{ target: 'nsis', arch: ['x64'] }]))
  // Windows packing must never try to build or require the POSIX helper.
  assert(!win.win.extraResources.some(({ to }) => to.includes('provider-exec')))
  await assert.rejects(
    win.afterPack({ electronPlatformName: 'win32', arch: 1, appOutDir: '/nonexistent' }),
    /Missing or invalid packaged CLI/
  )
  await win.afterSign({ electronPlatformName: 'win32', arch: 1, appOutDir: '/nonexistent' })
  await win.artifactBuildCompleted({ file: 'ROAN-IDE-0.1.5-win-x64.exe.blockmap', arch: 1 })
})

const version = '0.1.5'
const names = ['zip', 'dmg'].flatMap((ext) =>
  ['arm64', 'x64'].map((a) => `ROAN-IDE-${version}-mac-${a}.${ext}`)
)
const yaml = { stringify: JSON.stringify, parse: JSON.parse }
function fixture(t, fault, team = 'fixture') {
  const root = fs.mkdtempSync(join(tmpdir(), 'roan-test-'))
  t.after(() => fs.rmSync(root, { recursive: true, force: true }))
  for (const name of names) {
    fs.writeFileSync(join(root, name), name)
  }
  const events = []
  let current
  const exec = (tool, ...args) => {
    const path = args.at(-1)
    events.push([tool, ...args])
    if (tool === 'ditto' || (tool === 'hdiutil' && args[0] === 'attach')) {
      const dir = tool === 'ditto' ? path : args.at(-2)
      current = tool === 'ditto' ? args.at(-2) : path
      const app = join(dir, 'ROAN IDE.app/Contents')
      const arch = current.includes('arm64') ? 'arm64' : 'x64'
      const native = arch === 'arm64' ? 'darwin-arm64-metal' : 'darwin-x64-cpu'
      for (const file of [
        'transcribe-cpp/dist/index.js',
        'koffi/package.json',
        `@transcribe-cpp/${native}/contract.json`,
        `@transcribe-cpp/${native}/libtranscribe.dylib`,
        `@koromix/koffi-darwin-${arch}/koffi.node`
      ]) {
        if (fault === 'speech' && arch === 'x64' && file.endsWith('.dylib')) {
          continue
        }
        const target = join(app, 'Resources/node_modules', file)
        fs.mkdirSync(join(target, '..'), { recursive: true })
        fs.writeFileSync(target, 'fixture')
      }
      for (const file of [
        'MacOS/ROAN IDE',
        'MacOS/roan-provider-exec',
        'Frameworks/Helper',
        'Resources/addon.node'
      ]) {
        if (fault === 'provider' && current.endsWith('arm64.zip') && file.includes('provider')) {
          continue
        }
        fs.mkdirSync(join(app, file, '..'), { recursive: true })
        fs.writeFileSync(join(app, file), Buffer.from('cffaedfe', 'hex'), { mode: 0o755 })
      }
    } else if (tool === 'hdiutil') {
      fs.rmSync(join(path, 'ROAN IDE.app'), { recursive: true })
    } else if (tool === 'plutil') {
      return {
        CFBundleIdentifier: 'life.roan.ide',
        CFBundleShortVersionString: version,
        NSMicrophoneUsageDescription: 'Dictation',
        CFBundleExecutable: 'ROAN IDE'
      }[args[1]]
    } else if (tool === 'file') {
      return 'Mach-O 64-bit executable'
    } else if (tool === 'lipo') {
      return current.includes('arm64') || fault === 'arch' ? 'arm64' : 'x86_64'
    } else if (tool === 'codesign' && args[0] === '-dv') {
      if (fault === 'adhoc' && path.endsWith('provider-exec')) {
        return 'Signature=adhoc'
      }
      if (fault === 'machO' && path.endsWith('addon.node')) {
        return 'Signature=adhoc'
      }
      if (fault === 'machO' && path.endsWith('Helper')) {
        return signed.replace('=1', '=fixture')
      }
      if (fault === 'mixedTeam' && path.endsWith('addon.node')) {
        return `${signed.replace('=1', '=other')}\nCodeDirectory v=20500 flags=0x10000(runtime)`
      }
      return [
        'Authority=Developer ID Application: Fixture',
        `TeamIdentifier=${fault === 'team' ? 'other' : 'fixture'}`,
        fault === 'runtime' && path.endsWith('Helper')
          ? ''
          : 'CodeDirectory v=20500 flags=0x10000(runtime)',
        fault === 'timestamp' && path.endsWith('addon.node') ? '' : 'Timestamp=Today'
      ].join('\n')
    } else if (tool === 'codesign' && args.includes('--deep') && fault === 'deep') {
      throw new Error('deep')
    } else if (tool === 'spctl') {
      if (fault === 'Gatekeeper' && current?.endsWith('x64.dmg') && path.endsWith('.app')) {
        throw new Error(fault)
      }
      return fault === 'source' ? 'accepted' : 'source=Notarized Developer ID'
    } else if (tool === 'xcrun' && fault === 'ticket') {
      throw new Error('ticket')
    }
  }
  const build = async (path, format, map) => {
    events.push(['map', path])
    assert.equal(format, 'gzip')
    const bytes = fs.readFileSync(path)
    const part = {
      offset: 0,
      sizes: [fault === 'shortMap' ? 1 : bytes.length],
      checksums: ['fixture']
    }
    if (fault !== 'blockmap') {
      fs.writeFileSync(map, gzipSync(JSON.stringify({ version: '2', files: [part] })))
    }
    return {
      size: fault === 'size' ? 1 : bytes.length,
      sha512: fault === 'hash' ? 'stale' : createHash('sha512').update(bytes).digest('base64')
    }
  }
  return { root, events, go: () => verify(root, version, team, exec, build, yaml) }
}

test('verify four downloads before regenerating maps and legacy ZIP metadata', async (t) => {
  const { go, root, events } = fixture(t)
  await go()
  const meta = JSON.parse(fs.readFileSync(join(root, 'latest-mac.yml')))
  assert.deepEqual(
    meta.files.map((f) => f.url),
    names
  )
  assert.equal(meta.path, names[0])
  assert.equal(meta.sha512, meta.files[0].sha512)
  for (const f of meta.files) {
    assert.equal(f.size, f.url.length)
    assert.equal(f.sha512, createHash('sha512').update(f.url).digest('base64'))
    assert.equal(
      JSON.parse(gunzipSync(fs.readFileSync(join(root, `${f.url}.blockmap`)))).files[0].sizes[0],
      f.size
    )
  }
  assert(events.slice(-4).every((e) => e[0] === 'map'))
  for (const [tool, count] of [
    ['spctl', 6],
    ['ditto', 2],
    ['hdiutil', 4],
    ['xcrun', 6]
  ]) {
    assert.equal(events.filter((e) => e[0] === tool).length, count)
  }
})

for (const [fault, error] of Object.entries({
  speech: /Missing native speech library/,
  provider: /roan-provider-exec/,
  arch: /architecture/,
  adhoc: /Wrong signer/,
  team: /Wrong signer/,
  runtime: /runtime/,
  timestamp: /timestamp/,
  deep: /deep/,
  ticket: /ticket/,
  Gatekeeper: /Gatekeeper/,
  source: /notarization/,
  size: /Stale size/,
  hash: /Stale SHA512/,
  blockmap: /blockmap/,
  shortMap: /Invalid blockmap/
})) {
  test(`reject ${fault}`, async (t) => {
    const { root, go, events } = fixture(t, fault)
    await assert.rejects(go(), error)
    assert(!fs.existsSync(join(root, 'latest-mac.yml')))
    if (fault === 'Gatekeeper') {
      assert.equal(events.at(-1)[1], 'detach')
    }
  })
}

test('DMG submission requires Accepted before stapling', (t) => {
  const { root } = fixture(t)
  const file = join(root, names[2])
  const calls = []
  for (const status of ['Invalid', 'Accepted']) {
    const submit = () =>
      notarize(
        file,
        (...args) => {
          if (args[0] === 'codesign') {
            return 'Authority=Developer ID Application: Fixture\nTeamIdentifier=1\nTimestamp=Today'
          }
          calls.push(args[1])
          return JSON.stringify({ status })
        },
        inputs
      )
    if (status === 'Invalid') {
      assert.throws(submit, /rejected/)
    } else {
      submit()
    }
  }
  assert.deepEqual(calls, ['notarytool', 'notarytool', 'stapler'])
})

const signed = 'Authority=Developer ID Application: Fixture\nTeamIdentifier=1\nTimestamp=Today'
function apiEnv(root) {
  const key = join(root, 'fixture.p8')
  fs.writeFileSync(key, 'synthetic')
  return { APPLE_API_KEY: key, APPLE_API_KEY_ID: 'fixture-id', APPLE_API_ISSUER: 'fixture-issuer' }
}

test('API key notarizes without Apple ID variables and wins when both are set', (t) => {
  const { root } = fixture(t)
  const env = apiEnv(root)
  const auth = ['--key', env.APPLE_API_KEY, '--key-id', 'fixture-id', '--issuer', 'fixture-issuer']
  for (const extra of [{}, inputs]) {
    const calls = []
    notarize(
      join(root, names[2]),
      (tool, ...args) => {
        if (tool === 'codesign') {
          return signed
        }
        calls.push(args)
        return JSON.stringify({ id: 'job', status: 'Accepted' })
      },
      { ...extra, ...env }
    )
    assert.deepEqual(calls, [
      ['notarytool', 'submit', join(root, names[2]), '--wait', '--output-format', 'json', ...auth],
      ['stapler', 'staple', join(root, names[2])]
    ])
  }
})

test('incomplete credentials name every missing variable and no value', (t) => {
  const { root } = fixture(t)
  const refuse = () => assert.fail('must not run tools')
  assert.throws(
    () =>
      notarize(join(root, names[2]), refuse, {
        APPLE_API_KEY_ID: 'secret-a',
        APPLE_ID: 'secret-b'
      }),
    ({ message }) => {
      assert.match(message, /API key: missing APPLE_API_KEY, APPLE_API_ISSUER\./)
      assert.match(message, /Apple ID: missing APPLE_APP_SPECIFIC_PASSWORD, APPLE_TEAM_ID$/)
      return !message.includes('secret')
    }
  )
  assert.throws(
    () => notaryCredentials({ ...apiEnv(root), APPLE_API_KEY: 'secret-pasted-key' }),
    ({ message }) => /absolute path/.test(message) && !message.includes('secret')
  )
})

test('a rejected submission prints the reasons from Apple, whatever the exit code', (t) => {
  const { root } = fixture(t)
  const env = apiEnv(root)
  const response = JSON.stringify({ id: 'job-1', status: 'Invalid' })
  for (const exitFails of [false, true]) {
    const calls = []
    const printed = []
    assert.throws(
      () =>
        notarize(
          join(root, names[2]),
          (tool, ...args) => {
            if (tool === 'codesign') {
              return signed
            }
            calls.push(args)
            if (args[1] === 'log') {
              return JSON.stringify({
                statusSummary: 'Archive contains critical validation errors',
                issues: [
                  { severity: 'error', path: 'a/addon.node', message: 'The binary is not signed.' }
                ]
              })
            }
            if (exitFails) {
              throw Object.assign(new Error('failed'), { stdout: response })
            }
            return response
          },
          env,
          (line) => printed.push(line)
        ),
      /rejected \(Invalid\)/
    )
    assert.deepEqual(
      calls.map((c) => c[1]),
      ['submit', 'log']
    )
    assert.deepEqual(calls[1].slice(2), [
      'job-1',
      '--key',
      env.APPLE_API_KEY,
      '--key-id',
      'fixture-id',
      '--issuer',
      'fixture-issuer'
    ])
    assert.match(
      printed.join('\n'),
      /critical validation errors[^]*a\/addon\.node \| The binary is not signed/
    )
  }
})

test('verify lists every bad Mach-O file in the app', async (t) => {
  const { root, go } = fixture(t, 'machO')
  await assert.rejects(go(), ({ message }) => {
    assert.match(
      message,
      /Wrong signer, Missing timestamp, Missing hardened runtime: Contents\/Resources\/addon\.node/
    )
    assert.match(message, /Missing hardened runtime: Contents\/Frameworks\/Helper/)
    return !message.includes('MacOS/')
  })
  assert(!fs.existsSync(join(root, 'latest-mac.yml')))
})

test('verify without a configured team still rejects mixed teams', async (t) => {
  await fixture(t, undefined, '').go()
  await assert.rejects(
    fixture(t, 'mixedTeam', '').go(),
    /Wrong signer: Contents\/Resources\/addon\.node/
  )
})

test('keychain mode needs no certificate variables; API key replaces Apple ID for electron-builder', (t) => {
  const { root } = fixture(t)
  const env = {
    ROAN_MAC_SIGN: '1',
    ROAN_MAC_NOTARIZE: '1',
    CSC_LINK: '',
    CSC_KEY_PASSWORD: '',
    APPLE_ID: 'x',
    APPLE_APP_SPECIFIC_PASSWORD: 'x',
    ...apiEnv(root),
    CSC_NAME: 'Developer ID Application: Fixture'
  }
  const { mac, forceCodeSigning } = config(env, 'darwin', (seen) => {
    env.after = seen
  })
  assert(forceCodeSigning && mac.notarize && mac.hardenedRuntime)
  assert.equal(mac.identity, undefined)
  for (const key of ['CSC_LINK', 'CSC_KEY_PASSWORD', 'APPLE_ID', 'APPLE_APP_SPECIFIC_PASSWORD']) {
    assert(!(key in env.after), key)
  }
  assert.equal(env.after.CSC_NAME, 'Fixture')
  assert.equal(env.after.CSC_IDENTITY_AUTO_DISCOVERY, 'true')
})

test('entitlements allow bundled native modules and never debugging', () => {
  const { mac } = config(inputs)
  assert.equal(mac.entitlementsInherit, mac.entitlements)
  const plist = fs.readFileSync(join(__dirname, '..', mac.entitlements), 'utf8')
  assert.match(plist, /<key>com\.apple\.security\.cs\.disable-library-validation<\/key>\s*<true\/>/)
  assert(!plist.includes('get-task-allow'))
})

test('CSC_KEYCHAIN selects an imported keychain and overrides CSC_LINK', (t) => {
  const { root } = fixture(t)
  const keychain = join(root, 'signing.keychain-db')
  fs.writeFileSync(keychain, 'synthetic')
  const base = {
    ROAN_MAC_SIGN: '1',
    ROAN_MAC_NOTARIZE: '1',
    CI: 'true',
    CSC_NAME: 'A'.repeat(40),
    ...apiEnv(root)
  }
  for (const extra of [{}, { CSC_LINK: 'x', CSC_KEY_PASSWORD: 'x' }]) {
    let after
    const { mac, dmg, forceCodeSigning } = config(
      { ...base, ...extra, CSC_KEYCHAIN: keychain },
      'darwin',
      (seen) => {
        after = seen
      }
    )
    assert(forceCodeSigning && mac.notarize && dmg.sign)
    assert.equal(mac.identity, undefined)
    assert.equal(after.CSC_KEYCHAIN, keychain)
    assert.equal(after.CSC_NAME, base.CSC_NAME)
    assert(!('CSC_LINK' in after) && !('CSC_KEY_PASSWORD' in after))
  }
  for (const bad of ['signing.keychain-db', join(root, 'absent.keychain-db')]) {
    assert.throws(() => config({ ...base, CSC_KEYCHAIN: bad }), /CSC_KEYCHAIN must be/)
  }
})

function signingFixture(t, broken = []) {
  const root = fs.mkdtempSync(join(tmpdir(), 'roan-sign-'))
  t.after(() => fs.rmSync(root, { recursive: true, force: true }))
  const app = join(root, 'ROAN IDE.app')
  const helper = join(app, 'Contents/MacOS/roan-provider-exec')
  const main = join(app, 'Contents/MacOS/ROAN IDE')
  const addons = ['a.node', 'spawn-helper'].map((f) => join(app, 'Contents/Resources', f))
  for (const file of [helper, main, ...addons]) {
    fs.mkdirSync(join(file, '..'), { recursive: true })
    fs.writeFileSync(file, Buffer.from('cffaedfe', 'hex'))
  }
  fs.writeFileSync(join(app, 'Contents/Resources/script.sh'), '#!/bin/sh\n')
  const done = new Set()
  const steps = []
  const logs = []
  const exec = (tool, ...args) => {
    const path = args.at(-1)
    if (tool === 'file') {
      return 'Mach-O 64-bit executable'
    }
    if (tool === 'lipo') {
      return 'x86_64'
    }
    assert.equal(tool, 'codesign')
    if (args.includes('--sign')) {
      steps.push(args)
      done.add(path)
      return ''
    }
    if (!done.has(path)) {
      throw new Error('code object is not signed at all')
    }
    return `CodeDirectory v=20500 flags=0x10000(runtime)\n${signed}`
  }
  const ignore = (path) =>
    config(inputs).mac.signIgnore.some((pattern) => new RegExp(pattern).test(path))
  const signer = createMacSigner({
    exec,
    env: {},
    log: (line) => logs.push(line),
    tools: async () => ({
      retry: (task) => task(),
      // Same order as osx-sign 1.3.3: siblings by name, the app last. Signing the main program seals the bundle.
      signApp: async (options) => {
        for (const path of [main, helper, ...addons, app]) {
          if (options.ignore(path)) {
            continue
          }
          if (path === main || path === app) {
            assert(done.has(helper), 'helper is not signed at all')
          }
          steps.push(path)
          if (!broken.includes(path.split('/').at(-1))) {
            done.add(path)
          }
          if (path === app) {
            done.add(main)
          }
        }
      }
    })
  })
  const options = {
    app,
    identity: 'HASH',
    keychain: '/k',
    ignore,
    optionsForFile: () => ({ entitlements: 'e.plist', timestamp: 'http://ts' })
  }
  const context = {
    electronPlatformName: 'darwin',
    appOutDir: root,
    packager: { appInfo: { productFilename: 'ROAN IDE' } }
  }
  return { app, helper, addons, steps, logs, signer, options, context }
}

test('helper is signed and verified first, never again, and the main program only with the app', async (t) => {
  const { app, helper, addons, steps, logs, signer, options, context } = signingFixture(t)
  assert.throws(() => signer.afterSign(context), /No Developer ID Application identity/)
  await signer.sign(options)
  assert.deepEqual(steps, [
    [
      '--force',
      '--sign',
      'HASH',
      '--keychain',
      '/k',
      '--timestamp=http://ts',
      '--options',
      'runtime',
      '--entitlements',
      'e.plist',
      helper
    ],
    ...addons,
    app
  ])
  assert(logs.includes('[mac-sign] before Contents/MacOS/roan-provider-exec [x86_64] unsigned'))
  assert(
    logs.includes(
      '[mac-sign] after Contents/MacOS/roan-provider-exec [x86_64] Developer ID Application (runtime) timestamp'
    )
  )
  signer.afterSign(context)
})

test('sign the speech runtime and Koffi before sealing the app, exactly once', async (t) => {
  const { app, addons, steps, signer, options, context } = signingFixture(t)
  const speech = [
    '@transcribe-cpp/darwin-x64-cpu/libtranscribe.dylib',
    '@transcribe-cpp/darwin-x64-cpu/libggml.dylib',
    '@koromix/koffi-darwin-x64/darwin_x64/koffi.node'
  ].map((file) => join(app, 'Contents/Resources/node_modules', file))
  for (const file of speech) {
    fs.mkdirSync(join(file, '..'), { recursive: true })
    fs.writeFileSync(file, Buffer.from('cffaedfe', 'hex'))
    addons.push(file)
  }
  await signer.sign(options)
  assert.deepEqual(
    steps
      .slice(1, 4)
      .map((args) => args.at(-1))
      .sort(),
    speech.sort()
  )
  assert.deepEqual(steps.slice(4), [...addons.slice(0, 2), app])
  signer.afterSign(context)
})

test('every unsigned Mach-O file is listed before notarization', async (t) => {
  const { signer, options, context } = signingFixture(t, ['a.node', 'spawn-helper'])
  await assert.rejects(signer.sign(options), ({ message }) => {
    assert.match(message, /^2 signing problem/)
    assert.match(message, /signature: Contents\/Resources\/a\.node/)
    assert.match(message, /signature: Contents\/Resources\/spawn-helper/)
    return !message.includes('MacOS/')
  })
  assert.throws(() => signer.afterSign(context), /No Developer ID/)
})

test('release signs through the checked hook; the main program is skipped in dev too', () => {
  const release = config(inputs)
  const dev = config({ ROAN_MAC_DEV: '1' })
  assert.equal(typeof release.mac.sign, 'function')
  assert.equal(dev.mac.sign, undefined)
  for (const { mac } of [release, dev]) {
    const [pattern] = mac.signIgnore
    assert.match('/d/ROAN IDE.app/Contents/MacOS/ROAN IDE', new RegExp(pattern))
    assert.doesNotMatch('/d/ROAN IDE.app', new RegExp(pattern))
    assert.doesNotMatch(
      '/d/ROAN IDE.app/Contents/Frameworks/ROAN IDE Helper.app/Contents/MacOS/ROAN IDE Helper',
      new RegExp(pattern)
    )
  }
})
