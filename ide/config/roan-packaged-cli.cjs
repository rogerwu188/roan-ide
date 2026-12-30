const { lstatSync } = require('node:fs')
const { join } = require('node:path')

// afterPack runs for each architecture before signing and building the installer.
function verifyPackagedCli({ appOutDir, packager, electronPlatformName }) {
  const resources =
    electronPlatformName === 'darwin'
      ? join(appOutDir, `${packager.appInfo.productFilename}.app`, 'Contents', 'Resources')
      : join(appOutDir, 'resources')
  const entry = join(resources, 'app.asar.unpacked', 'out', 'cli', 'index.js')
  const file = lstatSync(entry, { throwIfNoEntry: false })
  if (!file?.isFile() || !file.size) {
    throw new Error(`Missing or invalid packaged CLI: ${entry}`)
  }
  console.log(`[roan-cli] verified ${entry}`)
}

module.exports = { verifyPackagedCli }
