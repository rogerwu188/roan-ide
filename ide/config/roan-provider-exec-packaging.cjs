// ROAN IDE 打包：把 roan-provider-exec 放进 macOS 包的 Contents/MacOS，并在每个阶段阻断坏包。
//
// 背景：0.1.4 用 electron-builder.roan.config.cjs 打包，没接上游配置里的 provider-exec 流程，
// 包里 Contents/MacOS 只有主程序；主进程按 resourcesPath/../MacOS/roan-provider-exec 启动
// Claude/Codex 等 CLI（src/main/provider-process/provider-exec-path.ts），找不到就首条消息失败。
//
// 这里复用已有的 provider-exec-resources.cjs 与 native/provider-exec 源码，按阶段处理：
//   beforePack   按目标架构（arm64/x64 逐个）构建 helper，校验 thin Mach-O 架构并记下摘要；
//   extraFiles   native/provider-exec/.build/darwin-${arch}/roan-provider-exec → MacOS/roan-provider-exec；
//   afterPack    必须是常规文件（非链接）、可执行、架构正确、内容与构建产物一致；
//   afterSign    主程序已签名时，helper 必须通过 codesign 校验且与主程序同一签名身份/同为 ad-hoc、
//                同样带 hardened runtime；主程序未签名（留给离线签名）时不在此阻断，离线签名后用
//                scripts/roan-packaging/verify-roan-provider-exec.mjs 复验；
//   artifactBuildCompleted  更新用 ZIP 与安装用 DMG（仅 macOS 主机可挂载）里也必须有同样的 helper。
// 任一项不满足就抛错，electron-builder 不出包。签名仍走 electron-builder 自身流程（ad-hoc 或证书），
// 不改签名身份、不改运行时安全策略；Windows 目标完全不受影响。
const { createHash } = require('node:crypto')
const { spawnSync } = require('node:child_process')
const {
  closeSync,
  existsSync,
  fstatSync,
  lstatSync,
  mkdtempSync,
  openSync,
  readdirSync,
  readFileSync,
  readSync,
  rmSync
} = require('node:fs')
const { tmpdir } = require('node:os')
const { basename, join, resolve } = require('node:path')
const { inflateRawSync } = require('node:zlib')
const { ensureBundledProviderExec, finalizePackagedProviderExec } = require('./provider-exec-resources.cjs')

const HELPER = 'roan-provider-exec'
const IDE_ROOT = resolve(__dirname, '..')
const MAC_EXTRA_FILE = {
  from: `native/provider-exec/.build/darwin-\${arch}/${HELPER}`,
  to: `MacOS/${HELPER}`
}
const MACH_O_CPU_TYPES = { x64: 0x01000007, arm64: 0x0100000c }
const ELF_MACHINES = { x64: 62, arm64: 183 }
const LOG = '[roan-provider-exec]'

function fail(message) {
  throw new Error(`${LOG} ${message}`)
}

/** electron-builder Arch enum（x64=1, arm64=3）或字符串；其他架构（含 universal）一律拒绝。 */
function normalizeArch(arch) {
  const name = typeof arch === 'number' ? { 1: 'x64', 3: 'arm64' }[arch] : arch
  if (name !== 'x64' && name !== 'arm64') {
    fail(`unsupported architecture for ${HELPER}: ${String(arch)}`)
  }
  return name
}

function sha256(buffer) {
  return createHash('sha256').update(buffer).digest('hex')
}

/** 只接受单架构可执行文件：Mach-O 64 位 MH_EXECUTE 或 ELF ET_EXEC/ET_DYN，CPU 与目标一致。 */
function binaryArchProblem(buffer, platform, arch) {
  if (platform === 'darwin') {
    if (buffer.length < 16) {
      return 'is too short to be a Mach-O executable'
    }
    const magic = buffer.readUInt32BE(0)
    if (magic === 0xcafebabe || magic === 0xcafebabf) {
      return 'is a fat/universal Mach-O; a thin per-arch helper is required'
    }
    if (buffer.readUInt32LE(0) !== 0xfeedfacf) {
      return 'is not a 64-bit Mach-O executable'
    }
    if (buffer.readUInt32LE(12) !== 0x2) {
      return 'is a Mach-O file but not an executable (MH_EXECUTE)'
    }
    const cpu = buffer.readUInt32LE(4)
    return cpu === MACH_O_CPU_TYPES[arch]
      ? null
      : `is Mach-O cputype 0x${cpu.toString(16)}, expected ${arch}`
  }
  if (buffer.length < 20 || buffer.readUInt32BE(0) !== 0x7f454c46) {
    return 'is not an ELF executable'
  }
  const machine = buffer.readUInt16LE(18)
  return machine === ELF_MACHINES[arch] ? null : `is ELF machine ${machine}, expected ${arch}`
}

function readHead(path, length = 64) {
  const fd = openSync(path, 'r')
  try {
    const buffer = Buffer.alloc(length)
    return buffer.subarray(0, readSync(fd, buffer, 0, length, 0))
  } finally {
    closeSync(fd)
  }
}

/** 常规文件（拒绝符号链接/目录）、owner/group/other 都可执行、架构正确；返回内容摘要。 */
function verifyHelperFile(path, { platform = 'darwin', arch, label = path } = {}) {
  if (!existsSync(path)) {
    fail(`${label}: ${HELPER} is missing`)
  }
  const stat = lstatSync(path)
  if (!stat.isFile()) {
    fail(`${label}: ${HELPER} must be a regular file, not a symlink or directory`)
  }
  if ((stat.mode & 0o111) !== 0o111) {
    fail(`${label}: ${HELPER} is not executable (mode ${(stat.mode & 0o777).toString(8)})`)
  }
  const problem = binaryArchProblem(readHead(path), platform, normalizeArch(arch))
  if (problem) {
    fail(`${label}: ${HELPER} ${problem}`)
  }
  return sha256(readFileSync(path))
}

function macAppPath(context) {
  return join(context.appOutDir, `${context.packager.appInfo.productFilename}.app`)
}

function builtHelperPath(arch, root = IDE_ROOT) {
  return join(root, 'native', 'provider-exec', '.build', `darwin-${arch}`, HELPER)
}

// ---- codesign（只在 macOS 主机上可用） ----

function codesignInfo(path, run = spawnSync) {
  const result = run('codesign', ['-dv', '--verbose=4', path], { encoding: 'utf8' })
  if (result.error) {
    fail(`cannot run codesign: ${result.error.message}`)
  }
  const text = `${result.stdout ?? ''}${result.stderr ?? ''}`
  if (result.status !== 0) {
    return { signed: false, text }
  }
  const team = /^TeamIdentifier=(.*)$/m.exec(text)?.[1]?.trim() ?? 'not set'
  return {
    signed: true,
    adhoc: /^Signature=adhoc$/m.test(text),
    team,
    runtime: /flags=0x[0-9a-f]+\([^)]*\bruntime\b/.test(text),
    text
  }
}

function codesignVerify(path, run = spawnSync) {
  const result = run('codesign', ['--verify', '--strict', '--verbose=2', path], {
    encoding: 'utf8'
  })
  if (result.error || result.status !== 0) {
    fail(
      `codesign --verify failed for ${path}: ${result.error?.message ?? `${result.stdout ?? ''}${result.stderr ?? ''}`.trim()}`
    )
  }
}

/** 主程序已签名时，helper 必须通过校验并与主程序签名身份一致；返回是否已校验签名。 */
function verifyHelperSignature(appPath, { run = spawnSync, productFilename } = {}) {
  const mainExe = join(appPath, 'Contents', 'MacOS', productFilename ?? basename(appPath, '.app'))
  const helper = join(appPath, 'Contents', 'MacOS', HELPER)
  const main = codesignInfo(mainExe, run)
  if (!main.signed) {
    console.log(
      `${LOG} ${mainExe} is not signed yet (offline signing flow); re-run verify-roan-provider-exec.mjs after signing`
    )
    return false
  }
  codesignVerify(helper, run)
  const own = codesignInfo(helper, run)
  if (!own.signed) {
    fail(`${helper} is not signed while ${mainExe} is`)
  }
  if (own.adhoc !== main.adhoc || own.team !== main.team) {
    fail(
      `${helper} signature (${own.adhoc ? 'adhoc' : `team ${own.team}`}) does not match the app (${main.adhoc ? 'adhoc' : `team ${main.team}`})`
    )
  }
  if (main.runtime && !own.runtime) {
    fail(`${helper} lacks the hardened runtime the app is signed with`)
  }
  codesignVerify(appPath, run)
  return true
}

// ---- ZIP（electron-updater 在 macOS 上实际下载的更新包） ----

function readAt(fd, position, length) {
  const buffer = Buffer.alloc(length)
  const got = readSync(fd, buffer, 0, length, position)
  if (got !== length) {
    fail(`unexpected end of zip at offset ${position}`)
  }
  return buffer
}

function zip64Extra(extra, fields) {
  for (let offset = 0; offset + 4 <= extra.length; ) {
    const id = extra.readUInt16LE(offset)
    const size = extra.readUInt16LE(offset + 2)
    if (id === 0x0001) {
      const values = {}
      let cursor = offset + 4
      for (const field of fields) {
        values[field] = Number(extra.readBigUInt64LE(cursor))
        cursor += 8
      }
      return values
    }
    offset += 4 + size
  }
  fail('zip64 entry without zip64 extra field')
}

/** 读取中央目录，返回所有条目（名称、unix mode、压缩信息与本地头偏移）。支持 Zip64。 */
function listZipEntries(fd, fileSize) {
  const tailLength = Math.min(fileSize, 0xffff + 22)
  const tail = readAt(fd, fileSize - tailLength, tailLength)
  let eocd = -1
  for (let i = tail.length - 22; i >= 0; i--) {
    if (tail.readUInt32LE(i) === 0x06054b50) {
      eocd = i
      break
    }
  }
  if (eocd < 0) {
    fail('zip end-of-central-directory record not found')
  }
  let count = tail.readUInt16LE(eocd + 10)
  let cdSize = tail.readUInt32LE(eocd + 12)
  let cdOffset = tail.readUInt32LE(eocd + 16)
  if (count === 0xffff || cdSize === 0xffffffff || cdOffset === 0xffffffff) {
    const locatorAt = fileSize - tailLength + eocd - 20
    const locator = readAt(fd, locatorAt, 20)
    if (locator.readUInt32LE(0) !== 0x07064b50) {
      fail('zip64 locator not found')
    }
    const record = readAt(fd, Number(locator.readBigUInt64LE(8)), 56)
    if (record.readUInt32LE(0) !== 0x06064b50) {
      fail('zip64 end-of-central-directory record not found')
    }
    count = Number(record.readBigUInt64LE(32))
    cdSize = Number(record.readBigUInt64LE(40))
    cdOffset = Number(record.readBigUInt64LE(48))
  }
  const cd = readAt(fd, cdOffset, cdSize)
  const entries = []
  for (let offset = 0, i = 0; i < count; i++) {
    if (cd.readUInt32LE(offset) !== 0x02014b50) {
      fail('corrupt zip central directory')
    }
    const madeBy = cd.readUInt16LE(offset + 4) >> 8
    const flags = cd.readUInt16LE(offset + 8)
    const method = cd.readUInt16LE(offset + 10)
    let compressedSize = cd.readUInt32LE(offset + 20)
    let size = cd.readUInt32LE(offset + 24)
    const nameLength = cd.readUInt16LE(offset + 28)
    const extraLength = cd.readUInt16LE(offset + 30)
    const commentLength = cd.readUInt16LE(offset + 32)
    const externalAttributes = cd.readUInt32LE(offset + 38)
    let localOffset = cd.readUInt32LE(offset + 42)
    const name = cd.toString(flags & 0x800 ? 'utf8' : 'latin1', offset + 46, offset + 46 + nameLength)
    const extra = cd.subarray(offset + 46 + nameLength, offset + 46 + nameLength + extraLength)
    const wide = []
    if (size === 0xffffffff) wide.push('size')
    if (compressedSize === 0xffffffff) wide.push('compressedSize')
    if (localOffset === 0xffffffff) wide.push('localOffset')
    if (wide.length) {
      const values = zip64Extra(extra, wide)
      size = values.size ?? size
      compressedSize = values.compressedSize ?? compressedSize
      localOffset = values.localOffset ?? localOffset
    }
    entries.push({
      name,
      // Info-ZIP/ditto 标记 madeBy=3；p7zip 用 0x8000 扩展位，两者都把 mode 放在高 16 位。
      unixMode:
        madeBy === 3 || (externalAttributes & 0x8000 && externalAttributes >>> 16)
          ? externalAttributes >>> 16
          : null,
      method,
      flags,
      size,
      compressedSize,
      localOffset
    })
    offset += 46 + nameLength + extraLength + commentLength
  }
  return entries
}

function readZipEntry(fd, entry) {
  const header = readAt(fd, entry.localOffset, 30)
  if (header.readUInt32LE(0) !== 0x04034b50) {
    fail(`corrupt zip local header for ${entry.name}`)
  }
  const dataAt = entry.localOffset + 30 + header.readUInt16LE(26) + header.readUInt16LE(28)
  const raw = readAt(fd, dataAt, entry.compressedSize)
  if (entry.flags & 0x1) {
    fail(`${entry.name} is encrypted in the zip`)
  }
  if (entry.method !== 0 && entry.method !== 8) {
    fail(`${entry.name} uses unsupported zip method ${entry.method}`)
  }
  const data = entry.method === 0 ? raw : inflateRawSync(raw)
  if (data.length !== entry.size) {
    fail(`${entry.name} size mismatch in zip`)
  }
  return data
}

/** 更新 ZIP 里必须恰好有一个 <App>.app/Contents/MacOS/roan-provider-exec 常规可执行文件，架构正确。 */
function verifyZipHelper(zipPath, { arch, expectedSha256 } = {}) {
  const fd = openSync(zipPath, 'r')
  try {
    const entries = listZipEntries(fd, fstatSync(fd).size)
    const suffix = `.app/Contents/MacOS/${HELPER}`
    const matches = entries.filter(
      (entry) => entry.name.endsWith(suffix) && !entry.name.startsWith('__MACOSX/')
    )
    if (matches.length !== 1) {
      fail(`${zipPath}: expected exactly one *${suffix}, found ${matches.length}`)
    }
    const [entry] = matches
    const appRoot = entry.name.slice(0, -`/Contents/MacOS/${HELPER}`.length)
    if (appRoot.includes('/')) {
      fail(`${zipPath}: ${entry.name} is not at the top-level app bundle`)
    }
    if (entry.unixMode === null) {
      fail(`${zipPath}: ${entry.name} has no unix mode; the updater would extract it non-executable`)
    }
    if ((entry.unixMode & 0o170000) !== 0o100000) {
      fail(`${zipPath}: ${entry.name} is not a regular file in the zip`)
    }
    if ((entry.unixMode & 0o111) !== 0o111) {
      fail(`${zipPath}: ${entry.name} is not executable in the zip`)
    }
    const data = readZipEntry(fd, entry)
    const problem = binaryArchProblem(data, 'darwin', normalizeArch(arch))
    if (problem) {
      fail(`${zipPath}: ${entry.name} ${problem}`)
    }
    const digest = sha256(data)
    if (expectedSha256 && digest !== expectedSha256) {
      fail(`${zipPath}: ${entry.name} differs from the signed app's helper`)
    }
    return { entry: entry.name, sha256: digest }
  } finally {
    closeSync(fd)
  }
}

// ---- DMG（只有 macOS 主机能挂载） ----

function verifyDmgHelper(dmgPath, { arch, expectedSha256, run = spawnSync, productFilename } = {}) {
  const mountPoint = mkdtempSync(join(tmpdir(), 'roan-dmg-verify-'))
  const attach = run(
    'hdiutil',
    ['attach', '-nobrowse', '-readonly', '-noautoopen', '-mountpoint', mountPoint, dmgPath],
    { encoding: 'utf8' }
  )
  if (attach.error || attach.status !== 0) {
    rmSync(mountPoint, { recursive: true, force: true })
    fail(`cannot mount ${dmgPath}: ${attach.error?.message ?? attach.stderr}`)
  }
  try {
    const apps = readdirSync(mountPoint).filter((name) => name.endsWith('.app'))
    if (apps.length !== 1) {
      fail(`${dmgPath}: expected one .app at the DMG root, found ${apps.length}`)
    }
    const appPath = join(mountPoint, apps[0])
    const digest = verifyHelperFile(join(appPath, 'Contents', 'MacOS', HELPER), {
      arch,
      label: dmgPath
    })
    if (expectedSha256 && digest !== expectedSha256) {
      fail(`${dmgPath}: helper differs from the signed app's helper`)
    }
    verifyHelperSignature(appPath, { run, productFilename })
    return { app: apps[0], sha256: digest }
  } finally {
    const detach = run('hdiutil', ['detach', mountPoint], { encoding: 'utf8' })
    if (detach.status !== 0) {
      run('hdiutil', ['detach', '-force', mountPoint], { encoding: 'utf8' })
    }
    rmSync(mountPoint, { recursive: true, force: true })
  }
}

// ---- electron-builder 钩子组合 ----

function resolveHook(hook, root) {
  if (typeof hook !== 'string') {
    return hook
  }
  const loaded = require(resolve(root, hook))
  return loaded.default ?? loaded
}

function artifactArch(context) {
  const fromName = /-mac-(arm64|x64)\.(?:zip|dmg)$/.exec(context.file ?? '')?.[1]
  return fromName ?? normalizeArch(context.arch)
}

/**
 * 在不改动原配置任何字段语义的前提下追加 helper 打包与校验；原版 afterPack 会改写签名，须先比对构建摘要。
 * 原版 beforePack 已按目标架构构建，不重复编译。
 */
function withRoanProviderExec(config, deps = {}) {
  const root = deps.root ?? IDE_ROOT
  const ensure = deps.ensureBundledProviderExec ?? ensureBundledProviderExec
  const run = deps.run ?? spawnSync
  const hostPlatform = deps.hostPlatform ?? process.platform
  const builtDigests = new Map()
  const signedDigests = new Map()
  const original = {
    beforePack: resolveHook(config.beforePack, root),
    afterPack: resolveHook(config.afterPack, root),
    afterSign: resolveHook(config.afterSign, root),
    artifactBuildCompleted: resolveHook(config.artifactBuildCompleted, root)
  }
  const mac = config.mac ?? {}
  const extraFiles = [...(mac.extraFiles ?? [])]
  if (!extraFiles.some((item) => typeof item === 'object' && item.to === MAC_EXTRA_FILE.to)) {
    extraFiles.push({ ...MAC_EXTRA_FILE })
  }
  return {
    ...config,
    mac: { ...mac, extraFiles },
    beforePack: async (context) => {
      await original.beforePack?.(context)
      if (context.electronPlatformName !== 'darwin') {
        return
      }
      const arch = normalizeArch(context.arch)
      if (!deps.upstreamBuildsProviderExec) ensure('darwin', context.arch, root)
      builtDigests.set(arch, verifyHelperFile(builtHelperPath(arch, root), { arch, label: 'build output' }))
    },
    afterPack: async (context) => {
      if (context.electronPlatformName !== 'darwin') {
        return original.afterPack?.(context)
      }
      const arch = normalizeArch(context.arch)
      const appPath = macAppPath(context)
      const resourcesDir = join(appPath, 'Contents', 'Resources')
      const helper = finalizePackagedProviderExec(resourcesDir, 'darwin')
      const digest = verifyHelperFile(helper, { arch, label: appPath })
      const built = builtDigests.get(arch)
      if (!built) {
        fail(`${appPath}: no ${arch} helper was built in beforePack`)
      }
      if (digest !== built) {
        fail(`${helper} differs from the ${arch} build output`)
      }
      console.log(`${LOG} ${arch}: ${helper} ok (${digest.slice(0, 12)})`)
      await original.afterPack?.(context)
    },
    afterSign: async (context) => {
      await original.afterSign?.(context)
      if (context.electronPlatformName !== 'darwin') {
        return
      }
      const arch = normalizeArch(context.arch)
      const appPath = macAppPath(context)
      const helper = join(appPath, 'Contents', 'MacOS', HELPER)
      signedDigests.set(arch, verifyHelperFile(helper, { arch, label: appPath }))
      if (hostPlatform === 'darwin') {
        verifyHelperSignature(appPath, {
          run,
          productFilename: context.packager.appInfo.productFilename
        })
      }
    },
    artifactBuildCompleted: async (context) => {
      await original.artifactBuildCompleted?.(context)
      const file = context.file ?? ''
      const isMacZip = /-mac-(arm64|x64)\.zip$/.test(file)
      const isMacDmg = /\.dmg$/.test(file)
      if (!isMacZip && !isMacDmg) {
        return
      }
      const arch = artifactArch(context)
      const expectedSha256 = signedDigests.get(arch)
      if (isMacZip) {
        const result = verifyZipHelper(file, { arch, expectedSha256 })
        console.log(`${LOG} ${basename(file)}: ${result.entry} ok`)
      } else if (hostPlatform === 'darwin') {
        const productFilename = context.packager?.appInfo?.productFilename
        verifyDmgHelper(file, { arch, expectedSha256, run, productFilename })
        console.log(`${LOG} ${basename(file)}: helper ok`)
      } else {
        console.log(`${LOG} ${basename(file)}: DMG can only be mounted on macOS; skipped`)
      }
    }
  }
}

module.exports = {
  HELPER,
  MAC_EXTRA_FILE,
  binaryArchProblem,
  codesignInfo,
  listZipEntries,
  normalizeArch,
  verifyDmgHelper,
  verifyHelperFile,
  verifyHelperSignature,
  verifyZipHelper,
  withRoanProviderExec
}
