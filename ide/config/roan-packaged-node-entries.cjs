const { spawnSync } = require('node:child_process')
const { lstatSync } = require('node:fs')
const { join, resolve } = require('node:path')

// These start under plain Node or load beside such a process, which cannot read app.asar.
// `out/main/!(chunks)/**` only covers subdirectories, so every top-level entry must be listed.
const UNPACKED_NODE_ENTRIES = [
  'out/main/daemon-entry.js',
  'out/main/daemon-relay-entry.js',
  'out/main/session-scanner-service-entry.js',
  'out/main/example-project-channel.js',
  'out/main/wsl-transcript-fs-process-entry.js',
  'out/main/foreign-sqlite-reader-entry.js',
  'out/main/agent-identity-worker-entry.js',
  'out/main/imessage-worker-entry.js',
  'out/main/bots-db-worker-entry.js',
  'out/main/orchestration-reader-entry.js',
  'out/main/session-search-worker-entry.js',
  'out/main/journal-sql-worker-entry.js',
  'out/main/journal-sql-reader-entry.js',
  'out/main/plugin-host-entry.js',
  'out/main/browser-extension-native-host-supervisor-entry.js',
  'out/main/computer-sidecar.js',
  'out/main/parcel-watcher-process-entry.js'
]

// afterPack runs for each architecture before signing and building the installer.
function verifyPackagedNodeEntries({ appOutDir, packager, electronPlatformName }) {
  const resources =
    electronPlatformName === 'darwin'
      ? join(appOutDir, `${packager.appInfo.productFilename}.app`, 'Contents', 'Resources')
      : join(appOutDir, 'resources')
  const unpacked = join(resources, 'app.asar.unpacked')
  const missing = UNPACKED_NODE_ENTRIES.filter((entry) => {
    const file = lstatSync(join(unpacked, entry), { throwIfNoEntry: false })
    return !file?.isFile() || !file.size
  })
  if (missing.length > 0) {
    throw new Error(`Missing or invalid unpacked entries in ${unpacked}: ${missing.join(', ')}`)
  }
  console.log(`[roan-entries] verified ${UNPACKED_NODE_ENTRIES.length} entries in ${unpacked}`)
}

// Run the installed JS with plain Node, after runtime dependencies have been copied.
// EOF exercises startup and shutdown without supplying credentials or opening a connection.
function verifyPackagedLiveChannel(resources) {
  const unpacked = resolve(resources, 'app.asar.unpacked')
  const entry = join(unpacked, 'out/main/example-project-channel.js')
  const result = spawnSync(process.execPath, ['--no-global-search-paths', entry], {
    cwd: unpacked,
    env: { SystemRoot: process.env.SystemRoot },
    input: '',
    encoding: 'utf8',
    windowsHide: true,
    timeout: 30_000
  })
  if (result.error || result.status !== 0) {
    const reason = result.error?.message || result.stderr.trim() || result.signal || result.status
    throw new Error(`Cannot start unpacked ${entry}: ${reason}`)
  }
  console.log(`[roan-entries] started ${entry} with Node`)
}

module.exports = { UNPACKED_NODE_ENTRIES, verifyPackagedNodeEntries, verifyPackagedLiveChannel }
