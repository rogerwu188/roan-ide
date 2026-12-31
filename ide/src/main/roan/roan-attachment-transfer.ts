import { translateMain } from '../i18n/main-translate'
import { isTransferUrl } from '../../shared/roan/transfer-url'
import { attachmentPartUrls, type RoanAttachmentView } from './roan-client'
import {
  TRANSFER_ATTEMPTS,
  TRANSFER_TIMEOUT_MS,
  MIME_RE,
  PART_BATCH,
  type Credential,
  type Failure,
  fail,
  storageUnreachable,
  fromResponse
} from './roan-attachment-identity'

// down: storage gave no answer or a 5xx, as opposed to refusing this particular upload.
type PutOutcome =
  | { ok: true; etag: string }
  | { ok: false; retryable: boolean; expired: boolean; down: boolean }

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
  try {
    const res = await fetch(url, {
      method: 'PUT',
      body,
      headers: sent,
      redirect: 'error',
      credentials: 'omit',
      signal: AbortSignal.timeout(TRANSFER_TIMEOUT_MS)
    })
    await res.arrayBuffer().catch(() => undefined)
    if (res.ok) {
      return { ok: true, etag: res.headers.get('ETag') ?? res.headers.get('etag') ?? '' }
    }
    return {
      ok: false,
      retryable: res.status >= 500 || res.status === 408 || res.status === 429,
      expired: res.status === 403 || res.status === 410,
      down: res.status >= 500
    }
  } catch {
    return { ok: false, retryable: true, expired: false, down: true }
  }
}

export async function transferSingle(
  view: RoanAttachmentView,
  bytes: Uint8Array<ArrayBuffer>,
  baseUrl: string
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
  for (let attempt = 1; attempt <= TRANSFER_ATTEMPTS; attempt++) {
    const out = await putToStorage(upload.url, bytes, upload.headers)
    if (out.ok) {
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
    if (!out.retryable) {
      break
    }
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
  bytes: Uint8Array
): Promise<{ parts: { n: number; etag: string }[] } | Failure> {
  const upload = view.upload ?? {}
  const partSize = upload.part_size
  const total = upload.parts
  if (
    !Number.isInteger(partSize) ||
    !Number.isInteger(total) ||
    (partSize as number) <= 0 ||
    (total as number) < 1 ||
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
  let urls: Record<string, string> = {}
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
    }
    urls = { ...urls, ...got }
    return null
  }
  for (let n = 1; n <= count; n++) {
    if (!urls[String(n)]) {
      const batch: number[] = []
      for (let m = n; m <= Math.min(count, n + PART_BATCH - 1); m++) {
        batch.push(m)
      }
      const failure = await grant(batch)
      if (failure) {
        return failure
      }
    }
    const chunk = bytes.slice((n - 1) * size, Math.min(bytes.byteLength, n * size))
    let done: string | null = null
    let down = false
    for (let attempt = 1; attempt <= TRANSFER_ATTEMPTS && done === null; attempt++) {
      const out = await putToStorage(urls[String(n)], chunk, undefined)
      if (out.ok) {
        if (!out.etag) {
          return fail(
            'UPLOAD_FAILED',
            translateMain(
              'roan.noChecksumReturnedForThisPartTryAgain',
              'No checksum returned for this part. Try again.'
            )
          )
        }
        done = out.etag
        break
      }
      down = out.down
      if (!out.retryable && !out.expired) {
        break
      }
      // 断线或地址过期：重新申请这一片的地址再试。
      const failure = await grant([n])
      if (failure) {
        return failure
      }
    }
    if (done === null) {
      if (down) {
        return storageUnreachable()
      }
      return fail(
        'UPLOAD_FAILED',
        translateMain(
          'roan.partFailedToUploadCheckYourConnectionAnd',
          'Part {{value0}} failed to upload. Check your connection and storage access, then retry.',
          { value0: n }
        )
      )
    }
    parts.push({ n, etag: done })
  }
  return { parts }
}
