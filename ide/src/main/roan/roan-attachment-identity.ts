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
import { translateMain } from '../i18n/main-translate'
import type { RoanProjectOption } from '../../shared/roan/types'
import { currentReviewOwner, roanBaseUrl, type RoanResponse } from './roan-client'
import { loadRoanKey } from './roan-keychain'

export const TASK_ID_RE = /^[A-Za-z0-9_-]{1,64}$/
export const MIME_RE = /^[\w.+-]+\/[\w.+-]+$/

export type Credential = { baseUrl: string; key: string }
export type Failure = { ok: false; errorCode: string; errorMsg: string }
type Identity = { ok: true; cred: Credential; owner: string } | Failure

export function fail(errorCode: string, errorMsg: string): Failure {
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

export function storageUnreachable() {
  return fail(
    'STORAGE_UNREACHABLE',
    translateMain(
      'roan.attachmentStorageUnreachableTryAgainLater',
      'Attachment storage is unreachable. Try again later.'
    )
  )
}

export function fromResponse(res: RoanResponse<unknown>, fallback: string): Failure {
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

export async function resolveIdentity(expectedOwner: unknown): Promise<Identity> {
  const baseUrl = roanBaseUrl()
  const keyInfo = await loadRoanKey(baseUrl)
  if (!keyInfo.key) {
    return fail(
      'ROAN_NOT_LOGGED_IN',
      translateMain('roan.signInToROANOSFirst', 'Sign in to ROAN OS first')
    )
  }
  if (typeof expectedOwner !== 'string' || !expectedOwner) {
    return ownerCheckFailure(false)
  }
  const owner = await currentReviewOwner(baseUrl, keyInfo)
  if (!owner || owner !== expectedOwner) {
    return ownerCheckFailure(owner ? false : undefined)
  }
  return { ok: true, cred: { baseUrl, key: keyInfo.key }, owner }
}

export function ownerCheckFailure(same: false | undefined): Failure {
  return same === false
    ? fail(
        'ROAN_ACCOUNT_CHANGED',
        translateMain('roan.accountChangedReopenTheTask', 'Account changed. Reopen the task.')
      )
    : fail(
        'ACCOUNT_UNAVAILABLE',
        translateMain(
          'roan.lostConnectionToROANOSTryAgainLater',
          'Lost connection to ROAN OS. Try again later.'
        )
      )
}

// Missing credentials or an unavailable identity lookup cannot prove a switch.
export async function checkAttachmentOwner(
  cred: Credential,
  owner: string,
  timeoutMs?: number
): Promise<boolean | undefined> {
  if (roanBaseUrl() !== cred.baseUrl) {
    return false
  }
  const keyInfo = await loadRoanKey(cred.baseUrl)
  if (!keyInfo.key) {
    return undefined
  }
  if (keyInfo.key !== cred.key) {
    return false
  }
  const current = await currentReviewOwner(cred.baseUrl, keyInfo, timeoutMs)
  if (!current) {
    return undefined
  }
  // A remote lookup can finish after a site or account switch.
  if (current !== owner || roanBaseUrl() !== cred.baseUrl) {
    return false
  }
  if (!keyInfo.email) {
    const latest = await loadRoanKey(cred.baseUrl)
    return latest.key ? latest.key === cred.key : undefined
  }
  return true
}

// A background transfer can outlive the short sign-in probe. Retry only an inconclusive check.
export async function confirmAttachmentOwner(cred: Credential, owner: string) {
  return (await checkAttachmentOwner(cred, owner)) ?? checkAttachmentOwner(cred, owner, 20_000)
}

export async function stillSameOwner(cred: Credential, owner: string): Promise<boolean> {
  return (await checkAttachmentOwner(cred, owner)) === true
}

export function cleanProject(project: unknown): string {
  return typeof project === 'string' ? project.trim() : ''
}

export function projectListed(projects: RoanProjectOption[], project: string): boolean {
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
