import { createHash } from 'node:crypto'
import { createReadStream, existsSync } from 'node:fs'
import { access, readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { z } from 'zod'
import {
  ROAND_MOBILE_WEB_MANIFEST,
  ROAND_SERVER_TARGET_FILENAME,
  ROAND_VERSION,
  roandArtifactFilenames,
  roandMobileWebAssetFilenames
} from '../../../shared/remote-runtime/roand-distribution/roand-artifacts'
import { roandStandaloneArtifactFilenames } from '../../../shared/remote-runtime/roand-distribution/roand-standalone-artifacts'
import {
  COMPAT_SERVER_TARGETS,
  SERVER_TARGETS
} from '../../../shared/node-runtime/node-runtime-pin'
import { roandAgentBrowserNativeName } from '../../../shared/remote-runtime/roand-distribution/roand-agent-browser-name'

/** Hash installed bytes in the build's order; a version marker is not proof of delivery. */
export async function readRoandArtifactIdentity(directory: string): Promise<string> {
  const hash = createHash('sha256')
  for (const filename of await listRoandArtifactFilenames(directory)) {
    for await (const chunk of createReadStream(join(directory, filename))) {
      hash.update(chunk)
    }
  }
  return `${ROAND_VERSION}+${hash.digest('hex').slice(0, 12)}`
}

/** The installed files the artifact identity covers, in the build's order. */
export async function listRoandArtifactFilenames(directory: string): Promise<string[]> {
  const pathExists = (filename: string): Promise<boolean> =>
    access(join(directory, filename)).then(
      () => true,
      () => false
    )
  const standaloneBin = (await pathExists('roand.exe'))
    ? 'roand.exe'
    : (await pathExists('roand'))
      ? 'roand'
      : null
  if (standaloneBin) {
    if (await pathExists(ROAND_SERVER_TARGET_FILENAME)) {
      const target = z
        .enum([...SERVER_TARGETS, ...COMPAT_SERVER_TARGETS])
        .parse((await readFile(join(directory, ROAND_SERVER_TARGET_FILENAME), 'utf8')).trim())
      const platform = target.startsWith('win32-')
        ? 'win32'
        : target.startsWith('darwin-')
          ? 'darwin'
          : 'linux'
      const browser = roandAgentBrowserNativeName(
        platform,
        target.split('-')[1] ?? '',
        target.endsWith('-musl') ? 'musl' : 'glibc'
      )
      const mobileWebAssets = (await pathExists(ROAND_MOBILE_WEB_MANIFEST))
        ? roandMobileWebAssetFilenames(
            await readFile(join(directory, ROAND_MOBILE_WEB_MANIFEST), 'utf8')
          )
        : null
      const filenames = roandStandaloneArtifactFilenames(target, mobileWebAssets)
      if (await pathExists(browser)) {
        filenames.push(browser)
      }
      return filenames
    }
    const exeSuffix = standaloneBin.endsWith('.exe') ? '.exe' : ''
    const candidates = [
      standaloneBin,
      `bin/roan-terminal-host${exeSuffix}`,
      `bin/roan-sidecar${exeSuffix}`
    ]
    const present = await Promise.all(candidates.map(pathExists))
    return candidates.filter((_, index) => present[index])
  }
  const target = z
    .enum([...SERVER_TARGETS, ...COMPAT_SERVER_TARGETS])
    .parse((await readFile(join(directory, ROAND_SERVER_TARGET_FILENAME), 'utf8')).trim())
  const platform = target.startsWith('win32-')
    ? 'win32'
    : target.startsWith('darwin-')
      ? 'darwin'
      : 'linux'
  const browser = roandAgentBrowserNativeName(
    platform,
    target.split('-')[1] ?? '',
    target.endsWith('-musl') ? 'musl' : 'glibc'
  )
  const filenames = roandArtifactFilenames(
    target,
    roandMobileWebAssetFilenames(await readFile(join(directory, ROAND_MOBILE_WEB_MANIFEST), 'utf8'))
  )
  if (existsSync(join(directory, browser))) {
    filenames.push(browser)
  }
  return filenames
}
