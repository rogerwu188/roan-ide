#!/usr/bin/env node
// 复验已出包的 ROAN IDE：.app 目录 / 更新 ZIP / DMG（仅 macOS）里的 Contents/MacOS/roan-provider-exec。
// 离线签名流程签完后加 --require-signed：主程序未签名或 helper 签名与主程序不一致都会失败。
// 用法：node config/scripts/roan-packaging/verify-roan-provider-exec.mjs <ROAN IDE.app|*.zip|*.dmg>... [--arch arm64|x64] [--require-signed]
import { createRequire } from 'node:module'
import { join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

const require = createRequire(import.meta.url)
const packaging = require(resolve(import.meta.dirname, '../../roan-provider-exec-packaging.cjs'))

export function verifyArtifact(path, { arch, requireSigned = false, platform = process.platform } = {}) {
  const inferred = arch ?? /-mac-(arm64|x64)\.(?:zip|dmg)$/.exec(path)?.[1]
  if (!inferred) {
    throw new Error(`${path}: pass --arch arm64|x64`)
  }
  if (path.endsWith('.zip')) {
    if (requireSigned) {
      throw new Error(`${path}: signatures are checked on the .app or .dmg, not inside the zip`)
    }
    return packaging.verifyZipHelper(path, { arch: inferred })
  }
  if (platform !== 'darwin') {
    if (path.endsWith('.dmg') || requireSigned) {
      throw new Error(`${path}: DMG mounting and codesign checks need a macOS host`)
    }
    return {
      sha256: packaging.verifyHelperFile(join(path, 'Contents', 'MacOS', packaging.HELPER), {
        arch: inferred,
        label: path
      })
    }
  }
  if (path.endsWith('.dmg')) {
    return packaging.verifyDmgHelper(path, { arch: inferred })
  }
  const sha256 = packaging.verifyHelperFile(join(path, 'Contents', 'MacOS', packaging.HELPER), {
    arch: inferred,
    label: path
  })
  const signed = packaging.verifyHelperSignature(path)
  if (requireSigned && !signed) {
    throw new Error(`${path}: the app is not signed`)
  }
  return { sha256, signed }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const argv = process.argv.slice(2)
  const archIndex = argv.indexOf('--arch')
  const arch = archIndex === -1 ? undefined : argv[archIndex + 1]
  const requireSigned = argv.includes('--require-signed')
  const paths = argv.filter(
    (arg, i) => !arg.startsWith('--') && (archIndex === -1 || i !== archIndex + 1)
  )
  if (paths.length === 0) {
    console.error('usage: verify-roan-provider-exec.mjs <app|zip|dmg>... [--arch arm64|x64] [--require-signed]')
    process.exit(64)
  }
  let failed = false
  for (const path of paths) {
    try {
      const result = verifyArtifact(resolve(path), { arch, requireSigned })
      console.log(`ok ${path} ${JSON.stringify(result)}`)
    } catch (error) {
      failed = true
      console.error(`FAIL ${error.message}`)
    }
  }
  process.exitCode = failed ? 1 : 0
}
