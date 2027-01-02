import type { RoanProjectOption, RoanTaskDetail } from '../../shared/roan/types'
import { UPLOAD_CONFIRMATION_MS } from './roan-network'
import { roanRequest, type RoanResponse } from './roan-http'

export type RoanAttachmentUpload = {
  method?: string
  url?: string
  headers?: Record<string, string>
  multipart?: boolean
  part_size?: number
  parts?: number
  expires_in?: number
}

export type RoanAttachmentView = {
  id: string
  task_id: string
  role?: string
  name?: string
  size?: number
  mime?: string
  sha256?: string
  status?: string
  url?: string
  download_url?: string
  storage_error?: string
  upload?: RoanAttachmentUpload
  [key: string]: unknown
}

type Credential = { baseUrl: string; key: string }

/** 一片 8 MiB，断网后最多重传一片。旧版站点忽略 part_size，以返回的 upload.part_size 为准。 */
export const UPLOAD_PART_SIZE = 8 * 1024 * 1024

/** example-change：POST /v1/attachments 登记文件，返回附件、草稿 ID 与直传方式。 */
export async function createAttachment(
  cred: Credential,
  body: { name: string; size: number; sha256: string; mime: string; draft_id?: string }
): Promise<RoanResponse<RoanAttachmentView>> {
  return roanRequest<RoanAttachmentView>('POST', '/v1/attachments', {
    ...cred,
    body: { ...body, part_size: UPLOAD_PART_SIZE }
  })
}

/** POST /v1/attachments/{id}/parts：为分片申请直传地址（每次最多 100 片）。 */
export async function attachmentPartUrls(
  cred: Credential,
  id: string,
  numbers: number[]
): Promise<RoanResponse<{ urls?: Record<string, string>; expires_in?: number }>> {
  return roanRequest('POST', `/v1/attachments/${encodeURIComponent(id)}/parts`, {
    ...cred,
    body: { numbers }
  })
}

/** POST /v1/attachments/{id}/complete：确认上传（分片需带 [{n, etag}]）。 */
export async function completeAttachment(
  cred: Credential,
  id: string,
  parts: { n: number; etag: string }[] | null
): Promise<RoanResponse<RoanAttachmentView>> {
  return roanRequest<RoanAttachmentView>(
    'POST',
    `/v1/attachments/${encodeURIComponent(id)}/complete`,
    { ...cred, body: { parts }, timeoutMs: UPLOAD_CONFIRMATION_MS }
  )
}

/** DELETE /v1/attachments/{id}：从未提交的草稿中撤回文件。 */
export async function deleteAttachment(
  cred: Credential,
  id: string
): Promise<RoanResponse<{ ok?: boolean }>> {
  return roanRequest('DELETE', `/v1/attachments/${encodeURIComponent(id)}`, cred)
}

/** GET /v1/tasks/{id}（带 10 分钟有效的附件下载地址）。 */
export async function getTaskWithKey(
  cred: Credential,
  taskId: string
): Promise<RoanResponse<RoanTaskDetail>> {
  return roanRequest<RoanTaskDetail>('GET', `/v1/tasks/${encodeURIComponent(taskId)}`, cred)
}

export async function listProjectsWithKey(
  cred: Credential
): Promise<RoanResponse<{ projects: RoanProjectOption[] }>> {
  return roanRequest<{ projects: RoanProjectOption[] }>('GET', '/v1/projects', cred)
}
