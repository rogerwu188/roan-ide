import {
  retryDelay,
  retryWait,
  withTransferSlot,
  idleTimeout,
  UPLOAD_CONFIRMATION_MS
} from './roan-network'
import { translateMain } from '../i18n/main-translate'
import { isTransferUrl } from '../../shared/roan/transfer-url'
import { attachmentPartUrls, type RoanAttachmentView } from './roan-client'
import {
  MIME_RE,
  type Credential,
  type Failure,
  fail,
  storageUnreachable,
  fromResponse
} from './roan-attachment-identity'

// down: storage gave no answer or a 5xx, as opposed to refusing this particular upload.
type PutOutcome =
  | { ok: true; etag: string }
  | { ok: false; retryable: boolean; expired: boolean; down: boolean; cause?: unknown }

/** 直传一段字节到签发地址：不带 Authorization，不跟随跳转，只透传调度中心给的 Content-Type。 */
async function putToStorage(
  url: string,
  body: Uint8Array<ArrayBuffer>,
  headers: Record<string, string> | undefined
): Promise<PutOutcome> {
  const sent: Record<string, string> = {}
  const type = headers && (headers['Content-Type'] ?? headers['content-type'])
  if (typeof type === 'string' && MIME_RE.test(type)) {
    sent['Content-Type'] = type
  }
  const idle = idleTimeout()
  try {
    let offset = 0
    const stream = body.length > 64 * 1024
    idle.start(stream ? undefined : UPLOAD_CONFIRMATION_MS)
    if (stream) {
      sent['Content-Length'] = String(body.length)
    }
    const options: RequestInit & { duplex: 'half' } = {
      duplex: 'half',
      method: 'PUT',
      body: stream
        ? new ReadableStream<Uint8Array<ArrayBuffer>>({
            pull(controller) {
              if (offset === body.length) {
                return controller.close()
              }
              const chunk = body.subarray(offset, offset + 64 * 1024)
              controller.enqueue(chunk)
              offset += chunk.length
              idle.start(offset === body.length ? UPLOAD_CONFIRMATION_MS : undefined)
            }
          })
        : body,
      headers: sent,
      redirect: 'error',
      credentials: 'omit',
      signal: idle.signal
    }
    const res = await fetch(url, options)
    await res.body?.cancel().catch(() => undefined)
    if (res.ok) {
      return { ok: true, etag: res.headers.get('ETag') ?? res.headers.get('etag') ?? '' }
    }
    return {
      ok: false,
      retryable: res.status >= 500 || res.status === 408 || res.status === 429,
      expired: res.status === 403 || res.status === 410,
      down: res.status >= 500
    }
  } catch (cause) {
    return { ok: false, retryable: true, expired: false, down: true, cause }
  } finally {
    idle.stop()
  }
}

type Progress = (bytes: number, total: number, offline?: boolean) => void

export async function transferSingle(
  view: RoanAttachmentView,
  bytes: Uint8Array<ArrayBuffer>,
  baseUrl: string,
  progress?: Progress
): Promise<Failure | null> {
  const upload = view.upload ?? {}
  if (!isTransferUrl(upload.url, baseUrl) || (upload.method && upload.method !== 'PUT')) {
    return fail(
      'BAD_UPLOAD_GRANT',
      translateMain(
        'roan.roanOSReturnedAnInvalidUploadMethod',
        'ROAN OS returned an invalid upload method'
      )
    )
  }
  let down = false
  const url = upload.url
  progress?.(0, bytes.length)
  for (let attempt = 1; ; attempt++) {
    const out = await withTransferSlot(() => putToStorage(url, bytes, upload.headers))
    if (out.ok) {
      progress?.(bytes.length, bytes.length)
      return null
    }
    down = out.down
    if (out.expired) {
      return fail(
        'UPLOAD_LINK_EXPIRED',
        translateMain(
          'roan.uploadLinkExpiredAddTheAttachmentAgain',
          'Upload link expired. Add the attachment again.'
        )
      )
    }
    const delay = retryDelay(attempt, out.cause)
    if (!out.retryable || !delay) {
      break
    }
    progress?.(0, bytes.length, !!out.cause)
    await retryWait(delay)
  }
  if (down) {
    return storageUnreachable()
  }
  return fail(
    'UPLOAD_FAILED',
    translateMain(
      'roan.directUploadFailedCheckYourConnectionAndStorage',
      'Direct upload failed. Check your connection and storage access, then retry.'
    )
  )
}

export async function transferParts(
  cred: Credential,
  view: RoanAttachmentView,
  bytes: Uint8Array,
  progress?: Progress
): Promise<{ parts: { n: number; etag: string }[] } | Failure> {
  const upload = view.upload ?? {}
  const partSize = upload.part_size
  const total = upload.parts
  if (
    !Number.isInteger(partSize) ||
    !Number.isInteger(total) ||
    (partSize as number) <= 0 ||
    (total as number) < 1 ||
    (total as number) > 10000 ||
    (total as number) !== Math.max(1, Math.ceil(bytes.byteLength / (partSize as number)))
  ) {
    return fail(
      'BAD_UPLOAD_GRANT',
      translateMain(
        'roan.roanOSReturnedAnInvalidMultipartUploadMethod',
        'ROAN OS returned an invalid multipart upload method'
      )
    )
  }
  const size = partSize as number
  const count = total as number
  const parts: { n: number; etag: string }[] = []
  const urls: Record<string, string> = {}
  const grant = async (numbers: number[]): Promise<Failure | null> => {
    const res = await attachmentPartUrls(cred, view.id, numbers)
    if (!res.ok) {
      return fromResponse(
        res,
        translateMain(
          'roan.couldntGetALinkToUploadThisPart',
          'Couldn’t get a link to upload this part'
        )
      )
    }
    const got = res.data?.urls ?? {}
    for (const n of numbers) {
      if (!isTransferUrl(got[String(n)], cred.baseUrl)) {
        return fail(
          'BAD_UPLOAD_GRANT',
          translateMain(
            'roan.roanOSReturnedAnInvalidPartURL',
            'ROAN OS returned an invalid part URL'
          )
        )
      }
      urls[n] = got[n]
    }
    return null
  }
  let confirmed = 0
  progress?.(0, bytes.length)
  for (let first = 1; first <= count; first += 100) {
    const numbers = Array.from({ length: Math.min(100, count - first + 1) }, (_, i) => first + i)
    const failure = await grant(numbers)
    if (failure) {
      return failure
    }
    // Keep at most one unacknowledged part per file, even when the socket buffers ahead.
    for (const n of numbers) {
      const chunk = bytes.slice((n - 1) * size, n * size)
      for (let attempt = 1; ; attempt++) {
        const out = await withTransferSlot(() => putToStorage(urls[n], chunk, undefined))
        if (out.ok && out.etag) {
          parts.push({ n, etag: out.etag })
          confirmed += chunk.length
          progress?.(confirmed, bytes.length)
          break
        }
        const delay = !out.ok && (out.retryable || out.expired) ? retryDelay(attempt, out.cause) : 0
        if (!delay) {
          return !out.ok && out.down
            ? storageUnreachable()
            : fail(
                'UPLOAD_FAILED',
                out.ok
                  ? translateMain(
                      'roan.noChecksumReturnedForThisPartTryAgain',
                      'No checksum returned for this part. Try again.'
                    )
                  : translateMain(
                      'roan.partFailedToUploadCheckYourConnectionAnd',
                      'Part {{value0}} failed to upload. Check your connection and storage access, then retry.',
                      { value0: n }
                    )
              )
        }
        progress?.(confirmed, bytes.length, !out.ok && !!out.cause)
        await retryWait(delay)
        if (!out.ok && (out.expired || attempt === 1)) {
          const failure = await grant([n])
          if (failure) {
            return failure
          }
        }
      }
    }
  }
  return { parts }
}
