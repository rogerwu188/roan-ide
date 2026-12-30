import { isRecoveryRecord } from '../../../../shared/roan/restore-turn'
import { outputGroups } from '../../../../shared/roan/task-outputs'
import type { RoanTaskDetail, RoanTaskOutput } from '../../../../shared/roan/types'
import { parseRoanTimestamp } from '../../../../shared/roan/utc-time'

type HistoricalOutput = { name: string; issue?: 'expired' | 'missing' | 'unknown' }
export type HistoricalOutputs = {
  outputs: HistoricalOutput[] | null
  outputsPartial: boolean
}

function outputName(raw: unknown) {
  if (typeof raw !== 'string') {
    return
  }
  const path = raw.trim().replace(/^[a-z]:(?=[\\/])/i, '')
  if (/[\p{Cc}\p{Cf}:?#=]|%[\da-f]{2}|\/\//iu.test(path)) {
    return
  }
  const name = path.split(/[\\/]/).at(-1)?.trim()
  if (!name || /^\.+$/.test(name)) {
    return
  }
  const chars = Array.from(name)
  return chars.length > 80 ? `${chars.slice(0, 60).join('')}…${chars.slice(-16).join('')}` : name
}

function outputIssue(file: RoanTaskOutput): HistoricalOutput['issue'] {
  const expires = parseRoanTimestamp(file.expires_at)
  if (file.status === 'expired' || expires <= Date.now()) {
    return 'expired'
  }
  if (
    file.storage_error ||
    ['deleted', 'failed', 'error', 'upload_failed', 'missing'].includes(file.status ?? '')
  ) {
    return 'missing'
  }
  if (
    file.status !== 'ready' ||
    typeof file.id !== 'string' ||
    !file.id.trim() ||
    (file.expires_at != null && !Number.isFinite(expires))
  ) {
    return 'unknown'
  }
  return undefined
}

function confirmedEmpty(task: RoanTaskDetail, reported: unknown) {
  const { attachments, outputs, recovered_results, outputs_note } = task
  if (!Array.isArray(attachments) && !Array.isArray(outputs)) {
    return false
  }
  if (
    attachments !== undefined &&
    (!Array.isArray(attachments) ||
      !attachments.every((file) => isRecoveryRecord(file) && file.role === 'input'))
  ) {
    return false
  }
  return (
    !outputs_note &&
    [outputs, reported, recovered_results].every(
      (value) => value === undefined || (Array.isArray(value) && !value.length)
    )
  )
}

export function historicalOutputs(task: RoanTaskDetail | undefined): HistoricalOutputs {
  if (!task) {
    return { outputs: null, outputsPartial: false }
  }
  const reported = isRecoveryRecord(task.result) ? task.result.outputs : undefined
  if (confirmedEmpty(task, reported)) {
    return { outputs: [], outputsPartial: false }
  }

  // Check scope before grouping so a duplicate ID cannot merge in another task's metadata.
  const inScope = (file: unknown) => {
    if (!isRecoveryRecord(file)) {
      return typeof file === 'string'
    }
    return (
      (file.task_id === undefined || file.task_id === task.id) &&
      (file.project == null || file.project === task.project) &&
      (file.submitter == null || file.submitter === task.submitter)
    )
  }
  const scoped = <T>(rows?: T[]): T[] => (Array.isArray(rows) ? rows.filter(inScope) : [])
  const runs = scoped(task.recovered_results)
  const reports = inScope(task.result) ? reported : undefined

  // Older workers report names only. A worker result cannot attest to file availability.
  const names = Array.isArray(reports)
    ? reports
        .filter(inScope)
        .map((file: unknown) =>
          isRecoveryRecord(file) ? { id: file.id, name: file.name, role: file.role } : file
        )
    : []
  const { files, previous } = outputGroups({
    ...task,
    attachments: scoped(task.attachments),
    outputs: scoped(task.outputs),
    recovered_results: runs.map((run) => ({ ...run, outputs: scoped(run.outputs) })),
    result: { outputs: names }
  })
  const labels: HistoricalOutput[] = []
  for (const file of files) {
    const name = outputName(file.name)
    if (name) {
      const issue = outputIssue(file)
      labels.push(issue ? { name, issue } : { name })
    }
  }
  if (!labels.length) {
    return { outputs: null, outputsPartial: false }
  }

  // Grouping can drop nameless rows. Ignore duplicates and files from unadopted attempts.
  const groupedIds = new Set(
    [...files, ...previous.flatMap((run) => run.files)].map((file) => file.id)
  )
  const previousAttempts = new Set(previous.map((run) => run.attempt))
  function hasUnlisted(rows: unknown, attachments = false) {
    if (!Array.isArray(rows)) {
      return rows !== undefined
    }
    return rows.some((value: RoanTaskOutput | string | null) => {
      if (typeof value === 'string') {
        return !attachments && !value
      }
      if ((attachments || value?.role != null) && value?.role !== 'output') {
        return false
      }
      if (value?.previous_attempt != null && previousAttempts.has(value.previous_attempt)) {
        return false
      }
      return (
        (value == null || inScope(value)) &&
        !(value?.id && groupedIds.has(value.id)) &&
        (typeof value?.name !== 'string' || !value.name)
      )
    })
  }
  return {
    outputs: labels,
    outputsPartial:
      labels.length < files.length ||
      Boolean(task.outputs_note && inScope(task.outputs_note)) ||
      hasUnlisted(task.attachments, true) ||
      hasUnlisted(task.outputs) ||
      hasUnlisted(reports) ||
      runs.some((run) => run.adopted === true && hasUnlisted(run.outputs))
  }
}
