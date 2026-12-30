import type { Translate } from '@/i18n/use-translate'
import type { RoanTaskDetail } from '../../../../shared/roan/types'
import { serviceError } from '../../../../shared/roan/service-copy'
import { ADAPTER_LABELS } from './roan-pool-view'
import { serverText } from './server-text'
import { machineLabel, records, runStatus, startTime, time, type Data } from './task-progress'

export function reasonText(
  code: string,
  t: Translate,
  machine = t('roan.runTerminal', 'The terminal'),
  adapter = ''
): string {
  switch (code.toUpperCase()) {
    case 'QUOTA':
    case 'MODEL_LIMIT':
      return adapter
        ? t('roan.runQuota', '{{machine}} ran out of {{adapter}} quota', { machine, adapter })
        : t('roan.runQuotaUnknown', '{{machine}} ran out of quota', { machine })
    case 'LEASE_EXPIRED':
    case 'POLLER_DISCONNECTED':
    case 'WORKER_OFFLINE':
    case 'MACHINE_OFFLINE':
      return t('roan.runLost', '{{machine}} lost connection', { machine })
    case 'RUN_TIMEOUT':
      return t('roan.runTimeout', '{{machine}} reached the time limit', { machine })
    case 'NO_PROGRESS':
      return t('roan.runNoProgress', '{{machine}} stopped after a long period of inactivity', {
        machine
      })
    case 'MEM_PRESSURE':
      return t('roan.runMemory', '{{machine}} ran out of memory', { machine })
    case 'NEEDS_CONFIRM':
      return t('roan.runConfirm', 'Confirm before trying again to avoid repeating the work')
    case 'WORKER_REMOVED':
    case 'WORKER_DEREGISTERED':
      return t('roan.runRemoved', '{{machine}} left the compute pool', { machine })
    case 'WORKER_ERROR':
      return t('roan.runError', 'An error occurred on {{machine}}', { machine })
    case 'AGENT_SIGTERM':
      return t('roan.runPaused', 'The executor on {{machine}} stopped', { machine })
    case 'AGENT_FAILED':
      return t('roan.runAgentFailed', 'The executor couldn’t finish the task')
    default:
      return serviceError(code, t)
  }
}

export function taskFailure(task: RoanTaskDetail, t: Translate): string {
  const code = task.error_code || serverText(task.result, 'error_code') || ''
  const message = serverText(task, 'error_msg') || serverText(task.result, 'error_msg')
  return (
    reasonText(
      code,
      t,
      machineLabel(task.worker_label) || undefined,
      ADAPTER_LABELS[task.adapter ?? '']
    ) ||
    (message && !/\b(?:[A-Z]+_[A-Z_]+|stdout|stderr|task_id|t_[a-f\d]{16})\b/.test(message)
      ? message
      : '')
  )
}

type Run = { at: number; id: unknown; label: string; adapter: string }
type Entry = { at: number; text: string }

export function taskHistory(task: RoanTaskDetail, t: Translate): Entry[] {
  const receipts = records(task.receipts)
  const attempts = records(task.run_attempts)
  const stops = records(task.stops)
  const labels = new Map<unknown, string>()
  for (const row of [...stops, ...attempts, ...receipts, task]) {
    const label = machineLabel(row.worker_label)
    if (row.worker_id && label && row.worker_label !== row.worker_id) {
      labels.set(row.worker_id, label)
    }
  }
  const labelFor = (id: unknown) =>
    labels.get(id) || (typeof id === 'string' && /^\d+#/.test(id) ? machineLabel(id) : '')
  const runs: Run[] = []
  function addRun(at: number, row: Data) {
    if (!at) {
      return
    }
    const id = row.worker_id
    const label = labelFor(id) || (row.worker_label !== id ? machineLabel(row.worker_label) : '')
    const adapter = ADAPTER_LABELS[String(row.adapter ?? '')]
    const existing = runs.find(
      (run) => run.at === at || (run.id && run.id === id && Math.abs(at - run.at) < 1000)
    )
    if (existing) {
      existing.adapter ||= adapter
      existing.label ||= label
      existing.id ||= id
    } else {
      runs.push({ at, id, label, adapter })
    }
  }
  for (const r of receipts) {
    if (r.type === 'started') {
      addRun(time(r.started_at ?? r.ts), r)
    }
  }
  for (const row of attempts) {
    addRun(time(row.leased_at ?? row.started_at), row)
  }
  addRun(time(task.leased_at), task)
  const started = startTime(task)
  if (started && !runs.some((run) => run.at <= started + 1000)) {
    addRun(started, stops[0] ?? task)
  }
  runs.sort((a, b) => a.at - b.at)
  const rows: Entry[] = []
  const first = runs[0]
  if (first) {
    rows.push({
      at: started,
      text: first.label
        ? t('roan.runBegin', 'Started on {{machine}}', { machine: first.label })
        : t('roan.started', 'Started')
    })
  }

  // Retry receipts are written just after stops. A disconnected worker can also have a receipt alone.
  const retries = receipts.filter((r) => r.type === 'retry')
  const transitions: (Data & { at: number })[] = stops.map((stop, i) => {
    const index = retries.findIndex(
      (r) =>
        r.reason === stop.reason &&
        (!stop.worker_id || !r.from_worker || r.from_worker === stop.worker_id)
    )
    const retry = index === -1 ? undefined : retries.splice(index, 1)[0]
    return { ...retry, ...stop, at: time(stop.at ?? retry?.ts) || runs[i + 1]?.at || 0 }
  })
  for (const retry of retries) {
    transitions.push({ ...retry, at: time(retry.ts) })
  }
  const destinations = new Set<Run>()
  for (const [i, stop] of transitions.sort((a, b) => a.at - b.at).entries()) {
    if (!stop.at) {
      continue
    }
    const before = runs.findLast((run) => run.at < stop.at) ?? runs[i]
    const after = runs.find((run) => run.at >= stop.at && !destinations.has(run) && run !== before)
    if (after) {
      destinations.add(after)
    }
    const fromId = stop.worker_id ?? stop.from_worker ?? before?.id
    const from =
      labelFor(fromId) ||
      machineLabel(stop.worker_label) ||
      before?.label ||
      t('roan.runTerminal', 'The terminal')
    const to = after?.label || labelFor(stop.to_worker) || machineLabel(stop.to_worker_label)
    const adapter =
      ADAPTER_LABELS[String(stop.adapter ?? stop.from_adapter ?? '')] || before?.adapter
    const code = String(stop.reason ?? '').toUpperCase()
    const reason =
      reasonText(code, t, from, adapter) ||
      t('roan.runInterrupted', 'Work on {{machine}} was interrupted', { machine: from })
    let text = reason
    if (to && (after || stop.to_worker)) {
      if (from === to) {
        text = t('roan.runAgain', '{{reason}}. Retried on {{to}}', { reason, to })
      } else if (['QUOTA', 'MODEL_LIMIT', 'AGENT_SIGTERM'].includes(code)) {
        text = t('roan.runResume', '{{reason}}. Continued on {{to}}', { reason, to })
      } else {
        text = t('roan.runRestart', '{{reason}}. Restarted on {{to}}', { reason, to })
      }
    } else if (after) {
      text = t('roan.runRetry', '{{reason}}. Retrying', { reason })
    }
    rows.push({ at: after?.at ?? stop.at, text })
  }
  for (const run of runs.slice(1)) {
    if (!destinations.has(run)) {
      rows.push({
        at: run.at,
        text: run.label
          ? t('roan.runSwitched', 'Switched to {{to}}', { to: run.label })
          : t('roan.started', 'Started')
      })
    }
  }
  const additions = receipts.filter((r) =>
    ['addition_received', 'append_received', 'appended'].includes(String(r.type))
  )
  const received = t('roan.runReceived', 'Follow-up received')
  for (const r of additions) {
    rows.push({ at: time(r.ts), text: received })
  }
  for (const a of records(task.additions)) {
    if (!['received', 'done'].includes(String(a.state))) {
      continue
    }
    const at = time(a.received_at ?? a.created_at)
    if (!additions.some((r) => r.addition_id === a.id || time(r.ts) === at)) {
      rows.push({ at, text: received })
    }
  }
  const done = receipts.findLast((r) => r.type === 'finished')
  const finish = time(task.finished_at ?? done?.ts)
  if (finish) {
    rows.push({ at: finish, text: runStatus(task.status, t) })
  }
  return rows.filter((row) => row.at).sort((a, b) => a.at - b.at)
}
