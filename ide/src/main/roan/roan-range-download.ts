import { transferProgress } from './roan-transfer-progress'
import { createHash } from 'node:crypto'
import { scheduleParts, idleTimeout, retryDelay, retryWait, withTransferSlot } from './roan-network'

export type DownloadSource = {
  url: string
  size?: number
  sha256?: string
  refresh?: () => Promise<string | undefined>
  authorization?: string
  signal?: AbortSignal
  resume?: {
    completed: Set<number>
    commit: () => Promise<void>
  }
}

export class DownloadMismatch extends Error {}
export class DownloadUnavailable extends Error {
  constructor(readonly status = 0) {
    super('Download unavailable')
  }
}
class UnsupportedRange extends Error {}
class Interrupted extends Error {}

type Write = (offset: number, bytes: Uint8Array) => Promise<void>
const MiB = 1024 * 1024

function validateSize(source: DownloadSource, max: number) {
  if (
    source.size != null &&
    (!Number.isSafeInteger(source.size) || source.size < 0 || source.size > max)
  ) {
    throw new DownloadMismatch()
  }
  if (
    source.sha256 != null &&
    (typeof source.sha256 !== 'string' || !/^[a-f0-9]{64}$/i.test(source.sha256))
  ) {
    throw new DownloadMismatch()
  }
}

export async function receiveFile(
  source: DownloadSource,
  write: Write,
  max = Number.MAX_SAFE_INTEGER
) {
  validateSize(source, max)
  const { size } = source
  const progress = transferProgress(false)
  let url = source.url
  let refreshing: Promise<string | undefined> | undefined
  let generation = 0
  let transferred = 0
  let etag: string | null = null
  let fallback = false
  let confirmed = false
  const split = size != null && size >= MiB
  const step = split ? (size >= 8 * MiB ? 2 * MiB : MiB / 4) : (size ?? max)
  const { resume } = source
  const resuming = !!resume?.completed.size
  if (resuming) {
    for (const start of resume.completed) {
      if (size == null || start < 0 || start >= size || start % step !== 0) {
        throw new DownloadMismatch()
      }
      transferred += Math.min(step, size - start)
    }
    confirmed = true
  }
  progress?.(transferred, size)

  async function read(start: number, end: number, ready: () => void, signal: AbortSignal) {
    if (source.signal) {
      signal = AbortSignal.any([signal, source.signal])
    }
    signal.throwIfAborted()
    if (!fallback && resume?.completed.has(start)) {
      ready()
      return
    }
    let offset = start
    let failures = 0
    let renewals = 0
    for (;;) {
      const epoch = generation
      const before = offset
      const ranged = !fallback && (split || offset > 0)
      try {
        await withTransferSlot(async () => {
          signal.throwIfAborted()
          const idle = idleTimeout(signal)
          const headers: Record<string, string> = { 'Accept-Encoding': 'identity' }
          if (source.authorization) {
            headers.Authorization = source.authorization
          }
          if (ranged) {
            headers.Range = `bytes=${offset}-${size == null ? '' : end - 1}`
          }
          let response: Response | undefined
          let reader: ReadableStreamDefaultReader<Uint8Array> | undefined
          try {
            idle.start()
            response = await fetch(url, {
              method: 'GET',
              headers,
              credentials: 'omit',
              redirect: 'error',
              signal: idle.signal
            }).catch((cause) => {
              throw new Interrupted('Request failed', { cause })
            })
            if (ranged && [400, 416, 501].includes(response.status)) {
              throw new UnsupportedRange()
            }
            if (![200, 206].includes(response.status) || !response.body) {
              throw new DownloadUnavailable(response.status)
            }
            const partial = response.status === 206
            if (partial) {
              const range = response.headers.get('content-range')
              if (
                !ranged ||
                size == null ||
                range !== `bytes ${offset}-${end - 1}/${size}` ||
                !['identity', null].includes(response.headers.get('content-encoding'))
              ) {
                throw new DownloadMismatch()
              }
              const tag = response.headers.get('etag')
              if (etag && tag !== etag) {
                throw new DownloadMismatch()
              }
              if (!source.sha256 && (!tag || tag.startsWith('W/'))) {
                throw new UnsupportedRange()
              }
              etag = tag
              confirmed = true
              ready()
            } else if (ranged) {
              if (confirmed || offset !== 0) {
                throw new UnsupportedRange()
              }
              // Use the full response directly if the store ignored the probe.
              fallback = true
              end = size ?? max
            }
            reader = response.body.getReader()
            for (;;) {
              const chunk = await reader.read().catch((cause) => {
                throw new Interrupted('Read failed', { cause })
              })
              if (chunk.done) {
                break
              }
              if (!chunk.value.byteLength) {
                continue
              }
              idle.stop()
              renewals = 0
              if (offset + chunk.value.byteLength > end) {
                throw new DownloadMismatch()
              }
              await write(offset, chunk.value)
              offset += chunk.value.byteLength
              transferred += chunk.value.byteLength
              progress?.(transferred, size)
              idle.start()
            }
            if (size != null && offset !== end) {
              if (partial) {
                throw new Interrupted()
              }
              throw new DownloadMismatch()
            }
          } finally {
            idle.stop()
            await (reader ?? response?.body)?.cancel().catch(() => undefined)
          }
        })
        break
      } catch (error) {
        signal.throwIfAborted()
        if (error instanceof DownloadUnavailable && [401, 403, 404, 410].includes(error.status)) {
          if (!source.refresh || ++renewals > 1) {
            throw error
          }
          if (epoch === generation) {
            refreshing ??= source.refresh()
            const fresh = await refreshing
            if (!fresh) {
              throw error
            }
            if (epoch === generation) {
              url = fresh
              refreshing = undefined
              generation++
            }
          }
          continue
        }
        if (
          !(error instanceof Interrupted) &&
          !(
            error instanceof DownloadUnavailable &&
            (error.status === 408 || error.status === 429 || error.status >= 500)
          )
        ) {
          throw error
        }
        if (offset > before && !fallback && size != null && (split || source.sha256)) {
          failures = 0
        }
        if (size != null && offset === end && offset > before) {
          break
        }
        if (fallback || size == null || (!split && !source.sha256)) {
          transferred -= offset - start
          offset = start
        }
        const delay = retryDelay(++failures, error.cause)
        if (!delay) {
          throw new DownloadUnavailable()
        }
        progress?.(transferred, size, error instanceof Interrupted)
        await retryWait(delay, signal)
      }
    }
    if (resume && size) {
      // A full GET covers every range, including the single range of a small file.
      for (let part = start; part < end; part += step) {
        resume.completed.add(part)
      }
      await resume.commit()
    }
  }
  try {
    await scheduleParts(size ?? max, step, read)
  } catch (error) {
    if (!(error instanceof UnsupportedRange)) {
      throw error
    }
    if (resuming) {
      throw new DownloadMismatch()
    }
    fallback = true
    transferred = 0
    await read(0, size ?? max, () => {}, new AbortController().signal)
  }
  if (size != null && transferred !== size) {
    throw new DownloadMismatch()
  }
  return transferred
}

export async function downloadBytes(source: DownloadSource, max: number) {
  validateSize(source, max)
  const buffer = source.size == null ? undefined : new Uint8Array(source.size)
  const chunks: Uint8Array[] = []
  const length = await receiveFile(
    source,
    async (offset, data) => {
      if (buffer) {
        buffer.set(data, offset)
      } else {
        if (!offset) {
          chunks.length = 0
        }
        chunks.push(data)
      }
    },
    max
  )
  const bytes = buffer ?? new Uint8Array(Buffer.concat(chunks, length))
  if (
    source.sha256 &&
    createHash('sha256').update(bytes).digest('hex') !== source.sha256.toLowerCase()
  ) {
    throw new DownloadMismatch()
  }
  return bytes
}
