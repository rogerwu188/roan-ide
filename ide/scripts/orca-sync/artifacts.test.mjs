import assert from 'node:assert/strict'
import { createReadStream } from 'node:fs'
import { readdir, stat } from 'node:fs/promises'
import { join, resolve } from 'node:path'
import test from 'node:test'

const forbidden = [
  /\b(?:on)?orca\.dev\b/i,
  /\b(?:on)?roan\.dev\b/i,
  /(?:api\.github\.com\/repos|github\.com|raw\.githubusercontent\.com)\/stablyai\/orca(?:-hourly|-adhoc)?\/(?:releases|updates?|latest|[^/\s]+\/[^\s]*rollout)/i,
  /\b(?:[\w-]+\.)*(?:posthog\.com|posthog\.net|ingest(?:\.[\w-]+)?\.sentry\.io)\b/i,
  /\bphc_[A-Za-z0-9_-]{20,}\b/
]

function matchesEndpoint(text) {
  const plain = text
    .replaceAll('\\/', '/')
    .replace(/\\(?:u00|x)2([ef])/gi, (_, hex) => (hex.toLowerCase() === 'e' ? '.' : '/'))
  return forbidden.some((pattern) => pattern.test(plain))
}

async function scan(file) {
  let tail = Buffer.alloc(0)
  for await (const part of createReadStream(file)) {
    const buffer = Buffer.concat([tail, part])
    if (matchesEndpoint(buffer.toString('latin1').replaceAll('\0', ''))) return true
    tail = buffer.subarray(-1024)
  }
  return false
}

async function* files(root) {
  for (const entry of await readdir(root, { withFileTypes: true })) {
    const path = join(root, entry.name)
    if (entry.isDirectory()) yield* files(path)
    if (entry.isFile()) yield path
  }
}

test('distinguishes upstream service destinations from attribution and the read-only plugin catalog', () => {
  for (const sample of [
    'https://login.onorca.dev',
    String.raw`https:\/\/share\u002eonorca\x2edev`,
    'wss://relay.orca.dev',
    'https://us.i.posthog.com',
    'https://github.com/stablyai/orca/releases/latest'
  ]) {
    assert.ok(matchesEndpoint(sample))
  }
  assert.equal(matchesEndpoint('https://github.com/stablyai/orca-plugins.git'), false)
  assert.equal(matchesEndpoint('https://github.com/stablyai/orca'), false)
})

test('desktop artifacts have no upstream cloud, updates or telemetry destinations', async () => {
  const root = resolve(process.env.ROAN_ARTIFACT_DIR || 'out')
  for (const dir of ['main', 'preload', 'renderer']) {
    assert.ok((await stat(join(root, dir))).isDirectory())
  }
  const violations = []
  const seen = new Set()
  for await (const file of files(root)) {
    seen.add(file.slice(root.length + 1).split(/[\\/]/)[0])
    if (await scan(file)) violations.push(file)
  }
  for (const dir of ['main', 'preload', 'renderer']) assert.ok(seen.has(dir), dir)
  // Electron ASAR stores the original file bytes contiguously. Include unpacked
  // native modules and resources beside the archive when a packaging tree is available.
  if (process.env.ROAN_PACKAGED_DIR) {
    let foundArchive = false
    for await (const file of files(resolve(process.env.ROAN_PACKAGED_DIR))) {
      if (file.endsWith('/app.asar') || file.endsWith('\\app.asar')) foundArchive = true
      if (await scan(file)) violations.push(file)
    }
    assert.ok(foundArchive, 'expected the extracted desktop package containing app.asar')
  }
  assert.deepEqual(violations, [])
})
