import { MAX_CHAT_ATTACHMENT_BYTES, MAX_DRAFT_FILES } from './chat-limits'
import { isTransferUrl } from './transfer-url'
import type { RoanTaskDetail } from './types'
import { parseRoanTimestamp } from './utc-time'

export function isRecoveryRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

export function ownRun(task: RoanTaskDetail, project: string): boolean {
  return Boolean(
    project &&
    task.project === project &&
    task.kind === 'run' &&
    task.recovery_scope?.own === true &&
    typeof task.recovery_scope.prep_failed === 'boolean'
  )
}

export function restoreFailure(task: RoanTaskDetail, project: string) {
  const result = isRecoveryRecord(task.result) ? task.result : undefined
  const code = task.error_code || result?.error_code
  if (
    !ownRun(task, project) ||
    task.recovery_scope?.prep_failed !== true ||
    task.status !== 'failed' ||
    task.finishing ||
    typeof task.id !== 'string' ||
    !/^[\w-]{1,64}$/.test(task.id) ||
    typeof task.continued_from !== 'string' ||
    !/^[\w-]{1,64}$/.test(task.continued_from) ||
    task.continued_from === task.id ||
    (code !== 'CLOUD_RESTORE_FAILED' && code !== 'CLOUD_SNAPSHOT_PENDING')
  ) {
    return
  }

  if (code === 'CLOUD_SNAPSHOT_PENDING') {
    return 'pending'
  }
  const reason = [task.error_msg, task.error_msg_en, result?.error_msg, result?.error_msg_en]
    .filter((s) => typeof s === 'string')
    .join(' ')
  if (
    /等待前序.{0,32}归档.{0,32}发布.{0,12}超时/.test(reason) ||
    /timed? out waiting for .{0,80}(?:archive|snapshot).{0,60}publish/i.test(reason)
  ) {
    return 'pending'
  }
  if (
    /归档(?:清单)?(?:为空|缺失|不存在)|(?:没有|缺少|未找到).*归档/.test(reason) ||
    /(?:archive|manifest) (?:is )?(?:empty|missing|not found)|(?:empty|missing) (?:cloud )?(?:archive|manifest)/i.test(
      reason
    )
  ) {
    return 'missing'
  }
  return /未就绪|未准备好|归档中|正在归档|稍后重试|not (?:yet )?ready|in progress|pending/i.test(
    reason
  )
    ? 'pending'
    : 'unavailable'
}

export function initialInputCount(task: RoanTaskDetail): number | null {
  const count = task.recovery_scope?.input_count
  return typeof count === 'number' &&
    Number.isSafeInteger(count) &&
    count >= 0 &&
    count <= MAX_DRAFT_FILES
    ? count
    : null
}

const inputFields = [
  'id',
  'name',
  'mime',
  'sha256',
  'role',
  'status',
  'storage_error',
  'expires_at',
  'task_id',
  'project',
  'submitter',
  'url',
  'download_url'
] as const

type Input = Partial<Record<(typeof inputFields)[number], string | null>> & { size?: number | null }

function isInputRecord(file: Record<string, unknown>): file is Input {
  return (
    (file.size == null || typeof file.size === 'number') &&
    inputFields.every((key) => file[key] == null || typeof file[key] === 'string')
  )
}

function inputId(file: unknown): string {
  if (typeof file === 'string') {
    return file
  }
  return isRecoveryRecord(file) && typeof file.id === 'string' ? file.id : ''
}

export function sourceAttachmentIds(task: RoanTaskDetail): string[] {
  return [
    ...(Array.isArray(task.attachments) ? task.attachments : []),
    ...(Array.isArray(task.attachment_ids) ? task.attachment_ids : []),
    ...(Array.isArray(task.additions) ? task.additions : []).flatMap((addition) =>
      Array.isArray(addition?.attachments) ? addition.attachments : []
    )
  ]
    .map(inputId)
    .filter(Boolean)
}

// Only the initial user message belongs to this turn. Additions have their own inputs.
export function turnInputs(task: RoanTaskDetail): Input[] {
  const added = new Set<string>()
  for (const addition of Array.isArray(task.additions) ? task.additions : []) {
    if (Array.isArray(addition?.attachments)) {
      for (const file of addition.attachments) {
        const id = inputId(file)
        if (id) {
          added.add(id)
        }
      }
    }
  }
  const files = Array.isArray(task.attachments) ? task.attachments : []
  const inputs: Input[] = []
  for (const value of files) {
    const file = isRecoveryRecord(value) ? value : undefined
    const id = inputId(value)
    if (added.has(id) || (file?.role && file.role !== 'input')) {
      continue
    }
    if (
      !file ||
      file.role !== 'input' ||
      !isInputRecord(file) ||
      (file.task_id != null && file.task_id !== task.id) ||
      (file.project != null && file.project !== task.project) ||
      (file.submitter != null && file.submitter !== task.submitter)
    ) {
      inputs.push({ id })
    } else {
      inputs.push(file)
    }
  }
  if (task.attachments != null && !Array.isArray(task.attachments)) {
    inputs.push({})
  }
  if (Array.isArray(task.attachment_ids)) {
    const known = new Set([...added, ...files.map(inputId)])
    for (const id of task.attachment_ids) {
      if (typeof id === 'string' && !known.has(id)) {
        inputs.push({ id })
      }
    }
  }
  return inputs
}

export function inputAvailability(file: Input, baseUrl: string) {
  if (
    file.status === 'expired' ||
    (file.expires_at != null && !(parseRoanTimestamp(file.expires_at) > Date.now()))
  ) {
    return 'expired'
  }
  if (
    file.role !== 'input' ||
    !inputId(file) ||
    typeof file.name !== 'string' ||
    !file.name.trim() ||
    file.storage_error ||
    (file.size != null &&
      (!Number.isSafeInteger(file.size) || file.size < 0 || file.size > MAX_CHAT_ATTACHMENT_BYTES))
  ) {
    return 'missing'
  }
  if (file.status === 'bound' || file.status === 'submitted') {
    return 'bound'
  }
  if (file.status && file.status !== 'ready') {
    return 'missing'
  }
  return isTransferUrl(file.download_url || file.url, baseUrl) ? 'available' : 'bound'
}
