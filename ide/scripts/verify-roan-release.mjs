// 在 ide/ 下运行 node scripts/verify-roan-release.mjs <解压到同一目录的两平台产物>
// 仅核对本地文件与更新清单的一致性。签名、实际架构和安装测试另行验收。
import { createHash } from 'node:crypto'
import { createReadStream } from 'node:fs'
import { lstat, readFile, realpath } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import { valid } from 'semver'
import { parseDocument } from 'yaml'

async function regularFile(root, name) {
  const path = join(root, name)
  const stat = await lstat(path)
  if (!stat.isFile() || dirname(await realpath(path)) !== root) {
    throw new Error(`${name} 必须是产物目录内的普通文件，不允许链接`)
  }
  return { path, size: stat.size }
}

async function readManifest(root, name) {
  const { path, size } = await regularFile(root, name)
  if (size > 256 * 1024) {
    throw new Error(`${name} 超出 256 KiB 限制`)
  }
  const source = await readFile(path, 'utf8')
  try {
    const doc = parseDocument(source, { logLevel: 'silent' })
    if (!doc.errors.length && !doc.warnings.length) {
      return doc.toJS({ maxAliasCount: 0 })
    }
  } catch {
    // YAML 解析异常可能包含原始清单片段，不输出其内容。
  }
  throw new Error(`${name} 更新清单格式无效`)
}

async function verifyManifest(root, name, version, expected, extension) {
  const manifest = await readManifest(root, name)
  if (manifest?.version !== version) {
    throw new Error(`${name} 版本与 ROAN_VERSION ${version} 不一致`)
  }
  if (!Array.isArray(manifest.files) || manifest.packages !== undefined) {
    throw new Error(`${name} 需要标准的 files 列表`)
  }
  const entries = new Map()
  for (const entry of manifest.files) {
    if (!expected.includes(entry?.url) || entries.has(entry.url)) {
      throw new Error(`${name} 存在重复或不符合当前版本、平台和架构的文件路径`)
    }
    entries.set(entry.url, entry)
  }
  const missing = expected.filter((file) => !entries.has(file))
  if (missing.length) {
    throw new Error(`${name} 缺少 ${missing.join('、')}`)
  }
  // electron-builder 同时写入旧版更新器使用的 path 和 sha512。
  if (manifest.path !== undefined || manifest.sha512 !== undefined) {
    const legacy = entries.get(manifest.path)
    if (!legacy || !legacy.url.endsWith(extension) || legacy.sha512 !== manifest.sha512) {
      throw new Error(`${name} 的 path 或 sha512 与对应更新包不符`)
    }
  }
  // 只从本地版本号推导文件名，绝不把清单中的 URL 拼入路径。
  for (const file of expected) {
    const entry = entries.get(file)
    const { path, size } = await regularFile(root, file)
    if (size === 0 || size !== entry.size) {
      throw new Error(`${file} 文件大小与 ${name} 不符或为空`)
    }
    const hash = createHash('sha512')
    for await (const chunk of createReadStream(path)) {
      hash.update(chunk)
    }
    if (hash.digest('base64') !== entry.sha512) {
      throw new Error(`${file} SHA-512 与 ${name} 不符`)
    }
    console.log(`通过  ${file}  ${size} 字节`)
  }
}

async function main() {
  if (process.argv.length !== 3 || !process.argv[2]) {
    throw new Error('请运行 node scripts/verify-roan-release.mjs <产物目录>')
  }
  const root = await realpath(process.argv[2])
  const version = (await readFile(new URL('../ROAN_VERSION', import.meta.url), 'utf8')).trim()
  if (!valid(version)) {
    throw new Error('ROAN_VERSION 格式无效')
  }
  const prefix = `ROAN-IDE-${version}`
  const mac = ['arm64', 'x64'].flatMap((arch) => [
    `${prefix}-mac-${arch}.zip`,
    `${prefix}-mac-${arch}.dmg`
  ])
  await verifyManifest(root, 'latest-mac.yml', version, mac, '.zip')
  await verifyManifest(root, 'latest.yml', version, [`${prefix}-win-x64.exe`], '.exe')
  console.log(`ROAN IDE ${version} 的两份清单与 5 个安装及更新文件一致。`)
}

main().catch((error) => {
  console.error(`验收失败  ${error.message}`)
  process.exitCode = 1
})
