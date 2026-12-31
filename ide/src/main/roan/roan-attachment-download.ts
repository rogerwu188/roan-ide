import { translateMain } from '../i18n/main-translate'
import { createHash, randomBytes } from 'node:crypto'
import { constants, createWriteStream } from 'node:fs'
import { copyFile, link, rename, unlink } from 'node:fs/promises'
import { basename, dirname, extname, join } from 'node:path'
import { Readable } from 'node:stream'
import { pipeline } from 'node:stream/promises'
import type { ReadableStream as WebReadableStream } from 'node:stream/web'
import { DOWNLOAD_TIMEOUT_MS, type Failure, fail } from './roan-attachment-identity'

export type SaveDialog = (defaultName: string) => Promise<string | undefined>

export type Downloads = { directory: string; saved: (file: string) => void }

export function downloadName(name: string): string {
  const safe = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/i.test(name) ? `_${name}` : name
  const extension = extname(safe)
  let stem = basename(safe, extension)
  if (Buffer.byteLength(extension) > 100) {
    return 'output'
  }
  while (Buffer.byteLength(stem + extension) > 220) {
    stem = Array.from(stem).slice(0, -1).join('')
  }
  return stem + extension
}

async function publishDownload(temp: string, target: string): Promise<string> {
  const ext = extname(target)
  const stem = basename(target, ext)
  for (let n = 0; n < 10000; n++) {
    const path = n === 0 ? target : join(dirname(target), `${stem} (${n})${ext}`)
    try {
      // Publish only verified bytes, without replacing a simultaneous download or a symlink.
      try {
        await link(temp, path)
      } catch (error) {
        if (
          !['EPERM', 'ENOTSUP', 'EOPNOTSUPP', 'ENOSYS'].includes(
            (error as NodeJS.ErrnoException).code ?? ''
          )
        ) {
          throw error
        }
        await copyFile(temp, path, constants.COPYFILE_EXCL)
      }
      await unlink(temp).catch(() => undefined)
      return path
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'EEXIST') {
        throw error
      }
    }
  }
  throw new Error('No unused download name')
}

type DownloadOutcome =
  | { ok: true; path: string }
  | { ok: false; expired: boolean; failure?: Failure }

class DownloadMismatch extends Error {}
class DownloadInterrupted extends Error {}

export async function downloadTo(
  url: string,
  target: string,
  expect: { size?: number; sha256?: string },
  exclusive: boolean
): Promise<DownloadOutcome> {
  let res: Response
  try {
    res = await fetch(url, {
      method: 'GET',
      redirect: 'error',
      credentials: 'omit',
      signal: AbortSignal.timeout(DOWNLOAD_TIMEOUT_MS)
    })
  } catch {
    return { ok: false, expired: true }
  }
  if (!res.ok || !res.body) {
    await res.body?.cancel().catch(() => undefined)
    return { ok: false, expired: res.status === 403 || res.status === 404 || res.status === 410 }
  }
  const temp = join(dirname(target), `.roan-${randomBytes(12).toString('hex')}.part`)
  const hash = createHash('sha256')
  const limit = typeof expect.size === 'number' && expect.size >= 0 ? expect.size : undefined
  let written = 0
  const source = Readable.fromWeb(res.body as unknown as WebReadableStream<Uint8Array>)
  async function* checked(chunks: AsyncIterable<Buffer>): AsyncGenerator<Buffer> {
    const iterator = chunks[Symbol.asyncIterator]()
    for (;;) {
      let next: IteratorResult<Buffer>
      try {
        next = await iterator.next()
      } catch {
        throw new DownloadInterrupted()
      }
      if (next.done) {
        return
      }
      written += next.value.byteLength
      if (limit !== undefined && written > limit) {
        throw new DownloadMismatch()
      }
      hash.update(next.value)
      yield next.value
    }
  }
  try {
    await pipeline(source, checked, createWriteStream(temp, { flags: 'wx', mode: 0o600 }))
    const sha = typeof expect.sha256 === 'string' ? expect.sha256.toLowerCase() : ''
    if (
      (limit !== undefined && written !== limit) ||
      (/^[0-9a-f]{64}$/.test(sha) && hash.digest('hex') !== sha)
    ) {
      throw new DownloadMismatch()
    }
    if (exclusive) {
      return { ok: true, path: await publishDownload(temp, target) }
    }
    await rename(temp, target)
    return { ok: true, path: target }
  } catch (error) {
    await unlink(temp).catch(() => undefined)
    if (error instanceof DownloadInterrupted) {
      return { ok: false, expired: true }
    }
    if (error instanceof DownloadMismatch) {
      return {
        ok: false,
        expired: false,
        failure: fail(
          'DOWNLOAD_MISMATCH',
          translateMain(
            'roan.downloadDoesntMatchTheFileRecordNothingWas',
            'Download doesn’t match the file record. Nothing was saved.'
          )
        )
      }
    }
    return {
      ok: false,
      expired: false,
      failure: fail(
        'SAVE_FAILED',
        translateMain(
          'roan.cantWriteHereChooseAnotherLocation',
          'Can’t write here. Choose another location.'
        )
      )
    }
  }
}
