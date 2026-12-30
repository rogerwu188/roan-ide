// Offline test fixture. Each evaluation gets a fresh process facade, never the host env.
const fs = require('node:fs')
const { join, resolve } = require('node:path')
const { runInNewContext } = require('node:vm')
const { createRequire } = require('node:module')

const configDir = resolve(__dirname, '../config')
const configPath = join(configDir, 'electron-builder.roan.config.cjs')
const source = fs.readFileSync(configPath, 'utf8')
// The config's relative requires resolve from config/, exactly as electron-builder loads it.
const configRequire = createRequire(configPath)
function config(env, platform = 'darwin', inspectEnv = () => {}) {
  const mod = {}
  const seen = { ...env }
  runInNewContext(source, { require: configRequire, module: mod, __dirname: configDir, process: { env: seen, platform } })
  inspectEnv(seen)
  return mod.exports
}
const keys = ['ROAN_MAC_SIGN', 'ROAN_MAC_NOTARIZE', 'CSC_LINK', 'CSC_KEY_PASSWORD',
  'APPLE_ID', 'APPLE_APP_SPECIFIC_PASSWORD', 'APPLE_TEAM_ID']
const inputs = Object.freeze(Object.fromEntries(keys.map(k => [k, '1'])))

module.exports = { config, keys, inputs }
