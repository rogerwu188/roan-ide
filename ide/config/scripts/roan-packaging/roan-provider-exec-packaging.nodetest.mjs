// node --test config/scripts/roan-packaging/roan-provider-exec-packaging.nodetest.mjs
// 真实打包配置读取安装后的依赖，程序与签名样本只用临时目录里的合成文件。
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import {
  chmodSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync
} from 'node:fs'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { afterEach, beforeEach, describe, it } from 'node:test'
import { crc32, deflateRawSync } from 'node:zlib'

const require = createRequire(import.meta.url)
const CONFIG = resolve(import.meta.dirname, '../..')
const packaging = require(join(CONFIG, 'roan-provider-exec-packaging.cjs'))
const { withRoanProviderExec, verifyZipHelper, HELPER } = packaging

const ARCH = { x64: 1, arm64: 3, universal: 4 }

function macho(arch, { fat = false, filetype = 2, tag = '' } = {}) {
  const buffer = Buffer.alloc(64 + tag.length)
  if (fat) {
    buffer.writeUInt32BE(0xcafebabe, 0)
    return buffer
  }
  buffer.writeUInt32LE(0xfeedfacf, 0)
  buffer.writeUInt32LE({ x64: 0x01000007, arm64: 0x0100000c }[arch], 4)
  buffer.writeUInt32LE(filetype, 12)
  buffer.write(tag, 64)
  return buffer
}

const sha = (buffer) => createHash('sha256').update(buffer).digest('hex')

/** 最小 ZIP 写入器：Unix madeBy、可选 deflate。 */
function writeZip(path, entries) {
  const locals = []
  const centrals = []
  let offset = 0
  for (const { name, data, mode, deflate = true, unix = true, p7zip = false } of entries) {
    const body = deflate ? deflateRawSync(data) : data
    const nameBytes = Buffer.from(name)
    const local = Buffer.alloc(30)
    local.writeUInt32LE(0x04034b50, 0)
    local.writeUInt16LE(20, 4)
    local.writeUInt16LE(deflate ? 8 : 0, 8)
    local.writeUInt32LE(crc32(data), 14)
    local.writeUInt32LE(body.length, 18)
    local.writeUInt32LE(data.length, 22)
    local.writeUInt16LE(nameBytes.length, 26)
    const central = Buffer.alloc(46)
    central.writeUInt32LE(0x02014b50, 0)
    central.writeUInt16LE(((unix && !p7zip) ? 3 : 0) << 8 | 20, 4)
    central.writeUInt16LE(20, 6)
    central.writeUInt16LE(deflate ? 8 : 0, 10)
    central.writeUInt32LE(crc32(data), 16)
    central.writeUInt32LE(body.length, 20)
    central.writeUInt32LE(data.length, 24)
    central.writeUInt16LE(nameBytes.length, 28)
    central.writeUInt32LE(unix ? (((mode << 16) | (p7zip ? 0x8000 : 0)) >>> 0) : 0, 38)
    central.writeUInt32LE(offset, 42)
    locals.push(local, nameBytes, body)
    centrals.push(central, nameBytes)
    offset += 30 + nameBytes.length + body.length
  }
  const cd = Buffer.concat(centrals)
  const eocd = Buffer.alloc(22)
  eocd.writeUInt32LE(0x06054b50, 0)
  eocd.writeUInt16LE(entries.length, 8)
  eocd.writeUInt16LE(entries.length, 10)
  eocd.writeUInt32LE(cd.length, 12)
  eocd.writeUInt32LE(offset, 16)
  writeFileSync(path, Buffer.concat([...locals, cd, eocd]))
}

describe('roan-provider-exec packaging', () => {
  let dir
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'roan-provider-exec-test-'))
  })
  afterEach(() => rmSync(dir, { recursive: true, force: true }))

  function fakeBuild(arch, buffer = macho(arch)) {
    const out = join(dir, 'root', 'native', 'provider-exec', '.build', `darwin-${arch}`)
    mkdirSync(out, { recursive: true })
    writeFileSync(join(out, HELPER), buffer, { mode: 0o755 })
    return buffer
  }

  function packedApp(arch, buffer, { link = false, mode = 0o755 } = {}) {
    const appOutDir = join(dir, `mac-${arch}`)
    const macos = join(appOutDir, 'ROAN IDE.app', 'Contents', 'MacOS')
    mkdirSync(macos, { recursive: true })
    mkdirSync(join(appOutDir, 'ROAN IDE.app', 'Contents', 'Resources'), { recursive: true })
    writeFileSync(join(macos, 'ROAN IDE'), 'main')
    if (buffer) {
      if (link) {
        writeFileSync(join(dir, 'elsewhere'), buffer, { mode: 0o755 })
        symlinkSync(join(dir, 'elsewhere'), join(macos, HELPER))
      } else {
        writeFileSync(join(macos, HELPER), buffer)
        chmodSync(join(macos, HELPER), mode)
      }
    }
    return {
      appOutDir,
      arch: ARCH[arch],
      electronPlatformName: 'darwin',
      packager: { appInfo: { productFilename: 'ROAN IDE' } }
    }
  }

  function wrapped(config = { mac: {}, win: { target: 'nsis' } }, extra = {}) {
    const ensured = []
    const result = withRoanProviderExec(config, {
      root: join(dir, 'root'),
      hostPlatform: 'linux',
      ensureBundledProviderExec: (platform, archEnum) => ensured.push([platform, archEnum]),
      ...extra
    })
    return { config: result, ensured }
  }

  it('the real ROAN config ships the helper into Contents/MacOS and preserves Windows resources and update settings', () => {
    const { config: load, inputs } = require('../../../scripts/roan-config-fixture.cjs')
    assert.throws(() => load({}, 'darwin'), /Require ROAN_MAC_SIGN=1 and ROAN_MAC_NOTARIZE=1/)
    const config = load(inputs, 'darwin')
    assert.equal(config.forceCodeSigning, true)
    assert.equal(config.mac.notarize, true)
    const dev = load({ ROAN_MAC_DEV: '1' }, 'darwin')
    assert.equal(dev.forceCodeSigning, false)
    assert.equal(dev.mac.notarize, false)
    assert.equal(dev.mac.identity, '-')
    const windows = load({}, 'win32')
    assert.equal(windows.forceCodeSigning, false)
    // Clone data across VM realms for strict prototype comparisons. Keep hooks callable.
    assert.deepEqual(
      structuredClone(config.mac.extraFiles.filter((item) => item.to === `MacOS/${HELPER}`)),
      [{ from: `native/provider-exec/.build/darwin-\${arch}/${HELPER}`, to: `MacOS/${HELPER}` }]
    )
    for (const hook of ['beforePack', 'afterPack', 'afterSign', 'artifactBuildCompleted']) {
      assert.equal(typeof config[hook], 'function', hook)
    }
    const upstream = require(join(CONFIG, 'electron-builder.config.cjs'))
    for (const { win } of [windows, config]) {
      assert.equal(win.icon, 'resources/build/icon.ico')
      assert.equal(win.executableName, 'ROAN IDE')
      assert.deepEqual(structuredClone(win.target), [{ target: 'nsis', arch: ['x64'] }])
      assert.deepEqual(win.extraResources, upstream.win.extraResources)
      assert.equal(win.signtoolOptions.sign, upstream.win.signtoolOptions.sign)
    }
    assert.deepEqual(structuredClone(load({ CSC_LINK: 'release.pfx' }, 'win32').win.signtoolOptions), {})
    assert.equal(config.publish[0].provider, 'generic')
    assert.deepEqual(structuredClone(config.mac.target), [
      { target: 'dmg', arch: ['x64', 'arm64'] },
      { target: 'zip', arch: ['x64', 'arm64'] }
    ])
  })

  it('checks build bytes before the upstream signer changes them and never compiles twice', async () => {
    const built = macho('arm64', { tag: 'original' })
    const signed = macho('arm64', { tag: 'signed' })
    const context = packedApp('arm64', built)
    const file = join(context.appOutDir, 'ROAN IDE.app', 'Contents', 'MacOS', HELPER)
    const { config, ensured } = wrapped({
      beforePack: () => fakeBuild('arm64', built),
      afterPack: () => writeFileSync(file, signed)
    }, { upstreamBuildsProviderExec: true })
    await config.beforePack(context)
    assert.deepEqual(ensured, [])
    await config.afterPack(context)
    assert.deepEqual(readFileSync(file), signed)
    await config.afterSign(context)
    const zip = join(dir, 'ROAN-IDE-1.0.0-mac-arm64.zip')
    writeZip(zip, [{ name: 'ROAN IDE.app/Contents/MacOS/' + HELPER, data: signed, mode: 0o100755 }])
    await config.artifactBuildCompleted({ ...context, file: zip })
  })

  it('builds per arch before packing, rejects universal, and never touches Windows', async () => {
    const { config, ensured } = wrapped()
    fakeBuild('arm64')
    fakeBuild('x64')
    await config.beforePack({ electronPlatformName: 'darwin', arch: ARCH.arm64 })
    await config.beforePack({ electronPlatformName: 'darwin', arch: ARCH.x64 })
    await config.beforePack({ electronPlatformName: 'win32', arch: ARCH.x64 })
    assert.deepEqual(ensured, [['darwin', ARCH.arm64], ['darwin', ARCH.x64]])
    await assert.rejects(
      config.beforePack({ electronPlatformName: 'darwin', arch: ARCH.universal }),
      /unsupported architecture/
    )
  })

  it('blocks a build output of the wrong architecture or a fat binary', async () => {
    const { config } = wrapped()
    fakeBuild('arm64', macho('x64'))
    await assert.rejects(config.beforePack({ electronPlatformName: 'darwin', arch: ARCH.arm64 }), /expected arm64/)
    fakeBuild('arm64', macho('arm64', { fat: true }))
    await assert.rejects(config.beforePack({ electronPlatformName: 'darwin', arch: ARCH.arm64 }), /fat\/universal/)
    fakeBuild('arm64', macho('arm64', { filetype: 6 }))
    await assert.rejects(config.beforePack({ electronPlatformName: 'darwin', arch: ARCH.arm64 }), /not an executable/)
  })

  it('afterPack blocks the 0.1.4 layout, symlinks, wrong arch and copies that differ from the build', async () => {
    const { config } = wrapped()
    const built = fakeBuild('arm64', macho('arm64', { tag: 'built' }))
    await config.beforePack({ electronPlatformName: 'darwin', arch: ARCH.arm64 })
    await assert.rejects(config.afterPack(packedApp('arm64', null)), /missing its provider exec helper/)
    rmSync(join(dir, 'mac-arm64'), { recursive: true })
    await assert.rejects(config.afterPack(packedApp('arm64', built, { link: true })), /provider exec helper/)
    rmSync(join(dir, 'mac-arm64'), { recursive: true })
    await assert.rejects(config.afterPack(packedApp('arm64', macho('x64'))), /expected arm64/)
    rmSync(join(dir, 'mac-arm64'), { recursive: true })
    await assert.rejects(
      config.afterPack(packedApp('arm64', macho('arm64', { tag: 'other' }))),
      /differs from the arm64 build output/
    )
    rmSync(join(dir, 'mac-arm64'), { recursive: true })
    const context = packedApp('arm64', built, { mode: 0o644 })
    await config.afterPack(context)
    const helper = join(context.appOutDir, 'ROAN IDE.app', 'Contents', 'MacOS', HELPER)
    assert.equal((await import('node:fs')).statSync(helper).mode & 0o777, 0o755)
  })

  it('composes hooks the config already had, including module-path hooks, before its own checks', async () => {
    const calls = []
    writeFileSync(join(dir, 'after-sign.cjs'), `module.exports = () => { globalThis.__roanCalls.push('afterSign') }`)
    globalThis.__roanCalls = calls
    const { config } = wrapped(
      {
        mac: { extraFiles: [{ from: 'a', to: 'MacOS/a' }] },
        beforePack: () => calls.push('beforePack'),
        afterSign: join(dir, 'after-sign.cjs')
      },
      { root: dir }
    )
    assert.deepEqual(config.mac.extraFiles.map((item) => item.to), ['MacOS/a', `MacOS/${HELPER}`])
    assert.deepEqual(withRoanProviderExec(config).mac.extraFiles.length, 2)
    await config.beforePack({ electronPlatformName: 'win32', arch: ARCH.x64 })
    await config.afterSign({ electronPlatformName: 'win32', arch: ARCH.x64 })
    assert.deepEqual(calls, ['beforePack', 'afterSign'])
  })

  it('afterSign on macOS requires the helper to match the app signature, but leaves unsigned apps to offline signing', async () => {
    const signatures = {}
    const run = (command, args) => {
      const path = args.at(-1)
      const info = signatures[path.endsWith('.app') ? 'app' : path.endsWith(HELPER) ? 'helper' : 'main']
      if (args[0] === '--verify') return { status: info ? 0 : 1, stdout: '', stderr: info ? '' : 'not signed' }
      return info ? { status: 0, stdout: '', stderr: info } : { status: 1, stdout: '', stderr: 'code object is not signed at all' }
    }
    const { config } = wrapped(undefined, { hostPlatform: 'darwin', run })
    const context = packedApp('x64', macho('x64'))
    await config.afterSign(context)
    const team = 'CodeDirectory v=20500 flags=0x10000(runtime) hashes=1\nSignature size=9000\nTeamIdentifier=SYNTH12345\n'
    const adhoc = 'CodeDirectory v=20400 flags=0x2(adhoc) hashes=1\nSignature=adhoc\nTeamIdentifier=not set\n'
    signatures.main = team
    signatures.app = team
    await assert.rejects(config.afterSign(context), /codesign --verify failed/)
    signatures.helper = adhoc
    await assert.rejects(config.afterSign(context), /does not match the app/)
    signatures.helper = team.replace('0x10000(runtime)', '0x0(none)')
    await assert.rejects(config.afterSign(context), /hardened runtime/)
    signatures.helper = team
    await config.afterSign(context)
    signatures.main = signatures.app = signatures.helper = adhoc
    await config.afterSign(context)
  })

  it('update zip must carry one regular executable helper of the right arch, identical to the signed app', async () => {
    const helper = macho('arm64', { tag: 'signed' })
    const { config } = wrapped()
    const context = packedApp('arm64', helper)
    await config.afterSign(context)
    const zip = join(dir, 'ROAN-IDE-0.1.5-mac-arm64.zip')
    const base = 'ROAN IDE.app/Contents/MacOS/'
    const good = [
      { name: `${base}ROAN IDE`, data: Buffer.from('main'), mode: 0o100755 },
      { name: `${base}${HELPER}`, data: helper, mode: 0o100755 }
    ]
    writeZip(zip, good)
    await config.artifactBuildCompleted({ file: zip, arch: ARCH.arm64 })
    writeZip(zip, good.map((e, i) => (i === 1 ? { ...e, deflate: false } : e)))
    await config.artifactBuildCompleted({ file: zip, arch: ARCH.arm64 })
    writeZip(zip, good.map((e) => ({ ...e, p7zip: true })))
    await config.artifactBuildCompleted({ file: zip, arch: ARCH.arm64 })
    const cases = [
      [[good[0]], /found 0/],
      [[good[0], { ...good[1], mode: 0o100644 }], /not executable in the zip/],
      [[good[0], { ...good[1], mode: 0o120755 }], /not a regular file/],
      [[good[0], { ...good[1], unix: false }], /no unix mode/],
      [[good[0], { ...good[1], data: macho('x64') }], /expected arm64/],
      [[good[0], { ...good[1], data: macho('arm64', { tag: 'stale' }) }], /differs from the signed app/],
      [[good[0], good[1], { ...good[1], name: `Nested/${good[1].name}` }], /found 2/]
    ]
    for (const [entries, error] of cases) {
      writeZip(zip, entries)
      await assert.rejects(config.artifactBuildCompleted({ file: zip, arch: ARCH.arm64 }), error)
    }
  })

  it('ignores non-mac artifacts and blockmaps', async () => {
    const { config } = wrapped()
    await config.artifactBuildCompleted({ file: join(dir, 'ROAN-IDE-0.1.5-win-x64.exe'), arch: ARCH.x64 })
    await config.artifactBuildCompleted({ file: join(dir, 'ROAN-IDE-0.1.5-mac-x64.zip.blockmap'), arch: ARCH.x64 })
  })

  it('reads the helper bytes back out of the zip exactly', () => {
    const helper = macho('x64', { tag: 'x'.repeat(5000) })
    const zip = join(dir, 'ROAN-IDE-0.1.5-mac-x64.zip')
    writeZip(zip, [{ name: `ROAN IDE.app/Contents/MacOS/${HELPER}`, data: helper, mode: 0o100755 }])
    assert.equal(verifyZipHelper(zip, { arch: 'x64' }).sha256, sha(helper))
    assert.ok(readFileSync(zip).length < helper.length)
  })
})
