import { translateMain } from '../i18n/main-translate'
import { createHash, randomBytes } from 'node:crypto'
import { constants } from 'node:fs'
import { copyFile, link, open, unlink } from 'node:fs/promises'
import { basename, dirname, extname, join } from 'node:path'
import { fileIdentity, matchesPart, partPath, type DownloadJob } from './roan-download-journal'
import { type Failure, fail } from './roan-attachment-identity'
import {
  DownloadMismatch,
  DownloadUnavailable,
  receiveFile,
  type DownloadSource
} from './roan-range-download'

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

export async function downloadTo(
  source: DownloadSource,
  target: string,
  current: () => Promise<boolean>,
  job?: DownloadJob,
  name = basename(target)
): Promise<DownloadOutcome> {
  const previous = job?.previous
  const nonce = previous?.nonce ?? randomBytes(12).toString('hex')
  let temp = ''
  let identity = previous?.identity
  let recorded = !!previous
  let keep = false
  try {
    job?.signal.throwIfAborted()
    temp = partPath(target, nonce)
    if (previous && !(await matchesPart(temp, previous.identity))) {
      throw new DownloadMismatch()
    }
    const file = await open(temp, previous ? 'r+' : 'wx+', 0o600)
    try {
      const stat = await file.stat({ bigint: true })
      const fingerprint = fileIdentity(stat)
      if (previous && (fingerprint !== previous.identity || !stat.isFile() || stat.nlink !== 1n)) {
        throw new DownloadMismatch()
      }
      identity = fingerprint
      const { size, sha256 } = source
      const completed = new Set(previous?.completed)
      if (job && size != null && sha256) {
        const commit = () =>
          job.save({
            name,
            size,
            sha256,
            target,
            nonce,
            identity: fingerprint,
            completed: [...completed]
          })
        if (!previous) {
          await commit()
          recorded = true
        }
        source = { ...source, resume: { completed, commit } }
      }
      const length = await receiveFile(
        { ...source, signal: job?.signal },
        async (offset, bytes) => {
          let written = 0
          while (written < bytes.length) {
            const result = await file.write(
              bytes,
              written,
              bytes.length - written,
              offset + written
            )
            if (!result.bytesWritten) {
              throw new Error('Short write')
            }
            written += result.bytesWritten
          }
        }
      )
      await file.truncate(length)
      if (source.sha256) {
        const hash = createHash('sha256')
        for await (const bytes of file.createReadStream({ autoClose: false, start: 0 })) {
          job?.signal.throwIfAborted()
          hash.update(bytes)
        }
        if (hash.digest('hex') !== source.sha256.toLowerCase()) {
          throw new DownloadMismatch()
        }
      }
    } finally {
      await file.close()
    }
    if (!(await current())) {
      return {
        ok: false,
        expired: false,
        failure: fail(
          'ROAN_ACCOUNT_CHANGED',
          translateMain('roan.accountChangedReopenTheTask', 'Account changed. Reopen the task.')
        )
      }
    }
    if (!(await matchesPart(temp, identity))) {
      throw new DownloadMismatch()
    }
    job?.signal.throwIfAborted()
    return { ok: true, path: await publishDownload(temp, target) }
  } catch (error) {
    if (job?.signal.aborted) {
      return {
        ok: false,
        expired: false,
        failure: fail('CANCELLED', translateMain('roan.saveCanceled', 'Save canceled'))
      }
    }
    if (['ENOSPC', 'EDQUOT'].includes((error as NodeJS.ErrnoException).code ?? '')) {
      keep = recorded
      return {
        ok: false,
        expired: false,
        failure: fail(
          'DISK_FULL',
          translateMain('roan.downloadDiskFull', 'Free up disk space and try again.')
        )
      }
    }
    if (error instanceof DownloadUnavailable) {
      keep = recorded && ![401, 403, 404, 410].includes(error.status)
      if (previous && !keep) {
        return { ok: false, expired: false, failure: downloadChanged() }
      }
      return { ok: false, expired: true }
    }
    if (error instanceof DownloadMismatch) {
      if (previous) {
        return { ok: false, expired: false, failure: downloadChanged() }
      }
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
  } finally {
    if (!keep) {
      if (recorded) {
        await job?.discard()
      } else if (identity && (await matchesPart(temp, identity, true))) {
        await unlink(temp).catch(() => undefined)
      }
    }
  }
}

export function downloadChanged() {
  return fail(
    'DOWNLOAD_CHANGED',
    translateMain('roan.downloadChanged', 'The file changed or expired. Download it again.')
  )
}
