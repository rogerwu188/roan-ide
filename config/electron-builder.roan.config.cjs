// ROAN IDE 打包配置（macOS .dmg + .zip / Windows NSIS .exe）。
// zip 与 latest-mac.yml / latest.yml 供 electron-updater 自动更新使用。
// 本机开发包须明确选择 ROAN_MAC_DEV=1。
const { existsSync } = require('node:fs')
const { join, resolve } = require('node:path')

const root = resolve(__dirname, '..')
const pkg = require(join(root, 'package.json'))
const MAC_SIGN = process.env.ROAN_MAC_SIGN === '1'
const MAC_NOTARIZE = process.env.ROAN_MAC_NOTARIZE === '1'
// ROAN 自己的版本号（如 0.1.0），由打包流程从 ide-v* 标签传入；不传时沿用 package.json。
const VERSION = process.env.ROAN_IDE_VERSION || pkg.version
const macHost = process.platform === 'darwin'
const dev = process.env.ROAN_MAC_DEV === '1'
const release = macHost && !dev
if (macHost && dev && (process.env.CI || MAC_SIGN || MAC_NOTARIZE || process.env.ROAN_IDE_VERSION)) {
  throw new Error('ROAN_MAC_DEV is local only')
}
if (release) {
  if (!MAC_SIGN || !MAC_NOTARIZE) throw new Error('Require ROAN_MAC_SIGN=1 and ROAN_MAC_NOTARIZE=1')
  for (const key of ['CSC_LINK', 'CSC_KEY_PASSWORD', 'APPLE_ID', 'APPLE_APP_SPECIFIC_PASSWORD', 'APPLE_TEAM_ID']) {
    if (!(process.env[key] || '').trim()) throw new Error('Missing ' + key)
  }
  if (process.env.CSC_IDENTITY_AUTO_DISCOVERY === 'false') throw new Error('Signing discovery disabled')
}

const extraResources = []
for (const [from, to] of [
  ['resources/skills', 'skills'],
  ['resources/plugins/launch', 'plugins/launch'],
  ['resources/licenses', 'licenses']
]) {
  if (existsSync(join(root, from))) {
    extraResources.push({ from, to })
  }
}

/** @type {import('electron-builder').Configuration} */
module.exports = {
  appId: 'life.roan.ide',
  productName: 'ROAN IDE',
  copyright: 'Copyright © 2026 ROAN',
  protocols: [{ name: 'ROAN IDE', schemes: ['roan'] }],
  directories: {
    buildResources: 'resources/build',
    output: 'dist'
  },
  files: [
    'package.json',
    'out/**/*',
    '!out/**/*.map',
    '!out/**/*.test.js',
    '!out/electron-dev{,/**/*}',
    '!out/native{,/**/*}',
    '!out/packages{,/**/*}'
  ],
  asarUnpack: [
    'out/main/worker-threads/**',
    'out/main/agent-hooks/**',
    'node_modules/node-pty/**',
    'node_modules/@parcel/watcher/**',
    'node_modules/@roan/**'
  ],
  extraResources,
  // 依赖已随 pnpm 安装；不让 electron-builder 在打包时重建原生模块，避免无签名/无编译环境失败。
  npmRebuild: false,
  buildDependenciesFromSource: false,
  nodeGypRebuild: false,
  electronLanguages: ['en-US', 'zh-CN'],
  extraMetadata: { version: VERSION },
  forceCodeSigning: release,
  mac: {
    artifactName: 'ROAN-IDE-${version}-mac-${arch}.${ext}',
    icon: 'resources/build/icon.icns',
    category: 'public.app-category.developer-tools',
    // dmg 给用户下载安装；zip 是 electron-updater 在 macOS 上实际下载的更新包。
    target: [
      { target: 'dmg', arch: ['x64', 'arm64'] },
      { target: 'zip', arch: ['x64', 'arm64'] }
    ],
    type: 'distribution',
    binaries: release ? ['Contents/MacOS/roan-provider-exec'] : undefined,
    identity: dev && macHost ? '-' : undefined,
    timestamp: release ? 'http://timestamp.apple.com/ts01' : undefined,
    hardenedRuntime: release,
    gatekeeperAssess: false,
    entitlements: 'resources/build/entitlements.mac.plist',
    entitlementsInherit: 'resources/build/entitlements.mac.plist',
    notarize: release,
    extendInfo: {
      CFBundleName: 'ROAN IDE',
      CFBundleDisplayName: 'ROAN IDE',
      CFBundleShortVersionString: VERSION,
      CFBundleVersion: VERSION,
      LSApplicationCategoryType: 'public.app-category.developer-tools',
      NSHumanReadableCopyright: 'Copyright © 2026 ROAN'
    }
  },
  dmg: {
    sign: release,
    artifactName: 'ROAN-IDE-${version}-mac-${arch}.${ext}',
    format: 'ULFO'
  },
  win: {
    icon: 'resources/build/icon.ico',
    executableName: 'ROAN IDE',
    target: [{ target: 'nsis', arch: ['x64'] }]
  },
  nsis: {
    artifactName: 'ROAN-IDE-${version}-win-${arch}.${ext}',
    oneClick: false,
    perMachine: false,
    allowToChangeInstallationDirectory: true,
    createDesktopShortcut: true,
    createStartMenuShortcut: true,
    shortcutName: 'ROAN IDE',
    uninstallDisplayName: 'ROAN IDE'
  },
  // 更新源：generic，指向 S3 下载目录。打包时一律 --publish never，只用来生成
  // latest-mac.yml / latest.yml 和包内 app-update.yml；CI 不上传 S3，由调度中心从 Release 拉取后再传。
  publish: [
    {
      provider: 'generic',
      url: 'https://s3api.arkfs.co/drama01/arvia/downloads/roan-ide/latest/'
    }
  ]
}

// roan-provider-exec：逐架构构建并放进 Contents/MacOS，缺失/架构不对/签名不一致/ZIP 与 DMG 里缺失都阻断出包。
module.exports = require('./roan-provider-exec-packaging.cjs').withRoanProviderExec(module.exports)
