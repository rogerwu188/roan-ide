import type { RoanTaskDetail, RoanTaskOutput } from './types'

function items(value: unknown): unknown[] {
  return Array.isArray(value) ? value : []
}

function recoveredResults(task: RoanTaskDetail) {
  return Array.isArray(task.recovered_results)
    ? task.recovered_results.filter((run) => run && typeof run.adopted === 'boolean')
    : []
}

// Only scheduler file records can authorize downloads. Worker result names never supply URLs.
export function outputRecords(task: RoanTaskDetail): RoanTaskOutput[] {
  const rows: RoanTaskOutput[] = []
  const indices = new Map<string, number>()
  function add(file: unknown, attachment = false) {
    if (!file || typeof file !== 'object') {
      return
    }
    const row = file as RoanTaskOutput
    if ((attachment || row.role != null) && row.role !== 'output') {
      return
    }
    if (row.task_id !== undefined && row.task_id !== task.id) {
      return
    }
    if (typeof row.name !== 'string' && typeof row.id !== 'string') {
      return
    }
    if (row.id) {
      const index = indices.get(row.id)
      if (index !== undefined) {
        // Attachments carry fresh signatures, while outputs may add previous_attempt.
        rows[index] = { ...row, ...rows[index] }
        return
      }
      indices.set(row.id, rows.length)
    }
    rows.push(row)
  }
  for (const file of items(task.attachments)) {
    add(file, true)
  }
  for (const file of items(task.outputs)) {
    add(file)
  }
  for (const run of recoveredResults(task)) {
    for (const file of items(run.outputs)) {
      add(file)
    }
  }
  return rows
}

export function outputFiles(task: RoanTaskDetail): RoanTaskOutput[] {
  const rows = outputRecords(task)
  const result = task.result as { outputs?: unknown[] } | undefined
  for (const value of [...items(task.outputs), ...items(result?.outputs)]) {
    const file = typeof value === 'string' ? { name: value } : (value as RoanTaskOutput)
    if (
      !file ||
      typeof file.name !== 'string' ||
      !file.name ||
      (file.role && file.role !== 'output') ||
      (file.task_id && file.task_id !== task.id)
    ) {
      continue
    }
    if (!rows.some((r) => (file.id ? r.id === file.id : r.name === file.name))) {
      rows.push(file)
    }
  }
  return rows
}

export function outputGroups(task: RoanTaskDetail) {
  const files: RoanTaskOutput[] = []
  const previous: { attempt: number; reply: string; files: RoanTaskOutput[] }[] = []
  const byAttempt = new Map<number, RoanTaskOutput[]>()
  const byId = new Map<string, RoanTaskOutput[]>()
  for (const run of recoveredResults(task)) {
    const group: RoanTaskOutput[] = run.adopted ? files : []
    if (!run.adopted) {
      const text = run.result?.final_text
      previous.push({
        attempt: run.attempt,
        reply: typeof text === 'string' ? text : '',
        files: group
      })
    }
    byAttempt.set(run.attempt, group)
    for (const output of Array.isArray(run.outputs) ? run.outputs : []) {
      if (output?.id && !byId.has(output.id)) {
        byId.set(output.id, group)
      }
    }
  }
  for (const file of outputFiles(task)) {
    const group = file.previous_attempt != null ? byAttempt.get(file.previous_attempt) : undefined
    const target = group ?? (file.id ? byId.get(file.id) : undefined) ?? files
    target.push(file)
  }
  // An upload may be reported before its attachment exists. This row cannot authorize a download.
  const upload = task.finishing
  if (upload?.stage === 'upload' && typeof upload.file === 'string' && upload.file) {
    const index = files.findIndex((file) => file.name === upload.file)
    const file = files[index]
    if (!file || (!file.status && !file.storage_error)) {
      files[index < 0 ? files.length : index] = {
        ...file,
        name: upload.file,
        size: file?.size ?? upload.size,
        status: 'uploading'
      }
    }
  }
  return { files, previous }
}
