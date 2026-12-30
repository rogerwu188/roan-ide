// electron-builder mac.sign hook. Everything here runs before the app is submitted for notarization.
const { createRequire } = require('node:module')
const { join, relative, resolve } = require('node:path')
const { checkMachO, expectedTeam, machOFiles, isSpeechBinary, provider, run } = require('./roan-mac.cjs')

// The osx-sign and retry that electron-builder itself uses, not the newer osx-sign in package.json.
async function builderTools() {
  const builder = createRequire(require.resolve('electron-builder'))
  const lib = createRequire(builder.resolve('app-builder-lib'))
  const { signMacApp } = await import('../config/scripts/desktop-distribution/macos/sign-mac-app.mjs')
  const tools = { sign: lib('@electron/osx-sign').signAsync, retry: lib('builder-util').retry }
  return { retry: tools.retry, signApp: options => signMacApp(options, tools) }
}

function summary(path, exec) {
  let info
  try {
    info = exec('codesign', '-dv', '--verbose=4', path)
  } catch {
    return 'unsigned'
  }
  const signer = info.match(/^Authority=([^:\n]+)/m)?.[1] || (/adhoc/.test(info) ? 'ad-hoc' : 'unknown signer')
  const flags = info.match(/^CodeDirectory .*flags=0x[\da-f]+(\([^)]*\))/im)?.[1] || '(no flags)'
  const time = /^Timestamp=(?!none|unavailable)\S/im.test(info) ? 'timestamp' : 'no timestamp'
  return `${signer} ${flags} ${time}`
}

function report(stage, app, exec, log) {
  for (const { path, slices } of machOFiles(app, exec)) {
    log(`[mac-sign] ${stage} ${relative(app, path)} [${slices.join(' ')}] ${summary(path, exec)}`)
  }
}

function signHelper(options, helper, exec) {
  const { entitlements, timestamp } = options.optionsForFile(helper)
  exec('codesign', '--force', '--sign', options.identity,
    ...(options.keychain ? ['--keychain', options.keychain] : []),
    timestamp ? `--timestamp=${timestamp}` : '--timestamp',
    '--options', 'runtime', '--entitlements', entitlements, helper)
  exec('codesign', '--verify', '--strict', helper)
}

function createMacSigner({ exec = run, tools = builderTools, log = console.log, env = process.env } = {}) {
  const signed = new Set()
  return {
    async sign(options) {
      const app = resolve(options.app)
      const helpers = new Set([join(app, provider)])
      const { retry, signApp } = await tools()
      report('before', app, exec, log)
      try {
        // Include every native library in the speech packages, even extensionless helpers.
        for (const { path } of machOFiles(app, exec)) {
          if (isSpeechBinary(app, path)) {
            helpers.add(path)
          }
        }
        for (const helper of helpers) {
          await retry(async () => signHelper(options, helper, exec), { retries: 3, interval: 5000, backoff: 5000 })
        }
        await signApp({ ...options, ignore: path => helpers.has(path) || Boolean(options.ignore?.(path)) })
      } finally {
        report('after', app, exec, log)
      }
      checkMachO(app, expectedTeam(app, env.APPLE_TEAM_ID, exec), exec)
      log(`[mac-sign] all Mach-O files passed: ${app}`)
      signed.add(app)
    },
    // With a custom sign hook, electron-builder silently skips signing when it finds no identity.
    afterSign({ electronPlatformName, appOutDir, packager }) {
      if (electronPlatformName !== 'darwin') return
      const app = resolve(appOutDir, `${packager.appInfo.productFilename}.app`)
      if (!signed.has(app)) throw new Error(`No Developer ID Application identity signed ${app}`)
    }
  }
}

module.exports = { createMacSigner }
