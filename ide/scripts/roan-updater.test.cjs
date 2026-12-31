// Offline fixtures. Run with node --test scripts/roan-updater.test.cjs from ide/.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { runInNewContext } = require('node:vm')
const { transformSync } = require('esbuild')

// Run the real updater logic with no Electron, native commands, user data or network.
function load(path, imports = {}, process = {}) {
  const module = { exports: {} }
  const source = readFileSync(join(__dirname, '../src', path + '.ts'), 'utf8')
  const { code } = transformSync(source, { loader: 'ts', format: 'cjs' })
  runInNewContext(code, {
    module, process, URL, AbortSignal,
    require(id) {
      if (!(id in imports)) throw new Error('Unexpected dependency: ' + id)
      return imports[id]
    }
  })
  return module.exports
}

const shared = load('shared/updater/roan-update', {}, { env: { ROAN_UPDATE_FEED_URL: 'https://downloads.example.com/ide/latest/' } })
const { needsManualMacUpdate } = load('main/updater/mac-install/roan-mac-eligibility', {
  'node:child_process': { execFile: () => assert.fail('No system calls') },
  'node:util': require('node:util')
})
const exe = '/Applications/ROAN IDE.app/Contents/MacOS/ROAN IDE'
const identity = 'Authority=Developer ID Application: Fixture\nTeamIdentifier=EXAMPLE123'
const assessment = 'source=Notarized Developer ID'
const probe = (info, result) => async tool => tool.endsWith('codesign') ? info : result

test('ad hoc, missing, unconfirmed and translocated copies must use manual installation', async () => {
  for (const info of ['Signature=adhoc', '', 'TeamIdentifier=not set', identity + '\nSignature=adhoc']) {
    assert.equal(await needsManualMacUpdate('darwin', exe, probe(info, assessment)), true)
  }
  assert.equal(await needsManualMacUpdate('darwin', exe, probe(identity, 'rejected')), true)
  assert.equal(await needsManualMacUpdate('darwin', exe, async () => { throw Error() }), true)
  for (const root of ['/Volumes/Installer', '/tmp/AppTranslocation/test']) {
    assert.equal(await needsManualMacUpdate('darwin', root + exe, probe(identity, assessment)), true)
  }
})

test('notarized Mac and Windows retain the automatic path', async () => {
  assert.equal(await needsManualMacUpdate('darwin', exe, probe(identity, assessment)), false)
  assert.equal(await needsManualMacUpdate('win32', 'ROAN IDE.exe', probe('', '')), false)
})

const version = '0.1.6'
const base = 'https://downloads.example.com/ide/'
const file = suffix => ({
  url: 'ROAN-IDE-0.1.6-' + suffix, size: 42, sha512: Buffer.alloc(64).toString('base64')
})
const files = ['mac-arm64.zip', 'mac-x64.dmg', 'mac-arm64.dmg', 'win-x64.exe'].map(file)

function fixture(platform = 'darwin', arch = 'arm64', translated = false) {
  const opened = []
  const state = { version, files, current: '0.1.5', length: '42', status: { state: 'idle' } }
  const { openOfficialInstaller } = load('main/updater/roan-manual-download', {
    electron: {
      app: { getVersion: () => state.current, runningUnderARM64Translation: translated },
      shell: { openExternal: async url => opened.push(url) },
      net: { fetch: async (url, options) => {
        assert.equal(options.redirect, 'error')
        assert.equal(options.credentials, 'omit')
        if (options.method === 'HEAD') {
          return { status: 200, headers: new Headers({ 'content-length': state.length }) }
        }
        assert.equal(url, base + (platform === 'darwin' ? 'latest/latest-mac.yml' : 'latest/latest.yml'))
        return { status: 200, headers: new Headers(), text: async () => JSON.stringify(state) }
      } }
    },
    yaml: { parse: JSON.parse },
    '../../shared/app-lifecycle/identity/app-version': load('shared/app-lifecycle/identity/app-version'),
    '../../shared/updater/roan-update': shared,
    '../../shared/updater/updater-windows-signature-check': load('shared/updater/updater-windows-signature-check'),
    './updater-service-slot': { getLoadedUpdateStatus: () => state.status }
  }, { platform, arch })
  return { state, opened, openOfficialInstaller }
}

test('choose only the exact newer official installer, including Intel and Rosetta', async () => {
  for (const [platform, arch, translated, suffix] of [
    ['darwin', 'arm64', false, 'mac-arm64.dmg'], ['darwin', 'x64', true, 'mac-arm64.dmg'],
    ['darwin', 'x64', false, 'mac-x64.dmg'], ['win32', 'x64', false, 'win-x64.exe']
  ]) {
    const { opened, openOfficialInstaller } = fixture(platform, arch, translated)
    assert.equal(await openOfficialInstaller(version), true)
    assert.deepEqual(opened, [base + '0.1.6/ROAN-IDE-0.1.6-' + suffix])
  }
})

test('reject stale versions, wrong assets, invalid metadata and mismatched size, then allow retry', async () => {
  const { state, opened, openOfficialInstaller } = fixture()
  const dmg = files[2]
  for (const bad of [
    [], [files[0], files[1]], [dmg, dmg], [{ ...dmg, size: -1 }], [{ ...dmg, sha512: '' }],
    ...['../', 'https://example.invalid/', 'file:///'].map(prefix => [{ ...dmg, url: prefix + dmg.url }])
  ]) {
    state.files = bad
    assert.equal(await openOfficialInstaller(), false)
  }
  state.files = files
  assert.equal(await openOfficialInstaller('0.1.7'), false)
  for (const current of ['0.1.6', '0.1.10']) {
    state.current = current
    assert.equal(await openOfficialInstaller(), false)
  }
  state.current = '0.1.5'
  state.length = '41'
  assert.equal(await openOfficialInstaller(), false)
  assert.deepEqual(opened, [])
  state.length = '42'
  assert.equal(await openOfficialInstaller(), true)
  assert.equal(opened.length, 1)
})

test('wrong Windows publisher never offers the rejected installer', async () => {
  const { state, opened, openOfficialInstaller } = fixture('win32', 'x64')
  state.status = { state: 'error', message: 'not signed by the application owner' }
  await openOfficialInstaller()
  assert.deepEqual(opened, ['https://github.com/rogerwu188/roan-ide/releases'])
})

test('manual offers block mandatory, automatic and direct ZIP download attempts', () => {
  const { UpdaterDownloadInstall } = load('main/updater/lifecycle/updater-download-install', {
    electron: { app: { isPackaged: true } },
    '../mac-install/updater-mac-install': { isMacInstallRequested: () => false },
    '../updater-lifecycle-diagnostics': {},
    '../linux-package/linux-update-package-type': {},
    '../../../shared/updater/updater-failure-copy': {},
    './updater-state': {},
    './updater-install-admission': { UpdaterInstallAdmission: class {} },
    '../mac-install/shipit-leftover-recovery': {}
  })
  for (const required of [true, false]) {
    const updater = Object.assign(new UpdaterDownloadInstall(), {
      availableVersion: version, macInstallerStagingVersion: null,
      autoUpdater: { autoInstallOnAppQuit: true },
      holdUpdateForTeamPolicy: () => false, isRequiredTeamUpdate: () => required,
      requiredUpdateStatusFields: () => ({ requiredByTeam: true }),
      clearAvailableUpdateContext() { this.availableVersion = null },
      sendStatus(status) { this.currentStatus = status }
    })
    updater.publishUpdateOffer({ state: 'available', version, manualMacUpdate: true },
      { eligible: true, backgroundCheck: true })
    updater.downloadUpdate()
    assert.equal(updater.autoUpdater.autoInstallOnAppQuit, false)
    assert.equal(updater.availableVersion, null)
    assert.equal(updater.currentStatus.manualMacUpdate, true)
    assert.equal(updater.currentStatus.automaticDownload, undefined)
  }
})

test('100% is still progress, and an unchecked Mac offer cannot prompt an automatic download', () => {
  const { getUpdateStatusRowModel } = load('renderer/src/components/settings/updates/update-status-row-model', {
    '../../../../../shared/updater/update-delay': load('shared/updater/update-delay')
  })
  const action = status => getUpdateStatusRowModel({ version, ...status }, {}).action.kind
  assert.equal(action({ state: 'available', manualMacUpdate: true }), 'check')
  assert.equal(action({ state: 'available' }), 'download')
  assert.equal(action({ state: 'downloading', percent: 100 }), 'progress')
  assert.equal(action({ state: 'downloaded' }), 'restart')
  assert.equal(action({ state: 'not-available', checkFailed: true }), 'check')
})

test('no native diagnostics, local paths or URLs in recovery guidance', () => {
  for (const text of ['code signature', 'ENOSPC', 'HTTP 404', 'unexpected']) {
    assert.doesNotMatch(shared.roanUpdateFailureHint(text + ' /Users/fixture https://example.invalid/', (_key, fallback) => fallback),
      /fixture|https|Users|unexpected|signature|ENOSPC|404/)
  }
})
