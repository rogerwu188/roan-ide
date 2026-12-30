import { translateMain } from '../i18n/main-translate'
/**
 * ROAN 工作台项目连续聊天：对话附件上传 / 移除与任务输出文件保存（主进程）。
 *
 * 调度中心契约（server/app.py example-change）：
 * - POST /v1/attachments {name,size,sha256,mime,draft_id?} → {id, task_id(草稿), upload}
 *   upload 为一次 PUT {method,url,headers} 或分片 {multipart,part_size,parts}；
 * - POST /v1/attachments/{id}/parts {numbers} → {urls:{n:url}}；分片 PUT 返回 ETag；
 * - POST /v1/attachments/{id}/complete {parts:[{n,etag}]|null}；
 * - DELETE /v1/attachments/{id}（仅未提交的草稿）；
 * - POST /v1/tasks {attachments:[id...]}（同一草稿，全部 ready）；
 * - GET /v1/tasks/{id} → attachments[]，role=output 且 ready 时带 10 分钟 download_url。
 *
 * 存储直传只用调度中心签发的临时地址：不带个人密钥或任何平台身份，不跟随跳转；
 * 报错与返回值不含临时链接、密钥；本地保存路径只由主进程选择。
 */
import {
  initialInputCount,
  inputAvailability,
  restoreFailure,
  sourceAttachmentIds,
  turnInputs
} from '../../shared/roan/restore-turn'
import { reviewOwner } from './roan-review-comments'
import { outputRecords } from '../../shared/roan/task-outputs'
import { parseRoanTimestamp } from '../../shared/roan/utc-time'
import { isTransferUrl } from '../../shared/roan/transfer-url'
import { MAX_CHAT_ATTACHMENT_BYTES } from '../../shared/roan/chat-limits'
import { createHash, randomBytes } from 'node:crypto'
import { constants, createWriteStream } from 'node:fs'
import { copyFile, link, rename, unlink } from 'node:fs/promises'
import { basename, dirname, extname, isAbsolute, join } from 'node:path'
import { Readable } from 'node:stream'
import { pipeline } from 'node:stream/promises'
import type { ReadableStream as WebReadableStream } from 'node:stream/web'
import type {
  RoanChatAttachmentRemoveInput,
  RoanChatInputCopy,
  RoanChatAttachmentUploadInput,
  RoanChatAttachmentUploadResult,
  RoanChatOutputSaveInput,
  RoanChatResult,
  RoanProjectOption
} from '../../shared/roan/types'
import {
  attachmentPartUrls,
  completeAttachment,
  createAttachment,
  currentReviewOwner,
  deleteAttachment,
  getTaskWithKey,
  getMeWithKey,
  listProjectsWithKey,
  roanBaseUrl,
  type RoanAttachmentView,
  type RoanResponse
} from './roan-client'
import { loadRoanKey } from './roan-keychain'
import {
  ATTACHMENT_ID_RE,
  DRAFT_ID_RE,
  checkAttachmentForRemove,
  checkDraftForUpload,
  forgetAttachment,
  rememberAttachment
} from './roan-chat-drafts'

export { isTransferUrl, MAX_CHAT_ATTACHMENT_BYTES }
/** 单片直传失败（断线、地址过期）时最多尝试次数。 */
const TRANSFER_ATTEMPTS = 3
const TRANSFER_TIMEOUT_MS = 5 * 60_000
const DOWNLOAD_TIMEOUT_MS = 30 * 60_000
const TASK_ID_RE = /^[A-Za-z0-9_-]{1,64}$/
const MIME_RE = /^[\w.+-]+\/[\w.+-]+$/
const PART_BATCH = 10

type Credential = { baseUrl: string; key: string }
type Failure = { ok: false; errorCode: string; errorMsg: string }
type Identity = { ok: true; cred: Credential; owner: string } | Failure

function fail(errorCode: string, errorMsg: string): Failure {
  return { ok: false, errorCode, errorMsg }
}

/** 去掉任何链接（临时签名地址）与疑似签名参数，防止经报错泄露。 */
export function scrubMessage(text: string | undefined, fallback: string): string {
  if (!text) {
    return fallback
  }
  const cleaned = text
    .replace(/[a-z][a-z0-9+.-]*:\/\/\S+/gi, translateMain('roan.linkHidden', '[link hidden]'))
    .replace(
      /\b(?:X-Amz-[\w-]+|Signature|Credential|token|key|sig)=[^\s&]+/gi,
      translateMain('roan.hidden', '[hidden]')
    )
    .slice(0, 300)
  return cleaned.trim() || fallback
}

function storageUnreachable() {
  return fail(
    'STORAGE_UNREACHABLE',
    translateMain(
      'roan.attachmentStorageUnreachableTryAgainLater',
      'Attachment storage is unreachable. Try again later.'
    )
  )
}

function fromResponse(res: RoanResponse<unknown>, fallback: string): Failure {
  if (res.status === 0) {
    return fail(
      'NETWORK_ERROR',
      translateMain(
        'roan.lostConnectionToROANOSTryAgainLater',
        'Lost connection to ROAN OS. Try again later.'
      )
    )
  }
  const code = res.errorCode || `HTTP_${res.status}`
  const known: Record<string, string> = {
    TOO_LARGE: translateMain(
      'roan.fileExceedsTheROANOSSizeLimit',
      'File exceeds the ROAN OS size limit'
    ),
    BAD_DRAFT: translateMain(
      'roan.draftMissingOrAlreadySentAddTheAttachments',
      'Draft missing or already sent. Add the attachments again.'
    ),
    ALREADY_SUBMITTED: translateMain(
      'roan.draftAlreadySentAttachmentsCantBeChanged',
      'Draft already sent. Attachments can’t be changed.'
    ),
    PRIVATE_ATTACHMENT: translateMain(
      'roan.attachmentBelongsToAnotherAccount',
      'Attachment belongs to another account'
    ),
    ATTACHMENT_EXPIRED: translateMain(
      'roan.uploadExpiredAddTheAttachmentAgain',
      'Upload expired. Add the attachment again.'
    ),
    NOT_FOUND: translateMain('roan.attachmentMissingOrRemoved', 'Attachment missing or removed'),
    SIZE_MISMATCH: translateMain(
      'roan.uploadSizeMismatchTryAgain',
      'Upload size mismatch. Try again.'
    ),
    NOT_UPLOADED: translateMain(
      'roan.uploadNotFoundInStorageTryAgain',
      'Upload not found in storage. Try again.'
    ),
    STORAGE_NOT_READY: translateMain(
      'roan.attachmentStorageUnavailableTryAgainLater',
      'Attachment storage unavailable. Try again later.'
    ),
    STORAGE_UNREACHABLE: storageUnreachable().errorMsg,
    UNAUTHORIZED: translateMain(
      'roan.invalidOrExpiredPersonalKeySignInAgain',
      'Invalid or expired personal key. Sign in again.'
    )
  }
  return fail(code, known[code] ?? scrubMessage(res.errorMsg, fallback))
}

async function resolveIdentity(expectedOwner: unknown): Promise<Identity> {
  const baseUrl = roanBaseUrl()
  const keyInfo = await loadRoanKey(baseUrl)
  if (!keyInfo.key) {
    return fail(
      'ROAN_NOT_LOGGED_IN',
      translateMain('roan.signInToROANOSFirst', 'Sign in to ROAN OS first')
    )
  }
  if (typeof expectedOwner !== 'string' || !expectedOwner) {
    return fail(
      'ROAN_ACCOUNT_CHANGED',
      translateMain('roan.accountChangedReopenTheTask', 'Account changed. Reopen the task.')
    )
  }
  const owner = await currentReviewOwner(baseUrl, keyInfo)
  if (!owner || owner !== expectedOwner) {
    return fail(
      'ROAN_ACCOUNT_CHANGED',
      translateMain('roan.accountChangedReopenTheTask', 'Account changed. Reopen the task.')
    )
  }
  return { ok: true, cred: { baseUrl, key: keyInfo.key }, owner }
}

/** 账号在异步操作期间是否仍是同一个（换账号后不再登记 / 写入）。 */
export async function stillSameOwner(cred: Credential, owner: string): Promise<boolean> {
  if (roanBaseUrl() !== cred.baseUrl) {
    return false
  }
  const keyInfo = await loadRoanKey(cred.baseUrl)
  return keyInfo.key === cred.key && (await currentReviewOwner(cred.baseUrl, keyInfo)) === owner
}

function cleanProject(project: unknown): string {
  return typeof project === 'string' ? project.trim() : ''
}

function projectListed(projects: RoanProjectOption[], project: string): boolean {
  return projects.some((p) => p && [p.name, p.project, p.key].includes(project))
}

/** 文件名只取最后一段，去掉控制字符与各平台保留字符，用作默认保存名与上报名。 */
export function safeFileName(raw: unknown, fallback = 'file'): string {
  const last = String(typeof raw === 'string' ? raw : '')
    .split(/[\\/]/)
    .pop()
  const cleaned = Array.from(last ?? '', (ch) =>
    ch.charCodeAt(0) < 32 || ch.charCodeAt(0) === 127 || '<>:"|?*'.includes(ch) ? '_' : ch
  )
    .join('')
    .trim()
    .replace(/^\.+/, '')
    .replace(/[. ]+$/, '')
    .slice(0, 120)
  return cleaned || fallback
}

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

async function transferSingle(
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

async function transferParts(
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

function validUploadInput(input: RoanChatAttachmentUploadInput): Failure | null {
  if (!input || typeof input !== 'object') {
    return fail(
      'BAD_REQUEST',
      translateMain('roan.invalidAttachmentDetails', 'Invalid attachment details')
    )
  }
  if (!(input.bytes instanceof Uint8Array)) {
    return fail(
      'BAD_REQUEST',
      translateMain('roan.invalidAttachmentContent', 'Invalid attachment content')
    )
  }
  if (input.bytes.byteLength > MAX_CHAT_ATTACHMENT_BYTES) {
    return fail(
      'TOO_LARGE',
      translateMain(
        'roan.maximumAttachmentSizeIsMiB',
        'Maximum attachment size is {{value0}} MiB',
        { value0: Math.floor(MAX_CHAT_ATTACHMENT_BYTES / 1024 / 1024) }
      )
    )
  }
  if (typeof input.name !== 'string' || !input.name.trim() || input.name.length > 1024) {
    return fail(
      'BAD_REQUEST',
      translateMain('roan.invalidAttachmentName', 'Invalid attachment name')
    )
  }
  if (input.mime !== undefined && typeof input.mime !== 'string') {
    return fail(
      'BAD_REQUEST',
      translateMain('roan.invalidAttachmentType', 'Invalid attachment type')
    )
  }
  if (
    input.draftId !== undefined &&
    (typeof input.draftId !== 'string' || !DRAFT_ID_RE.test(input.draftId))
  ) {
    return fail(
      'BAD_DRAFT',
      translateMain(
        'roan.draftMissingOrExpiredAddTheAttachmentsAgain',
        'Draft missing or expired. Add the attachments again.'
      )
    )
  }
  return null
}

export async function uploadChatAttachment(
  input: RoanChatAttachmentUploadInput,
  source?: { taskId: string; ids: string[] }
): Promise<RoanChatAttachmentUploadResult> {
  const invalid = validUploadInput(input)
  if (invalid) {
    return invalid
  }
  const project = cleanProject(input.project)
  if (!project) {
    return fail(
      'PROJECT_REQUIRED',
      translateMain('roan.selectAProjectFirst', 'Select a project first')
    )
  }
  const who = await resolveIdentity(input.expectedOwner)
  if (!who.ok) {
    return who
  }
  const { cred, owner } = who
  const scope = { baseUrl: cred.baseUrl, owner, project }
  if (input.draftId) {
    const checked = checkDraftForUpload(input.draftId, scope)
    if (!checked.ok) {
      return checked
    }
  } else {
    // 新草稿：项目必须是当前账号可见的项目；读取失败不当成“有权限”。
    const listed = await listProjectsWithKey(cred)
    if (!listed.ok) {
      return fromResponse(
        listed,
        translateMain('roan.couldntLoadProjects', 'Couldn’t load projects')
      )
    }
    if (!projectListed(listed.data?.projects ?? [], project)) {
      return fail(
        'PROJECT_NOT_FOUND',
        translateMain(
          'roan.projectUnavailableForThisAccountSelectAnother',
          'Project unavailable for this account. Select another.'
        )
      )
    }
  }
  const bytes = input.bytes
  const mime =
    typeof input.mime === 'string' && MIME_RE.test(input.mime.trim()) ? input.mime.trim() : ''
  const created = await createAttachment(cred, {
    name: safeFileName(input.name),
    size: bytes.byteLength,
    sha256: createHash('sha256').update(bytes).digest('hex'),
    mime: mime || 'application/octet-stream',
    ...(input.draftId ? { draft_id: input.draftId } : {})
  })
  if (!created.ok) {
    return fromResponse(
      created,
      translateMain('roan.couldntRequestAnUpload', 'Couldn’t request an upload')
    )
  }
  const view = created.data
  if (
    !view ||
    typeof view.id !== 'string' ||
    !ATTACHMENT_ID_RE.test(view.id) ||
    typeof view.task_id !== 'string' ||
    !DRAFT_ID_RE.test(view.task_id) ||
    source?.ids.includes(view.id) ||
    view.task_id === source?.taskId ||
    (input.draftId && view.task_id !== input.draftId)
  ) {
    return fail(
      'BAD_UPLOAD_GRANT',
      translateMain(
        'roan.roanOSReturnedInvalidAttachmentDetails',
        'ROAN OS returned invalid attachment details'
      )
    )
  }
  const abandon = async (failure: Failure): Promise<Failure> => {
    // 未完成的上传立即撤回（同一账号同一密钥）；失败也无妨，调度中心会定期清理。
    await deleteAttachment(cred, view.id).catch(() => undefined)
    return failure
  }
  let parts: { n: number; etag: string }[] | null = null
  if (view.upload?.multipart) {
    const out = await transferParts(cred, view, bytes)
    if ('ok' in out) {
      return abandon(out)
    }
    parts = out.parts
  } else {
    const failure = await transferSingle(view, bytes.slice(), cred.baseUrl)
    if (failure) {
      return abandon(failure)
    }
  }
  const done = await completeAttachment(cred, view.id, parts)
  if (!done.ok) {
    return abandon(
      fromResponse(done, translateMain('roan.couldntConfirmUpload', 'Couldn’t confirm upload'))
    )
  }
  if (!(await stillSameOwner(cred, owner))) {
    // 上传途中换了账号：不登记给新账号使用，草稿由调度中心按期清理。
    return fail(
      'ROAN_ACCOUNT_CHANGED',
      translateMain('roan.accountChangedReopenTheTask', 'Account changed. Reopen the task.')
    )
  }
  rememberAttachment(view.id, view.task_id, scope)
  return { ok: true, id: view.id, draftId: view.task_id }
}

export async function removeChatAttachment(
  input: RoanChatAttachmentRemoveInput
): Promise<RoanChatResult> {
  if (!input || typeof input.id !== 'string' || !ATTACHMENT_ID_RE.test(input.id)) {
    return fail(
      'UNKNOWN_ATTACHMENT',
      translateMain('roan.attachmentMissingOrRemoved', 'Attachment missing or removed')
    )
  }
  const project = cleanProject(input.project)
  if (!project) {
    return fail(
      'PROJECT_REQUIRED',
      translateMain('roan.selectAProjectFirst', 'Select a project first')
    )
  }
  const who = await resolveIdentity(input.expectedOwner)
  if (!who.ok) {
    return who
  }
  const checked = checkAttachmentForRemove(input.id, {
    baseUrl: who.cred.baseUrl,
    owner: who.owner,
    project
  })
  if (!checked.ok) {
    return checked
  }
  const res = await deleteAttachment(who.cred, input.id)
  if (!res.ok && !(res.status === 404 || res.errorCode === 'NOT_FOUND')) {
    return fromResponse(
      res,
      translateMain('roan.couldntRemoveAttachment', 'Couldn’t remove attachment')
    )
  }
  forgetAttachment(input.id)
  return { ok: true }
}

export type SaveDialog = (defaultName: string) => Promise<string | undefined>

type Downloads = { directory: string; saved: (file: string) => void }

function downloadName(name: string): string {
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

async function downloadTo(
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

type OutputFound = { ok: true; view: ReturnType<typeof outputRecords>[number]; url: string }
type OutputLookup = OutputFound | Failure

async function findOutput(
  cred: Credential,
  taskId: string,
  id: string,
  project: string
): Promise<OutputLookup> {
  const res = await getTaskWithKey(cred, taskId)
  if (!res.ok) {
    return res.status === 404
      ? fail(
          'TASK_NOT_FOUND',
          translateMain('roan.taskNotFoundOrAccessDenied', 'Task not found or access denied')
        )
      : fromResponse(res, translateMain('roan.couldntLoadTask', 'Couldn’t load task'))
  }
  const task = res.data
  if (!task || task.id !== taskId) {
    return fail(
      'TASK_NOT_FOUND',
      translateMain('roan.taskNotFoundOrAccessDenied', 'Task not found or access denied')
    )
  }
  if (typeof task.project !== 'string' || task.project.trim() !== project) {
    return fail(
      'PROJECT_MISMATCH',
      translateMain('roan.taskBelongsToAnotherProject', 'Task belongs to another project')
    )
  }
  const view = outputRecords(task).find((a) => a.id === id)
  if (!view) {
    return fail(
      'OUTPUT_NOT_FOUND',
      translateMain('roan.outputFileNotFoundForThisTask', 'Output file not found for this task')
    )
  }
  if (
    view.status !== 'ready' ||
    view.storage_error ||
    (view.expires_at && parseRoanTimestamp(view.expires_at) <= Date.now())
  ) {
    return fail(
      'OUTPUT_NOT_READY',
      translateMain('roan.outputFileNotReadyOrExpired', 'Output file not ready or expired')
    )
  }
  const url = view.download_url ?? view.url
  if (!isTransferUrl(url, cred.baseUrl)) {
    return fail(
      'DOWNLOAD_EXPIRED',
      translateMain(
        'roan.downloadLinkOrStorageUnavailableTryAgainLater',
        'Download link or storage unavailable. Try again later.'
      )
    )
  }
  return { ok: true, view, url }
}

type AuthorizedOutput = OutputFound & { cred: Credential; owner: string; project: string }

/** 核对账号、项目、任务归属和文件状态；下载与预览共用。 */
export async function authorizeOutput(
  input: RoanChatOutputSaveInput
): Promise<AuthorizedOutput | Failure> {
  if (
    !input ||
    typeof input.taskId !== 'string' ||
    !TASK_ID_RE.test(input.taskId) ||
    typeof input.id !== 'string' ||
    !ATTACHMENT_ID_RE.test(input.id)
  ) {
    return fail(
      'OUTPUT_NOT_FOUND',
      translateMain('roan.outputFileNotFoundForThisTask', 'Output file not found for this task')
    )
  }
  const project = cleanProject(input.project)
  if (!project) {
    return fail(
      'PROJECT_REQUIRED',
      translateMain('roan.selectAProjectFirst', 'Select a project first')
    )
  }
  const who = await resolveIdentity(input.expectedOwner)
  if (!who.ok) {
    return who
  }
  const found = await findOutput(who.cred, input.taskId, input.id, project)
  return found.ok ? { ...found, cred: who.cred, owner: who.owner, project } : found
}

export async function saveChatOutput(
  input: RoanChatOutputSaveInput,
  chooseTarget: SaveDialog | Downloads
): Promise<RoanChatResult> {
  const first = await authorizeOutput(input)
  if (!first.ok) {
    return first
  }
  const { cred, owner, project } = first
  const name = safeFileName(first.view.name, 'output')
  const target =
    typeof chooseTarget === 'function'
      ? await chooseTarget(name)
      : join(chooseTarget.directory, downloadName(name))
  if (!target) {
    return fail('CANCELLED', translateMain('roan.saveCanceled', 'Save canceled'))
  }
  if (typeof target !== 'string' || !isAbsolute(target)) {
    return fail(
      'SAVE_FAILED',
      translateMain(
        'roan.cantWriteHereChooseAnotherLocation',
        'Can’t write here. Choose another location.'
      )
    )
  }
  if (!(await stillSameOwner(cred, owner))) {
    return fail(
      'ROAN_ACCOUNT_CHANGED',
      translateMain('roan.accountChangedReopenTheTask', 'Account changed. Reopen the task.')
    )
  }
  let lookup: OutputFound = first
  for (let attempt = 1; ; attempt++) {
    const out = await downloadTo(
      lookup.url,
      target,
      {
        size: typeof lookup.view.size === 'number' ? lookup.view.size : undefined,
        sha256: lookup.view.sha256
      },
      typeof chooseTarget !== 'function'
    )
    if (out.ok) {
      if (typeof chooseTarget !== 'function') {
        chooseTarget.saved(out.path)
      }
      return { ok: true }
    }
    if (!out.expired) {
      return (
        out.failure ??
        fail('SAVE_FAILED', translateMain('roan.couldntSaveTryAgain', 'Couldn’t save. Try again.'))
      )
    }
    if (attempt >= 2) {
      return fail(
        'DOWNLOAD_EXPIRED',
        translateMain(
          'roan.linkExpiredOrConnectionLostTryAgainLater',
          'Link expired or connection lost. Try again later.'
        )
      )
    }
    // 链接过期或断线：重新读取任务拿新签发的地址，再试一次。
    const again = await findOutput(cred, input.taskId, input.id, project)
    if (!again.ok) {
      return again
    }
    lookup = again
  }
}

// Trust only a fresh task response under the same credential. Never take a URL from IPC.
export async function copyChatInput(
  input: RoanChatInputCopy
): Promise<RoanChatAttachmentUploadResult> {
  const unavailable = { ok: false, errorCode: 'INPUT_UNAVAILABLE' }
  if (
    !input ||
    typeof input.taskId !== 'string' ||
    !TASK_ID_RE.test(input.taskId) ||
    typeof input.id !== 'string' ||
    !ATTACHMENT_ID_RE.test(input.id) ||
    !cleanProject(input.project) ||
    (input.draftId !== undefined &&
      (typeof input.draftId !== 'string' || !DRAFT_ID_RE.test(input.draftId))) ||
    input.taskId === input.draftId
  ) {
    return unavailable
  }
  const who = await resolveIdentity(input.expectedOwner)
  if (!who.ok) {
    return who
  }
  const { cred, owner } = who
  if (input.draftId) {
    const checked = checkDraftForUpload(input.draftId, {
      baseUrl: cred.baseUrl,
      owner,
      project: input.project
    })
    if (!checked.ok) {
      return checked
    }
  }
  const me = await getMeWithKey(cred.key, cred.baseUrl)
  if (!me.ok || reviewOwner(cred.baseUrl, me.data?.email) !== owner) {
    return unavailable
  }
  const projects = await listProjectsWithKey(cred)
  if (
    !projects.ok ||
    !Array.isArray(projects.data?.projects) ||
    projects.data.projects.filter((p) => (p?.project || p?.key || p?.name) === input.project)
      .length !== 1
  ) {
    return unavailable
  }
  const response = await getTaskWithKey(cred, input.taskId)
  const task = response.data
  if (!response.ok || !task || task.id !== input.taskId || !restoreFailure(task, input.project)) {
    return unavailable
  }
  const inputs = turnInputs(task)
  const count = initialInputCount(task)
  if (count === null || inputs.length > count) {
    return unavailable
  }
  const matches = inputs.filter((file) => file.id === input.id)
  const file = matches[0]
  if (matches.length !== 1 || inputAvailability(file, cred.baseUrl) !== 'available') {
    return unavailable
  }
  const url = file.download_url || file.url
  if (!isTransferUrl(url, cred.baseUrl) || !(await stillSameOwner(cred, owner))) {
    return unavailable
  }

  try {
    const res = await fetch(url, {
      credentials: 'omit',
      redirect: 'error',
      signal: AbortSignal.timeout(TRANSFER_TIMEOUT_MS)
    })
    if (res.status !== 200 || !res.body) {
      await res.body?.cancel()
      return unavailable
    }
    const reader = res.body.getReader()
    const chunks: Uint8Array[] = []
    let size = 0
    for (;;) {
      const { done, value } = await reader.read()
      if (done) {
        break
      }
      size += value.byteLength
      if (size > (file.size ?? MAX_CHAT_ATTACHMENT_BYTES)) {
        await reader.cancel()
        return unavailable
      }
      chunks.push(value)
    }
    const bytes = Buffer.concat(chunks, size)
    if (
      (file.size != null && size !== file.size) ||
      (file.sha256 != null &&
        createHash('sha256').update(bytes).digest('hex') !== file.sha256.toLowerCase()) ||
      !(await stillSameOwner(cred, owner))
    ) {
      return unavailable
    }

    return await uploadChatAttachment(
      {
        expectedOwner: owner,
        project: input.project,
        draftId: input.draftId,
        name: file.name!,
        mime: file.mime ?? 'application/octet-stream',
        bytes
      },
      { taskId: task.id, ids: sourceAttachmentIds(task) }
    )
  } catch {
    return unavailable
  }
}
