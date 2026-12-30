// ROAN IDE 打包配置（macOS .dmg + .zip / Windows NSIS .exe）。
// zip 与 latest-mac.yml / latest.yml 供 electron-updater 自动更新使用。
// 本机开发包须明确选择 ROAN_MAC_DEV=1。
const { existsSync } = require('node:fs')
const { isAbsolute, join, resolve } = require('node:path')
const { notaryCredentials } = require('../scripts/roan-mac.cjs')
const { createMacSigner } = require('../scripts/roan-mac-sign.cjs')
const { packRoanSpeech } = require('./packaged-transcribe-cpp.cjs')
const { verifyPackagedCli } = require('./roan-packaged-cli.cjs')

const root = resolve(__dirname, '..')
const pkg = require(join(root, 'package.json'))
const MAC_SIGN = process.env.ROAN_MAC_SIGN === '1'
const MAC_NOTARIZE = process.env.ROAN_MAC_NOTARIZE === '1'
// The installer and Electron both use the ROAN IDE version.
const VERSION = pkg.version
if (process.env.ROAN_IDE_VERSION && process.env.ROAN_IDE_VERSION !== VERSION) {
  throw new Error('ROAN_IDE_VERSION must match package.json and ROAN_VERSION')
}
const macHost = process.platform === 'darwin'
const dev = process.env.ROAN_MAC_DEV === '1'
const release = macHost && !dev
if (
  macHost &&
  dev &&
  (process.env.CI || MAC_SIGN || MAC_NOTARIZE || process.env.ROAN_IDE_VERSION)
) {
  throw new Error('ROAN_MAC_DEV is local only')
}
if (release) {
  if (!MAC_SIGN || !MAC_NOTARIZE) {
    throw new Error('Require ROAN_MAC_SIGN=1 and ROAN_MAC_NOTARIZE=1')
  }
  // CSC_KEYCHAIN 指向已导入证书的钥匙串，electron-builder 只在没有 CSC_LINK 时才用它。
  if (process.env.CSC_KEYCHAIN) {
    if (!isAbsolute(process.env.CSC_KEYCHAIN) || !existsSync(process.env.CSC_KEYCHAIN)) {
      throw new Error('CSC_KEYCHAIN must be the absolute path of an existing keychain')
    }
    delete process.env.CSC_LINK
    delete process.env.CSC_KEY_PASSWORD
  }
  // 没有 CSC_LINK 时用钥匙串里的 Developer ID Application 身份。GitHub 未配置的 secret 是空串，
  // electron-builder 会把空串当成证书路径，所以删掉；只含空白的值是配错了，直接报错。
  for (const key of ['CSC_LINK', 'CSC_KEY_PASSWORD']) {
    if (!process.env[key]) {
      delete process.env[key]
    } else if (!process.env[key].trim()) {
      throw new Error(`Blank ${key}`)
    }
  }
  if (process.env.CSC_IDENTITY_AUTO_DISCOVERY === 'false') {
    throw new Error('Signing discovery disabled')
  }
  process.env.CSC_IDENTITY_AUTO_DISCOVERY = 'true'
  // electron-builder 不接受带证书类型前缀的 CSC_NAME，而钥匙串里显示的是全名。
  if (process.env.CSC_NAME) {
    process.env.CSC_NAME = process.env.CSC_NAME.trim().replace(/^Developer ID Application:\s*/, '')
  }
  // 两套凭据都在时 electron-builder 会优先用 Apple ID；这里统一成 API Key 优先。
  if (notaryCredentials(process.env).apiKey) {
    delete process.env.APPLE_ID
    delete process.env.APPLE_APP_SPECIFIC_PASSWORD
  }
}

const macSigner = release ? createMacSigner() : undefined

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
    '!out/packages{,/**/*}',
    // The worker loads the target-specific copy in Resources/node_modules.
    '!node_modules/{transcribe-cpp,@transcribe-cpp,koffi,@koromix}/**/*'
  ],
  asarUnpack: [
    // The CLI, terminal daemon and relay run under plain Node, outside Electron's ASAR loader.
    'out/package.json',
    'out/cli/**',
    'out/shared/**',
    // The CLI compiler emits imports from main alongside the bundled Electron entries.
    'out/main/!(chunks)/**',
    'out/main/daemon-entry.js',
    'out/main/daemon-relay-entry.js',
    'out/main/chunks/node-*.js',
    'node_modules/zod/**',
    'node_modules/{i18next,jsonc-parser,smol-toml,tweetnacl,undici,ws,yaml}/**',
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
  afterPack: async (context) => {
    verifyPackagedCli(context)
    await packRoanSpeech(context)
  },
  afterSign: macSigner?.afterSign,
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
    // codesign 对主程序签名等于给整个 .app 封签，而它按文件名排在 roan-provider-exec 前面，
    // 那时 helper 还没签就会失败。跳过它，由最后签 .app 时一并签上。
    signIgnore: ['/Contents/MacOS/ROAN IDE$'],
    // 先签 helper，再签整个 .app，最后逐个检查 Mach-O；不合格就不会提交公证。
    sign: macSigner?.sign,
    identity: dev && macHost ? '-' : undefined,
    timestamp: release ? 'http://timestamp.apple.com/ts01' : undefined,
    hardenedRuntime: release,
    gatekeeperAssess: false,
    entitlements: 'resources/build/entitlements.mac.plist',
    entitlementsInherit: 'resources/build/entitlements.mac.plist',
    // electron-builder 签名后公证并装订 .app，再打 zip / dmg，所以更新包里的 .app 带票据。
    notarize: release,
    extendInfo: {
      CFBundleName: 'ROAN IDE',
      CFBundleDisplayName: 'ROAN IDE',
      CFBundleShortVersionString: VERSION,
      CFBundleVersion: VERSION,
      NSMicrophoneUsageDescription:
        'ROAN IDE 使用麦克风将语音转为输入框中的文字。默认在本机识别，选择云端转写后才会发送录音。',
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
  publish: process.env.ROAN_UPDATE_FEED_URL
    ? [{ provider: 'generic', url: process.env.ROAN_UPDATE_FEED_URL }]
    : null
}

// roan-provider-exec：逐架构构建并放进 Contents/MacOS，缺失/架构不对/签名不一致/ZIP 与 DMG 里缺失都阻断出包。
module.exports = require('./roan-provider-exec-packaging.cjs').withRoanProviderExec(module.exports)
