// Run from ide/. No signing or modification of unpacked apps here.
const fs = require('node:fs')
const { isAbsolute, join, relative, resolve } = require('node:path')
const { tmpdir } = require('node:os')
const { spawnSync } = require('node:child_process')
const { gunzipSync } = require('node:zlib')
const { createHash } = require('node:crypto')
const { createRequire } = require('node:module')
const assert = require('node:assert/strict')
const { verifyRoanSpeech } = require('../config/packaged-transcribe-cpp.cjs')

const arches = { arm64: 'arm64', x64: 'x86_64' }
const provider = 'Contents/MacOS/roan-provider-exec'

function run(tool, ...args) {
  const result = spawnSync(tool, args, { encoding: 'utf8', env: { ...process.env, LC_ALL: 'C' } })
  if (result.status !== 0) {
    // Arguments may hold credentials, so notarytool diagnostics stay hidden.
    const detail = args[0] === 'notarytool' ? '' : (result.stderr || result.error?.message || '').trim()
    throw Object.assign(new Error(`${tool} ${args[0]} failed${detail && ': ' + detail}`), { stdout: result.stdout })
  }
  return ['codesign', 'spctl'].includes(tool) ? result.stderr : result.stdout
}

function regular(path) {
  const stat = fs.lstatSync(path)
  assert(stat.isFile() && stat.size > 0, `Empty or non-regular file: ${path}`)
  return stat
}

const present = (env, key) => Boolean((env[key] || '').trim())
const missing = (env, keys) => keys.filter(key => !present(env, key))
const API_KEYS = ['APPLE_API_KEY', 'APPLE_API_KEY_ID', 'APPLE_API_ISSUER']
const APPLE_ID_KEYS = ['APPLE_ID', 'APPLE_APP_SPECIFIC_PASSWORD', 'APPLE_TEAM_ID']

// Errors name variables only; a value may be a secret pasted into the wrong variable.
function notaryCredentials(env) {
  const api = missing(env, API_KEYS)
  if (!api.length) {
    const key = env.APPLE_API_KEY
    if (!isAbsolute(key) || !fs.statSync(key, { throwIfNoEntry: false })?.isFile()) {
      throw new Error('APPLE_API_KEY must be the absolute path of an existing .p8 file')
    }
    return { apiKey: true,
      args: ['--key', key, '--key-id', env.APPLE_API_KEY_ID, '--issuer', env.APPLE_API_ISSUER] }
  }
  const appleId = missing(env, APPLE_ID_KEYS)
  if (!appleId.length) {
    return { apiKey: false, args: ['--apple-id', env.APPLE_ID, '--team-id', env.APPLE_TEAM_ID,
      '--password', env.APPLE_APP_SPECIFIC_PASSWORD] }
  }
  throw new Error('Incomplete notarization credentials. ' +
    `API key: missing ${api.join(', ')}. Or Apple ID: missing ${appleId.join(', ')}`)
}

function signature(path, exec, arch) {
  const info = exec('codesign', '-dv', '--verbose=4', ...(arch ? ['--architecture', arch] : []), path)
  const leaf = info.match(/^Authority=(.+)$/m)
  const team = info.match(/^TeamIdentifier=(.+)$/m)
  return { info, team: leaf?.[1].startsWith('Developer ID Application: ') ? team?.[1].trim() : undefined }
}

function checkCode(path, team, exec, slices = []) {
  try {
    exec('codesign', '--verify', '--strict', '--all-architectures', path)
  } catch (error) {
    throw new Error(`Invalid or missing signature: ${path} (${error.message})`)
  }
  for (const arch of slices.length ? slices : [null]) {
    const signed = signature(path, exec, arch)
    const problems = []
    if (!signed.team || signed.team !== team) problems.push('Wrong signer')
    if (!/^Timestamp=(?!none|unavailable)\S/im.test(signed.info)) problems.push('Missing timestamp')
    if (arch && !/^CodeDirectory .*flags=0x[\da-f]+\([^)]*\bruntime\b/im.test(signed.info)) {
      problems.push('Missing hardened runtime')
    }
    if (problems.length) throw new Error(`${problems.join(', ')}: ${path}`)
  }
}

// Without APPLE_TEAM_ID, one signed DMG sets the team every other file must match.
function expectedTeam(path, team, exec) {
  if (team && team.trim()) return team.trim()
  const signed = signature(path, exec).team
  assert(signed, `Wrong signer: ${path}`)
  return signed
}

function ticket(path, exec, image = false) {
  exec('xcrun', 'stapler', 'validate', path)
  const options = image ? ['open', '--context', 'context:primary-signature'] : ['execute']
  const assessment = exec('spctl', '--assess', '--type', ...options, '--verbose=4', path)
  assert(/^source=Notarized Developer ID$/m.test(assessment), 'Gatekeeper did not confirm notarization: ' + path)
}

function* files(dir) {
  for (const item of fs.readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, item.name)
    if (item.isDirectory()) yield* files(path)
    else if (item.isFile()) yield path
  }
}

function* machOFiles(app, exec) {
  for (const path of files(app)) {
    // Inspect Mach-O even without an executable bit or known extension. Skip framework symlinks.
    const fd = fs.openSync(path, 'r')
    const magic = Buffer.alloc(4)
    try { fs.readSync(fd, magic, 0, 4, 0) } finally { fs.closeSync(fd) }
    if (!/^(feedfac[ef]|c[ef]faedfe|cafebab[ef]|b[ef]bafeca)$/.test(magic.toString('hex'))) continue
    const kind = exec('file', '-b', path)
    if (!kind.includes('Mach-O')) continue
    yield { path, kind, slices: exec('lipo', '-archs', path).trim().split(/\s+/) }
  }
}

// Reports every bad file at once. Without cpu, only signatures are checked.
function checkMachO(app, team, exec, cpu, required = new Set()) {
  const problems = []
  const add = message => problems.push(message.replaceAll(app + '/', ''))
  for (const { path, kind, slices } of machOFiles(app, exec)) {
    if (cpu && isSpeechBinary(app, path) && !slices.includes(cpu)) add('Wrong speech architecture: ' + path)
    if (required.delete(path) || (kind.includes('executable') && path.includes('/Contents/Frameworks/'))) {
      if (cpu && (!kind.includes('executable') || !slices.includes(cpu))) add('Wrong architecture or type: ' + path)
    }
    try { checkCode(path, team, exec, slices) } catch (error) { add(error.message) }
  }
  for (const path of required) add('Missing native main or example-change-1 roan-provider-exec: ' + path)
  try {
    exec('codesign', '--verify', '--deep', '--strict', '--all-architectures', app)
  } catch (error) {
    add(`Deep verification: ${error.message}`)
  }
  if (problems.length) {
    throw new Error(`${problems.length} signing problem(s) in ${cpu ? cpu + ' ' : ''}app:\n  ${problems.join('\n  ')}`)
  }
}

function isSpeechBinary(app, path) {
  return /^Contents\/Resources\/(?:app\.asar\.unpacked\/)?node_modules\/(?:@transcribe-cpp|transcribe-cpp|@koromix|koffi)\//.test(relative(app, path))
}

function verifyApp(app, cpu, version, team, exec) {
  assert(fs.lstatSync(app).isDirectory(), 'Expected ROAN IDE.app')
  const plist = join(app, 'Contents/Info.plist')
  const read = key => exec('plutil', '-extract', key, 'raw', '-o', '-', plist).trim()
  assert.equal(read('CFBundleIdentifier'), 'life.roan.ide')
  assert.equal(read('CFBundleShortVersionString'), version)
  assert(read('NSMicrophoneUsageDescription'), 'Missing microphone usage description')
  verifyRoanSpeech(join(app, 'Contents/Resources'), 'darwin', cpu === 'x86_64' ? 'x64' : 'arm64')
  const main = read('CFBundleExecutable')
  assert(/^[^/]+$/.test(main))
  const required = new Set([join(app, 'Contents/MacOS', main), join(app, provider)])
  for (const path of required) assert(regular(path).mode & 0o111, 'Missing executable: ' + path)
  checkMachO(app, team, exec, cpu, required)
  ticket(app, exec)
}

function inspect(path, cpu, version, team, exec) {
  regular(path)
  const dir = fs.mkdtempSync(join(tmpdir(), 'roan-verify-'))
  const image = path.endsWith('.dmg')
  let mounted = false
  try {
    if (image) {
      checkCode(path, team, exec)
      ticket(path, exec, true)
      exec('hdiutil', 'attach', '-readonly', '-nobrowse', '-mountpoint', dir, path)
      mounted = true
    } else {
      exec('ditto', '-x', '-k', path, dir)
    }
    verifyApp(join(dir, 'ROAN IDE.app'), cpu, version, team, exec)
  } finally {
    if (mounted) {
      try { exec('hdiutil', 'detach', dir) } catch { exec('hdiutil', 'detach', '-force', dir) }
    }
    if (image) fs.rmdirSync(dir)
    else fs.rmSync(dir, { recursive: true, force: true })
  }
}

// notarytool may exit non-zero yet still report a submission on stdout.
function submit(path, args, exec) {
  let failure
  let output
  try {
    output = exec('xcrun', 'notarytool', 'submit', path, '--wait', '--output-format', 'json', ...args)
  } catch (error) {
    failure = error
    output = error.stdout
  }
  try {
    const response = JSON.parse(output)
    if (response?.status && !(failure && response.status === 'Accepted')) return response
  } catch {}
  throw failure ?? new Error('Unreadable notarytool response')
}

function printNotaryLog(id, args, exec, print) {
  let output
  try {
    output = exec('xcrun', 'notarytool', 'log', id, ...args)
  } catch {
    print(`Could not fetch the notarization log for submission ${id}`)
    return
  }
  try {
    const { statusSummary, issues } = JSON.parse(output)
    print(`Apple: ${statusSummary || 'no summary'}`)
    for (const { severity, path, architecture, message, docUrl } of issues || []) {
      print(`  ${[severity, path, architecture, message, docUrl].filter(Boolean).join(' | ')}`)
    }
  } catch {
    print(output)
  }
}

function notarize(path, exec, env, print = console.error) {
  regular(path)
  const { args } = notaryCredentials(env)
  checkCode(path, expectedTeam(path, env.APPLE_TEAM_ID, exec), exec)
  const { id, status } = submit(path, args, exec)
  if (status !== 'Accepted') {
    if (id) printNotaryLog(id, args, exec, print)
    throw new Error(`DMG notarization rejected (${status})`)
  }
  exec('xcrun', 'stapler', 'staple', path)
}

async function metadata(root, version, names, buildBlockMap, yaml) {
  const entries = []
  for (const url of names) {
    const path = join(root, url)
    const map = path + '.blockmap'
    fs.rmSync(map, { force: true })
    const { size, sha512 } = await buildBlockMap(path, 'gzip', map)
    assert.equal(regular(path).size, size, 'Stale size: ' + url)
    regular(map)
    const data = JSON.parse(gunzipSync(fs.readFileSync(map)))
    const [part] = data.files
    assert(data.version === '2' && data.files.length === 1 && part.offset === 0 &&
      part.sizes.length === part.checksums.length && part.sizes.every(n => Number.isSafeInteger(n) && n > 0) &&
      part.sizes.reduce((sum, n) => sum + n, 0) === size, 'Invalid blockmap: ' + url)
    const hash = createHash('sha512')
    for await (const chunk of fs.createReadStream(path)) hash.update(chunk)
    assert.equal(hash.digest('base64'), sha512, 'Stale SHA512: ' + url)
    entries.push({ url, size, sha512 })
  }
  const first = entries[0]
  const manifest = { version, files: entries, path: first.url, sha512: first.sha512,
    releaseDate: new Date().toISOString() }
  const out = join(root, 'latest-mac.yml')
  fs.writeFileSync(out + '.tmp', yaml.stringify(manifest, { lineWidth: 0 }), { flag: 'wx' })
  assert.deepEqual(yaml.parse(fs.readFileSync(out + '.tmp', 'utf8')), manifest)
  fs.renameSync(out + '.tmp', out)
}

async function verify(root, version, team, exec, builder, yaml) {
  const signer = expectedTeam(join(root, `ROAN-IDE-${version}-mac-arm64.dmg`), team, exec)
  const names = []
  for (const ext of ['zip', 'dmg']) {
    for (const [arch, cpu] of Object.entries(arches)) {
      const name = `ROAN-IDE-${version}-mac-${arch}.${ext}`
      inspect(join(root, name), cpu, version, signer, exec)
      names.push(name)
    }
  }
  await metadata(root, version, names, builder, yaml)
}

async function main() {
  const version = process.env.ROAN_IDE_VERSION
  assert(version && version === fs.readFileSync('ROAN_VERSION', 'utf8').trim())
  const root = resolve('dist')
  if (process.argv[2] === 'notarize') {
    for (const arch of Object.keys(arches)) {
      notarize(join(root, `ROAN-IDE-${version}-mac-${arch}.dmg`), run, process.env)
    }
    return
  }
  assert.equal(process.argv[2], 'verify')
  // Same detached gzip writer as electron-builder 26.15.3, resolved through pnpm.
  const builder = createRequire(require.resolve('electron-builder'))
  const { buildBlockMap } = builder('app-builder-lib/out/targets/blockmap/blockmap')
  await verify(root, version, process.env.APPLE_TEAM_ID, run, buildBlockMap, require('yaml'))
}

module.exports = { verify, notarize, notaryCredentials, checkMachO, expectedTeam, machOFiles, isSpeechBinary, provider, run }
if (require.main === module) main().catch(error => {
  console.error(error.message)
  process.exitCode = 1
})
