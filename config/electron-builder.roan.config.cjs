// ROAN IDE 打包配置（macOS .dmg + .zip / Windows NSIS .exe）。
// zip 与 latest-mac.yml / latest.yml 供 electron-updater 自动更新使用。
// 不依赖上游原生 helper / 云端资源；签名与公证只在提供 secrets 时启用，缺失时照常出未签名包。
const { existsSync } = require('node:fs')
const { join, resolve } = require('node:path')

const root = resolve(__dirname, '..')
const pkg = require(join(root, 'package.json'))
const MAC_SIGN = process.env.ROAN_MAC_SIGN === '1'
const MAC_NOTARIZE = process.env.ROAN_MAC_NOTARIZE === '1'
// ROAN 自己的版本号（如 0.1.0），由打包流程从 ide-v* 标签传入；不传时沿用 package.json。
const VERSION = process.env.ROAN_IDE_VERSION || pkg.version
// 没有开发者证书时做 ad-hoc 签名：Apple 芯片拒绝运行完全未签名的程序，下载后会报「已损坏」。
const MAC_IDENTITY = MAC_SIGN || process.env.CSC_LINK ? undefined : '-'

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
  mac: {
    icon: 'resources/build/icon.icns',
    category: 'public.app-category.developer-tools',
    // dmg 给用户下载安装；zip 是 electron-updater 在 macOS 上实际下载的更新包。
    target: [
      { target: 'dmg', arch: ['x64', 'arm64'] },
      { target: 'zip', arch: ['x64', 'arm64'] }
    ],
    identity: MAC_IDENTITY,
    hardenedRuntime: MAC_SIGN,
    gatekeeperAssess: false,
    entitlements: 'resources/build/entitlements.mac.plist',
    entitlementsInherit: 'resources/build/entitlements.mac.plist',
    notarize: MAC_NOTARIZE,
    extendInfo: {
      CFBundleName: 'ROAN IDE',
      CFBundleDisplayName: 'ROAN IDE',
      CFBundleShortVersionString: VERSION,
      CFBundleVersion: VERSION,
      LSApplicationCategoryType: 'public.app-category.developer-tools',
      NSHumanReadableCopyright: 'Copyright © 2026 ROAN'
    }
  },
  zip: {
    artifactName: 'ROAN-IDE-${version}-mac-${arch}.${ext}'
  },
  dmg: {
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
