/**
 * ROAN 工作台项目连续聊天：对话附件上传 / 移除与任务输出文件保存（主进程）。
 *
 * 调度中心契约（server/app.py AR-ATTACH-1）：
 * - POST /v1/attachments {name,size,sha256,mime,draft_id?} → {id, task_id(草稿), upload}
 *   upload 为一次 PUT {method,url,headers} 或分片 {multipart,part_size,parts}；
 * - POST /v1/attachments/{id}/parts {numbers} → {urls:{n:url}}；分片 PUT 返回 ETag；
 * - POST /v1/attachments/{id}/complete {parts:[{n,etag}]|null}；
 * - DELETE /v1/attachments/{id}（仅未提交的草稿）；
 * - POST /v1/tasks {attachments:[id...]}（同一草稿，全部 ready）；
 * - GET /v1/tasks/{id} → attachments[]，role=output 且 ready 时带 10 分钟 download_url。
 *
 * 存储直传只用调度中心签发的临时地址：不带个人密钥或任何平台身份，不跟随跳转；
 * 报错与返回值不含临时链接、密钥；本地保存路径只来自主进程保存对话框。
 */
import { MAX_CHAT_ATTACHMENT_BYTES } from '../../shared/roan/chat-limits'
import { createHash, randomBytes } from 'node:crypto'
import { createWriteStream } from 'node:fs'
import { rename, unlink } from 'node:fs/promises'
import { basename, dirname, isAbsolute, join } from 'node:path'
import { Readable } from 'node:stream'
import { pipeline } from 'node:stream/promises'
import type { ReadableStream as WebReadableStream } from 'node:stream/web'
import type {
  RoanChatAttachmentRemoveInput,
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

export { MAX_CHAT_ATTACHMENT_BYTES }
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
    .replace(/[a-z][a-z0-9+.-]*:\/\/\S+/gi, '[链接已隐藏]')
    .replace(/\b(?:X-Amz-[\w-]+|Signature|Credential|token|key|sig)=[^\s&]+/gi, '[已隐藏]')
    .slice(0, 300)
  return cleaned.trim() || fallback
}

function fromResponse(res: RoanResponse<unknown>, fallback: string): Failure {
  if (res.status === 0) {
    return fail('NETWORK_ERROR', '网络中断，无法连接调度中心，请稍后重试')
  }
  const code = res.errorCode || `HTTP_${res.status}`
  const known: Record<string, string> = {
    TOO_LARGE: '文件超过调度中心允许的大小',
    BAD_DRAFT: '草稿不存在或已提交，请重新添加附件',
    ALREADY_SUBMITTED: '该草稿已提交，不能再修改附件',
    PRIVATE_ATTACHMENT: '附件不属于当前账号',
    ATTACHMENT_EXPIRED: '附件上传已过期，请重新添加',
    NOT_FOUND: '附件不存在或已移除',
    SIZE_MISMATCH: '上传内容与文件大小不符，请重试',
    NOT_UPLOADED: '存储中未找到上传内容，请重试',
    STORAGE_NOT_READY: '附件存储暂不可用，请稍后重试',
    UNAUTHORIZED: '个人密钥无效或已失效，请重新登录'
  }
  return fail(code, known[code] ?? scrubMessage(res.errorMsg, fallback))
}

async function resolveIdentity(expectedOwner: unknown): Promise<Identity> {
  const baseUrl = roanBaseUrl()
  const keyInfo = await loadRoanKey(baseUrl)
  if (!keyInfo.key) {
    return fail('ROAN_NOT_LOGGED_IN', '请先登录 ROAN 调度中心')
  }
  if (typeof expectedOwner !== 'string' || !expectedOwner) {
    return fail('ROAN_ACCOUNT_CHANGED', '登录账号已变更，请重新打开任务')
  }
  const owner = await currentReviewOwner(baseUrl, keyInfo)
  if (!owner || owner !== expectedOwner) {
    return fail('ROAN_ACCOUNT_CHANGED', '登录账号已变更，请重新打开任务')
  }
  return { ok: true, cred: { baseUrl, key: keyInfo.key }, owner }
}

/** 账号在异步操作期间是否仍是同一个（换账号后不再登记 / 写入）。 */
async function stillSameOwner(cred: Credential, owner: string): Promise<boolean> {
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

/**
 * 只接受调度中心响应里签发的直传 / 下载地址：https，无内嵌凭据。
 * 调度中心本身是 http（本机开发）时，仅允许同源。
 */
export function isTransferUrl(raw: unknown, baseUrl: string): raw is string {
  if (typeof raw !== 'string' || raw.length > 8192) {
    return false
  }
  try {
    const url = new URL(raw)
    if (url.username || url.password) {
      return false
    }
    if (url.protocol === 'https:') {
      return true
    }
    return url.protocol === 'http:' && url.origin === new URL(baseUrl).origin
  } catch {
    return false
  }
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

type PutOutcome = { ok: true; etag: string } | { ok: false; retryable: boolean; expired: boolean }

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
      expired: res.status === 403 || res.status === 410
    }
  } catch {
    return { ok: false, retryable: true, expired: false }
  }
}

async function transferSingle(
  view: RoanAttachmentView,
  bytes: Uint8Array<ArrayBuffer>,
  baseUrl: string
): Promise<Failure | null> {
  const upload = view.upload ?? {}
  if (!isTransferUrl(upload.url, baseUrl) || (upload.method && upload.method !== 'PUT')) {
    return fail('BAD_UPLOAD_GRANT', '调度中心返回的上传方式无效')
  }
  for (let attempt = 1; attempt <= TRANSFER_ATTEMPTS; attempt++) {
    const out = await putToStorage(upload.url, bytes, upload.headers)
    if (out.ok) {
      return null
    }
    if (out.expired) {
      return fail('UPLOAD_LINK_EXPIRED', '上传地址已失效，请重新添加附件')
    }
    if (!out.retryable) {
      break
    }
  }
  return fail('UPLOAD_FAILED', '附件直传失败（网络中断或存储拒绝），请重试')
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
    return fail('BAD_UPLOAD_GRANT', '调度中心返回的分片方式无效')
  }
  const size = partSize as number
  const count = total as number
  const parts: { n: number; etag: string }[] = []
  let urls: Record<string, string> = {}
  const grant = async (numbers: number[]): Promise<Failure | null> => {
    const res = await attachmentPartUrls(cred, view.id, numbers)
    if (!res.ok) {
      return fromResponse(res, '申请分片上传地址失败')
    }
    const got = res.data?.urls ?? {}
    for (const n of numbers) {
      if (!isTransferUrl(got[String(n)], cred.baseUrl)) {
        return fail('BAD_UPLOAD_GRANT', '调度中心返回的分片地址无效')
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
    for (let attempt = 1; attempt <= TRANSFER_ATTEMPTS && done === null; attempt++) {
      const out = await putToStorage(urls[String(n)], chunk, undefined)
      if (out.ok) {
        if (!out.etag) {
          return fail('UPLOAD_FAILED', '存储未返回分片校验值，请重试')
        }
        done = out.etag
        break
      }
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
      return fail('UPLOAD_FAILED', `第 ${n} 片直传失败（网络中断或存储拒绝），请重试`)
    }
    parts.push({ n, etag: done })
  }
  return { parts }
}

function validUploadInput(input: RoanChatAttachmentUploadInput): Failure | null {
  if (!input || typeof input !== 'object') {
    return fail('BAD_REQUEST', '附件信息无效')
  }
  if (!(input.bytes instanceof Uint8Array)) {
    return fail('BAD_REQUEST', '附件内容无效')
  }
  if (input.bytes.byteLength > MAX_CHAT_ATTACHMENT_BYTES) {
    return fail(
      'TOO_LARGE',
      `单个附件不能超过 ${Math.floor(MAX_CHAT_ATTACHMENT_BYTES / 1024 / 1024)} MiB`
    )
  }
  if (typeof input.name !== 'string' || !input.name.trim() || input.name.length > 1024) {
    return fail('BAD_REQUEST', '附件文件名无效')
  }
  if (input.mime !== undefined && typeof input.mime !== 'string') {
    return fail('BAD_REQUEST', '附件类型无效')
  }
  if (input.draftId !== undefined && (typeof input.draftId !== 'string' || !DRAFT_ID_RE.test(input.draftId))) {
    return fail('BAD_DRAFT', '草稿不存在或已失效，请重新添加附件')
  }
  return null
}

export async function uploadChatAttachment(
  input: RoanChatAttachmentUploadInput
): Promise<RoanChatAttachmentUploadResult> {
  const invalid = validUploadInput(input)
  if (invalid) {
    return invalid
  }
  const project = cleanProject(input.project)
  if (!project) {
    return fail('PROJECT_REQUIRED', '请先选择项目')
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
      return fromResponse(listed, '读取项目列表失败')
    }
    if (!projectListed(listed.data?.projects ?? [], project)) {
      return fail('PROJECT_NOT_FOUND', '当前账号没有这个项目，请重新选择项目')
    }
  }
  const bytes = input.bytes
  const mime = typeof input.mime === 'string' && MIME_RE.test(input.mime.trim()) ? input.mime.trim() : ''
  const created = await createAttachment(cred, {
    name: safeFileName(input.name),
    size: bytes.byteLength,
    sha256: createHash('sha256').update(bytes).digest('hex'),
    mime: mime || 'application/octet-stream',
    ...(input.draftId ? { draft_id: input.draftId } : {})
  })
  if (!created.ok) {
    return fromResponse(created, '申请上传失败')
  }
  const view = created.data
  if (
    !view ||
    typeof view.id !== 'string' ||
    !ATTACHMENT_ID_RE.test(view.id) ||
    typeof view.task_id !== 'string' ||
    !DRAFT_ID_RE.test(view.task_id) ||
    (input.draftId && view.task_id !== input.draftId)
  ) {
    return fail('BAD_UPLOAD_GRANT', '调度中心返回的附件信息无效')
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
    return abandon(fromResponse(done, '确认上传失败'))
  }
  if (!(await stillSameOwner(cred, owner))) {
    // 上传途中换了账号：不登记给新账号使用，草稿由调度中心按期清理。
    return fail('ROAN_ACCOUNT_CHANGED', '登录账号已变更，请重新打开任务')
  }
  rememberAttachment(view.id, view.task_id, scope)
  return { ok: true, id: view.id, draftId: view.task_id }
}

export async function removeChatAttachment(
  input: RoanChatAttachmentRemoveInput
): Promise<RoanChatResult> {
  if (!input || typeof input.id !== 'string' || !ATTACHMENT_ID_RE.test(input.id)) {
    return fail('UNKNOWN_ATTACHMENT', '附件不存在或已移除')
  }
  const project = cleanProject(input.project)
  if (!project) {
    return fail('PROJECT_REQUIRED', '请先选择项目')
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
    return fromResponse(res, '移除附件失败')
  }
  forgetAttachment(input.id)
  return { ok: true }
}

export type SaveDialog = (defaultName: string) => Promise<string | undefined>

type DownloadOutcome = { ok: true } | { ok: false; expired: boolean; failure?: Failure }

class DownloadMismatch extends Error {}
class DownloadInterrupted extends Error {}

async function downloadTo(
  url: string,
  target: string,
  expect: { size?: number; sha256?: string }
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
  const temp = join(dirname(target), `.${basename(target)}.roan-${randomBytes(6).toString('hex')}.part`)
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
    if ((limit !== undefined && written !== limit) || (/^[0-9a-f]{64}$/.test(sha) && hash.digest('hex') !== sha)) {
      throw new DownloadMismatch()
    }
    await rename(temp, target)
    return { ok: true }
  } catch (error) {
    await unlink(temp).catch(() => undefined)
    if (error instanceof DownloadInterrupted) {
      return { ok: false, expired: true }
    }
    if (error instanceof DownloadMismatch) {
      return {
        ok: false,
        expired: false,
        failure: fail('DOWNLOAD_MISMATCH', '下载内容与文件记录不符，已放弃保存')
      }
    }
    return {
      ok: false,
      expired: false,
      failure: fail('SAVE_FAILED', '无法写入所选位置，请换一个位置保存')
    }
  }
}

type OutputFound = { ok: true; view: RoanAttachmentView; url: string }
type OutputLookup = OutputFound | Failure

async function findOutput(
  cred: Credential,
  taskId: string,
  id: string,
  project: string
): Promise<OutputLookup> {
  const res = await getTaskWithKey(cred, taskId)
  if (!res.ok) {
    return res.status === 404 ? fail('TASK_NOT_FOUND', '任务不存在或无权查看') : fromResponse(res, '读取任务失败')
  }
  const task = res.data
  if (!task || task.id !== taskId) {
    return fail('TASK_NOT_FOUND', '任务不存在或无权查看')
  }
  if (typeof task.project !== 'string' || task.project.trim() !== project) {
    return fail('PROJECT_MISMATCH', '该任务不属于当前项目')
  }
  const list = Array.isArray(task.attachments) ? (task.attachments as RoanAttachmentView[]) : []
  const view = list.find((a) => a && a.id === id)
  if (!view || view.role !== 'output' || (view.task_id !== undefined && view.task_id !== taskId)) {
    return fail('OUTPUT_NOT_FOUND', '该任务没有这个输出文件')
  }
  if (view.status !== 'ready') {
    return fail('OUTPUT_NOT_READY', '输出文件尚未就绪或已过期')
  }
  const url = view.download_url ?? view.url
  if (!isTransferUrl(url, cred.baseUrl)) {
    return fail('DOWNLOAD_EXPIRED', '输出文件暂时无法下载（链接未签发或存储不可用），请稍后重试')
  }
  return { ok: true, view, url }
}

export async function saveChatOutput(
  input: RoanChatOutputSaveInput,
  chooseTarget: SaveDialog
): Promise<RoanChatResult> {
  if (
    !input ||
    typeof input.taskId !== 'string' ||
    !TASK_ID_RE.test(input.taskId) ||
    typeof input.id !== 'string' ||
    !ATTACHMENT_ID_RE.test(input.id)
  ) {
    return fail('OUTPUT_NOT_FOUND', '该任务没有这个输出文件')
  }
  const project = cleanProject(input.project)
  if (!project) {
    return fail('PROJECT_REQUIRED', '请先选择项目')
  }
  const who = await resolveIdentity(input.expectedOwner)
  if (!who.ok) {
    return who
  }
  const first = await findOutput(who.cred, input.taskId, input.id, project)
  if (!first.ok) {
    return first
  }
  const target = await chooseTarget(safeFileName(first.view.name, 'output'))
  if (!target) {
    return fail('CANCELLED', '已取消保存')
  }
  if (typeof target !== 'string' || !isAbsolute(target)) {
    return fail('SAVE_FAILED', '无法写入所选位置，请换一个位置保存')
  }
  if (!(await stillSameOwner(who.cred, who.owner))) {
    return fail('ROAN_ACCOUNT_CHANGED', '登录账号已变更，请重新打开任务')
  }
  let lookup: OutputFound = first
  for (let attempt = 1; ; attempt++) {
    const out = await downloadTo(lookup.url, target, {
      size: typeof lookup.view.size === 'number' ? lookup.view.size : undefined,
      sha256: lookup.view.sha256
    })
    if (out.ok) {
      return { ok: true }
    }
    if (!out.expired) {
      return out.failure ?? fail('SAVE_FAILED', '保存失败，请重试')
    }
    if (attempt >= 2) {
      return fail('DOWNLOAD_EXPIRED', '下载链接已失效或网络中断，请稍后重试')
    }
    // 链接过期或断线：重新读取任务拿新签发的地址，再试一次。
    const again = await findOutput(who.cred, input.taskId, input.id, project)
    if (!again.ok) {
      return again
    }
    lookup = again
  }
}
